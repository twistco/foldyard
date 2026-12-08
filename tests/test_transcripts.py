"""transcripts.py — `foldyard transcripts`. The engine is mocked; the copy is REAL (into tmp dirs):
we assert the host-only guard, the bound-out-dir vs box-cp staging choice, the additive copy, and
that nothing the box can write makes the host follow a link out of the transcript tree."""

from __future__ import annotations

import os
import stat
import threading
from pathlib import Path

import pytest

from foldyard import config, stack, transcripts

COPILOT_SESSION = "3f2c9a1e-0b4d-4c3e-9f1a-2b3c4d5e6f70"  # a session-state/<uuid>/ dir


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _archived(root: Path) -> dict[str, str]:
    """Every regular file under ``root`` → its text, links never followed."""
    found: dict[str, str] = {}
    for here, _dirs, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(here) / name
            if path.is_symlink() or not path.is_file():
                found[str(path.relative_to(root))] = "<not a regular file>"
            else:
                found[str(path.relative_to(root))] = path.read_text()
    return found


@pytest.fixture
def mac(tmp_path, monkeypatch):
    """Pretend we're on the host; stack.resolve mocked; engine calls recorded; HOME is a tmp dir
    so the default archives (``~/.claude/projects``, foldyard's own Codex archive under
    ``~/.foldyard/<project>/``) land in the test's tree — and so does Codex's native history
    (``~/.codex/sessions``), which no archive may ever write by default. Returns the recorded
    commands + the tmp checkout + the archive roots."""
    checkout = tmp_path / "repo"
    checkout.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FOLDYARD_STATE_DIR", raising=False)
    monkeypatch.setenv("FOLDYARD_PROJECT", "acme")
    monkeypatch.setattr(config, "in_box", lambda: False)
    ctx = stack.Context(
        main=checkout,
        env={"FOLDYARD_CHECKOUT": str(checkout), "HERE": "dev-stack"},
        compose=[],
        app="app",
        project="tangible-podman",
        worktree="",
    )
    resolved: list[dict] = []
    monkeypatch.setattr(transcripts.stack, "resolve", lambda *a, **k: resolved.append(k) or ctx)
    monkeypatch.setattr(transcripts.stack, "machine_down", lambda: None)
    monkeypatch.setattr(config, "codex_enabled", lambda: False)
    monkeypatch.setattr(config, "copilot_enabled", lambda: False)
    monkeypatch.delenv("DEVBOX_TRANSCRIPTS", raising=False)
    monkeypatch.delenv("DEVBOX_CODEX_TRANSCRIPTS", raising=False)
    monkeypatch.delenv("DEVBOX_COPILOT_TRANSCRIPTS", raising=False)
    monkeypatch.delenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", raising=False)
    monkeypatch.delenv("DRY_RUN", raising=False)

    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        # `<engine> ps` is the box-running probe — empty stdout ⇒ not running.
        return _Proc(0, "")

    monkeypatch.setattr(transcripts.subprocess, "run", fake_run)
    return {
        "checkout": checkout,
        "calls": calls,
        "ctx": ctx,
        "resolved": resolved,
        "claude_archive": home / ".claude/projects",
        # A Codex home of its own (`CODEX_HOME=… codex resume` reads its `sessions/`), per project.
        "codex_home": home / ".foldyard/acme/transcripts/codex",
        "codex_archive": home / ".foldyard/acme/transcripts/codex/sessions",
        # Codex's native history on your computer: never an archive's default destination.
        "codex_native": home / ".codex",
        # Same shape for Copilot: a home of foldyard's own, never ~/.copilot.
        "copilot_home": home / ".foldyard/acme/transcripts/copilot",
        "copilot_archive": home / ".foldyard/acme/transcripts/copilot/session-state",
        "copilot_native": home / ".copilot",
        "src": checkout / "dev-stack/.devbox-claude/projects",
        "codex_src": checkout / "dev-stack/.devbox-codex/sessions",
        "copilot_src": checkout / "dev-stack/.devbox-copilot/session-state",
        # ADR-0033: the from-box (out of the checkout) and the main checkout's slot in it
        "from_box": home / ".foldyard/acme/from-box",
        "fb_src": home / ".foldyard/acme/from-box/main/claude/projects",
        "fb_codex_src": home / ".foldyard/acme/from-box/main/codex/sessions",
        "fb_copilot_src": home / ".foldyard/acme/from-box/main/copilot/session-state",
        # The one Claude project folder the box can legitimately write for this checkout.
        "own": transcripts.claude_project_dir(str(checkout)),
    }


def _walk(src: Path, **kw) -> int:
    """The no-follow walk on its own, with no project-folder filter (the Codex shape) — for the tests
    of the walk's mechanics, which are the same for every tree."""
    return transcripts.sync_archive(src, project_of=None, **kw)


def _session(src: Path, rel: str = "proj/session.jsonl", text: str = "{}") -> Path:
    path = src / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_refuses_in_box(monkeypatch, capsys):
    monkeypatch.setattr(config, "in_box", lambda: True)
    assert transcripts.transcripts() == 1
    assert "ON YOUR COMPUTER" in capsys.readouterr().err


def test_bound_out_dir_is_archived_into_the_hosts_history(mac):
    _session(mac["src"], f"{mac['own']}/session.jsonl")
    assert transcripts.transcripts() == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/session.jsonl": "{}"}
    assert mac["calls"] == []  # host-local: no engine, no rsync, nothing spawned


def test_empty_source_no_box_is_error(mac, capsys):
    # No bound-out dir + the box-running probe returns empty ⇒ nothing to copy.
    assert transcripts.transcripts() == 1
    assert "nothing to copy" in capsys.readouterr().err
    assert not mac["claude_archive"].exists()


def test_box_cp_fallback(mac, monkeypatch):
    """Empty bound-out dir but the box is running ⇒ `<engine> cp` projects/. into a tmp."""
    seq = []

    def fake_run(cmd, **kw):
        seq.append(cmd)
        if cmd[1:2] == ["ps"]:
            return _Proc(0, "deadbeef\n")  # box IS running
        if cmd[1:2] == ["exec"]:
            return _Proc(0, "/home/vscode/.claude")
        if cmd[1:2] == ["cp"]:
            # Drop a session into the cp destination (the tmp staging dir) so it's non-empty.
            _session(Path(cmd[-1]), f"{mac['own']}/s.jsonl")
            return _Proc(0)
        return _Proc(0)

    monkeypatch.setattr(transcripts.subprocess, "run", fake_run)
    assert transcripts.transcripts() == 0
    assert any(c[1:2] == ["cp"] for c in seq)
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "{}"}


def test_box_cp_fallback_does_not_follow_links_the_box_copied_out(mac, monkeypatch, tmp_path):
    """`<engine> cp` reproduces a symlink in the box's projects/ as a symlink in the host's tmp
    stage, pointing at a HOST path — the copy out of the stage must not follow it either."""
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "id_rsa").write_text("TOPSECRET")

    def fake_run(cmd, **kw):
        if cmd[1:2] == ["ps"]:
            return _Proc(0, "deadbeef\n")
        if cmd[1:2] == ["cp"]:
            stage = Path(cmd[-1]) / mac["own"]
            _session(stage, "s.jsonl")
            (stage / "keys").symlink_to(secret)
            (stage / "key.jsonl").symlink_to(secret / "id_rsa")
        return _Proc(0)

    monkeypatch.setattr(transcripts.subprocess, "run", fake_run)
    assert transcripts.transcripts() == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "{}"}


def test_box_fallback_talks_to_the_projects_engine(mac, monkeypatch):
    # The probe/exec/cp must carry the resolved env (the machine's socket) — without it, host-side
    # podman asks its DEFAULT connection, which need not be this project's VM at all.
    envs = []

    def fake_run(cmd, **kw):
        envs.append(kw.get("env"))
        if cmd[1:2] == ["ps"]:
            return _Proc(0, "deadbeef\n")
        if cmd[1:2] == ["cp"]:
            (Path(cmd[-1]) / "s.jsonl").write_text("{}")
        return _Proc(0)

    monkeypatch.setattr(transcripts.subprocess, "run", fake_run)
    assert transcripts.transcripts() == 0
    assert len(envs) == 3 and all(e is mac["ctx"].env for e in envs)  # ps, exec, cp


def test_a_stopped_machine_is_not_booted_for_host_side_transcripts(mac, monkeypatch, capsys):
    # The bound-out dir is on the host; the engine is only the fallback for a RUNNING box, which a
    # stopped VM rules out — so resolve without the machine and ask no engine anything.
    monkeypatch.setattr(transcripts.stack, "machine_down", lambda: "lima machine 'x' is stopped")
    session = _session(mac["src"])
    assert transcripts.transcripts() == 0
    assert mac["resolved"] == [{"no_machine": True}]
    assert mac["calls"] == []
    # …and with nothing bound out, the box isn't asked either: it can't be running.
    session.unlink()
    session.parent.rmdir()
    assert transcripts.transcripts() == 1
    assert mac["calls"] == [] and "nothing to copy" in capsys.readouterr().err


