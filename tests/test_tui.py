"""Tests for the dev-posture TUI and its devmode backend.

Textual ships a headless test harness — `async with app.run_test() as pilot:` drives
the real app (key presses, focus, rendering) with no terminal, so these run anywhere
(CI, the box, the Mac). We stub the Mac-only writes (`devmode.set_mode`) and the live
probes (`devmode.doctor`, `devmode.branches`) so nothing here touches GCP, git, or the
mode files.

Run:  fy tui-test                 (uv resolves pytest + textual from foldyard)
  or  uv run --project foldyard pytest foldyard/tests
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import ClassVar, cast

import pytest
from rich.text import Text
from textual.content import Content

from foldyard import config, configpin, devmode, plugins, tui

# The mode-grid/axis tests assume the Tangible-shaped axes; bind a full resolved config.
pytestmark = pytest.mark.usefixtures("full_config_bound")


def _panel_registry(plugin) -> plugins.Registry:
    """A synthetic single-panel registry with an explicit GENERIC config: this module binds
    FULL_TOML, whose ``[[require]]`` rows name the real llm/storage axes — a bare Registry
    resolving that ambiently would fail the unknown-owner validation (no such axes here)."""
    from conftest import GENERIC_TOML, make_config

    return plugins.Registry([plugin], config=make_config(GENERIC_TOML))


def _text(static) -> str:
    """The plain rendered text of a Static (no public `renderable` in textual 8)."""
    return str(static.render())


def _fid(app) -> str | None:
    """The focused widget's id (None if nothing focused) — narrows the Optional `focused`."""
    return app.focused.id if app.focused else None


def _mode_button(app, axis: str, value: str) -> tui.ModeButton:
    """The Mode tab's button for ``axis``=``value``, found by the switch and level it carries:
    its id is never built from them."""
    return next(b for b in app.query(tui.ModeButton) if (b.axis, b.value) == (axis, value))


def _focused_mode(app) -> tuple[str, str] | None:
    """The focused mode button's (switch, level), or None when focus is elsewhere."""
    focused = app.focused
    return (focused.axis, focused.value) if isinstance(focused, tui.ModeButton) else None


# ── devmode: pure logic ─────────────────────────────────────────────────────────────
# (PAM-grant parsing + _human_left moved to the gcp plugin — see test_plugins.py.)


def test_strip_ansi_removes_colour_codes():
    assert devmode._strip_ansi("\x1b[31mERROR\x1b[0m: boom") == "ERROR: boom"
    assert devmode._strip_ansi("plain") == "plain"


def test_run_records_command_log():
    devmode.cmd_log_reset()
    rc, _ = devmode._run(["true"])
    log = devmode.cmd_log()
    assert rc == 0 and log and log[-1]["cmd"] == "true" and log[-1]["rc"] == 0


def test_secret_output_is_redacted_in_log_not_in_return():
    # successful credential-printing commands: token/PEM kept out of the log
    assert (
        devmode._redact_for_log("gh auth token", 0, "ghp_secret")
        == "<output redacted — credential>"
    )
    assert (
        devmode._redact_for_log(
            "gcloud auth print-access-token --impersonate-service-account=x", 0, "ya29.tok"
        )
        == "<output redacted — credential>"
    )
    assert (
        devmode._redact_for_log("gcloud secrets versions access latest", 0, "-----BEGIN-----")
        == "<output redacted — credential>"
    )
    # failures keep their (non-secret) error, and non-secret commands are untouched
    assert devmode._redact_for_log("gh auth token", 1, "not logged in") == "not logged in"
    assert devmode._redact_for_log("docker info", 0, "ok") == "ok"


def test_run_redacts_sensitive_command_output_end_to_end():
    devmode.cmd_log_reset()
    # `echo` succeeds; its cmd string contains a sensitive marker, so the log redacts
    # the output while the caller still receives the real text.
    rc, out = devmode._run(["echo", "auth", "token", "SECRET"])
    assert rc == 0 and "SECRET" in out  # caller sees real output
    assert "SECRET" not in devmode.cmd_log()[-1]["out"]  # log does not


def test_cmd_log_text_renders_command_and_output():
    text = str(tui._cmd_log_text([{"cmd": "gcloud whoami", "rc": 1, "out": "\x1b[31mboom\x1b[0m"}]))
    assert "gcloud whoami" in text and "rc=1" in text and "boom" in text
    assert "\x1b" not in text  # ANSI stripped
    assert "no commands yet" in str(tui._cmd_log_text([]))


def test_doctor_is_a_generator_with_running_placeholders():
    rows = list(devmode.doctor(deep=False))
    statuses = {status for status, _, _ in rows}
    assert statuses <= {"ok", "warn", "fail", "running"}
    # Every 'running' placeholder is resolved by a later real row of the same name.
    running = [name for status, name, _ in rows if status == "running"]
    resolved = [name for status, name, _ in rows if status != "running"]
    for name in running:
        assert name in resolved


def test_doctor_cli_skips_running(capsys):
    # The CLI prints one line per resolved check and drops the 'running' placeholders
    # (so the count matches even though some detail text legitimately says "running").
    n_results = sum(1 for status, _, _ in devmode.doctor(deep=False) if status != "running")
    devmode.doctor_cli(deep=False)
    marked = [ln for ln in capsys.readouterr().out.splitlines() if any(g in ln for g in "✓○✗")]
    assert len(marked) == n_results
    assert not any(frame in ln for ln in marked for frame in tui.SPINNER)


def test_branches_returns_list():
    assert isinstance(devmode.branches(), list)  # smoke: real git, parsing must not throw


# ── devmode: the "dev box env out of date" hint ───────────────────────────────────────


def _hint_for(monkeypatch, drift, *, in_box=False):
    """Drive _box_env_hint over a stubbed ``box.env_drift`` (the comparison itself, and the
    keyless/inject/[box].env cases it covers, are test_box.py's); returns (hint, the call)."""
    from foldyard import box

    seen: dict = {}

    def fake_drift(engine, name, env, **kw):
        seen.update(engine=engine, name=name, env=env, **kw)
        if isinstance(drift, BaseException):
            raise drift
        return drift

    monkeypatch.setattr(box, "env_drift", fake_drift)
    monkeypatch.setattr(devmode.config, "engine", lambda: "podman")
    monkeypatch.setattr(devmode, "in_box", lambda: in_box)
    monkeypatch.setattr(devmode, "_engine_env", lambda: {"DOCKER_HOST": "unix:///nonexistent/s"})
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": {}})
    monkeypatch.setattr(devmode, "derive_env", lambda mode: {"FY_PROXY": "h:41001"})
    return devmode._box_env_hint(project="tangible-podman"), seen


def test_box_env_hint_is_box_ups_comparison(monkeypatch):
    # One comparison for both surfaces: the running box's env against what `fy box up` would
    # create it with now — not a second copy of the creation rules (the keyless-only one this
    # replaced never saw an [[inject]] row or [box].env).
    hint, seen = _hint_for(monkeypatch, ["HAIKU_API_KEY: missing", "TZ: A → B"])
    assert hint and "HAIKU_API_KEY: missing, TZ: A → B" in hint
    assert seen["name"] == "tangible-podman-devbox" and seen["project"] == "tangible-podman"
    assert seen["env"]["FY_PROXY"] == "h:41001"  # the mode's derived env, as `fy box up` resolves
    assert seen["host_facts"] is True and seen["timeout"] == 5


def test_box_env_hint_says_the_recreate_not_box_up(monkeypatch):
    # `fy box up` on a running box only warns — the fix for create-time env is a new box.
    hint, _ = _hint_for(monkeypatch, ["X: missing"])
    assert hint and hint.endswith("apply with: fy box recreate")


def test_box_env_hint_is_silent_when_the_box_matches_or_cannot_be_read(monkeypatch):
    assert _hint_for(monkeypatch, [])[0] is None
    assert _hint_for(monkeypatch, RuntimeError("engine gone"))[0] is None
    assert _hint_for(monkeypatch, SystemExit("✗ [box].env refused"))[0] is None


def test_box_env_hint_in_the_box_leaves_your_computers_facts_out(monkeypatch):
    # In the box, its own clock settings and the CA's host path aren't yours to compare.
    _, seen = _hint_for(monkeypatch, [], in_box=True)
    assert seen["host_facts"] is False


def _mac_doctor(monkeypatch, account_out, recorder=None):
    """Drive the Mac-side doctor with gcloud present and a stubbed _run."""
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    monkeypatch.setattr(devmode, "_which", lambda c: True)
    created = devmode._iso(devmode.now() - timedelta(hours=1))

    def fake_run(cmd, timeout=8):
        s = " ".join(cmd)
        if recorder is not None:
            recorder.append(s)
        if "config get-value account" in s:
            return 0, account_out
        if "pam grants list" in s:
            return 0, f"ACTIVE\tme@x.io\t{created}\t43200s"
        return 0, "ok"

    monkeypatch.setattr(devmode, "_run", fake_run)
    return [(s, n, d) for s, n, d in devmode.doctor(deep=False)]


def test_pam_runs_in_fast_pass_when_account_present(monkeypatch):
    calls: list = []
    rows = _mac_doctor(monkeypatch, "me@x.io", calls)
    pam = [d for s, n, d in rows if n == "PAM elevation" and s != "running"]
    assert pam and "active grant (me@x.io)" in pam[0]
    # the list call is scoped to the account, so others' grants never come back
    assert any("pam grants list" in c and "requester:me@x.io" in c for c in calls)


def test_pam_skipped_entirely_without_account(monkeypatch):
    calls: list = []
    rows = _mac_doctor(monkeypatch, "(unset)", calls)
    assert not any(n == "PAM elevation" for _, n, _ in rows)
    assert not any("pam grants list" in c for c in calls)  # no call made at all


# ── doctor: core podman checks (Mac-only, not a plugin) ───────────────────────────────


def test_doctor_includes_engine_and_machine_checks_on_mac(monkeypatch):
    # The machine row is LABELLED by the active backend, so under the lima default it reads
    # "lima machine". The podman CLI row is unconditional: podman drives the socket whatever
    # backend produced it (lima needs limactl AND podman).
    monkeypatch.setattr(devmode, "machine_state", lambda: "running")
    # limactl gets its own row, and the machine row is gated on it — so the box (no limactl)
    # needs that stubbed to reach the machine row at all.
    monkeypatch.setattr(devmode._BACKEND, "available", lambda: True)
    rows = _mac_doctor(monkeypatch, "me@x.io")
    names = [n for _, n, _ in rows]
    assert "podman CLI" in names
    assert f"{devmode._BACKEND.name} machine" in names


def test_podman_checks_stop_at_cli_when_podman_missing(monkeypatch):
    # No podman CLI ⇒ the CLI row fails and there's nothing to inspect (no machine row).
    monkeypatch.setattr(devmode, "_which", lambda c: c != "podman")
    rows = [(s, n) for s, n, _ in devmode._podman_checks()]
    assert rows == [("fail", "podman CLI")]


def test_machine_state_maps_to_status(monkeypatch):
    # running ⇒ ok; stopped/uninitialised ⇒ warn (the expected, fixable pre-`fy up` state).
    monkeypatch.setattr(devmode, "_which", lambda c: True)
    monkeypatch.setattr(devmode._BACKEND, "available", lambda: True)
    label = f"{devmode._BACKEND.name} machine"
    for state, expected in [("running", "ok"), ("stopped", "warn"), ("unknown", "warn")]:
        monkeypatch.setattr(devmode, "machine_state", lambda s=state: s)
        by_name = {n: s for s, n, _ in devmode._podman_checks()}
        assert by_name["podman CLI"] == "ok"
        assert by_name[label] == expected


# ── TUI fixtures ────────────────────────────────────────────────────────────────────


class _CleanDrift:
    """An adopted, unchanged checkout — the normal state, and the one the devbox tests assume.
    They exercise the toggle, not the adopt gate; without it every `d` press would stop at
    AdoptConfigScreen because a tmp checkout has nothing pinned.

    Applied per-test, never autouse: `configpin.inspect` is shared with devmode's own status path,
    which reads fields this stand-in doesn't carry."""

    pinned_exists = True
    changed = False
    adopted = True
    cfg = None
    label = "main"
    # `configpin.effective()` reads these to build the adopted TOML, and it shares `inspect` with
    # us — so the stand-in carries the real field shape, not just what the TUI path touches.
    pinned = dict.fromkeys(configpin.PINNED_FILES)
    tree = dict.fromkeys(configpin.PINNED_FILES)
    refused: ClassVar[dict[str, str]] = {}
    unadoptable: ClassVar[dict[str, str]] = {}

    def refused_note(self) -> str:
        return ""

    def summary(self) -> str:
        return ""

    def tree_digest(self) -> str:
        return "0" * 16


@pytest.fixture(autouse=True)
def _stub_mac_only(monkeypatch):
    """The box can't write the mode file; stub the write so button presses don't raise."""
    _sig = {"env": {}, "overlays": []}
    monkeypatch.setattr(
        devmode,
        "set_mode",
        lambda *a, **k: {
            "mode": {},
            "expires": {},
            "prev_posture": _sig,
            "new_posture": _sig,
            "prev_profiles": "",
            "new_profiles": "",
        },
    )


async def _until(pilot, ok: Callable[[], bool], timeout: float = 10.0) -> None:
    """Pause until ``ok()`` holds, or ``timeout`` passes (the caller's assert then says what's
    wrong). The TUI's updates land over several event-loop hops: a cursor move posts a message,
    its handler refreshes the bindings, and the footer recomposes after the next refresh. A
    background doctor run reports when its worker gets the CPU. One fixed pause covers that on an
    idle machine, but not on a loaded runner (CI and a full local run, 2026-11-11)."""
    deadline = time.monotonic() + timeout
    while not ok() and time.monotonic() < deadline:
        await pilot.pause(0.05)


def _fixed_doctor(deep=False):
    yield ("running", "engine socket", "")
    # The exact shapes that crashed the markup-string render in the wild: a raw ANSI
    # colour code (gcloud colours its output) and a stray closing tag.
    yield ("fail", "gcloud account", "\x1b[31mERROR\x1b[0m: (gcloud) [/red] denied")
    yield ("ok", "gcloud CLI", "installed")


# ── TUI: navigation ─────────────────────────────────────────────────────────────────


async def test_starts_on_tab_strip_no_focus():
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        assert pilot.app.focused is None


async def test_right_cycles_tabs_left_steps_out_to_list():
    async with tui.DevModeTui().run_test() as pilot:
        tabs = pilot.app.query_one(tui.TabbedContent)
        assert tabs.active == "tab-mode"
        await pilot.press("right")
        assert tabs.active == "tab-gcp"  # gcp's plugin-contributed GCP Tokens panel
        await pilot.press("right")
        assert tabs.active == "tab-network"  # proxy's plugin-contributed Network Log panel
        await pilot.press("right", "right")  # to doctor, then stays (no wrap)
        assert tabs.active == "tab-doctor"
        await pilot.press("left", "left", "left")  # doctor → network → gcp → mode
        assert tabs.active == "tab-mode"
        await pilot.press("left")  # ← off the first tab → workspace list
        assert isinstance(pilot.app.focused, tui.WorkspaceList)


def _two_workspaces():
    return [
        {
            "name": "main",
            "path": "/repo",
            "project": "proj",
            "branch": "main",
            "app_port": 3000,
            "containers": 0,
            "devbox": False,
        },
        {
            "name": "feat",
            "path": "/repo-wt/feat",
            "project": "proj-feat",
            "branch": "wt/feat",
            "app_port": 3007,
            "containers": 0,
            "devbox": False,
        },
    ]


async def test_remove_worktree_shortcut_hidden_on_main_and_new_row(monkeypatch):
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        lv = cast(tui.DevModeTui, pilot.app).query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 0  # main → can't remove the main checkout
        await pilot.pause()
        assert lv.check_action("remove_worktree", ()) is False
        lv.index = 1  # a real worktree → remove is offered
        await pilot.pause()
        assert lv.check_action("remove_worktree", ()) is True
        lv.index = 2  # the ＋ new-worktree row → nothing to remove
        await pilot.pause()
        assert lv.check_action("remove_worktree", ()) is False


async def test_mode_button_targets_the_selected_workspace(monkeypatch):
    # Posture is per-worktree: highlighting a workspace and pressing a mode button must write THAT
    # worktree's posture (bound to its config), not a host-wide global — the whole point of the
    # per-worktree TUI (so a human acting on the 'feat' card never silently changes main).
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    full = {
        "proxy": {},
        "plugins": {"gcp-metadata": {"project": "a"}, "auth0-sim": {}},
        "inject": [
            {"switch": "github", "kind": "github-app", "app_id": "1", "installation_id": "2"}
        ],
    }
    monkeypatch.setattr(
        devmode,
        "worktree_config",
        lambda wt: config.Config(repo_root=config.repo_root(), worktree=wt, toml=full),
    )
    seen: dict = {}

    def fake_set_mode(updates, ttl=None, reconcile=True, reconcile_sink=None):
        seen["wt"] = config.active_worktree()  # the worktree bound at the moment of the write
        seen["updates"] = updates
        # Unchanged posture signature ⇒ the TUI skips the off-thread reconcile (equal prev/new).
        sig = {"env": {}, "overlays": []}
        return {
            "mode": {},
            "expires": {},
            "prev_posture": sig,
            "new_posture": sig,
            "prev_profiles": "",
            "new_profiles": "",
        }

    monkeypatch.setattr(devmode, "set_mode", fake_set_mode)
    # github=on would first ask for the App PEM (see the secret-capture tests below); the subject
    # here is the worktree binding of the write, so pretend host.env already has it.
    monkeypatch.setattr(devmode, "missing_secrets", lambda updates: [])
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one("#workspaces", tui.WorkspaceList).index = 1  # highlight the 'feat' worktree
        await pilot.pause()
        btn = _mode_button(app, "github", "on")
        app.on_button_pressed(tui.Button.Pressed(btn))
    assert seen["updates"] == {"github": "on"}
    assert seen["wt"] == "feat"  # wrote feat's posture under feat's binding, not main's


