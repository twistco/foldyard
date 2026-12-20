"""devmode.py — the posture substrate: TTL parsing, state round-trips + expiry, env
derivation, and the per-mode daemon specs. State I/O is isolated to a tmp dir via the
`isolated_state` fixture (Mac side); no real ~/.foldyard, GCP, or ports are touched."""

from __future__ import annotations

import contextvars
import json
import os
import subprocess
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest

from foldyard import config, devmode, supervisor

# The substrate tests assume the Tangible-shaped axes (gcp/github/capture/dump); bind a full
# resolved config so the live registry provides them (per-consumer-registry-plan.md test strategy).
pytestmark = pytest.mark.usefixtures("full_config_bound")

# ── parse_ttl ────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text,secs", [("90s", 90), ("30m", 1800), ("2h", 7200), ("3600", 3600)])
def test_parse_ttl_units(text, secs):
    assert devmode.parse_ttl(text) == secs


def test_parse_ttl_clamps_to_max():
    assert devmode.parse_ttl("100h") == devmode.MAX_TTL


@pytest.mark.parametrize("bad", ["0", "-5", "0s"])
def test_parse_ttl_rejects_nonpositive(bad):
    with pytest.raises(ValueError):
        devmode.parse_ttl(bad)


# ── set_mode / read round trips ───────────────────────────────────────────────────────


def test_set_mode_round_trip(isolated_state):
    devmode.set_mode({"gcp": "logs"})
    state = devmode.read()
    assert state["mode"] == {
        "gcp": "logs",
        "storage": "local",
        "github": "off",
        "github-user": "off",
        "auth0": "sim",
        "llm": "off",
    }
    assert isolated_state["auth"].exists()


def test_set_mode_writes_mirror_when_box_up(isolated_state, monkeypatch):
    monkeypatch.setattr(devmode, "up_worktrees", lambda: [""])
    devmode.set_mode({"github": "on"})
    data = json.loads(isolated_state["mirror"].read_text())
    assert data["github"] == "on" and "written" in data


def test_set_mode_refreshes_an_existing_mirror_even_with_box_down(isolated_state, monkeypatch):
    monkeypatch.setattr(devmode, "up_worktrees", lambda: [])
    isolated_state["mirror"].write_text("{}\n")
    devmode.set_mode({"github": "on"})
    assert json.loads(isolated_state["mirror"].read_text())["github"] == "on"


def test_a_mode_can_still_be_set_under_a_refused_engine(isolated_state, monkeypatch):
    # `fy mode … off`, and a lapsed TTL, which lands here inside the supervisor's tick: asking
    # whether the box is up must read as "can't tell", or the mode never comes down.
    monkeypatch.setenv("FOLDYARD_ENGINE", "docker")
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    devmode.set_mode({"github": "on"})
    devmode.set_mode({"github": "off"})
    assert devmode.read()["mode"]["github"] == "off"


def test_doctor_says_the_engine_is_refused_and_carries_on(isolated_state, monkeypatch):
    # The verb you reach for when something's off: it must name the refusal, then finish the rest
    # (the rows asking the running stack read their engine outside their own guard).
    monkeypatch.setenv("FOLDYARD_ENGINE", "docker")
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    monkeypatch.setattr(devmode, "_run", lambda cmd, timeout=8: (0, "ok"))
    rows = [row for row in devmode.doctor(deep=False) if row[0] != "running"]
    engine = [row for row in rows if row[1] == "engine"]
    assert len(engine) == 1, rows
    status, _, detail = engine[0]
    assert status == "fail" and "podman" in detail and "\n" not in detail
    assert rows.index(engine[0]) < len(rows) - 1  # …and it wasn't the last word


def test_doctor_has_no_engine_row_when_the_engine_is_fine(isolated_state, monkeypatch):
    # "ok" rows about what nobody asked are noise: the row exists for the refusal.
    monkeypatch.setattr(devmode, "_run", lambda cmd, timeout=8: (0, "ok"))
    assert "engine" not in [row[1] for row in devmode.doctor(deep=False)]


def test_set_mode_does_not_create_a_mirror_when_box_down(isolated_state, monkeypatch):
    # `fy mode` against a fully-down project must not re-dirty a clean checkout with
    # .dev-mode.json — the supervisor seeds the mirror within a tick of a box coming up.
    monkeypatch.setattr(devmode, "up_worktrees", lambda: [])
    devmode.set_mode({"github": "on"})
    assert not isolated_state["mirror"].exists()


def test_a_retired_axis_is_refused_with_its_replacement(isolated_state):
    # `capture` was removed (ADR-0029) — a habit or an old doc naming it gets the reason, not a
    # bare "unknown axis", and nothing is written.
    with pytest.raises(SystemExit, match="always decrypts"):
        devmode.set_mode({"capture": "on"})
    assert "capture" not in devmode.read()["mode"]


def test_the_retired_github_levels_get_where_github_went(isolated_state):
    # `github=app` / `github=user` were the github plugin's levels (ADR-0031). Under a config
    # with no `github` switch the name is retired outright…
    from conftest import GENERIC_TOML, make_config

    with config.using(make_config(GENERIC_TOML)):
        with pytest.raises(SystemExit, match=r"\[\[inject\]\].*gh-cli"):
            devmode.set_mode({"github": "app"})
    # …and where a `github-app` row took the name, the switch is real and only the OLD levels are
    # refused — with the level that replaced them, not just the valid list.
    with pytest.raises(SystemExit, match=r"github=on.*github-user"):
        devmode.set_mode({"github": "user"})
    devmode.set_mode({"github": "on"})
    assert devmode.read()["mode"]["github"] == "on"


def test_a_stale_github_level_left_in_the_state_reads_as_at_rest(isolated_state):
    # The host's dev-mode.json outlives the upgrade: it may still say `github: app` (or `user`,
    # with an expiry). Every reader must take that as the switch's resting level — never crash the
    # supervisor's tick or the TUI, never read as armed — and the next write drops the stale key.
    stale = devmode._iso(devmode.now() - timedelta(minutes=5))
    isolated_state["auth"].write_text(
        json.dumps({"github": "user", "gcp": "logs", "expires": {"github": stale}})
    )
    assert devmode.read()["mode"]["github"] == "off"
    assert devmode.read()["mode"]["gcp"] == "logs"  # the rest of the posture survives
    assert supervisor.expire_user_modes()["github"] == "off"  # the tick takes it in its stride
    assert devmode.degraded_capabilities() == []
    devmode.set_mode({"gcp": "off"})
    written = json.loads(isolated_state["auth"].read_text())
    assert written["github"] == "off" and "github" not in written["expires"]

    from conftest import GENERIC_TOML, make_config

    with config.using(make_config(GENERIC_TOML)):  # …and with no github switch at all
        isolated_state["auth"].write_text(json.dumps({"github": "app"}))
        assert "github" not in devmode.read()["mode"]


def test_read_defaults_when_files_missing(isolated_state):
    # Each axis rests at its OWN default rung (rungs[0]) — not a blanket "off": storage rests at
    # "local", auth0 at "sim" (the axis-defaults semantics the storage/auth0/llm rework added).
    assert devmode.read()["mode"] == {
        "gcp": "off",
        "storage": "local",
        "github": "off",
        "github-user": "off",
        "auth0": "sim",
        "llm": "off",
    }


def test_set_mode_user_records_expiry(isolated_state):
    devmode.set_mode({"gcp": "user"}, ttl=60)
    assert "gcp" in devmode.read(apply_expiry=False)["expires"]


def test_user_mode_lapses_to_off(isolated_state):
    devmode.set_mode({"gcp": "user"}, ttl=60)
    raw = json.loads(isolated_state["auth"].read_text())
    raw["expires"]["gcp"] = devmode._iso(devmode.now() - timedelta(hours=1))
    isolated_state["auth"].write_text(json.dumps(raw))
    assert devmode.read()["mode"]["gcp"] == "off"  # apply_expiry default


# ── capability results on the dashboards (consolidation proposal B) ─────────────────────


def test_show_renders_a_degraded_axis_from_the_host_state_file(isolated_state, monkeypatch, capsys):
    devmode.set_mode({"gcp": "sa", "llm": "record"})
    caps = isolated_state["dir"] / "capabilities.json"
    monkeypatch.setenv("FOLDYARD_CAPABILITIES_FILE", str(caps))
    caps.write_text(
        json.dumps(
            {
                "": {
                    "gcp": {
                        "ok": False,
                        "detail": "impersonation failing — PAM grant lapsed? just gcp-elevate",
                        "checked": devmode._iso(devmode.now()),
                    }
                }
            }
        )
    )
    devmode.show()
    out = capsys.readouterr().out
    assert "DEGRADED" in out and "gcp-elevate" in out


def test_show_gives_an_armed_credential_its_last_probed_scope(isolated_state, capsys):
    # ADR-0031: the App installation's permissions are the box's scope, so the switch's line says
    # what they were last seen to be — from the supervisor's record, never a call to GitHub.
    from foldyard import credscope
    from foldyard.plugins import CredentialScope

    identity = "App 1234567, installation 7654321"
    scope = CredentialScope(identity, {"issues": "write", "actions": "read"}, "all repos")
    an_hour_ago = devmode.now() - timedelta(hours=1, minutes=1)
    credscope.observe("github", scope, devmode._iso(an_hour_ago))
    assert devmode.scope_summary("github") == (
        "actions:read, issues:WRITE — all repos (probed 1h ago)"
    )
    devmode.show()
    assert "scope:" not in capsys.readouterr().out  # at rest: `fy config widenings` has it
    devmode.set_mode({"github": "on"})
    devmode.show()
    assert "scope: actions:read, issues:WRITE — all repos (probed 1h ago)" in (
        capsys.readouterr().out
    )
    # A probe that can no longer read it leaves the reading standing, and says it may be stale.
    credscope.mark_unread("github", identity, devmode._iso(devmode.now()))
    assert devmode.scope_summary("github").endswith(
        "(probed 1h ago; unreadable since just now, may be stale)"
    )
    # A switch whose kind reads no scope, or that has no record yet, gets no line.
    assert devmode.scope_summary("github-user") == ""
    assert devmode.scope_summary("gcp") == ""


def test_show_renders_degraded_in_the_box_from_the_mirror(isolated_state, monkeypatch, capsys):
    devmode.set_mode({"gcp": "sa"})
    state = devmode.read()
    devmode.write_mirror(
        state["mode"],
        state["expires"],
        {},
        capabilities={"gcp": {"ok": False, "detail": "fake lapse", "checked": "now"}},
    )
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    devmode.show()
    assert "DEGRADED — fake lapse" in capsys.readouterr().out


def test_degraded_capabilities_lists_only_active_failing_axes(isolated_state, monkeypatch):
    # The packaged form of the dashboard's DEGRADED claim (consumed by `fy up`): only an axis
    # that is BOTH off its default rung AND probed-and-failing makes the list.
    devmode.set_mode({"gcp": "sa", "llm": "record"})
    caps = isolated_state["dir"] / "capabilities.json"
    monkeypatch.setenv("FOLDYARD_CAPABILITIES_FILE", str(caps))
    caps.write_text(
        json.dumps(
            {
                "": {
                    "gcp": {"ok": False, "detail": "PAM lapsed — just gcp-elevate", "checked": "t"},
                    "llm": {"ok": True, "detail": "chain ok", "checked": "t"},
                }
            }
        )
    )
    assert devmode.degraded_capabilities() == [("gcp", "PAM lapsed — just gcp-elevate")]
    # Back at the default rung, a stale failing claim on file is no longer a warning.
    devmode.set_mode({"gcp": "off", "llm": "off"})
    assert devmode.degraded_capabilities() == []


def test_degraded_capabilities_in_the_box_reads_the_mirror(isolated_state, monkeypatch):
    devmode.set_mode({"gcp": "sa"})
    state = devmode.read()
    devmode.write_mirror(
        state["mode"],
        state["expires"],
        {},
        capabilities={"gcp": {"ok": False, "detail": "fake lapse", "checked": "now"}},
    )
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    assert devmode.degraded_capabilities() == [("gcp", "fake lapse")]


def test_mirror_carries_capabilities_only_when_given(isolated_state):
    devmode.write_mirror({"gcp": "sa"}, {}, {}, capabilities={"gcp": {"ok": True}})
    assert json.loads(isolated_state["mirror"].read_text())["capabilities"] == {"gcp": {"ok": True}}
    devmode.write_mirror({"gcp": "sa"}, {}, {})  # `fy mode` has no probe results — no claim
    assert "capabilities" not in json.loads(isolated_state["mirror"].read_text())


# ── settle_incoherent — the expiry cascade (consolidation proposal E) ───────────────────


def test_settle_incoherent_downgrades_stranded_dependents(isolated_state):
    # llm=live with the identity gone is a mode_issues ERROR (it can only fail) — settle flips
    # it (and storage=staging, the other gcp=sa dependent) down to their defaults.
    mode = devmode.read()["mode"]
    assert devmode.settle_incoherent({**mode, "gcp": "off", "llm": "live"}) == {"llm": "off"}
    assert devmode.settle_incoherent(
        {**mode, "gcp": "off", "llm": "record", "storage": "staging"}
    ) == {"llm": "off", "storage": "local"}


def test_settle_incoherent_noop_when_coherent(isolated_state):
    mode = devmode.read()["mode"]
    assert devmode.settle_incoherent(mode) == {}
    assert devmode.settle_incoherent({**mode, "gcp": "sa", "llm": "live"}) == {}


def test_settle_never_escalates(isolated_state):
    # The cascade only ever flips axes DOWN to their default — an incoherent mode whose fix
    # would be raising another axis (gcp=off + llm=live "fixed" by gcp=sa) must settle the
    # dependent down instead.
    mode = devmode.read()["mode"]
    flips = devmode.settle_incoherent({**mode, "gcp": "off", "llm": "live"})
    defaults = devmode.axis_defaults()
    assert all(rung == defaults[axis] for axis, rung in flips.items())


# ── the test clock (fy clock — TTL machinery without waiting) ───────────────────────────


def test_clock_offset_env_wins(monkeypatch):
    monkeypatch.setenv("FOLDYARD_CLOCK_OFFSET", "7200")
    assert devmode.clock_offset() == 7200.0


def test_clock_offset_reads_state_file(isolated_state, monkeypatch):
    monkeypatch.delenv("FOLDYARD_CLOCK_OFFSET", raising=False)
    (isolated_state["dir"] / "clock-offset").write_text("3600\n")
    assert devmode.clock_offset() == 3600.0
    skewed = devmode.now()
    monkeypatch.setenv("FOLDYARD_CLOCK_OFFSET", "0")  # back to real time
    assert (skewed - devmode.now()).total_seconds() > 3500  # the file skewed now() ~1h forward


def test_clock_ff_accumulates_and_reset_clears(isolated_state, monkeypatch, capsys):
    monkeypatch.delenv("FOLDYARD_CLOCK_OFFSET", raising=False)
    offset_file = isolated_state["dir"] / "clock-offset"
    assert devmode.clock_cli(["ff", "30m"]) == 0
    assert devmode.clock_cli(["ff", "30m"]) == 0
    assert offset_file.read_text().strip() == "3600"
    assert devmode.clock_cli(["reset"]) == 0
    assert not offset_file.exists()


def test_clock_fast_forward_lapses_a_ttl(isolated_state, monkeypatch):
    # The point of the rig: an emergency rung + `fy clock ff` = observable expiry, no waiting,
    # no real credential. (gcp=user carries the default 1h TTL.)
    monkeypatch.delenv("FOLDYARD_CLOCK_OFFSET", raising=False)
    devmode.set_mode({"gcp": "user"}, ttl=3600)
    assert devmode.read()["mode"]["gcp"] == "user"
    devmode.clock_cli(["ff", "2h"])
    assert devmode.read()["mode"]["gcp"] == "off"  # lapsed TTL reads as the default rung


def test_clock_write_is_host_only(isolated_state, monkeypatch):
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    with pytest.raises(SystemExit, match="host-only"):
        devmode.clock_cli(["ff", "1h"])


@pytest.mark.parametrize("update", [{"gcp": "bogus"}, {"nope": "off"}])
def test_set_mode_validates(isolated_state, update):
    with pytest.raises(SystemExit):
        devmode.set_mode(update)


def test_set_mode_refuses_incoherent_combos(isolated_state):
    # llm=record consumes the identity only gcp=sa grants — refused with the full fix in the
    # message; the same updates applied ATOMICALLY with the identity are accepted.
    with pytest.raises(SystemExit, match="gcp=sa llm=record"):
        devmode.set_mode({"llm": "record"})
    state = devmode.set_mode({"gcp": "sa", "llm": "record"})
    assert state["mode"]["llm"] == "record"
    # De-escalation is never trapped: dropping gcp alone would strand llm=record (refused), but
    # the atomic pair goes through.
    with pytest.raises(SystemExit):
        devmode.set_mode({"gcp": "off"})
    assert devmode.set_mode({"gcp": "off", "llm": "off"})["mode"]["gcp"] == "off"


def test_set_mode_force_applies_incoherent_combo(isolated_state, capsys):
    # force (the supervisor's TTL-expiry path) downgrades the refusal to a printed warning —
    # an expiry de-escalation must never crash the supervisor loop.
    devmode.set_mode({"gcp": "sa", "llm": "record"})
    devmode.set_mode({"gcp": "off"}, force=True)
    assert devmode.read()["mode"] == {**devmode.read()["mode"], "gcp": "off", "llm": "record"}
    assert "llm=record" in capsys.readouterr().err


def test_set_mode_warns_but_applies(isolated_state, capsys):
    # A "warn" issue (mixed data planes) prints to stderr but the mode still applies.
    state = devmode.set_mode({"gcp": "sa", "storage": "staging", "auth0": "sim"})
    assert state["mode"]["storage"] == "staging"
    assert "mixes" in capsys.readouterr().err


def test_set_mode_refused_in_box(isolated_state, monkeypatch):
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    with pytest.raises(SystemExit):
        devmode.set_mode({"gcp": "logs"})


# ── two switches injecting on one host and path (ADR-0031 decision 4) ─────────────────────


def _two_injectors(monkeypatch):
    from pbt import clashing_pair

    monkeypatch.setattr(devmode, "registry", clashing_pair)


def test_set_mode_refuses_a_level_whose_rules_overlap_another_switch(isolated_state, monkeypatch):
    # Turning `b` on while `a` already injects on the same host and path is refused, by name,
    # with the way through — and nothing is written: `a` stays on, no switch is turned off for
    # the operator.
    _two_injectors(monkeypatch)
    devmode.set_mode({"a": "on"}, reconcile=False)
    with pytest.raises(SystemExit) as refused:
        devmode.set_mode({"b": "on"}, reconcile=False)
    assert "a=on and b=on" in str(refused.value) and "api.x.test/v1" in str(refused.value)
    assert "`fy mode a=off`" in str(refused.value)
    assert devmode.read()["mode"] == {"a": "on", "b": "off"}
    # The swap in one atomic command is coherent, like any other de-escalation pair.
    assert devmode.set_mode({"a": "off", "b": "on"}, reconcile=False)["mode"] == {
        "a": "off",
        "b": "on",
    }


def test_an_inherited_overlap_is_cleared_by_turning_either_switch_off(isolated_state, monkeypatch):
    # State that already overlaps (an older foldyard's, or a row adopted while both were on) must
    # not lock the operator in: the fix the refusal names — one switch off — is itself accepted.
    _two_injectors(monkeypatch)
    for off in ("a", "b"):
        isolated_state["auth"].write_text(json.dumps({"a": "on", "b": "on"}))
        assert devmode.set_mode({off: "off"}, reconcile=False)["mode"][off] == "off"


def test_settle_leaves_an_overlap_to_the_operator(isolated_state, monkeypatch):
    # A TTL lapse can't create an overlap (it only turns things off), so the expiry cascade has
    # no business resolving one it happens to find: choosing which switch to drop would pick a
    # survivor by declaration order — the very accident the check exists to remove. The proxy
    # injects neither meanwhile, and `fy mode` keeps saying so.
    _two_injectors(monkeypatch)
    assert devmode.settle_incoherent({"a": "on", "b": "on"}) == {}


def test_show_and_doctor_report_a_standing_overlap(isolated_state, monkeypatch, capsys):
    # State that reached an overlap anyway (written by an older foldyard, or an [[inject]] row
    # adopted while both were on) is reported where an operator looks: `fy mode` and `fy doctor`.
    _two_injectors(monkeypatch)
    isolated_state["auth"].write_text(json.dumps({"a": "on", "b": "on"}))
    devmode.show()
    assert "a=on and b=on" in capsys.readouterr().out
    status, _name, detail = devmode._inject_overlap_check(devmode.read()["mode"])
    assert status == "fail" and "a=on and b=on" in detail and "neither" in detail
    isolated_state["auth"].write_text(json.dumps({"a": "on", "b": "off"}))
    assert devmode._inject_overlap_check(devmode.read()["mode"])[0] == "ok"


def test_box_reads_mirror_not_auth(isolated_state, monkeypatch):
    devmode.write_mirror({"gcp": "logs", "github": "off"}, {}, {})
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    assert devmode.read()["mode"]["gcp"] == "logs"


# ── the mirror over virtiofs: a name the host renames over reads as MISSING in the guest ────────
# until the guest's cached entry times out (~1 s on vz, 5 s on libkrun: libkrun#888), and the
# supervisor renames the mirror over every tick. link(2) looks its target up afresh and then fails
# without creating anything — the git shim's `ln -dT / <name>` (fy_relookup).