def test_dry_run_writes_nothing(mac, monkeypatch, capsys):
    monkeypatch.setenv("DRY_RUN", "1")
    _session(mac["src"], f"{mac['own']}/session.jsonl")
    assert transcripts.transcripts() == 0
    assert not mac["claude_archive"].exists()
    assert "would copy 1 file" in capsys.readouterr().out


def test_codex_sessions_are_archived_only_when_configured(mac, monkeypatch):
    _session(mac["src"], f"{mac['own']}/claude.jsonl")
    _session(mac["codex_src"], "2026/10/21/codex.jsonl")

    monkeypatch.setattr(config, "codex_enabled", lambda: False)
    assert transcripts.transcripts() == 0
    assert not mac["codex_archive"].exists()

    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    assert transcripts.transcripts() == 0
    assert _archived(mac["codex_archive"]) == {"2026/10/21/codex.jsonl": "{}"}
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/claude.jsonl": "{}"}
    assert not mac["codex_native"].exists()


def test_codex_only_project_does_not_require_claude_source(mac, monkeypatch):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    _session(mac["codex_src"], "codex.jsonl")

    assert transcripts.transcripts() == 0
    assert _archived(mac["codex_archive"]) == {"codex.jsonl": "{}"}
    assert not mac["claude_archive"].exists()


def test_copilot_sessions_are_archived_only_when_configured(mac, monkeypatch):
    _session(mac["src"], f"{mac['own']}/claude.jsonl")
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/events.jsonl")

    monkeypatch.setattr(config, "copilot_enabled", lambda: False)
    assert transcripts.transcripts() == 0
    assert not mac["copilot_archive"].exists()

    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    assert transcripts.transcripts() == 0
    assert _archived(mac["copilot_archive"]) == {f"{COPILOT_SESSION}/events.jsonl": "{}"}
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/claude.jsonl": "{}"}
    # Never Copilot's native history on your computer.
    assert not mac["copilot_native"].exists()


def test_copilot_archives_only_uuid_named_session_dirs(mac, monkeypatch):
    """`session-state/` also holds the CLI's housekeeping — lock dirs, the session index — which
    must not be copied: a Copilot home reading them would see sessions that aren't there."""
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/events.jsonl")
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/checkpoints/one.json")
    _session(mac["copilot_src"], ".session-operation-locks/123.lock")
    _session(mac["copilot_src"], "session-store.db")

    assert transcripts.transcripts() == 0
    assert _archived(mac["copilot_archive"]) == {
        f"{COPILOT_SESSION}/events.jsonl": "{}",
        f"{COPILOT_SESSION}/checkpoints/one.json": "{}",
    }


def test_copilot_only_project_does_not_require_claude_source(mac, monkeypatch):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/events.jsonl")

    assert transcripts.transcripts() == 0
    assert _archived(mac["copilot_archive"]) == {f"{COPILOT_SESSION}/events.jsonl": "{}"}
    assert not mac["claude_archive"].exists()


def test_running_copilot_only_box_without_claude_projects_dir(mac, monkeypatch, capsys):
    # A RUNNING box has no Claude `projects/`: that absence is optional, but it must be CONFIRMED
    # by probing the box — never inferred from a `cp` failure, which could be a real error.
    monkeypatch.setattr(config, "claude_enabled", lambda: False)
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/events.jsonl")

    calls: list[list[str]] = []
    probe_code = [1]  # `test -d`: 1 = absent, 0 = present, 125 = exec failed
    cp_code = [0]

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[1:2] == ["ps"]:
            return _Proc(0, "deadbeef\n")  # box IS running
        if cmd[1:2] == ["cp"]:
            if cp_code[0]:
                return _Proc(cp_code[0], stderr="cp failed")
            _session(Path(cmd[-1]), f"{mac['own']}/s.jsonl")
            return _Proc(0)
        if cmd[3:5] == ["test", "-d"]:
            return _Proc(probe_code[0])
        return _Proc(0, "/home/vscode/.claude")

    monkeypatch.setattr(transcripts.subprocess, "run", fake_run)

    # Confirmed absent ⇒ nothing to do, and no `cp` attempted for it.
    assert transcripts.transcripts() == 0
    assert _archived(mac["copilot_archive"]) == {f"{COPILOT_SESSION}/events.jsonl": "{}"}
    assert not mac["claude_archive"].exists()
    assert not any(c[1:2] == ["cp"] for c in calls)
    assert "no claude transcripts in" in capsys.readouterr().out

    # Confirmed present ⇒ still copied, even though Claude isn't configured: absence, not
    # disinterest, is what makes it optional.
    probe_code[0] = 0  # confirmed present
    calls.clear()
    assert transcripts.transcripts() == 0
    assert any(c[1:2] == ["cp"] for c in calls)
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "{}"}

    # A failed `cp` with the source present is a real failure.
    cp_code[0] = 1
    assert transcripts.transcripts() == 1

    # An inconclusive probe (engine error) is not treated as absence either: cp still runs, and a
    # failure there would be reported normally.
    probe_code[0], cp_code[0] = 125, 0
    calls.clear()
    assert transcripts.transcripts() == 0
    assert any(c[1:2] == ["cp"] for c in calls)

    # …and so is one for Claude when Claude IS configured (no probe, no tolerance).
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    probe_code[0], cp_code[0] = 1, 1
    calls.clear()
    assert transcripts.transcripts() == 1
    assert not any(c[3:5] == ["test", "-d"] for c in calls)


# ── sync_archive / sync_current: the reusable destructive-op guard ───────────────────


def test_sync_archive_noop_in_box(tmp_path, monkeypatch):
    """Inside the box the host archive is unreachable — never attempt a copy (success no-op)."""
    monkeypatch.setattr(config, "in_box", lambda: True)
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(tmp_path / "archive"))
    src = tmp_path / "projects"
    src.mkdir()
    (src / "s.jsonl").write_text("{}")
    assert _walk(src, anchor=tmp_path) == 0
    assert not (tmp_path / "archive").exists()


def test_sync_archive_noop_when_missing_or_empty(mac, monkeypatch):
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(mac["checkout"] / "archive"))
    co = mac["checkout"]
    assert _walk(co / "nope/projects", anchor=co) == 0  # missing
    empty = co / "empty/projects"
    empty.mkdir(parents=True)
    assert _walk(empty, anchor=co) == 0  # present but empty
    assert not (co / "archive").exists()


def test_sync_archive_copies_additively(mac, monkeypatch, tmp_path):
    """``-u`` without ``--delete``, as the rsync it replaces: a newer archive copy wins, an older
    one is replaced, an archive-only file stays, and the copy carries the source's mtime."""
    archive = tmp_path / "archive"
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
    src = mac["checkout"] / "wt/.devbox-claude/projects"
    fresh = _session(src, "p/fresh.jsonl", "source-fresh")
    stale = _session(src, "p/stale.jsonl", "source-older")
    _session(src, "p/new.jsonl", "brand-new")
    os.utime(fresh, ns=(1_000_000_000_000, 2_000_000_000_000))
    os.utime(stale, ns=(1_000_000_000_000, 1_000_000_000_000))
    held_fresh = _session(archive, "p/fresh.jsonl", "archive-older")
    os.utime(held_fresh, ns=(1_000_000_000_000, 1_500_000_000_000))
    held_stale = _session(archive, "p/stale.jsonl", "archive-newer")
    os.utime(held_stale, ns=(1_000_000_000_000, 3_000_000_000_000))
    _session(archive, "p/only-here.jsonl", "keep me")

    assert _walk(src, anchor=mac["checkout"], what="wt feat") == 0
    assert _archived(archive) == {
        "p/fresh.jsonl": "source-fresh",  # source newer ⇒ replaced
        "p/stale.jsonl": "archive-newer",  # archive newer ⇒ kept (-u)
        "p/new.jsonl": "brand-new",
        "p/only-here.jsonl": "keep me",  # never deleted
    }
    assert (archive / "p/fresh.jsonl").stat().st_mtime_ns == 2_000_000_000_000
    # A transcript is private: the archive's new files are the operator's alone.
    assert stat.S_IMODE((archive / "p/new.jsonl").stat().st_mode) == 0o600


def test_same_mtime_different_size_is_recopied(mac, monkeypatch, tmp_path):
    """rsync's quick check: equal mtimes but a different size is not "up to date"."""
    archive = tmp_path / "archive"
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
    src = mac["checkout"] / "projects"
    grown = _session(src, "s.jsonl", "line1\nline2\n")
    held = _session(archive, "s.jsonl", "line1\n")
    for path in (grown, held):
        os.utime(path, ns=(1_000_000_000_000, 1_000_000_000_000))
    assert _walk(src, anchor=mac["checkout"]) == 0
    assert (archive / "s.jsonl").read_text() == "line1\nline2\n"