async def test_highlight_dispatched_after_shutdown_does_not_crash_the_message_loop():
    """Textual keeps dispatching queued messages after the app stops and its screens are popped.
    `refresh_bindings()` goes through `self.screen`, so an unguarded Highlighted arriving then
    raised ScreenStackError out of the message loop — a crash traceback on quit, and a rare
    suite failure attributed to whichever test was mid-run. Deterministic here: run the app,
    let it shut down, then deliver the message it would have been holding."""
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)

    assert not app.is_running and not app._screen_stacks["_default"]  # the state we captured
    app.on_list_view_highlighted(None)  # must be a no-op, not an exception


def test_fifo_gate_orders_by_ticket_not_by_which_thread_starts_first():
    """The guarantee a plain `threading.Lock` does NOT give. Mutual exclusion alone let the
    second toggle's worker win the lock and apply its reconcile first, leaving the stack on the
    posture the user toggled AWAY from — which surfaced as an ~8%-under-load flake in the TUI
    test below. Deterministic here: the second ticket's thread gets a head start and must STILL
    wait, so a non-FIFO implementation fails this every run rather than occasionally."""
    import threading
    import time

    gate = tui._FifoGate()
    first, second = gate.take(), gate.take()  # issued in press order, on the UI thread
    order: list[str] = []

    def run(ticket, label, entered=None):
        if entered is not None:
            entered.set()
        with ticket:
            order.append(label)
            time.sleep(0.05)

    running = threading.Event()
    t2 = threading.Thread(target=run, args=(second, "second", running))
    t2.start()
    running.wait(5)
    time.sleep(0.15)  # a clear head start for the LATER ticket
    assert order == []  # blocked on its predecessor — not merely losing a race

    t1 = threading.Thread(target=run, args=(first, "first"))
    t1.start()
    t1.join(5)
    t2.join(5)
    assert order == ["first", "second"]


def test_fifo_gate_releases_the_queue_when_a_ticket_holder_raises():
    # A reconcile that throws must not strand every later toggle behind it (the __exit__ runs on
    # the exception path too) — a stalled queue would be a hung TUI, worse than the bug it fixes.
    gate = tui._FifoGate()
    first, second = gate.take(), gate.take()
    with pytest.raises(RuntimeError), first:
        raise RuntimeError("compose blew up")
    with second:  # must not block
        pass


async def test_rapid_mode_toggles_serialize_the_stack_reconciles(monkeypatch):
    # Two quick posture toggles on the SAME workspace must never run two `docker compose`
    # reconciles concurrently against its stack (that's the corruption the per-worktree lock in
    # _reconcile_off_thread exists to prevent — run_worker alone doesn't queue) — and neither
    # toggle may be lost: both reconciles run, in order, each starting from the posture the
    # previous one ended on.
    import threading
    import time

    counter = {"i": 0}

    def fake_set_mode(updates, ttl=None, reconcile=True, reconcile_sink=None):
        i = counter["i"] = counter["i"] + 1
        # Each call moves the posture signature one step: prev N-1 → new N.
        return {
            "mode": {},
            "expires": {},
            "prev_posture": {"env": {"N": str(i - 1)}, "overlays": []},
            "new_posture": {"env": {"N": str(i)}, "overlays": []},
            "prev_profiles": "",
            "new_profiles": str(i),
        }

    counts = {"active": 0, "max_active": 0}
    calls: list[tuple[str, str]] = []
    guard = threading.Lock()

    def fake_reconcile(prev, new, sink=None):
        with guard:
            counts["active"] += 1
            counts["max_active"] = max(counts["max_active"], counts["active"])
        time.sleep(0.2)  # long enough that unserialized workers would overlap here
        with guard:
            counts["active"] -= 1
            calls.append((prev["env"]["N"], new["env"]["N"]))
        return True

    monkeypatch.setattr(devmode, "set_mode", fake_set_mode)
    monkeypatch.setattr(devmode, "reconcile_stack", fake_reconcile)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        # two back-to-back mode-button presses, no waiting in between (the rapid toggle)
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "gcp", "logs")))
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "gcp", "off")))
        await app.workers.wait_for_complete()
    assert counts["max_active"] == 1  # the reconciles never overlapped
    assert calls == [("0", "1"), ("1", "2")]  # both ran, in order, chained


async def test_rapid_toggles_on_different_worktrees_both_reconcile(monkeypatch):
    # The serialization is PER worktree — quick toggles on two different workspace cards must
    # both reconcile (each under its own worktree's config binding), not deadlock on one lock.
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    full = {
        "proxy": {},
        "plugins": {"gcp-metadata": {"project": "a"}, "auth0-sim": {}},
        "inject": [
            {"switch": "github", "kind": "github-app", "app_id": "1", "installation_id": "2"}
        ],
    }
    monkeypatch.setattr(
        devmode,
        "worktree_config",
        lambda wt: config.Config(repo_root=config.repo_root(), worktree=wt, toml=full),
    )
    counter = {"i": 0}

    def fake_set_mode(updates, ttl=None, reconcile=True, reconcile_sink=None):
        i = counter["i"] = counter["i"] + 1
        return {
            "mode": {},
            "expires": {},
            "prev_posture": {"env": {}, "overlays": []},
            "new_posture": {"env": {"N": str(i)}, "overlays": []},
            "prev_profiles": "",
            "new_profiles": str(i),
        }

    reconciled: list[str] = []

    def fake_reconcile(prev, new, sink=None):
        reconciled.append(config.active_worktree())  # the binding the worker reconciled under
        return True

    monkeypatch.setattr(devmode, "set_mode", fake_set_mode)
    monkeypatch.setattr(devmode, "missing_secrets", lambda updates: [])  # PEM present
    monkeypatch.setattr(devmode, "reconcile_stack", fake_reconcile)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.index = 0  # main
        await pilot.pause()
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "github", "on")))
        lv.index = 1  # feat — immediately, while main's reconcile may still be running
        await pilot.pause()
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "github", "off")))
        await app.workers.wait_for_complete()
    assert sorted(reconciled) == ["", "feat"]  # each ran once, under its own worktree


async def test_mode_grid_rebuilds_for_selected_worktree_axes(monkeypatch):
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(
        devmode,
        "worktree_config",
        lambda wt: config.Config(repo_root=config.repo_root(), worktree=wt, toml={}),
    )

    def axes():
        out = {"github": ("off", "on")}
        if config.active_worktree() == "feat":
            out["gcp"] = ("off", "logs")
        return out

    def read():
        return {
            "mode": dict.fromkeys(axes(), "off"),
            "expires": {},
            "written": None,
            "daemons": {},
        }

    def blurbs():
        return {(axis, rung): f"{axis} {rung}" for axis, rungs in axes().items() for rung in rungs}

    monkeypatch.setattr(devmode, "axes", axes)
    monkeypatch.setattr(devmode, "read", read)
    monkeypatch.setattr(devmode, "mode_blurb", blurbs)
    monkeypatch.setattr(devmode, "emergency", lambda: {})
    monkeypatch.setattr(devmode, "axis_daemon", lambda: {})
    monkeypatch.setattr(devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(devmode, "doctor", lambda deep=False: [])

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        assert [row.axis for row in app.query(tui.AxisRow)] == ["github"]
        app.query_one("#workspaces", tui.WorkspaceList).index = 1
        app.refresh_mode()
        await pilot.pause()
        assert [row.axis for row in app.query(tui.AxisRow)] == ["github", "gcp"]
        assert _mode_button(app, "gcp", "logs")


async def test_opens_on_the_checkout_it_was_launched_from(monkeypatch):
    # The list shows every workspace wherever fy runs, so the default SELECTION is what carries
    # "where you are standing": launched from the 'feat' worktree, its card is highlighted, and the
    # Mode tab, the panels and every workspace action target that worktree — not main.
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "current_workspace", lambda: "feat")
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        assert app.query_one("#workspaces", tui.WorkspaceList).index == 1
        assert app.selected_workspace is not None
        assert app.selected_workspace["name"] == "feat"
        assert app._active_worktree() == "feat"


async def test_launch_selection_is_not_reapplied_on_later_refreshes(monkeypatch):
    # It picks the OPENING row, nothing more: a human who moved to another workspace must not have
    # the highlight yanked back under them by the 5s workspace refresh.
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "current_workspace", lambda: "feat")
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.index = 0  # the human moves to main
        await pilot.pause()
        app.refresh_workspaces()
        await pilot.pause()
        assert lv.index == 0


async def test_unknown_launch_workspace_leaves_the_first_row_selected(monkeypatch):
    # CWD outside every checkout, or a worktree dir git no longer tracks — there's no card to
    # select, so the list opens where it always did rather than on an empty selection.
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "current_workspace", lambda: "gone")
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        assert app.query_one("#workspaces", tui.WorkspaceList).index == 0


async def test_remove_worktree_confirm_calls_removal(monkeypatch):
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    called: list[str] = []
    monkeypatch.setattr(
        devmode, "remove_worktree", lambda name: called.append(name) or (0, f"✓ removed {name}")
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1  # the 'feat' worktree
        await pilot.pause()
        await pilot.press("x")  # opens the confirmation dialog
        assert isinstance(app.screen, tui.RemoveWorktreeScreen)
        await pilot.press("y")  # confirm → removal runs on a worker thread
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert called == ["feat"]


async def test_remove_worktree_button_press_is_not_a_mode_button(monkeypatch):
    """Clicking the dialog's Remove BUTTON (vs the y binding) must not bubble to the app's
    mode-button handler, which would parse 'rm-yes' as axis 'rm' and toast 'unknown axis'."""
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    called: list[str] = []
    monkeypatch.setattr(
        devmode, "remove_worktree", lambda name: called.append(name) or (0, f"✓ removed {name}")
    )
    mode_sets: list[dict] = []
    monkeypatch.setattr(devmode, "set_mode", lambda updates, **kw: mode_sets.append(updates) or {})
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("x")
        assert isinstance(app.screen, tui.RemoveWorktreeScreen)
        await pilot.click("#rm-yes")  # the Button, not the y binding
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert called == ["feat"]
        assert mode_sets == []  # the press never reached the app's axis-button handler


async def test_remove_worktree_cancel_does_nothing(monkeypatch):
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    called: list[str] = []
    monkeypatch.setattr(devmode, "remove_worktree", lambda name: called.append(name) or (0, ""))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("x")
        assert isinstance(app.screen, tui.RemoveWorktreeScreen)
        await pilot.press("escape")  # decline → dialog closes, nothing torn down
        await pilot.pause()
        assert not isinstance(app.screen, tui.RemoveWorktreeScreen)
        assert called == []


# ── TUI: dev-box toggle (d) + stop confirmations ──────────────────────────────────────


def _two_workspaces_feat_box_up():
    ws = _two_workspaces()
    ws[1]["devbox"] = True
    return ws


_STALE = "⚠ dev box env out of date (X: missing) — apply with: fy box recreate"


async def test_the_box_env_hint_never_holds_the_ui_thread(monkeypatch):
    # The drift check reads the box and its image through the engine — seconds on a slow one,
    # every 5s tick and every highlight. On the UI thread that froze the whole TUI; in a worker,
    # the hint says it's checking and an answer for a workspace you've left is dropped.
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces_feat_box_up)
    release = threading.Event()
    ran_on: list[threading.Thread] = []

    def slow_hint(project=None):
        ran_on.append(threading.current_thread())
        release.wait(10)
        return _STALE

    monkeypatch.setattr(devmode, "_box_env_hint", slow_hint)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        hint = app.query_one("#ws-hint", tui.Static)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.index = 1  # feat: its box is up, and its check hangs
        await pilot.pause()
        assert "feat" in _text(hint) and "checking" in _text(hint)  # the UI didn't wait
        lv.index = 0  # moved on before the answer came
        await pilot.pause()
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "main" in _text(hint) and "no devbox running" in _text(hint)
        assert "out of date" not in _text(hint)  # feat's late answer, dropped
    assert ran_on and threading.main_thread() not in ran_on


async def test_the_box_env_hint_aims_the_recreate_at_the_worktrees_box(monkeypatch):
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces_feat_box_up)
    asked: list[str | None] = []
    monkeypatch.setattr(
        devmode, "_box_env_hint", lambda project=None: asked.append(project) or _STALE
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one("#workspaces", tui.WorkspaceList).index = 1
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        text = _text(app.query_one("#ws-hint", tui.Static))
    assert "proj-feat" in asked
    assert "WORKTREE=feat fy box recreate" in text


async def test_devbox_toggle_starts_without_confirmation_when_down(monkeypatch):
    # feat's box is down → `d` is the non-destructive direction: `fy box up` runs straight away.
    ups, downs = [], []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _CleanDrift())
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, "box up"))
    monkeypatch.setattr(devmode, "box_down", lambda name: downs.append(name) or (0, ""))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1  # the 'feat' worktree
        await pilot.pause()
        await pilot.press("d")
        assert not isinstance(app.screen, tui.ConfirmScreen)  # no modal for starting
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert ups == ["feat"] and downs == []


async def test_devbox_rapid_presses_launch_only_one_operation(monkeypatch):
    # The card's devbox flag refreshes on a 5s timer, so a second `d` mid-`fy box up` sees the
    # box as still down — without the _devbox_busy guard it would launch a SECOND concurrent
    # `box up` against the same container. The guard must also clear when the run finishes
    # (worker finally), so a later press starts a fresh operation as before.
    import threading

    release = threading.Event()
    ups: list[str] = []

    def slow_box_up(name):
        ups.append(name)
        release.wait(5)  # in flight until the test releases it (timeout = failsafe only)
        return (0, "box up")

    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _CleanDrift())
    monkeypatch.setattr(devmode, "box_up", slow_box_up)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1  # the 'feat' worktree, box down
        await pilot.pause()
        await pilot.press("d")
        await pilot.press("d")  # back-to-back, while the first `box up` is still running
        await pilot.pause()
        assert ups == ["feat"]  # the second press was ignored, not queued or run concurrently
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert ups == ["feat"]  # completion launched nothing extra
        await pilot.press("d")  # guard cleared → a fresh press starts a new operation
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert ups == ["feat", "feat"]


async def test_devbox_stop_asks_for_confirmation_then_runs(monkeypatch):
    # feat's box is UP → `d` is destructive (an agent session may run inside): confirm first.
    ups, downs = [], []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces_feat_box_up)
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, ""))
    monkeypatch.setattr(devmode, "box_down", lambda name: downs.append(name) or (0, "stopped"))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await app.workers.wait_for_complete()  # the live-agent lookup runs on a worker
        await pilot.pause()
        assert isinstance(app.screen, tui.ConfirmScreen)
        await pilot.press("y")  # confirm → `fy box down` runs on a worker thread
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert downs == ["feat"] and ups == []


async def test_devbox_recreate_confirms_then_recreates_only_a_running_box(monkeypatch):
    # `r` is a recreate: offered where a box runs (feat), not where none does (main), and it
    # asks first — what runs inside is ended just as by a stop.
    recreates, ups, downs = [], [], []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces_feat_box_up)
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _CleanDrift())
    monkeypatch.setattr(devmode, "box_recreate", lambda name: recreates.append(name) or (0, ""))
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, ""))
    monkeypatch.setattr(devmode, "box_down", lambda name: downs.append(name) or (0, ""))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 0
        await pilot.pause()
        assert lv.check_action("recreate_devbox", ()) is False  # main: no box to recreate
        lv.index = 1
        await pilot.pause()
        assert lv.check_action("recreate_devbox", ()) is True
        await pilot.press("r")
        await app.workers.wait_for_complete()  # the live-agent lookup runs on a worker
        await pilot.pause()
        assert isinstance(app.screen, tui.ConfirmScreen)
        assert "Recreate the dev box" in str(app.screen.query_one("#cf-title", tui.Static).render())
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
    assert recreates == ["feat"] and ups == [] and downs == []


async def test_devbox_stop_cancel_does_nothing_and_never_hits_the_mode_handler(monkeypatch):
    # Declining leaves the box alone — and clicking the dialog's BUTTON (vs the y/n bindings)
    # must not bubble to the app's mode-button handler ("cf-no" would parse as axis 'cf').
    downs: list[str] = []
    mode_sets: list[dict] = []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces_feat_box_up)
    monkeypatch.setattr(devmode, "box_down", lambda name: downs.append(name) or (0, ""))
    monkeypatch.setattr(devmode, "set_mode", lambda updates, **kw: mode_sets.append(updates) or {})
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await app.workers.wait_for_complete()  # the live-agent lookup runs on a worker
        await pilot.pause()
        assert isinstance(app.screen, tui.ConfirmScreen)
        await pilot.click("#cf-no")  # the Cancel Button, not the n/esc binding
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not isinstance(app.screen, tui.ConfirmScreen)
        assert downs == [] and mode_sets == []


async def test_devbox_stop_names_the_live_agents_it_would_kill(monkeypatch):
    # The lookup (a `podman exec` into the box) runs on a worker, then the dialog names them.
    from foldyard import agents

    asked: list[str] = []
    live = [agents.Session("claude-3f2c9a1e", "", "claude", "", "", 0, True, None)]
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces_feat_box_up)
    monkeypatch.setattr(agents, "live_in_workspace", lambda project: asked.append(project) or live)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, tui.ConfirmScreen)
        body = str(app.screen.query_one("#cf-body", tui.Static).render())
        assert "1 agent session(s) still running" in body and "claude-3f2c9a1e" in body
        assert asked == [_two_workspaces_feat_box_up()[1]["project"]]
        await pilot.press("escape")


async def test_a_superseded_stop_lookup_never_opens_a_second_dialog(monkeypatch):
    # `d` twice while the first lookup is still in its `podman exec`: the first worker is only
    # marked cancelled (a thread can't be interrupted), and must not stack its dialog too.
    import threading

    from foldyard import agents

    started, release = threading.Event(), threading.Event()
    calls: list[int] = []

    def lookup(project):
        calls.append(1)
        if len(calls) == 1:
            started.set()
            release.wait(10)  # the first lookup is slow
        return []

    monkeypatch.setattr(devmode, "workspaces", _two_workspaces_feat_box_up)
    monkeypatch.setattr(agents, "live_in_workspace", lookup)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        for _ in range(
            100
        ):  # the first lookup must be RUNNING before the second press supersedes it
            if started.is_set():
                break
            await pilot.pause(0.02)
        assert started.is_set()
        await pilot.press("d")  # supersedes the first, which is still blocked
        for _ in range(50):
            if isinstance(app.screen, tui.ConfirmScreen):
                break
            await pilot.pause(0.05)
        release.set()  # now the stale lookup finishes
        await app.workers.wait_for_complete()
        await pilot.pause()
        dialogs = [s for s in app.screen_stack if isinstance(s, tui.ConfirmScreen)]
        assert len(calls) == 2 and len(dialogs) == 1
        await pilot.press("escape")