def test_the_box_looks_the_mirror_up_afresh_before_reading_it(isolated_state, monkeypatch):
    # The fake link stands in for the server: only a fresh lookup finds the replaced file, so the
    # read sees the posture only if the relookup came FIRST.
    mirror = isolated_state["mirror"]
    calls: list = []

    def fresh_lookup(src, dst):
        calls.append((src, Path(dst)))
        mirror.write_text(json.dumps({"github": "on", "written": "w"}))
        raise FileExistsError(dst)

    monkeypatch.setattr(devmode, "in_box", lambda: True)
    monkeypatch.setattr(devmode.os, "link", fresh_lookup)
    state = devmode.read()
    assert calls == [("/", mirror)]
    assert state["written"] == "w" and state["mode"]["github"] == "on"


@pytest.mark.parametrize(
    "refusal",
    [FileExistsError("exists"), PermissionError("a directory"), OSError(18, "cross-device")],
)
def test_the_relookup_swallows_every_refusal(isolated_state, monkeypatch, refusal):
    # EEXIST, EPERM (a directory is never linked) or EXDEV ("/" is another mount): each is the
    # expected end of the lookup, never an error for the reader.
    isolated_state["mirror"].write_text(json.dumps({"written": "w"}))

    def refuse(src, dst):
        raise refusal

    monkeypatch.setattr(devmode, "in_box", lambda: True)
    monkeypatch.setattr(devmode.os, "link", refuse)
    assert devmode.read()["written"] == "w"


def test_the_host_reads_its_own_file_without_a_relookup(isolated_state, monkeypatch):
    calls: list = []
    monkeypatch.setattr(devmode.os, "link", lambda src, dst: calls.append(dst))
    devmode.read()
    assert calls == []


# ── the posture's GENERATION: which flip a record acknowledges ──────────────────────────────────


def test_every_posture_write_stamps_the_next_generation(isolated_state, monkeypatch):
    monkeypatch.setattr(devmode, "up_worktrees", lambda: [""])
    assert devmode.read()["generation"] == 0 and devmode.generation() == 0  # nothing written yet
    devmode.set_mode({"github": "on"})
    assert devmode.read()["generation"] == 1 and devmode.generation() == 1
    devmode.set_mode({"github": "off"})
    assert devmode.generation() == 2
    # The mirror carries the generation of the posture it shows, so a box can name the flip.
    assert json.loads(isolated_state["mirror"].read_text())["generation"] == 2
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    assert devmode.read()["generation"] == 2


def test_two_posture_writes_at_once_keep_both_changes_and_a_generation_each(
    isolated_state, monkeypatch
):
    # `fy mode` and the supervisor's time-limit expiry are separate processes, each reading the
    # posture, changing it and writing it back. Here the first pauses between its read and its
    # write while the second runs: unserialised, the second's change is lost to the first's
    # write, and both stamp the same generation, which then names two flips.
    real, paused = devmode.registry, []

    class _Pausing:
        def __getattr__(self, name):
            return getattr(real(), name)

        def mode_issues(self, mode, **kw):
            if not paused:
                paused.append(True)
                run = contextvars.copy_context().run  # the bound config rides along
                second = threading.Thread(target=run, args=(devmode.set_mode, {"gcp": "logs"}))
                second.start()
                second.join(timeout=0.3)  # unserialised it's done by now; serialised it waits
                pending.append(second)
            return real().mode_issues(mode, **kw)

    pending: list[threading.Thread] = []
    monkeypatch.setattr(devmode, "registry", _Pausing)
    devmode.set_mode({"github": "on"})
    pending[0].join(timeout=5)
    assert not pending[0].is_alive()
    state = devmode.read()
    assert (state["mode"]["github"], state["mode"]["gcp"]) == ("on", "logs")
    assert state["generation"] == 2


@pytest.mark.parametrize("planted", ["9", True, 1.5, None, [3]])
def test_a_generation_that_isnt_a_whole_number_reads_as_none_yet(isolated_state, planted):
    isolated_state["auth"].write_text(json.dumps({"generation": planted}))
    assert devmode.read()["generation"] == 0 and devmode.generation() == 0


def test_the_mirror_carries_a_generation_only_when_given(isolated_state):
    devmode.write_mirror({"github": "on"}, {}, {}, generation=4)
    assert json.loads(isolated_state["mirror"].read_text())["generation"] == 4
    devmode.write_mirror({"github": "on"}, {}, {})
    assert "generation" not in json.loads(isolated_state["mirror"].read_text())


# ── what the supervisor has APPLIED: the handshake a launch waits on ────────────────────────────

_RECORD = {"mode": {"github": "on"}, "generation": {"github": 3}}


def test_write_applied_keeps_the_record_on_the_host(isolated_state):
    assert devmode.applied() is None  # nothing recorded yet
    assert devmode.write_applied(_RECORD) is True
    assert devmode.applied() == _RECORD
    assert config.applied_file().parent == config.posture_dir()  # host state, never the mount


def test_write_applied_rewrites_only_on_change(isolated_state):
    devmode.write_applied(_RECORD)
    first = config.applied_file().read_text()
    assert devmode.write_applied(_RECORD) is False
    assert config.applied_file().read_text() == first  # its `at` is when the record took effect
    later = {"mode": {"github": "on"}, "generation": {"github": 4}}  # same level, a later flip
    assert devmode.write_applied(later) is True
    assert devmode.applied() == later


@pytest.mark.parametrize(
    "planted", [{"mode": {"github": "on"}}, {"mode": [], "generation": {}}, {"generation": {}}, []]
)
def test_a_malformed_record_reads_as_none(isolated_state, planted):
    config.applied_file().parent.mkdir(parents=True, exist_ok=True)
    config.applied_file().write_text(json.dumps(planted))
    assert devmode.applied() is None


def test_the_mirror_carries_the_applied_record(isolated_state, monkeypatch):
    devmode.write_applied(_RECORD)
    devmode.write_mirror({"github": "on"}, {}, {})
    record = json.loads(isolated_state["mirror"].read_text())["applied"]
    assert record["mode"] == {"github": "on"} and record["generation"] == {"github": 3}
    assert record["at"]

    monkeypatch.setattr(devmode, "in_box", lambda: True)
    assert devmode.read()["applied"]["generation"] == {"github": 3}


def test_a_mirror_without_an_applied_record_carries_none(isolated_state, monkeypatch):
    devmode.write_mirror({"github": "on"}, {}, {})
    assert "applied" not in json.loads(isolated_state["mirror"].read_text())
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    assert devmode.read()["applied"] is None


def test_the_host_never_reads_an_applied_record_from_the_mirror(isolated_state):
    # The box can write the mirror: a record planted there says nothing on your computer.
    isolated_state["mirror"].write_text(json.dumps({"applied": _RECORD}))
    assert devmode.applied() is None
    assert devmode.read()["applied"] is None


# ── per-worktree reconcile set (the ONE supervisor serves N worktrees) ──────────────────


def test_active_worktrees_from_engine_devboxes(monkeypatch):
    from foldyard import config

    monkeypatch.setattr(config, "project_prefix", lambda: "proj")
    monkeypatch.setattr(devmode, "worktree_keys", lambda: ["", "feat", "idle"])

    # The engine reports main's + feat's devbox up, but not idle's → only those two are reconciled.
    class _R:
        returncode = 0
        stdout = "proj-devbox\nproj-feat-devbox\nproj-postgres\n"

    monkeypatch.setattr(devmode.subprocess, "run", lambda *a, **k: _R())
    assert devmode.up_worktrees() == ["", "feat"]
    assert devmode.active_worktrees() == ["", "feat"]


def test_engine_probes_carry_the_backend_socket_env(monkeypatch):
    # The TUI/state probes (`workspaces`, `up_worktrees`, `_box_env_hint`, reconcile's scopes) shell
    # the engine CLI directly. Bare, they only worked on the podman backend BY ACCIDENT — `podman
    # machine init` registers itself as podman's default connection, lima does not — so with
    # backend = "lima" a bare `podman ps` saw nothing and the TUI reported "□ no devbox" for a box
    # that was up the whole time. Every probe must carry the backend-resolved socket env.
    from foldyard import config, machine

    monkeypatch.setattr(config, "project_prefix", lambda: "proj")
    monkeypatch.setattr(devmode, "worktree_keys", lambda: [""])
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(machine, "socket", lambda: "unix:///lima/sock/podman.sock")

    seen: dict = {}

    class _R:
        returncode = 0
        stdout = "proj-devbox\n"

    def run(cmd, **kw):
        seen["env"] = kw.get("env")
        return _R()

    monkeypatch.setattr(devmode.subprocess, "run", run)
    assert devmode.up_worktrees() == [""]
    assert seen["env"]["CONTAINER_HOST"] == "unix:///lima/sock/podman.sock"
    assert seen["env"]["DOCKER_HOST"] == "unix:///lima/sock/podman.sock"


def test_engine_probe_env_preset_docker_host_wins(monkeypatch):
    # In-box (or an operator override) DOCKER_HOST is already the right socket — never clobber it,
    # and never touch the backend (in-box there is no VM to ask).
    from foldyard import machine

    monkeypatch.setenv("DOCKER_HOST", "unix:///preset.sock")
    called: list[int] = []
    monkeypatch.setattr(machine, "socket", lambda: called.append(1) or "unix:///other.sock")
    env = devmode._engine_env()
    assert env["DOCKER_HOST"] == "unix:///preset.sock" and not called


def test_engine_probe_env_degrades_to_ambient_without_a_machine(monkeypatch):
    # No machine yet (socket() raises) → the probe runs with the ambient env and fails exactly as
    # before, surfacing as "engine unreachable" rather than a crash.
    from foldyard import machine

    monkeypatch.delenv("DOCKER_HOST", raising=False)

    def boom():
        raise RuntimeError("no machine")

    monkeypatch.setattr(machine, "socket", boom)
    env = devmode._engine_env()
    assert "DOCKER_HOST" not in env


@pytest.mark.parametrize("sock", ["", "unix://"])
def test_engine_probe_env_never_names_an_empty_socket(monkeypatch, sock):
    # A backend with no machine answers without raising: Lima with "", podman with a bare
    # "unix://" (its failed inspect's empty path). Neither is a socket to hand the engine CLI.
    from foldyard import machine

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    monkeypatch.setattr(machine, "socket", lambda: sock)
    env = devmode._engine_env()
    assert "DOCKER_HOST" not in env and "CONTAINER_HOST" not in env


def test_up_worktrees_sanitizes_slashes_to_match_stack_podman_project(monkeypatch):
    # stack._context sanitizes '/' -> '-' when computing PODMAN_PROJECT (a branch-derived
    # worktree name like "feat/x" can't appear in a podman project/container name), so the
    # devbox container is actually named "proj-feat-x-devbox". up_worktrees must compute the
    # same sanitized name or it'll never match and silently report the worktree as down.
    from foldyard import config

    monkeypatch.setattr(config, "project_prefix", lambda: "proj")
    monkeypatch.setattr(devmode, "worktree_keys", lambda: ["", "feat/x"])

    class _R:
        returncode = 0
        stdout = "proj-devbox\nproj-feat-x-devbox\n"

    monkeypatch.setattr(devmode.subprocess, "run", lambda *a, **k: _R())
    assert devmode.up_worktrees() == ["", "feat/x"]


def test_active_worktrees_falls_back_to_main_when_engine_unreachable(monkeypatch):
    monkeypatch.setattr(devmode, "worktree_keys", lambda: ["", "feat"])

    def _boom(*a, **k):
        raise OSError("no engine")

    monkeypatch.setattr(devmode.subprocess, "run", _boom)
    # A deleted/stopped machine has NO up boxes (nothing may write repo mirrors)…
    assert devmode.up_worktrees() == []
    # …but the daemon-serving set still falls back to main's proxy.
    assert devmode.active_worktrees() == [""]


def test_no_up_boxes_still_serves_main_daemons_but_reports_none_up(monkeypatch):
    from foldyard import config

    monkeypatch.setattr(config, "project_prefix", lambda: "proj")
    monkeypatch.setattr(devmode, "worktree_keys", lambda: ["", "feat"])

    class _R:
        returncode = 0
        stdout = "proj-postgres\n"  # engine reachable, but no devbox container up

    monkeypatch.setattr(devmode.subprocess, "run", lambda *a, **k: _R())
    assert devmode.up_worktrees() == []
    assert devmode.active_worktrees() == [""]


# A host launch (`fy up` / `fy box up` / `fy box build`) marks the worktree it brings up BEFORE
# that worktree's box exists, so its daemons — and main's proxy, which every build goes through —
# are served while it builds, not only from the tick after its box appears.


def _dead_launch(launches, name: str, wt: str) -> None:
    """A launch marker whose launcher is gone: written, its lock released."""
    launches.mkdir(parents=True, exist_ok=True)
    (launches / f"{name}.json").write_text(json.dumps({"worktree": wt}))