def test_sync_archive_reports_a_failed_copy(mac, monkeypatch, tmp_path, capsys):
    """A copy that couldn't complete surfaces non-zero, so `worktree remove` can refuse."""
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(tmp_path / "archive"))
    monkeypatch.setattr(transcripts, "MAX_FILE_BYTES", 3)
    src = mac["checkout"] / "projects"
    _session(src, "big.jsonl", "far more than three bytes")
    assert _walk(src, anchor=mac["checkout"]) == transcripts.RC_PARTIAL
    assert "big.jsonl" in capsys.readouterr().err
    assert _archived(tmp_path / "archive") == {}


def test_a_copy_that_would_fill_the_disk_is_refused(mac, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(tmp_path / "archive"))
    monkeypatch.setattr(transcripts, "MIN_FREE_BYTES", 1 << 62)
    src = mac["checkout"] / "projects"
    _session(src, "s.jsonl")
    assert _walk(src, anchor=mac["checkout"]) == transcripts.RC_PARTIAL
    assert "free" in capsys.readouterr().err
    assert _archived(tmp_path / "archive") == {}


def test_sync_current_uses_bound_out_dir(mac):
    _session(mac["src"], f"{mac['own']}/s.jsonl")
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "{}"}


def test_sync_current_honours_devbox_transcripts(mac, monkeypatch):
    alt = mac["checkout"] / "alt-projects"
    _session(alt, f"{mac['own']}/s.jsonl", "alt")
    monkeypatch.setenv("DEVBOX_TRANSCRIPTS", str(alt))
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "alt"}


def test_an_override_outside_the_checkout_still_refuses_its_own_link(mac, monkeypatch, tmp_path):
    """``DEVBOX_TRANSCRIPTS`` may name a dir outside the checkout: its parent is the operator's
    choice (followed), but the dir the box writes into is still opened without following."""
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "id_rsa").write_text("TOPSECRET")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "projects").symlink_to(secret)
    monkeypatch.setenv("DEVBOX_TRANSCRIPTS", str(outside / "projects"))
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) != 0
    assert "TOPSECRET" not in str(_archived(mac["claude_archive"]))


def test_sync_current_archives_configured_codex_into_foldyards_own_dir(mac, monkeypatch, capsys):
    """`fy box down`, `fy nuke` and `fy worktree remove` all archive through `sync_current`: by
    default box Codex sessions go to foldyard's per-project archive, never Codex's own history."""
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    _session(mac["src"], f"{mac['own']}/claude.jsonl")
    _session(mac["codex_src"], "codex.jsonl")

    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0

    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/claude.jsonl": "{}"}
    assert _archived(mac["codex_archive"]) == {"codex.jsonl": "{}"}
    assert not mac["codex_native"].exists()
    assert "archiving Codex transcripts" in capsys.readouterr().out


@pytest.mark.parametrize("archive_from_env", [False, True])
def test_sync_current_codex_uses_child_of_explicit_archive(mac, monkeypatch, archive_from_env):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    _session(mac["codex_src"], "codex.jsonl")
    archive = mac["checkout"].parent / "archive"
    if archive_from_env:
        monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
        dest = ""
    else:
        dest = str(archive)

    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env, dest=dest) == 0
    assert _archived(archive) == {"codex-sessions/codex.jsonl": "{}"}


def test_sync_current_honours_devbox_codex_transcripts(mac, monkeypatch):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    archive = mac["checkout"].parent / "archive"
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
    alt = mac["checkout"] / "alt-codex-sessions"
    _session(alt, "codex.jsonl")
    monkeypatch.setenv("DEVBOX_CODEX_TRANSCRIPTS", str(alt))

    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0
    assert _archived(archive) == {"codex-sessions/codex.jsonl": "{}"}


def test_sync_current_ignores_codex_when_unconfigured(mac):
    _session(mac["codex_src"], "codex.jsonl")

    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0
    assert not mac["codex_archive"].exists()


def test_sync_current_archives_configured_copilot_into_foldyards_own_dir(mac, monkeypatch, capsys):
    """`fy box down`, `fy nuke` and `fy worktree remove` all archive through `sync_current`: by
    default box Copilot sessions go to foldyard's per-project Copilot home, never `~/.copilot`."""
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    _session(mac["src"], f"{mac['own']}/claude.jsonl")
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/events.jsonl")

    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0

    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/claude.jsonl": "{}"}
    assert _archived(mac["copilot_archive"]) == {f"{COPILOT_SESSION}/events.jsonl": "{}"}
    assert not mac["copilot_native"].exists()
    assert "archiving Copilot transcripts" in capsys.readouterr().out


@pytest.mark.parametrize("archive_from_env", [False, True])
def test_sync_current_copilot_uses_child_of_explicit_archive(mac, monkeypatch, archive_from_env):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/events.jsonl")
    archive = mac["checkout"].parent / "archive"
    if archive_from_env:
        monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
        dest = ""
    else:
        dest = str(archive)

    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env, dest=dest) == 0
    assert _archived(archive) == {f"copilot-sessions/{COPILOT_SESSION}/events.jsonl": "{}"}


def test_sync_current_honours_devbox_copilot_transcripts(mac, monkeypatch):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    archive = mac["checkout"].parent / "archive"
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
    alt = mac["checkout"] / "alt-copilot-sessions"
    _session(alt, f"{COPILOT_SESSION}/events.jsonl")
    monkeypatch.setenv("DEVBOX_COPILOT_TRANSCRIPTS", str(alt))

    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0
    assert _archived(archive) == {f"copilot-sessions/{COPILOT_SESSION}/events.jsonl": "{}"}


def test_sync_current_ignores_copilot_when_unconfigured(mac):
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/events.jsonl")

    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0
    assert not mac["copilot_archive"].exists()


def test_sync_current_attempts_codex_after_claude_archive_failure(mac, monkeypatch):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    seen: list[tuple[Path, Path, Path | None]] = []

    def fake_sync(src, *, anchor, project_of, **_kwargs):
        seen.append((src, anchor, project_of))
        return 7 if ".devbox-claude" in str(src) else 0

    monkeypatch.setattr(transcripts, "sync_archive", fake_sync)
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 7
    # Claude's tree is held to the checkout's own project folder; Codex's has no such layout. Each
    # agent's from-box slot first (anchored at the from-box root), then the legacy bind-out.
    from_box = mac["from_box"]
    assert [(str(src), anchor, of) for src, anchor, of in seen] == [
        (str(mac["fb_src"]), from_box, mac["checkout"]),
        (str(mac["src"]), mac["checkout"], mac["checkout"]),
        (str(mac["fb_codex_src"]), from_box, None),
        (str(mac["codex_src"]), mac["checkout"], None),
    ]


# ── the box writes the source tree: no link in it is ever followed ────────────────────
#
# The bound-out dirs live in the checkout, which the box can write. A link planted anywhere on the
# way to them, or inside them, would otherwise make the HOST copy whatever it points at (your ssh
# keys, cloud credentials, another checkout) into the archive — where host tools read it.


@pytest.fixture
def planted(mac, tmp_path, monkeypatch):
    """A host directory holding something secret, and an archive to check it never reaches."""
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "id_rsa").write_text("TOPSECRET")
    archive = tmp_path / "archive"
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
    return {**mac, "secret": secret, "archive": archive}


def _leaked(planted) -> bool:
    return (
        "TOPSECRET" in str(_archived(planted["archive"])) if planted["archive"].exists() else False
    )


def test_a_symlinked_source_root_is_refused(planted, capsys):
    src = planted["src"]
    src.parent.mkdir(parents=True)
    src.symlink_to(planted["secret"])
    assert _walk(src, anchor=planted["checkout"]) == transcripts.RC_REFUSED
    assert not _leaked(planted)
    err = capsys.readouterr().err
    assert str(src) in err and "symlink" in err


def test_a_symlinked_parent_is_refused(planted, capsys, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "projects").mkdir(parents=True)
    (elsewhere / "projects/id_rsa").write_text("TOPSECRET")
    (planted["checkout"] / "dev-stack").mkdir()
    link = planted["checkout"] / "dev-stack/.devbox-claude"
    link.symlink_to(elsewhere)
    assert _walk(planted["src"], anchor=planted["checkout"]) != 0
    assert not _leaked(planted)
    assert str(link) in capsys.readouterr().err


def test_a_symlinked_dev_vm_dir_is_refused(planted, tmp_path):
    """``dev_vm_dir`` is inside the checkout too — the box can swap it for a link as well."""
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / ".devbox-claude/projects").mkdir(parents=True)
    (elsewhere / ".devbox-claude/projects/id_rsa").write_text("TOPSECRET")
    (planted["checkout"] / "dev-stack").symlink_to(elsewhere)
    assert _walk(planted["src"], anchor=planted["checkout"]) != 0
    assert not _leaked(planted)