async def test_a_start_supersedes_a_stop_lookup_still_in_flight(monkeypatch):
    # `d` on a running box (its lookup still in its `podman exec`), then `d` on a STOPPED one: that
    # start must not get the first box's stop question popping up over it once the lookup returns.
    import threading

    from foldyard import agents

    started, release = threading.Event(), threading.Event()

    def lookup(project):
        started.set()
        release.wait(10)
        return []

    ups: list[str] = []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces_feat_box_up)
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _CleanDrift())  # adopted: no modal
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, ""))
    monkeypatch.setattr(agents, "live_in_workspace", lookup)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1  # feat: box up
        await pilot.pause()
        await pilot.press("d")
        for _ in range(100):
            if started.is_set():
                break
            await pilot.pause(0.02)
        assert started.is_set()
        lv.index = 0  # main: no box
        await pilot.pause()
        await pilot.press("d")  # the start path
        await pilot.pause()
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not any(isinstance(s, tui.ConfirmScreen) for s in app.screen_stack)
        assert ups == ["main"], ups  # …and the start it superseded the lookup for did happen


async def test_machine_stop_asks_for_confirmation(monkeypatch):
    # Stopping the machine takes every workspace down at once → confirm; cancel is a no-op.
    toggled: list[bool] = []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "machine_state", lambda: "running")
    monkeypatch.setattr(devmode, "machine_toggle", lambda: toggled.append(True) or (0, "stopped"))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 0
        await pilot.pause()
        await pilot.press("s")
        assert isinstance(app.screen, tui.ConfirmScreen)
        await pilot.press("escape")  # decline → nothing stopped
        await pilot.pause()
        assert toggled == []
        await pilot.press("s")
        assert isinstance(app.screen, tui.ConfirmScreen)
        await pilot.press("y")  # confirm → the toggle runs
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert toggled == [True]


class _PanelPlugin(plugins.Plugin):
    """A third-party plugin contributing one data-only TUI panel — proves the TUI renders
    plugin panels generically (it never names github / the Network Log)."""

    name = "demo-panel"

    def tui_panels(self):
        return [
            plugins.TuiPanel(
                id="demo",
                title="Demo Panel",
                columns=("k", "v"),
                refresh=lambda: plugins.PanelData("the summary", [("a", "1"), ("b", "2")]),
            )
        ]


async def test_plugin_panel_is_rendered_navigated_and_focused(monkeypatch):
    monkeypatch.setattr(tui, "registry", lambda: _panel_registry(_PanelPlugin()))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        # the panel slots between Mode and Doctor — purely from the hook, no hardcoding
        assert app._pane_ids() == ["tab-mode", "tab-demo", "tab-doctor"]
        await pilot.press("right")  # mode → the plugin panel
        assert app.query_one(tui.TabbedContent).active == "tab-demo"
        # rendered from PanelData: the table rows + the summary line
        assert app.query_one("#demo-table", tui.DataTable).row_count == 2
        assert "the summary" in _text(app.query_one("#demo-summary", tui.Static))
        await pilot.press("down")  # ↓ enters the panel → its table takes focus
        assert _fid(app) == "demo-table"


async def test_a_table_panel_redraws_a_row_that_changed_in_place(monkeypatch):
    # Same row count, new content (a stamp gains its date at midnight): redrawn. Unchanged rows
    # are left alone, so an idle tick keeps the cursor.
    rows = [("a", "23:59:00"), ("b", "1")]

    class _Changing(_PanelPlugin):
        def tui_panels(self):
            return [
                plugins.TuiPanel(
                    id="demo",
                    title="Demo Panel",
                    columns=("k", "v"),
                    refresh=lambda: plugins.PanelData("the summary", list(rows)),
                )
            ]

    monkeypatch.setattr(tui, "registry", lambda: _panel_registry(_Changing()))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        table = app.query_one("#demo-table", tui.DataTable)
        app.refresh_panels()
        assert table.get_row_at(0) == ["a", "23:59:00"]
        table.move_cursor(row=1)
        app.refresh_panels()
        assert table.cursor_row == 1  # nothing changed: not redrawn
        rows[0] = ("a", "2026-11-11 23:59:00")
        app.refresh_panels()
        assert table.row_count == 2
        assert table.get_row_at(0) == ["a", "2026-11-11 23:59:00"]


async def test_a_redrawn_table_keeps_the_readers_cursor_and_scroll(monkeypatch):
    # A capped log (the GCP Tokens panel holds 200) redraws on every new entry with the count the
    # same: someone reading far down stays there, not sent back to the top each time.
    rows = [(f"r{i}", str(i)) for i in range(200)]

    class _Long(_PanelPlugin):
        def tui_panels(self):
            return [
                plugins.TuiPanel(
                    id="demo",
                    title="Demo Panel",
                    columns=("k", "v"),
                    refresh=lambda: plugins.PanelData("the summary", list(rows)),
                )
            ]

    monkeypatch.setattr(tui, "registry", lambda: _panel_registry(_Long()))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        await pilot.press("right")  # onto the panel, so the table is laid out
        await pilot.pause()
        table = app.query_one("#demo-table", tui.DataTable)
        table.move_cursor(row=120)
        # Scrolled on its own, so the cursor sits mid-view: a cursor scrolled back into view lands
        # elsewhere, and only the restored scroll matches.
        table.scroll_to(y=110, animate=False)
        await pilot.pause()
        top = table.scroll_y
        assert top == 110
        rows.insert(0, ("new", "x"))
        rows.pop()
        app.refresh_panels()
        await pilot.pause()
        assert table.get_row_at(0) == ["new", "x"]
        assert table.cursor_row == 120
        assert table.scroll_y == top


class _TreePanelPlugin(plugins.Plugin):
    """A plugin contributing a TREE-kind panel — proves the TUI renders grouped, collapsible
    panels generically (the Network Log is one). The refresh is swappable so a test can change the
    data and assert the rebuild + expand-state preservation."""

    name = "tree-panel"

    def __init__(self, data_fn) -> None:
        self._data_fn = data_fn

    def tui_panels(self):
        return [
            plugins.TuiPanel(
                id="tree", title="Tree Panel", columns=(), refresh=self._data_fn, kind="tree"
            )
        ]


async def test_tree_panel_renders_groups_summary_and_focus(monkeypatch):
    data = plugins.PanelTree(
        summary="2 hosts",
        groups=[
            plugins.PanelGroup(key="a.com", label="[b]a.com[/b] 2", children=["r1", "r2"]),
            plugins.PanelGroup(key="b.com", label="[b]b.com[/b] 1", children=["r3"]),
        ],
    )
    monkeypatch.setattr(tui, "registry", lambda: _panel_registry(_TreePanelPlugin(lambda: data)))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        tree = app.query_one("#tree-tree", tui.Tree)
        # two top-level group nodes, keyed by host, each with its children
        assert [n.data for n in tree.root.children] == ["a.com", "b.com"]
        assert len(tree.root.children[0].children) == 2
        assert "2 hosts" in _text(app.query_one("#tree-summary", tui.Static))
        await pilot.press("right")  # mode → the tree panel
        await pilot.press("down")  # ↓ enters → the tree takes focus
        assert _fid(app) == "tree-tree"


async def test_tree_panel_preserves_expand_state_across_a_rebuild(monkeypatch):
    # The data grows (a.com gains a request) → the tree rebuilds; the group the user expanded must
    # stay expanded (keyed by host), while an unchanged tick must not touch the tree at all.
    state = {
        "data": plugins.PanelTree(
            summary="s", groups=[plugins.PanelGroup(key="a.com", label="a.com", children=["r1"])]
        )
    }
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_TreePanelPlugin(lambda: state["data"]))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        tree = app.query_one("#tree-tree", tui.Tree)
        tree.root.children[0].expand()  # user opens the a.com group
        assert tree.root.children[0].is_expanded
        # grow a.com's children → signature changes → rebuild
        state["data"] = plugins.PanelTree(
            summary="s",
            groups=[plugins.PanelGroup(key="a.com", label="a.com", children=["r1", "r2"])],
        )
        app.refresh_panels()
        assert len(tree.root.children[0].children) == 2
        assert tree.root.children[0].is_expanded  # expand state survived the rebuild


def _capped(key: str, requests: int, newest: str) -> plugins.PanelGroup:
    # A host past the Network Log's row cap: always the same number of children however much
    # traffic it gets — its label and its rows change, its child count doesn't.
    return plugins.PanelGroup(
        key=key,
        label=f"{key}  {requests} req",
        children=[newest, *(f"r{i}" for i in range(49)), f"… {requests - 50} earlier"],
    )


async def test_tree_panel_updates_a_capped_group_whose_child_count_holds(monkeypatch):
    # The rebuild used to key on (group, child count) only, so once every host was capped and the
    # order held, the panel froze at its first paint: tallies, newest rows, "N earlier" and all.
    state = {"data": plugins.PanelTree(summary="s", groups=[_capped("a.com", 60, "GET /1")])}
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_TreePanelPlugin(lambda: state["data"]))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        tree = app.query_one("#tree-tree", tui.Tree)
        state["data"] = plugins.PanelTree(summary="s", groups=[_capped("a.com", 61, "GET /2")])
        app.refresh_panels()
        group = tree.root.children[0]
        assert "61 req" in str(group.label)
        assert str(group.children[0].label) == "GET /2"
        assert str(group.children[-1].label) == "… 11 earlier"


async def test_tree_panel_keeps_the_cursor_on_its_host_across_refreshes(monkeypatch):
    # Traffic changes the panel every second; the operator must be able to rest the cursor on a
    # host long enough to press `a`. A label-only change keeps every node; a reorder rebuilds and
    # puts the cursor back on the same host.
    state = {
        "data": plugins.PanelTree(
            summary="s", groups=[_capped("a.com", 60, "x"), _capped("b.com", 60, "y")]
        )
    }
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_TreePanelPlugin(lambda: state["data"]))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        tree = app.query_one("#tree-tree", tui.Tree)
        tree.focus()
        tree.cursor_line = 1  # b.com
        await pilot.pause()
        assert tree.cursor_node is not None and tree.cursor_node.data == "b.com"
        state["data"] = plugins.PanelTree(
            summary="s", groups=[_capped("a.com", 61, "x2"), _capped("b.com", 62, "y2")]
        )
        app.refresh_panels()
        await pilot.pause()
        assert tree.cursor_node is not None and tree.cursor_node.data == "b.com"
        state["data"] = plugins.PanelTree(
            summary="s", groups=[_capped("b.com", 63, "y3"), _capped("a.com", 61, "x2")]
        )
        app.refresh_panels()
        await pilot.pause()
        assert tree.cursor_node is not None and tree.cursor_node.data == "b.com"


class _NetworkPanelPlugin(plugins.Plugin):
    """A tree panel with the Network Log's id, so the allow-host action (which keys off
    `#network-tree` / `tab-network`) has its real target to drive in the pilot."""

    name = "net-demo"

    def __init__(self, data_fn) -> None:
        self._data_fn = data_fn

    def tui_panels(self):
        return [
            plugins.TuiPanel(
                id="network", title="Network Log", columns=(), refresh=self._data_fn, kind="tree"
            )
        ]


def _blocked_tree():
    return plugins.PanelTree(
        summary="1 blocked",
        groups=[
            plugins.PanelGroup(
                key="evil.example.com",
                label="[b]evil.example.com[/b] · ⛔ 1 blocked",
                children=["⛔ blocked by the egress wall"],
            )
        ],
    )


async def test_allow_host_action_is_gated_to_the_network_tab(monkeypatch):
    # `a` (allow host) is meaningful only on the Network Log tab — check_action hides it elsewhere.
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        assert app.query_one(tui.TabbedContent).active == "tab-mode"
        assert app.check_action("allow_host", ()) is False  # hidden off the network tab
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        assert app.check_action("allow_host", ()) is True  # shown on it


async def test_allow_host_grants_the_picked_level(monkeypatch):
    # Focus a blocked host in the Network Log, press `a`, pick `permanent` → allowlist.grant runs
    # in a worker with that host + level. The grant is stubbed (the real one writes Mac state).
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    grants: list[tuple[str, str]] = []
    monkeypatch.setattr(tui.allowlist, "grant", lambda host, level: grants.append((host, level)))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        tree = app.query_one("#network-tree", tui.Tree)
        tree.focus()
        tree.cursor_line = 0  # the first host group node
        await pilot.pause()
        assert tree.cursor_node is not None and tree.cursor_node.data == "evil.example.com"
        await pilot.press("a")  # open the level picker
        await pilot.pause()
        assert isinstance(app.screen, tui.AllowHostScreen)
        await pilot.press("p")  # permanent
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert grants == [("evil.example.com", "permanent")]


async def test_allow_host_never_grants_a_local_address_from_a_keypress(monkeypatch):
    # A refused 127.0.0.1:<port> row in the Network Log: `a` opens no picker and grants nothing —
    # a local grant opens a service on your computer to the box, so it takes the typed command.
    def local_tree():
        return plugins.PanelTree(
            summary="1 blocked",
            groups=[
                plugins.PanelGroup(
                    key="127.0.0.1:8123",
                    label="[b]127.0.0.1:8123[/b] · ⛔ 1 blocked",
                    children=["⛔ a local address"],
                )
            ],
        )

    monkeypatch.setattr(tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(local_tree)))
    grants: list = []
    monkeypatch.setattr(tui.allowlist, "grant", lambda host, level: grants.append((host, level)))
    notes: list[str] = []
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        monkeypatch.setattr(app, "notify", lambda msg, **kw: notes.append(str(msg)))
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        tree = app.query_one("#network-tree", tui.Tree)
        tree.focus()
        tree.cursor_line = 0
        await pilot.pause()
        assert tree.cursor_node is not None and tree.cursor_node.data == "127.0.0.1:8123"
        await pilot.press("a")
        await pilot.pause()
        assert not isinstance(app.screen, tui.AllowHostScreen)
        await app.workers.wait_for_complete()
        assert grants == []
        assert any("`fy allow add 127.0.0.1:8123`" in n for n in notes)


async def test_allow_host_picker_cancels_without_granting(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    grants: list = []
    monkeypatch.setattr(tui.allowlist, "grant", lambda host, level: grants.append((host, level)))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        tree = app.query_one("#network-tree", tui.Tree)
        tree.focus()
        tree.cursor_line = 0
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        await pilot.press("escape")  # cancel → no grant
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert grants == []


_ZIP = "/chrome-for-testing-public/156.0.8078.4/linux-arm64/chrome-linux-arm64.zip"
_GCS = "storage.googleapis.com"


def _request_tree(rows: list[dict] | None = None):
    """A Network Log host with request rows on its leaves, as the proxy plugin hands them over."""
    rows = rows or [
        {"ts": "t2", "method": "GET", "host": _GCS, "path": _ZIP, "status": 403, "blocked": True},
        {"ts": "t1", "method": "CONNECT", "host": _GCS, "path": "", "blocked": True},
    ]
    return plugins.PanelTree(
        summary="2 blocked",
        groups=[
            plugins.PanelGroup(
                key=_GCS,
                label=f"[b]{_GCS}[/b] · ⛔ 2 blocked",
                children=[f"{r['method']} {r['path']}" for r in rows] + ["… 3 earlier"],
                rows=[*rows, None],
            )
        ],
    )


async def _on_network_leaf(pilot, line: int):
    """Open the Network Log, expand the first host and put the cursor on tree line ``line``."""
    app = cast(tui.DevModeTui, pilot.app)
    app.query_one(tui.TabbedContent).active = "tab-network"
    await pilot.pause()
    tree = app.query_one("#network-tree", tui.Tree)
    tree.focus()
    host = tree.root.children[0]
    host.expand()
    # Shown once the host's first row has a line of its own (-1 until the tree renders it).
    await _until(
        pilot, lambda: app.focused is tree and bool(host.children) and host.children[0].line >= 0
    )
    tree.cursor_line = line
    await _until(pilot, lambda: tree.cursor_node is not None and tree.cursor_node.line == line)
    return app, tree


async def test_allow_on_a_request_offers_its_paths_then_grants_the_one_picked(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_request_tree))
    )
    grants: list[tuple[str, str]] = []
    monkeypatch.setattr(tui.allowlist, "grant", lambda host, level: grants.append((host, level)))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app, tree = await _on_network_leaf(pilot, 1)  # the GET under the host
        assert tree.cursor_node is not None
        assert cast(dict, tree.cursor_node.data)["path"] == _ZIP
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, tui.GrantScopeScreen)
        assert app.screen.scopes[0] == f"{_GCS}/chrome-for-testing-public/"
        assert app.screen.scopes[-1] == f"{_GCS}{_ZIP}"
        await pilot.press("enter")  # the first: the bucket, as the proxy's 403 suggests
        await pilot.pause()
        assert isinstance(app.screen, tui.AllowHostScreen)
        assert app.screen.host == f"{_GCS}/chrome-for-testing-public/"
        await pilot.press("o")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert grants == [(f"{_GCS}/chrome-for-testing-public/", "once")]


async def test_the_scope_picker_still_offers_the_whole_host(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_request_tree))
    )
    grants: list[tuple[str, str]] = []
    monkeypatch.setattr(tui.allowlist, "grant", lambda host, level: grants.append((host, level)))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app, _tree = await _on_network_leaf(pilot, 1)
        await pilot.press("a")
        await pilot.pause()
        await pilot.press("h")
        await pilot.pause()
        assert isinstance(app.screen, tui.AllowHostScreen) and app.screen.host == _GCS
        await pilot.press("s")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert grants == [(_GCS, "session")]


@pytest.mark.parametrize("line", [2, 3])  # the CONNECT row (no path read), the "earlier" note
async def test_allow_on_a_request_with_no_path_to_grant_offers_its_host(monkeypatch, line):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_request_tree))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app, _tree = await _on_network_leaf(pilot, line)
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, tui.AllowHostScreen) and app.screen.host == _GCS