def _launch(launches, name: str, wt: str) -> int:
    """A launch marker as `supervisor._mark_launch` leaves it: written, and LOCKED for as long as
    its launcher lives. Returns the fd holding the lock (closing it is what dying does)."""
    import fcntl

    _dead_launch(launches, name, wt)
    fd = os.open(launches / f"{name}.json", os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_a_launching_worktree_is_served_with_main_before_its_box_is_up(monkeypatch, tmp_path):
    monkeypatch.setenv("FOLDYARD_LAUNCHES_DIR", str(tmp_path))
    monkeypatch.setattr(devmode, "worktree_keys", lambda: ["", "feat", "other"])
    fd = _launch(tmp_path, "101", "other")
    try:
        # feat's box is up, main's isn't: main's proxy port — the one builds use — had no listener.
        assert devmode.active_worktrees(["feat"]) == ["feat", "", "other"]
    finally:
        os.close(fd)


def test_a_dead_launchers_marker_is_ignored_and_swept(monkeypatch, tmp_path):
    # Judged by its lock, never its pid: a SIGKILLed launcher runs no atexit, and its pid may
    # already be another process's — but the kernel released its lock either way.
    monkeypatch.setenv("FOLDYARD_LAUNCHES_DIR", str(tmp_path))
    monkeypatch.setattr(devmode, "worktree_keys", lambda: ["", "feat"])
    _dead_launch(tmp_path, str(os.getpid()), "feat")  # a LIVE pid, but nobody holds its lock
    assert devmode.active_worktrees([]) == [""]
    assert not (tmp_path / f"{os.getpid()}.json").exists()


def test_the_sweep_never_removes_a_marker_renamed_in_after_its_probe(monkeypatch, tmp_path):
    # The sweep opens a marker, finds its lock free, and removes it — by NAME. A second launch in
    # one process keeps its pid, so it renames a fresh, locked marker over that name and only then
    # releases the old one: a sweep that opened the old file just before gets its lock just after,
    # and unlinking by name would take the live launcher's marker with it.
    import fcntl

    monkeypatch.setenv("FOLDYARD_LAUNCHES_DIR", str(tmp_path))
    monkeypatch.setattr(devmode, "worktree_keys", lambda: ["", "feat"])
    _dead_launch(tmp_path, "101", "feat")
    held: list[int] = []
    real_flock = fcntl.flock

    def relaunch_then_flock(fd, op):
        if not held:  # the probe of the OLD marker: the relaunch lands first
            staging = tmp_path / "101.tmp"
            staging.write_text(json.dumps({"worktree": "feat"}))
            held.append(os.open(staging, os.O_RDONLY))
            real_flock(held[0], fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.replace(staging, tmp_path / "101.json")
        return real_flock(fd, op)

    monkeypatch.setattr(devmode.fcntl, "flock", relaunch_then_flock)
    try:
        devmode.launching_worktrees()
        monkeypatch.setattr(devmode.fcntl, "flock", real_flock)
        assert (tmp_path / "101.json").exists()
        assert devmode.launching_worktrees() == {"feat"}  # served from the next tick
    finally:
        for fd in held:
            os.close(fd)


def test_a_marker_for_an_unregistered_worktree_is_not_served(monkeypatch, tmp_path):
    # The registry is the host's own record of its worktrees; a marker can't widen it.
    monkeypatch.setenv("FOLDYARD_LAUNCHES_DIR", str(tmp_path))
    monkeypatch.setattr(devmode, "worktree_keys", lambda: ["", "feat"])
    fd = _launch(tmp_path, "101", "stray")
    try:
        assert devmode.active_worktrees(["feat"]) == ["feat"]
    finally:
        os.close(fd)


def _worktree_layout(tmp_path):
    """A primary checkout + one sibling worktree on disk, as `git worktree add` leaves them."""
    main = tmp_path / "repo"
    main.mkdir()
    (main / "foldyard.toml").write_text('[project]\nname = "p"\n')
    feat = tmp_path / "repo-worktrees" / "feat"
    feat.mkdir(parents=True)
    (feat / "foldyard.toml").write_text('[project]\nname = "p"\n')
    (feat / ".git").write_text("gitdir: ../../repo/.git/worktrees/feat\n")
    return main, feat


def test_workspaces_lists_every_checkout_from_inside_a_worktree(monkeypatch, tmp_path):
    # Run from a worktree, `config.repo_root()` stops at THAT checkout's foldyard.toml — so
    # anchoring the workspace list on it resolved worktrees_root to a `<worktree>-worktrees` dir
    # that doesn't exist, and the TUI showed a single card labelled "main" whose path was the
    # worktree: no sibling worktree could be seen or acted on from any worktree. The set of
    # workspaces is a property of the REPO, so it anchors on main_repo() and is identical wherever
    # fy runs.
    from pathlib import Path

    from foldyard import config

    main, feat = _worktree_layout(tmp_path)
    monkeypatch.setattr(config, "repo_root", lambda: feat)  # standing in the worktree
    monkeypatch.setattr(devmode, "main_repo", lambda: main)
    # The real default, kept a function of its base so the test still pins WHICH base is passed.
    monkeypatch.setattr(config, "worktrees_root", lambda base: Path(f"{base}-worktrees"))
    monkeypatch.setattr(config, "project_prefix", lambda: "proj")

    class _R:
        returncode = 0
        stdout = ""

    monkeypatch.setattr(devmode.subprocess, "run", lambda *a, **k: _R())
    spaces = devmode.workspaces()
    assert [(w["name"], w["path"]) for w in spaces] == [
        ("main", str(main)),
        ("feat", str(feat)),
    ]
    assert [w["project"] for w in spaces] == ["proj", "proj-feat"]


def test_current_workspace_follows_the_checkout_you_are_standing_in(monkeypatch, tmp_path):
    # What the TUI opens on: the whole list is visible from anywhere now, so the useful default
    # selection is the checkout you invoked fy from — the one a bare `fy up` here would act on.
    from pathlib import Path

    from foldyard import config

    main, feat = _worktree_layout(tmp_path)
    monkeypatch.setattr(devmode, "main_repo", lambda: main)
    monkeypatch.setattr(config, "worktrees_root", lambda base: Path(f"{base}-worktrees"))

    monkeypatch.setenv("WORKTREE", "feat")  # explicit target wins (the box always exports it)
    assert devmode.current_workspace() == "feat"
    monkeypatch.delenv("WORKTREE")
    monkeypatch.chdir(feat)  # …else inferred from CWD, exactly as the stack verbs infer it
    assert devmode.current_workspace() == "feat"
    monkeypatch.chdir(main)
    assert devmode.current_workspace() == "main"


def test_current_workspace_falls_back_to_main_when_it_cannot_resolve(monkeypatch, tmp_path):
    # Nothing about picking a default row may be able to take the TUI down: a non-git dir makes
    # main_repo() raise SystemExit (not an Exception), which an `except Exception` would let past.
    def boom():
        raise SystemExit(1)

    monkeypatch.setattr(devmode, "main_repo", boom)
    assert devmode.current_workspace() == "main"


@pytest.fixture
def host_checkouts(monkeypatch, tmp_path):
    """A main checkout + a worktree dir `feat` (with its own `[proxy]` table), on the host."""
    from foldyard import config

    main = tmp_path / "repo"
    main.mkdir()
    (main / "foldyard.toml").write_text('[project]\nname = "p"\n')
    wt = tmp_path / "repo-worktrees" / "feat"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: x\n")
    (wt / "foldyard.toml").write_text('[project]\nname = "p"\n[proxy]\n')
    monkeypatch.setattr(config, "repo_root", lambda: main)
    monkeypatch.setattr(devmode, "main_repo", lambda: main)
    monkeypatch.setattr(config, "worktrees_root", lambda _base: tmp_path / "repo-worktrees")
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    return main, wt


def test_worktree_config_keys_on_the_checkout(host_checkouts, register_worktree):
    from foldyard import config, configpin

    main, wt = host_checkouts
    register_worktree(main, "feat", wt)
    configpin.adopt(config.resolve(worktree="feat", repo=wt))

    # main → the ACTIVE config (current()); a worktree → resolved from ITS own checkout on disk.
    assert devmode.worktree_config("").worktree == ""
    feat_cfg = devmode.worktree_config("feat")
    assert feat_cfg.worktree == "feat" and feat_cfg.repo_root == wt.resolve()
    assert feat_cfg.has_table("proxy")  # reads the worktree's OWN foldyard.toml
    assert devmode.worktree_keys() == ["", "feat"]


def test_an_unregistered_worktree_dir_is_not_read_or_reconciled(host_checkouts):
    # A dir with `.git` in the box-writable worktrees root is not evidence the host may act on.
    _main, _wt = host_checkouts
    assert devmode.worktree_keys() == [""]
    assert devmode.worktree_config("feat").toml == {}


def test_a_registered_but_unadopted_worktree_reads_as_empty(host_checkouts, register_worktree):
    # Registered says the dir is the operator's; it doesn't say its config was reviewed.
    main, wt = host_checkouts
    register_worktree(main, "feat", wt)
    assert devmode.worktree_config("feat").toml == {}


def test_a_registered_worktree_swapped_for_a_symlink_reads_nothing(
    host_checkouts, register_worktree, tmp_path
):
    # The box replaces a registered checkout with a symlink to ANOTHER checkout on the host; the
    # host must not reconcile that checkout's (adopted) config for a box-controlled worktree.
    import shutil

    main, wt = host_checkouts
    register_worktree(main, "feat", wt)
    other = tmp_path / "other-project"
    other.mkdir()
    (other / ".git").mkdir()
    (other / "foldyard.toml").write_text('[project]\nname = "other"\n[[inject]]\n')
    shutil.rmtree(wt)
    wt.symlink_to(other)
    assert devmode.worktree_keys() == [""]
    assert devmode.worktree_config("feat").toml == {}


def test_worktree_config_main_ignores_ambient_worktree(monkeypatch, tmp_path):
    from foldyard import config, configpin

    main = tmp_path / "repo"
    main.mkdir()
    (main / "foldyard.toml").write_text('[project]\nname = "primary"\n')
    feat = tmp_path / "repo-worktrees" / "feat"
    feat.mkdir(parents=True)
    (feat / "foldyard.toml").write_text('[project]\nname = "feat"\n[proxy]\n')
    monkeypatch.setenv("WORKTREE", "feat")
    monkeypatch.setattr(devmode, "main_repo", lambda: main)
    monkeypatch.setattr(config, "repo_root", lambda: feat)
    monkeypatch.setattr(config, "worktrees_root", lambda _base: tmp_path / "repo-worktrees")
    configpin.adopt(config.resolve(worktree="", repo=main))

    cfg = devmode.worktree_config("")
    assert cfg.worktree == ""
    assert cfg.repo_root == main.resolve()
    assert cfg.project() == "primary"


def test_worktree_config_main_ignores_bound_worktree(monkeypatch, tmp_path):
    from foldyard import config

    main = tmp_path / "repo"
    main.mkdir()
    (main / "foldyard.toml").write_text('[project]\nname = "primary"\n')
    monkeypatch.setattr(devmode, "main_repo", lambda: main)
    bound = config.Config(repo_root=tmp_path / "repo-worktrees" / "feat", worktree="feat", toml={})
    with config.using(bound):
        cfg = devmode.worktree_config("")
    assert cfg.worktree == ""
    assert cfg.repo_root == main.resolve()


# ── env derivation ────────────────────────────────────────────────────────────────────


def test_derive_env_routes_a_declared_injector_even_while_off(monkeypatch):
    # No [proxy] table, but the config declares injectors (github rows): the box is routed from
    # create time even with them off, so switching one on later needs no box recreate. (A project
    # declaring no injector and no [proxy] stays clean — test_plugins' gate tests pin that.)
    from foldyard import config

    monkeypatch.setattr(config, "proxy_enabled", lambda: False)
    assert "FY_PROXY" in devmode.derive_env({"gcp": "off", "github": "off"})


def test_derive_env_offline_routes_when_proxy_opted_in(monkeypatch):
    # Phase A′ — once the consumer opts into the proxy ([proxy] table), the box always routes,
    # even fully off (so capture toggles on a running box). gcp off contributes nothing.
    from foldyard import config

    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    assert devmode.derive_env({"gcp": "off", "github": "off"}) == {
        "FY_PROXY": f"{config.host_alias()}:41000"  # the project band's proxy base
    }


def test_derive_env_github_app_sets_proxy():
    assert "FY_PROXY" in devmode.derive_env({"gcp": "off", "github": "on"})


def test_derive_env_gcp_logs():
    env = devmode.derive_env({"gcp": "logs", "github": "off"})
    assert env["GCP_METADATA_HOST"] == "metadata-emulator:80"
    assert env["COMPOSE_PROFILES"] == "metadata"


def test_derive_env_gcp_sa_is_identity_only_storage_adds_cloudsql():
    # gcp=sa alone: metadata profile + the identity overlay, NO cloudsql (that's a data-plane
    # concern riding the storage axis now).
    # auth0=real pinned so this stays focused on the gcp/storage overlays (auth0 defaults to sim,
    # which would otherwise layer its own overlay — covered separately in test_plugins).
    env = devmode.derive_env({"gcp": "sa", "github": "off", "auth0": "real"})
    assert env["COMPOSE_PROFILES"] == "metadata"
    assert "FOLDYARD_COMPOSE_EXTRA" not in env
    from foldyard.plugins import registry

    overlays = registry().compose_overlays({"gcp": "sa", "github": "off", "auth0": "real"})
    assert any(o.endswith("compose.identity.yml") for o in overlays)
    # gcp=sa also layers the data-service identity overlay (per-service SAs — Phase 2).
    assert any(o.endswith("compose.identity-data.yml") for o in overlays)
    assert not any("storage" in o for o in overlays)
    # storage=staging (with the identity it requires) adds the cloudsql profile + its overlay.
    env = devmode.derive_env({"gcp": "sa", "storage": "staging", "github": "off", "auth0": "real"})
    assert env["COMPOSE_PROFILES"] == "metadata,cloudsql"
    overlays = registry().compose_overlays(
        {"gcp": "sa", "storage": "staging", "github": "off", "auth0": "real"}
    )
    assert [o.rsplit("/", 1)[-1] for o in overlays] == [
        "compose.identity.yml",
        "compose.identity-data.yml",
        "compose.storage-staging.yml",
    ]


def test_derive_env_gcp_user_no_box_relabel():
    # gcp=user no longer relabels the box (DEVBOX_SA sentinel is gone — the escalation moved to the
    # live minter), so the box wiring is mode-independent and a switch doesn't force a recreate.
    env = devmode.derive_env({"gcp": "user", "github": "off"})
    assert "DEVBOX_SA" not in env and env["GCP_METADATA_HOST"] == "metadata-emulator:80"


# ── desired_daemons (what `fy host` must run) ───────────────────────────────────────


def test_desired_daemons_offline_runs_only_the_always_on_proxy():
    # Phase A′ — always-on: the egress proxy runs for every mode, so the box never hits a dead
    # :8088. No gcp/github daemons when both are off. It always decrypts (ADR-0029).
    daemons = devmode.desired_daemons({"gcp": "off", "github": "off"})
    assert set(daemons) == {"egress-proxy"}
    assert daemons["egress-proxy"]["env"]["CAPTURE_MODE"] == "full"
    # Unbuffered, so each line reaches the supervisor's log when mitmdump writes it: buffered, a
    # line was stamped up to an hour late, and a block ending mid-line took the next [host] line.
    assert daemons["egress-proxy"]["env"]["PYTHONUNBUFFERED"] == "1"


def test_gh_proxy_app_spec():
    # The egress-proxy daemon is built by the `proxy` plugin from the `github-app` row's rule.
    from foldyard import config

    spec = devmode.desired_daemons({"gcp": "off", "github": "on"})["egress-proxy"]
    cmd = spec["live"]["data"]["rules"][0]["command"]
    # A PACKAGE module under foldyard's own interpreter — never a path inside the repo mount (that
    # was host-side execution of agent-writable code; see ADR-0023).
    assert "-m foldyard.plugins.github_app_token" in cmd
    assert f"--own-proxy-port {config.proxy_port()}" in cmd
    assert "PROXY_LOG_FILE" in spec["env"]
    # The App identity rides argv; nothing about one credential may gate the whole listener.
    assert "--app-id 1234567" in cmd and spec["requires"] == []
    assert spec["port"] == config.proxy_port()  # the project band's proxy base (main: no offset)


def test_gh_proxy_user_spec_needs_no_app_keys():
    spec = devmode.desired_daemons({"gcp": "off", "github-user": "on"})["egress-proxy"]
    assert spec["live"]["data"]["rules"][0]["command"].endswith("-m foldyard.plugins.gh_cli_token")
    assert spec["requires"] == []


# The SA emails are config-driven (foldyard.toml / env); set them via env so these
# assertions don't depend on the consumer repo's foldyard.toml or where tests run.
@pytest.fixture
def gcp_sas(monkeypatch):
    monkeypatch.setenv("DEVBOX_LOG_SA", "devbox-log-reader@p.iam.gserviceaccount.com")
    monkeypatch.setenv("APP_SERVICE_ACCOUNT", "app-runtime@p.iam.gserviceaccount.com")


def test_gcp_minter_logs_allowlist_is_log_reader_only(gcp_sas):
    allow = devmode.desired_daemons({"gcp": "logs", "github": "off"})["gcp-minter"]["env"][
        "GCP_SA_ALLOWLIST"
    ]
    assert "devbox-log-reader" in allow and "app-runtime" not in allow


def test_gcp_minter_sa_adds_runtime_sa(gcp_sas):
    allow = devmode.desired_daemons({"gcp": "sa", "github": "off"})["gcp-minter"]["env"][
        "GCP_SA_ALLOWLIST"
    ]
    assert "app-runtime" in allow


def test_gcp_minter_user_allows_user_token():
    spec = devmode.desired_daemons({"gcp": "user", "github": "off"})["gcp-minter"]
    assert spec["env"]["GCP_ALLOW_USER_TOKEN"] == "1"


# ── the host-side doctor hands plugins the CURRENT mode ────────────────────────────────


def test_doctor_passes_the_current_mode_to_plugin_checks(monkeypatch):
    # A plugin's host-side rows may depend on what the supervisor is asked to run right now (the
    # proxy's listener row is only a finding when the daemon is desired), so ctx carries the mode
    # the state file resolves to — the same `read()` the supervisor reconciles from.
    from conftest import GENERIC_TOML, make_config
    from foldyard.plugins import Plugin, Registry

    seen = []

    class Recorder(Plugin):
        name = "recorder"

        def doctor_checks(self, ctx):
            seen.append(ctx.mode)
            return ()

    reg = Registry([Recorder()], config=make_config(GENERIC_TOML))
    monkeypatch.setattr(devmode, "registry", lambda: reg)
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    monkeypatch.setattr(
        devmode, "read", lambda apply_expiry=True: {"mode": {"github": "on"}, "written": None}
    )
    list(devmode.doctor(deep=False))
    assert seen == [{"github": "on"}]


def test_in_box_doctor_hands_plugins_the_mirrors_mode(box_git, monkeypatch):
    # The box-side end-to-end checks (is the token really reaching requests?) only probe an ARMED
    # switch — so they get the mode the box can see, the mirror's. The github plugin used to read
    # that file itself; every kind now asks through the context.
    from conftest import GENERIC_TOML, make_config
    from foldyard.plugins import Plugin, Registry

    seen = []

    class Recorder(Plugin):
        name = "recorder"

        def box_doctor_checks(self, ctx):
            seen.append(ctx.mode)
            return ()

    reg = Registry([Recorder()], config=make_config(GENERIC_TOML))
    monkeypatch.setattr(devmode, "registry", lambda: reg)
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    monkeypatch.setattr(devmode, "_run", lambda cmd, timeout=8: (0, "ok"))
    monkeypatch.setattr(
        devmode, "read", lambda apply_expiry=True: {"mode": {"github": "on"}, "written": None}
    )
    list(devmode.doctor(deep=False))
    assert seen == [{"github": "on"}]


# ── the shadow-volume doctor check (in-tree dep dirs the box + host would share) ───────


def _tree(root, *paths: str) -> None:
    for p in paths:
        (root / p).mkdir(parents=True, exist_ok=True)


def _shadow_row(monkeypatch, root, covered: list[str]):
    monkeypatch.setattr(devmode.config, "repo_root", lambda: root)
    monkeypatch.setattr(devmode.config, "box_shadow_volumes", lambda: covered)
    (status, name, detail) = next(iter(devmode._shadow_volume_check()))
    assert name == "shadow volumes"
    return status, detail


def test_shadow_check_flags_undeclared_dep_dirs(tmp_path, monkeypatch):
    _tree(tmp_path, "api/.venv", "web/node_modules", "api/src")
    status, detail = _shadow_row(monkeypatch, tmp_path, [])
    assert status == "warn"  # never fail: sharing may be deliberate, or setup half-done
    assert '"api/.venv", "web/node_modules"' in detail
    assert "shadow_volumes" in detail and "warmup" in detail


def test_shadow_check_is_ok_once_every_dir_is_declared(tmp_path, monkeypatch):
    _tree(tmp_path, "api/.venv", "web/node_modules")
    status, detail = _shadow_row(monkeypatch, tmp_path, ["api/.venv", "web/node_modules"])
    # "declared", not "shadowed": the config can't say what the running box mounts (#91) — the
    # `box shadowing` row asks the box.
    assert status == "ok" and "2 declared" in detail


def test_shadow_check_never_descends_into_a_dep_dir(tmp_path, monkeypatch):
    # A venv/node_modules vendors its own copies; reporting them would bury the real finding
    # (and, unpruned, is what makes the walk unbounded). Pruned whether or not it's declared.
    _tree(tmp_path, "web/node_modules/pkg/node_modules", "api/.venv/lib/python3.12/venv")
    _, detail = _shadow_row(monkeypatch, tmp_path, ["web/node_modules"])
    # web/node_modules is declared, so it's silent — and its VENDORED copy inside must not
    # resurface as a separate, undeclared finding.
    assert "node_modules" not in detail
    assert '"api/.venv"' in detail and "python3.12" not in detail  # nor the venv's internals


def test_shadow_check_ambiguous_names_need_their_sibling_manifest(tmp_path, monkeypatch):
    # `target` is a Rust build dir AND an ordinary folder name — a bare match would warn on
    # every project that happens to have one, which is how a check trains people to ignore it.
    _tree(tmp_path, "docs/target", "rust/target")
    (tmp_path / "rust" / "Cargo.toml").write_text("")
    _, detail = _shadow_row(monkeypatch, tmp_path, [])
    assert '"rust/target"' in detail and "docs/target" not in detail


def test_shadow_check_respects_max_depth_and_survives_unreadable_dirs(tmp_path, monkeypatch):
    # Depth is the walk's only hard bound on an arbitrary consumer tree; an unreadable dir is
    # a permission/build race, not a reason to blow up the whole doctor run.
    deep = "/".join(f"d{i}" for i in range(devmode._SCAN_MAX_DEPTH + 2))
    _tree(tmp_path, f"{deep}/node_modules", "a/b/node_modules")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        status, detail = _shadow_row(monkeypatch, tmp_path, [])
    finally:
        locked.chmod(0o755)
    assert '"a/b/node_modules"' in detail and deep not in detail
    assert status == "warn"


# ── the box-shadowing doctor row (what the RUNNING box actually mounts — #91) ──────────


def _box_row_setup(tmp_path, monkeypatch, register_worktree, *, worktree="", inspect=None):
    """main + worktrees a and b registered; ``inspect`` → the box's ``{{json .Mounts}}`` (None →
    the inspect fails). The engine is stubbed, with a dead socket in its env."""
    main = tmp_path / "repo"
    main.mkdir()
    wt_root = devmode.config.worktrees_root(main)
    for name in ("a", "b"):
        register_worktree(main, name, wt_root / name)
    monkeypatch.setattr(devmode.config, "box_shadow_volumes", lambda: ["node_modules"])
    monkeypatch.setattr(devmode.config, "project_prefix", lambda: "acme")
    monkeypatch.setattr(devmode.config, "engine", lambda: "podman")
    monkeypatch.setattr(devmode.config, "in_box", lambda: False)
    monkeypatch.setattr(devmode.config, "active_worktree", lambda: worktree)
    from foldyard import stack

    monkeypatch.setattr(stack, "main_repo", lambda: main)
    monkeypatch.setattr(devmode, "_engine_env", lambda: {"DOCKER_HOST": "unix:///nonexistent/x"})
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        assert kw["env"]["DOCKER_HOST"] == "unix:///nonexistent/x"
        if inspect is None:
            return subprocess.CompletedProcess(cmd, 125, "", "no such container")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(inspect), "")

    from foldyard import box

    monkeypatch.setattr(box.subprocess, "run", fake_run)
    return main, wt_root, seen


def _vol(dest: str, name: str = "acme-elsewhere") -> dict:
    return {"Type": "volume", "Name": name, "Destination": dest, "RW": name != "acme-elsewhere"}


def test_box_shadow_row_is_ok_when_the_box_mounts_what_a_create_would(
    tmp_path, monkeypatch, register_worktree
):
    main = tmp_path / "repo"
    wt_root = devmode.config.worktrees_root(main)
    mounts = [
        _vol(f"{main}/node_modules", "acme-devbox-shadow-node_modules"),
        _vol(f"{wt_root}/a/node_modules"),
        _vol(f"{wt_root}/b/node_modules"),
    ]
    _, _, seen = _box_row_setup(tmp_path, monkeypatch, register_worktree, inspect=mounts)
    [(status, name, detail)] = list(devmode._box_shadow_check())
    assert (status, name) == ("ok", "box shadowing")
    assert "1 own dir shadowed" in detail and "2 in other checkouts masked" in detail
    assert seen == [["podman", "inspect", "acme-devbox", "--format", "{{json .Mounts}}"]]


def test_box_shadow_row_flags_a_late_worktree_the_box_does_not_mask(
    tmp_path, monkeypatch, register_worktree
):
    # The #91 shape: a worktree box, created before b was added — main's dir is masked, b's isn't.
    main = tmp_path / "repo"
    wt_root = devmode.config.worktrees_root(main)
    mounts = [
        _vol(f"{wt_root}/a/node_modules", "acme-a-devbox-shadow-node_modules"),
        _vol(f"{main}/node_modules"),
    ]
    _, _, seen = _box_row_setup(
        tmp_path, monkeypatch, register_worktree, worktree="a", inspect=mounts
    )
    [(status, name, detail)] = list(devmode._box_shadow_check())
    assert (status, name) == ("warn", "box shadowing")  # never fail
    assert f"{wt_root}/b/node_modules" in detail and f"{main}/node_modules" not in detail
    assert "WORKTREE=b fy box exec" in detail
    assert "WORKTREE=a fy box recreate" in detail
    # …and the way that needs no recreate: `fy box up` masks it in the running box
    assert "`WORKTREE=a fy box up` masks them in the running box" in detail
    assert seen[0][2] == "acme-a-devbox"


def test_box_shadow_row_counts_a_mask_added_while_the_box_ran(
    tmp_path, monkeypatch, register_worktree
):
    # `inspect` never lists a mask added after create; the kernel's view (crossinject.check) does.
    from foldyard import crossinject

    main = tmp_path / "repo"
    wt_root = devmode.config.worktrees_root(main)
    mounts = [_vol(f"{main}/node_modules", "acme-devbox-shadow-node_modules")]
    _box_row_setup(tmp_path, monkeypatch, register_worktree, inspect=mounts)
    live = {f"{wt_root}/a/node_modules", f"{wt_root}/b/node_modules"}
    monkeypatch.setattr(crossinject, "check", lambda *a, **k: live)
    [(status, _, detail)] = list(devmode._box_shadow_check())
    assert status == "ok" and "2 in other checkouts masked" in detail


def test_box_shadow_row_says_when_it_could_not_read_the_live_mounts(
    tmp_path, monkeypatch, register_worktree
):
    # Past the budget (or with no ssh route) the row falls back to the engine's record — and says
    # that a mask added while the box ran isn't in it, rather than claiming it's missing outright.
    from foldyard import crossinject

    main = tmp_path / "repo"
    wt_root = devmode.config.worktrees_root(main)
    mounts = [_vol(f"{main}/node_modules", "acme-devbox-shadow-node_modules")]
    _box_row_setup(tmp_path, monkeypatch, register_worktree, inspect=mounts)
    budgets: list[float] = []

    def slow(*a, timeout, **k):
        budgets.append(timeout)
        return None  # what check answers when the VM doesn't in time

    monkeypatch.setattr(crossinject, "check", slow)
    [(status, _, detail)] = list(devmode._box_shadow_check())
    assert status == "warn" and f"{wt_root}/a/node_modules" in detail
    assert "its live mounts couldn't be read just now" in detail
    assert budgets == [5]
    # …and read live, no such caveat
    monkeypatch.setattr(crossinject, "check", lambda *a, **k: set())
    [(_, _, detail)] = list(devmode._box_shadow_check())
    assert "couldn't be read just now" not in detail


def test_box_shadow_row_flags_own_dirs_that_are_plain_binds(
    tmp_path, monkeypatch, register_worktree
):
    main = tmp_path / "repo"
    wt_root = devmode.config.worktrees_root(main)
    mounts = [_vol(f"{wt_root}/a/node_modules"), _vol(f"{wt_root}/b/node_modules")]
    _box_row_setup(tmp_path, monkeypatch, register_worktree, inspect=mounts)
    [(status, _, detail)] = list(devmode._box_shadow_check())
    assert status == "warn"
    assert "node_modules" in detail and "not shadowed" in detail
    assert "fy box recreate" in detail


def test_box_shadow_row_says_nothing_without_a_box_or_declared_dirs(
    tmp_path, monkeypatch, register_worktree
):
    _box_row_setup(tmp_path, monkeypatch, register_worktree, inspect=None)
    assert list(devmode._box_shadow_check()) == []  # no box (or the engine couldn't say)
    monkeypatch.setattr(devmode.config, "box_shadow_volumes", lambda: [])
    assert list(devmode._box_shadow_check()) == []


def _in_box_row(tmp_path, monkeypatch, register_worktree, snapshot, mounts, *, stray=("c",)):
    """The row as the box's own doctor sees it: a, b on disk (registered on the host) plus each of
    ``stray`` (a checkout made with plain `git worktree add`), and ``snapshot`` as the box's
    FY_WORKTREE_OFFSETS (None → a box created before the host baked it in)."""
    from foldyard import crossmask

    _, wt_root, _ = _box_row_setup(tmp_path, monkeypatch, register_worktree, inspect=mounts)
    for name in stray:
        (wt_root / name).mkdir(parents=True)
        (wt_root / name / ".git").write_text("gitdir: x\n")
    monkeypatch.setattr(devmode.config, "in_box", lambda: True)
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    if snapshot is None:
        monkeypatch.delenv(crossmask.SNAPSHOT_ENV, raising=False)
    else:
        monkeypatch.setenv(crossmask.SNAPSHOT_ENV, json.dumps(snapshot))
    return list(devmode._box_shadow_check())


def _box_mounts(tmp_path, *masked):
    main = tmp_path / "repo"
    wt_root = devmode.config.worktrees_root(main)
    own = _vol(f"{main}/node_modules", "acme-devbox-shadow-node_modules")
    return [own, *(_vol(f"{wt_root}/{n}/node_modules") for n in masked)]


def test_box_shadow_row_in_the_box_names_an_unregistered_checkout_with_its_real_fix(
    tmp_path, monkeypatch, register_worktree
):
    # The real report: c was made with plain `git worktree add`, so the host masked it in no box,
    # and a recreate never would. It is NOT "added after the box was created".
    wt_root = devmode.config.worktrees_root(tmp_path / "repo")
    mounts = _box_mounts(tmp_path, "a", "b")
    [(status, name, detail)] = _in_box_row(
        tmp_path, monkeypatch, register_worktree, {"a": 1, "b": 2}, mounts
    )
    assert (status, name) == ("warn", "box shadowing")
    assert f"{wt_root}/c/node_modules" in detail
    assert "not registered with your computer when acme-devbox was created" in detail
    assert "`fy worktree add c`" in detail and "on your computer" in detail
    assert "added after" not in detail
    assert "WORKTREE=c fy box exec" not in detail  # its own box can't start until it's registered
    assert "fy box recreate" in detail  # …and then this one needs a recreate


def test_box_shadow_row_in_the_box_keeps_added_after_for_a_registered_worktree(
    tmp_path, monkeypatch, register_worktree
):
    # b was registered when the box was created but it lacks b's mask: a recreate does fix that.
    wt_root = devmode.config.worktrees_root(tmp_path / "repo")
    mounts = _box_mounts(tmp_path, "a")
    [(status, _, detail)] = _in_box_row(
        tmp_path, monkeypatch, register_worktree, {"a": 1, "b": 2}, mounts, stray=()
    )
    assert status == "warn"
    assert "added after acme-devbox was created" in detail
    assert f"{wt_root}/b/node_modules" in detail and "WORKTREE=b fy box exec" in detail
    assert "not registered" not in detail and "fy worktree add" not in detail
    assert "recreate it on your computer: `fy box recreate`" in detail


def test_box_shadow_row_in_the_box_tells_the_two_apart(tmp_path, monkeypatch, register_worktree):
    wt_root = devmode.config.worktrees_root(tmp_path / "repo")
    mounts = _box_mounts(tmp_path, "a")
    [(_, _, detail)] = _in_box_row(
        tmp_path, monkeypatch, register_worktree, {"a": 1, "b": 2}, mounts, stray=("c", "d")
    )
    added, _, unregistered = detail.partition("not registered")
    assert f"{wt_root}/b/node_modules" in added and f"{wt_root}/c/" not in added
    assert (
        f"{wt_root}/c/node_modules" in unregistered and f"{wt_root}/d/node_modules" in unregistered
    )
    assert f"{wt_root}/b/" not in unregistered
    assert "`fy worktree add c`" in unregistered and "`fy worktree add d`" in unregistered


def test_box_shadow_row_never_hands_your_computer_a_command_a_dir_name_can_subvert(
    tmp_path, monkeypatch, register_worktree
):
    # The names are box-writable dirs, and the fix is pasted into a host shell: a name with shell
    # syntax is quoted, and one `fy worktree add` would refuse gets no command at all.
    evil, reserved = "x$(touch pwned)", "-rf"
    mounts = _box_mounts(tmp_path, "a", "b")
    [(_, _, detail)] = _in_box_row(
        tmp_path, monkeypatch, register_worktree, {"a": 1, "b": 2}, mounts, stray=(evil, reserved)
    )
    assert "`fy worktree add 'x$(touch pwned)'`" in detail
    assert "fy worktree add x$(" not in detail
    assert "fy worktree add -rf" not in detail and "fy worktree add '-rf'" not in detail
    assert "'-rf' can't be registered under that name" in detail


def test_box_shadow_row_with_only_unregistrable_names_says_to_rename(
    tmp_path, monkeypatch, register_worktree
):
    mounts = _box_mounts(tmp_path, "a", "b")
    [(_, _, detail)] = _in_box_row(
        tmp_path, monkeypatch, register_worktree, {"a": 1, "b": 2}, mounts, stray=("main",)
    )
    assert "fy worktree add main" not in detail
    assert "rename" in detail and "fy box recreate" in detail


def test_box_shadow_row_in_an_older_box_quotes_an_on_disk_name_in_its_exec_hint(
    tmp_path, monkeypatch, register_worktree
):
    # Without the snapshot the "added after" names are the box-writable listing.
    mounts = _box_mounts(tmp_path, "a", "b")
    [(_, _, detail)] = _in_box_row(
        tmp_path, monkeypatch, register_worktree, None, mounts, stray=("x$(touch pwned)",)
    )
    assert "WORKTREE='x$(touch pwned)' fy box exec" in detail
    assert "WORKTREE=x$(" not in detail


def test_box_shadow_row_in_the_box_is_ok_only_without_unregistered_checkouts(
    tmp_path, monkeypatch, register_worktree
):
    mounts = _box_mounts(tmp_path, "a", "b")
    [(status, _, detail)] = _in_box_row(
        tmp_path, monkeypatch, register_worktree, {"a": 1, "b": 2}, mounts, stray=()
    )
    assert status == "ok" and "2 in other checkouts masked" in detail


def test_box_shadow_row_in_an_older_box_falls_back_and_says_what_it_cannot_tell(
    tmp_path, monkeypatch, register_worktree
):
    # No FY_WORKTREE_OFFSETS: every checkout on disk stands in for the registry, as before, and
    # the row says a recreate won't mask one your computer never registered.
    wt_root = devmode.config.worktrees_root(tmp_path / "repo")
    mounts = _box_mounts(tmp_path, "a", "b")
    [(status, _, detail)] = _in_box_row(tmp_path, monkeypatch, register_worktree, None, mounts)
    assert status == "warn"
    assert "added after acme-devbox was created" in detail
    assert f"{wt_root}/c/node_modules" in detail
    assert "fy worktree add <name>" in detail  # the limitation, and its way out


def test_doctor_asks_the_box_on_either_side(monkeypatch):
    for check in (
        "_version_window_check",
        "_git_config_check",
        "_shadow_volume_check",
        "_stack_shadow_check",
        "_stack_env_override_check",
        "_stack_container_env_check",
        "_disk_headroom_check",
    ):
        monkeypatch.setattr(devmode, check, lambda: iter(()))
    monkeypatch.setattr(devmode, "_box_shadow_check", lambda: iter([("ok", "box shadowing", "")]))
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    assert next(devmode.doctor()) == ("ok", "box shadowing", "")


def _stub_engine(monkeypatch, names: list[str], specs: list[dict], seen: list | None = None):
    """Stub devmode's engine calls for the stack check: `ps` returns `names`, `inspect` returns
    `specs`. NEVER let these tests reach a real socket — inside the box `_engine_env()` resolves
    the LIVE machine, and a stray verb there acts on the running stack for real (docs/dev/testing.md
    "Golden tests must never see a live engine socket")."""

    def fake_run(cmd, **kw):
        if seen is not None:
            seen.append(cmd)
        out = "\n".join(names) if cmd[1] == "ps" else json.dumps(specs)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(devmode.subprocess, "run", fake_run)
    monkeypatch.setattr(devmode, "_engine_env", dict)


def _spec(*mounts: tuple[str, str, str, bool], name: str = "") -> dict:
    spec: dict = {
        "Mounts": [{"Type": t, "Source": s, "Destination": d, "RW": rw} for t, s, d, rw in mounts]
    }
    if name:
        spec["Name"] = name
    return spec


def _stack_row(rows: list) -> tuple[str, str, str]:
    """The resolved row, having asserted doctor's placeholder contract: when the check speaks at
    all it emits exactly one 'running' spinner placeholder, resolved by a later REAL row of the
    same name. An unresolved placeholder leaves a live UI spinning on that row forever."""
    running = [r for r in rows if r[0] == "running"]
    real = [r for r in rows if r[0] != "running"]
    assert len(running) == 1 and len(real) == 1
    assert running[0][1] == real[0][1] == "stack shadowing"
    return real[0]


def test_stack_check_flags_dep_dirs_a_service_leaves_on_the_mount(tmp_path, monkeypatch):
    _tree(tmp_path, "web/node_modules", "api/.venv")
    monkeypatch.setattr(devmode.config, "repo_root", lambda: tmp_path)
    _stub_engine(
        monkeypatch,
        ["proj-web"],
        [_spec(("bind", f"{tmp_path}/web", "/app", True))],
    )
    (status, name, detail) = _stack_row(list(devmode._stack_shadow_check()))
    assert (status, name) == ("warn", "stack shadowing")
    assert "web/node_modules  →  proj-web" in detail
    assert "api/.venv" not in detail  # outside the service's bind — not its problem


def test_stack_check_counts_a_volume_on_the_path_or_any_parent_as_shadowed(tmp_path, monkeypatch):
    # `/app:vol` protects `/app/node_modules` exactly as `/app/node_modules:vol` does, so the
    # walk-up matters: testing the leaf alone would report a dir that is in fact masked.
    _tree(tmp_path, "web/node_modules", "api/.venv")
    monkeypatch.setattr(devmode.config, "repo_root", lambda: tmp_path)
    _stub_engine(
        monkeypatch,
        ["proj-web", "proj-api"],
        [
            _spec(
                ("bind", f"{tmp_path}/web", "/app", True),
                ("volume", "/vol/nm", "/app/node_modules", True),  # leaf
            ),
            _spec(
                ("bind", f"{tmp_path}/api", "/src", True),
                ("volume", "/vol/src", "/src", True),  # parent
            ),
        ],
    )
    (status, _, detail) = _stack_row(list(devmode._stack_shadow_check()))
    assert status == "ok" and "2 containers clean" in detail


# The box names the dirs in the checkout: the rows show each with its control characters as escapes.
_UNPRINTABLE = "\x1b]52;c;aGk=\x07\x9b2J\N{RIGHT-TO-LEFT OVERRIDE}"  # OSC 52, C1 CSI, bidi flip
_CONTROLS = {"\x1b", "\x07", "\x9b", "\N{RIGHT-TO-LEFT OVERRIDE}"}


def test_shadow_check_shows_a_box_chosen_dir_name_inert(tmp_path, monkeypatch):
    _tree(tmp_path, f"pkg{_UNPRINTABLE}/node_modules")
    _status, detail = _shadow_row(monkeypatch, tmp_path, [])
    assert "pkg\\x1b]52" in detail and not _CONTROLS & set(detail)


def test_stack_check_shows_a_box_chosen_dir_name_inert(tmp_path, monkeypatch):
    _tree(tmp_path, f"pkg{_UNPRINTABLE}/node_modules")
    monkeypatch.setattr(devmode.config, "repo_root", lambda: tmp_path)
    _stub_engine(monkeypatch, ["proj-web"], [_spec(("bind", str(tmp_path), "/app", True))])
    (_status, _, detail) = _stack_row(list(devmode._stack_shadow_check()))
    assert "pkg\\x1b]52" in detail and not _CONTROLS & set(detail)


def test_stack_check_ignores_read_only_binds(tmp_path, monkeypatch):
    # A :ro checkout mount can't be clobbered by the container — Tangible's auth0-simulator
    # mounts its harness read-only and rsyncs out of it, which is correct and must not warn.
    _tree(tmp_path, "sim/node_modules")
    monkeypatch.setattr(devmode.config, "repo_root", lambda: tmp_path)
    _stub_engine(monkeypatch, ["proj-sim"], [_spec(("bind", f"{tmp_path}/sim", "/ro", False))])
    (status, _, detail) = _stack_row(list(devmode._stack_shadow_check()))
    assert status == "ok" and "1 container clean" in detail


def test_stack_check_is_scoped_to_the_active_worktrees_project(tmp_path, monkeypatch):
    # Each worktree's stack is its OWN compose project mounting its OWN checkout. Filtering by
    # the active project is what stops a worktree reporting main's paths (and vice versa).
    from conftest import FULL_TOML, make_config

    monkeypatch.setattr(devmode.config, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(devmode.config, "project_prefix", lambda: "acme")
    seen: list = []
    _stub_engine(monkeypatch, [], [], seen=seen)
    assert devmode.active_project() == "acme"  # main checkout
    list(devmode._stack_shadow_check())
    assert "label=com.docker.compose.project=acme" in seen[0]
    seen.clear()
    with devmode.config.using(make_config(FULL_TOML, worktree="my-feature")):
        assert devmode.active_project() == "acme-my-feature"
        list(devmode._stack_shadow_check())
    assert "label=com.docker.compose.project=acme-my-feature" in seen[0]


def test_stack_check_names_each_row_from_its_own_spec(tmp_path, monkeypatch):
    # `inspect` promises nothing about echoing its arguments back in order, and pairing the `ps`
    # names with the specs by position turns any reordering into a finding filed against the wrong
    # container — which sends the reader to a service whose mounts are fine. Docker's Name carries
    # a leading slash, podman's doesn't; both must resolve. The devbox filter is re-applied to the
    # derived name, since the `ps` list no longer decides who is who.
    _tree(tmp_path, "web/node_modules", "api/.venv")
    monkeypatch.setattr(devmode.config, "repo_root", lambda: tmp_path)
    _stub_engine(
        monkeypatch,
        ["proj-web", "proj-api"],
        [  # reversed relative to the `ps` order, plus a devbox the ps filter never saw
            _spec(("bind", f"{tmp_path}/api", "/app", True), name="proj-api"),
            _spec(("bind", f"{tmp_path}/web", "/app", True), name="/proj-web"),
            _spec(("bind", str(tmp_path), "/repo", True), name="proj-devbox"),
        ],
    )
    (status, _, detail) = _stack_row(list(devmode._stack_shadow_check()))
    assert status == "warn"
    assert "web/node_modules  →  proj-web" in detail
    assert "api/.venv  →  proj-api" in detail
    assert "devbox" not in detail


def test_stack_check_skips_the_devbox_and_says_nothing_with_no_stack(tmp_path, monkeypatch):
    # The devbox is the OTHER row's subject; reporting it twice teaches people to skim. And a
    # stack-less project must get no stack row at all — "no containers" is not a finding.
    _tree(tmp_path, "web/node_modules")
    monkeypatch.setattr(devmode.config, "repo_root", lambda: tmp_path)
    _stub_engine(monkeypatch, ["acme-devbox"], [_spec(("bind", str(tmp_path), "/repo", True))])
    assert list(devmode._stack_shadow_check()) == []


def test_stack_check_stays_silent_when_the_engine_is_unreachable(tmp_path, monkeypatch):
    # doctor already carries an "engine socket" row; a second red row for the same cause is noise.
    monkeypatch.setattr(devmode.config, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(devmode, "_engine_env", dict)
    monkeypatch.setattr(
        devmode.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "no")
    )
    assert list(devmode._stack_shadow_check()) == []


# ── the stack-env doctor row (compose settings that override what the walled VM provides) ──


def test_stack_env_overrides_flags_a_set_value_and_the_staged_ca_mount():
    doc = {
        "services": {
            "app": {
                "environment": {
                    "HTTPS_PROXY": "http://192.168.5.2:42200",
                    "NODE_EXTRA_CA_CERTS": "/etc/dev-proxy-ca/mitmproxy-ca-cert.pem",
                    "NODE_USE_ENV_PROXY": "1",  # the app's to set: foldyard doesn't, here
                    "NO_PROXY": "localhost,kong",
                },
                "volumes": ["./.devbox-ca:/etc/dev-proxy-ca:ro", "./src:/app/src"],
            },
            "worker": {
                "environment": {"NPM_CONFIG_HTTPS_PROXY": "http://x"},  # npm reads any case
                "volumes": [
                    {
                        "type": "bind",
                        "source": "/repo/.devbox-ca/mitmproxy-ca-cert.pem",
                        "target": "/ca.pem",
                    },
                    {"type": "volume", "source": "data", "target": "/data"},
                ],
            },
        }
    }
    assert devmode.stack_env_overrides(doc) == {
        "app": ["HTTPS_PROXY", "NODE_EXTRA_CA_CERTS", "the .devbox-ca mount (./.devbox-ca)"],
        "worker": [
            "NPM_CONFIG_HTTPS_PROXY",
            "the .devbox-ca mount (/repo/.devbox-ca/mitmproxy-ca-cert.pem)",
        ],
    }


def test_stack_env_overrides_leaves_a_blanked_value_alone():
    # Services that only talk to the rest of the stack blank the proxy env on purpose (podman
    # would otherwise send even their healthchecks to the proxy) — legitimate, never a finding.
    # A bare key (`- HTTPS_PROXY`, rendered as null) passes the compose client's own value through.
    doc = {
        "services": {
            "db": {
                "environment": {"HTTP_PROXY": "", "HTTPS_PROXY": "", "http_proxy": None},
                "volumes": ["pgdata:/var/lib/postgresql/data"],
            },
            "cache": {"environment": ["https_proxy=", "SSL_CERT_FILE"]},
            "bare": {},
        }
    }
    assert devmode.stack_env_overrides(doc) == {}


def test_stack_env_overrides_reads_the_list_form_too():
    doc = {"services": {"api": {"environment": ["SSL_CERT_FILE=/etc/ssl/mine.pem", "FOO=1"]}}}
    assert devmode.stack_env_overrides(doc) == {"api": ["SSL_CERT_FILE"]}


def test_stack_env_names_are_what_the_walled_vm_provides():
    # The doctor's list is hand-kept beside the wall script that provides it: every name the
    # walled VM sets in every container (the proxy env podman propagates, the CA drop-in, the npm
    # drop-in) — minus NO_PROXY, which a consumer must extend, and nothing more.
    import re

    from foldyard import machine

    text = machine._wall_asset().read_text()
    proxy_env = text[text.index('90-fy-wall-proxy.conf" <<EOF\n') :].split("\nEOF\n", 1)[0]
    ca = text[text.index("90-fy-proxy-ca.conf.tmp <<'EOF'\n") :].split("\nEOF\n", 1)[0]
    npm = text[text.index("92-fy-proxy-npm.conf.tmp <<EOF\n") :].split("\nEOF\n", 1)[0]
    names = set(re.findall(r"^([A-Za-z_]+)=", proxy_env.split("\n", 1)[1], flags=re.M))
    names |= set(re.findall(r'"([A-Za-z_]+)=', ca + npm))
    assert names - {"NO_PROXY", "no_proxy"} == set(devmode.STACK_PROVIDED_ENV)


def _stack_env_config(monkeypatch, *, firewall=True, compose=True, doc=None):
    monkeypatch.setattr(devmode.config, "machine_wall", lambda: firewall)
    monkeypatch.setattr(devmode.config, "has_compose_stack", lambda: compose)
    monkeypatch.setattr(devmode, "_rendered_compose", lambda: doc)


def test_stack_env_check_warns_per_service_and_points_at_the_docs(monkeypatch):
    doc = {
        "services": {
            "app": {"environment": {"HTTPS_PROXY": "http://gw:1", "SSL_CERT_FILE": "/x"}},
            "db": {"environment": {"HTTPS_PROXY": ""}},
        }
    }
    _stack_env_config(monkeypatch, doc=doc)
    [(status, name, detail)] = list(devmode._stack_env_override_check())
    assert (status, name) == ("warn", "stack env overrides")
    assert "app: HTTPS_PROXY, SSL_CERT_FILE" in detail
    assert "db" not in detail
    assert "foldyard already provides" in detail and "takes precedence" in detail
    assert "private CA" in detail and "`fy docs networking`" in detail


def test_stack_env_check_is_ok_when_compose_leaves_them_alone(monkeypatch):
    _stack_env_config(monkeypatch, doc={"services": {"app": {"environment": {"FOO": "1"}}}})
    assert [r[:2] for r in devmode._stack_env_override_check()] == [("ok", "stack env overrides")]


@pytest.mark.parametrize(
    ("firewall", "compose", "doc"),
    [
        (False, True, {"services": {"app": {"environment": {"HTTPS_PROXY": "http://x"}}}}),
        (True, False, {"services": {"app": {"environment": {"HTTPS_PROXY": "http://x"}}}}),
        (True, True, None),  # compose didn't render: quiet, never a guess
    ],
)
def test_stack_env_check_says_nothing_without_the_firewall_a_stack_or_a_render(
    monkeypatch, firewall, compose, doc
):
    # Without the VM firewall foldyard provides none of it, so a compose value is the only one.
    _stack_env_config(monkeypatch, firewall=firewall, compose=compose, doc=doc)
    assert list(devmode._stack_env_override_check()) == []


def test_rendered_compose_is_none_when_the_stack_cant_be_resolved(monkeypatch):
    from foldyard import stack

    def refused(**kw):
        raise SystemExit(1)

    monkeypatch.setattr(stack, "resolve", refused)
    assert devmode._rendered_compose() is None


def test_rendered_compose_never_provisions_the_vm(monkeypatch):
    from foldyard import stack

    seen = {}

    def resolve(**kw):
        seen.update(kw)
        return "ctx"

    monkeypatch.setattr(stack, "resolve", resolve)
    monkeypatch.setattr(stack, "_render_config", lambda ctx, **kw: {"services": {}})
    assert devmode._rendered_compose() == {"services": {}}
    assert seen == {"no_machine": True}


def test_doctor_runs_both_stack_env_checks_on_either_side(monkeypatch):
    monkeypatch.setattr(
        devmode, "_stack_env_override_check", lambda: iter([("ok", "stack env overrides", "x")])
    )
    monkeypatch.setattr(
        devmode, "_stack_container_env_check", lambda: iter([("ok", "stack container env", "y")])
    )
    for check in (
        "_version_window_check",
        "_git_config_check",
        "_shadow_volume_check",
        "_stack_shadow_check",
        "_disk_headroom_check",
    ):
        monkeypatch.setattr(devmode, check, lambda: iter(()))
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    rows = devmode.doctor()
    assert next(rows) == ("ok", "stack env overrides", "x")
    assert next(rows) == ("ok", "stack container env", "y")


# ── the container-env doctor row (what the RUNNING containers ended up with) ─────────────

_PROXY = "http://192.168.5.2:42200"
_CA = "/etc/fy-proxy-ca.pem"
_BUNDLE = "/etc/fy-proxy-ca-combined.pem"


def _expected() -> dict[str, str]:
    return devmode.stack_expected_env(_PROXY)


def _provided(**over: str | None) -> list[str]:
    """A container env as the walled VM gives it, with ``over`` changing (or, as None, dropping)
    single names — plus some of the container's own, which the row must ignore."""
    env = dict(_expected())
    for name, value in over.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return ["PATH=/usr/bin", "NO_PROXY=localhost,kong", *(f"{k}={v}" for k, v in env.items())]


def _F(kind: str, name: str, value: str = "", expected: str = "") -> devmode.EnvFinding:
    return devmode.EnvFinding(kind, name, value, expected)


def test_stack_expected_env_covers_every_provided_name():
    assert _expected() == {
        "HTTP_PROXY": _PROXY,
        "HTTPS_PROXY": _PROXY,
        "http_proxy": _PROXY,
        "https_proxy": _PROXY,
        "NODE_EXTRA_CA_CERTS": _CA,
        "SSL_CERT_FILE": _BUNDLE,
        "REQUESTS_CA_BUNDLE": _BUNDLE,
        "GIT_SSL_CAINFO": _BUNDLE,
        "npm_config_https_proxy": _PROXY,
        "npm_config_proxy": _PROXY,
    }
    assert set(_expected()) == set(devmode.STACK_PROVIDED_ENV)


def test_stack_ca_env_is_what_the_wall_script_sets():
    # The CA paths are hand-kept beside the script that mounts and names them, twice there: the
    # containers.conf drop-in for running containers, and the runtime wrapper for build steps.
    import re

    from foldyard import machine

    text = machine._wall_asset().read_text()
    dropin = text[text.index("90-fy-proxy-ca.conf.tmp <<'EOF'\n") :].split("\nEOF\n", 1)[0]
    assert dict(re.findall(r'"([A-Z_]+)=(/[^"]+)"', dropin)) == devmode.STACK_CA_ENV
    wrapper = text[text.index("<<'__FY_CA_ENV__'\n") :].split("\n__FY_CA_ENV__\n", 1)[0]
    paths = dict(re.findall(r'^(CA|BUNDLE) = "([^"]+)"$', wrapper, flags=re.M))
    pairs = re.findall(r'\("([A-Z_]+)", (CA|BUNDLE)\)', wrapper)
    assert {name: paths[ref] for name, ref in pairs} == devmode.STACK_CA_ENV


def test_container_env_findings_are_empty_when_values_match_foldyards():
    # Restating foldyard's own value (compose, or an image) is fine here; a trailing slash on a
    # proxy URL is the same proxy.
    envs = {
        "app": _provided(),
        "api": _provided(HTTPS_PROXY=_PROXY + "/", NPM_CONFIG_PROXY=_PROXY),
    }
    assert devmode.stack_container_env_findings(envs, _expected()) == {}


def test_container_env_findings_name_a_ca_variable_set_elsewhere():
    envs = {
        "app": _provided(SSL_CERT_FILE="/etc/ssl/certs/ca-certificates.crt"),
        "web": _provided(NODE_EXTRA_CA_CERTS="/certs/corp.pem", GIT_SSL_CAINFO="/g.pem"),
    }
    assert devmode.stack_container_env_findings(envs, _expected()) == {
        "app": [_F("ca", "SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt", _BUNDLE)],
        "web": [
            _F("ca", "NODE_EXTRA_CA_CERTS", "/certs/corp.pem", _CA),
            _F("ca", "GIT_SSL_CAINFO", "/g.pem", _BUNDLE),
        ],
    }


def test_container_env_findings_name_a_stale_or_foreign_proxy():
    stale = "http://192.168.5.2:8088"
    envs = {
        "app": _provided(HTTPS_PROXY=stale, https_proxy=stale),
        # npm reads its settings in any case, so an image's upper-case spelling is the same setting
        "worker": _provided(NPM_CONFIG_HTTPS_PROXY="http://corp-proxy:3128"),
    }
    assert devmode.stack_container_env_findings(envs, _expected()) == {
        "app": [
            _F("proxy", "HTTPS_PROXY", stale, _PROXY),
            _F("proxy", "https_proxy", stale, _PROXY),
        ],
        "worker": [_F("proxy", "NPM_CONFIG_HTTPS_PROXY", "http://corp-proxy:3128", _PROXY)],
    }


def test_container_env_findings_name_what_a_proxied_container_lacks():
    # Created before the VM's defaults existed: podman's proxy env, but no CA env (or, created
    # before the npm drop-in, no npm pair). Only a recreate gives it them.
    no_ca = dict.fromkeys(devmode.STACK_CA_ENV)
    envs = {
        "old": _provided(**no_ca, npm_config_https_proxy=None, npm_config_proxy=None),
        "older-npm": _provided(npm_config_https_proxy=None, npm_config_proxy=None),
        # lower-case alone routes it too
        "lower": _provided(HTTPS_PROXY=None, SSL_CERT_FILE=None),
    }
    assert devmode.stack_container_env_findings(envs, _expected()) == {
        "old": [
            _F("missing", "NODE_EXTRA_CA_CERTS"),
            _F("missing", "SSL_CERT_FILE"),
            _F("missing", "REQUESTS_CA_BUNDLE"),
            _F("missing", "GIT_SSL_CAINFO"),
            _F("missing", "npm_config_https_proxy"),
            _F("missing", "npm_config_proxy"),
        ],
        "older-npm": [_F("missing", "npm_config_https_proxy"), _F("missing", "npm_config_proxy")],
        "lower": [_F("missing", "SSL_CERT_FILE")],
    }


def test_container_env_findings_count_an_upper_case_npm_setting_as_present():
    envs = {"app": _provided(npm_config_https_proxy=None, NPM_CONFIG_HTTPS_PROXY=_PROXY)}
    assert devmode.stack_container_env_findings(envs, _expected()) == {}


def test_container_env_findings_leave_a_container_off_the_proxy_alone():
    # repower's mail/supabase containers, verbatim: created before the CA defaults, and they blank
    # the proxy env, so they don't use the proxy and the missing CA env doesn't matter.
    blanked = [
        "HTTP_PROXY=",
        "NO_PROXY=*",
        "https_proxy=",
        "HTTPS_PROXY=",
        "http_proxy=",
        "no_proxy=*",
        "PATH=/usr/bin",
    ]
    no_proxy_at_all = ["PATH=/usr/bin"]  # podman's `http_proxy: false`: nothing propagated
    envs = {"mail": blanked, "db": no_proxy_at_all}
    assert devmode.stack_container_env_findings(envs, _expected()) == {}


def test_container_env_findings_treat_an_empty_value_as_deliberate():
    # An empty CA or npm variable was set on purpose (and isn't "created before the defaults":
    # the key exists). Neither a different value nor a missing one.
    envs = {"app": _provided(SSL_CERT_FILE="", npm_config_proxy="", HTTP_PROXY="")}
    assert devmode.stack_container_env_findings(envs, _expected()) == {}


def test_container_env_findings_survive_odd_entries_and_keep_the_last_duplicate():
    env = [*_provided(), "JUNK", "=", "SSL_CERT_FILE=/first.pem", f"SSL_CERT_FILE={_BUNDLE}"]
    assert devmode.stack_container_env_findings({"app": env}, _expected()) == {}


def test_container_env_findings_combine_kinds_in_one_container():
    envs = {"app": _provided(HTTPS_PROXY="http://x:1", SSL_CERT_FILE="/x.pem", GIT_SSL_CAINFO=None)}
    assert devmode.stack_container_env_findings(envs, _expected()) == {
        "app": [
            _F("proxy", "HTTPS_PROXY", "http://x:1", _PROXY),
            _F("ca", "SSL_CERT_FILE", "/x.pem", _BUNDLE),
            _F("missing", "GIT_SSL_CAINFO"),
        ]
    }


def _container_env_config(
    monkeypatch, envs, *, firewall=True, compose=True, unadopted=None, seen=None
):
    monkeypatch.setattr(devmode.config, "machine_wall", lambda: firewall)
    monkeypatch.setattr(devmode.config, "has_compose_stack", lambda: compose)
    monkeypatch.setattr(devmode.config, "unadopted_notice", lambda: unadopted)
    monkeypatch.setattr(devmode.config, "wall_proxy_url", lambda: _PROXY)

    def containers(project):
        if seen is not None:
            seen.append(project)
        return [(name, {"Config": {"Env": env}}) for name, env in envs.items()]

    monkeypatch.setattr(devmode, "_stack_containers", containers)


def test_container_env_check_warns_per_container_with_values_and_the_fix(monkeypatch):
    no_ca = dict.fromkeys(devmode.STACK_CA_ENV)
    envs = {
        "acme_app_1": _provided(SSL_CERT_FILE="/etc/ssl/mine.pem"),
        "acme_web_1": _provided(NODE_EXTRA_CA_CERTS="/corp.pem"),
        "acme_worker_1": _provided(HTTPS_PROXY="http://192.168.5.2:8088"),
        "acme_old_1": _provided(**no_ca),
        "acme_db_1": ["HTTPS_PROXY=", "https_proxy="],
    }
    _container_env_config(monkeypatch, envs)
    [(status, name, detail)] = list(devmode._stack_container_env_check())
    assert (status, name) == ("warn", "stack container env")
    assert "4 running containers" in detail
    assert (
        f"acme_app_1: SSL_CERT_FILE=/etc/ssl/mine.pem, not foldyard's {_BUNDLE}"
        " (replaces foldyard's trust" in detail
    )
    assert f"acme_web_1: NODE_EXTRA_CA_CERTS=/corp.pem, not foldyard's {_CA}" in detail
    assert "(Node adds it instead of foldyard's" in detail
    assert (
        f"acme_worker_1: HTTPS_PROXY=http://192.168.5.2:8088, not foldyard's {_PROXY}"
        " (a stale or foreign proxy)" in detail
    )
    assert (
        "acme_old_1: uses the proxy without NODE_EXTRA_CA_CERTS, SSL_CERT_FILE,"
        " REQUESTS_CA_BUNDLE, GIT_SSL_CAINFO" in detail
    )
    assert "acme_db_1" not in detail
    # one fix per kind, each on its own line, the docs pointer once at the end of them
    fixes = [line for line in detail.split("\n") if line.startswith("      → ")]
    assert len(fixes) == 2
    assert "`fy down && fy up`" in fixes[0] and "proxy's CA" in fixes[1]
    assert fixes[1].endswith("— `fy docs networking`")


def test_container_env_check_fix_names_only_what_applies(monkeypatch):
    _container_env_config(monkeypatch, {"a": _provided(SSL_CERT_FILE=None)})
    [(_, _, detail)] = list(devmode._stack_container_env_check())
    assert "`fy down && fy up`" in detail and "proxy's CA" not in detail.split("\n")[1]
    _container_env_config(monkeypatch, {"a": _provided(SSL_CERT_FILE="/x")})
    [(_, _, detail)] = list(devmode._stack_container_env_check())
    assert "`fy down && fy up`" not in detail and "`fy docs networking`" in detail


def test_container_env_check_is_ok_when_every_container_matches(monkeypatch):
    seen: list = []
    envs = {"acme_app_1": _provided(), "acme_db_1": ["HTTPS_PROXY="]}
    _container_env_config(monkeypatch, envs, seen=seen)
    monkeypatch.setattr(devmode, "active_project", lambda: "acme-feature")
    [(status, name, detail)] = list(devmode._stack_container_env_check())
    assert (status, name) == ("ok", "stack container env")
    assert "2 running containers" in detail
    assert seen == ["acme-feature"]  # the ACTIVE checkout's stack, as the shadow row reads it


def test_container_env_check_tolerates_a_spec_without_env(monkeypatch):
    _container_env_config(monkeypatch, {})
    monkeypatch.setattr(
        devmode,
        "_stack_containers",
        lambda project: [("a", {}), ("b", {"Config": None}), ("c", {"Config": {"Env": None}})],
    )
    assert [r[:2] for r in devmode._stack_container_env_check()] == [("ok", "stack container env")]


@pytest.mark.parametrize(
    ("firewall", "compose", "unadopted", "envs"),
    [
        (False, True, None, {"a": ["HTTPS_PROXY=http://x"]}),  # no firewall: nothing provided
        (True, False, None, {"a": ["HTTPS_PROXY=http://x"]}),  # no stack declared
        (True, True, "unadopted", {"a": ["HTTPS_PROXY=http://x"]}),  # the adopted-config row's
        (True, True, None, {}),  # nothing running (or the engine couldn't say)
    ],
)
def test_container_env_check_says_nothing_when_it_has_nothing_to_judge(
    monkeypatch, firewall, compose, unadopted, envs
):
    _container_env_config(
        monkeypatch, envs, firewall=firewall, compose=compose, unadopted=unadopted
    )
    assert list(devmode._stack_container_env_check()) == []


def test_container_env_check_stays_silent_when_the_engine_is_unreachable(tmp_path, monkeypatch):
    # The real container helper, against an engine that fails: no row, never an exception.
    monkeypatch.setattr(devmode.config, "machine_wall", lambda: True)
    monkeypatch.setattr(devmode.config, "has_compose_stack", lambda: True)
    monkeypatch.setattr(devmode.config, "unadopted_notice", lambda: None)
    monkeypatch.setattr(devmode, "_engine_env", dict)

    def unreachable(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(devmode.subprocess, "run", unreachable)
    assert list(devmode._stack_container_env_check()) == []


def test_stack_containers_reads_env_from_the_shared_inspect(monkeypatch):
    # The env row and the shadow row read the same ps + inspect, devbox excluded.
    _stub_engine(
        monkeypatch,
        ["proj_app_1", "proj-devbox"],
        [
            {"Name": "proj_app_1", "Config": {"Env": ["A=1"]}},
            {"Name": "proj-devbox", "Config": {"Env": ["B=2"]}},
        ],
    )
    assert devmode._stack_containers("proj") == [
        ("proj_app_1", {"Name": "proj_app_1", "Config": {"Env": ["A=1"]}})
    ]


# ── the engine-disk doctor row (shares `fy up`'s reclaim threshold) ────────────────────


def _disk_row(monkeypatch, headroom, seen: dict | None = None):
    from foldyard import stack

    def probe(env=None, **kw):
        if seen is not None:
            seen.update({"env": env, **kw})
        return headroom

    monkeypatch.setattr(stack, "disk_headroom", probe)
    return list(devmode._disk_headroom_check())


def test_disk_row_probes_like_the_other_read_only_engine_calls(monkeypatch):
    # Bare, the probe misses a lima backend (which registers no default podman connection), and
    # a 15s hang would stall the TUI's 5s doctor refresh.
    from foldyard import stack

    monkeypatch.setattr(devmode, "_engine_env", lambda: {"DOCKER_HOST": "unix:///nonexistent/x"})
    seen: dict = {}
    _disk_row(monkeypatch, stack.DiskHeadroom(used=1, total=90 * 1024**3), seen)
    assert seen["env"] == {"DOCKER_HOST": "unix:///nonexistent/x"} and seen["timeout"] == 5


def test_disk_row_warns_when_the_store_is_low(monkeypatch):
    from foldyard import stack

    rows = _disk_row(monkeypatch, stack.DiskHeadroom(used=87 * 1024**3, total=90 * 1024**3))
    assert len(rows) == 1
    status, name, detail = rows[0]
    assert (status, name) == ("warn", "engine disk")  # warn, never fail — it's still working
    assert "no space left on device" in detail and "fy reclaim" in detail


def test_disk_row_is_ok_with_headroom(monkeypatch):
    from foldyard import stack

    rows = _disk_row(monkeypatch, stack.DiskHeadroom(used=40 * 1024**3, total=90 * 1024**3))
    assert rows[0][0] == "ok"


def test_disk_row_is_absent_when_the_figure_is_unknown(monkeypatch):
    # No machine yet, a docker engine, a stopped VM: "unknown" is not a finding, and a row
    # that can't say anything true is worse than no row.
    assert _disk_row(monkeypatch, None) == []


# ── the shared-git-config doctor row (the lost-update signature, issue #6) ─────────────


def _git(repo, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _config_row(monkeypatch, repo):
    from foldyard import stack

    monkeypatch.setattr(stack, "main_repo", lambda: repo)
    return list(devmode._git_config_check())


@pytest.fixture
def scratch_repo(tmp_path):
    repo = tmp_path / "scratch"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", "git@example.com:acme/app.git")
    return repo


def test_git_config_row_is_ok_for_an_intact_config(monkeypatch, scratch_repo):
    rows = _config_row(monkeypatch, scratch_repo)
    assert len(rows) == 1
    status, name, detail = rows[0]
    assert (status, name) == ("ok", "shared git config")
    assert "1 remote" in detail


def test_git_config_row_fails_on_the_lost_update_signature(monkeypatch, scratch_repo):
    # What survived on the consumer repo: exactly the one key foldyard writes. git degrades
    # rather than errors on this file, so the damage only ever showed as a misleading `verify`
    # failure; doctor names it, with the recovery an operator would otherwise have to work out.
    (scratch_repo / ".git" / "config").write_text("[core]\n\tfileMode = false\n")
    status, name, detail = _config_row(monkeypatch, scratch_repo)[0]
    assert (status, name) == ("fail", "shared git config")
    assert "core.bare" in detail and "remote" in detail and "FETCH_HEAD" in detail


def test_git_config_row_warns_when_the_only_loss_is_the_remote(monkeypatch, scratch_repo):
    # git's own init keys intact but no remote: not the lost update, but `fy verify` cannot
    # prove the push refusal without an origin — say so here instead of there.
    _git(scratch_repo, "remote", "remove", "origin")
    status, name, detail = _config_row(monkeypatch, scratch_repo)[0]
    assert (status, name) == ("warn", "shared git config")
    assert "no remote" in detail and "verify" in detail


def test_git_config_row_is_absent_outside_a_git_repo(monkeypatch, tmp_path):
    # A stack-less scratch dir is not a finding about anyone's .git/config.
    assert _config_row(monkeypatch, tmp_path) == []


# ── the box-git-shim doctor rows (ADR-0021: box git IS the shim, its hooks whole) ──────────
# Every box-side git protection — the per-kernel index split, the ref checks under git's lock,
# the host-operation guard — lives in the shim at /usr/local/bin/git. Another git first on PATH,
# or a half-installed hooks dir, switches all of it off without a sound; in-box doctor says so.

_SHIM_ASSET = Path(devmode.__file__).parent / "assets" / "box" / "git-index-shim.sh"


def _install_shim(prefix: Path) -> Path:
    """As the box bootstrap does (``box._git_shim_step``): the shim written to ``<prefix>/bin/git``,
    then ITS OWN install branch lays ``libexec/foldyard-git-{hooks,bin}`` out beside it — so the
    rows are judged against the layout the shim really makes, not a test's idea of it."""
    shim = prefix / "bin" / "git"
    shim.parent.mkdir(parents=True, exist_ok=True)
    shim.write_bytes(_SHIM_ASSET.read_bytes())
    shim.chmod(0o755)
    env = {"PATH": f"{os.environ['PATH']}:/usr/bin:/bin", "FY_GIT_SHIM_INSTALL_HOOKS": "1"}
    subprocess.run([str(shim)], env=env, check=True, umask=0o022)
    return shim


@pytest.fixture
def box_git(monkeypatch, tmp_path):
    """A box whose git is foldyard's shim, installed the bootstrap's way and owned by "root" (the
    test's uid). Returns a setter for what PATH resolves `git` to, and the real libexec dir."""
    monkeypatch.setattr(devmode.config, "box_git_index_split", lambda: True)
    shim = _install_shim(tmp_path / "usr" / "local")
    for d in (shim.parent, shim.parent.parent):  # made under the test's umask: pin it
        d.chmod(0o755)
    monkeypatch.setattr(devmode, "_ROOT_UID", os.getuid())
    on_path: dict[str, str | None] = {"git": str(shim)}
    monkeypatch.setattr(devmode, "_git_on_path", lambda: on_path["git"])

    class Box:
        libexec = Path(os.path.realpath(tmp_path / "usr" / "local" / "libexec"))
        prefix = libexec.parent
        bin = prefix / "bin"
        hooks = libexec / "foldyard-git-hooks"
        bindir = libexec / "foldyard-git-bin"

        def __init__(self):
            self.shim = shim

        def resolve_to(self, path):
            on_path["git"] = None if path is None else str(path)

        def rows(self):
            return {name: (status, detail) for status, name, detail in devmode._git_shim_check()}

    return Box()


def test_git_shim_rows_ok_on_the_shim_the_bootstrap_installs(box_git):
    rows = box_git.rows()
    assert rows["git shim"][0] == "ok" and str(box_git.shim) in rows["git shim"][1]
    assert rows["git shim hooks"][0] == "ok", rows


def test_in_box_doctor_carries_the_git_shim_rows(box_git, monkeypatch):
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    monkeypatch.setattr(devmode, "_run", lambda cmd, timeout=8: (0, "ok"))
    names = [name for status, name, _ in devmode.doctor(deep=False) if status != "running"]
    assert "git shim" in names and "git shim hooks" in names


@pytest.mark.skipif(Path("/etc/dev-proxy-ca.pem").exists(), reason="a real box's CA is mounted")
def test_in_box_missing_proxy_ca_says_the_box_needs_recreating(box_git, monkeypatch):
    # The CA is bind-mounted at box CREATE, and only when it already exists on your computer: a
    # `fy host restart` makes one, but this box only gets it once it is recreated. The new box's
    # bootstrap now runs doctor, so a first box meets this row as it comes up.
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    monkeypatch.setattr(devmode, "_run", lambda cmd, timeout=8: (0, "ok"))
    rows = {n: (st, d) for st, n, d in devmode.doctor(deep=False) if st != "running"}
    status, detail = rows["egress proxy CA"]
    assert status != "ok" and "fy host restart" in detail and "fy box recreate" in detail


def test_host_side_doctor_has_no_git_shim_rows(box_git, monkeypatch):
    # Your computer's git is its own business; the shim is a box fact.
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    monkeypatch.setattr(devmode, "_run", lambda cmd, timeout=8: (0, "ok"))
    names = [name for _, name, _ in devmode.doctor(deep=False)]
    assert "git shim" not in names and "git shim hooks" not in names


def test_another_git_first_on_path_is_a_fail_naming_it_and_the_fix(box_git, tmp_path):
    # A toolchain's own git, a ~/.local/bin/git, /usr/bin ahead of /usr/local/bin: all of it is a
    # real git, and all of it runs without the split or the ref checks.
    other = tmp_path / "usr" / "bin" / "git"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"\x7fELF\x02\x01\x01 a real git binary")
    other.chmod(0o755)
    box_git.resolve_to(other)
    rows = box_git.rows()
    status, detail = rows["git shim"]
    assert status == "fail" and str(other) in detail and "not foldyard's shim" in detail
    assert "PATH" in detail and "fy box recreate" in detail
    assert "git shim hooks" not in rows  # nothing to judge beside a git that isn't the shim


def test_the_shim_is_known_by_its_content_not_its_path(box_git):
    # A consumer's own wrapper AT the shim's path is still not the shim.
    box_git.shim.write_text('#!/bin/sh\nexec /usr/bin/git "$@"\n')
    assert box_git.rows()["git shim"][0] == "fail"


def test_no_git_on_path_is_a_fail(box_git):
    box_git.resolve_to(None)
    status, detail = box_git.rows()["git shim"]
    assert status == "fail" and "no git on PATH" in detail


def test_a_symlink_to_the_shim_is_the_shim_and_its_hooks_are_found_beside_the_real_file(
    box_git, tmp_path
):
    # The shim finds its hooks from its REAL path (readlink -f "$0"), so doctor must too: a
    # ~/.local/bin/git symlinked to it is the shim, and the hooks are under /usr/local/libexec.
    link = tmp_path / "home" / ".local" / "bin" / "git"
    link.parent.mkdir(parents=True)
    link.symlink_to(box_git.shim)
    box_git.resolve_to(link)
    rows = box_git.rows()
    assert rows["git shim"][0] == "ok" and rows["git shim hooks"][0] == "ok", rows


def test_no_rows_when_the_split_is_off(box_git, monkeypatch):
    # `[box] git_index_split = false` declares no shim: nothing to hold the box to, and doctor's
    # precedent for a feature not asked for is no row (the host-wall and ssh-port rows).
    monkeypatch.setattr(devmode.config, "box_git_index_split", lambda: False)
    monkeypatch.setattr(devmode, "_git_on_path", lambda: pytest.fail("PATH asked for nothing"))
    assert list(devmode._git_shim_check()) == []


def test_a_missing_hooks_dir_is_a_fail(box_git):
    for p in box_git.hooks.iterdir():
        p.unlink()
    box_git.hooks.rmdir()
    status, detail = box_git.rows()["git shim hooks"]
    # Named as missing, not as 28 absent entries (and not matched on "missing" alone: the tmp
    # path carries this test's name).
    assert status == "fail" and f"{box_git.hooks} missing" in detail and "lacks" not in detail
    assert "fy box recreate" in detail


def test_a_missing_hook_entry_is_a_fail_and_named(box_git):
    # Every hook the shim declares is routed through that dir; a missing entry is a repo hook
    # that silently never runs (pre-commit), or the ref check itself (reference-transaction).
    (box_git.hooks / "reference-transaction").unlink()
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "fail" and "reference-transaction" in detail


def test_a_hook_entry_pointing_elsewhere_is_a_fail(box_git):
    entry = box_git.hooks / "pre-commit"
    entry.unlink()
    entry.write_text("#!/bin/sh\n# lefthook\n")
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "fail" and "pre-commit" in detail


def test_a_missing_git_bin_entry_is_a_fail(box_git):
    # libexec/foldyard-git-bin/git puts the shim first on a repo hook's PATH (git prepends its
    # exec-path there): without it lefthook's git reads a ref the host just moved unrefreshed.
    (box_git.bindir / "git").unlink()
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "fail" and "foldyard-git-bin" in detail


def test_a_shim_without_a_hooks_list_predates_the_ref_check_and_is_a_fail(box_git):
    # A box bootstrapped before the ref check has a shim with no hooks dir to route through.
    box_git.shim.write_text(
        "#!/usr/bin/env bash\n# foldyard git shim — per-invocation GIT_INDEX_FILE split.\n"
    )
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "fail" and "predates" in detail


def test_hooks_not_owned_by_root_is_a_warn_naming_each(box_git, monkeypatch):
    # Root ownership is what stopped lefthook's hook sync writing into the dir — and THROUGH its
    # symlinks over the shim itself — when a hook ran as a non-root user. The checks still run
    # today, so a warn: the exposure, not the loss.
    monkeypatch.setattr(devmode, "_ROOT_UID", os.getuid() + 1)
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "warn" and "not root" in detail, detail
    for what in ("bin/git", "foldyard-git-hooks", "foldyard-git-bin"):
        assert what in detail, detail
    for d in (box_git.bin, box_git.prefix, box_git.libexec):  # and the dirs holding them
        assert f"{d} owned by uid" in detail, detail


@pytest.mark.parametrize("which", ["hooks", "bindir"])
def test_a_dir_others_can_write_is_a_warn(box_git, which):
    d = getattr(box_git, which)
    d.chmod(0o757)
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "warn" and d.name in detail and "writable" in detail, detail


def test_a_group_writable_dir_is_a_warn_unless_the_group_is_root(box_git, monkeypatch):
    box_git.hooks.chmod(0o775)
    gid = box_git.hooks.stat().st_gid
    # Pinned both ways: run as root, the tmp dir's group IS root, so the default would read ok.
    monkeypatch.setattr(devmode, "_ROOT_GID", gid + 1)
    assert box_git.rows()["git shim hooks"][0] == "warn"
    monkeypatch.setattr(devmode, "_ROOT_GID", gid)
    assert box_git.rows()["git shim hooks"][0] == "ok"


def test_a_shim_others_can_write_is_a_warn(box_git):
    # Writes through the hook symlinks land in the shim file itself.
    box_git.shim.chmod(0o757)
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "warn" and "writable" in detail, detail


@pytest.mark.parametrize("which", ["bin", "prefix", "libexec"])
def test_a_dir_holding_an_entry_others_can_write_is_a_warn(box_git, which):
    # Root-owned entries in a directory another uid can write are swappable by that uid: it can
    # rename them away and put its own in their place (`bin` holds the shim, `libexec` the hooks
    # and git-bin dirs, the prefix holds `libexec` itself).
    d = getattr(box_git, which)
    d.chmod(0o757)
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "warn" and f"{d} writable" in detail, detail


def test_a_sticky_libexec_others_can_write_is_not_exposed(box_git):
    # Sticky: another uid can't rename or replace root's entries in it, and a new name there is
    # one the shim never looks up.
    box_git.libexec.chmod(0o1777)
    assert box_git.rows()["git shim hooks"][0] == "ok"


def test_a_sticky_libexec_not_owned_by_root_is_still_a_warn(box_git, monkeypatch):
    # Sticky binds everyone but the directory's OWNER, who can still rename anything in it.
    box_git.libexec.chmod(0o1755)
    monkeypatch.setattr(devmode, "_ROOT_UID", os.getuid() + 1)
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "warn" and f"{box_git.libexec} owned by uid" in detail, detail


@pytest.mark.parametrize("which", ["bin", "prefix", "hooks", "bindir"])
def test_sticky_does_not_excuse_a_dir_where_a_new_name_is_looked_up(box_git, which):
    # Sticky stops a swap, not an ADDITION: in `bin` a planted `readlink` runs ahead of the real
    # one on PATH (the shim's first line), in the prefix a planted `sbin` does the same, a new
    # hook name in the hooks dir is one git runs, and `foldyard-git-bin` is first on a hook's PATH.
    d = getattr(box_git, which)
    d.chmod(0o1777)
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "warn" and f"{d} writable" in detail, detail


def test_a_hooks_dir_that_is_a_symlink_is_a_warn(box_git, tmp_path):
    # Ownership judged on a symlink's target says nothing about who can swap the link.
    moved = tmp_path / "elsewhere"
    box_git.hooks.rename(moved)
    box_git.hooks.symlink_to(moved)
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "warn" and "symlink" in detail, detail


def test_a_broken_install_outranks_an_exposed_one(box_git, monkeypatch):
    monkeypatch.setattr(devmode, "_ROOT_UID", os.getuid() + 1)
    (box_git.hooks / "reference-transaction").unlink()
    status, detail = box_git.rows()["git shim hooks"]
    assert status == "fail" and "reference-transaction" in detail and "not root" in detail


def test_the_packaged_shim_carries_what_doctor_identifies_it_by():
    # The marker is read from the first 512 bytes, and the hook list from the shim's own text: a
    # reword of either in the shim must fail here, not in a live box.
    head = _SHIM_ASSET.read_bytes()[:512].decode()
    assert devmode._GIT_SHIM_MARK in head
    names = devmode._shim_hook_names(_SHIM_ASSET.read_text())
    assert names is not None and "reference-transaction" in names and "pre-commit" in names


# ── run_stream (the doctor-fix runner: streams output, returns rc) ─────────────────────


def test_run_stream_streams_lines_and_returns_rc():
    lines: list[str] = []
    rc = devmode.run_stream(["python3", "-c", "print('one'); print('two')"], lines.append)
    assert rc == 0 and lines == ["one", "two"]


def test_run_stream_merges_stderr_and_reports_failure():
    lines: list[str] = []
    rc = devmode.run_stream(
        ["python3", "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)"], lines.append
    )
    assert rc == 3 and "boom" in lines


def test_run_stream_missing_command_is_127_not_a_crash():
    lines: list[str] = []
    rc = devmode.run_stream(["this-command-does-not-exist-xyz"], lines.append)
    assert rc == 127 and any("✗" in line for line in lines)


def test_host_command_launches_foldyard_host_run():
    cmd = devmode.host_command()
    assert cmd[1:] == ["host", "run"] and cmd[0].endswith("foldyard")


@pytest.mark.parametrize("bad", ["inf", "-inf", "nan", "999999999999999"])
def test_clock_offset_rejects_non_finite_and_absurd(isolated_state, monkeypatch, bad):
    # A corrupt offset (env typo or mangled state file) must read as "no skew" — never crash
    # the supervisor's now() arithmetic with an overflowing timedelta.
    monkeypatch.setenv("FOLDYARD_CLOCK_OFFSET", bad)
    assert devmode.clock_offset() == 0.0
    monkeypatch.setenv("FOLDYARD_CLOCK_OFFSET", "")
    (isolated_state["dir"] / "clock-offset").write_text(f"{bad}\n")
    monkeypatch.delenv("FOLDYARD_CLOCK_OFFSET")
    assert devmode.clock_offset() == 0.0
    devmode.now()  # and now() stays callable whatever the file says


@pytest.mark.parametrize("bad", ["soon", "2 hours", "1d", ""])
def test_clock_ff_rejects_malformed_durations_as_usage_error(isolated_state, monkeypatch, bad):
    monkeypatch.delenv("FOLDYARD_CLOCK_OFFSET", raising=False)
    with pytest.raises(SystemExit, match=r"duration|usage"):
        devmode.clock_cli(["ff", bad])


def test_settle_coordinated_fallback_when_no_single_downgrade_helps(monkeypatch):
    # Two axes whose ONE error only clears together: no single downgrade reduces the count, so
    # the greedy loop stalls — the coordinated fallback settles everything-at-rest instead.
    from foldyard.plugins import Plugin, Registry, Switch

    class Tangled(Plugin):
        name = "tangled"

        def switches(self):
            return [
                Switch(name="a", levels=("off", "on"), blurb={"off": "-", "on": "-"}),
                Switch(name="b", levels=("off", "on"), blurb={"off": "-", "on": "-"}),
            ]

        def mode_issues(self, mode):
            if mode.get("a") == "on" or mode.get("b") == "on":
                yield ("error", "a and b must both be off together")

    # Explicit generic config: this module binds FULL_TOML (whose [[require]] rows name the
    # real llm/storage axes), and a synthetic registry resolving it ambiently would trip the
    # unknown-owner validation.
    from conftest import GENERIC_TOML, make_config

    reg = Registry([Tangled()], config=make_config(GENERIC_TOML))
    monkeypatch.setattr(devmode, "registry", lambda: reg)
    assert devmode.settle_incoherent({"a": "on", "b": "on"}) == {"a": "off", "b": "off"}


def test_settle_leaves_unfixable_errors_visible(monkeypatch):
    # A plugin erroring even at all-defaults (a misconfiguration, not a combination) must not
    # make settle thrash — nothing helps, so nothing flips and `fy mode` keeps surfacing it.
    from foldyard.plugins import Plugin, Registry, Switch

    class Broken(Plugin):
        name = "broken"

        def switches(self):
            return [Switch(name="a", levels=("off", "on"), blurb={"off": "-", "on": "-"})]

        def mode_issues(self, mode):
            yield ("error", "always broken")

    from conftest import GENERIC_TOML, make_config

    reg = Registry([Broken()], config=make_config(GENERIC_TOML))
    monkeypatch.setattr(devmode, "registry", lambda: reg)
    assert devmode.settle_incoherent({"a": "on"}) == {}


# ── gcp=user is a TRUE ladder rung (superset of sa) ──────────────────────────────────────


def test_llm_and_storage_accept_gcp_user(isolated_state):
    # Escalating the identity axis must never strand a dependent rung: user ⊇ sa, so raising
    # gcp sa→user under llm=live is a legal, coherent move (the rigidity that blocked switching
    # to your own access mid-llm-live session).
    devmode.set_mode({"gcp": "sa", "llm": "live"})
    state = devmode.set_mode({"gcp": "user"}, ttl=3600)
    assert state["mode"] == {**state["mode"], "gcp": "user", "llm": "live"}


def test_gcp_user_expiry_settles_llm(isolated_state):
    # …and when the user TTL lapses, gcp reverts to OFF (not sa — expiry always rests at the
    # default), stranding llm — the settle cascade flips it down in the same write.
    import json as _json
    from datetime import timedelta

    from foldyard import supervisor

    devmode.set_mode({"gcp": "sa", "llm": "live"})
    devmode.set_mode({"gcp": "user"}, ttl=60)
    raw = _json.loads(isolated_state["auth"].read_text())
    raw["expires"]["gcp"] = devmode._iso(devmode.now() - timedelta(hours=1))
    isolated_state["auth"].write_text(_json.dumps(raw))
    mode = supervisor.expire_user_modes()
    assert mode["gcp"] == "off" and mode["llm"] == "off"


def test_fy_subprocesses_never_inherit_the_terminal(monkeypatch):
    """The TUI shells out to `fy` verbs while Textual owns the terminal in raw mode. An inherited
    stdin is still a TTY, so configpin's launch gate decides it may prompt and then blocks on an
    `input()` nobody can see — which wedged `fy box up` from the TUI on any unadopted worktree.
    Closed stdin makes the gate read "no terminal here" and return its actionable error instead."""
    seen = {}

    class _Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(args, **kwargs):
        seen.update(kwargs)
        return _Done()

    monkeypatch.setattr(devmode.subprocess, "run", _fake_run)
    monkeypatch.setattr(devmode, "main_repo", lambda: "/tmp")
    devmode._fy(["box", "up"])
    assert seen.get("stdin") is subprocess.DEVNULL


# ── blocked daemons on the posture surfaces ───────────────────────────────────────────────


def _publish_blocked(isolated_state, monkeypatch, reason="needs GCP_KEY — set in host.env"):
    path = isolated_state["dir"] / "blocked-daemons.json"
    monkeypatch.setenv("FOLDYARD_BLOCKED_DAEMONS_FILE", str(path))
    path.write_text(json.dumps({"gcp-minter": {"reason": reason, "since": "t"}}))
    hb = isolated_state["dir"] / "hb"
    monkeypatch.setenv("FOLDYARD_HEARTBEAT_FILE", str(hb))
    hb.write_text(devmode._iso(devmode.now()) + "\n")  # a live supervisor stands behind the claim
    return hb


def test_daemon_status_carries_the_supervisors_blocked_reason(isolated_state, monkeypatch):
    _publish_blocked(isolated_state, monkeypatch)
    monkeypatch.setattr(devmode, "probe", lambda port, host=None: True)  # a forwarder answers
    status = devmode.daemon_status({**devmode.axis_defaults(), "gcp": "sa"})
    assert status["gcp-minter"]["up"] is True  # the port answers…
    assert status["gcp-minter"]["blocked"] == "needs GCP_KEY — set in host.env"  # …but not us
    assert "blocked" not in status["egress-proxy"]


def test_a_blocked_claim_lapses_with_the_supervisors_heartbeat(isolated_state, monkeypatch):
    # The file outlives a supervisor that died; past the heartbeat's stale threshold it is no
    # claim at all — never a "blocked" row about a supervisor that isn't there.
    hb = _publish_blocked(isolated_state, monkeypatch)
    monkeypatch.setattr(devmode, "probe", lambda port, host=None: False)
    mode = {**devmode.axis_defaults(), "gcp": "sa"}
    assert "blocked" in devmode.daemon_status(mode)["gcp-minter"]
    hb.write_text(devmode._iso(devmode.now() - timedelta(seconds=120)) + "\n")
    assert "blocked" not in devmode.daemon_status(mode)["gcp-minter"]
    hb.unlink()
    assert "blocked" not in devmode.daemon_status(mode)["gcp-minter"]


def test_show_renders_blocked_over_up(isolated_state, monkeypatch, capsys):
    # A foreign listener on the minter's port answers the probe, so "● up" would be the lie the
    # published reason exists to correct: BLOCKED wins, with the gate's own fix.
    _publish_blocked(isolated_state, monkeypatch, reason="can't bind :8188 — another process")
    monkeypatch.setattr(devmode, "probe", lambda port, host=None: True)
    devmode.set_mode({"gcp": "sa"})
    devmode.show()
    out = capsys.readouterr().out
    gcp = next(ln for ln in out.splitlines() if ln.strip().startswith("gcp "))
    assert "○ BLOCKED — can't bind :8188" in gcp and "● up" not in gcp


# ── secret capture at the mode change ──────────────────────────────────────────────────


_PEM = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"  # gitleaks:allow
_PEM_B64 = __import__("base64").b64encode(_PEM.encode()).decode()


def test_missing_secrets_names_what_the_prospective_posture_lacks(isolated_state):
    # The secret is consumed by the POSTURE (the supervisor's proxy reloads host.env every tick),
    # not the box — so the question is asked of the mode the operator is about to set, before it
    # is written. github=on needs the App PEM; nothing else in the full config declares one.
    assert [s.var for s in devmode.missing_secrets({"github": "on"})] == ["FY_INJECT_GITHUB"]
    assert devmode.missing_secrets({"github": "off"}) == []
    assert devmode.missing_secrets({"gcp": "logs"}) == []
    isolated_state["host_env"].write_text(f"FY_INJECT_GITHUB={_PEM_B64}\n")
    assert devmode.missing_secrets({"github": "on"}) == []


def test_mode_set_prompts_for_the_secret_before_writing(isolated_state, monkeypatch, capsys):
    # A host TTY: the prompt lands BEFORE the posture is written, so the proxy's warm-up never
    # runs against an empty host.env (its mint would only WARN, but the host would be degraded
    # until the next `fy box up` — the gap this closes).
    seen: dict = {}

    def fake_getpass(_prompt: str) -> str:
        seen["mode_at_prompt"] = devmode.read()["mode"]["github"]
        return _PEM_B64

    monkeypatch.setattr(devmode.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(devmode.getpass, "getpass", fake_getpass)
    assert devmode.main(["set", "github=on"]) == 0
    assert seen["mode_at_prompt"] == "off"
    assert f"FY_INJECT_GITHUB={_PEM_B64}" in isolated_state["host_env"].read_text()
    assert devmode.read()["mode"]["github"] == "on"
    assert "stored GitHub App private key" in capsys.readouterr().err


def test_mode_set_interrupted_at_the_prompt_leaves_the_posture_unchanged(
    isolated_state, monkeypatch
):
    monkeypatch.setattr(devmode.sys.stdin, "isatty", lambda: True)

    def ctrl_c(_prompt: str) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(devmode.getpass, "getpass", ctrl_c)
    with pytest.raises(KeyboardInterrupt):
        devmode.main(["set", "github=on"])
    assert devmode.read()["mode"]["github"] == "off"
    assert not isolated_state["host_env"].exists()


def test_mode_set_refused_at_the_prompt_leaves_the_posture_unchanged(
    isolated_state, monkeypatch, capsys
):
    # A refused entry (the wrong file, not a key) used to store nothing and switch the mode on
    # anyway, leaving a switch with no key behind it. Like the TUI's dialog, a refusal now applies
    # nothing, and says how to try again.
    monkeypatch.setattr(devmode.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(devmode.getpass, "getpass", lambda _p: "-----BEGIN RSA PRIVATE KEY-----")
    with pytest.raises(SystemExit) as refused:
        devmode.main(["set", "github=on"])
    assert "`fy mode github=on`" in str(refused.value) and "unchanged" in str(refused.value)
    assert devmode.read()["mode"]["github"] == "off"
    assert not isolated_state["host_env"].exists()


def test_mode_set_refused_says_to_rerun_with_the_ttl_asked_for(isolated_state, monkeypatch):
    # The rerun hint is copied as given: without the `ttl=` it would arm for the default hour.
    monkeypatch.setattr(devmode.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(devmode.getpass, "getpass", lambda _p: "-----BEGIN RSA PRIVATE KEY-----")
    with pytest.raises(SystemExit) as refused:
        devmode.main(["set", "gcp=user", "github=on", "ttl=15m"])
    assert "`fy mode gcp=user github=on ttl=15m`" in str(refused.value)
    assert devmode.read()["mode"]["github"] == "off"


def test_mode_set_with_an_empty_entry_still_applies(isolated_state, monkeypatch):
    # Enter on its own is a choice — arm now, add the key later — as in the TUI. Only a refusal
    # stops the mode.
    monkeypatch.setattr(devmode.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(devmode.getpass, "getpass", lambda _p: "")
    assert devmode.main(["set", "github=on"]) == 0
    assert devmode.read()["mode"]["github"] == "on"


def test_mode_set_without_a_tty_warns_and_still_applies(isolated_state, monkeypatch, capsys):
    # Same non-blocking contract as box-up: no TTY ⇒ warn, apply, and let the minter degrade that
    # one host. Arming from a script must not hang on a hidden prompt.
    monkeypatch.setattr(devmode.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(
        devmode.getpass, "getpass", lambda _p: pytest.fail("must not prompt without a TTY")
    )
    assert devmode.main(["set", "github=on"]) == 0
    assert devmode.read()["mode"]["github"] == "on"
    assert "GitHub App private key (PEM) for `github` isn't in" in capsys.readouterr().err


def test_mode_set_validates_the_updates_before_prompting(isolated_state, monkeypatch):
    # An unknown axis or rung is refused by set_mode — but that check must land BEFORE the prompt,
    # or a typo'd `fy mode github=on gihtub=off` stores the paste in host.env and then fails.
    monkeypatch.setattr(devmode.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(
        devmode.getpass, "getpass", lambda _p: pytest.fail("must not prompt for a refused mode")
    )
    with pytest.raises(SystemExit, match="unknown switch 'gihtub'"):
        devmode.main(["set", "github=on", "gihtub=off"])
    with pytest.raises(SystemExit, match="github mode 'nope'"):
        devmode.main(["set", "github=nope"])
    assert not isolated_state["host_env"].exists()
    assert devmode.read()["mode"]["github"] == "off"


def test_mode_set_refuses_a_ttl_that_nothing_would_carry(isolated_state, monkeypatch):
    # Only an emergency rung expires, so `ttl=` on anything else used to be accepted and dropped:
    # the operator believed the posture would lapse and it never did. Refused before prompting.
    monkeypatch.setattr(
        devmode.getpass, "getpass", lambda _p: pytest.fail("must not prompt for a refused mode")
    )
    with pytest.raises(SystemExit, match=r"ttl=.*github=on.*gcp=user"):
        devmode.main(["set", "github=on", "ttl=30m"])
    assert devmode.read()["mode"]["github"] == "off"
    # one emergency rung in the same command carries it
    monkeypatch.setattr(devmode.sys.stdin, "isatty", lambda: False)
    assert devmode.main(["set", "gcp=user", "storage=local", "ttl=30m"]) == 0
    assert "gcp" in devmode.read(apply_expiry=False)["expires"]


def test_mode_set_with_the_secret_present_does_not_prompt(isolated_state, monkeypatch):
    isolated_state["host_env"].write_text(f"FY_INJECT_GITHUB={_PEM_B64}\n")
    monkeypatch.setattr(devmode.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(devmode.getpass, "getpass", lambda _p: pytest.fail("already present"))
    assert devmode.main(["set", "github=on"]) == 0
    assert devmode.read()["mode"]["github"] == "on"


# ── ps_labels: the version-proof `{{json .Labels}}` probe ────────────────────────────────


def test_parse_labels_reads_podmans_json_object_and_dockers_kv_string():
    # podman: a JSON object; docker: `.Labels` is a `k=v,k=v` string, json-encoded by the
    # template; a container with no labels: `null`. All three must land as a dict.
    assert devmode._parse_labels('{"com.docker.compose.project": "acme", "x": "1"}') == {
        "com.docker.compose.project": "acme",
        "x": "1",
    }
    assert devmode._parse_labels('"com.docker.compose.project=acme,x=1=2"') == {
        "com.docker.compose.project": "acme",
        "x": "1=2",
    }
    # docker flattens the map, and the reconciler's `config_files` value IS a comma list: the
    # split must keep it whole (a naive split kept only the first file ⇒ false "missing overlay"
    # drift in `fy state` on docker).
    assert devmode._parse_labels(
        '"com.docker.compose.project=acme,'
        "com.docker.compose.project.config_files=/r/compose.yml,/r/compose.feature.yml,"
        'com.docker.compose.service=api"'
    ) == {
        "com.docker.compose.project": "acme",
        "com.docker.compose.project.config_files": "/r/compose.yml,/r/compose.feature.yml",
        "com.docker.compose.service": "api",
    }
    assert devmode._parse_labels("null") == {}
    assert devmode._parse_labels("") == {}


def test_ps_labels_uses_the_labels_map_not_the_per_key_accessor(monkeypatch):
    """`{{.Label "k"}}` is missing from podman 4.9's ps reporter (Ubuntu 24.04's package) — a
    template error is a non-zero exit, and the probes read "engine unreachable" on a Linux host
    (lima-host-e2e, 2026-09-17). Pin the format and the row shape."""
    seen = {}

    class _Out:
        returncode = 0
        stdout = 'acme-devbox\t{"a": "1"}\nacme_db_1\tnull\nno-tab-line\n'

    def _run(cmd, **kw):
        seen["cmd"] = cmd
        return _Out()

    monkeypatch.setattr(devmode.subprocess, "run", _run)
    monkeypatch.setattr(devmode, "_engine_env", lambda: {})
    rows = devmode.ps_labels(["--filter", "label=x=y"])
    assert seen["cmd"][1:] == [
        "ps",
        "--filter",
        "label=x=y",
        "--format",
        "{{.Names}}\t{{json .Labels}}",
    ]
    assert ".Label " not in " ".join(seen["cmd"])
    assert rows == [("acme-devbox", {"a": "1"}), ("acme_db_1", {})]

    class _Bad(_Out):
        returncode = 125

    monkeypatch.setattr(devmode.subprocess, "run", lambda *a, **k: _Bad())
    assert devmode.ps_labels() is None


# ── the TUI's workspace actions ────────────────────────────────────────────────────────


class _FyDone:
    returncode = 1
    stdout = "+ podman compose down\n"
    stderr = "\x1b[31m✗ compose exited 1\x1b[0m\n"


def _stub_fy(monkeypatch):
    monkeypatch.setattr(devmode.subprocess, "run", lambda *a, **k: _FyDone())
    monkeypatch.setattr(devmode, "main_repo", lambda: "/tmp")
    monkeypatch.setattr(devmode, "_CMD_LOG", [])  # action entries survive reset, so isolate


def test_fy_records_the_action_in_the_command_log(isolated_state, monkeypatch):
    # A TUI workspace action's output used to be captured and then dropped after a one-line
    # toast — the `worktree remove` that stranded a container left no trace anywhere.
    _stub_fy(monkeypatch)
    devmode._fy(["worktree", "remove", "feat", "--yes"], env_extra={"WORKTREE": "feat"})
    entry = devmode.cmd_log()[-1]
    assert entry["cmd"] == "WORKTREE=feat foldyard worktree remove feat --yes"
    assert entry["rc"] == 1 and entry["kind"] == "action"
    assert "+ podman compose down" in entry["out"] and "✗ compose exited 1" in entry["out"]
    assert "\x1b" not in entry["out"]


def test_fy_appends_to_the_durable_actions_log(isolated_state, monkeypatch):
    # Project-shared (under state_dir, next to the supervisor log), NOT per-worktree: the action
    # may be the one deleting that worktree's posture dir.
    _stub_fy(monkeypatch)
    devmode._fy(["box", "down"])
    devmode._fy(["worktree", "remove", "feat", "--yes"], env_extra={"WORKTREE": "feat"})
    text = (isolated_state["dir"] / "tui-actions.log").read_text()
    assert text.count("$ ") == 2  # one header line per action, appended
    assert "$ WORKTREE=feat foldyard worktree remove feat --yes  (rc=1)" in text
    assert "    + podman compose down\n    ✗ compose exited 1\n" in text
    assert "\x1b" not in text


def test_fy_timeout_keeps_the_output_captured_so_far(isolated_state, monkeypatch):
    # A verb that overruns its budget (a `worktree remove` stuck in compose down) used to be
    # logged as just "Command '[...]' timed out after 300 seconds" — the partial output that
    # says WHERE it stuck was captured and then dropped. subprocess hands it over on the
    # exception as raw bytes (even under text=True), per stream.
    def _hang(args, **kwargs):
        raise subprocess.TimeoutExpired(
            args,
            300,
            output=b"+ podman compose down\nStopping fy-feat-db ...\n",
            stderr=b"\x1b[33m! waiting on fy-feat-db\x1b[0m\n",
        )

    monkeypatch.setattr(devmode.subprocess, "run", _hang)
    monkeypatch.setattr(devmode, "main_repo", lambda: "/tmp")
    monkeypatch.setattr(devmode, "_CMD_LOG", [])
    rc, output = devmode._fy(["worktree", "remove", "feat", "--yes"], timeout=300)
    assert rc == 124 and output.endswith("timed out after 300s")
    assert "Stopping fy-feat-db" in output and "! waiting on fy-feat-db" in output
    assert "\x1b" not in output and "b'" not in output
    entry = devmode.cmd_log()[-1]
    assert entry["rc"] == 124 and entry["out"] == output
    assert "Stopping fy-feat-db" in (isolated_state["dir"] / "tui-actions.log").read_text()


def test_fy_timeout_with_nothing_captured_still_says_it_timed_out(monkeypatch):
    # Both streams are None when the verb produced nothing before the deadline.
    def _hang(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 60)

    monkeypatch.setattr(devmode.subprocess, "run", _hang)
    monkeypatch.setattr(devmode, "main_repo", lambda: "/tmp")
    monkeypatch.setattr(devmode, "_CMD_LOG", [])
    rc, output = devmode._fy(["code"], timeout=60)
    assert (rc, output) == (124, "timed out after 60s")


def test_doctor_reset_keeps_action_entries(isolated_state, monkeypatch):
    # The doctor clears the ring buffer per run so its pane shows that run's probes only — an
    # action's entry must survive that, or looking at the Doctor tab hides what you came for.
    _stub_fy(monkeypatch)
    devmode._fy(["box", "down"])
    devmode._run(["true"])
    devmode.cmd_log_reset()
    kinds = [e["kind"] for e in devmode.cmd_log()]
    assert kinds == ["action"]


# ── doctor: the host-wall row — the operator's install, probed, independent of the VM ──────


def test_host_wall_doctor_row_is_silent_unless_wanted(monkeypatch):
    monkeypatch.setattr(devmode.config, "machine_host_wall", lambda: False)
    assert list(devmode._host_wall_check()) == []


@pytest.fixture
def host_wall_row(monkeypatch):
    from foldyard import hostwall

    monkeypatch.setattr(devmode.config, "machine_host_wall", lambda: True)
    monkeypatch.setattr(devmode._BACKEND.__class__, "name", "lima", raising=False)
    monkeypatch.setattr(hostwall, "available", lambda: True)
    monkeypatch.setattr(
        hostwall, "slice_path", lambda vm: "user.slice/x/fy.slice/fy-machine-x.slice"
    )
    return hostwall


def test_host_wall_doctor_row_enforcing(host_wall_row, monkeypatch):
    checks = {"loopback": "refused", "external": "refused", "band": "ok"}
    monkeypatch.setattr(host_wall_row, "probe", lambda vm: host_wall_row.Probe(True, checks))
    assert list(devmode._host_wall_check()) == [
        ("running", "host firewall", ""),  # the spinner placeholder a live UI replaces by name
        (
            "ok",
            "host firewall",
            "enforcing (loopback ✓ refused, external ✓ refused, port range ✓ ok)",
        ),
    ]


def test_host_wall_doctor_row_not_enforcing_points_at_the_verb(host_wall_row, monkeypatch):
    checks = {"loopback": "ok", "external": "timeout", "band": "ok"}
    monkeypatch.setattr(host_wall_row, "probe", lambda vm: host_wall_row.Probe(False, checks))
    status, _name, detail = list(devmode._host_wall_check())[-1]
    assert status == "fail" and "NOT enforcing" in detail and "fy machine host-firewall" in detail


def test_host_wall_doctor_row_without_a_slice_is_a_warn(host_wall_row, monkeypatch):
    monkeypatch.setattr(host_wall_row, "slice_path", lambda vm: "")
    monkeypatch.setattr(host_wall_row, "probe", lambda vm: pytest.fail("nothing to probe yet"))
    ((status, _name, detail),) = devmode._host_wall_check()
    assert status == "warn" and "fy machine host-firewall" in detail and "slice" in detail


# ── doctor: the pinned ssh port — only where it is pinned at all (Podman Desktop followed) ───


@pytest.fixture
def ssh_port_row(monkeypatch):
    from foldyard import podman_desktop

    class Lima:
        name = "lima"
        port: int | None = 41390

        def ssh_port(self, name):
            return self.port

    be = Lima()
    monkeypatch.setattr(devmode, "_BACKEND", be)
    monkeypatch.setattr(devmode.config, "machine_ssh_port", lambda: 41390)
    monkeypatch.setattr(podman_desktop, "following", lambda: True)
    return be


def test_ssh_port_row_is_silent_when_it_matches_the_band(ssh_port_row):
    assert list(devmode._ssh_port_check()) == []


def test_ssh_port_row_warns_on_a_port_off_the_band(ssh_port_row):
    # A stale pin (the band moved) is what hung a revived VM's start; `ensure` re-pins a STOPPED
    # VM, so the fix is a stop and an up.
    ssh_port_row.port = 41190
    ((status, name, detail),) = devmode._ssh_port_check()
    assert status == "warn" and name == "ssh port"
    assert "41190" in detail and "41390" in detail and "fy machine stop" in detail


@pytest.mark.parametrize("why", ["not followed", "no port yet"])
def test_ssh_port_row_is_silent_where_nothing_is_pinned(ssh_port_row, monkeypatch, why):
    # Without Podman Desktop nothing pins the port: Lima picks one per start, and any is fine.
    from foldyard import podman_desktop

    ssh_port_row.port = 41190
    if why == "not followed":
        monkeypatch.setattr(podman_desktop, "following", lambda: False)
    else:
        ssh_port_row.port = None
    assert list(devmode._ssh_port_check()) == []


# ── doctor: a `pull --rebase` that stopped before it began (githeal.leftover_autostash) ─────────


def test_rebase_leftover_row_is_silent_without_one(monkeypatch):
    from foldyard import githeal

    monkeypatch.setattr(githeal, "leftover_autostashes", lambda: [])
    assert list(devmode._rebase_leftover_check()) == []


def test_rebase_leftover_row_prints_the_recovery_it_never_runs(monkeypatch, tmp_path):
    from foldyard import githeal

    co = tmp_path / "my repo"
    state = co / ".git" / "rebase-merge"
    sha = "77f58597570c81b8ea6c8dffcced324fa134dfcf"
    found = [("main", githeal.Leftover(co, state, sha))]
    monkeypatch.setattr(githeal, "leftover_autostashes", lambda: found)
    monkeypatch.setattr(devmode, "_run", lambda *a, **k: pytest.fail("doctor ran something"))
    ((status, name, detail),) = devmode._rebase_leftover_check()
    assert status == "warn" and name == "leftover autostash (main)"
    # The stash is kept FIRST, and the directory goes only if that worked; paths quoted.
    assert f"git -C '{co}' stash store -m autostash {sha} && rm -r '{state}'" in detail
    # Restored by its id, never `pop` (the top entry, whoever stashed last), and kept listed.
    assert f"git -C '{co}' stash apply {sha}" in detail
    assert "stash pop" not in detail and "git stash list" in detail
    assert "not a rebase in progress" in detail
    # The reader's guards narrow the window a live git could be in; the operator closes it.
    assert "no git command is running" in detail


def test_rebase_leftover_rows_are_one_per_checkout(monkeypatch, tmp_path):
    # Live UIs key a row by its name: two checkouts' leftovers must not collapse into one.
    from foldyard import githeal

    found = [
        (n, githeal.Leftover(tmp_path / n, tmp_path / n / "rebase-merge", c * 40))
        for n, c in (("main", "7"), ("side", "8"))
    ]
    monkeypatch.setattr(githeal, "leftover_autostashes", lambda: found)
    rows = list(devmode._rebase_leftover_check())
    assert [name for _s, name, _d in rows] == [
        "leftover autostash (main)",
        "leftover autostash (side)",
    ]
    assert "8" * 40 in rows[1][2] and "7" * 40 not in rows[1][2]


def test_doctor_asks_for_the_leftover_on_the_host(monkeypatch, tmp_path):
    # The recovery is the operator's, on their computer: the host-side doctor carries the row.
    from conftest import GENERIC_TOML, make_config
    from foldyard import githeal
    from foldyard.plugins import Registry

    found = githeal.Leftover(tmp_path, tmp_path / ".git" / "rebase-merge", "7" * 40)
    monkeypatch.setattr(githeal, "leftover_autostashes", lambda: [("main", found)])
    monkeypatch.setattr(devmode, "registry", lambda: Registry([], config=make_config(GENERIC_TOML)))
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    monkeypatch.setattr(devmode, "read", lambda apply_expiry=True: {"mode": {}, "written": None})
    assert "leftover autostash (main)" in [name for _s, name, _d in devmode.doctor(deep=False)]


# ── doctor: the to-box row (ADR-0033) — from the instance's effective config, no ssh ─────


class _ToBoxBackend:
    name = "lima"

    def __init__(self, vmtype="vz", mounts=None, exists=True, mount_type=None):
        self._vmtype, self._mounts, self._exists = vmtype, mounts, exists
        self._mount_type = (
            {"vz": "virtiofs", "qemu": "9p"}.get(vmtype, "") if mount_type is None else mount_type
        )

    def mount_type(self, name):
        return self._mount_type

    def exists(self, name):
        return self._exists

    def vmtype(self, name):
        return self._vmtype

    def mount_set(self, name):
        return self._mounts


@pytest.fixture
def to_box_row(monkeypatch, tmp_path):
    monkeypatch.setattr(devmode.config, "state_dir", lambda: tmp_path)
    return tmp_path / "to-box"


def test_to_box_row_shared_read_only(to_box_row, monkeypatch):
    from foldyard.machine_backend import Mount

    shared = [Mount(str(to_box_row), str(to_box_row), writable=False)]
    monkeypatch.setattr(devmode, "_BACKEND", _ToBoxBackend("qemu", shared))
    ((status, name, detail),) = devmode._to_box_check()
    assert (status, name) == ("ok", "to-box") and "read-only" in detail and "qemu/9p" in detail


def test_to_box_row_not_shared_yet_says_restart(to_box_row, monkeypatch):
    from foldyard.machine_backend import Mount

    writable = [Mount(str(to_box_row), str(to_box_row), writable=True)]
    monkeypatch.setattr(devmode, "_BACKEND", _ToBoxBackend("vz", writable))
    ((status, _name, detail),) = devmode._to_box_check()
    assert status == "warn" and "fy machine stop && fy up" in detail


def test_to_box_row_on_the_wrong_share_type_is_not_ok(to_box_row, monkeypatch):
    # Review on #115: a qemu VM sharing by virtiofs (an override.yaml) lists the entry read-only,
    # but virtiofsd enforces nothing outside the guest.
    from foldyard.machine_backend import Mount

    shared = [Mount(str(to_box_row), str(to_box_row), writable=False)]
    monkeypatch.setattr(devmode, "_BACKEND", _ToBoxBackend("qemu", shared, mount_type="virtiofs"))
    ((status, _name, detail),) = devmode._to_box_check()
    assert status == "warn" and "virtiofs, not 9p" in detail


def test_to_box_row_says_why_a_hypervisor_has_none(to_box_row, monkeypatch):
    monkeypatch.setattr(devmode, "_BACKEND", _ToBoxBackend("krunkit", []))
    ((status, _name, detail),) = devmode._to_box_check()
    assert status == "ok" and "krunkit" in detail and "--file" in detail


def test_to_box_row_silent_before_the_vm(to_box_row, monkeypatch):
    monkeypatch.setattr(devmode, "_BACKEND", _ToBoxBackend(exists=False))
    assert list(devmode._to_box_check()) == []


# ── a TTL lapse under a running stack (reported, never reconciled from the tick) ─────────


def _lapse_gcp_user(state) -> None:
    """gcp=user set, then its TTL backdated past now — lapsed, but not yet written back."""
    devmode.set_mode({"gcp": "user"}, ttl=60)
    raw = json.loads(state["auth"].read_text())
    raw["expires"]["gcp"] = devmode._iso(devmode.now() - timedelta(hours=1))
    state["auth"].write_text(json.dumps(raw))


def test_a_change_after_a_lapse_reconciles_the_lapsed_switch_too(isolated_state, monkeypatch):
    # The running stack still has what gcp=user set up (the metadata profile) until something
    # reconciles it, so the "before" of the next change is the file as written, not the posture
    # with the lapse already applied: otherwise before and after both say gcp=off, and the
    # emulator the lapsed level added outlives the change.
    _lapse_gcp_user(isolated_state)
    seen: list[tuple[dict, dict]] = []
    monkeypatch.setattr(devmode, "reconcile_stack", lambda p, n, sink=None: seen.append((p, n)))

    devmode.set_mode({"github": "on"})

    ((prev, new),) = seen
    assert prev["env"].get("COMPOSE_PROFILES") == "metadata"
    assert new["env"].get("COMPOSE_PROFILES", "") == ""
    durable = devmode.read(apply_expiry=False)
    assert durable["mode"]["gcp"] == "off" and "gcp" not in durable["expires"]  # lapse written


_GCP_USER = {"switch": "gcp", "level": "user", "label": "your own identity", "at": "x"}
_LAPSE = {"lapsed": [_GCP_USER], "since": 1.0}


def _lapse_world(monkeypatch, verdict="drift", record=_LAPSE) -> list[int]:
    """A host lapse record, and the stack scope's verdict on the running stack (``ok``,
    ``drift`` or ``unknown``). Returns a list that grows by one each time the verdict is asked."""
    from foldyard import reconcile

    if record is not None:
        config.stack_lapse_file().parent.mkdir(parents=True, exist_ok=True)
        config.stack_lapse_file().write_text(json.dumps(record))
    asked: list[int] = []

    def rows(self, state):
        asked.append(1)
        return [reconcile.ScopeRow(verdict, "stack", "d", "o")]

    monkeypatch.setattr(reconcile.StackScope, "rows", rows)
    return asked


def _lapse_rows() -> list[tuple[str, str, str]]:
    """The lapse check's rows, each `running` placeholder checked to be resolved by a later real
    row of the same name (doctor's contract) and left out."""
    rows = list(devmode._stack_lapse_check())
    for i, (status, name, _) in enumerate(rows):
        if status == "running":
            assert any(s != "running" and n == name for s, n, _ in rows[i + 1 :]), rows
    return [row for row in rows if row[0] != "running"]


def test_the_lapse_row_names_the_switch_and_the_fix_while_the_stack_drifts(
    isolated_state, monkeypatch
):
    _lapse_world(monkeypatch, "drift")

    ((status, name, detail),) = _lapse_rows()

    assert (status, name) == ("warn", "stack after a time limit")
    assert "gcp=user" in detail and "your own identity" in detail
    assert "the running stack still has" in detail and devmode.LAPSE_FIX in detail


def test_a_stack_whose_state_cant_be_checked_keeps_the_row_but_doesnt_claim_it_runs(
    isolated_state, monkeypatch
):
    # The engine or the render can't say (a stopped VM reads the same): the row stays, worded for
    # a stack that may or may not be running.
    _lapse_world(monkeypatch, "unknown")
    ((status, _, detail),) = _lapse_rows()
    assert status == "warn" and "gcp=user" in detail and devmode.LAPSE_FIX in detail
    assert "if the stack is running" in detail and "the running stack still has" not in detail
    assert config.stack_lapse_file().exists()


def test_the_lapse_row_reads_ok_once_the_stack_is_in_line_and_the_host_drops_the_record(
    isolated_state, monkeypatch
):
    # `fy up` from the box (which can't write your computer's state), `fy down`, or a stack that
    # was never up: the drift verdict says it's in line, so the row says so (resolving its
    # placeholder), and the record that would keep asking goes.
    _lapse_world(monkeypatch, "ok")
    assert [status for status, _, _ in _lapse_rows()] == ["ok"]
    assert not config.stack_lapse_file().exists()
    assert _lapse_rows() == []  # and the next doctor has nothing to say


def test_the_box_never_clears_the_hosts_record_and_has_nothing_to_say_once_in_line(
    isolated_state, monkeypatch
):
    # The box can't clear your computer's record, so a ✓ would repeat on every box doctor until
    # your computer does: in line, the box says nothing, and never spins (its doctor skips them).
    _lapse_world(monkeypatch, "ok")
    devmode.write_mirror({"gcp": "off"}, {}, {})
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    assert list(devmode._stack_lapse_check()) == []
    assert config.stack_lapse_file().exists()


def test_the_box_lapse_row_doesnt_spin(isolated_state, monkeypatch):
    _lapse_world(monkeypatch, "drift")
    devmode.write_mirror({"gcp": "off"}, {}, {})
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    assert [status for status, _, _ in devmode._stack_lapse_check()] == ["warn"]


def test_a_switch_lowered_with_the_expired_one_is_named_as_that(isolated_state, monkeypatch):
    record = {
        **_LAPSE,
        "lapsed": [
            _GCP_USER,
            {"switch": "llm", "level": "record", "label": "", "at": "x", "lowered": True},
        ],
    }
    _lapse_world(monkeypatch, "drift", record)
    ((_, _, detail),) = _lapse_rows()
    assert "gcp=user" in detail and "llm=record was lowered with it" in detail


def test_no_lapse_row_once_the_level_is_on_again(isolated_state, monkeypatch):
    # gcp=user again: what the lapse took away is wanted back, and the row would say the time
    # limit ran out about a level that's live. No verdict needed to see that.
    devmode.set_mode({"gcp": "user"}, ttl=60, reconcile=False)
    asked = _lapse_world(monkeypatch, "drift")
    assert _lapse_rows() == []
    assert asked == [] and not config.stack_lapse_file().exists()


def test_only_a_lowered_switch_left_doesnt_say_its_time_ran_out(isolated_state, monkeypatch):
    # gcp=user is on again; llm=record, lowered with it, isn't: it never had a time limit.
    record = {
        **_LAPSE,
        "lapsed": [
            _GCP_USER,
            {"switch": "llm", "level": "record", "label": "", "at": "x", "lowered": True},
        ],
    }
    devmode.set_mode({"gcp": "user"}, ttl=60, reconcile=False)
    _lapse_world(monkeypatch, "drift", record)
    ((_, _, detail),) = _lapse_rows()
    assert "gcp=user" not in detail and "llm=record" in detail
    assert "its time limit ran out" not in detail and "lowered when a time limit ran out" in detail


def test_no_lapse_row_without_a_record_and_no_verdict_asked(isolated_state, monkeypatch):
    asked = _lapse_world(monkeypatch, "drift", record=None)
    assert _lapse_rows() == []
    assert asked == []


def test_the_host_never_reads_a_lapse_record_from_the_mirror(isolated_state, monkeypatch):
    # The mirror is in the checkout, so the box writes it: the host's own record is in its state
    # dir, and a record planted in the mirror says nothing on your computer.
    isolated_state["mirror"].write_text(json.dumps({"stack_lapse": _LAPSE}))
    _lapse_world(monkeypatch, "drift", record=None)
    assert devmode.stack_lapse() is None
    assert _lapse_rows() == []


def test_the_box_reads_the_lapse_record_the_host_copies_into_the_mirror(
    isolated_state, monkeypatch
):
    _lapse_world(monkeypatch, "drift")
    devmode.write_mirror({"gcp": "off"}, {}, {})
    assert json.loads(isolated_state["mirror"].read_text())["stack_lapse"] == _LAPSE

    monkeypatch.setattr(devmode, "in_box", lambda: True)
    ((status, _, detail),) = _lapse_rows()
    assert status == "warn" and "gcp=user" in detail


def test_a_mirror_without_a_record_carries_none(isolated_state):
    devmode.write_mirror({"gcp": "off"}, {}, {})
    assert "stack_lapse" not in json.loads(isolated_state["mirror"].read_text())


def test_doctor_carries_the_lapse_row(isolated_state, monkeypatch):
    _lapse_world(monkeypatch, "drift")
    monkeypatch.setattr(devmode, "_run", lambda cmd, timeout=8: (0, "ok"))
    names = [name for status, name, _ in devmode.doctor(deep=False) if status != "running"]
    assert "stack after a time limit" in names


def test_a_record_is_cleared_only_while_it_holds_what_was_read(isolated_state):
    # `fy up` reads the record before it renders and clears it after: a lapse recorded meanwhile
    # (a newer `since`) was rendered from the mode before it, so it stays.
    devmode.record_stack_lapse({"gcp": "user"}, {})
    seen = devmode.stack_lapse()
    assert seen is not None
    devmode.record_stack_lapse({"github-user": "on"}, {})
    devmode.clear_stack_lapse(seen)
    assert config.stack_lapse_file().exists()
    devmode.clear_stack_lapse(None)  # nothing read: nothing of this run's to clear
    assert config.stack_lapse_file().exists()
    devmode.clear_stack_lapse(devmode.stack_lapse())
    assert not config.stack_lapse_file().exists()


def test_a_new_lapse_keeps_the_ones_still_standing(isolated_state):
    # Another switch's lapse stays beside the new one; the same switch's is replaced; one whose
    # level is on again goes.
    devmode.set_mode({"github": "on"}, reconcile=False)
    devmode.record_stack_lapse({"llm": "record"}, {})
    devmode.record_stack_lapse({"github": "on"}, {})
    devmode.record_stack_lapse({"gcp": "user"}, {"llm": "record"})
    record = devmode.stack_lapse()
    assert record is not None
    assert [(e["switch"], e["level"], bool(e.get("lowered"))) for e in record["lapsed"]] == [
        ("gcp", "user", False),
        ("llm", "record", True),
    ]
    assert record["lapsed"][0]["label"] == devmode.mode_blurb()[("gcp", "user")]


def test_a_record_that_cant_be_written_or_removed_doesnt_raise(isolated_state, monkeypatch):
    devmode.record_stack_lapse({"gcp": "user"}, {})
    seen = devmode.stack_lapse()

    def refuse(*_a, **_k):
        raise PermissionError("read-only")

    monkeypatch.setattr(devmode.Path, "unlink", refuse)
    monkeypatch.setattr(devmode.os, "replace", refuse)
    devmode.clear_stack_lapse(seen)
    devmode.record_stack_lapse({"llm": "record"}, {})


def test_in_a_worktree_the_lapse_row_asks_that_worktrees_stack(isolated_state, monkeypatch):
    # feat's emulator outlived gcp=user while main's stack is down: asking main's project said
    # "stack down", hid the row and dropped feat's record. `fy state` in feat had the same bug.
    from conftest import FULL_TOML, make_config
    from foldyard import reconcile

    emulator = ("c-emu", {"com.docker.compose.service": "metadata-emulator",
                          "com.docker.compose.project.config_files": "compose.yml"})  # fmt: skip
    asked: list[str] = []

    def ps_labels(args, timeout=None):
        asked.append(args[-1])
        return [emulator] if args[-1].endswith(f"={config.project_prefix()}-feat") else []

    monkeypatch.setattr(devmode, "ps_labels", ps_labels)
    monkeypatch.setattr(reconcile.StackScope, "_resolve", lambda self: (object(), ""))
    monkeypatch.setattr(reconcile.StackScope, "_desired_hashes", lambda self, c, d: ({}, "", "h"))
    monkeypatch.setattr(
        reconcile.StackScope,
        "_left_over",
        lambda self, c, outside, d: outside & {"metadata-emulator"},
    )
    with config.using(make_config(FULL_TOML, worktree="feat")):
        config.stack_lapse_file().parent.mkdir(parents=True, exist_ok=True)
        config.stack_lapse_file().write_text(json.dumps(_LAPSE))
        ((status, _, detail),) = _lapse_rows()
        assert config.stack_lapse_file().exists()
    assert status == "warn" and "the running stack still has" in detail
    assert asked == [f"label=com.docker.compose.project={config.project_prefix()}-feat"]


def test_the_verdict_resolves_the_checkout_it_filters_on(isolated_state, monkeypatch):
    from conftest import FULL_TOML, make_config
    from foldyard import reconcile, stack

    seen: list = []
    monkeypatch.setattr(stack, "resolve", lambda **kw: seen.append(kw) or object())
    with config.using(make_config(FULL_TOML, worktree="feat")):
        reconcile.StackScope()._resolve()
    assert seen == [{"no_machine": True, "worktree": "feat"}]


def test_a_worktree_named_with_a_slash_is_the_project_stack_labels(monkeypatch):
    monkeypatch.setattr(config, "active_worktree", lambda: "team/feat")
    assert devmode.active_project() == f"{config.project_prefix()}-team-feat"


def test_the_stack_verdict_bounds_every_call_behind_it(isolated_state, monkeypatch):
    # `fy doctor` asks it, and the render reads the box's files: nothing behind it waits for good.
    from foldyard import confighash, reconcile, stack

    seen: dict[str, float | None] = {}
    running = [
        ("c-app", {"com.docker.compose.service": "app",
                   "com.docker.compose.project.config_files": "compose.yml", confighash.LABEL: "h"}),
        ("c-emu", {"com.docker.compose.service": "metadata-emulator",
                   "com.docker.compose.project.config_files": "compose.yml"}),
    ]  # fmt: skip
    monkeypatch.setattr(devmode, "ps_labels", lambda args, timeout=None: running)
    monkeypatch.setattr(stack, "resolve", lambda **_kw: object())

    def extra(ctx, deadline=None, also=()):
        seen["extra"] = deadline
        return []

    def desired(ctx, extra_profiles=None, timeout=None):
        seen["render"] = timeout
        return {"app": "h"}, ""

    def dropped(ctx, deadline=None, running=None):
        seen["dropped"] = deadline
        return set()

    monkeypatch.setattr(stack, "_running_extra_profiles", extra)
    monkeypatch.setattr(confighash, "desired", desired)
    monkeypatch.setattr(stack, "_dropped_mode_services", dropped)
    start = time.monotonic()
    (row,) = reconcile.StackScope().rows(devmode.read())
    assert row.status == "ok" and set(seen) == {"extra", "render", "dropped"}
    render, deadline = seen["render"], seen["extra"]
    assert render is not None and render <= reconcile.VERDICT_TIMEOUT
    assert deadline is not None and deadline <= start + reconcile.VERDICT_TIMEOUT + 1
    assert seen["dropped"] == deadline


def test_the_lapse_row_spins_before_the_verdict(isolated_state, monkeypatch):
    _lapse_world(monkeypatch, "drift")
    rows = list(devmode._stack_lapse_check())
    assert rows[0] == ("running", "stack after a time limit", "")


def test_renewing_a_lapsed_level_keeps_what_depends_on_it(isolated_state, monkeypatch):
    # `fy mode gcp=user` again after its time ran out but before the supervisor wrote it back
    # (or with no supervisor): llm=record works with it, so the same command keeps it.
    monkeypatch.setattr(devmode, "reconcile_stack", lambda *a, **k: None)
    devmode.set_mode({"gcp": "sa", "llm": "record"})
    _lapse_gcp_user(isolated_state)
    devmode.set_mode({"gcp": "user"}, ttl=60)
    durable = devmode.read(apply_expiry=False)["mode"]
    assert durable["gcp"] == "user" and durable["llm"] == "record"


def test_a_change_after_a_lapse_lowers_what_it_strands_and_says_so(
    isolated_state, monkeypatch, capsys
):
    monkeypatch.setattr(devmode, "reconcile_stack", lambda *a, **k: None)
    devmode.set_mode({"gcp": "sa", "llm": "record"})
    _lapse_gcp_user(isolated_state)
    capsys.readouterr()
    devmode.set_mode({"github": "on"})
    durable = devmode.read(apply_expiry=False)["mode"]
    assert durable["gcp"] == "off" and durable["llm"] == "off" and durable["github"] == "on"
    assert "llm" in capsys.readouterr().err


def test_a_switch_the_command_sets_is_never_lowered_for_a_lapse(isolated_state, monkeypatch):
    # llm=live without gcp can't work: that's the coherence gate's to refuse, not the lapse's to
    # quietly undo.
    monkeypatch.setattr(devmode, "reconcile_stack", lambda *a, **k: None)
    devmode.set_mode({"gcp": "sa"})
    _lapse_gcp_user(isolated_state)
    with pytest.raises(SystemExit, match="incoherent"):
        devmode.set_mode({"llm": "live"})


def test_a_lapsed_level_reads_with_what_it_strands_lowered(isolated_state):
    # What the supervisor will write: llm=record can't work without gcp, so a `fy up` reading
    # before the write renders llm off too, not a mode nothing will ever hold.
    devmode.set_mode({"gcp": "sa", "llm": "record"})
    _lapse_gcp_user(isolated_state)
    assert devmode.read(apply_expiry=False)["mode"]["llm"] == "record"
    mode = devmode.read()["mode"]
    assert mode["gcp"] == "off" and mode["llm"] == "off"


def test_a_verdict_that_raises_reads_as_one_that_cant_say(isolated_state, monkeypatch):
    from foldyard import reconcile

    _lapse_world(monkeypatch, "drift")

    def raises(self, state):
        raise RuntimeError("render blew up")

    monkeypatch.setattr(reconcile.StackScope, "rows", raises)
    ((status, _, detail),) = _lapse_rows()
    assert status == "warn" and "if the stack is running" in detail


# ── which compose profiles the mode system owns ──────────────────────────────────────────


def test_every_profile_a_level_derives_is_declared_by_its_plugin(isolated_state):
    # The declaration is what `fy up` and a mode change trust to tell a level's services from
    # yours: a profile some mode derives but no plugin declares would be kept as yours, and the
    # emulator a level that's off wanted would outlive it. Every mode of the full config's
    # switches is tried (gcp=sa|user adds `metadata`, storage=staging with gcp adds `cloudsql`).
    import itertools

    rungs = devmode.axes()
    derived: set[str] = set()
    for combo in itertools.product(*rungs.values()):
        mode = dict(zip(rungs, combo, strict=True))
        derived.update(
            p for p in devmode.derive_env(mode).get("COMPOSE_PROFILES", "").split(",") if p
        )
    assert derived == {"metadata", "cloudsql"}
    assert devmode.registry().compose_profiles() == derived


def test_a_profile_no_mode_can_derive_is_not_a_levels(isolated_state):
    # Without a storage overlay there's no storage switch, so no mode adds `cloudsql`: a
    # `cloudsql` service you run by hand is yours, not one `fy up` removes. Without a gcp
    # project there's no gcp switch either.
    from conftest import FULL_TOML, make_config
    from foldyard import plugins

    no_storage = json.loads(json.dumps(FULL_TOML))  # a deep copy to cut down
    no_storage["overlay"] = [o for o in no_storage["overlay"] if "storage" not in o["when"]]
    no_storage["require"] = [r for r in no_storage["require"] if r.get("switch") != "storage"]
    with config.using(make_config(no_storage)):
        assert "storage" not in devmode.axes()
        assert devmode.registry().compose_profiles() == {"metadata"}
    no_gcp = json.loads(json.dumps(no_storage))
    no_gcp["plugins"]["gcp-metadata"] = {}
    plugins._clear_registry_cache()
    with config.using(make_config(no_gcp)):
        assert "gcp" not in devmode.axes()
        assert not devmode.registry().compose_profiles()


def test_the_supervisor_running_old_code_is_read_only_while_it_ticks(isolated_state, monkeypatch):
    # What `fy tui` shows: the supervisor's own claim that its code moved, and only while a live
    # supervisor stands behind it (past the heartbeat's limit the record is a dead one's memory).
    ready = config.supervisor_ready_file()
    assert devmode.supervisor_code_moved() is False  # no record
    ready.parent.mkdir(parents=True, exist_ok=True)
    ready.write_text(json.dumps({"pid": 1, "jobs": {}, "code_moved": True}))
    monkeypatch.setattr(devmode, "heartbeat_age", lambda: 1.0)
    assert devmode.supervisor_code_moved() is True
    monkeypatch.setattr(devmode, "heartbeat_age", lambda: devmode.HEARTBEAT_STALE_SECONDS + 1)
    assert devmode.supervisor_code_moved() is False
    monkeypatch.setattr(devmode, "heartbeat_age", lambda: None)
    assert devmode.supervisor_code_moved() is False
    monkeypatch.setattr(devmode, "heartbeat_age", lambda: 1.0)
    ready.write_text(json.dumps({"pid": 1, "jobs": {}, "code_moved": "yes"}))
    assert devmode.supervisor_code_moved() is False  # only a real True counts
    ready.write_text(json.dumps({"pid": 1, "jobs": {}}))  # a supervisor from before the field
    assert devmode.supervisor_code_moved() is False
    ready.write_text(json.dumps({"pid": 1, "jobs": {}, "code_moved": True}))
    monkeypatch.setattr(devmode, "in_box", lambda: True)
    assert devmode.supervisor_code_moved() is False  # host state: never read from a box