def test_a_worktree_swapped_for_a_link_is_refused(planted, tmp_path):
    """A worktree's checkout sits in the worktrees root, which the box can write: the anchor's own
    last component is opened without following too (its parents are the operator's)."""
    other = tmp_path / "other-checkout"
    (other / "dev-stack/.devbox-claude/projects").mkdir(parents=True)
    (other / "dev-stack/.devbox-claude/projects/id_rsa").write_text("TOPSECRET")
    worktree = tmp_path / "worktrees/feat"
    worktree.parent.mkdir()
    worktree.symlink_to(other)
    src = worktree / "dev-stack/.devbox-claude/projects"
    assert _walk(src, anchor=worktree) == transcripts.RC_REFUSED
    assert not _leaked(planted)


def test_the_anchors_parents_are_followed(planted, tmp_path):
    """…while a link ABOVE the checkout is the operator's own layout (macOS's /var → /private/var,
    a symlinked workspace dir) and is followed."""
    real = tmp_path / "real-workspace"
    (real / "repo").mkdir(parents=True)
    linked = tmp_path / "workspace"
    linked.symlink_to(real)
    src = linked / "repo/dev-stack/.devbox-claude/projects"
    _session(src, "s.jsonl", "mine")
    assert _walk(src, anchor=linked / "repo") == 0
    assert _archived(planted["archive"]) == {"s.jsonl": "mine"}


def test_a_source_root_that_is_a_file_is_refused(planted):
    planted["src"].parent.mkdir(parents=True)
    planted["src"].write_text("not a dir")
    assert _walk(planted["src"], anchor=planted["checkout"]) != 0
    assert not planted["archive"].exists()


def test_links_inside_the_tree_are_skipped_not_followed(planted, capsys):
    src = planted["src"]
    _session(src, "proj/a.jsonl", "real")
    (src / "proj/keys").symlink_to(planted["secret"])  # a symlinked directory
    (src / "proj/key.jsonl").symlink_to(planted["secret"] / "id_rsa")  # a symlinked file
    assert _walk(src, anchor=planted["checkout"]) == 0
    assert _archived(planted["archive"]) == {"proj/a.jsonl": "real"}
    assert "skipped 2" in capsys.readouterr().err


def test_a_fifo_is_skipped_without_hanging(planted):
    """Opening a FIFO for reading blocks until a writer appears — the box would never write."""
    src = planted["src"]
    _session(src, "proj/a.jsonl", "real")
    os.mkfifo(src / "proj/pipe.jsonl")
    result: list[int] = []
    worker = threading.Thread(
        target=lambda: result.append(_walk(src, anchor=planted["checkout"])),
        daemon=True,
    )
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "the archive copy hung on a FIFO"
    assert result == [0]
    assert _archived(planted["archive"]) == {"proj/a.jsonl": "real"}


def _lstat_lies(monkeypatch, name: str, mode: int) -> None:
    """The box swapped ``name`` for a link AFTER the walk looked at it: make the walk's look
    report ``mode`` while the entry on disk is the link — what's left is the open itself."""
    real = transcripts._lstat_at

    def lying(dir_fd: int, entry: str):
        st = real(dir_fd, entry)
        if entry != name:
            return st
        return os.stat_result((mode | 0o600, *tuple(st)[1:]))

    monkeypatch.setattr(transcripts, "_lstat_at", lying)


def test_a_dir_swapped_for_a_link_mid_walk_is_not_followed(planted, monkeypatch):
    src = planted["src"]
    _session(src, "proj/a.jsonl", "real")
    (src / "proj/keys").symlink_to(planted["secret"])
    _lstat_lies(monkeypatch, "keys", stat.S_IFDIR)
    assert _walk(src, anchor=planted["checkout"]) == 0
    assert not _leaked(planted)


def test_a_file_swapped_for_a_link_mid_walk_is_not_followed(planted, monkeypatch):
    src = planted["src"]
    _session(src, "proj/a.jsonl", "real")
    (src / "proj/key.jsonl").symlink_to(planted["secret"] / "id_rsa")
    _lstat_lies(monkeypatch, "key.jsonl", stat.S_IFREG)
    assert _walk(src, anchor=planted["checkout"]) == 0
    assert not _leaked(planted)


def test_a_file_swapped_for_a_fifo_mid_walk_does_not_hang(planted, monkeypatch):
    src = planted["src"]
    _session(src, "proj/a.jsonl", "real")
    os.mkfifo(src / "proj/pipe.jsonl")
    _lstat_lies(monkeypatch, "pipe.jsonl", stat.S_IFREG)
    worker = threading.Thread(target=lambda: _walk(src, anchor=planted["checkout"]), daemon=True)
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "the archive copy hung on a FIFO"
    assert _archived(planted["archive"]) == {"proj/a.jsonl": "real"}


def test_a_file_that_vanishes_mid_walk_is_tolerated(planted, monkeypatch):
    """A live tree: an agent rotates a file between the listing and the copy."""
    src = planted["src"]
    _session(src, "proj/a.jsonl", "real")
    gone = _session(src, "proj/gone.jsonl", "rotated")
    real = transcripts._lstat_at

    def vanishing(dir_fd: int, entry: str):
        st = real(dir_fd, entry)
        if entry == "gone.jsonl":
            gone.unlink()
        return st

    monkeypatch.setattr(transcripts, "_lstat_at", vanishing)
    assert _walk(src, anchor=planted["checkout"]) == transcripts.RC_VANISHED
    assert _archived(planted["archive"]) == {"proj/a.jsonl": "real"}


def test_an_entry_the_walk_cannot_look_at_is_reported_by_its_path(planted, monkeypatch, capsys):
    src = planted["src"]
    _session(src, "a.jsonl", "real")
    _session(src, "odd.jsonl", "x")
    real = transcripts._lstat_at

    def denied(dir_fd: int, entry: str):
        if entry == "odd.jsonl":
            raise PermissionError(13, "Permission denied")
        return real(dir_fd, entry)

    monkeypatch.setattr(transcripts, "_lstat_at", denied)
    assert _walk(src, anchor=planted["checkout"]) == transcripts.RC_PARTIAL
    assert "odd.jsonl: Permission denied" in capsys.readouterr().err
    assert _archived(planted["archive"]) == {"a.jsonl": "real"}


def test_the_archive_is_not_written_through_a_link_either(planted, tmp_path):
    """The archive is the host's own, but the NAMES in it come from the box: an existing link
    there under a name the box chose must not become a door out of the archive."""
    outside = tmp_path / "outside"
    outside.mkdir()
    planted["archive"].mkdir()
    (planted["archive"] / "proj").symlink_to(outside)
    (planted["archive"] / "held.jsonl").symlink_to(outside / "held.jsonl")
    src = planted["src"]
    _session(src, "proj/a.jsonl", "real")
    _session(src, "held.jsonl", "real")
    assert _walk(src, anchor=planted["checkout"]) == transcripts.RC_PARTIAL
    assert list(outside.iterdir()) == []


def test_transcripts_refuses_a_planted_link(mac, tmp_path, capsys):
    """`fy transcripts` (the by-hand sync) goes through the same walk."""
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "id_rsa").write_text("TOPSECRET")
    mac["src"].parent.mkdir(parents=True)
    mac["src"].symlink_to(secret)
    assert transcripts.transcripts() != 0
    assert not mac["claude_archive"].exists() or "TOPSECRET" not in str(
        _archived(mac["claude_archive"])
    )
    assert "symlink" in capsys.readouterr().err
    assert mac["calls"] == []  # a refused bound-out dir is not "empty": no fallback to the box


# ── the box names the folders: only the checkout's own Claude project is archived ─────
#
# Claude Code files a session under `projects/<its cwd, every non-alphanumeric turned into ->/`,
# and a Claude on your computer resumes the folder named after ITS cwd. The box writes those names,
# so a folder named after another project would put the box's text into that project's resumes.


@pytest.mark.parametrize(
    ("path", "name"),
    [
        # Real folder names from a host's ~/.claude/projects and a box's bound-out dir.
        ("/Users/dain/workspace/foldyard", "-Users-dain-workspace-foldyard"),
        (
            "/Users/dain/workspace/danieldemmel.me-next",
            "-Users-dain-workspace-danieldemmel-me-next",
        ),
        ("/Users/dain/.claude", "-Users-dain--claude"),
        ("/tmp/fy-cq-mine-vpi8867_", "-tmp-fy-cq-mine-vpi8867-"),
        # Per UTF-16 code unit, as JavaScript's regex sees the string: an astral char is two.
        ("/tmp/café/\U0001f600x", "-tmp-caf----x"),
        # Over 200 characters: the first 200, then the base-36 Java-style hash of the PATH.
        ("/Users/x/" + "y" * 191, "-Users-x-" + "y" * 191),
        ("/Users/x/" + "y" * 192, "-Users-x-" + "y" * 191 + "-pcl9cj"),
        ("/home/u/" + "c" * 210 + "/é", "-home-u-" + "c" * 192 + "-zejrbf"),  # negative hash
        ("/home/u/" + "d" * 210 + "/é", "-home-u-" + "d" * 192 + "-9ne7th"),  # positive hash
    ],
)
def test_claude_project_dir_is_claude_codes_own_rule(path, name):
    """Vectors from Claude Code 2.1.306's own function (run under Node), and real folder names."""
    assert transcripts.claude_project_dir(path) == name