async def test_a_relabelled_leaf_carries_its_new_row(monkeypatch):
    # The panel refreshes in place while the line count holds: each leaf's row must follow its
    # line, or `a`/`l` would act on the request that USED to be there.
    state: dict[str, list[dict] | None] = {"rows": None}
    monkeypatch.setattr(
        tui,
        "registry",
        lambda: _panel_registry(_NetworkPanelPlugin(lambda: _request_tree(state["rows"]))),
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app, tree = await _on_network_leaf(pilot, 1)
        state["rows"] = [
            {"ts": "t3", "method": "GET", "host": _GCS, "path": "/new/x", "blocked": True},
            {"ts": "t2", "method": "GET", "host": _GCS, "path": _ZIP, "blocked": True},
        ]
        app.refresh_panels()
        await pilot.pause()
        assert tree.cursor_node is not None
        assert cast(dict, tree.cursor_node.data)["path"] == "/new/x"


async def test_copy_takes_a_request_or_a_hosts_rows_as_json(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_request_tree))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        assert cast(tui.DevModeTui, pilot.app).check_action("copy_row", ()) is False  # off-tab
        app, tree = await _on_network_leaf(pilot, 1)
        copied: list[str] = []
        monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
        assert app.check_action("copy_row", ()) is True
        await pilot.press("l")
        await pilot.pause()
        assert json.loads(copied[-1])["path"] == _ZIP
        tree.cursor_line = 0  # the host
        await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        assert [r["method"] for r in json.loads(copied[-1])] == ["GET", "CONNECT"]


def _footer(app) -> dict[str, str]:
    """What the footer SHOWS right now, key → its label: the rendered keys, so a cursor move
    that changed the bindings but never repainted the footer fails too. Empty while it repaints:
    Textual removes the old keys before it adds the new ones (under the footer's lock), and a key
    missing only for that moment isn't one the row doesn't have (the flake of 2026-11-23). So wait
    for a key that should be THERE."""
    if app.query_one(tui.Footer).lock.is_locked:
        return {}
    return {str(k.key): str(k.description) for k in app.query("FooterKey")}


async def test_the_footer_names_what_each_key_does_on_the_row_under_the_cursor(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_request_tree))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app, tree = await _on_network_leaf(pilot, 1)  # a refused GET with a path to grant
        await _until(pilot, lambda: _footer(app).get("a") == "allow path…")
        footer = _footer(app)
        assert footer["a"] == "allow path…" and footer["l"] == "copy log row" and "x" not in footer
        for line, a in ((0, "allow host"), (2, "allow host")):  # the host; the CONNECT row
            # Each reached from the GET, whose footer differs: going from the host straight to
            # the CONNECT row changes nothing a wait could see, so it read the host's footer.
            tree.cursor_line = 1
            await _until(pilot, lambda: _footer(app).get("a") == "allow path…")
            tree.cursor_line = line
            await _until(pilot, lambda a=a: _footer(app).get("a") == a)
            footer = _footer(app)
            assert footer["a"] == a and footer["l"] == "copy log row", line
        tree.cursor_line = 3  # the "… earlier" note: nothing to copy, its host still to allow
        await _until(pilot, lambda: (f := _footer(app)).get("a") == "allow host" and "l" not in f)
        footer = _footer(app)
        assert footer["a"] == "allow host" and "l" not in footer


def test_copied_json_is_printable_ascii_whatever_the_box_wrote():
    # A row's text is box-written; json.dumps escapes control and non-ASCII characters, so
    # nothing reaches the clipboard that a terminal or an editor would act on.
    row = {"path": "/x\x1b]52;c;ZXZpbA==\x07\u202e", "ua": "a\nb"}
    text = json.dumps(row, indent=2, sort_keys=True)
    assert all(c == "\n" or " " <= c <= "~" for c in text)


async def test_down_enters_grid_then_arrows_move_between_cells():
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.press("down")  # tab strip → first cell
        assert _focused_mode(pilot.app) == ("gcp", "off")
        await pilot.press("right")
        assert _focused_mode(pilot.app) == ("gcp", "logs")
        await pilot.press("down")  # next row (the storage axis now sits under gcp), same column
        assert _focused_mode(pilot.app) == ("storage", "staging")
        await pilot.press("up")
        assert _focused_mode(pilot.app) == ("gcp", "logs")


async def test_left_off_left_column_focuses_workspaces():
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.press("down")  # gcp-off
        await pilot.press("left")  # col 0 → workspace list
        assert isinstance(pilot.app.focused, tui.WorkspaceList)


async def test_workspace_refreshes_tolerate_a_detached_list():
    # The per-worktree binding (refresh_mode/refresh_panels/refresh_ws_hint) reads the SELECTED
    # workspace via query_one("#workspaces"). Those run on the async Highlighted handler and the
    # 1s/3s/5s timers, which can fire during startup (before compose mounts the list) or teardown
    # (after it's detached) — on a slow CI runner a stray tick then crashed the app with a
    # NoMatches. Simulate the detached window and assert every path is a no-op, not a crash.
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one("#workspaces", tui.WorkspaceList).remove()
        await pilot.pause()
        assert app.selected_workspace is None
        app.refresh_workspaces()  # each of these queried #workspaces unguarded before the fix
        app.refresh_ws_hint()
        app.refresh_mode()
        app.refresh_panels()


async def test_up_off_top_row_returns_to_tab_strip():
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.press("down")  # gcp-off (top row)
        await pilot.press("up")  # off the top → tab strip
        assert pilot.app.focused is None


async def test_right_edge_stays_put():
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.press("down", "left")  # into grid then to workspaces
        await pilot.press("right")  # workspaces → grid first cell
        await pilot.press("right", "right", "right", "right")  # past the last gcp cell
        assert _focused_mode(pilot.app) == ("gcp", "user")  # clamped, not wrapped/crashed


async def test_selected_status_describes_focused_mode():
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.press("down", "right")  # focus gcp-logs (not the active mode)
        await pilot.pause()
        row = next(r for r in pilot.app.query(tui.AxisRow) if r.axis == "gcp")
        status = _text(row.query_one(".axis-status", tui.Static))
        assert "logs" in status and ("enter to switch" in status or "active" in status)


async def test_shared_daemon_status_shown_only_when_active_and_down(monkeypatch):
    # Many axes ride the one egress-proxy; repeating its "● up" line under each was noise. An OFF
    # axis shows no daemon line; an ON axis whose daemon is up shows none either (the host-status
    # footer carries the healthy state); only an ON axis whose daemon is DOWN gets a warning.
    def mode_with(**over):
        m = dict(devmode.axis_defaults())  # each axis's own resting rung, not a blanket "off"
        m.update(over)
        return {"mode": m, "expires": {}}

    proxy_up = {"egress-proxy": {"up": True, "label": "x", "port": 8088}}
    proxy_down = {"egress-proxy": {"up": False, "label": "x", "port": 8088}}
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        cap = next(r for r in app.query(tui.AxisRow) if r.axis == "github")  # → egress-proxy

        def line() -> str:
            return _text(cap.query_one(".axis-status", tui.Static))

        monkeypatch.setattr(devmode, "read", lambda: mode_with())  # github off
        monkeypatch.setattr(devmode, "daemon_status", lambda mode: proxy_up)
        app.refresh_mode()
        assert "8088" not in line() and "up" not in line()  # off → no daemon line

        monkeypatch.setattr(devmode, "read", lambda: mode_with(github="on"))
        app.refresh_mode()
        assert "8088" not in line()  # on + up → still no per-axis line (footer covers it)

        monkeypatch.setattr(devmode, "daemon_status", lambda mode: proxy_down)
        app.refresh_mode()
        assert "DOWN" in line() and "8088" in line()  # on + down → actionable warning


async def test_blocked_daemon_shows_the_gates_reason_even_when_the_port_answers(monkeypatch):
    # The supervisor's published gate reason beats the port probe: a foreign listener answers,
    # so plain "up" would hide the problem; the axis line names the gate's own fix instead.
    def mode_with(**over):
        m = dict(devmode.axis_defaults())
        m.update(over)
        return {"mode": m, "expires": {}}

    blocked = {
        "egress-proxy": {
            "up": True,
            "label": "x",
            "port": 8088,
            "blocked": "can't bind :8088 — another process is listening",
        }
    }
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        cap = next(r for r in app.query(tui.AxisRow) if r.axis == "github")
        monkeypatch.setattr(devmode, "read", lambda: mode_with(github="on"))
        monkeypatch.setattr(devmode, "daemon_status", lambda mode: blocked)
        app.refresh_mode()
        line = _text(cap.query_one(".axis-status", tui.Static))
        assert "BLOCKED" in line and "another process is listening" in line
        assert "DOWN" not in line


async def test_an_armed_credential_shows_its_last_probed_scope(monkeypatch):
    # The same line `fy mode` prints under the switch (devmode.scope_summary), only while it's on.
    def mode_with(**over):
        m = dict(devmode.axis_defaults())
        m.update(over)
        return {"mode": m, "expires": {}}

    monkeypatch.setattr(
        devmode, "scope_summary", lambda axis: "issues:WRITE [all]" if axis == "github" else ""
    )
    monkeypatch.setattr(devmode, "daemon_status", lambda mode: {})
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        cap = next(r for r in app.query(tui.AxisRow) if r.axis == "github")
        monkeypatch.setattr(devmode, "read", lambda: mode_with())
        app.refresh_mode()
        assert "scope" not in _text(cap.query_one(".axis-status", tui.Static))
        monkeypatch.setattr(devmode, "read", lambda: mode_with(github="on"))
        app.refresh_mode()
        # verbatim, not markup — a bracket in it must survive
        assert "scope: issues:WRITE [all]" in _text(cap.query_one(".axis-status", tui.Static))


async def test_blocked_reason_is_rendered_verbatim_not_as_markup(monkeypatch):
    # The gate's reason is free text — an OSError's str carries `[Errno N]`, and a bracketed
    # fragment Rich would take for a tag must survive on both surfaces (the axis line and the
    # host-status footer) rather than vanish or raise a MarkupError mid-tick.
    def mode_with(**over):
        m = dict(devmode.axis_defaults())
        m.update(over)
        return {"mode": m, "expires": {}}

    reason = (
        "can't start: [Errno 2] No such file or directory: 'mitmdump' [/dim] (mitmproxy installed?)"
    )
    blocked = {"egress-proxy": {"up": False, "label": "x", "port": 8088, "blocked": reason}}
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        cap = next(r for r in app.query(tui.AxisRow) if r.axis == "github")
        monkeypatch.setattr(devmode, "read", lambda: mode_with(github="on"))
        monkeypatch.setattr(devmode, "daemon_status", lambda mode: blocked)
        app.refresh_mode()
        assert reason in _text(cap.query_one(".axis-status", tui.Static))
        app._render_host_status()
        assert reason in _text(app.query_one("#host-status", tui.Static))


async def test_banner_raises_degraded_capability_alongside_emergency(monkeypatch):
    # A probed-and-failing capability raises a banner line — same published claim `fy mode`
    # renders as ⚠ DEGRADED — and STACKS with the emergency-rung banner rather than replacing it.
    monkeypatch.setattr(
        devmode,
        "degraded_capabilities",
        lambda mode=None: [("gcp", "PAM lapsed — just gcp-elevate")],
    )
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        await pilot.pause()
        banner = _text(app.query_one("#banner", tui.Static))
        assert "gcp capability DEGRADED" in banner and "just gcp-elevate" in banner
        assert "EMERGENCY" not in banner

        # gcp=user is the emergency rung — both alarms must show at once.
        monkeypatch.setattr(
            devmode,
            "read",
            lambda: {"mode": {**devmode.axis_defaults(), "gcp": "user"}, "expires": {}},
        )
        app.refresh_mode()
        await pilot.pause()
        banner = _text(app.query_one("#banner", tui.Static))
        assert "EMERGENCY" in banner and "gcp capability DEGRADED" in banner


async def test_banner_clears_when_nothing_is_alarming():
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        # Default test world: offline mode, no published capability claims (tmp state file).
        assert _text(pilot.app.query_one("#banner", tui.Static)) == ""


# ── TUI: Mode tab axis grid (scroll region + responsive columns) ──────────────────────


async def test_mode_axes_live_in_their_own_scroll_region():
    # The axes (+ banner/hint/host-status) sit inside #mode-top, a VerticalScroll, so a tall axis
    # list scrolls instead of clipping the last axes or pushing the host-log off the bottom.
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = pilot.app
        grid = app.query_one("#mode-grid", tui.ModeGrid)
        assert app.query_one("#mode-top #mode-grid", tui.ModeGrid) is grid  # nested in the scroller
        assert isinstance(app.query_one("#mode-top"), tui.VerticalScroll)


@pytest.mark.parametrize("size,expected_cols", [((80, 24), 1), ((200, 40), 2)])
async def test_mode_grid_uses_two_columns_only_when_wide(size, expected_cols):
    # Narrow terminal → one column (so the existing single-column nav holds); wide → two columns to
    # use the horizontal space. The count is pushed to the CSS grid as well as tracked for nav.
    async with tui.DevModeTui().run_test(size=size) as pilot:
        await pilot.pause()
        grid = pilot.app.query_one("#mode-grid", tui.ModeGrid)
        assert grid.cols == expected_cols
        assert grid.styles.grid_size_columns == expected_cols


async def test_mode_grid_arrows_cross_columns_when_two_wide():
    # With two columns, ↓ steps a whole visual row (two axes down in DOM order), and →/← cross
    # between the side-by-side axes (off the left column's left edge still exits to the workspaces).
    axes = list(devmode.axes())
    assert len(axes) >= 3  # the Tangible config has 7 axes; this test needs at least two columns
    async with tui.DevModeTui().run_test(size=(200, 40)) as pilot:
        await pilot.pause()
        app = pilot.app
        assert app.query_one("#mode-grid", tui.ModeGrid).cols == 2
        await pilot.press("down")  # tab strip → first cell
        assert _focused_mode(app) == (axes[0], "off")
        await pilot.press("down")  # one visual row down = two axes on in DOM order
        assert _focused_mode(app) == (axes[2], devmode.axes()[axes[2]][0])
        # → off the right edge of a left-column axis crosses into its right-column neighbour…
        last0 = devmode.axes()[axes[0]][-1]
        _mode_button(app, axes[0], last0).focus()
        await pilot.press("right")
        assert _focused_mode(app) == (axes[1], devmode.axes()[axes[1]][0])
        # …and ← off its left edge lands back on the left-column axis's last button (not workspaces)
        await pilot.press("left")
        assert _focused_mode(app) == (axes[0], last0)


# ── TUI: responsive layout (detail pane fills, never overflows) ───────────────────────


@pytest.mark.parametrize("size", [(70, 24), (99, 26), (140, 30), (200, 40)])
async def test_detail_pane_fills_width_without_overflow(size):
    # Regression: TabbedContent had no explicit width, so it resolved to `auto` (its widest
    # content) and overran the right edge — its descendants then wrapped to an off-screen
    # width and looked truncated. It must fill exactly the columns left of the fixed-width
    # workspace list, at every terminal size, so wrapped text stays on screen.
    w, _ = size
    async with tui.DevModeTui().run_test(size=size) as pilot:
        await pilot.pause()
        ws = pilot.app.query_one("#workspaces", tui.WorkspaceList).region
        tabs = pilot.app.query_one(tui.TabbedContent).region
        # the pane starts where the list ends and stops exactly at the right edge — no overrun
        assert tabs.x == ws.right
        assert tabs.right == w
        # the long host-log placeholder (the text that overflowed in the wild) stays in bounds
        log = pilot.app.query_one("#host-log", tui.Static).region
        assert log.right <= w


# ── TUI: doctor rendering ───────────────────────────────────────────────────────────


async def test_doctor_render_survives_ansi_and_markup_in_detail(monkeypatch):
    monkeypatch.setattr(devmode, "doctor", _fixed_doctor)
    async with tui.DevModeTui().run_test() as pilot:
        # the startup deep run drives the (stubbed) doctor — there's no d/D shortcut anymore
        app = cast(tui.DevModeTui, pilot.app)
        await _until(
            pilot,
            lambda: (
                any(status == "ok" for status, _, _ in app._doctor_rows)
                and "denied" in _text(app.query_one("#doctor-out", tui.Static))
            ),
        )
        # No MarkupError raised, and the adversarial detail reached the row data and the
        # rendered Static (which the old markup-string render choked on).
        rows = app._doctor_rows
        assert any("[/red]" in detail for _, _, detail in rows)
        assert any(status == "ok" for status, _, _ in rows)
        out = _text(pilot.app.query_one("#doctor-out", tui.Static))
        assert "gcloud CLI" in out and "denied" in out


async def test_doctor_log_pane_shows_background_commands(monkeypatch):
    # The box doctor runs `<engine> info`; it should land in the Doctor log pane. Pin in_box
    # so we exercise that branch regardless of where the test runs (on the box DOCKER_HOST
    # makes it true; a plain CI runner would otherwise take the Mac-side gcloud/gh path and
    # never log "info"). Poll instead of a fixed pause — the background command can take a
    # beat on a slow CI runner. The startup deep run is the trigger (no d/D shortcut anymore;
    # the in-box doctor runs `<engine> info` in both fast and deep passes).
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    async with tui.DevModeTui().run_test() as pilot:
        log = ""
        for _ in range(60):  # up to ~6s
            await pilot.pause(0.1)
            log = _text(pilot.app.query_one("#doctor-log", tui.Static))
            if "$" in log and "info" in log:
                break
        assert "$" in log and "info" in log


def test_render_doctor_never_raises_on_adversarial_details():
    # Direct unit check of the renderer against strings that defeat markup escaping.
    evil = ["\x1b[31m red \x1b[0m", "[/cyan] stray", "a \\[b] c", "[123] [foo=bar]", ""]
    app = tui.DevModeTui()
    app._spin = 0
    app._doctor_header = "deep"
    glyphs = ("ok", "warn", "fail", "running")
    app._doctor_rows = [(glyphs[i % 4], f"check {i}", d) for i, d in enumerate(evil)]
    text = tui._doctor_text(app._doctor_header, app._doctor_rows, app._spin)
    rendered = str(text)
    assert "check 0" in rendered  # built a Text without raising
    assert "\x1b" not in rendered  # ANSI stripped even if it reaches the renderer


# ── TUI: new-worktree picker ────────────────────────────────────────────────────────


async def test_workspace_actions_fire_on_highlighted_card(monkeypatch):
    browsed, coded, toggled = [], [], []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "open_browser", lambda name: browsed.append(name) or (0, ""))
    monkeypatch.setattr(devmode, "open_code", lambda name: coded.append(name) or (0, ""))
    monkeypatch.setattr(devmode, "machine_toggle", lambda: toggled.append(True) or (0, "started"))
    # stopped → `s` starts the machine directly (only the STOP direction confirms first)
    monkeypatch.setattr(devmode, "machine_state", lambda: "stopped")
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        lst = pilot.app.query_one("#workspaces", tui.WorkspaceList)
        lst.focus()
        lst.index = 0  # the 'main' workspace card
        await pilot.pause()
        await pilot.press("b")
        await pilot.press("c")
        await pilot.press("s")
        await pilot.pause(0.2)
        assert browsed == ["main"] and coded == ["main"] and toggled == [True]


async def test_open_code_hidden_on_new_worktree_row():
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        lst = pilot.app.query_one("#workspaces", tui.WorkspaceList)
        lst.focus()
        lst.index = len(list(lst.children)) - 1  # the ＋ new worktree row
        await pilot.pause()
        # check_action hides the per-workspace actions there, but the machine toggle
        # (global) stays available
        assert lst.check_action("open_browser", ()) is False
        assert lst.check_action("open_code", ()) is False
        assert lst.check_action("toggle_devbox", ()) is False
        assert lst.check_action("toggle_machine", ()) is True


def test_workspace_card_shows_app_port():
    rendered = tui._render_ws(_two_workspaces()[1])
    assert "http://localhost:3007" in rendered.plain


async def test_new_worktree_card_is_last_and_opens_modal():
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        lv = pilot.app.query_one("#workspaces", tui.WorkspaceList)
        assert isinstance(list(lv.children)[-1], tui.NewWorktreeCard)


async def test_worktree_picker_filters_and_flags_new(monkeypatch):
    monkeypatch.setattr(devmode, "branches", lambda: ["main", "cross-service-e2e", "feature/x"])
    chosen: list = []
    async with tui.DevModeTui().run_test() as pilot:
        screen = tui.NewWorktreeScreen()
        pilot.app.push_screen(screen, lambda r: chosen.append(r))
        await pilot.pause()

        # type a substring → only matching branches listed
        for ch in "cross":
            await pilot.press(ch)
        await pilot.pause()
        items = list(screen.query_one("#wt-list", tui.ListView).children)
        assert len(items) == 1 and getattr(items[0], "branch", None) == "cross-service-e2e"
        assert "enter checks out" in _text(screen.query_one("#wt-hint", tui.Static))

        # enter checks out the highlighted existing branch (name = sanitised branch)
        await pilot.press("enter")
        await pilot.pause()
        assert chosen[-1] == ("cross-service-e2e", "cross-service-e2e")


async def test_worktree_picker_creates_new_branch_when_no_match(monkeypatch):
    monkeypatch.setattr(devmode, "branches", lambda: ["main", "feature/x"])
    chosen: list = []
    async with tui.DevModeTui().run_test() as pilot:
        screen = tui.NewWorktreeScreen()
        pilot.app.push_screen(screen, lambda r: chosen.append(r))
        await pilot.pause()
        for ch in "shiny/thing":
            await pilot.press(ch)
        await pilot.pause()
        assert "creates new branch" in _text(screen.query_one("#wt-hint", tui.Static))
        await pilot.press("enter")
        await pilot.pause()
        # slashes in the branch become dashes in the worktree dir name
        assert chosen[-1] == ("shiny-thing", "shiny/thing")


async def test_worktree_picker_cancel_returns_none(monkeypatch):
    monkeypatch.setattr(devmode, "branches", lambda: ["main"])
    chosen: list = []
    async with tui.DevModeTui().run_test() as pilot:
        pilot.app.push_screen(tui.NewWorktreeScreen(), lambda r: chosen.append(r))
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert chosen[-1] is None


# ── secret capture at the mode change (the modal twin of the CLI prompt) ─────────────


def _unchanged_set_mode(record: list):
    def fake_set_mode(updates, ttl=None, reconcile=True, reconcile_sink=None):
        record.append(updates)
        sig = {"env": {}, "overlays": []}
        return {
            "mode": {},
            "expires": {},
            "prev_posture": sig,
            "new_posture": sig,
            "prev_profiles": "",
            "new_profiles": "",
        }

    return fake_set_mode


def _needs_token(monkeypatch, tmp_path):
    """github=on wants a `ghp_*` token that host.env lacks; every other flip wants nothing."""
    from foldyard.plugins import Secret

    host_env = tmp_path / "host.env"
    monkeypatch.setattr(config, "host_env_file", lambda: host_env)
    secret = Secret(var="GH_TOK", label="GitHub token", how="gh auth token", pattern="ghp_*")
    monkeypatch.setattr(
        devmode,
        "missing_secrets",
        lambda updates: [secret] if updates == {"github": "on"} else [],
    )
    return host_env


async def test_mode_button_prompts_for_a_missing_secret_before_applying(monkeypatch, tmp_path):
    # The TUI is the other host-side door to a posture change, and it cannot getpass — so the
    # same "secret first, then the flip" order runs through a modal. The flip waits on the paste.
    host_env = _needs_token(monkeypatch, tmp_path)
    sets: list = []
    monkeypatch.setattr(devmode, "set_mode", _unchanged_set_mode(sets))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        btn = _mode_button(app, "github", "on")
        app.on_button_pressed(tui.Button.Pressed(btn))
        await pilot.pause()
        assert isinstance(app.screen, tui.SecretScreen)
        assert sets == []  # not applied yet
        body = _text(app.screen.query_one("#sec-body", tui.Static))
        assert "gh auth token" in body  # the `how` hint, printed — never run
        for ch in "ghp_abc":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
    assert "GH_TOK=ghp_abc" in host_env.read_text()
    assert sets == [{"github": "on"}]


async def test_mode_button_secret_store_failure_is_reported_not_claimed(monkeypatch, tmp_path):
    # append_host_env propagates a permission failure; the modal must surface it and leave the
    # posture unchanged — never toast "stored … (0600)" over a paste that never landed.
    from foldyard import keyless

    host_env = _needs_token(monkeypatch, tmp_path)
    sets: list = []
    monkeypatch.setattr(devmode, "set_mode", _unchanged_set_mode(sets))

    def refuse(*_a, **_k):
        raise PermissionError("chmod refused")

    monkeypatch.setattr(keyless, "append_host_env", refuse)
    toasts: list[str] = []
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        monkeypatch.setattr(app, "notify", lambda msg, **_k: toasts.append(str(msg)))
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "github", "on")))
        await pilot.pause()
        for ch in "ghp_abc":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
    assert any("couldn't store GitHub token" in t and "chmod refused" in t for t in toasts)
    assert not any("stored" in t and "0600" in t for t in toasts)
    assert sets == [] and not host_env.exists()


async def test_mode_button_secret_cancel_leaves_the_posture_unchanged(monkeypatch, tmp_path):
    host_env = _needs_token(monkeypatch, tmp_path)
    sets: list = []
    monkeypatch.setattr(devmode, "set_mode", _unchanged_set_mode(sets))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "github", "on")))
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, tui.SecretScreen)
    assert sets == [] and not host_env.exists()


async def test_mode_button_secret_wrong_shape_stays_on_the_modal(monkeypatch, tmp_path):
    # Mirrors ensure_secret's "mismatch": nothing wrong-shaped reaches the minter, and the
    # operator gets to try again rather than being dropped back with a silent skip.
    host_env = _needs_token(monkeypatch, tmp_path)
    sets: list = []
    monkeypatch.setattr(devmode, "set_mode", _unchanged_set_mode(sets))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "github", "on")))
        await pilot.pause()
        for ch in "nope":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, tui.SecretScreen)
        assert "doesn't look like" in _text(app.screen.query_one("#sec-hint", tui.Static))
        assert not host_env.exists() and sets == []


async def test_mode_button_secret_takes_a_key_file_by_path(monkeypatch, tmp_path):
    # The modal is the TUI's door to the same capture as `fy mode`: a base64 secret's FILE, by its
    # path, read and encoded on the host — so the key itself never shows in any terminal.
    import base64

    from foldyard.plugins import Secret

    host_env = tmp_path / "host.env"
    monkeypatch.setattr(config, "host_env_file", lambda: host_env)
    pem = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"  # gitleaks:allow
    key = tmp_path / "app.private-key.pem"
    key.write_text(pem)
    secret = Secret(
        var="FY_INJECT_GITHUB",
        label="GitHub App private key (PEM)",
        pattern="*-----BEGIN *PRIVATE KEY-----?*-----END *PRIVATE KEY-----*",
        b64=True,
    )
    monkeypatch.setattr(
        devmode, "missing_secrets", lambda updates: [secret] if updates == {"github": "on"} else []
    )
    sets: list = []
    monkeypatch.setattr(devmode, "set_mode", _unchanged_set_mode(sets))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "github", "on")))
        await pilot.pause()
        assert isinstance(app.screen, tui.SecretScreen)
        assert "path" in _text(app.screen.query_one("#sec-body", tui.Static))
        app.screen.query_one("#sec-input", tui.Input).value = f"'{key}'"  # as a drag types it
        await pilot.press("enter")
        await pilot.pause()
    assert host_env.read_text() == f"FY_INJECT_GITHUB={base64.b64encode(pem.encode()).decode()}\n"
    assert sets == [{"github": "on"}]


async def test_secret_dialog_takes_a_drop_that_arrived_with_nothing_focused(monkeypatch, tmp_path):
    # Dragging a file in from another app (Finder) takes the terminal's focus with it: Textual
    # clears focus on AppBlur, and the drop's paste arrives BEFORE AppFocus restores it, so it
    # reached the screen, not the field, and was lost (seen live in macOS Terminal: a drag only
    # landed every few tries). The dialog has one field, so the paste goes there.
    import base64

    from textual import events

    from foldyard.plugins import Secret

    host_env = tmp_path / "host.env"
    monkeypatch.setattr(config, "host_env_file", lambda: host_env)
    pem = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"  # gitleaks:allow
    folder = tmp_path / "with space"
    folder.mkdir()
    key = folder / "app.private-key.pem"
    key.write_text(pem)
    secret = Secret(
        var="FY_INJECT_GITHUB",
        label="GitHub App private key (PEM)",
        pattern="*-----BEGIN *PRIVATE KEY-----?*-----END *PRIVATE KEY-----*",
        b64=True,
    )
    monkeypatch.setattr(
        devmode, "missing_secrets", lambda updates: [secret] if updates == {"github": "on"} else []
    )
    sets: list = []
    monkeypatch.setattr(devmode, "set_mode", _unchanged_set_mode(sets))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "github", "on")))
        await pilot.pause()
        assert isinstance(app.screen, tui.SecretScreen)
        app.screen.set_focus(None)  # what AppBlur did when the drag left for Finder
        dropped = str(key).replace(" ", "\\ ") + " "  # as Terminal.app pasted it
        app.post_message(events.Paste(dropped))
        await pilot.pause()
        field = app.screen.query_one("#sec-input", tui.Input)
        assert field.value == dropped and app.screen.focused is field  # once, and focused
        await pilot.press("enter")
        await pilot.pause()
    assert host_env.read_text() == f"FY_INJECT_GITHUB={base64.b64encode(pem.encode()).decode()}\n"
    assert sets == [{"github": "on"}]


async def test_secret_dialog_drop_replaces_a_selection_as_the_field_would():
    # The field's own paste replaces what's selected; a drop that arrived unfocused does the same,
    # so a selected half-entry isn't left glued to the front of the path.
    from textual import events

    from foldyard.plugins import Secret

    secret = Secret(var="FY_INJECT_GITHUB", label="GitHub App private key (PEM)", b64=True)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.push_screen(tui.SecretScreen(secret))
        await pilot.pause()
        field = app.screen.query_one("#sec-input", tui.Input)
        field.insert_text_at_cursor("half-typed")
        field.select_all()
        app.screen.set_focus(None)
        app.post_message(events.Paste("/keys/app.pem"))
        await pilot.pause()
        assert field.value == "/keys/app.pem"


_REAL_SET_MODE = devmode.set_mode  # captured before the autouse stub replaces it per test


async def test_mode_button_refuses_a_switch_overlapping_another_and_says_which(
    monkeypatch, tmp_path
):
    # The buttons go through the real set_mode, so its overlap refusal (ADR-0031 decision 4)
    # reaches the operator as a toast naming the other switch — and nothing is written.
    from pbt import clashing_pair

    reg = clashing_pair()
    state = tmp_path / "dev-mode.json"
    state.write_text('{"a": "on"}')
    monkeypatch.setattr(devmode, "registry", lambda: reg)
    monkeypatch.setattr(config, "mode_file", lambda: state)
    monkeypatch.setattr(config, "mirror_file", lambda: tmp_path / "mirror.json")
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    monkeypatch.setattr(devmode, "missing_secrets", lambda updates: [])
    monkeypatch.setattr(devmode, "set_mode", _REAL_SET_MODE)
    toasts: list[str] = []
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        monkeypatch.setattr(app, "notify", lambda msg, **_k: toasts.append(str(msg)))
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "b", "on")))
        await pilot.pause()
    assert any("a=on and b=on" in t and "`fy mode a=off`" in t for t in toasts)
    assert state.read_text() == '{"a": "on"}'


def _switch_world(monkeypatch, tmp_path, switches: Mapping[str, tuple[str, ...]]) -> list:
    """Bind a registry of just ``switches`` (name → levels) and stub the mode write; returns
    the list each button press's ``set_mode`` updates land in."""
    from pbt import Registry, Switch, SyntheticPlugin

    axes = [
        Switch(name=n, levels=levels, blurb=dict.fromkeys(levels, "-"))
        for n, levels in switches.items()
    ]
    cfg = config.Config(
        repo_root=config.repo_root(), worktree="", toml={"project": {"name": "generic"}}
    )
    reg = Registry([SyntheticPlugin(axes, [], ())], config=cfg)
    monkeypatch.setattr(devmode, "registry", lambda: reg)
    monkeypatch.setattr(config, "mode_file", lambda: tmp_path / "dev-mode.json")
    monkeypatch.setattr(config, "mirror_file", lambda: tmp_path / "mirror.json")
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    monkeypatch.setattr(devmode, "missing_secrets", lambda updates: [])
    sets: list = []
    monkeypatch.setattr(devmode, "set_mode", _unchanged_set_mode(sets))
    return sets


async def test_a_hyphenated_switchs_button_sets_that_switch(monkeypatch, tmp_path):
    # A button's id was "<switch>-<level>", so splitting it read `sanity-editor`'s off button as
    # switch `sanity`, level `editor-off` — refused. The button carries its switch and level.
    sets = _switch_world(
        monkeypatch, tmp_path, {"sanity": ("off", "on"), "sanity-editor": ("off", "on")}
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        for axis, value in (("sanity-editor", "on"), ("sanity-editor", "off"), ("sanity", "on")):
            app.on_button_pressed(tui.Button.Pressed(_mode_button(app, axis, value)))
            await pilot.pause()
    assert sets == [{"sanity-editor": "on"}, {"sanity-editor": "off"}, {"sanity": "on"}]


async def test_a_switch_named_outside_textuals_id_rules_still_shows_and_sets(monkeypatch, tmp_path):
    # `[[inject]] switch` only has to be printable, so `api.v2`, `a[b]` or `my api` is accepted
    # config; built into a button id it raised BadIdentifier and `fy tui` exited on start. The
    # buttons are found by the switch and level they carry, never by a selector.
    names = ("api.v2", "a[b]", "my api", "sanity")
    levels = ("off", "on.x", "on_x")  # one id if the odd characters were folded away
    sets = _switch_world(monkeypatch, tmp_path, dict.fromkeys(names, levels))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.refresh_mode()  # the per-tick lookup of each row's buttons
        rows = {r.axis: r for r in app.query(tui.AxisRow)}
        assert list(rows) == list(names)
        for row in rows.values():
            buttons = {b.value: b for b in row.query(tui.ModeButton)}
            assert list(buttons) == list(levels) and buttons["off"].variant == "success"
            app.on_button_pressed(tui.Button.Pressed(buttons["on.x"]))
            await pilot.pause()
        ids = [b.id for b in app.query(tui.ModeButton)]
        assert len(set(ids)) == len(ids)
    assert sets == [{n: "on.x"} for n in names]


async def test_a_switch_named_like_a_foldyard_widget_is_still_just_a_switch(monkeypatch, tmp_path):
    # A readable "<switch>-<level>" id can be one of foldyard's own: switch `fix` gave `fix-on`,
    # which the press handler took for a Doctor repair button (KeyError, and the app went down),
    # and `doctor`/`refresh` the Doctor tab's re-run. A mode button's id is never built from names.
    switches = {"fix": ("off", "on"), "doctor": ("off", "refresh"), "tab": ("off", "doctor")}
    sets = _switch_world(monkeypatch, tmp_path, switches)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        ours = {w.id for w in app.query("*") if w.id and not isinstance(w, tui.ModeButton)}
        assert not ours & {b.id for b in app.query(tui.ModeButton)}
        for axis, levels in switches.items():
            app.on_button_pressed(tui.Button.Pressed(_mode_button(app, axis, levels[1])))
            await pilot.pause()
    assert sets == [{axis: levels[1]} for axis, levels in switches.items()]


async def test_mode_button_secret_empty_paste_skips_and_applies(monkeypatch, tmp_path):
    # Mirrors ensure_secret's "empty": an operator who wants to arm now and paste later can.
    host_env = _needs_token(monkeypatch, tmp_path)
    sets: list = []
    monkeypatch.setattr(devmode, "set_mode", _unchanged_set_mode(sets))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "github", "on")))
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
    assert not host_env.exists() and sets == [{"github": "on"}]


async def test_mode_button_with_nothing_missing_applies_directly(monkeypatch, tmp_path):
    _needs_token(monkeypatch, tmp_path)
    sets: list = []
    monkeypatch.setattr(devmode, "set_mode", _unchanged_set_mode(sets))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "gcp", "logs")))
        await pilot.pause()
        assert not isinstance(app.screen, tui.SecretScreen)
    assert sets == [{"gcp": "logs"}]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-o", "asyncio_mode=auto", *sys.argv[1:]]))


# ── TUI: follow the terminal's system light/dark theme (OSC 11) ────────────────────────