def test_only_the_checkouts_own_project_folder_is_archived(mac, capsys):
    own = mac["own"]
    _session(mac["src"], f"{own}/mine.jsonl", "mine")
    _session(mac["src"], "-Users-someone-workspace-other-project/planted.jsonl", "injected")
    _session(mac["src"], "-tmp/scratch.jsonl", "elsewhere")
    _session(mac["src"], "index.html", "<html>")  # a top-level file is no project folder either
    assert transcripts.transcripts() == 0  # a policy skip, not a failure
    assert _archived(mac["claude_archive"]) == {f"{own}/mine.jsonl": "mine"}
    err = capsys.readouterr().err
    for name in ("-Users-someone-workspace-other-project", "-tmp", "index.html"):
        assert name in err
    assert own in err  # says which folder it does archive, so a missing session isn't a mystery


@pytest.mark.parametrize("suffix", ["-old", "-worktrees-feat", "-sub", "-"])
def test_a_folder_that_only_starts_with_the_checkouts_name_is_refused(mac, suffix):
    """`/` and `-` both become `-`, so `<checkout>-old` (a sibling checkout), `<checkout>-worktrees
    /feat` (a default-layout worktree, its own checkout) and `<checkout>/sub` all share the
    checkout's name as a prefix. Only the exact name is this checkout's."""
    _session(mac["src"], f"{mac['own']}/mine.jsonl", "mine")
    _session(mac["src"], f"{mac['own']}{suffix}/planted.jsonl", "injected")
    assert transcripts.transcripts() == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/mine.jsonl": "mine"}


def test_a_file_under_the_checkouts_own_name_is_refused(mac, capsys):
    """Claude only ever makes a FOLDER there; a plain file under that name is the box's own."""
    _session(mac["src"], mac["own"], "not a folder")
    _session(mac["src"], "-tmp/x.jsonl")
    assert transcripts.transcripts() == 0
    assert not mac["claude_archive"].exists() or _archived(mac["claude_archive"]) == {}
    assert f"{mac['own']} (not a folder)" in capsys.readouterr().err


def test_a_worktrees_archive_holds_only_the_worktrees_own_folder(mac, tmp_path):
    """`worktree remove` archives with the WORKTREE as the checkout: main's name is refused there
    (each checkout's box writes its own bound-out dir), and the worktree's own name is kept."""
    wt = tmp_path / "repo-worktrees/feat"
    src = wt / "dev-stack/.devbox-claude/projects"
    own = transcripts.claude_project_dir(str(wt))
    _session(src, f"{own}/wt.jsonl", "wt")
    _session(src, f"{mac['own']}/main.jsonl", "planted for main")
    env = {"FOLDYARD_CHECKOUT": str(wt), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0
    assert _archived(mac["claude_archive"]) == {f"{own}/wt.jsonl": "wt"}


def test_the_live_box_fallback_is_held_to_the_checkouts_folder(mac, monkeypatch):
    """The `<engine> cp` stage is a host tmp dir, but the names in it are still the box's: they are
    checked against the CHECKOUT, not against the stage."""

    def fake_run(cmd, **kw):
        if cmd[1:2] == ["ps"]:
            return _Proc(0, "deadbeef\n")
        if cmd[1:2] == ["cp"]:
            _session(Path(cmd[-1]), f"{mac['own']}/s.jsonl", "mine")
            _session(Path(cmd[-1]), "-Users-someone-other/planted.jsonl", "injected")
        return _Proc(0)

    monkeypatch.setattr(transcripts.subprocess, "run", fake_run)
    assert transcripts.transcripts() == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "mine"}


def test_a_dry_run_names_the_refused_folders_too(mac, monkeypatch, capsys):
    monkeypatch.setenv("DRY_RUN", "1")
    _session(mac["src"], f"{mac['own']}/s.jsonl")
    _session(mac["src"], "-Users-someone-other/planted.jsonl")
    assert transcripts.transcripts() == 0
    out = capsys.readouterr()
    assert "would copy 1 file" in out.out and "-Users-someone-other" in out.err


def test_codex_default_archive_is_per_project_under_foldyards_state(mac, monkeypatch, tmp_path):
    """One project's box can't put sessions in another project's archive — and none in Codex's own
    `~/.codex/sessions`, which `codex resume` on your computer reads for every project."""
    assert transcripts._codex_archive_dest() == mac["codex_archive"]
    monkeypatch.setenv("FOLDYARD_PROJECT", "other")
    other = transcripts._codex_archive_dest()
    assert other != mac["codex_archive"] and other.parent.parent.parent.name == "other"
    # FOLDYARD_STATE_DIR moves it with the rest of the project's host state.
    monkeypatch.setenv("FOLDYARD_STATE_DIR", str(tmp_path / "state"))
    assert transcripts._codex_archive_dest() == (tmp_path / "state").resolve() / (
        "transcripts/codex/sessions"
    )


def test_fy_transcripts_says_where_codex_sessions_went_and_how_to_resume(mac, monkeypatch, capsys):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    _session(mac["codex_src"], "2026/10/21/rollout-x.jsonl")
    assert transcripts.transcripts() == 0
    out = capsys.readouterr().out
    assert f"synced → {mac['codex_archive']}" in out
    assert f"CODEX_HOME={mac['codex_home']} codex resume" in out
    assert not mac["codex_native"].exists()


def test_copilot_default_archive_is_per_project_under_foldyards_state(mac, monkeypatch, tmp_path):
    """One project's box can't put sessions in another project's archive — and none in Copilot's
    own `~/.copilot`, which a `copilot --resume` on your computer reads for every project."""
    assert transcripts._copilot_archive_dest() == mac["copilot_archive"]
    monkeypatch.setenv("FOLDYARD_PROJECT", "other")
    other = transcripts._copilot_archive_dest()
    assert other != mac["copilot_archive"] and other.parent.parent.parent.name == "other"
    # FOLDYARD_STATE_DIR moves it with the rest of the project's host state.
    monkeypatch.setenv("FOLDYARD_STATE_DIR", str(tmp_path / "state"))
    assert transcripts._copilot_archive_dest() == (tmp_path / "state").resolve() / (
        "transcripts/copilot/session-state"
    )


def test_fy_transcripts_says_where_copilot_sessions_went_and_how_to_resume(
    mac, monkeypatch, capsys
):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/events.jsonl")
    assert transcripts.transcripts() == 0
    out = capsys.readouterr().out
    assert f"synced → {mac['copilot_archive']}" in out
    assert f"COPILOT_HOME={mac['copilot_home']} copilot --resume" in out
    assert not mac["copilot_native"].exists()


def test_no_resume_hint_for_an_explicit_archive(mac, monkeypatch, capsys, tmp_path):
    """`<dir>/codex-sessions` is not a Codex home's layout: no recipe that wouldn't work."""
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    _session(mac["codex_src"], "codex.jsonl")
    assert transcripts.transcripts(str(tmp_path / "archive")) == 0
    assert "CODEX_HOME" not in capsys.readouterr().out
    assert _archived(tmp_path / "archive") == {"codex-sessions/codex.jsonl": "{}"}


def test_no_copilot_resume_hint_for_an_explicit_archive(mac, monkeypatch, capsys, tmp_path):
    """Same for `<dir>/copilot-sessions`: not a Copilot home's layout."""
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    _session(mac["copilot_src"], f"{COPILOT_SESSION}/events.jsonl")
    assert transcripts.transcripts(str(tmp_path / "archive")) == 0
    assert "COPILOT_HOME" not in capsys.readouterr().out
    assert _archived(tmp_path / "archive") == {
        f"copilot-sessions/{COPILOT_SESSION}/events.jsonl": "{}"
    }


def test_codex_sessions_are_not_held_to_a_folder_name(mac, monkeypatch):
    """Codex files sessions by DATE (sessions/YYYY/MM/DD) — the project is recorded inside each file,
    which the host does not parse (see the residual-risk note in transcripts.py)."""
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    _session(mac["codex_src"], "2026/10/21/rollout-x.jsonl")
    assert transcripts.transcripts() == 0
    assert _archived(mac["codex_archive"]) == {"2026/10/21/rollout-x.jsonl": "{}"}


# ── the supervisor's per-interval auto-sync (`sweep`) ────────────────────────────────