@pytest.mark.parametrize(
    "reply,expected",
    [
        ("\x1b]11;rgb:0000/0000/0000\x1b\\", "textual-dark"),  # black bg → dark
        ("\x1b]11;rgb:ffff/ffff/ffff\x1b\\", "textual-light"),  # white bg → light
        ("\x1b]11;rgb:1e/1e/2e\x07", "textual-dark"),  # short hex, dim bg (BEL-terminated) → dark
        ("no osc reply here", None),  # unparseable → keep the default
    ],
)
def test_theme_for_osc11_maps_background_luminance(reply, expected):
    assert tui._theme_for_osc11(reply) == expected


def test_start_theme_is_adopted_on_mount():
    # The detected terminal theme is applied on mount (None ⇒ Textual's default is kept).
    assert tui.DevModeTui(start_theme=None)._start_theme is None
    assert tui.DevModeTui(start_theme="textual-light")._start_theme == "textual-light"


# ── TUI: doctor triggers (startup deep run + the tab's refresh button; no shortcuts) ────


async def test_doctor_shortcuts_are_gone_and_refresh_button_reruns_deep(monkeypatch):
    # The d/D app shortcuts are removed (d now belongs to the workspace list's dev-box toggle);
    # the Doctor tab's own ↻ deep refresh button is the manual trigger, always visible, running
    # the DEEP pass. The startup run still happens (that's runs[0]).
    runs: list[bool] = []

    def counting_doctor(deep=False):
        runs.append(deep)
        yield ("ok", "a check", "fine")

    monkeypatch.setattr(devmode, "doctor", counting_doctor)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        keys = {b.key if isinstance(b, tui.Binding) else b[0] for b in app.BINDINGS}
        assert "d" not in keys and "D" not in keys and "o" not in keys
        for _ in range(40):  # let the startup run land
            await pilot.pause(0.05)
            if runs:
                break
        assert runs == [True]
        btn = app.query_one("#doctor-refresh", tui.Button)
        assert btn.display  # unlike the fix buttons, never hidden
        app.on_button_pressed(tui.Button.Pressed(btn))
        for _ in range(40):
            await pilot.pause(0.05)
            if len(runs) == 2:
                break
        assert runs == [True, True]  # the button re-ran the deep pass


async def test_all_off_shortcut_is_gone(monkeypatch):
    # `o` used to reset every axis to its default — which would drop claude/codex keyless auth
    # out from under a live agent session. The binding AND the action are gone: pressing o on
    # the tab strip must write no mode at all.
    mode_sets: list[dict] = []
    monkeypatch.setattr(devmode, "set_mode", lambda updates, **kw: mode_sets.append(updates) or {})
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        assert not hasattr(app, "action_all_off")
        await pilot.press("o")
        await app.workers.wait_for_complete()
        assert mode_sets == []


# ── TUI: Doctor-tab one-click fixes ────────────────────────────────────────────────────


async def test_doctor_fix_button_shows_for_failing_check_and_runs(monkeypatch):
    # A doctor that fails the `mitmproxy` check (the proxy plugin contributes a fix for it).
    def failing_doctor(deep=False):
        yield ("fail", "mitmproxy", "missing — reinstall foldyard")

    ran: dict[str, list[str]] = {}

    def fake_run_stream(cmd, on_line, timeout=600.0):
        ran["cmd"] = cmd
        on_line("reinstalled foldyard")
        return 0

    monkeypatch.setattr(devmode, "doctor", failing_doctor)
    monkeypatch.setattr(devmode, "run_stream", fake_run_stream)
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        bid = next(b for b, f in app._fix_buttons.items() if f.check == "mitmproxy")
        # the startup (deep) doctor failed `mitmproxy` → its fix button becomes visible
        for _ in range(60):
            await pilot.pause(0.05)
            if app.query_one(f"#{bid}", tui.Button).display:
                break
        assert app.query_one(f"#{bid}", tui.Button).display is True
        # run the fix → run_stream is invoked with the install cmd; its output streams to the log
        app._run_fix(app._fix_buttons[bid])
        log = ""
        for _ in range(60):
            await pilot.pause(0.05)
            log = _text(app.query_one("#doctor-log", tui.Static))
            if "reinstalled foldyard" in log:
                break
        assert ran["cmd"][:3] == ["uv", "tool", "install"]
        assert "reinstall foldyard" in log and "reinstalled foldyard" in log


async def test_doctor_fix_button_hidden_when_check_passes(monkeypatch):
    # No failing check that a fix targets ⇒ every fix button stays hidden.
    def passing_doctor(deep=False):
        yield ("ok", "mitmproxy", "installed")

    monkeypatch.setattr(devmode, "doctor", passing_doctor)
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        for _ in range(40):
            await pilot.pause(0.05)
        assert all(not app.query_one(f"#{bid}", tui.Button).display for bid in app._fix_buttons)


async def test_doctor_fix_button_shows_for_warn_not_just_fail(monkeypatch):
    # A missing mitm CA is a WARN (○), not a fail — its 'generate CA' button must still appear.
    def warn_doctor(deep=False):
        yield ("warn", "mitm CA", "not generated yet — first `fy host` run creates it")

    monkeypatch.setattr(devmode, "doctor", warn_doctor)
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        bid = next(b for b, f in app._fix_buttons.items() if f.check == "mitm CA")
        shown = False
        for _ in range(60):
            await pilot.pause(0.05)
            if app.query_one(f"#{bid}", tui.Button).display:
                shown = True
                break
        assert shown, "the 'generate CA' button should show for a warn-status mitm CA check"


# ── TUI: host-daemon supervisor (status + log tail; NOT owned by the TUI) ──────────────


async def test_host_status_reflects_daemon_liveness(monkeypatch):
    # The TUI doesn't own the supervisor (it's launched by `fy up`) — it just reports whether
    # the daemons are up. No start/stop button exists anymore.
    monkeypatch.setattr(devmode, "daemon_status", lambda mode: {})
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        assert not app.query("#host-toggle")  # the start/stop button is gone
        app._render_host_status()
        # Per-workspace wording now: "none up" when this worktree's daemons are down.
        assert "none up" in _text(app.query_one("#host-status", tui.Static))

        monkeypatch.setattr(
            devmode,
            "daemon_status",
            lambda mode: {"egress-proxy": {"up": True, "label": "egress proxy", "port": 8088}},
        )
        app._render_host_status()
        status = _text(app.query_one("#host-status", tui.Static))
        assert "● up" in status
        # the daemon detail (port + which injectors ride it) lives here ONCE, not under every axis
        assert "egress proxy :8088" in status and "● up" in status


async def test_host_status_does_not_count_a_blocked_daemon_as_up(monkeypatch):
    # A blocked daemon's port answering is the foreign listener, not the supervisor serving: the
    # head must not say "● up" for a blocked-only workspace, while one healthy unblocked daemon
    # beside a blocked one still is.
    blocked = {"up": True, "label": "egress proxy", "port": 8088, "blocked": "port held"}
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        monkeypatch.setattr(devmode, "daemon_status", lambda mode: {"egress-proxy": blocked})
        app._render_host_status()
        status = _text(app.query_one("#host-status", tui.Static))
        assert "none up" in status and "BLOCKED — port held" in status

        healthy = {"up": True, "label": "gcp minter", "port": 8090}
        monkeypatch.setattr(
            devmode,
            "daemon_status",
            lambda mode: {"egress-proxy": blocked, "gcp-minter": healthy},
        )
        app._render_host_status()
        status = _text(app.query_one("#host-status", tui.Static))
        assert "host daemons for main: ● up" in status and "BLOCKED — port held" in status


async def test_host_log_pane_tails_the_supervisor_logfile(monkeypatch, tmp_path):
    # The pane tails host-supervisor.log (which the supervisor always writes) — so mitmproxy's
    # output is visible however the supervisor was started, not just when the TUI spawned it. It's
    # the PROJECT-level supervisor log (state_dir), not the per-worktree log_dir.
    monkeypatch.setattr(devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(tui.config, "supervisor_log_file", lambda: tmp_path / "host-supervisor.log")
    (tmp_path / "host-supervisor.log").write_text("[host] started egress-proxy (pid 5): capture\n")
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        app._render_host_log()
        assert "started egress-proxy" in _text(app.query_one("#host-log", tui.Static))


async def test_host_log_pane_follows_tail_only_when_at_bottom(monkeypatch, tmp_path):
    # The pane should pin to the newest line on refresh ONLY while the user is already at the
    # bottom. If they've scrolled up to read earlier lines, a refresh must leave them put — an
    # unconditional scroll_end on every tick made scrollback impossible.
    monkeypatch.setattr(devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(tui.config, "supervisor_log_file", lambda: tmp_path / "host-supervisor.log")
    log = tmp_path / "host-supervisor.log"
    log.write_text("".join(f"line {i}\n" for i in range(200)))
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        app._render_host_log()
        await pilot.pause()
        scroll = app.query_one("#host-log-wrap", tui.VerticalScroll)
        assert scroll.scroll_offset.y >= scroll.max_scroll_y - 1  # starts pinned to the bottom

        # User scrolls to the top, then more lines arrive and the pane refreshes.
        scroll.scroll_to(y=0, animate=False)
        await pilot.pause()
        log.write_text("".join(f"line {i}\n" for i in range(260)))
        app._render_host_log()
        await pilot.pause()
        assert scroll.scroll_offset.y == 0  # left where the user parked it — no jump to the end


async def test_host_log_pane_handles_a_missing_logfile(monkeypatch, tmp_path):
    monkeypatch.setattr(devmode, "daemon_status", lambda mode: {})
    # no host-supervisor.log present at the project-level path
    monkeypatch.setattr(tui.config, "supervisor_log_file", lambda: tmp_path / "host-supervisor.log")
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        app._render_host_log()
        assert "no supervisor log yet" in _text(app.query_one("#host-log", tui.Static))


# ── the Network Log's wall pane (grants + pending `[proxy] recommend` offers) ─────────


def _stub_wall(monkeypatch, pending=(), granted=(), enforcing=True, follows=()):
    monkeypatch.setattr(tui.allowlist, "pending_recommendations", lambda: list(pending))
    monkeypatch.setattr(tui.allowlist, "grants", lambda: list(granted))
    monkeypatch.setattr(tui.allowlist, "follow_grants", lambda: list(follows))
    monkeypatch.setattr(tui.allowlist, "default_deny", lambda: enforcing)


async def test_wall_pane_lists_pending_offers_before_grants(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    _stub_wall(
        monkeypatch,
        pending=[{"host": "unpkg.com", "why": "vis-timeline for browser tests"}],
        granted=[{"host": "pypi.org", "level": "permanent", "expires": None}],
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        table = app.query_one("#network-manage", tui.DataTable)
        assert table.row_count == 2
        assert app._manage_keys == [("rec", "unpkg.com"), ("grant", "pypi.org")]
        summary = _text(app.query_one("#network-manage-summary", tui.Static))
        assert "1 recommended pending" in summary and "1 granted" in summary


async def test_wall_pane_marks_a_build_only_grant(monkeypatch):
    # A grant made at the build gate covers image builds alone; listed like any other, the box's
    # refusal of that host read as a broken wall (2026-11-16).
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    _stub_wall(
        monkeypatch,
        granted=[
            {"host": "cdn.playwright.dev", "level": "permanent", "expires": None, "scope": "build"},
            {"host": "pypi.org", "level": "permanent", "expires": None, "scope": "runtime"},
            {"host": "unpkg.com", "level": "once", "expires": "2026-11-16T13:00:00+00:00",
             "scope": "build"},
        ],
    )  # fmt: skip
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        table = app.query_one("#network-manage", tui.DataTable)
        build, runtime, once = (str(table.get_row_at(i)[2]) for i in range(3))
        assert build == "for image builds only"
        assert runtime == ""
        assert once.startswith("for image builds only · expires ")


async def test_relevelling_a_build_only_grant_says_it_widens_to_the_box(monkeypatch):
    # `a` on a build-scoped grant replaces it with a runtime one (allowlist.grant): the picker
    # says so, rather than read as a change of level alone. A runtime grant's picker doesn't.
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    _stub_wall(
        monkeypatch,
        granted=[
            {"host": "cdn.playwright.dev", "level": "permanent", "expires": None, "scope": "build"},
            {"host": "pypi.org", "level": "permanent", "expires": None, "scope": "runtime"},
        ],
    )  # fmt: skip
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        table = app.query_one("#network-manage", tui.DataTable)
        table.focus()
        await pilot.pause()
        await pilot.press("a")  # row 0: the build-only grant
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, tui.AllowHostScreen)
        widens = _text(screen.query_one("#allow-widens", tui.Static))
        assert "image builds only" in widens and "lets the box reach it too" in widens
        await pilot.press("escape")
        await pilot.pause()
        table.move_cursor(row=1)
        await pilot.press("a")  # row 1: a runtime grant — nothing to say
        await pilot.pause()
        assert isinstance(app.screen, tui.AllowHostScreen)
        assert not app.screen.query("#allow-widens")


async def test_wall_pane_accepts_a_recommendation_via_the_level_picker(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    _stub_wall(monkeypatch, pending=[{"host": "unpkg.com", "why": "vis-timeline"}])
    grants: list[tuple[str, str]] = []
    monkeypatch.setattr(tui.allowlist, "grant", lambda host, level: grants.append((host, level)))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        app.query_one("#network-manage", tui.DataTable).focus()
        await pilot.pause()
        await pilot.press("a")  # on the wall pane: acts on the SELECTED row, not the tree
        await pilot.pause()
        assert isinstance(app.screen, tui.AllowHostScreen)
        await pilot.press("p")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert grants == [("unpkg.com", "permanent")]


async def test_wall_pane_x_declines_a_rec_and_revokes_a_grant(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    _stub_wall(
        monkeypatch,
        pending=[{"host": "unpkg.com", "why": ""}],
        granted=[{"host": "pypi.org", "level": "permanent", "expires": None}],
    )
    declined: list[str] = []
    revoked: list[str] = []
    monkeypatch.setattr(tui.allowlist, "decline", declined.append)
    monkeypatch.setattr(tui.allowlist, "revoke", revoked.append)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        table = app.query_one("#network-manage", tui.DataTable)
        table.focus()
        await pilot.pause()
        await pilot.press("x")  # row 0: the pending recommendation → decline
        await app.workers.wait_for_complete()
        table.move_cursor(row=1)
        await pilot.press("x")  # row 1: the grant → revoke
        await app.workers.wait_for_complete()
        assert declined == ["unpkg.com"] and revoked == ["pypi.org"]


async def test_wall_pane_grants_and_removes_a_follow_as_a_follow(monkeypatch):
    # A follow row's `a` makes a follow grant with its targets, never a path grant on its source,
    # and `x` takes the follow alone: a path grant on the same key is another decision.
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    source = "api.github.com/repos/o/r/actions/"
    targets = ["*.blob.core.windows.net/actions-results/"]
    _stub_wall(
        monkeypatch,
        pending=[{"host": source, "why": "CI logs", "redirects_to": targets}],
        follows=[{"source": "cdn.example.com/dl/", "to": ["objects.example.net"],
                  "level": "session", "expires": None}],
    )  # fmt: skip
    followed: list[tuple] = []
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tui.allowlist, "grant_follow", lambda s, t, level: followed.append((s, t, level))
    )
    monkeypatch.setattr(tui.allowlist, "grant", lambda *a: calls.append(("grant", a[0])))
    monkeypatch.setattr(tui.allowlist, "revoke", lambda h: calls.append(("revoke", h)))
    monkeypatch.setattr(tui.allowlist, "revoke_follow", lambda h: calls.append(("unfollow", h)))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        table = app.query_one("#network-manage", tui.DataTable)
        assert app._manage_keys == [("follow?", source), ("follow", "cdn.example.com/dl/")]
        assert "follow → *.blob.core.windows.net/actions-results/" in str(table.get_row_at(0)[2])
        table.focus()
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, tui.AllowHostScreen)
        assert "Follow redirects from" in _text(app.screen.query_one("#allow-title", tui.Static))
        await pilot.press("p")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert followed == [(source, targets, "permanent")] and calls == []
        table.move_cursor(row=1)
        await pilot.press("x")
        await app.workers.wait_for_complete()
        assert calls == [("unfollow", "cdn.example.com/dl/")]


async def test_wall_pane_grants_only_the_targets_a_recommendation_adds(monkeypatch):
    # As `fy allow sync` does: a follow recommendation that adds a target is answered for that
    # target alone, and the one already followed keeps its level (the row says it's held).
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    source = "api.github.com/repos/o/r/actions/"
    _stub_wall(
        monkeypatch,
        pending=[{"host": source, "why": "", "redirects_to": ["a.example.net", "b.example.net"]}],
    )
    monkeypatch.setattr(
        tui.allowlist, "unfollowed", lambda e: (["b.example.net"], ["a.example.net"])
    )
    followed: list[tuple] = []
    monkeypatch.setattr(
        tui.allowlist, "grant_follow", lambda s, t, level: followed.append((s, t, level))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        table = app.query_one("#network-manage", tui.DataTable)
        note = str(table.get_row_at(0)[2])
        assert "follow → b.example.net" in note and "already following a.example.net" in note
        table.focus()
        await pilot.press("a")
        await pilot.pause()
        await pilot.press("o")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert followed == [(source, ["b.example.net"], "once")]


async def test_a_follow_row_with_nothing_left_to_grant_never_becomes_a_path_grant(monkeypatch):
    # Another process followed the last target after the pane was drawn: the row is still a
    # follow, so `a` grants nothing — never the picker's path grant on the source.
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    source = "api.github.com/repos/o/r/actions/"
    _stub_wall(
        monkeypatch, pending=[{"host": source, "why": "", "redirects_to": ["a.example.net"]}]
    )
    monkeypatch.setattr(tui.allowlist, "unfollowed", lambda e: ([], ["a.example.net"]))
    calls: list = []
    monkeypatch.setattr(tui.allowlist, "grant", lambda *a: calls.append(("grant", a)))
    monkeypatch.setattr(tui.allowlist, "grant_follow", lambda *a: calls.append(("follow", a)))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        app.query_one("#network-manage", tui.DataTable).focus()
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert not isinstance(app.screen, tui.AllowHostScreen)
        await app.workers.wait_for_complete()
        assert calls == []


async def test_wall_pane_re_levels_every_target_of_a_follow_source(monkeypatch):
    # Targets granted at different levels are one row per level, but a source is one decision:
    # `a` on either row names (and re-levels) all of its targets, never only that row's.
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    source = "api.github.com/repos/o/r/actions/"
    _stub_wall(
        monkeypatch,
        follows=[
            {"source": source, "to": ["a.example.net"], "level": "permanent", "expires": None},
            {"source": source, "to": ["b.example.net"], "level": "session", "expires": None},
        ],
    )
    followed: list[tuple] = []
    monkeypatch.setattr(
        tui.allowlist, "grant_follow", lambda s, t, level: followed.append((s, t, level))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        table = app.query_one("#network-manage", tui.DataTable)
        assert app._manage_keys == [("follow", source), ("follow", source)]
        table.focus()
        table.move_cursor(row=1)
        await pilot.press("a")
        await pilot.pause()
        assert "a.example.net, b.example.net" in _text(
            app.screen.query_one("#allow-title", tui.Static)
        )
        await pilot.press("p")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert followed == [(source, ["a.example.net", "b.example.net"], "permanent")]


async def test_wall_pane_repaints_when_only_a_rows_kind_changed(monkeypatch):
    # The same text can belong to two kinds of row: an ordinary recommendation whose `why` reads
    # like a follow's, then a follow recommendation on the same source. The pane must take the new
    # kind, or `a` grants a path where a follow was asked for.
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    source = "cdn.example.com/dl/"
    _stub_wall(monkeypatch, pending=[{"host": source, "why": "follow → objects.example.net"}])
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        app.refresh_panels()
        assert app._manage_keys == [("rec", source)]
        _stub_wall(
            monkeypatch,
            pending=[{"host": source, "why": "", "redirects_to": ["objects.example.net"]}],
        )
        app.refresh_panels()
        assert app._manage_keys == [("follow?", source)]


async def test_x_is_gated_to_the_network_tab(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    _stub_wall(monkeypatch, pending=[{"host": "unpkg.com", "why": ""}])
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        assert app.check_action("wall_answer", ()) is False
        app.query_one(tui.TabbedContent).active = "tab-network"
        await pilot.pause()
        # On the tab, `x` is the wall pane's: shown while one of its rows is selected, and not
        # while the log tree has focus, where it would do nothing.
        tree = app.query_one("#network-tree", tui.Tree)
        tree.focus()
        await pilot.pause()
        assert app.check_action("wall_answer", ()) is False
        app.refresh_panels()
        app.query_one("#network-manage", tui.DataTable).focus()
        await pilot.pause()
        assert app.check_action("wall_answer", ()) is True


class _UnadoptedDrift(_CleanDrift):
    pinned_exists = False
    adopted = False
    label = "worktree feat"
    worktree = "feat"

    def diff_rows(self) -> list[configpin.DiffRow]:
        return []


async def test_unadopted_checkout_asks_in_a_modal_instead_of_hanging(monkeypatch):
    """`fy box up` inherits configpin's adopt gate, which prompts on a terminal. Under Textual
    stdin is still a TTY but nobody can answer it, so the prompt used to wedge the box start on
    any fresh worktree. Ask it here, where it CAN be answered — and don't start the box until it
    is, since the gate would only refuse."""
    ups, adopted = [], []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _UnadoptedDrift())
    monkeypatch.setattr(
        tui.configpin, "adopt", lambda cfg, **_kw: adopted.append(cfg) or _CleanDrift()
    )

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()

        assert isinstance(app.screen, tui.AdoptConfigScreen)
        assert ups == []  # nothing started while the question is open

        await pilot.press("a")
        await pilot.pause()
        assert len(adopted) == 1
        assert ups == ["feat"]


class _UnreadDrift(_UnadoptedDrift):
    refused: ClassVar[dict[str, str]] = {"foldyard.local.toml": "not a regular file"}
    unadoptable = refused

    def refused_note(self) -> str:
        return "foldyard.local.toml isn't read: not a regular file — not adoptable until fixed"


async def test_the_adopt_modal_offers_no_adopt_a_file_that_isnt_read_would_refuse(monkeypatch):
    adopted: list = []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _UnreadDrift())
    monkeypatch.setattr(tui.configpin, "adopt", lambda cfg, **_kw: adopted.append(cfg))

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
        assert isinstance(app.screen, tui.AdoptConfigScreen)
        shown = " ".join(_text(w) for w in app.screen.query(tui.Static))
        assert "isn't read: not a regular file" in shown
        assert "a adopt" not in shown

        await pilot.press("a")
        await pilot.pause()
        assert adopted == []
        assert isinstance(app.screen, tui.AdoptConfigScreen)  # still asking, not answered


async def test_the_adopt_modal_reopens_when_the_tree_changed_while_it_was_open(monkeypatch):
    """Pressing `a` adopts what the modal SHOWED, not whatever the checkout holds by then. When
    `configpin.adopt` refuses because the tree moved, the box must not start and the question is
    asked again over the new tree."""
    ups: list[str] = []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _UnadoptedDrift())

    def _stale(cfg, **_kw):
        raise configpin.ReviewStale("foldyard.toml changed since it was reviewed")

    monkeypatch.setattr(tui.configpin, "adopt", _stale)

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
        assert isinstance(app.screen, tui.AdoptConfigScreen)

        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, tui.AdoptConfigScreen)  # asked again, over the new tree
        assert ups == []


async def test_the_adopt_modal_shows_what_the_branch_changes_about_mains_config(monkeypatch):
    """The modal asks for a security decision, and on a first adoption it had nothing to show but
    a digest — while pointing at `fy config diff`, which refuses on an unadopted checkout. Show
    the diff against the config the host already runs for main, right where the answer is given."""
    base = configpin.Baseline(
        digest="deadbeefdeadbeef",
        rows=(
            ("header", "--- main-adopted/foldyard.toml"),
            ("hunk", "@@ [proxy] @@"),
            ("add", '+passthrough = ["evil.example"]'),
        ),
        identical=False,
    )
    ups, adopted = [], []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _UnadoptedDrift())
    monkeypatch.setattr(
        tui.configpin, "adopt", lambda cfg, **_kw: adopted.append(cfg) or _CleanDrift()
    )
    monkeypatch.setattr(tui.configpin, "main_baseline", lambda drift: base)

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()

        assert isinstance(app.screen, tui.AdoptConfigScreen)
        shown = "\n".join(_text(w) for w in app.screen.query(tui.Static))
        assert "the config the host runs for main" in shown
        assert 'passthrough = ["evil.example"]' in shown

        # The diff sits in a scroll pane, which takes focus (so ↑/↓ review a long branch) — the
        # answer keys still have to reach the screen's bindings past it.
        assert app.focused is app.screen.query_one("#adopt-diff")
        await pilot.press("a")
        await pilot.pause()
        assert len(adopted) == 1 and ups == ["feat"]


async def test_the_adopt_modal_styles_a_line_by_what_it_is_not_what_it_says(monkeypatch):
    """A line inside a multi-line string can read `++ tree/…`, which after its `+` looks like a
    file header. The modal styled lines by their text, so that addition was dimmed as framing;
    it is styled by the kind the diff gave it (configpin.diff_rows)."""
    prompt = '[claude]\nsystem_prompt = """\n{}\n"""\n'
    rows = configpin.diff_rows(
        {"foldyard.toml": prompt.format("-- adopted/foldyard.local.toml").encode()},
        {"foldyard.toml": prompt.format("++ tree/foldyard.local.toml").encode()},
        old="adopted",
        new="tree",
    )

    class _Spoofed(_UnadoptedDrift):
        label = "main"
        worktree = ""

        def diff_rows(self) -> list[configpin.DiffRow]:
            return rows

    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _Spoofed())
    monkeypatch.setattr(tui.configpin, "main_baseline", lambda drift: None)

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()

        assert isinstance(app.screen, tui.AdoptConfigScreen)
        shown = app.screen.query_one("#adopt-diff-body", tui.Static).render()
        assert isinstance(shown, tui.Content)
        styles = {shown.plain[sp.start : sp.end]: str(sp.style) for sp in shown.spans}
        assert styles["--- adopted/foldyard.toml"] == "dim"  # the real header
        assert styles["--- adopted/foldyard.local.toml"] == "red"
        assert styles["+++ tree/foldyard.local.toml"] == "green"


async def test_the_adopt_modals_diff_is_focused_so_a_long_one_can_be_scrolled(monkeypatch):
    """`DevModeTui` sets AUTO_FOCUS = None so the arrows drive its tab strip, which means a modal
    focuses something explicitly or nothing is focused at all. This one showed the config decision
    in a scroll pane and focused nothing, so ↑/↓/PageDown went nowhere and only the first
    screenful was reachable — on the one screen whose content has to be read in full before it's
    answered, and where a first adoption with no baseline renders the WHOLE config."""
    long_diff: list[configpin.DiffRow] = [
        ("header", "--- adopted/foldyard.toml"),
        ("header", "+++ tree/foldyard.toml"),
        *(("add", f'+host = "h{i}.example"') for i in range(200)),
    ]

    class _LongDrift(_UnadoptedDrift):
        label = "main"
        worktree = ""

        def diff_rows(self) -> list[configpin.DiffRow]:
            return long_diff

    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _LongDrift())
    monkeypatch.setattr(tui.configpin, "main_baseline", lambda drift: None)

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()

        assert isinstance(app.screen, tui.AdoptConfigScreen)
        pane = app.screen.query_one("#adopt-diff")
        assert app.focused is pane, "the diff pane must hold focus or the diff can't be scrolled"

        # And focus is worth something: the pane really does scroll off its first screenful.
        assert pane.max_scroll_y > 0, "expected the 200-line diff to overflow the modal"
        await pilot.press("pagedown")
        await pilot.pause()
        assert pane.scroll_target_y > 0


async def test_the_adopt_modal_still_answers_when_there_is_no_diff_to_focus(monkeypatch):
    """The no-diff path is unchanged: a worktree byte-identical to main's adopted copy renders no
    scroll pane at all, so there is nothing to focus — and a/i/esc are screen-level bindings that
    must keep working with focus nowhere."""
    ups, adopted = [], []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _UnadoptedDrift())  # no diff rows
    monkeypatch.setattr(
        tui.configpin, "adopt", lambda cfg, **_kw: adopted.append(cfg) or _CleanDrift()
    )
    monkeypatch.setattr(tui.configpin, "main_baseline", lambda drift: None)

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()

        assert isinstance(app.screen, tui.AdoptConfigScreen)
        assert not app.screen.query("#adopt-diff")
        await pilot.press("a")
        await pilot.pause()
        assert len(adopted) == 1 and ups == ["feat"]


async def test_the_adopt_modal_lists_the_config_when_there_is_no_baseline(monkeypatch):
    """A brand-new project has nothing adopted anywhere, so the modal falls back to the same
    commentless listing the terminal gate prints — never to a digest on its own."""

    class _NoBaseline(_UnadoptedDrift):
        label = "main"
        worktree = ""

        def diff_rows(self) -> list[configpin.DiffRow]:
            return [
                ("header", "--- adopted/foldyard.toml  (absent)"),
                ("header", "+++ tree/foldyard.toml"),
                ("add", "+[proxy]"),
            ]

    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _NoBaseline())
    monkeypatch.setattr(tui.configpin, "main_baseline", lambda drift: None)

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()

        shown = "\n".join(_text(w) for w in app.screen.query(tui.Static))
        assert "Everything it declares is below" in shown
        assert "+[proxy]" in shown


async def test_the_adopt_modal_survives_a_baseline_it_cannot_compute(monkeypatch):
    """Same rule as the gate's: the comparison decorates the decision, so its failure must leave
    the question askable rather than take the modal down with it."""
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _UnadoptedDrift())
    monkeypatch.setattr(
        tui.configpin,
        "main_baseline",
        lambda drift: (_ for _ in ()).throw(RuntimeError("no main here")),
    )

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()

        assert isinstance(app.screen, tui.AdoptConfigScreen)


async def test_declining_adoption_does_not_start_the_box(monkeypatch):
    """Ignoring is a real answer: the host still has nothing adopted, so a box started now would
    hit the gate's refusal anyway. Better to leave it down than to fail halfway up."""
    ups, adopted = [], []
    monkeypatch.setattr(devmode, "workspaces", _two_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, "box up"))
    monkeypatch.setattr(tui.configpin, "inspect", lambda cfg: _UnadoptedDrift())
    monkeypatch.setattr(
        tui.configpin, "adopt", lambda cfg, **_kw: adopted.append(cfg) or _CleanDrift()
    )

    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
        await pilot.press("i")
        await pilot.pause()

    assert adopted == [] and ups == []


# ── the 1s refresh timer vs a half-mounted / half-detached wall pane ──────────


async def test_refresh_panels_survives_a_partly_detached_wall_pane(monkeypatch):
    """`refresh_panels` runs off a 1s timer, so it can fire while the wall pane is only PARTLY in
    the DOM — teardown detaches widgets one at a time, and compose mounts them one at a time.

    `_refresh_manage_panel` guarded on `#network-manage` and then queried a DIFFERENT widget,
    `#network-manage-summary`, unguarded. A tick landing in that window raised NoMatches out of
    the timer callback, which Textual re-raises from `run_test` — so it killed whichever test's
    app happened to be alive at that moment, NOT a specific test. Observed in the wild as
    `test_right_cycles_tabs_left_steps_out_to_list` and `test_allow_host_grants_the_picked_level`
    failing on different runs of the same suite, roughly 1 run in 20 under `-n 16`.

    The call sits OUTSIDE the `except NoMatches: continue` that guards the panel loop just below
    it, which is why the loop's own protection didn't cover it."""
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        await app.query_one("#network-manage-summary", tui.Static).remove()
        await pilot.pause()
        # The guard's OWN widget is still mounted — that is the whole point: the pane looks
        # present, so the early-out doesn't fire, and the next line used to explode.
        assert app.query("#network-manage")
        app.refresh_panels()


# ── a worktree dir the box made: listed, highlighted, never the TUI's end ─────


async def test_highlighting_a_box_made_worktree_card_reads_mains_state(monkeypatch, tmp_path):
    """A directory the box made under the worktrees root is a card (unregistered: shown, never
    read). Highlighting it binds its config for the Mode tab and the panels, and that config named
    the project after the DIRECTORY — so a name that isn't a plain one raised SystemExit out of the
    highlight and took the TUI down, and a plain one pointed the card at `~/.foldyard/<that name>/`
    (another project's, if the box picked one). It is named for main now, whatever it is called."""
    main = tmp_path / "repo"
    main.mkdir()
    (main / "foldyard.toml").write_text('[project]\nname = "p"\n')
    stray = tmp_path / "repo-worktrees" / "bad name"
    stray.mkdir(parents=True)
    (stray / ".git").write_text("gitdir: /nowhere\n")
    monkeypatch.setattr(devmode, "main_repo", lambda: main)
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    monkeypatch.setattr(config, "worktrees_root", lambda _base: tmp_path / "repo-worktrees")
    monkeypatch.setattr(devmode, "probe", lambda port: False)
    monkeypatch.delenv("FOLDYARD_STATE_DIR", raising=False)
    monkeypatch.delenv("FOLDYARD_MODE_FILE", raising=False)
    cards = [
        {**_two_workspaces()[0], "project": "p", "path": str(main)},
        {"name": "bad name", "path": str(stray), "project": "p-bad name", "registered": False,
         "branch": "", "app_port": None, "containers": 0, "devbox": False},
    ]  # fmt: skip
    monkeypatch.setattr(devmode, "workspaces", lambda: cards)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.query_one("#workspaces", tui.WorkspaceList).index = 1
        await pilot.pause()
        app.refresh_mode()
        app.refresh_panels()
        await pilot.pause()
        assert app.is_running
        assert app.sub_title.startswith("bad name  ·  ")
        assert app.sub_title.endswith("/.foldyard/p/worktrees/bad name/dev-mode.json")


# ── box-chosen text reaches the screen inert ─────────────────────────────────────────
# The box can name a directory under the worktrees root (a card, unregistered), a branch, a
# request path or User-Agent, an env var in its image, and every string of an adopted
# foldyard.toml. On a markup surface `[@click=app.screenshot('rc','\x2fp')]` is a click that writes
# a file at a path of the box's choosing; on any surface ESC / C1 / bidi controls drive the
# terminal (OSC 52 writes the clipboard). Each test renders through the real widget, then reads
# back what it shows: the literal text, no action span, nothing a terminal would act on.

# Every class at once: an action tag, an OSC 52 clipboard write, a C1 CSI and a bidi override.
_EVIL = "[@click=app.screenshot('rc','\\x2fp')]x\x1b]52;c;aGk=\x07\x9b2J\u202e"
_EVIL_SHOWN = "[@click=app.screenshot('rc','\\x2fp')]x"  # what must read as text


def _assert_inert(shown, literal: str = _EVIL_SHOWN) -> None:
    """``shown`` (a Textual Content or a Rich Text) holds nothing a terminal acts on, no action
    span, and still shows the box's text (``literal``) as it is."""
    assert all(c.isprintable() or c in "\n\t" for c in shown.plain), repr(shown.plain)
    assert not any("@" in str(span.style) for span in shown.spans), shown.spans
    assert literal in shown.plain, shown.plain


def _evil_workspaces():
    ws = _two_workspaces()
    ws[1].update(
        name=_EVIL,
        path=f"/repo-wt/{_EVIL}",
        project=f"proj-{_EVIL}",
        branch=f"wt/{_EVIL}",
        devbox=True,
    )
    return ws