@pytest.fixture
def sweeper(mac, monkeypatch, tmp_path):
    """A bound checkout with Claude auto-sync on, a populated bound-out dir, and the copy stubbed
    to a settable outcome. Returns the knobs + the log/notify sinks the sweep reports through."""
    transcripts._sweep_state.clear()
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(tmp_path / "archive"))
    monkeypatch.setattr(config, "repo_root", lambda: mac["checkout"])
    monkeypatch.setattr(config, "dev_vm_rel", lambda: "dev-stack")
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_transcript_sync_seconds", lambda: 15.0)
    src = mac["src"]
    _session(src, "session.jsonl")

    box = {"rc": 0}
    copies: list[Path] = []
    logs: list[str] = []
    notes: list[tuple[str, str]] = []

    def fake_mirror(src_fd, dest_dir, dry, **_kw):
        copies.append(dest_dir)
        rc = box["rc"]
        if rc == transcripts.RC_VANISHED:
            return transcripts._Tally(vanished=1)
        if rc == transcripts.RC_PARTIAL:
            return transcripts._Tally(errors=["session.jsonl: Permission denied"])
        if rc:
            raise OSError(rc, "disk on fire")
        return transcripts._Tally(copied=1)

    monkeypatch.setattr(transcripts, "_mirror", fake_mirror)
    return {
        "box": box,
        "copies": copies,
        "logs": logs,
        "notes": notes,
        "src": src,
        "run": lambda: transcripts.sweep(
            logs.append, "", tick_seconds=2.0, notify=lambda t, b: notes.append((t, b))
        ),
    }


def test_sweep_off_by_default(mac, monkeypatch):
    """No `transcript_sync_seconds` ⇒ the sweep does nothing at all (the default posture)."""
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_transcript_sync_seconds", lambda: 0.0)
    monkeypatch.setattr(config, "repo_root", lambda: mac["checkout"])
    _session(mac["src"])
    transcripts._sweep_state.clear()
    transcripts.sweep(lambda m: None, "")
    assert not mac["claude_archive"].exists()
    assert transcripts._sweep_state == {}


def test_sweep_noop_in_box(monkeypatch):
    """The archive is in the host's home — the box must never try (and must not keep state)."""
    monkeypatch.setattr(config, "in_box", lambda: True)
    transcripts._sweep_state.clear()
    transcripts.sweep(lambda m: None, "")
    assert transcripts._sweep_state == {}


def test_sweep_copies_for_real(mac, monkeypatch, tmp_path):
    """The unstubbed sweep: a host-local copy of the bound-out dir into the archive."""
    transcripts._sweep_state.clear()
    archive = tmp_path / "archive"
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
    monkeypatch.setattr(config, "repo_root", lambda: mac["checkout"])
    monkeypatch.setattr(config, "dev_vm_rel", lambda: "dev-stack")
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_transcript_sync_seconds", lambda: 15.0)
    _session(mac["src"], f"{mac['own']}/s.jsonl", "live")
    logs: list[str] = []
    transcripts.sweep(logs.append, "")
    assert _archived(archive) == {f"{mac['own']}/s.jsonl": "live"}
    assert logs == []


def test_sweep_names_refused_folders_once_without_failing(mac, monkeypatch, tmp_path):
    """A refused folder is a policy skip: logged once by name (so "my session didn't archive" has
    an answer in host-supervisor.log), never repeated every interval, never a failure or a
    notification. A NEW refused name is logged once in its turn."""
    transcripts._sweep_state.clear()
    archive = tmp_path / "archive"
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
    monkeypatch.setattr(config, "repo_root", lambda: mac["checkout"])
    monkeypatch.setattr(config, "dev_vm_rel", lambda: "dev-stack")
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_transcript_sync_seconds", lambda: 2.0)
    _session(mac["src"], f"{mac['own']}/s.jsonl", "live")
    _session(mac["src"], "-Users-someone-other/planted.jsonl", "injected")
    logs: list[str] = []
    notes: list[tuple[str, str]] = []

    def run() -> None:
        transcripts.sweep(logs.append, "", notify=lambda t, b: notes.append((t, b)))

    for _ in range(5):
        run()
    assert _archived(archive) == {f"{mac['own']}/s.jsonl": "live"}
    assert len(logs) == 1 and "-Users-someone-other" in logs[0] and mac["own"] in logs[0]
    assert "FAILED" not in logs[0]
    assert transcripts._sweep_state[("", "Claude")]["failing"] is False
    _session(mac["src"], "-tmp/x.jsonl")
    for _ in range(5):
        run()
    assert len(logs) == 2 and "-tmp" in logs[1] and "-Users-someone-other" not in logs[1]
    assert notes == []
    # What it remembers is bounded by what is there now: a name the box removed is forgotten.
    (mac["src"] / "-Users-someone-other/planted.jsonl").unlink()
    (mac["src"] / "-Users-someone-other").rmdir()
    run()
    assert transcripts._sweep_state[("", "Claude")]["refused"] == {"-tmp"}


# The box names every entry in the tree: each one it is told about reaches your terminal (and the
# supervisor's log) with its control characters shown as escapes.
UNPRINTABLE = "\x1b]52;c;aGk=\x07\x9b2J\N{RIGHT-TO-LEFT OVERRIDE}"  # OSC 52, a C1 CSI, a bidi flip
CONTROLS = {"\x1b", "\x07", "\x9b", "\N{RIGHT-TO-LEFT OVERRIDE}"}


def test_the_entries_it_names_are_shown_inert(mac, tmp_path, capsys):
    _session(mac["src"], f"{mac['own']}/mine.jsonl", "mine")
    _session(mac["src"], f"-other{UNPRINTABLE}/planted.jsonl")  # refused, by name
    (mac["src"] / mac["own"] / f"link{UNPRINTABLE}").symlink_to(tmp_path)  # skipped, by path
    assert transcripts.transcripts() == 0
    err = capsys.readouterr().err
    assert "-other\\x1b]52" in err and "link\\x1b]52" in err
    assert not CONTROLS & set(err)


def test_sweep_logs_a_refused_name_inert(mac, monkeypatch, tmp_path):
    transcripts._sweep_state.clear()
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(tmp_path / "archive"))
    monkeypatch.setattr(config, "repo_root", lambda: mac["checkout"])
    monkeypatch.setattr(config, "dev_vm_rel", lambda: "dev-stack")
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_transcript_sync_seconds", lambda: 2.0)
    _session(mac["src"], f"-other{UNPRINTABLE}/planted.jsonl")
    logs: list[str] = []
    transcripts.sweep(logs.append, "")
    assert len(logs) == 1 and "-other\\x1b]52" in logs[0] and not CONTROLS & set(logs[0])


def test_sweep_logs_a_planted_link_naming_it(mac, monkeypatch, tmp_path):
    transcripts._sweep_state.clear()
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(tmp_path / "archive"))
    monkeypatch.setattr(config, "repo_root", lambda: mac["checkout"])
    monkeypatch.setattr(config, "dev_vm_rel", lambda: "dev-stack")
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_transcript_sync_seconds", lambda: 15.0)
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "id_rsa").write_text("TOPSECRET")
    mac["src"].parent.mkdir(parents=True)
    mac["src"].symlink_to(secret)
    logs: list[str] = []
    transcripts.sweep(logs.append, "")
    assert len(logs) == 1 and "FAILED" in logs[0] and str(mac["src"]) in logs[0]
    assert not (tmp_path / "archive/id_rsa").exists()


def test_sweep_interval_floors_to_tick_multiples(sweeper):
    """15s on a 2s tick = 7 ticks = 14s effective — floored, per the config's contract."""
    for _ in range(15):
        sweeper["run"]()
    assert len(sweeper["copies"]) == 3  # ticks 1, 8, 15


def test_sweep_interval_below_one_tick_runs_every_tick(sweeper, monkeypatch):
    """A sub-tick interval floors to 1, never 0 — the tick rate is the floor, not a hot loop."""
    monkeypatch.setattr(config, "claude_transcript_sync_seconds", lambda: 0.5)
    for _ in range(3):
        sweeper["run"]()
    assert len(sweeper["copies"]) == 3


def test_sweep_rearms_when_interval_changes(sweeper, monkeypatch):
    """An adopted-config edit takes effect on the next tick rather than after the old countdown."""
    sweeper["run"]()  # runs, then arms 6 more ticks of waiting
    sweeper["run"]()  # would be a wait...
    assert len(sweeper["copies"]) == 1
    monkeypatch.setattr(config, "claude_transcript_sync_seconds", lambda: 4.0)
    sweeper["run"]()  # ...but the new interval re-arms from zero
    assert len(sweeper["copies"]) == 2


def test_sweep_is_quiet_when_healthy(sweeper, capsys):
    """A healthy sweep says NOTHING: it runs forever and the supervisor tees stdout to the log."""
    for _ in range(15):
        sweeper["run"]()
    assert sweeper["logs"] == []
    assert sweeper["notes"] == []
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_sweep_tolerates_live_tree_churn(sweeper):
    """A file vanishing mid-copy is routine against a tree the agent is writing — reporting it
    would make the notification noise."""
    sweeper["box"]["rc"] = transcripts.RC_VANISHED
    for _ in range(15):
        sweeper["run"]()
    assert sweeper["logs"] == []
    assert sweeper["notes"] == []