async def test_a_box_made_worktree_name_shows_as_text_on_its_card_and_hint(monkeypatch):
    monkeypatch.setattr(devmode, "workspaces", _evil_workspaces)
    # Unstubbed, an unregistered card's config names the project after its directory, and
    # `config.project()` refuses this one (SystemExit): a separate matter, not this test's.
    monkeypatch.setattr(
        devmode,
        "worktree_config",
        lambda wt: config.Config(repo_root=config.repo_root(), worktree=wt, toml={}),
    )
    # An env var name read from the box's image, in the drift hint under that card.
    monkeypatch.setattr(
        devmode, "_box_env_hint", lambda project=None: devmode._box_env_hint_text([_EVIL])
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.index = 1
        await pilot.pause()
        hint = app.query_one("#ws-hint", tui.Static)
        _assert_inert(hint.render())  # "checking the devbox env…", named
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "out of date" in _text(hint)
        _assert_inert(hint.render())
        card = list(lv.query(tui.WorkspaceCard))[1]
        _assert_inert(card.query_one(tui.Static).render())
        assert app.sub_title.isprintable()


async def test_a_box_made_worktree_name_and_output_show_as_text_in_notifications(monkeypatch):
    monkeypatch.setattr(devmode, "workspaces", _evil_workspaces)
    monkeypatch.setattr(devmode, "box_up", lambda name: (1, f"build said {_EVIL}"))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app._run_devbox(_evil_workspaces()[1], "up")
        await app.workers.wait_for_complete()
        await pilot.pause()
        shown = [
            Content.from_markup(n.message) if n.markup else Content(n.message)
            for n in app._notifications
        ]
    assert len(shown) == 2  # "starting …" and the failure, its output's last line included
    for content in shown:
        _assert_inert(content)
    assert "build said" in shown[1].plain


def _evil_net_tree():
    """A Network Log host as the proxy plugin draws it, from requests the box sent: its path,
    User-Agent and the upstream's error body. Markup is escaped plugin-side; nothing else is."""
    from rich.markup import escape

    from foldyard.plugins import proxy

    rows = [
        {"ts": "t1", "method": "GET", "host": _GCS, "path": "/" + _EVIL, "status": 200},
        {"ts": "t2", "method": "GET", "host": _GCS, "path": "/x", "status": 502,
         "error_body": _EVIL},
        {"ts": "t3", "method": "GET", "host": _GCS, "path": "/y", "would_block": True,
         "ua": _EVIL},
    ]  # fmt: skip
    return plugins.PanelTree(
        summary=f"[b]1 host[/b] {escape(_EVIL)}",
        groups=[
            plugins.PanelGroup(
                key=_GCS,
                label=f"[b]{_GCS}[/b] {escape(_EVIL)}",
                children=[proxy._net_leaf(r, escape) for r in rows],
                rows=list(rows),
            )
        ],
    )


async def test_the_network_log_shows_a_requests_path_ua_and_error_as_text(monkeypatch):
    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_evil_net_tree))
    )
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.refresh_panels()
        tree = app.query_one("#network-tree", tui.Tree)
        host = tree.root.children[0]
        _assert_inert(host.label)
        assert len(host.children) == 3
        for leaf in host.children:
            _assert_inert(leaf.label)
        _assert_inert(app.query_one("#network-summary", tui.Static).render())


async def test_a_table_panels_cells_and_summary_show_as_text(monkeypatch):
    from rich.markup import escape
    from textual.widgets._data_table import default_cell_formatter

    class _Evil(_PanelPlugin):
        def tui_panels(self):
            data = plugins.PanelData(f"sum {escape(_EVIL)}", [(escape(_EVIL), "1")])
            return [plugins.TuiPanel("demo", "Demo", ("k", "v"), refresh=lambda: data)]

    monkeypatch.setattr(tui, "registry", lambda: _panel_registry(_Evil()))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        table = app.query_one("#demo-table", tui.DataTable)
        _assert_inert(cast(Text, default_cell_formatter(table.get_row_at(0)[0])))
        _assert_inert(app.query_one("#demo-summary", tui.Static).render())


async def test_a_recommended_hosts_why_shows_as_text_in_the_wall_pane(monkeypatch):
    from textual.widgets._data_table import default_cell_formatter

    monkeypatch.setattr(
        tui, "registry", lambda: _panel_registry(_NetworkPanelPlugin(_blocked_tree))
    )
    _stub_wall(monkeypatch, pending=[{"host": "unpkg.com", "why": _EVIL}])
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.refresh_panels()
        table = app.query_one("#network-manage", tui.DataTable)
        _assert_inert(cast(Text, default_cell_formatter(table.get_row_at(0)[2])))
        assert app._manage_keys == [("rec", "unpkg.com")]  # the key is the data, untouched


@pytest.mark.parametrize("focused", [False, True])
async def test_a_switch_blurb_from_config_shows_as_text_in_its_status(monkeypatch, focused):
    # An [[inject]] row's label becomes its switch's blurb: adopted config, so the box's text.
    real = devmode.mode_blurb

    def blurbs():
        return {**real(), ("github", "off"): _EVIL}

    monkeypatch.setattr(devmode, "mode_blurb", blurbs)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        row = next(r for r in app.query(tui.AxisRow) if r.axis == "github")
        if focused:  # the preview line, for the button under the cursor
            row.button("off").focus()
            await pilot.pause()
        app.refresh_mode()
        _assert_inert(row.query_one(".axis-status", tui.Static).render())


async def test_the_host_log_pane_shows_the_supervisor_log_as_text(monkeypatch, tmp_path):
    # The supervisor logs box-chosen names (a worktree dir it saw) verbatim.
    monkeypatch.setattr(devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(tui.config, "supervisor_log_file", lambda: tmp_path / "host-supervisor.log")
    (tmp_path / "host-supervisor.log").write_text(f"[host] one\n[host] saw {_EVIL}\tend\n")
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        app._render_host_log()
        shown = cast(Content, app.query_one("#host-log", tui.Static).render())
    _assert_inert(shown)
    assert "[host] one\n" in shown.plain and "\tend" in shown.plain  # lines and tabs are layout


def test_the_doctor_and_its_command_log_show_osc_sequences_as_text():
    # `_strip_ansi` takes CSI colour codes only; an OSC (or a C1 control) went through.
    rows = [("fail", "worktrees", f"unregistered: {_EVIL}")]
    _assert_inert(tui._doctor_text("deep", rows, 0))
    entries = [{"cmd": f"git -C /wt/{_EVIL} status", "rc": 1, "out": f"fatal: {_EVIL}\nline 2"}]
    _assert_inert(tui._cmd_log_text(entries))


# Names Textual's own markup parser reads where Rich's `escape` doesn't reach — a space before the
# action, a `[` inside the tag — and names it can't parse at all, which raised on mount and left
# `fy tui` unusable while the directory existed. A trailing backslash showed doubled.
_TEXTUAL_TRAPS = [
    "[ @click=app.screenshot('pwn.svg','\\x2fp')]AAAA",
    "[@click=app.screenshot('x[.svg','\\x2fp')]BBBB",
    "x[/",
    "[ a]",
    "[ $a]",
    "[@click=app.quit()[]",
    "x\\",
]


@pytest.mark.parametrize("name", _TEXTUAL_TRAPS)
async def test_a_worktree_name_textual_would_parse_shows_as_its_text(monkeypatch, name):
    def spaces():
        ws = _two_workspaces()
        ws[1].update(name=name, path=f"/repo-wt/{name}", branch=name, devbox=True)
        return ws

    monkeypatch.setattr(devmode, "workspaces", spaces)
    monkeypatch.setattr(
        devmode,
        "worktree_config",
        lambda wt: config.Config(repo_root=config.repo_root(), worktree=wt, toml={}),
    )
    monkeypatch.setattr(
        devmode, "_box_env_hint", lambda project=None: devmode._box_env_hint_text([name])
    )
    monkeypatch.setattr(devmode, "box_up", lambda _name: (1, f"failed at {name}"))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.index = 1
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        card = cast(Content, list(lv.query(tui.WorkspaceCard))[1].query_one(tui.Static).render())
        _assert_inert(card, f"{name}  {name}\n")
        assert card.plain.endswith(f"/repo-wt/{name}")
        hint = cast(Content, app.query_one("#ws-hint", tui.Static).render())
        _assert_inert(hint, f"{name}: ⚠ dev box env out of date ({name})")
        app._run_devbox(spaces()[1], "up")
        await app.workers.wait_for_complete()
        await pilot.pause()
        toasts = list(app._notifications)
    assert [n.markup for n in toasts] == [False, False]
    assert f"for '{name}'" in toasts[0].message and f"failed at {name}" in toasts[1].message


async def test_a_daemons_label_from_config_shows_as_text_in_the_host_status(monkeypatch):
    # The egress proxy's label names each [[inject]] row by its label: adopted config.
    label = "[ @click=app.screenshot('pwn.svg','\\x2fp')]tok\x1b]52;c;aGk=\x07 [/b]"
    daemons = {"egress-proxy": {"up": True, "label": label, "port": 8088}}
    async with tui.DevModeTui().run_test() as pilot:
        app = cast(tui.DevModeTui, pilot.app)
        app._render_host_status(daemons)
        shown = cast(Content, app.query_one("#host-status", tui.Static).render())
    _assert_inert(shown, "[ @click=app.screenshot('pwn.svg','\\x2fp')]tok\\x1b]52;c;aGk=")
    assert "[/b] :8088 ● up" in shown.plain


async def test_a_table_panel_takes_a_cell_that_isnt_a_string(monkeypatch):
    # A third-party plugin's cell may be a number; the 1s timer must not raise on it.
    class _Ints(_PanelPlugin):
        def tui_panels(self):
            data = plugins.PanelData("s", [cast("tuple[str, ...]", ("a", 3))])
            return [plugins.TuiPanel("demo", "Demo", ("k", "v"), refresh=lambda: data)]

    monkeypatch.setattr(tui, "registry", lambda: _panel_registry(_Ints()))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.refresh_panels()
        assert app.query_one("#demo-table", tui.DataTable).get_row_at(0) == ["a", "3"]


@pytest.mark.parametrize("label", _TEXTUAL_TRAPS)
async def test_a_secrets_label_shows_as_text_when_the_entry_doesnt_match(label):
    # A [[secret]] label is adopted config; a wrong-shaped paste names it in the dialog's hint.
    from foldyard.plugins import Secret

    secret = Secret(var="TOK", label=label, how="", pattern="ghp_*")
    async with tui.DevModeTui().run_test() as pilot:
        screen = tui.SecretScreen(secret)
        pilot.app.push_screen(screen)
        await pilot.pause()
        for ch in "nope":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        hint = cast(Content, screen.query_one("#sec-hint", tui.Static).render())
    _assert_inert(hint, f"✗ that doesn't look like {label} — nothing stored")


@pytest.mark.parametrize("typed", _TEXTUAL_TRAPS)
async def test_a_new_branch_name_shows_as_text_in_the_pickers_hint(monkeypatch, typed):
    monkeypatch.setattr(devmode, "branches", lambda: ["main"])
    async with tui.DevModeTui().run_test() as pilot:
        screen = tui.NewWorktreeScreen()
        pilot.app.push_screen(screen)
        await pilot.pause()
        screen._refilter(typed)
        hint = cast(Content, screen.query_one("#wt-hint", tui.Static).render())
    _assert_inert(hint, f"enter creates new branch {typed}")


def _unregistered_feat():
    ws = _two_workspaces()
    ws[1]["registered"] = False  # a checkout dir the host has no record of: the box's
    ws[1]["app_port"] = None
    return ws


async def test_an_unregistered_card_offers_no_launch_and_reads_nothing_from_it(monkeypatch):
    monkeypatch.setattr(devmode, "workspaces", _unregistered_feat)
    monkeypatch.setattr(
        devmode,
        "worktree_config",
        lambda wt: config.Config(repo_root=config.repo_root(), worktree=wt, toml={}),
    )
    read: list = []
    real = configpin.inspect

    def spy(cfg):  # the doctor inspects main's config; feat's must never be read
        if cfg.worktree == "feat":
            read.append(cfg)
        return real(cfg)

    monkeypatch.setattr(configpin, "inspect", spy)
    ups: list = []
    monkeypatch.setattr(devmode, "box_up", lambda name: ups.append(name) or (0, ""))
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        lv = app.query_one("#workspaces", tui.WorkspaceList)
        lv.focus()
        lv.index = 1
        await pilot.pause()
        for action in ("toggle_devbox", "recreate_devbox", "open_code", "open_browser"):
            assert lv.check_action(action, ()) is False, action
        assert lv.check_action("remove_worktree", ()) is True  # the CLI removes such a dir
        await pilot.press("d")
        await pilot.pause()
        # The key is gone; a caller that gets past it is refused before anything is read.
        notes: list[str] = []
        monkeypatch.setattr(app, "notify", lambda msg, **_k: notes.append(str(msg)))
        app._start_devbox(_unregistered_feat()[1])
        await app.workers.wait_for_complete()
    assert read == [] and ups == []
    assert notes and "isn't registered with your computer" in notes[0]
    assert "`fy worktree add feat`" in notes[0]


# ── what outlives a toast: the TUI's log, and code that moved under a running TUI ──────────


def _one_toggle_set_mode(updates, ttl=None, reconcile=True, reconcile_sink=None):
    """A ``devmode.set_mode`` whose posture moved, so the TUI reconciles off-thread."""
    return {
        "mode": {},
        "expires": {},
        "prev_posture": {"env": {"N": "0"}, "overlays": []},
        "new_posture": {"env": {"N": "1"}, "overlays": []},
        "prev_profiles": "",
        "new_profiles": "1",
    }


async def test_a_reconcile_that_raises_leaves_its_traceback_in_the_tui_log(monkeypatch):
    # The toast is gone in seconds: what it said, and the traceback behind it, stay in tui.log,
    # and the toast says where that is.
    def fake_reconcile(prev, new, sink=None):
        raise ImportError("cannot import name 'printable' from 'foldyard.term'")

    monkeypatch.setattr(devmode, "set_mode", _one_toggle_set_mode)
    monkeypatch.setattr(devmode, "reconcile_stack", fake_reconcile)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app.on_button_pressed(tui.Button.Pressed(_mode_button(app, "gcp", "logs")))
        await app.workers.wait_for_complete()
        await pilot.pause()
        toasts = [n.message for n in app._notifications]
        log_file = app._log_file
    assert log_file == config.tui_log_file()
    log = log_file.read_text()
    assert "reconcile failed" in log and "cannot import name 'printable'" in log
    assert "Traceback (most recent call last)" in log and "fake_reconcile" in log
    failed = next(t for t in toasts if "reconcile failed" in t)
    assert str(log_file) in failed


def test_the_tui_log_shows_the_boxs_text_inert_and_stays_bounded(monkeypatch, tmp_path):
    path = tmp_path / "tui.log"
    tui._record(path, "error", f"✗ [{_EVIL}] reconcile failed")
    written = path.read_text()
    assert all(c.isprintable() or c == "\n" for c in written), repr(written)
    assert _EVIL_SHOWN in written
    # Past its cap the log rolls over to one older file instead of growing without end.
    monkeypatch.setattr(tui, "TUI_LOG_MAX", 200)
    for i in range(20):
        tui._record(path, "warning", f"line {i} " + "x" * 40)
    assert path.stat().st_size <= 200 + 100
    assert "line 19" in path.read_text()
    assert path.with_name(path.name + ".1").exists()


async def test_a_tui_whose_code_changed_on_disk_says_to_restart_once(monkeypatch):
    # `just pin` or an upgrade moves the code under a running TUI: what it already imported is
    # the old code, what it imports next is the new, and a mismatched name fails at that import.
    # The TUI says so, once, before that becomes a puzzle.
    class Watch:
        answer = False

        def moved(self) -> bool:
            return self.answer

    watch = Watch()
    monkeypatch.setattr(tui.codeident, "Watch", lambda *a, **k: watch)
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        app._check_code()
        await pilot.pause()
        assert not any("changed on disk" in n.message for n in app._notifications)
        watch.answer = True
        app._check_code()
        app._check_code()
        app.refresh_mode()
        await pilot.pause()
        toasts = [n.message for n in app._notifications if "fy tui" in n.message]
        banner = _text(app.query_one("#banner", tui.Static))
        sub_title = app.sub_title
    assert len(toasts) == 1 and "changed on disk" in toasts[0]
    assert "fy tui" in banner and "changed on disk" in banner
    assert "restart" in sub_title


async def test_the_host_pane_says_when_the_supervisor_runs_code_from_before_a_change(monkeypatch):
    moved = {"v": False}
    monkeypatch.setattr(devmode, "supervisor_code_moved", lambda: moved["v"])
    async with tui.DevModeTui().run_test() as pilot:
        await pilot.pause()
        app = cast(tui.DevModeTui, pilot.app)
        pane = app.query_one("#host-status", tui.Static)
        app._render_host_status()
        assert "fy host restart" not in _text(pane)
        moved["v"] = True
        app._render_host_status()
        shown = _text(pane)
    assert "supervisor" in shown and "`fy host restart`" in shown


def test_a_rotation_another_tui_did_first_doesnt_lose_the_message(monkeypatch, tmp_path):
    # Two TUIs of one project share tui.log: one finds it over the cap, the other rotates it before
    # the first does. The first's message still lands, in the fresh file.
    path = tmp_path / "tui.log"
    path.write_text("x" * 300)
    monkeypatch.setattr(tui, "TUI_LOG_MAX", 200)
    real_replace = type(path).replace

    def raced(self, target):
        real_replace(self, target)  # the other TUI got there first…
        return real_replace(self, target)  # …so this one finds nothing to move

    monkeypatch.setattr(type(path), "replace", raced)
    tui._record(path, "error", "still here")
    assert "still here" in path.read_text()


def test_main_takes_the_code_baseline_before_the_terminal_probe(monkeypatch):
    # The theme probe can wait: code that moves during it must still read as moved.
    order: list[str] = []
    monkeypatch.setattr(tui.codeident, "fingerprint", lambda p=None: order.append("fp") or "A")
    monkeypatch.setattr(tui, "_detect_terminal_theme", lambda: order.append("theme"))
    built: dict = {}

    class App:
        def __init__(self, start_theme=None, code_baseline=None):
            built["baseline"] = code_baseline

        def run(self):
            pass

    monkeypatch.setattr(tui, "DevModeTui", App)
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    tui.main()
    assert order[:2] == ["fp", "theme"] and built["baseline"] == "A"


def test_main_starts_without_a_baseline_when_the_walk_fails(monkeypatch):
    # A checkout removing a directory under the walk (on 3.11 the glob raises) mustn't stop
    # `fy tui` from starting: the watch takes its baseline at its own first look instead.
    def gone(p=None):
        raise FileNotFoundError("plugins")

    monkeypatch.setattr(tui.codeident, "fingerprint", gone)
    monkeypatch.setattr(tui, "_detect_terminal_theme", lambda: None)
    built: dict = {}

    class App:
        def __init__(self, start_theme=None, code_baseline=None):
            built["baseline"] = code_baseline

        def run(self):
            pass

    monkeypatch.setattr(tui, "DevModeTui", App)
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    assert tui.main() == 0 and built["baseline"] is None