def test_sweep_reports_files_it_could_not_copy(sweeper):
    """Unlike rsync's rc 23, a partial copy no longer hides live-tree churn — it is a real file
    left behind (unreadable, over the size cap, no room), so the sweep says so, once."""
    sweeper["box"]["rc"] = transcripts.RC_PARTIAL
    for _ in range(15):
        sweeper["run"]()
    assert len(sweeper["logs"]) == 1 and "Permission denied" in sweeper["logs"][0]


def test_sweep_reports_failure_on_the_edge_only(sweeper):
    """One line when it breaks, one when it heals — not one per interval."""
    sweeper["box"]["rc"] = 12
    for _ in range(15):  # three due passes, all failing
        sweeper["run"]()
    assert len(sweeper["logs"]) == 1
    assert "FAILED" in sweeper["logs"][0] and "disk on fire" in sweeper["logs"][0]

    sweeper["box"]["rc"] = 0
    for _ in range(7):
        sweeper["run"]()
    assert len(sweeper["logs"]) == 2
    assert "recovered" in sweeper["logs"][1]


def test_sweep_notifies_once_after_a_persistent_failure(sweeper):
    """Escalates to the push surface only if it STAYS broken, and only once."""
    sweeper["box"]["rc"] = 12
    for _ in range(7 * transcripts.NOTIFY_AFTER_FAILURES * 2):
        sweeper["run"]()
    assert len(sweeper["notes"]) == 1
    assert "transcript sync" in sweeper["notes"][0][0]
    assert "fy transcripts" in sweeper["notes"][0][1]


def test_sweep_keys_state_per_worktree(sweeper):
    """Two checkouts sweep independently — one failing must not mark the other."""
    logs: list[str] = []
    transcripts.sweep(logs.append, "", tick_seconds=2.0)
    sweeper["box"]["rc"] = 12
    transcripts.sweep(logs.append, "feat", tick_seconds=2.0)
    assert transcripts._sweep_state[("", "Claude")]["failing"] is False
    assert transcripts._sweep_state[("feat", "Claude")]["failing"] is True
    assert len(logs) == 1 and "(feat)" in logs[0]


def test_sweep_covers_codex_independently(sweeper, mac, monkeypatch):
    """Both agents get their own interval, state and destination."""
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_transcript_sync_seconds", lambda: 4.0)
    _session(mac["codex_src"], "s.jsonl")
    sweeper["run"]()
    archive = Path(os.environ["FOLDYARD_TRANSCRIPTS_ARCHIVE"])
    assert sweeper["copies"] == [archive, archive / "codex-sessions"]
    assert {k[1] for k in transcripts._sweep_state} == {"Claude", "Codex"}


def test_sweep_archives_codex_into_foldyards_own_dir_by_default(mac, monkeypatch):
    """The unstubbed sweep with no explicit archive: Codex's sessions land in foldyard's
    per-project archive, and nothing is written under Codex's own history."""
    transcripts._sweep_state.clear()
    monkeypatch.setattr(config, "repo_root", lambda: mac["checkout"])
    monkeypatch.setattr(config, "dev_vm_rel", lambda: "dev-stack")
    monkeypatch.setattr(config, "claude_enabled", lambda: False)
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_transcript_sync_seconds", lambda: 4.0)
    _session(mac["codex_src"], "2026/10/21/rollout-x.jsonl", "live")
    logs: list[str] = []
    transcripts.sweep(logs.append, "")
    assert _archived(mac["codex_archive"]) == {"2026/10/21/rollout-x.jsonl": "live"}
    assert not mac["codex_native"].exists()
    assert logs == []


def test_sweep_never_raises(sweeper, monkeypatch):
    """One agent's hiccup must not wedge the supervisor's reconcile loop."""

    def boom(*_a, **_k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(transcripts, "_archive", boom)
    sweeper["run"]()
    assert len(sweeper["logs"]) == 1 and "disk full" in sweeper["logs"][0]


# ── ADR-0033: the from-box slot, read beside the legacy bind-out for one release ───────────
#
# A box on the from-box layout binds its agents' trees out to the checkout's slot under
# `<state dir>/from-box/` (out of the checkout). The host reads it with the same no-follow walk,
# anchored at the from-box root — whose parent, the state dir, no box can reach — and the same
# own-project-folder rule; Codex's still goes to foldyard's own Codex home, never `~/.codex`.


def test_fy_transcripts_archives_the_from_box_slot(mac):
    _session(mac["fb_src"], f"{mac['own']}/session.jsonl", "new layout")
    assert transcripts.transcripts() == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/session.jsonl": "new layout"}
    assert mac["calls"] == []  # host-local: no engine


def test_both_layouts_are_read_for_this_release(mac):
    _session(mac["fb_src"], f"{mac['own']}/new.jsonl", "from-box")
    _session(mac["src"], f"{mac['own']}/old.jsonl", "checkout")
    assert transcripts.transcripts() == 0
    assert _archived(mac["claude_archive"]) == {
        f"{mac['own']}/new.jsonl": "from-box",
        f"{mac['own']}/old.jsonl": "checkout",
    }
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    _session(mac["fb_src"], f"{mac['own']}/newer.jsonl", "from-box 2")
    assert transcripts.sync_current(env) == 0
    assert f"{mac['own']}/newer.jsonl" in _archived(mac["claude_archive"])


def test_the_from_box_keeps_the_own_project_folder_rule(mac, capsys):
    _session(mac["fb_src"], f"{mac['own']}/s.jsonl", "mine")
    _session(mac["fb_src"], "-Users-someone-other/planted.jsonl", "injected")
    assert transcripts.transcripts() == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "mine"}
    assert "-Users-someone-other" in capsys.readouterr().err


@pytest.mark.parametrize("link", ["main", "main/claude", "main/claude/projects"])
def test_a_symlinked_from_box_slot_is_refused(mac, tmp_path, link):
    # Any box can write the from-box (a sibling container can bind all of it): a slot swapped for a
    # link to a directory on your computer must never be followed into the archive.
    secret = tmp_path / "secret"
    (secret / mac["own"]).mkdir(parents=True)
    (secret / mac["own"] / "id_rsa").write_text("TOPSECRET")
    (secret / "projects" / mac["own"]).mkdir(parents=True)
    (secret / "projects" / mac["own"] / "id_rsa").write_text("TOPSECRET")
    (secret / "claude" / "projects" / mac["own"]).mkdir(parents=True)
    (secret / "claude" / "projects" / mac["own"] / "id_rsa").write_text("TOPSECRET")
    planted = mac["from_box"] / link
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.symlink_to(secret)
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == transcripts.RC_REFUSED
    assert not mac["claude_archive"].exists()  # nothing was copied through the link


def test_a_symlinked_from_box_root_is_refused(mac, tmp_path):
    # The box can't replace the mount root itself, but the walk doesn't rely on that: it starts
    # at the state dir, so even the root's own name is opened without following a link.
    secret = tmp_path / "secret"
    (secret / "main/claude/projects" / mac["own"]).mkdir(parents=True)
    (secret / "main/claude/projects" / mac["own"] / "id_rsa").write_text("TOPSECRET")
    mac["from_box"].parent.mkdir(parents=True, exist_ok=True)
    mac["from_box"].symlink_to(secret)
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == transcripts.RC_REFUSED
    assert not mac["claude_archive"].exists()


def test_a_worktrees_sync_reads_its_own_slot(mac):
    feat = mac["from_box"] / "worktrees/feat/claude/projects"
    _session(feat, f"{mac['own']}/wt.jsonl", "feat")
    _session(mac["fb_src"], f"{mac['own']}/main.jsonl", "main")  # another checkout's slot
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack", "WORKTREE": "feat"}
    assert transcripts.sync_current(env) == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/wt.jsonl": "feat"}


def test_codex_from_box_sessions_go_to_foldyards_own_codex_home(mac, monkeypatch):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    _session(mac["fb_codex_src"], "2026/10/21/rollout-x.jsonl", "codex")
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0
    assert _archived(mac["codex_archive"]) == {"2026/10/21/rollout-x.jsonl": "codex"}
    assert not mac["codex_native"].exists()


def test_an_override_replaces_both_layouts(mac, monkeypatch, tmp_path):
    override = tmp_path / "elsewhere" / "projects"
    _session(override, f"{mac['own']}/o.jsonl", "override")
    _session(mac["fb_src"], f"{mac['own']}/fb.jsonl", "from-box")
    monkeypatch.setenv("DEVBOX_TRANSCRIPTS", str(override))
    env = {"FOLDYARD_CHECKOUT": str(mac["checkout"]), "HERE": "dev-stack"}
    assert transcripts.sync_current(env) == 0
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/o.jsonl": "override"}


def test_the_sweep_reads_the_bound_worktrees_slot(mac, monkeypatch, tmp_path):
    transcripts._sweep_state.clear()
    archive = tmp_path / "archive"
    monkeypatch.setenv("FOLDYARD_TRANSCRIPTS_ARCHIVE", str(archive))
    monkeypatch.setattr(config, "repo_root", lambda: mac["checkout"])
    monkeypatch.setattr(config, "dev_vm_rel", lambda: "dev-stack")
    monkeypatch.setattr(config, "active_worktree", lambda: "feat")
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_transcript_sync_seconds", lambda: 15.0)
    _session(mac["from_box"] / "worktrees/feat/claude/projects", f"{mac['own']}/s.jsonl", "fb")
    _session(mac["src"], f"{mac['own']}/old.jsonl", "legacy")
    logs: list[str] = []
    transcripts.sweep(logs.append, "feat")
    assert _archived(archive) == {
        f"{mac['own']}/s.jsonl": "fb",
        f"{mac['own']}/old.jsonl": "legacy",
    }
    assert logs == []


# ── moving the legacy bind-out out of the checkout (`fy box up`, on the from-box layout) ──────
#
# Creating a box on the from-box layout is the one moment the legacy dir is known to be dead: its
# bind is create-time, the previous box is gone, and only this checkout's box ever bound it. So
# that is where the old tree is moved — COPIED into the new box's slot (an in-box `claude --resume`
# keeps the old sessions) and into the archive on your computer, then removed from the checkout —
# and only when both copies came out whole. Anything short of that keeps it and says so.


def _migrate(mac, *, claude: bool = True, codex: bool = False) -> None:
    mac["from_box"].mkdir(
        parents=True, exist_ok=True
    )  # `boxmounts.prepare`, before the VM shares it
    transcripts.migrate_legacy(
        mac["checkout"],
        "dev-stack",
        claude_to=mac["fb_src"] if claude else None,
        codex_to=mac["fb_codex_src"] if codex else None,
    )


def test_the_legacy_tree_moves_into_the_slot_and_the_archive(mac, capsys):
    _session(mac["src"], f"{mac['own']}/s.jsonl", "old session")
    _migrate(mac)
    assert _archived(mac["fb_src"]) == {f"{mac['own']}/s.jsonl": "old session"}
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "old session"}
    assert not (mac["checkout"] / "dev-stack/.devbox-claude").exists()  # out of the checkout
    out = capsys.readouterr().out
    assert "moved out of the checkout" in out and str(mac["src"]) in out


def test_codex_sessions_move_into_their_slot_and_foldyards_codex_home(mac, monkeypatch):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    _session(mac["codex_src"], "2026/10/01/rollout-a.jsonl", "codex")
    _migrate(mac, claude=False, codex=True)
    assert _archived(mac["fb_codex_src"]) == {"2026/10/01/rollout-a.jsonl": "codex"}
    assert _archived(mac["codex_archive"]) == {"2026/10/01/rollout-a.jsonl": "codex"}
    assert not (mac["checkout"] / "dev-stack/.devbox-codex").exists()
    assert not mac["codex_native"].exists()


def test_another_projects_folder_moves_into_the_slot_but_never_the_archive(mac, capsys):
    # The own-folder rule guards resumes on your computer; the box's own slot is not one, and
    # dropping the folder would delete what the box wrote.
    _session(mac["src"], f"{mac['own']}/s.jsonl", "mine")
    _session(mac["src"], "-tmp-scratch/t.jsonl", "scratch")
    _migrate(mac)
    assert _archived(mac["fb_src"]) == {
        f"{mac['own']}/s.jsonl": "mine",
        "-tmp-scratch/t.jsonl": "scratch",
    }
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "mine"}
    assert not mac["src"].exists()
    assert "-tmp-scratch" in capsys.readouterr().err


def test_an_incomplete_copy_keeps_the_legacy_tree(mac, capsys):
    _session(mac["src"], f"{mac['own']}/s.jsonl", "old")
    (mac["fb_src"] / mac["own"] / "s.jsonl").mkdir(parents=True)  # the slot can't take the file
    _migrate(mac)
    assert (mac["src"] / mac["own"] / "s.jsonl").read_text() == "old"
    assert "kept" in capsys.readouterr().out


def test_a_tree_deeper_than_the_walk_keeps_the_legacy_tree(mac, monkeypatch):
    monkeypatch.setattr(transcripts, "MAX_DEPTH", 1)
    _session(mac["src"], f"{mac['own']}/a/b/deep.jsonl", "deep")
    _migrate(mac)
    assert (mac["src"] / mac["own"] / "a/b/deep.jsonl").read_text() == "deep"


def test_a_failed_archive_keeps_the_legacy_tree(mac, monkeypatch):
    _session(mac["src"], f"{mac['own']}/s.jsonl", "old")
    mac["claude_archive"].parent.mkdir(parents=True)
    mac["claude_archive"].write_text("not a directory")  # the archive can't be written
    _migrate(mac)
    assert (mac["src"] / mac["own"] / "s.jsonl").read_text() == "old"


def test_a_file_vanishing_mid_move_keeps_the_legacy_tree(mac, monkeypatch):
    # Nothing should be writing a dead tree: a file that vanishes mid-copy says something is, so the
    # tree is not the quiet one the move assumes, and it stays.
    _session(mac["src"], f"{mac['own']}/a.jsonl", "real")
    gone = _session(mac["src"], f"{mac['own']}/gone.jsonl", "rotated")
    real = transcripts._lstat_at

    def vanishing(dir_fd: int, entry: str):
        st = real(dir_fd, entry)
        if entry == "gone.jsonl" and gone.exists():
            gone.unlink()
        return st

    monkeypatch.setattr(transcripts, "_lstat_at", vanishing)
    _migrate(mac)
    assert (mac["src"] / mac["own"] / "a.jsonl").read_text() == "real"


def test_a_linked_legacy_dir_is_never_followed(mac, tmp_path):
    secret = tmp_path / "secret"
    _session(secret, f"{mac['own']}/id_rsa", "TOPSECRET")
    mac["src"].parent.mkdir(parents=True)
    mac["src"].symlink_to(secret)
    _migrate(mac)
    assert _archived(secret) == {f"{mac['own']}/id_rsa": "TOPSECRET"}  # nothing deleted there
    assert not mac["fb_src"].exists() or _archived(mac["fb_src"]) == {}
    assert not mac["claude_archive"].exists()


def test_a_link_inside_the_tree_is_removed_never_followed(mac, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET")
    _session(mac["src"], f"{mac['own']}/s.jsonl", "old")
    (mac["src"] / mac["own"] / "planted").symlink_to(secret)
    _migrate(mac)
    assert secret.read_text() == "TOPSECRET"
    assert not mac["src"].exists()  # a link is no session: nothing of value is left behind
    assert _archived(mac["fb_src"]) == {f"{mac['own']}/s.jsonl": "old"}


def test_a_linked_slot_refuses_the_move(mac, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _session(mac["src"], f"{mac['own']}/s.jsonl", "old")
    mac["from_box"].mkdir(parents=True)
    (mac["from_box"] / "main").symlink_to(elsewhere)  # planted before the first new box
    with pytest.raises(OSError):
        _migrate(mac)
    assert list(elsewhere.iterdir()) == []
    assert (mac["src"] / mac["own"] / "s.jsonl").read_text() == "old"


def test_the_legacy_parent_stays_when_it_holds_anything_else(mac):
    _session(mac["src"], f"{mac['own']}/s.jsonl", "old")
    (mac["checkout"] / "dev-stack/.devbox-claude/notes.txt").write_text("mine")
    _migrate(mac)
    assert not mac["src"].exists()
    assert (mac["checkout"] / "dev-stack/.devbox-claude/notes.txt").read_text() == "mine"


def test_without_a_slot_the_legacy_tree_is_only_archived(mac, capsys):
    # An operator's DEVBOX_TRANSCRIPTS: the new box binds there, not into a slot.
    _session(mac["src"], f"{mac['own']}/s.jsonl", "old")
    _migrate(mac, claude=False)
    assert _archived(mac["claude_archive"]) == {f"{mac['own']}/s.jsonl": "old"}
    assert (mac["src"] / mac["own"] / "s.jsonl").exists()
    assert "can be deleted" in capsys.readouterr().out


def test_a_dry_run_moves_nothing(mac, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "1")
    _session(mac["src"], f"{mac['own']}/s.jsonl", "old")
    _migrate(mac)
    assert (mac["src"] / mac["own"] / "s.jsonl").exists()
    assert not mac["claude_archive"].exists()
    assert not mac["fb_src"].exists() or _archived(mac["fb_src"]) == {}


def test_nothing_to_move_says_nothing(mac, capsys):
    _migrate(mac)
    _migrate(mac, codex=True)
    assert capsys.readouterr().out == ""
