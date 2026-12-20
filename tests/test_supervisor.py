"""`supervisor.ensure_background` — the unattended launcher `machine up` (stack.up) calls so the
always-on egress proxy (Phase A′) is up whenever the stack is. It must be Mac-only, idempotent
(never start a second supervisor), and detached. We stub the spawn + the liveness signals so the
guards are exercised with no real `foldyard host` process or podman."""

from __future__ import annotations

import fcntl
import json
import os
import types
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from foldyard import supervisor

# expire_user_modes iterates the active axes; bind a full resolved config so they exist.
pytestmark = pytest.mark.usefixtures("full_config_bound")


@pytest.fixture(autouse=True)
def _logs_in_tmp(monkeypatch, tmp_path):
    """Every tick reads the egress log (held-request pushes) — never the developer's real one."""
    monkeypatch.setenv("FOLDYARD_LOG_DIR", str(tmp_path / "logs"))


@pytest.fixture(autouse=True)
def _no_capability_probes(monkeypatch):
    """reconcile_once probes capabilities via the live registry, but the reconcile tests bind
    SimpleNamespace fake configs the registry can't resolve — default the probe source to "none"
    (symmetric with how they stub desired_daemons). The probe tests override this."""
    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: [])


@pytest.fixture(autouse=True)
def _isolated_capability_state(monkeypatch, tmp_path):
    """Keep every test's capability machinery hermetic (conftest's first rule): the heartbeat
    (re-stamped before each due probe) and capabilities.json (the edge baseline's seed) both go
    to tmp — same filenames the state_dir-patching tests expect — and the module-global probe
    cache / edge baseline / in-flight set start fresh, so tests can't feed each other edges."""
    monkeypatch.setenv("FOLDYARD_HEARTBEAT_FILE", str(tmp_path / "host-supervisor.heartbeat"))
    monkeypatch.setenv("FOLDYARD_CAPABILITIES_FILE", str(tmp_path / "capabilities.json"))
    monkeypatch.setattr(supervisor, "_probe_state", {})
    monkeypatch.setattr(supervisor, "_published_caps", None)
    monkeypatch.setattr(supervisor, "_resnapshot_inflight", set())


def _patch(monkeypatch, tmp_path, *, in_box=False, has_podman=True, daemon_up=False):
    """Wire ensure_background's environment: state dir → tmp, the box/podman/daemon signals, a
    no-op host_command. Returns the list spawns land in (each entry the argv Popen was given)."""
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(supervisor.config, "log_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(supervisor.devmode, "in_box", lambda: in_box)
    monkeypatch.setattr(supervisor, "which", lambda _x: "/usr/bin/podman" if has_podman else None)
    monkeypatch.setattr(supervisor.devmode, "read", lambda: {"mode": {"github": "off"}})
    monkeypatch.setattr(
        supervisor.devmode, "daemon_status", lambda _m: {"egress-proxy": {"up": daemon_up}}
    )
    monkeypatch.setattr(supervisor.devmode, "host_command", lambda: ["foldyard", "host", "run"])
    # The launch path runs the config-pin gate first, and under pytest there's no TTY — so an
    # unadopted checkout REFUSES the launch (configpin.gate). Not these tests' subject; they're
    # about the spawn/singleton logic. test_config_pin.py owns the gate's own behaviour.
    monkeypatch.setattr(supervisor.configpin, "gate", lambda _verb: "clean")

    spawns: list = []

    def _fake_popen(cmd, **kw):
        spawns.append(cmd)
        return types.SimpleNamespace(pid=4242)

    monkeypatch.setattr(supervisor.subprocess, "Popen", _fake_popen)
    return spawns


def test_launches_detached_when_nothing_is_serving(monkeypatch, tmp_path):
    spawns = _patch(monkeypatch, tmp_path)
    pid = supervisor.ensure_background()
    assert pid == 4242
    assert spawns == [["foldyard", "host", "run"]]  # spawned `foldyard host run`, not moved logic
    assert (tmp_path / "host-supervisor.pid").read_text() == "4242"  # dedup hint written


def test_noop_in_the_box(monkeypatch, tmp_path):
    spawns = _patch(monkeypatch, tmp_path, in_box=True)
    assert supervisor.ensure_background() is None and spawns == []  # the box can't run host daemons


def test_noop_without_podman(monkeypatch, tmp_path):
    spawns = _patch(monkeypatch, tmp_path, has_podman=False)
    assert supervisor.ensure_background() is None and spawns == []


def test_launches_when_only_an_orphan_daemon_is_serving(monkeypatch, tmp_path):
    # A port probe cannot prove that a supervisor owns the listener: a dead `fy host` can leave
    # mitmdump orphaned on :8088. With the singleton lock free, launch a replacement supervisor;
    # its first reconcile safely reaps this project's orphan and stages the current addon.
    spawns = _patch(monkeypatch, tmp_path, daemon_up=True)
    assert supervisor.ensure_background() == 4242
    assert spawns == [["foldyard", "host", "run"]]


def test_noop_when_our_pidfile_records_a_live_launch(monkeypatch, tmp_path):
    # A previous launch's pid is still alive (daemons may not have bound their ports yet) → skip.
    spawns = _patch(monkeypatch, tmp_path)
    (tmp_path / "host-supervisor.pid").write_text("999999")
    monkeypatch.setattr(supervisor.os, "kill", lambda _pid, _sig: None)  # 999999 "alive"
    assert supervisor.ensure_background() is None and spawns == []


def test_stale_pidfile_is_cleared_and_a_fresh_one_launched(monkeypatch, tmp_path):
    # A dead pid in the pidfile must self-heal: os.kill raises → clear it → launch fresh.
    spawns = _patch(monkeypatch, tmp_path)
    (tmp_path / "host-supervisor.pid").write_text("999999")

    def _dead(_pid, _sig):
        raise OSError("no such process")

    monkeypatch.setattr(supervisor.os, "kill", _dead)
    assert supervisor.ensure_background() == 4242 and spawns == [["foldyard", "host", "run"]]
    assert (tmp_path / "host-supervisor.pid").read_text() == "4242"  # rewritten to the live pid


# ── singleton lock: the structural one-supervisor-per-project guarantee ──────────────────────────


def test_acquire_singleton_is_exclusive(monkeypatch, tmp_path):
    # The first holder gets the lock; a SECOND attempt (simulating another process via its own fd —
    # flock conflicts across fds) is refused. The held fd stays open so the lock persists.
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    assert supervisor.acquire_singleton() is True
    held = supervisor._lock_fd
    assert held is not None

    # A separate fd to the same lock file = what a second process sees: the flock must fail.
    other = supervisor.os.open(tmp_path / "host-supervisor.lock", supervisor.os.O_RDWR)
    try:
        with pytest.raises(OSError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        supervisor.os.close(other)
        supervisor.os.close(held)  # release so the test process holds no lock afterwards
        supervisor._lock_fd = None


def test_supervisor_running_reflects_the_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    assert supervisor._supervisor_running() is False  # nobody holds it yet

    fd = supervisor.os.open(
        tmp_path / "host-supervisor.lock", supervisor.os.O_RDWR | supervisor.os.O_CREAT
    )
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a "live supervisor" holds the lock
    try:
        assert supervisor._supervisor_running() is True
    finally:
        supervisor.os.close(fd)
    assert supervisor._supervisor_running() is False  # released → free again


def test_stop_bounces_the_project_supervisor_and_clears_the_launch_hint(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    (tmp_path / "host-supervisor.pid").write_text("4242")
    monkeypatch.setattr(supervisor, "_supervisor_running", lambda: True)
    monkeypatch.setattr(supervisor, "_bounce_holder", lambda: True)

    assert supervisor.stop() == 0
    assert not (tmp_path / "host-supervisor.pid").exists()


def test_stop_keeps_the_launch_hint_when_bouncing_the_supervisor_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    pidfile = tmp_path / "host-supervisor.pid"
    pidfile.write_text("4242")
    monkeypatch.setattr(supervisor, "_supervisor_running", lambda: True)
    monkeypatch.setattr(supervisor, "_bounce_holder", lambda: False)

    assert supervisor.stop() == 1
    assert pidfile.exists()


def test_stop_is_a_noop_when_no_project_supervisor_is_running(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    (tmp_path / "host-supervisor.pid").write_text("4242")
    monkeypatch.setattr(supervisor, "_supervisor_running", lambda: False)

    assert supervisor.stop() == 0
    assert not (tmp_path / "host-supervisor.pid").exists()


def test_ensure_background_noop_when_lock_is_held(monkeypatch, tmp_path):
    # Even with the proxy not yet bound (daemon_up=False) and no pidfile, a held singleton lock —
    # e.g. a foreground `fy host` still starting up (it stamps its metadata at acquire, before
    # binding any port) — must stop a second supervisor spawning.
    spawns = _patch(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_heartbeat_age", lambda: None)  # too fresh to have ticked

    lock = tmp_path / "host-supervisor.lock"
    lock.write_text(f"999999 {supervisor._code_fingerprint()}\n")
    fd = supervisor.os.open(lock, supervisor.os.O_RDWR | supervisor.os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert supervisor.ensure_background() is None and spawns == []
    finally:
        supervisor.os.close(fd)


# ── orphan reap: idempotency when a dead supervisor left its proxy bound to the port ─────────────


def _patch_ps(monkeypatch, cmdline: str):
    class _R:
        stdout = cmdline

    monkeypatch.setattr(supervisor.subprocess, "run", lambda *a, **k: _R())


def _proxy_spec(state_dir) -> dict:
    """A daemon spec shaped like the proxy plugin's: mitmdump + the staged addon under state_dir."""
    return {
        "cmd": [
            "/venv/bin/mitmdump",
            "-s",
            f"{state_dir}/egress_proxy.py",
            "--listen-port",
            "41000",
        ]
    }


def _minter_spec(state_dir) -> dict:
    """A daemon spec shaped like the gcp plugin's: python + the staged minter under state_dir."""
    return {"cmd": ["/venv/bin/python3.13", f"{state_dir}/gcp_minter.py"]}


def test_is_our_daemon_matches_this_projects_addon_path(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path / "tangible")
    _patch_ps(monkeypatch, f"mitmdump -s {tmp_path}/tangible/egress_proxy.py --listen-port 41000")
    assert supervisor._is_our_daemon(1, _proxy_spec(tmp_path / "tangible")) is True


def test_is_our_daemon_matches_python_launched_mitmdump_on_macos(monkeypatch, tmp_path):
    # macOS `ps` exposes a Python console script's shebang expansion: argv[0] is the interpreter
    # and the mitmdump executable is argv[1]. This is the real orphan shape emitted by a uv tool
    # install; rejecting it made `fy up` nag forever instead of reaping its own leftover proxy.
    state_dir = tmp_path / "tangible"
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: state_dir)
    _patch_ps(
        monkeypatch,
        f"/uv/foldyard/bin/python /venv/bin/mitmdump -s {state_dir}/egress_proxy.py "
        "--listen-host 0.0.0.0 --listen-port 41000 --set flow_detail=0",
    )
    assert supervisor._is_our_daemon(1, _proxy_spec(state_dir)) is True


def test_is_our_daemon_rejects_other_python_script_with_our_addon_path(monkeypatch, tmp_path):
    # Merely mentioning our staged addon is insufficient: the script behind Python must be the
    # exact daemon executable from the spec, so an unrelated process is never reaped.
    state_dir = tmp_path / "tangible"
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: state_dir)
    _patch_ps(monkeypatch, f"python /tmp/not-mitmdump -s {state_dir}/egress_proxy.py")
    assert supervisor._is_our_daemon(1, _proxy_spec(state_dir)) is False


def test_is_our_daemon_rejects_a_lookalike_direct_executable(monkeypatch, tmp_path):
    # Direct-exec matching is exact basename equality: a lookalike binary whose name merely
    # CONTAINS the daemon's (`not-mitmdump`) must not be misread as the mitmdump process itself,
    # even with our staged addon path on its command line.
    state_dir = tmp_path / "tangible"
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: state_dir)
    _patch_ps(monkeypatch, f"not-mitmdump -s {state_dir}/egress_proxy.py --listen-port 41000")
    assert supervisor._is_our_daemon(1, _proxy_spec(state_dir)) is False


def test_is_our_daemon_rejects_a_sibling_projects_proxy(monkeypatch, tmp_path):
    # Another project's supervisor legitimately runs its own mitmdump under its own singleton
    # lock. Matching ANY foldyard proxy made two projects whose ports collided reap each other's
    # daemons every tick — an endless kill loop (the 2026-07 boot-loop). A sibling's proxy must
    # take the foreign-listener nag path instead.
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path / "tangible")
    _patch_ps(monkeypatch, f"mitmdump -s {tmp_path}/claude-code-log/egress_proxy.py")
    assert supervisor._is_our_daemon(1, _proxy_spec(tmp_path / "tangible")) is False


def test_is_our_daemon_rejects_a_prefix_named_sibling(monkeypatch, tmp_path):
    # `~/.foldyard/app` is a path-PREFIX of `~/.foldyard/app2` — a bare-substring scope would
    # misread app2's live proxy as ours and reap it (the boot-loop, again). The exact staged
    # addon filename (`…/egress_proxy.py`) can't prefix-collide.
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path / "app")
    _patch_ps(monkeypatch, f"mitmdump -s {tmp_path}/app2/egress_proxy.py --listen-port 8088")
    assert supervisor._is_our_daemon(1, _proxy_spec(tmp_path / "app")) is False


def test_is_our_daemon_rejects_an_unrelated_command(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path / "tangible")
    _patch_ps(monkeypatch, f"node {tmp_path}/tangible/server.js --port 41000")
    assert supervisor._is_our_daemon(1, _proxy_spec(tmp_path / "tangible")) is False


def test_is_our_daemon_rejects_a_non_mitmdump_holding_the_addon_path(monkeypatch, tmp_path):
    # The addon path alone is NOT enough: an editor / `cat` with the staged addon file on its
    # command line must never be misread as the proxy and reaped.
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path / "tangible")
    _patch_ps(monkeypatch, f"cat {tmp_path}/tangible/egress_proxy.py")
    assert supervisor._is_our_daemon(1, _proxy_spec(tmp_path / "tangible")) is False


def test_is_our_daemon_matches_a_staged_minter_from_an_older_python(monkeypatch, tmp_path):
    # THE 2026-07-10 incident: an orphaned gcp-minter held :8188 but the ownership test only knew
    # the mitmdump shape, so the supervisor nagged "foreign" forever about its own leftover child.
    # A python daemon must match on the staged script even when the orphan was launched by a
    # DIFFERENT interpreter (an older foldyard venv's python3.12 vs the spec's python3.13).
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path / "tangible")
    _patch_ps(monkeypatch, f"/old/venv/bin/python3.12 {tmp_path}/tangible/gcp_minter.py")
    assert supervisor._is_our_daemon(1, _minter_spec(tmp_path / "tangible")) is True


def test_is_our_daemon_rejects_a_non_python_holding_the_minter_path(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path / "tangible")
    _patch_ps(monkeypatch, f"cat {tmp_path}/tangible/gcp_minter.py")
    assert supervisor._is_our_daemon(1, _minter_spec(tmp_path / "tangible")) is False


def test_is_our_daemon_rejects_a_sibling_projects_minter(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path / "tangible")
    _patch_ps(monkeypatch, f"/venv/bin/python3.13 {tmp_path}/other/gcp_minter.py")
    assert supervisor._is_our_daemon(1, _minter_spec(tmp_path / "tangible")) is False


def test_is_our_daemon_rejects_the_packaged_unstaged_minter(monkeypatch, tmp_path):
    # An orphan from a PRE-STAGING foldyard ran the packaged minter.py, whose path is shared by
    # every project — no safe project scoping, so it takes the nag path (kill it by hand once).
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path / "tangible")
    _patch_ps(monkeypatch, "/venv/bin/python3.13 /venv/lib/foldyard/plugins/gcp_metadata/minter.py")
    assert supervisor._is_our_daemon(1, _minter_spec(tmp_path / "tangible")) is False


def _patch_reap(monkeypatch, *, pids, ours, frees_on):
    """Wire reap_orphan_listener's world: which pids hold the port, whether each is our proxy, and
    after WHICH signal the port frees (``frees_on`` ∈ {SIGTERM, SIGKILL, None}; None = stays bound).
    probe() is bound until that signal lands; an incrementing clock makes the wait deadlines fire."""
    monkeypatch.setattr(supervisor, "_port_listener_pids", lambda _p: pids)
    monkeypatch.setattr(supervisor, "_is_our_daemon", lambda pid, _spec: ours.get(pid, False))
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(supervisor.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(
        supervisor.devmode,
        "probe",
        lambda _p, host=None: frees_on not in [sig for _, sig in killed],
    )
    clock = {"t": 0.0}

    def _mono():
        clock["t"] += 1.0
        return clock["t"]

    monkeypatch.setattr(supervisor.time, "monotonic", _mono)
    monkeypatch.setattr(supervisor.time, "sleep", lambda _s: None)
    monkeypatch.setattr(supervisor, "log", lambda _m: None)
    return killed


def test_reap_kills_our_orphan_and_frees_the_port(monkeypatch):
    # An orphaned mitmdump (our proxy) holds :8088 → SIGTERM it; it releases → port free → True.
    killed = _patch_reap(
        monkeypatch, pids=[11924], ours={11924: True}, frees_on=supervisor.signal.SIGTERM
    )
    assert supervisor.reap_orphan_listener("egress-proxy", 8088, _proxy_spec("/state")) is True
    assert killed == [(11924, supervisor.signal.SIGTERM)]


def test_reap_escalates_to_sigkill_when_sigterm_ignored(monkeypatch):
    # Port stays bound after SIGTERM (past the deadline) → escalate to SIGKILL → then it frees.
    killed = _patch_reap(
        monkeypatch, pids=[222], ours={222: True}, frees_on=supervisor.signal.SIGKILL
    )
    assert supervisor.reap_orphan_listener("egress-proxy", 8088, _proxy_spec("/state")) is True
    assert (222, supervisor.signal.SIGTERM) in killed and (222, supervisor.signal.SIGKILL) in killed


def test_reap_refuses_to_kill_a_foreign_listener(monkeypatch):
    # Something that ISN'T our proxy holds the port → never kill it; return False so the caller nags.
    killed = _patch_reap(monkeypatch, pids=[555], ours={555: False}, frees_on=None)
    assert supervisor.reap_orphan_listener("egress-proxy", 8088, _proxy_spec("/state")) is False
    assert killed == []


def test_reap_never_kills_a_daemon_this_supervisor_is_running(monkeypatch):
    # Our own LIVE child looks exactly like an orphan (our project's staged addon, our mitmdump):
    # reaping it once killed a sibling worktree's working proxy (Tangible, 2026-10-26).
    killed = _patch_reap(
        monkeypatch, pids=[85283], ours={85283: True}, frees_on=supervisor.signal.SIGTERM
    )
    spec = _proxy_spec("/state")
    assert supervisor.reap_orphan_listener("egress-proxy@b", 8136, spec, spare={85283}) is False
    assert killed == []


@pytest.fixture(autouse=True)
def every_checkout_adopted(monkeypatch):
    """The tick reconciles only ADOPTED checkouts (``_report_config_drift`` answers that, and an
    unadopted one gets nothing — see test_config_pin.py). These tests are about the tick's own
    logic on checkouts the operator has adopted, so that answer is fixed at yes here — the same
    way the launch tests stub ``configpin.gate``."""
    monkeypatch.setattr(supervisor, "_report_config_drift", lambda wt, cfg: True)


# What the reconcile tests' stubbed `devmode.read` returns where the posture itself doesn't matter.
_NO_POSTURE = {"mode": {}, "expires": {}, "generation": 0}


def _fake_cfg(wt: str) -> supervisor.config.Config:
    """A real but empty ``config.Config`` for the reconcile tests (the tick binds it and asks the
    registry for the axis→daemon map, so a bare namespace no longer does). The tick also asks
    :mod:`foldyard.configpin` whether that checkout's foldyard.toml still matches the copy the
    host adopted — a ``repo_root`` that doesn't exist reads as "no config either side", i.e. no
    drift, which is what these tests want."""
    return supervisor.config.Config(worktree=wt, repo_root=Path("/nonexistent-checkout"), toml={})


class _StopTick(Exception):
    """Sentinel raised from the stubbed sweep to break main()'s reconcile loop after one tick (it's
    NOT an OSError, so the loop's best-effort guard around sweep doesn't swallow it)."""


def test_reconcile_once_unions_selected_worktree_daemons(monkeypatch, tmp_path):
    cfgs = {"": _fake_cfg(""), "feat": _fake_cfg("feat")}
    modes = {"": {"github": "off"}, "feat": {"github": "on"}}
    desired = {
        "": {
            "egress-proxy": {
                "cmd": ["proxy-main"],
                "env": {"WORKTREE": ""},
                "requires": [],
                "port": None,
                "label": "main",
            }
        },
        "feat": {
            "egress-proxy@feat": {
                "cmd": ["proxy-feat"],
                "env": {"WORKTREE": "feat"},
                "requires": [],
                "port": None,
                "label": "feat",
            }
        },
    }
    launched: list[str] = []

    class FakeChild:
        def __init__(self, name, spec):
            self.name = name
            self.spec = spec
            self.signature = repr((spec["cmd"], sorted(spec["env"].items())))
            self.started_at = 0.0
            self.proc = types.SimpleNamespace(returncode=None)
            launched.append(name)

        def alive(self):
            return True

        def stop(self):
            launched.append(f"stop:{self.name}")

    monkeypatch.setattr(supervisor, "_stamp_heartbeat", lambda: None)  # don't touch the real home
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: ["", "feat"])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", lambda wt: cfgs[wt])
    monkeypatch.setattr(
        supervisor, "expire_user_modes", lambda: modes[supervisor.config.active_worktree()]
    )
    monkeypatch.setattr(
        supervisor.devmode,
        "desired_daemons",
        lambda mode: desired[supervisor.config.active_worktree()],
    )
    monkeypatch.setattr(supervisor.devmode, "env_defaults", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "read", lambda: _NO_POSTURE)
    monkeypatch.setattr(supervisor.devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "write_mirror", lambda *a, **k: None)
    monkeypatch.setattr(supervisor, "Child", FakeChild)

    children: dict = {}
    supervisor.reconcile_once(children, {})

    assert set(children) == {"egress-proxy", "egress-proxy@feat"}
    assert launched == ["egress-proxy", "egress-proxy@feat"]


def test_reconcile_once_applies_env_defaults_via_setdefault(monkeypatch, tmp_path):
    # The environment-default application loop: plugin-derived defaults (env_defaults) land in
    # os.environ BEFORE the daemons' `requires` gate reads it, but only as setdefault — an
    # ambient export (or a host.env secret loaded earlier) always wins over the derived value.
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", _fake_cfg)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda mode: {})
    monkeypatch.setattr(
        supervisor.devmode,
        "env_defaults",
        lambda mode: {"GH_APP_ID": "1234567", "GH_REPO": "derived-repo"},
    )
    monkeypatch.delenv("GH_APP_ID", raising=False)
    monkeypatch.setenv("GH_REPO", "ambient-wins")

    supervisor.reconcile_once({}, {})

    assert os.environ["GH_APP_ID"] == "1234567"  # missing default gets filled in
    assert os.environ["GH_REPO"] == "ambient-wins"  # existing ambient value untouched


def test_stamp_and_read_heartbeat_roundtrip(monkeypatch, tmp_path):
    # _stamp_heartbeat writes the current time to the PROJECT-shared heartbeat; _heartbeat_age reads
    # it back as a small positive age. Missing file → None (unknowable), so it never false-fires as
    # 'wedged'. The heartbeat lives at state_dir (project-level), NOT a per-worktree mirror — that's
    # the fix for a fresh worktree's stale mirror bouncing a healthy supervisor.
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    assert supervisor._heartbeat_age() is None  # nothing stamped yet → unknowable
    supervisor._stamp_heartbeat()
    assert (tmp_path / "host-supervisor.heartbeat").exists()
    age = supervisor._heartbeat_age()
    assert age is not None and 0 <= age < 5


def test_reconcile_once_stamps_the_heartbeat(monkeypatch, tmp_path):
    # Every tick refreshes the liveness stamp so a launcher sees a healthy holder (the
    # per-worktree loop is stubbed inert here, isolating the stamp).
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", _fake_cfg)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "env_defaults", lambda mode: {})
    supervisor.reconcile_once({}, {})
    assert (tmp_path / "host-supervisor.heartbeat").exists()


def test_reconcile_serves_main_daemons_but_writes_no_mirror_when_nothing_is_up(monkeypatch):
    # NOTHING up: main stays the daemon fallback (a box coming up must find a live proxy +
    # CA), but NO mirror is written — an idle supervisor used to re-drop `.dev-mode.json`
    # into a clean checkout every tick, forever, even after the machine itself was deleted.
    written: list = []
    spec = {
        "egress-proxy": {
            "cmd": ["proxy-main"],
            "env": {},
            "requires": [],
            "port": None,
            "label": "main",
        }
    }

    class FakeChild:
        def __init__(self, name, spec):
            self.name = name
            self.spec = spec
            self.signature = repr((spec["cmd"], sorted(spec["env"].items())))
            self.started_at = 0.0
            self.proc = types.SimpleNamespace(returncode=None)

        def alive(self):
            return True

        def stop(self):
            pass

    monkeypatch.setattr(supervisor, "_stamp_heartbeat", lambda: None)
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", _fake_cfg)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {"github": "off"})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda mode: spec)
    monkeypatch.setattr(supervisor.devmode, "env_defaults", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "write_mirror", lambda *a, **k: written.append(a))
    monkeypatch.setattr(supervisor, "Child", FakeChild)

    children: dict = {}
    supervisor.reconcile_once(children, {})

    assert set(children) == {"egress-proxy"}  # the main fallback still serves daemons
    assert written == []  # …but no checkout got a mirror dropped into it


# ── what the supervisor has APPLIED: the record a launch in the box waits on ────────────────────


def test_a_record_takes_a_switch_only_once_it_has_settled():
    mode = {"claude": "on", "codex": "on", "github": "on"}
    previous = {"mode": {"claude": "off", "codex": "off"}, "generation": {"claude": 2, "codex": 2}}
    # claude settled: its new level, at this tick's generation. codex not: still what was applied
    # before, at ITS generation. github not, and never applied: no claim at all (absent reads as
    # "not yet" to the box).
    assert supervisor.applied_record(mode, 5, previous, {"claude"}) == {
        "mode": {"claude": "on", "codex": "off"},
        "generation": {"claude": 5, "codex": 2},
    }


def test_a_record_from_a_later_generation_than_the_posture_is_dropped():
    # The posture file was reset (deleted, a fresh state dir), so generations start again: a kept
    # claim from the old numbering would acknowledge flips it never saw.
    previous = {"mode": {"claude": "on"}, "generation": {"claude": 40}}
    assert supervisor.applied_record({"claude": "on"}, 1, previous, set()) == {
        "mode": {},
        "generation": {},
    }


class _TickChild:
    """A daemon that starts, stays alive and answers (no port to probe)."""

    def __init__(self, name, spec):
        self.name = name
        self.spec = spec
        self.signature = repr((spec["cmd"], sorted(spec["env"].items())))
        self.started_at = 0.0
        self.proc = types.SimpleNamespace(returncode=None)

    def alive(self):
        return True

    def stop(self):
        pass


def _applied_tick(monkeypatch, tmp_path, *, requires=(), live_path=None, now_mode=None):
    """One box-up checkout whose `claude` switch is served by the egress proxy's live settings and
    whose `github` switch has no daemon. Returns the event log: the live-settings syncs and the
    mirror writes, each mirror write with the applied record on disk at that moment."""
    monkeypatch.setenv("FOLDYARD_STATE_DIR", str(tmp_path))
    mode = {"claude": "on", "github": "on"}
    spec = {
        "egress-proxy": {
            "cmd": ["proxy-main"],
            "env": {},
            "requires": list(requires),
            "port": None,
            "label": "main",
            "live": {"path": str(live_path or tmp_path / "live.json"), "data": {"rules": ["c"]}},
        }
    }
    events: list = []
    real_sync = supervisor._sync_live

    def sync(name, spec, *, running):
        events.append(("sync", name))
        return real_sync(name, spec, running=running)

    def mirror(mode, expires, daemons, capabilities=None, generation=None):
        events.append(("mirror", dict(mode), supervisor.devmode.applied(), generation))

    def generation():
        events.append(("generation",))
        return 7

    def expire():
        events.append(("expire",))
        return dict(mode)

    state = {
        "mode": now_mode or mode,
        "expires": {},
        "written": None,
        "daemons": None,
        "generation": 9 if now_mode else 7,
    }
    monkeypatch.setattr(supervisor, "_stamp_heartbeat", lambda: None)
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [""])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", _fake_cfg)
    monkeypatch.setattr(supervisor, "expire_user_modes", expire)
    monkeypatch.setattr(supervisor.devmode, "generation", generation)
    monkeypatch.setattr(supervisor.devmode, "read", lambda *a, **k: state)
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda mode: spec)
    monkeypatch.setattr(supervisor.devmode, "env_defaults", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(
        supervisor.devmode, "axis_daemon", lambda: {"claude": "egress-proxy", "github": None}
    )
    monkeypatch.setattr(supervisor.devmode, "write_mirror", mirror)
    monkeypatch.setattr(supervisor, "_sync_live", sync)
    monkeypatch.setattr(supervisor, "Child", _TickChild)
    return events


_ALL_APPLIED = {"mode": {"claude": "on", "github": "on"}, "generation": {"claude": 7, "github": 7}}


def test_the_tick_records_a_switch_once_its_daemon_has_its_settings(monkeypatch, tmp_path):
    events = _applied_tick(monkeypatch, tmp_path)
    supervisor.reconcile_once({}, {})
    assert supervisor.devmode.applied() == _ALL_APPLIED
    # The generation is read BEFORE the mode the tick reconciles, so the record can only claim an
    # older flip than it applied, never a newer one. The mirror goes out AFTER the proxy's live
    # settings, carrying this tick's record, so "applied" in the box means the proxy has it.
    assert [e[0] for e in events] == ["generation", "expire", "sync", "mirror"]
    assert events[-1][2] == _ALL_APPLIED and events[-1][3] == 7


_BEFORE = {"mode": {"claude": "off", "github": "off"}, "generation": {"claude": 6, "github": 6}}
_CLAUDE_HELD_BACK = {
    "mode": {"claude": "off", "github": "on"},
    "generation": {"claude": 6, "github": 7},
}


def test_a_blocked_daemon_holds_its_switch_back(monkeypatch, tmp_path):
    monkeypatch.delenv("FY_TEST_NEVER_SET", raising=False)
    events = _applied_tick(monkeypatch, tmp_path, requires=["FY_TEST_NEVER_SET"])
    supervisor.devmode.write_applied(_BEFORE)
    supervisor.reconcile_once({}, {})
    # claude waits on a proxy that can't start; github has no daemon, so it applies at once.
    assert supervisor.devmode.applied() == _CLAUDE_HELD_BACK
    assert events[-1][0] == "mirror"  # the heartbeat still goes out


def test_live_settings_that_could_not_be_written_hold_the_switch_back(monkeypatch, tmp_path):
    (tmp_path / "blocker").write_text("a file where the settings dir should be")
    _applied_tick(monkeypatch, tmp_path, live_path=tmp_path / "blocker" / "live.json")
    supervisor.devmode.write_applied(_BEFORE)
    supervisor.reconcile_once({}, {})
    assert supervisor.devmode.applied() == _CLAUDE_HELD_BACK


def test_the_mirror_carries_the_mode_as_it_stands_when_written(monkeypatch, tmp_path):
    # The mirror now goes out at the END of the tick, after daemons that can take a while to
    # start: a `fy mode` flip meanwhile must not be overwritten with the mode the tick began
    # with. The record still says what the tick applied.
    events = _applied_tick(monkeypatch, tmp_path, now_mode={"claude": "off", "github": "on"})
    supervisor.reconcile_once({}, {})
    (_, written_mode, record, generation) = events[-1]
    assert written_mode == {"claude": "off", "github": "on"} and generation == 9  # the flip's
    assert record == _ALL_APPLIED  # what the tick applied, at the generation it began with


def test_the_mirror_a_supervisor_leaves_on_the_way_out_keeps_its_generation(monkeypatch, tmp_path):
    # Shutting down rewrites each up box's mirror to say its daemons are down. Like every other
    # mirror write it names the flip of the posture it shows, so the box never reads generation 0.
    written: list[dict] = []
    monkeypatch.setattr(supervisor, "_publish_blocked", lambda blocked, labels: None)
    monkeypatch.setattr(supervisor.config, "supervisor_ready_file", lambda: tmp_path / "ready")
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [""])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", _fake_cfg)
    monkeypatch.setattr(
        supervisor.devmode,
        "read",
        lambda: {"mode": {"github": "on"}, "expires": {}, "generation": 5},
    )
    monkeypatch.setattr(supervisor.devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(
        supervisor.devmode,
        "write_mirror",
        lambda mode, expires, daemons, *a, **kw: written.append({"mode": mode, **kw}),
    )
    supervisor._shut_down({})
    assert written == [{"mode": {"github": "on"}, "generation": 5}]


def test_a_refused_engine_leaves_the_supervisor_in_charge(monkeypatch):
    # `[engine] cli = "docker"` is one adopted line a box can propose, and podman can leave PATH.
    # The tick asks the engine, and the supervisor is all that expires a mode or stops a daemon: if
    # it ended here, the proxy would carry on injecting credentials with nothing left to stop it.
    # The real up_worktrees, the real engine(): only the daemons are stand-ins.
    spec = {"cmd": ["proxy-main"], "env": {}, "requires": [], "port": None, "label": "main"}
    desired = {"egress-proxy": spec}
    logged: list[str] = []
    notified: list[str] = []
    stopped: list[str] = []

    class FakeChild:
        def __init__(self, name, spec):
            self.name = name
            self.spec = spec
            self.signature = repr((spec["cmd"], sorted(spec["env"].items())))
            self.started_at = 0.0
            self.proc = types.SimpleNamespace(returncode=None)

        def alive(self):
            return True

        def stop(self):
            stopped.append(self.name)

    monkeypatch.setenv("FOLDYARD_ENGINE", "docker")
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    monkeypatch.setattr(supervisor, "_stamp_heartbeat", lambda: None)
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "worktree_config", _fake_cfg)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {"github": "off"})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda mode: desired)
    monkeypatch.setattr(supervisor.devmode, "env_defaults", lambda mode: {})
    monkeypatch.setattr(supervisor, "Child", FakeChild)
    monkeypatch.setattr(supervisor, "log", logged.append)
    monkeypatch.setattr(supervisor, "_notify", lambda title, body: notified.append(body))
    monkeypatch.setattr(supervisor, "_engine_refusals_seen", {})

    children: dict = {}
    supervisor.reconcile_once(children, {})
    supervisor.reconcile_once(children, {})
    assert set(children) == {"egress-proxy"}  # still served, and still this supervisor's
    assert len(notified) == 1 and "podman" in notified[0]  # said, once
    assert sum("podman" in line for line in logged) == 1

    desired = {}  # what `fy mode … off` and a lapsed TTL come to
    supervisor.reconcile_once(children, {})
    assert stopped == ["egress-proxy"] and not children

    logged.clear()
    monkeypatch.setenv("FOLDYARD_ENGINE", "podman")
    supervisor.reconcile_once(children, {})
    assert any("engine" in line for line in logged)  # the all-clear
    logged.clear()
    supervisor.reconcile_once(children, {})
    assert not any("engine" in line for line in logged)
    assert len(notified) == 1


def test_the_daemons_stop_however_the_loop_ends(monkeypatch, tmp_path):
    # A proxy outliving its supervisor has nothing to expire it or stop it. A refused engine no
    # longer ends the loop, but nothing promises nothing else ever will.
    stopped: list[str] = []
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(supervisor.config, "log_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(supervisor.devmode, "in_box", lambda: False)
    monkeypatch.setattr(supervisor, "acquire_singleton", lambda: True)
    monkeypatch.setattr(supervisor, "tee_stdio_to_logfile", lambda: None)
    monkeypatch.setattr(supervisor, "load_host_env", lambda: None)
    monkeypatch.setattr(supervisor, "log", lambda _m: None)
    monkeypatch.setattr(supervisor.signal, "signal", lambda *a, **k: None)
    monkeypatch.setattr(supervisor.allowlist, "clear_ephemeral", lambda: None)
    monkeypatch.setattr(supervisor.configpin, "gate", lambda _verb: "clean")
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [])
    ready = tmp_path / "ready.json"
    ready.write_text("{}")
    monkeypatch.setattr(supervisor.config, "supervisor_ready_file", lambda: ready)

    def tick(children, nagged):
        children["egress-proxy"] = types.SimpleNamespace(stop=lambda: stopped.append("proxy"))
        raise _StopTick

    monkeypatch.setattr(supervisor, "reconcile_once", tick)
    with pytest.raises(_StopTick):
        supervisor.main()
    assert stopped == ["proxy"]
    assert not ready.exists()


def test_main_clears_ephemeral_grants_on_start_then_sweeps_each_tick(monkeypatch, tmp_path):
    # The supervisor owns the allowlist lifecycle: at startup it drops 'until restart'/'once' grants
    # (clear_ephemeral — a restart must not preserve them), then expires lapsed 'once' grants every
    # tick (sweep). Drive main() with everything stubbed and break out after the first sweep.
    calls: list[str] = []
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(supervisor.config, "log_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(supervisor.devmode, "in_box", lambda: False)
    monkeypatch.setattr(supervisor, "acquire_singleton", lambda: True)
    monkeypatch.setattr(supervisor, "tee_stdio_to_logfile", lambda: None)
    monkeypatch.setattr(supervisor, "load_host_env", lambda: None)
    monkeypatch.setattr(supervisor, "log", lambda _m: None)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {"github": "off"})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda _m: {})
    monkeypatch.setattr(supervisor.devmode, "write_mirror", lambda *a, **k: None)
    monkeypatch.setattr(supervisor.devmode, "daemon_status", lambda _m: {})
    monkeypatch.setattr(supervisor.devmode, "read", lambda: {"mode": {}, "expires": {}})
    monkeypatch.setattr(supervisor.signal, "signal", lambda *a, **k: None)  # don't clobber handlers
    monkeypatch.setattr(supervisor.allowlist, "clear_ephemeral", lambda: calls.append("clear"))
    monkeypatch.setattr(supervisor.configpin, "gate", lambda _verb: "clean")  # see _patch

    def _sweep():
        calls.append("sweep")
        raise _StopTick

    monkeypatch.setattr(supervisor.allowlist, "sweep", _sweep)

    with pytest.raises(_StopTick):
        supervisor.main()
    assert calls == ["clear", "sweep"]  # cleared once at startup, then swept on the first tick


def test_main_leaves_grants_its_launcher_already_cleared(monkeypatch, tmp_path):
    # ensure_background cleared them, then offered — the answers belong to THIS supervisor's life.
    calls: list[str] = []
    monkeypatch.setenv(supervisor.GRANTS_CLEARED_ENV, "1")
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(supervisor.config, "log_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(supervisor.devmode, "in_box", lambda: False)
    monkeypatch.setattr(supervisor, "acquire_singleton", lambda: True)
    monkeypatch.setattr(supervisor, "tee_stdio_to_logfile", lambda: None)
    monkeypatch.setattr(supervisor, "load_host_env", lambda: None)
    monkeypatch.setattr(supervisor, "log", lambda _m: None)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {"github": "off"})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda _m: {})
    monkeypatch.setattr(supervisor.devmode, "write_mirror", lambda *a, **k: None)
    monkeypatch.setattr(supervisor.devmode, "daemon_status", lambda _m: {})
    monkeypatch.setattr(supervisor.devmode, "read", lambda: {"mode": {}, "expires": {}})
    monkeypatch.setattr(supervisor.signal, "signal", lambda *a, **k: None)
    monkeypatch.setattr(supervisor.allowlist, "clear_ephemeral", lambda: calls.append("clear"))
    monkeypatch.setattr(supervisor.allowlist, "write_effective", lambda: calls.append("write"))
    monkeypatch.setattr(supervisor.configpin, "gate", lambda _verb: "clean")

    def _sweep():
        calls.append("sweep")
        raise _StopTick

    monkeypatch.setattr(supervisor.allowlist, "sweep", _sweep)
    with pytest.raises(_StopTick):
        supervisor.main()
    assert calls == ["write", "sweep"]  # the effective file still written; nothing cleared
    assert supervisor.GRANTS_CLEARED_ENV not in supervisor.os.environ  # not inherited by daemons


# ── staleness: `fy host` / `fy up` must replace a supervisor running old code ────────────────────


def _hold_lock(tmp_path, content: str | None = None) -> int:
    """Simulate another process holding the singleton lock (flock conflicts across fds), with
    optional holder metadata stamped the way acquire_singleton writes it."""
    path = tmp_path / "host-supervisor.lock"
    if content is not None:
        path.write_text(content)
    fd = supervisor.os.open(path, supervisor.os.O_RDWR | supervisor.os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_acquire_singleton_stamps_pid_and_fingerprint(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    assert supervisor.acquire_singleton() is True
    held = supervisor._lock_fd
    assert held is not None
    try:
        pid, fingerprint = supervisor._holder_info()
        assert pid == supervisor.os.getpid()
        assert fingerprint == supervisor._code_fingerprint()
    finally:
        supervisor.os.close(held)
        supervisor._lock_fd = None


def test_holder_stale_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(supervisor, "_heartbeat_age", lambda: 2.0)
    fp = supervisor._code_fingerprint()
    # Same fingerprint + fresh heartbeat → current, leave it in charge.
    (tmp_path / "host-supervisor.lock").write_text(f"4242 {fp}\n")
    assert supervisor._holder_stale_reason() is None
    # A different fingerprint → the installed code changed since it started.
    (tmp_path / "host-supervisor.lock").write_text("4242 deadbeefdeadbeef\n")
    reason = supervisor._holder_stale_reason()
    assert reason and "code changed" in reason
    # No metadata at all → a pre-metadata supervisor; bounce once to upgrade it.
    (tmp_path / "host-supervisor.lock").write_text("")
    reason = supervisor._holder_stale_reason()
    assert reason and "predates" in reason
    # Same code but the heartbeat stopped → the reconcile loop is wedged.
    (tmp_path / "host-supervisor.lock").write_text(f"4242 {fp}\n")
    monkeypatch.setattr(supervisor, "_heartbeat_age", lambda: 300.0)
    reason = supervisor._holder_stale_reason()
    assert reason and "wedged" in reason


def test_acquire_singleton_stamps_the_checkout_it_serves(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(supervisor.devmode, "main_repo", lambda: Path("/work/acme"))
    assert supervisor.acquire_singleton() is True
    held = supervisor._lock_fd
    assert held is not None
    try:
        assert supervisor._holder_checkout() == "/work/acme"
        assert supervisor._holder_info() == (os.getpid(), supervisor._code_fingerprint())
    finally:
        os.close(held)
        supervisor._lock_fd = None


def test_a_holder_serving_another_checkout_is_stale(monkeypatch, tmp_path):
    # A supervisor serves the checkout it was launched from: its registry is that checkout's, so a
    # launch from another checkout of the same project (a second clone; each e2e test's own copy
    # of the example) is never served — and its readiness wait could only time out.
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(supervisor, "_heartbeat_age", lambda: 2.0)
    monkeypatch.setattr(supervisor.devmode, "main_repo", lambda: Path("/work/acme-two"))
    lock = tmp_path / "host-supervisor.lock"
    lock.write_text(f"4242 {supervisor._code_fingerprint()}\n/work/acme\n")
    reason = supervisor._holder_stale_reason()
    assert reason and "/work/acme" in reason and "/work/acme-two" in reason
    lock.write_text(f"4242 {supervisor._code_fingerprint()}\n/work/acme-two\n")
    assert supervisor._holder_stale_reason() is None


def test_ensure_background_replaces_a_stale_holder(monkeypatch, tmp_path):
    # The lock is held by a supervisor with a STALE fingerprint → ensure_background bounces it
    # (stubbed: the "holder" releases on SIGTERM) and spawns a fresh one.
    spawns = _patch(monkeypatch, tmp_path, daemon_up=True)  # daemons up must NOT protect stale code
    fd = _hold_lock(tmp_path, "4242 deadbeefdeadbeef\n")
    killed: list[tuple[int, int]] = []

    def _kill(pid, sig):
        killed.append((pid, sig))
        if sig == supervisor.signal.SIGTERM:
            supervisor.os.close(fd)  # the holder shuts down cleanly → flock releases

    monkeypatch.setattr(supervisor.os, "kill", _kill)
    monkeypatch.setattr(supervisor.time, "sleep", lambda _s: None)
    assert supervisor.ensure_background() == 4242
    assert spawns == [["foldyard", "host", "run"]]
    assert (4242, supervisor.signal.SIGTERM) in killed


def test_ensure_background_still_noops_on_a_current_holder(monkeypatch, tmp_path):
    # Same code + healthy heartbeat → exactly the old behaviour: never start a second.
    spawns = _patch(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_heartbeat_age", lambda: 2.0)
    fd = _hold_lock(tmp_path, f"999999 {supervisor._code_fingerprint()}\n")
    try:
        assert supervisor.ensure_background() is None and spawns == []
    finally:
        supervisor.os.close(fd)


def _order(monkeypatch) -> list[str]:
    """Record the launch's grant-lifecycle steps in order: clear, offer, spawn (with whether the
    spawned supervisor was told the clear is done)."""
    events: list[str] = []
    monkeypatch.setattr(supervisor.allowlist, "clear_ephemeral", lambda: events.append("clear"))
    monkeypatch.setattr(supervisor, "_offer_recommended", lambda: events.append("offer"))

    def _fake_popen(cmd, **kw):
        told = (kw.get("env") or {}).get(supervisor.GRANTS_CLEARED_ENV) == "1"
        events.append("spawn (cleared)" if told else "spawn")
        return types.SimpleNamespace(pid=4242)

    monkeypatch.setattr(supervisor.subprocess, "Popen", _fake_popen)
    return events


def test_a_launch_offers_after_the_restart_has_cleared_grants(monkeypatch, tmp_path):
    # Session/once grants end when a supervisor starts. The offer used to run BEFORE that start, so
    # it skipped hosts whose session grant was about to vanish, and an operator's [s]ession/[o]nce
    # answer was wiped by the supervisor that started a moment later. The launcher is now the
    # restart moment: clear, then offer, then spawn a supervisor told not to clear again.
    _patch(monkeypatch, tmp_path)
    events = _order(monkeypatch)
    assert supervisor.ensure_background() == 4242
    assert events == ["clear", "offer", "spawn (cleared)"]


@pytest.mark.parametrize(
    "failure", [OSError("disk full"), SystemExit("✗ the allow-store is unreadable")]
)
def test_a_failed_clear_leaves_the_clear_to_the_supervisor(monkeypatch, tmp_path, capsys, failure):
    # Don't tell the supervisor the grants are gone when they aren't: it would keep last session's
    # grants across the restart. It clears (or reports the store) itself, as before this change —
    # so nothing is offered either: a [s]ession/[o]nce answer would be wiped by that clear.
    _patch(monkeypatch, tmp_path)
    events = _order(monkeypatch)

    def _fail():
        events.append("clear failed")
        raise failure

    monkeypatch.setattr(supervisor.allowlist, "clear_ephemeral", _fail)
    assert supervisor.ensure_background() == 4242  # the launch still goes on
    assert events == ["clear failed", "spawn"]
    err = capsys.readouterr().err
    assert str(failure) in err and "next launch" in err


def test_replacing_a_stale_holder_clears_and_offers_after_the_bounce(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    fd = _hold_lock(tmp_path, "4242 deadbeefdeadbeef\n")
    events = _order(monkeypatch)

    def _kill(pid, sig):
        if sig == supervisor.signal.SIGTERM:
            events.append("bounce")
            supervisor.os.close(fd)

    monkeypatch.setattr(supervisor.os, "kill", _kill)
    monkeypatch.setattr(supervisor.time, "sleep", lambda _s: None)
    assert supervisor.ensure_background() == 4242
    assert events == ["bounce", "clear", "offer", "spawn (cleared)"]


def test_a_current_holder_keeps_its_grants_and_still_offers(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_heartbeat_age", lambda: 2.0)
    fd = _hold_lock(tmp_path, f"999999 {supervisor._code_fingerprint()}\n")
    events = _order(monkeypatch)
    try:
        assert supervisor.ensure_background() is None
    finally:
        supervisor.os.close(fd)
    assert events == ["offer"]


def test_stamp_log_lines_prefixes_complete_lines_and_holds_a_partial():
    out, rest = supervisor._stamp_log_lines(b"alpha\nbeta\npartial")
    lines = out.decode().splitlines()
    assert len(lines) == 2 and lines[0].endswith(" alpha") and lines[1].endswith(" beta")
    assert all(
        "T" in ln[:30] for ln in lines
    )  # each is prefixed with an ISO-8601 (date'T'time) stamp
    assert rest == b"partial"  # the newline-less tail is held back so a stamp never lands mid-line
    assert supervisor._stamp_log_lines(b"none yet") == (
        b"",
        b"none yet",
    )  # no newline → nothing emitted


# The log is every child daemon's output too, so one runaway child could fill the disk: a mitmproxy
# crash loop wrote 52k tracebacks, each repeating a ~190 KB body chunk, 10 GB in an hour
# (2026-12-14). A line is cut past LOG_LINE_MAX, and the file rotates past LOG_MAX_BYTES.


def _body(stamped: bytes) -> bytes:
    return stamped.split(b" ", 1)[1]


def test_a_line_past_the_cap_keeps_its_head_and_says_how_much_was_cut(monkeypatch):
    monkeypatch.setattr(supervisor, "LOG_LINE_MAX", 16)
    out, rest = supervisor._stamp_log_lines(b"short\n" + b"A" * 16 + b"B" * 84 + b"\nnext")
    first, second = out.splitlines()
    assert _body(first) == b"short"
    assert _body(second) == "AAAAAAAAAAAAAAAA … [84 more bytes cut]".encode()
    assert rest == b"next"


def test_a_line_that_never_ends_is_held_only_up_to_the_cap(monkeypatch):
    # The tee holds a line until its newline: one without an end mustn't grow the supervisor.
    monkeypatch.setattr(supervisor, "LOG_LINE_MAX", 16)
    lines = supervisor._LogLines()
    for _ in range(1000):
        assert lines.feed(b"x" * 4096) == b""
    assert len(lines.held) == 16
    (line,) = lines.feed(b"y\n").splitlines()
    assert _body(line) == b"x" * 16 + f" … [{1000 * 4096 - 16 + 1} more bytes cut]".encode()
    assert lines.held == b""


def _rotating(monkeypatch, tmp_path, *, max_bytes: int = 100, backups: int = 2):
    monkeypatch.setattr(supervisor, "LOG_MAX_BYTES", max_bytes)
    monkeypatch.setattr(supervisor, "LOG_BACKUPS", backups)
    return supervisor._RotatingLog(tmp_path / "host-supervisor.log")


def _backups(tmp_path) -> list[Path]:
    return sorted(tmp_path.glob("host-supervisor.2*Z.log"))


def test_the_log_rotates_to_a_dated_backup_past_its_size(monkeypatch, tmp_path):
    log = _rotating(monkeypatch, tmp_path)
    log.write(b"a" * 60 + b"\n")
    assert _backups(tmp_path) == []
    log.write(b"b" * 60 + b"\n")  # past 100 bytes: what was written moves aside
    (backup,) = _backups(tmp_path)
    assert backup.read_bytes() == b"a" * 60 + b"\n" + b"b" * 60 + b"\n"
    # The fresh file says where the earlier lines went, for whoever is reading it next.
    (note,) = (tmp_path / "host-supervisor.log").read_text().splitlines()
    assert f"earlier lines are in {backup.name}" in note
    log.write(b"c\n")
    assert (tmp_path / "host-supervisor.log").read_text().splitlines() == [note, "c"]


def test_a_log_that_cant_be_reopened_after_rotating_keeps_logging_once_it_can(
    monkeypatch, tmp_path
):
    # Disk full or out of file descriptors right after the move: the write that rotated must not
    # leave a closed file behind, or the next one raises out of the pump thread, which then stops
    # draining fd 1/2 and blocks the supervisor and mitmdump the moment the pipe fills.
    log = _rotating(monkeypatch, tmp_path)
    real_open = open
    failures = iter([OSError(24, "Too many open files")])

    def flaky_open(*args, **kwargs):
        error = next(failures, None)
        if error is not None:
            raise error
        return real_open(*args, **kwargs)

    monkeypatch.setattr(supervisor, "open", flaky_open, raising=False)
    log.write(b"a" * 120 + b"\n")  # rotates; the reopen fails
    log.write(b"reopens\n")  # opens the file afresh
    log.write(b"after\n")
    (backup,) = _backups(tmp_path)
    assert backup.read_bytes() == b"a" * 120 + b"\n"
    assert (tmp_path / "host-supervisor.log").read_bytes() == b"reopens\nafter\n"


def test_a_rotation_whose_reopen_fails_still_prunes_the_backups(monkeypatch, tmp_path):
    # Pruning doesn't need the new file: a reopen that keeps failing mustn't let backups pile up.
    log = _rotating(monkeypatch, tmp_path, backups=2)
    stamps = iter(["20261201T000000Z", "20261202T000000Z", "20261203T000000Z"])
    monkeypatch.setattr(supervisor, "_rotation_stamp", lambda: next(stamps))
    log.write(b"a" * 120 + b"\n")
    log.write(b"b" * 120 + b"\n")
    real_open = open
    failures = iter([OSError(28, "No space left on device")])

    def flaky_open(*args, **kwargs):
        error = next(failures, None)
        if error is not None:
            raise error
        return real_open(*args, **kwargs)

    monkeypatch.setattr(supervisor, "open", flaky_open, raising=False)
    log.write(b"c" * 120 + b"\n")  # the third rotation; its reopen fails
    assert [p.name for p in _backups(tmp_path)] == [
        "host-supervisor.20261202T000000Z.log",
        "host-supervisor.20261203T000000Z.log",
    ]


def test_rotation_keeps_the_newest_backups_and_only_prunes_its_own(monkeypatch, tmp_path):
    log = _rotating(monkeypatch, tmp_path, backups=2)
    mine = tmp_path / "host-supervisor.trimmed-20261217.log"  # an operator's own copy
    mine.write_text("kept\n")
    stamps = iter(["20261201T000000Z", "20261202T000000Z", "20261203T000000Z"])
    monkeypatch.setattr(supervisor, "_rotation_stamp", lambda: next(stamps))
    for _ in range(3):
        log.write(b"z" * 120 + b"\n")
    assert [p.name for p in _backups(tmp_path)] == [
        "host-supervisor.20261202T000000Z.log",
        "host-supervisor.20261203T000000Z.log",
    ]
    assert mine.read_text() == "kept\n"


def test_a_rotation_that_would_overwrite_a_backup_waits(monkeypatch, tmp_path):
    # Two rotations in one second would name the same backup: the second waits for the next.
    log = _rotating(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_rotation_stamp", lambda: "20261201T000000Z")
    log.write(b"a" * 120 + b"\n")
    log.write(b"b" * 120 + b"\n")
    (backup,) = _backups(tmp_path)
    assert backup.read_bytes() == b"a" * 120 + b"\n"
    assert (tmp_path / "host-supervisor.log").read_bytes().endswith(b"b" * 120 + b"\n")


def test_load_host_env_refreshes_edits_but_keeps_ambient_overrides(monkeypatch, tmp_path):
    # host.env is re-read every reconcile tick, so a secret written AFTER the supervisor booted goes
    # live without a restart — the fix for "the token's in host.env but the daemon still nags it's
    # missing". But a var the operator exported into the supervisor's OWN env still wins (the
    # original setdefault precedence), and a rotated host.env value updates in place.
    host_env = tmp_path / "host.env"
    monkeypatch.setattr(supervisor.config, "host_env_file", lambda: host_env)
    monkeypatch.setenv("AMBIENT_ONE", "from-shell")  # exported into the supervisor's env at boot
    monkeypatch.delenv("KEYLESS_TOKEN", raising=False)  # not set yet — lives only in host.env
    monkeypatch.setattr(
        supervisor, "_host_env_ambient", None
    )  # fresh ambient snapshot for the test

    host_env.write_text("AMBIENT_ONE=from-file\nKEYLESS_TOKEN=sk-ant-oat-first\n")
    supervisor.load_host_env()  # first load — snapshots {AMBIENT_ONE, …} as the ambient overrides
    assert supervisor.os.environ["AMBIENT_ONE"] == "from-shell"  # ambient export wins over host.env
    assert supervisor.os.environ["KEYLESS_TOKEN"] == "sk-ant-oat-first"  # loaded from host.env

    host_env.write_text("AMBIENT_ONE=from-file\nKEYLESS_TOKEN=sk-ant-oat-rotated\n")
    supervisor.load_host_env()  # a later tick re-reads the file
    assert supervisor.os.environ["KEYLESS_TOKEN"] == "sk-ant-oat-rotated"  # host.env edit is live
    assert supervisor.os.environ["AMBIENT_ONE"] == "from-shell"  # still not clobbered


def test_reconcile_launches_the_proxy_once_host_env_gains_its_required_token(monkeypatch, tmp_path):
    # THE fix, end to end. The box always routes through the always-on egress proxy, whose
    # `requires` gate reads os.environ. A keyless token captured AFTER the supervisor started (the
    # `fy up` → capture-prompt ordering) sits in host.env; a healthy supervisor that `fy up` won't
    # restart must pick it up on a later tick and launch the proxy — NOT stay down (nagging "needs
    # CLAUDE_CODE_OAUTH_TOKEN"), which left the always-routing box with no network.
    host_env = tmp_path / "host.env"
    monkeypatch.setattr(supervisor.config, "host_env_file", lambda: host_env)
    # Only ever lives in host.env. setenv first so monkeypatch records "absent" and removes the
    # token the supervisor loads into os.environ below — a bare delenv of an absent var records
    # nothing, and the token leaked into every later test on the worker.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.setattr(
        supervisor, "_host_env_ambient", None
    )  # fresh ambient snapshot for the test

    spec = {
        "cmd": ["proxy"],
        "env": {},
        "requires": ["CLAUDE_CODE_OAUTH_TOKEN"],
        "port": None,
        "label": "egress proxy (claude keyless)",
    }
    launched: list[str] = []

    class FakeChild:
        def __init__(self, name, spec):
            self.name, self.spec = name, spec
            self.signature = repr((spec["cmd"], sorted(spec["env"].items())))
            self.started_at = 0.0
            self.proc = types.SimpleNamespace(returncode=None)
            launched.append(name)

        def alive(self):
            return True

        def stop(self):
            launched.append(f"stop:{self.name}")

    monkeypatch.setattr(supervisor, "_stamp_heartbeat", lambda: None)
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [""])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", _fake_cfg)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {"claude": "on"})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda mode: {"egress-proxy": spec})
    monkeypatch.setattr(supervisor.devmode, "env_defaults", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "read", lambda: _NO_POSTURE)
    monkeypatch.setattr(supervisor.devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "write_mirror", lambda *a, **k: None)
    monkeypatch.setattr(supervisor, "Child", FakeChild)

    children: dict = {}
    nagged: dict = {}

    # Tick 1: the token isn't captured yet → the proxy's `requires` is unmet → it must NOT launch.
    supervisor.reconcile_once(children, nagged)
    assert children == {} and launched == []

    # The keyless capture appends the token to host.env AFTER the supervisor is already running.
    host_env.write_text("CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat-captured\n")

    # Tick 2: the per-tick reload makes it live → the proxy launches, with no `fy host --restart`.
    supervisor.reconcile_once(children, nagged)
    assert set(children) == {"egress-proxy"} and launched == ["egress-proxy"]
    assert supervisor.os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat-captured"


# ── TTL expiry settles the posture coherent (consolidation proposal E) ───────────────────


def test_expiry_settles_stranded_dependents(isolated_state):
    # gcp lapsing under llm=record used to strand llm on an error combination (real Vertex
    # calls with no identity — only failure possible) until the next interactive `fy mode`.
    # The expiry write must cascade the dependent down IN THE SAME atomic write.
    from datetime import timedelta

    from foldyard import devmode

    devmode.set_mode({"gcp": "sa", "llm": "record"})
    raw = json.loads(isolated_state["auth"].read_text())
    raw["expires"]["gcp"] = devmode._iso(devmode.now() - timedelta(hours=1))
    isolated_state["auth"].write_text(json.dumps(raw))

    mode = supervisor.expire_user_modes()

    assert mode["gcp"] == "off" and mode["llm"] == "off"
    durable = devmode.read(apply_expiry=False)["mode"]
    assert durable["gcp"] == "off" and durable["llm"] == "off"  # settled durably, not just read
    assert not [
        m for s, m in devmode.registry().mode_issues(durable) if s == "error"
    ]  # landed coherent


def test_expiry_without_dependents_reverts_only_the_lapsed_axis(isolated_state):
    # github=on is genuinely UNRELATED to gcp (no mode_issues link) — it must survive the
    # gcp expiry untouched, proving the settle cascade only reaches actual dependents.
    from datetime import timedelta

    from foldyard import devmode

    devmode.set_mode({"gcp": "user", "github": "on"}, ttl=60)
    raw = json.loads(isolated_state["auth"].read_text())
    raw["expires"]["gcp"] = devmode._iso(devmode.now() - timedelta(hours=1))
    isolated_state["auth"].write_text(json.dumps(raw))
    mode = supervisor.expire_user_modes()
    assert mode["gcp"] == "off" and mode["github"] == "on"  # unrelated raised axis kept


def _backdate(state, axis: str) -> None:
    from foldyard import devmode

    raw = json.loads(state["auth"].read_text())
    raw["expires"][axis] = devmode._iso(devmode.now() - timedelta(hours=1))
    state["auth"].write_text(json.dumps(raw))


@pytest.fixture
def lapse_world(isolated_state, monkeypatch):
    """A TTL lapse on a real state file, with the seams it must (not) reach recorded: the stack
    reconcile (compose), the engine, the compose files and the notifications."""
    from foldyard import config, devmode, stack

    world: dict[str, Any] = {"reconciled": [], "notified": [], "asked": [], "state": isolated_state}
    monkeypatch.setattr(config, "has_compose_stack", lambda: True)

    def asked(what):
        return lambda *a, **k: world["asked"].append(what)

    monkeypatch.setattr(
        stack, "reconcile_posture", lambda *a, **k: world["reconciled"].append(a) or True
    )
    monkeypatch.setattr(devmode, "ps_labels", asked("engine"))
    monkeypatch.setattr(stack, "resolve", asked("compose files"))
    monkeypatch.setattr(stack, "_service_profiles", asked("compose files"))
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: world["notified"].append((t, b)))
    return world


def _lapse(world, settles: bool = False) -> None:
    """gcp=user (over llm=record when ``settles``), its TTL backdated, as set from `fy mode`."""
    from foldyard import devmode

    devmode.set_mode({"gcp": "sa", **({"llm": "record"} if settles else {})})
    devmode.set_mode({"gcp": "user"}, ttl=60)
    world["reconciled"].clear()
    _backdate(world["state"], "gcp")


def _lapse_record() -> Any:
    from foldyard import config

    path = config.stack_lapse_file()
    return json.loads(path.read_text()) if path.exists() else None


@pytest.mark.parametrize("settles", [False, True])
def test_an_expiry_never_runs_compose_nor_asks_the_engine_or_the_files(lapse_world, settles):
    # Compose from the tick can outlast the heartbeat (a stale one gets the supervisor restarted)
    # and the box can stall it (a FIFO for a compose file): an expiry writes the mode, stops the
    # token service, and records the lapse — whether or not it also lowers a dependent switch
    # (llm=record without gcp), which used to reconcile from here. Whether the stack has caught
    # up is `fy doctor`'s to ask.
    _lapse(lapse_world, settles)

    mode = supervisor.expire_user_modes()

    assert mode["gcp"] == "off" and mode["llm"] == "off"
    assert lapse_world["reconciled"] == [] and lapse_world["asked"] == []


def test_a_lapse_that_changes_the_stack_is_told_and_recorded(lapse_world):
    from foldyard import config, devmode

    _lapse(lapse_world)

    supervisor.expire_user_modes()

    ((title, body),) = lapse_world["notified"]
    assert config.project() in title and "gcp=user lapsed" in title
    assert devmode.mode_blurb()[("gcp", "user")] in body  # the plugin's own words for the level
    assert devmode.LAPSE_FIX in body and "if the stack is running" in body
    record = _lapse_record()
    assert [(e["switch"], e["level"]) for e in record["lapsed"]] == [("gcp", "user")]


def test_a_cascaded_switch_is_named_with_the_lapse(lapse_world):
    _lapse(lapse_world, settles=True)

    supervisor.expire_user_modes()

    ((title, body),) = lapse_world["notified"]
    assert "gcp=user lapsed" in title and "llm" not in title
    assert "llm=record" in body and "lowered with it" in body


def test_a_lapse_that_shapes_no_stack_is_not_news(lapse_world):
    # github-user is an [[inject]] emergency switch: the proxy injects it, compose never sees it.
    from foldyard import devmode

    devmode.set_mode({"github-user": "on"}, ttl=60)
    _backdate(lapse_world["state"], "github-user")

    mode = supervisor.expire_user_modes()

    assert mode["github-user"] == "off"
    assert lapse_world["notified"] == [] and _lapse_record() is None


def test_a_lapse_in_a_project_without_a_stack_is_not_news(lapse_world, monkeypatch):
    from foldyard import config

    monkeypatch.setattr(config, "has_compose_stack", lambda: False)
    _lapse(lapse_world)

    supervisor.expire_user_modes()

    assert lapse_world["notified"] == [] and _lapse_record() is None


def test_a_supervisor_that_dies_before_the_mode_write_tells_it_next_tick(lapse_world, monkeypatch):
    from foldyard import devmode

    _lapse(lapse_world)
    real = devmode.set_mode

    def dies(*_a, **_k):
        raise KeyboardInterrupt  # killed between the record and the mode write

    monkeypatch.setattr(devmode, "set_mode", dies)
    with pytest.raises(KeyboardInterrupt):
        supervisor.expire_user_modes()
    assert _lapse_record() is not None and lapse_world["notified"] == []
    monkeypatch.setattr(devmode, "set_mode", real)

    supervisor.expire_user_modes()  # the restarted supervisor finds the lapse again

    ((title, _),) = lapse_world["notified"]
    assert "gcp=user lapsed" in title
    assert [e["switch"] for e in _lapse_record()["lapsed"]] == ["gcp"]


def test_a_second_lapse_keeps_the_first_in_the_record_and_tells_only_itself(lapse_world):
    from foldyard import config

    _lapse(lapse_world)
    earlier = {
        "lapsed": [{"switch": "llm", "level": "record", "label": "x", "at": "y"}],
        "since": 1,
    }
    config.stack_lapse_file().parent.mkdir(parents=True, exist_ok=True)
    config.stack_lapse_file().write_text(json.dumps(earlier))

    supervisor.expire_user_modes()

    record = _lapse_record()
    assert [(e["switch"], e["level"]) for e in record["lapsed"]] == [
        ("llm", "record"),
        ("gcp", "user"),
    ]
    assert record["since"] != 1
    ((title, body),) = lapse_world["notified"]
    assert "gcp=user" in title and "llm" not in body  # only the news is pushed


# ── capability probes (consolidation proposal B) ─────────────────────────────────────────


def _probe(check, name="p1", axis="gcp", interval=3600.0):
    from foldyard.plugins import CapabilityProbe

    return CapabilityProbe(switch=axis, name=name, check=check, interval=interval)


def test_probe_results_cache_until_interval(monkeypatch):
    calls: list[int] = []

    def check():
        calls.append(1)
        return True, f"ok {len(calls)}"

    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: [_probe(check)])
    first = supervisor.run_capability_probes("", {"gcp": "sa"})
    second = supervisor.run_capability_probes("", {"gcp": "sa"})
    assert calls == [1]  # the second tick was served from the cache (interval not due)
    assert first == second
    assert first["gcp"]["ok"] is True and first["gcp"]["detail"] == "ok 1"


def test_probe_failure_wins_the_axis_merge(monkeypatch):
    probes = [
        _probe(lambda: (True, "chain A ok"), name="a"),
        _probe(lambda: (False, "chain B lapsed"), name="b"),
    ]
    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: probes)
    result = supervisor.run_capability_probes("", {"gcp": "sa"})
    assert result["gcp"]["ok"] is False and result["gcp"]["detail"] == "chain B lapsed"


def test_probe_crash_reads_as_failing(monkeypatch):
    def boom():
        raise RuntimeError("probe bug")

    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: [_probe(boom)])
    result = supervisor.run_capability_probes("", {"gcp": "sa"})
    assert result["gcp"]["ok"] is False and "probe crashed" in result["gcp"]["detail"]


def test_probe_transitions_are_logged(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(supervisor, "log", lines.append)
    healthy = [True]

    def check():
        return healthy[0], "detail"

    probe = _probe(check, interval=0.0)  # always due — each call re-probes
    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: [probe])
    supervisor.run_capability_probes("", {"gcp": "sa"})
    healthy[0] = False
    supervisor.run_capability_probes("", {"gcp": "sa"})
    healthy[0] = True
    supervisor.run_capability_probes("", {"gcp": "sa"})
    assert any("DEGRADED" in ln for ln in lines) and any("recovered" in ln for ln in lines)


# ── the credential's scope (ADR-0031 decision 3): recorded, and a change said once ─────────


def _scoped_probe(monkeypatch, scopes: list):
    """A github-shaped probe whose every check observes the next scope in ``scopes`` (always due),
    with the supervisor's log + notifications captured. Returns (run, lines, notified)."""
    from foldyard.plugins import CapabilityProbe

    observed: list = [None]

    def check():
        observed[0] = scopes.pop(0)
        return True, "ok"

    probe = CapabilityProbe(
        switch="github",
        name="github-github-app",
        check=check,
        interval=0.0,
        scope=lambda: observed[0],
        scope_identity="App 1, installation 2",
    )
    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: [probe])
    lines: list[str] = []
    notified: list[tuple[str, str]] = []
    monkeypatch.setattr(supervisor, "log", lines.append)
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: notified.append((t, b)))
    return (lambda: supervisor.run_capability_probes("", {"github": "on"})), lines, notified


def _gh_scope(permissions: dict, reach: str = "selected repositories"):
    from foldyard.plugins import CredentialScope

    return CredentialScope("App 1, installation 2", permissions, reach)


def test_the_first_scope_is_a_baseline_logged_and_not_notified(monkeypatch):
    from foldyard import credscope

    run, lines, notified = _scoped_probe(monkeypatch, [_gh_scope({"issues": "write"})])
    run()
    assert notified == []
    (line,) = [ln for ln in lines if "scope" in ln]
    assert "github" in line and "issues:WRITE" in line
    record = credscope.last("github", "App 1, installation 2")
    assert record is not None and record["permissions"] == {"issues": "write"}


def test_a_changed_scope_is_one_log_line_and_one_notification(monkeypatch):
    run, lines, notified = _scoped_probe(
        monkeypatch,
        [
            _gh_scope({"issues": "write"}),
            _gh_scope({"issues": "write", "actions": "read", "contents": "write"}),
            _gh_scope({"issues": "write", "actions": "read", "contents": "write"}),
        ],
    )
    run()
    lines.clear()
    run()  # the App gained two permissions on github.com — no foldyard file changed
    run()  # …and the next probe sees the same: nothing more to say
    (line,) = [ln for ln in lines if "scope" in ln]
    assert line.startswith("⚠ github:")
    assert "added actions:read" in line and "added contents:write" in line
    ((title, body),) = notified
    assert "github" in title and "scope" in title
    assert "added contents:write" in body


def test_an_unread_scope_keeps_the_record_and_says_so_once_per_change(monkeypatch):
    # A failed or unreadable read is "unavailable", never an empty scope: reporting it as one
    # would announce every permission removed, then re-added on the next good read. But keeping
    # the record silently would leave widenings showing an ever-staler reading, with drift
    # detection off, and nothing saying so. So: one line on the way in, one on the way out.
    from foldyard import credscope

    good = _gh_scope({"issues": "write"})
    run, lines, notified = _scoped_probe(monkeypatch, [good, None, None, good, None])
    run()
    record = credscope.last("github", "App 1, installation 2")
    assert record is not None
    checked = record["checked"]
    lines.clear()
    run()
    run()  # still unreadable: already said
    assert [ln for ln in lines if "scope" in ln] == [
        "⚠ github: the probe couldn't read the credential's scope (App 1, installation 2) — "
        f"the scope shown is from {checked} and may be stale"
    ]
    record = credscope.last("github", "App 1, installation 2")
    assert record is not None and record["permissions"] == {"issues": "write"}
    assert record.get("unread")  # …and the reports can say so too
    lines.clear()
    run()
    assert [ln for ln in lines if "scope" in ln] == [
        "✓ github: the credential's scope is readable again (App 1, installation 2)"
    ]
    lines.clear()
    run()  # a fresh lapse is a fresh change
    assert len([ln for ln in lines if "couldn't read" in ln]) == 1
    assert notified == []


def test_an_unread_scope_with_nothing_recorded_says_there_is_none_yet(monkeypatch):
    run, lines, _ = _scoped_probe(monkeypatch, [None, None])
    run()
    run()
    assert [ln for ln in lines if "scope" in ln] == [
        "⚠ github: the probe couldn't read the credential's scope (App 1, installation 2) — "
        "none is recorded yet"
    ]


def test_a_scope_that_cannot_be_recorded_never_breaks_the_tick(monkeypatch):
    from foldyard import credscope

    def boom(*_a):
        raise OSError("read-only state dir")

    run, lines, notified = _scoped_probe(monkeypatch, [_gh_scope({"issues": "write"})])
    monkeypatch.setattr(credscope, "observe", boom)
    result = run()
    assert result["github"]["ok"] is True
    assert any("read-only state dir" in ln for ln in lines) and notified == []


def test_write_capabilities_skips_creating_an_empty_file(tmp_path, monkeypatch):
    caps_file = tmp_path / "capabilities.json"
    monkeypatch.setenv("FOLDYARD_CAPABILITIES_FILE", str(caps_file))
    supervisor.write_capabilities({"": {}})
    assert not caps_file.exists()  # nothing to say, nothing created
    supervisor.write_capabilities({"": {"gcp": {"ok": True, "detail": "ok", "checked": "t"}}})
    assert caps_file.exists()
    supervisor.write_capabilities({"": {}})  # rung back at default → cleared, not lingering
    assert json.loads(caps_file.read_text()) == {"": {}}


# ── the per-daemon lifecycle decision (consolidation proposal D) ─────────────────────────


def _fake_child(alive=True, signature=None, started_at=0.0) -> supervisor.Child:
    # A SimpleNamespace quacking like Child for the pure decision function (typed via cast).
    from typing import cast

    spec = {"cmd": ["proxy"], "env": {}}
    fake = types.SimpleNamespace(
        signature=signature or repr((spec["cmd"], sorted(spec["env"].items()))),
        alive=lambda: alive,
        started_at=started_at,
        proc=types.SimpleNamespace(returncode=1),
    )
    return cast("supervisor.Child", fake)


def test_child_step_decisions():
    import time

    spec = {"cmd": ["proxy"], "env": {}}
    Step = supervisor.ChildStep
    assert supervisor._child_step(None, spec) is Step.SPAWN
    assert supervisor._child_step(_fake_child(alive=True), spec) is Step.KEEP
    assert supervisor._child_step(_fake_child(signature="old"), spec) is Step.RESTART
    assert (
        supervisor._child_step(_fake_child(alive=False, started_at=time.monotonic()), spec)
        is Step.BACKOFF
    )
    assert supervisor._child_step(_fake_child(alive=False, started_at=0.0), spec) is Step.RESPAWN


def test_child_step_signature_change_beats_death():
    # A dead child whose spec ALSO changed must restart with the new spec, not respawn the old
    # one — RESTART ranks above the exited checks.
    spec = {"cmd": ["proxy"], "env": {"NEW": "1"}}
    assert (
        supervisor._child_step(_fake_child(alive=False, signature="old"), spec)
        is supervisor.ChildStep.RESTART
    )


def test_probe_cache_is_keyed_by_rung(monkeypatch):
    # A probe closure bakes in the identity of the rung it was built for — a rung change must
    # re-probe immediately, never serve the previous rung's cached verdict for up to an interval.
    seen_rungs: list[str] = []
    rung = ["sa"]

    def check():
        seen_rungs.append(rung[0])
        return True, f"ok for {rung[0]}"

    monkeypatch.setattr(
        supervisor.devmode, "capability_probes", lambda mode: [_probe(check, interval=3600.0)]
    )
    supervisor.run_capability_probes("", {"gcp": "sa"})
    rung[0] = "user"
    result = supervisor.run_capability_probes("", {"gcp": "user"})
    assert seen_rungs == ["sa", "user"]  # the rung change bypassed the hour-long cache
    assert result["gcp"]["detail"] == "ok for user"


def test_disabled_probe_is_pruned_not_resurrected(monkeypatch):
    # axis on → probed; axis off → result cleared AND cache pruned; axis on again → the check
    # runs fresh instead of resurrecting the old verdict from before the disable.
    calls: list[int] = []

    def check():
        calls.append(1)
        return True, "ok"

    probe = [_probe(check, interval=3600.0)]
    active = {"on": probe, "off": []}
    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: active[mode["gcp"]])
    assert supervisor.run_capability_probes("", {"gcp": "on"})  # probed once
    assert supervisor.run_capability_probes("", {"gcp": "off"}) == {}  # cleared + pruned
    assert supervisor.run_capability_probes("", {"gcp": "on"})  # re-enabled → fresh run
    assert calls == [1, 1]


def test_each_due_probe_restamps_the_heartbeat(monkeypatch):
    # gcp=user registers TWO 20s-timeout probes that are created together and stay
    # interval-synchronized — run back to back inside one tick they can exceed
    # HEARTBEAT_STALE_SECONDS (30s) and get a healthy supervisor bounced MID-PROBE by a
    # concurrent launcher. The fix: a fresh stamp before each due check, so the budget is per
    # probe, not per tick. Cached (not-due) probes must not stamp — the tick already does.
    stamps: list[int] = []
    monkeypatch.setattr(supervisor, "_stamp_heartbeat", lambda: stamps.append(1))
    probes = [
        _probe(lambda: (True, "a ok"), name="a", interval=3600.0),
        _probe(lambda: (True, "b ok"), name="b", interval=3600.0),
    ]
    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: probes)
    supervisor.run_capability_probes("", {"gcp": "user"})
    assert len(stamps) == 2  # one fresh stamp per due probe
    supervisor.run_capability_probes("", {"gcp": "user"})
    assert len(stamps) == 2  # served from cache → no extra stamps


# ── capability edges → notification + heal-restart (consolidation proposal C) ────────────


def _ok(detail="chain ok"):
    return {"ok": True, "detail": detail, "checked": "t"}


def _bad(detail="PAM lapsed — just gcp-elevate"):
    return {"ok": False, "detail": detail, "checked": "t"}


def test_capability_edges_fire_on_flips_only():
    prev = {"": {"gcp": _ok()}}
    assert supervisor.capability_edges(prev, {"": {"gcp": _ok()}}) == []  # stable → quiet
    down = supervisor.capability_edges(prev, {"": {"gcp": _bad()}})
    assert down == [("", "gcp", False, "PAM lapsed — just gcp-elevate")]
    up = supervisor.capability_edges({"": {"gcp": _bad()}}, {"": {"gcp": _ok()}})
    assert up == [("", "gcp", True, "chain ok")]


def test_capability_edges_first_observation_only_fires_when_failing():
    # Booting into an active lapse must still notify; booting into health is just normal.
    assert supervisor.capability_edges({}, {"": {"gcp": _ok()}}) == []
    assert supervisor.capability_edges({}, {"": {"gcp": _bad("down")}}) == [
        ("", "gcp", False, "down")
    ]
    # …and a deactivated axis (rung back at default) is not an edge — deactivation isn't a heal.
    assert supervisor.capability_edges({"": {"gcp": _bad()}}, {"": {}}) == []


def test_capability_edges_are_per_worktree():
    prev = {"": {"gcp": _bad()}, "feat": {"gcp": _ok()}}
    cur = {"": {"gcp": _ok("main healed")}, "feat": {"gcp": _ok()}}
    assert supervisor.capability_edges(prev, cur) == [("", "gcp", True, "main healed")]


def test_heal_edge_spanning_a_supervisor_restart_still_fires(monkeypatch, tmp_path):
    # The baseline seeds from capabilities.json, NOT just supervisor memory: axis lapses,
    # supervisor restarts (fresh process → empty _probe_state), THEN the operator re-elevates —
    # the heal edge must still fire, or the resnapshot never happens exactly when it matters.
    caps_file = tmp_path / "capabilities.json"
    monkeypatch.setenv("FOLDYARD_CAPABILITIES_FILE", str(caps_file))
    caps_file.write_text(json.dumps({"": {"gcp": _bad()}}))
    edges = supervisor._advance_capability_baseline({"": {"gcp": _ok("healed")}})
    assert edges == [("", "gcp", True, "healed")]
    # The baseline advanced: the same map again is stable → no repeat edge each tick.
    assert supervisor._advance_capability_baseline({"": {"gcp": _ok("healed")}}) == []


class _SyncThread:
    """threading.Thread stand-in that runs the target synchronously on start() — keeps the
    resnapshot tests deterministic (no real worker thread racing the assertions)."""

    def __init__(self, target=None, args=(), **_kw):
        self._target, self._args = target, args

    def start(self):
        if self._target:
            self._target(*self._args)


def _wire_react(monkeypatch, resnapshot: dict):
    """Wire _react_to_capability_edges's world: a real bound-able config carrying ``resnapshot``,
    captured notifications + restarts, and a synchronous Thread. Returns (notified, restarts)."""
    from conftest import FULL_TOML, make_config
    from foldyard import stack

    cfg = make_config({**FULL_TOML, "resnapshot_on_capability": resnapshot})
    monkeypatch.setattr(supervisor.devmode, "worktree_config", lambda wt: cfg)
    notified: list[tuple[str, str]] = []
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: notified.append((t, b)))
    restarts: list[tuple[tuple[str, ...], str]] = []

    def _restart(services, *, worktree="", timeout=180.0):
        restarts.append((tuple(services), worktree))
        return True, ""

    monkeypatch.setattr(stack, "recreate_services", _restart)
    monkeypatch.setattr(supervisor.threading, "Thread", _SyncThread)
    monkeypatch.setattr(supervisor, "log", lambda _m: None)
    return notified, restarts


def test_heal_edge_notifies_and_restarts_configured_services(monkeypatch):
    notified, restarts = _wire_react(monkeypatch, {"gcp": ["queue-worker", "graph-api"]})
    supervisor._react_to_capability_edges([("", "gcp", True, "chain ok")])
    assert restarts == [(("queue-worker", "graph-api"), "")]
    assert len(notified) == 1
    title, body = notified[0]
    assert "recovered" in title and "queue-worker, graph-api" in body
    assert not supervisor._resnapshot_inflight  # worker cleared its key (sync thread)


def test_lapse_edge_notifies_with_the_fix_and_restarts_nothing(monkeypatch):
    notified, restarts = _wire_react(monkeypatch, {"gcp": ["queue-worker"]})
    supervisor._react_to_capability_edges([("", "gcp", False, "PAM lapsed — just gcp-elevate")])
    assert restarts == []  # a lapse only notifies; the restart waits for the heal
    assert len(notified) == 1
    title, body = notified[0]
    assert "DEGRADED" in title and "just gcp-elevate" in body


def test_heal_without_resnapshot_config_only_notifies(monkeypatch):
    notified, restarts = _wire_react(monkeypatch, {})
    supervisor._react_to_capability_edges([("", "gcp", True, "chain ok")])
    assert restarts == [] and len(notified) == 1 and "recovered" in notified[0][0]


def test_heal_edge_skips_a_restart_already_in_flight(monkeypatch):
    # A flapping probe (heal, lapse, heal within one compose restart) must not stack a second
    # restart onto the running one — the in-flight key gates it; the notification still goes out.
    notified, restarts = _wire_react(monkeypatch, {"gcp": ["queue-worker"]})
    supervisor._resnapshot_inflight.add(("", "gcp"))
    supervisor._react_to_capability_edges([("", "gcp", True, "chain ok")])
    assert restarts == []
    assert len(notified) == 1 and "restarting" not in notified[0][1]


def test_resnapshot_worker_targets_the_edges_worktree(monkeypatch):
    notified, restarts = _wire_react(monkeypatch, {"gcp": ["queue-worker"]})
    supervisor._react_to_capability_edges([("feat", "gcp", True, "chain ok")])
    assert restarts == [(("queue-worker",), "feat")]
    assert "worktree feat" in notified[0][0]


def test_reconcile_once_notifies_lapse_then_heals_with_a_restart(monkeypatch, tmp_path):
    # The full loop, end to end: a probe failing on one tick posts the DEGRADED notification;
    # flipping healthy on a later tick posts the recovery AND restarts the configured services.
    # This is the running-stack story: `just gcp-elevate` is the only human step.
    from conftest import FULL_TOML, make_config
    from foldyard import config as config_mod
    from foldyard import stack

    cfg = make_config(FULL_TOML)
    monkeypatch.delenv("WORKTREE", raising=False)
    monkeypatch.setattr(supervisor, "_stamp_heartbeat", lambda: None)
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [""])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", lambda wt: cfg)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {"gcp": "sa"})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "env_defaults", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "read", lambda: _NO_POSTURE)
    monkeypatch.setattr(supervisor.devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "write_mirror", lambda *a, **k: None)
    monkeypatch.setattr(supervisor, "log", lambda _m: None)
    monkeypatch.setattr(supervisor.threading, "Thread", _SyncThread)
    monkeypatch.setattr(
        config_mod, "resnapshot_on_capability", lambda: {"gcp": ["queue-worker", "graph-api"]}
    )
    notified: list[tuple[str, str]] = []
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: notified.append((t, b)))
    restarts: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        stack,
        "recreate_services",
        lambda services, *, worktree="", timeout=180.0: (
            restarts.append(tuple(services)),
            (True, ""),
        )[1],
    )

    healthy = [False]
    probe = _probe(lambda: (healthy[0], "PAM lapsed — just gcp-elevate"), interval=0.0)
    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: [probe])

    supervisor.reconcile_once({}, {})  # tick 1: booted into the lapse → DEGRADED notification
    assert len(notified) == 1 and "gcp DEGRADED" in notified[0][0]
    assert "just gcp-elevate" in notified[0][1]  # the fix rides in the notification body
    assert restarts == []

    supervisor.reconcile_once({}, {})  # tick 2: still lapsed — a steady state must stay quiet
    assert len(notified) == 1

    healthy[0] = True  # `just gcp-elevate` ran; the chain heals
    supervisor.reconcile_once({}, {})  # tick 3: heal edge → notification + resnapshot
    assert len(notified) == 2 and "gcp recovered" in notified[1][0]
    assert restarts == [("queue-worker", "graph-api")]


def test_notify_prefers_terminal_notifier_when_installed(monkeypatch):
    # macOS silently drops `osascript display notification` (exit 0!) when the calling terminal
    # app lacks notification permission — and most terminals never appear in the settings pane
    # until one delivery succeeds. terminal-notifier registers as its own Notification Center
    # app (permission prompt on first use), so it wins whenever it's on PATH.
    from conftest import FULL_TOML, make_config
    from foldyard import config as config_mod

    runs: list[list[str]] = []
    monkeypatch.setattr(
        supervisor,
        "which",
        lambda x: f"/opt/homebrew/bin/{x}",  # both tools installed
    )
    monkeypatch.setattr(
        supervisor.subprocess, "run", lambda cmd, **kw: runs.append(cmd) or types.SimpleNamespace()
    )
    with config_mod.using(make_config(FULL_TOML)):
        supervisor._notify("fy: gcp DEGRADED", "PAM lapsed — just gcp-elevate")
    assert runs == [
        [
            "terminal-notifier",
            "-title",
            "fy: gcp DEGRADED",
            "-message",
            "PAM lapsed — just gcp-elevate",
        ]
    ]


def test_notify_falls_back_to_osascript_with_escaped_strings(monkeypatch):
    from conftest import FULL_TOML, make_config
    from foldyard import config as config_mod

    runs: list[list[str]] = []
    monkeypatch.setattr(
        supervisor, "which", lambda x: "/usr/bin/osascript" if x == "osascript" else None
    )
    monkeypatch.setattr(
        supervisor.subprocess, "run", lambda cmd, **kw: runs.append(cmd) or types.SimpleNamespace()
    )
    with config_mod.using(make_config(FULL_TOML)):
        supervisor._notify("fy: gcp DEGRADED", 'error "impersonation" failed')
    assert len(runs) == 1 and runs[0][0] == "osascript"
    script = runs[0][2]
    assert 'display notification "error \\"impersonation\\" failed"' in script
    assert 'with title "fy: gcp DEGRADED"' in script


def test_notify_respects_the_config_opt_out_and_missing_osascript(monkeypatch):
    from conftest import FULL_TOML, make_config
    from foldyard import config as config_mod

    runs: list[list[str]] = []
    monkeypatch.setattr(
        supervisor.subprocess, "run", lambda cmd, **kw: runs.append(cmd) or types.SimpleNamespace()
    )
    # [host] notifications = false → no osascript, even when it's installed.
    monkeypatch.setattr(supervisor, "which", lambda _x: "/usr/bin/osascript")
    with config_mod.using(make_config({**FULL_TOML, "host": {"notifications": False}})):
        supervisor._notify("t", "b")
    assert runs == []
    # Neither notifier tool on PATH (Linux CI) → silently a no-op.
    monkeypatch.setattr(supervisor, "which", lambda _x: None)
    with config_mod.using(make_config(FULL_TOML)):
        supervisor._notify("t", "b")
    assert runs == []


# ── warm-up: no verdict about a daemon that can't answer yet ─────────────────────────────
# The tick probes BEFORE it spawns, so the tick that activates a rung (or the first tick of a
# restarted supervisor) probed a port nothing had bound yet: a failure cached for the probe's
# whole interval, published beside a `● up` daemon row, plus a spurious DEGRADED→recovered
# notification pair on every launch.


def test_a_warming_axis_is_not_probed_and_makes_no_claim(monkeypatch):
    calls: list[int] = []

    def check():
        calls.append(1)
        return False, "port not answering"

    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: [_probe(check)])
    assert supervisor.run_capability_probes("", {"gcp": "sa"}, warming={"gcp"}) == {}
    assert calls == []


def test_warm_up_drops_a_verdict_from_before_the_launch(monkeypatch):
    healthy = [False]
    probe = _probe(lambda: (healthy[0], "detail"), interval=3600.0)
    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: [probe])
    first = supervisor.run_capability_probes("", {"gcp": "sa"})
    assert first["gcp"]["ok"] is False  # probed before the daemon existed
    assert supervisor.run_capability_probes("", {"gcp": "sa"}, warming={"gcp"}) == {}
    healthy[0] = True
    # After the warm-up the axis is probed FRESH — the hour-long cache from before the launch
    # must not serve the pre-launch failure.
    assert supervisor.run_capability_probes("", {"gcp": "sa"})["gcp"]["ok"] is True


def test_warming_axes_follow_the_daemon_lifecycle(monkeypatch):
    class _Child:
        def __init__(self, started_at, alive=True):
            self.started_at = started_at
            self._alive = alive

        def alive(self):
            return self._alive

    now = 1000.0
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: now)
    axis_daemon = {"gcp": "gcp-minter", "github": "proxy", "claude": "proxy", "auth0": None}
    desired = {"gcp-minter", "proxy"}
    children: dict[str, Any] = {
        "gcp-minter": _Child(now - 1.0),  # just launched — still binding
        "proxy": _Child(now - supervisor.DAEMON_WARMUP_SECONDS - 1.0),  # warm
    }
    assert supervisor._warming_axes(axis_daemon, desired, children) == {"gcp"}
    children["proxy"] = _Child(now - 1.0, alive=False)  # died right after launch: probe it
    assert supervisor._warming_axes(axis_daemon, desired, children) == {"gcp"}
    del children["gcp-minter"]  # desired but not spawned yet — this tick spawns it
    assert supervisor._warming_axes(axis_daemon, desired, children) == {"gcp"}
    # Not desired under this mode ⇒ nothing to wait for; the axis is probed as usual.
    assert supervisor._warming_axes(axis_daemon, set(), children) == set()


def test_a_gated_daemon_is_probed_not_treated_as_warming(monkeypatch):
    # "No child" is ambiguous: about to spawn this tick, OR held back by a spawn gate (missing
    # host.env, a foreign listener on its port, exec failure). A gated daemon is never going to
    # bind, so waiting for it would silence its axis forever — and the gcp port probe exists
    # precisely to name a foreign listener shadowing the port (the VS Code forwarder incident):
    # with the forwarder there FIRST, the gate blocks and only the probe can say why `● up` lies.
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: 1000.0)
    axis_daemon: dict[str, str | None] = {"gcp": "gcp-minter"}
    assert supervisor._warming_axes(axis_daemon, {"gcp-minter"}, {}) == {"gcp"}
    blocked = {"gcp-minter"}  # the gate refused it last tick
    assert supervisor._warming_axes(axis_daemon, {"gcp-minter"}, {}, blocked) == set()


def test_a_successful_spawn_clears_the_daemons_nag(monkeypatch):
    # `nagged` must mean "currently gated", not "was gated once": a stale entry would make a
    # daemon that has since launched read as gated on its next respawn tick (one false verdict).
    spawned: list[str] = []

    class _FakeChild:
        def __init__(self, name, spec):
            spawned.append(name)

    monkeypatch.setattr(supervisor, "Child", _FakeChild)
    monkeypatch.setattr(supervisor.devmode, "probe", lambda port, host=None: False)
    children: dict = {}
    nagged = {"gcp-minter": 1.0}  # gated on an earlier tick (env was missing)
    spec = {"requires": [], "port": 8188, "cmd": ["x"], "env": {}, "label": "minter"}
    supervisor._spawn_child("gcp-minter", spec, children, nagged)
    assert spawned == ["gcp-minter"] and "gcp-minter" not in nagged


# ── blocked daemons: the spawn gate's reason reaches the surfaces ────────────────────────
# A gate's reason used to live only in the supervisor log's 30s nag; every surface computed
# daemon status by probing the port itself, so `fy mode` said "○ DOWN — run fy host" while
# `fy host` was running fine, and a foreign listener on the port read as "● up".


def _gate_world(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor.config, "state_dir", lambda: tmp_path)
    monkeypatch.delenv("FOLDYARD_BLOCKED_DAEMONS_FILE", raising=False)
    monkeypatch.setattr(supervisor, "log", lambda _m: None)
    monkeypatch.setattr(supervisor.devmode, "probe", lambda port, host=None: False)
    spawned: list[str] = []

    class _FakeChild:
        def __init__(self, name, spec):
            self.name, self.spec = name, spec
            self.signature = repr((spec["cmd"], sorted(spec["env"].items())))
            self.started_at = 0.0
            spawned.append(name)

        def alive(self):
            return True

        def stop(self):
            pass

    monkeypatch.setattr(supervisor, "Child", _FakeChild)
    return spawned


def _spec(**over):
    spec = {"requires": [], "port": 8188, "cmd": ["x"], "env": {}, "label": "GCP SA-token minter"}
    spec.update(over)
    return spec


def test_spawn_child_returns_each_gates_reason(monkeypatch, tmp_path):
    _gate_world(monkeypatch, tmp_path)
    monkeypatch.delenv("GCP_KEY", raising=False)
    nagged: dict[str, float] = {}
    why = supervisor._spawn_child("m", _spec(requires=["GCP_KEY"]), {}, nagged)
    assert why and "GCP_KEY" in why and "host.env" in why
    monkeypatch.setattr(supervisor.devmode, "probe", lambda port, host=None: True)
    monkeypatch.setattr(supervisor, "reap_orphan_listener", lambda name, port, spec, **_: False)
    why = supervisor._spawn_child("m", _spec(), {}, nagged)
    assert why and "another process is listening" in why and "8188" in why
    monkeypatch.setattr(supervisor.devmode, "probe", lambda port, host=None: False)

    def boom(name, spec):
        raise OSError("no such file: mitmdump")

    monkeypatch.setattr(supervisor, "Child", boom)
    why = supervisor._spawn_child("m", _spec(), {}, nagged)
    assert why and "mitmdump" in why
    monkeypatch.setattr(supervisor, "Child", lambda name, spec: types.SimpleNamespace(name=name))
    assert supervisor._spawn_child("m", _spec(), {}, nagged) is None


def _tick_with(monkeypatch, tmp_path, desired: dict, children: dict, nagged: dict):
    monkeypatch.setattr(supervisor, "_stamp_heartbeat", lambda: None)
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", _fake_cfg)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {"gcp": "sa"})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", lambda mode: desired)
    monkeypatch.setattr(supervisor.devmode, "env_defaults", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "capability_probes", lambda mode: [])
    monkeypatch.setattr(supervisor.transcripts, "sweep", lambda *a, **k: None)
    supervisor.reconcile_once(children, nagged)


def test_tick_publishes_blocked_daemons_with_the_reason_and_clears_on_launch(monkeypatch, tmp_path):
    spawned = _gate_world(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_blocked", {})
    notified: list[tuple[str, str]] = []
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: notified.append((t, b)))
    monkeypatch.delenv("GCP_KEY", raising=False)
    desired = {"gcp-minter": _spec(requires=["GCP_KEY"])}
    children: dict = {}
    nagged: dict = {}

    _tick_with(monkeypatch, tmp_path, desired, children, nagged)
    published = json.loads((tmp_path / "blocked-daemons.json").read_text())
    assert "GCP_KEY" in published["gcp-minter"]["reason"] and published["gcp-minter"]["since"]
    assert spawned == []
    assert len(notified) == 1  # one push, titled by the daemon's label, the gate's fix as body
    assert "GCP SA-token minter" in notified[0][0] and "GCP_KEY" in notified[0][1]

    _tick_with(monkeypatch, tmp_path, desired, children, nagged)  # still blocked: quiet
    assert len(notified) == 1
    since = json.loads((tmp_path / "blocked-daemons.json").read_text())["gcp-minter"]["since"]
    assert since == published["gcp-minter"]["since"]  # `since` is the first blocked tick

    monkeypatch.setenv("GCP_KEY", "x")  # host.env filled in → launches → no longer blocked
    _tick_with(monkeypatch, tmp_path, desired, children, nagged)
    assert spawned == ["gcp-minter"]
    assert json.loads((tmp_path / "blocked-daemons.json").read_text()) == {}


def _two_on_one_port(monkeypatch, tmp_path):
    """Two worktrees' proxies wanting one port, and a reaper that records instead of killing."""
    spawned = _gate_world(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_blocked", {})
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: None)
    reaped: list[str] = []
    monkeypatch.setattr(
        supervisor, "reap_orphan_listener", lambda name, *a, **k: reaped.append(name) or True
    )
    desired = {f"egress-proxy@{wt}": _spec(port=8136, label="proxy") for wt in ("b", "a")}
    return spawned, reaped, desired


def test_two_daemons_wanting_one_port_run_one_and_block_the_other(monkeypatch, tmp_path):
    # Tangible, 2026-10-26: two worktrees' offsets collided, so their proxies wanted one port, and
    # each respawn reaped the other as an "orphan" — they took turns killing each other, and a box
    # could reach its sibling's proxy. One runs; the other is blocked, naming the one that has it.
    spawned, reaped, desired = _two_on_one_port(monkeypatch, tmp_path)
    children: dict = {}
    _tick_with(monkeypatch, tmp_path, desired, children, {})
    assert spawned == ["egress-proxy@a"] and reaped == []
    why = json.loads((tmp_path / "blocked-daemons.json").read_text())["egress-proxy@b"]["reason"]
    assert ":8136" in why and "egress-proxy@a" in why

    _tick_with(monkeypatch, tmp_path, desired, children, {})  # steady: still one, still no reaping
    assert spawned == ["egress-proxy@a"] and reaped == []


def test_the_daemon_already_serving_a_shared_port_keeps_it(monkeypatch, tmp_path):
    # First come keeps it: the running one is never stopped for a newcomer, whatever its name.
    spawned, reaped, desired = _two_on_one_port(monkeypatch, tmp_path)
    children: dict = {}
    _tick_with(monkeypatch, tmp_path, {"egress-proxy@b": desired["egress-proxy@b"]}, children, {})
    assert spawned == ["egress-proxy@b"]
    _tick_with(monkeypatch, tmp_path, desired, children, {})
    assert spawned == ["egress-proxy@b"] and reaped == [] and "egress-proxy@b" in children
    why = json.loads((tmp_path / "blocked-daemons.json").read_text())["egress-proxy@a"]["reason"]
    assert "egress-proxy@b" in why


def test_a_daemon_moving_onto_a_served_port_never_takes_it(monkeypatch, tmp_path):
    # Alive is not the same as serving THIS port: @a still runs on its old port when a pin moves
    # it onto @b's, and winning on its name would stop the proxy @b's box is using.
    spawned, reaped, _ = _two_on_one_port(monkeypatch, tmp_path)
    children: dict = {}
    before = {
        "egress-proxy@a": _spec(port=8100, cmd=["x", "8100"], label="proxy"),
        "egress-proxy@b": _spec(port=8136, cmd=["x", "8136"], label="proxy"),
    }
    _tick_with(monkeypatch, tmp_path, before, children, {})
    assert sorted(spawned) == ["egress-proxy@a", "egress-proxy@b"]
    after = {**before, "egress-proxy@a": _spec(port=8136, cmd=["x", "8136"], label="proxy")}
    _tick_with(monkeypatch, tmp_path, after, children, {})
    assert "egress-proxy@b" in children and "egress-proxy@a" not in children and reaped == []
    why = json.loads((tmp_path / "blocked-daemons.json").read_text())["egress-proxy@a"]["reason"]
    assert "egress-proxy@b" in why


def test_blocked_file_is_not_created_while_nothing_is_blocked(monkeypatch, tmp_path):
    _gate_world(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_blocked", {})
    _tick_with(monkeypatch, tmp_path, {"gcp-minter": _spec()}, {}, {})
    assert not (tmp_path / "blocked-daemons.json").exists()


# ── readiness: a launch waits for the jobs it needs, and refuses loudly when one can't run ─────
# `fy box up` once started a fresh supervisor and baked its [box].packages layer in the same
# second; apt reached the proxy port before mitmdump had bound it ("connection refused"), and the
# build gate saw no refusal to explain. Each tick now publishes every job's state, and the launch
# paths wait on it (`await_ready`).


def test_daemon_job_states():
    spec = {"port": 8188}
    assert supervisor._daemon_job(spec, None, "needs GCP_KEY", probe=lambda _p: True) == (
        "blocked",
        "needs GCP_KEY",
    )
    assert supervisor._daemon_job(spec, None, None, probe=lambda _p: False)[0] == "starting"
    alive = _fake_child(alive=True)
    assert supervisor._daemon_job(spec, alive, None, probe=lambda _p: False)[0] == "starting"
    assert supervisor._daemon_job(spec, alive, None, probe=lambda _p: True) == ("up", "")
    assert supervisor._daemon_job({"port": None}, alive, None, probe=lambda _p: False)[0] == "up"
    state, detail = supervisor._daemon_job(
        spec, _fake_child(alive=False), None, probe=lambda _p: True
    )
    assert state == "failing" and "rc 1" in detail and "fy host logs" in detail


# ── liveness: a proxy that stops answering is logged, not just re-marked in the record ─────────
# 2026-10-22: a box's apt timed out connecting to the proxy for ~6 minutes under four parallel
# image builds, and nothing on the host recorded it — the proxy never exited, and the readiness
# probe is a bare TCP connect, which the kernel completes for a listener whose loop is stalled.


class _Server:
    """A loopback listener that answers each connection with ``reply`` — or, with ``reply=None``,
    accepts nothing at all, as a proxy whose event loop has stalled (the kernel still completes
    the handshake into the backlog)."""

    def __init__(self, reply: bytes | None):
        import socket
        import threading

        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.requests: list[bytes] = []
        if reply is not None:
            threading.Thread(target=self._serve, args=(reply,), daemon=True).start()

    def _serve(self, reply: bytes) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                self.requests.append(conn.recv(4096))
                conn.sendall(reply)

    def close(self) -> None:
        self.sock.close()


def test_answers_asks_the_daemon_for_the_url_and_wants_a_2xx():
    server = _Server(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
    try:
        assert supervisor.answers(server.port, "http://foldyard-liveness.invalid/") is True
        head = server.requests[0].decode()
        assert head.startswith("GET http://foldyard-liveness.invalid/ HTTP/1.1\r\n")
        assert "\r\nHost: foldyard-liveness.invalid\r\n" in head
    finally:
        server.close()
    refused = _Server(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
    try:
        assert supervisor.answers(refused.port, "http://foldyard-liveness.invalid/") is False
    finally:
        refused.close()


def test_a_stalled_listener_passes_the_connect_probe_but_not_answers():
    stalled = _Server(None)
    try:
        assert supervisor.devmode.probe(stalled.port) is True  # what readiness has relied on
        assert supervisor.answers(stalled.port, "http://x.invalid/", timeout=0.3) is False
    finally:
        stalled.close()


def _running(started_at: float, pid: int = 1) -> supervisor.Child:
    from typing import cast

    fake = types.SimpleNamespace(
        alive=lambda: True, started_at=started_at, proc=types.SimpleNamespace(pid=pid)
    )
    return cast("supervisor.Child", fake)


def _liveness_world(monkeypatch, replies: list[bool]):
    logged: list[str] = []
    monkeypatch.setattr(supervisor, "log", logged.append)
    monkeypatch.setattr(supervisor, "_stalls", {})
    clock = iter(range(1000, 2000, 2))  # a tick every 2 s
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: next(clock))
    answered = iter(replies)
    asked: list[tuple[int, str]] = []

    def answers(port, url):
        asked.append((port, url))
        return next(answered)

    child = _running(started_at=0.0, pid=4242)
    desired = {"egress-proxy": _spec(port=41000, liveness="http://foldyard-liveness.invalid/")}

    # The proxy's CPU time at each sample: 1.5 s of it over the 2 s between the first miss and the
    # second — 75% over the stall, whatever its lifetime average.
    cpu_times = iter([10.0, 11.5, 12.0, 12.1, 12.2])

    def tick() -> None:
        supervisor.check_liveness(
            desired, {"egress-proxy": child}, ask=answers, cpu_seconds=lambda pid: next(cpu_times)
        )

    return tick, logged, asked


def test_one_missed_answer_is_not_a_stall(monkeypatch):
    tick, logged, asked = _liveness_world(monkeypatch, [True, False, True])
    for _ in range(3):
        tick()
    assert asked == [(41000, "http://foldyard-liveness.invalid/")] * 3
    assert logged == []


def test_a_stall_is_logged_once_with_the_cpu_and_its_end_with_how_long(monkeypatch):
    tick, logged, _asked = _liveness_world(monkeypatch, [False, False, False, False, True])
    for _ in range(5):
        tick()
    assert len(logged) == 2
    stall, recovery = logged
    assert "egress-proxy" in stall and "stopped answering" in stall and ":41000" in stall
    assert "(pid 4242, 75% CPU since the first miss)" in stall  # pegged, or idle?
    assert "answering again" in recovery and "after 8s" in recovery  # first miss → the answer


def test_cpu_seconds_reads_proc_where_it_exists(tmp_path):
    # Linux: utime + stime, fields 14 and 15 of /proc/<pid>/stat, in clock ticks — counted after
    # the ")" that ends the command name, which may itself hold spaces and parentheses.
    (tmp_path / "42").mkdir()
    tick = supervisor.os.sysconf("SC_CLK_TCK")
    fields = ["S", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", str(3 * tick), str(tick)]
    (tmp_path / "42" / "stat").write_text(f"42 (mitm dump (x)) {' '.join(fields)} 0 0\n")
    assert supervisor._cpu_seconds(42, proc=tmp_path) == 4.0


def test_cpu_seconds_parses_ps_time_elsewhere():
    # macOS has no /proc: `ps -o time=` gives cumulative CPU time, as [[dd-]hh:]mm:ss[.ss].
    parse = supervisor._ps_time
    assert parse("0:12.34") == 12.34
    assert parse("00:01:05") == 65.0
    assert parse("1-02:03:04") == 93784.0
    assert parse("garbage") is None


def test_liveness_probes_its_daemons_at_once(monkeypatch):
    # Under load several worktrees' proxies can stall together; asked one after another, each
    # holds the tick for its whole timeout. Two asks that must overlap to get past a barrier.
    import threading

    _tick, _logged, _asked = _liveness_world(monkeypatch, [])
    both = threading.Barrier(2, timeout=5)

    def ask(port, url):
        both.wait()
        return True

    young = {"a": _running(started_at=0.0), "b": _running(started_at=0.0)}
    spec = _spec(port=41000, liveness="http://x.invalid/")
    supervisor.check_liveness({"a": spec, "b": {**spec, "port": 41001}}, young, ask=ask)
    assert not both.broken


def test_a_restarted_daemon_starts_a_fresh_stall_record(monkeypatch):
    # A restart (config changed) keeps the name; the old process's misses must not carry into the
    # new one's record, or its first answer would report a stall that spanned the restart.
    _tick, logged, _asked = _liveness_world(monkeypatch, [])
    replies = iter([False, False, True])
    spec = {"egress-proxy": _spec(port=41000, liveness="http://x.invalid/")}
    old, new = _running(started_at=0.0, pid=1), _running(started_at=0.0, pid=2)
    for child in (old, old, new):
        supervisor.check_liveness(
            spec, {"egress-proxy": child}, ask=lambda p, u: next(replies), cpu_seconds=lambda p: 0
        )
    assert len(logged) == 1 and "stopped answering" in logged[0]  # no "answering again after …"


def test_liveness_leaves_a_warming_or_undeclared_daemon_alone(monkeypatch):
    _tick, logged, _asked = _liveness_world(monkeypatch, [])
    supervisor.check_liveness(
        {"egress-proxy": _spec(port=41000, liveness="http://x.invalid/"), "gcp-minter": _spec()},
        {"egress-proxy": _running(started_at=999.0), "gcp-minter": _running(started_at=0.0)},
        ask=lambda port, url: pytest.fail("probed a daemon it must leave alone"),
    )
    assert logged == []


def test_the_tick_checks_liveness_over_its_daemons(monkeypatch, tmp_path):
    _gate_world(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_blocked", {})
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: None)
    seen: list[set[str]] = []
    monkeypatch.setattr(
        supervisor, "check_liveness", lambda desired, children: seen.append(set(children))
    )
    _tick_with(monkeypatch, tmp_path, {"egress-proxy": _spec(port=41000)}, {}, {})
    assert seen == [{"egress-proxy"}]


def test_tick_publishes_readiness_per_job_with_its_worktree(monkeypatch, tmp_path):
    _gate_world(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_blocked", {})
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: None)
    monkeypatch.delenv("GCP_KEY", raising=False)
    desired = {
        "egress-proxy": _spec(label="egress proxy", port=41000),
        "gcp-minter": _spec(requires=["GCP_KEY"]),
    }
    _tick_with(monkeypatch, tmp_path, desired, {}, {})

    record = json.loads(supervisor.config.supervisor_ready_file().read_text())
    assert record["pid"] == os.getpid() and record["worktrees"] == [""] and record["at"]
    proxy, minter = record["jobs"]["egress-proxy"], record["jobs"]["gcp-minter"]
    assert (proxy["state"], proxy["worktree"], proxy["label"]) == ("starting", "", "egress proxy")
    assert minter["state"] == "blocked" and "GCP_KEY" in minter["detail"]


def _record(pid=4242, worktrees=("",), jobs=None, age=0.0):
    at = supervisor.devmode.now() - timedelta(seconds=age)
    return {
        "pid": pid,
        "at": supervisor.devmode._iso(at),
        "worktrees": list(worktrees),
        "jobs": jobs or {},
    }


def _job(state, wt="", label="egress proxy", detail=""):
    return {"state": state, "worktree": wt, "label": label, "detail": detail}


def test_readiness_waits_for_the_current_holders_first_tick():
    assert supervisor.readiness(None, 4242, {""})[0] == "wait"  # nothing published yet
    assert supervisor.readiness(_record(), None, {""})[0] == "wait"  # nobody holds the lock
    # The record of the supervisor this launch just replaced says nothing about its successor.
    assert supervisor.readiness(_record(pid=1111), 4242, {""})[0] == "wait"
    verdict, lines = supervisor.readiness(_record(age=60), 4242, {""})
    assert verdict == "wait" and "60s" in lines[0]  # a wedged holder: not ticking


def test_readiness_waits_until_the_launching_worktree_is_served():
    verdict, lines = supervisor.readiness(_record(worktrees=[""]), 4242, {"", "feat"})
    assert verdict == "wait" and "feat" in lines[0]


def test_readiness_waits_for_a_starting_job_and_names_it():
    jobs = {"egress-proxy": _job("starting", detail="not answering on :41000 yet")}
    verdict, lines = supervisor.readiness(_record(jobs=jobs), 4242, {""})
    assert verdict == "wait" and "egress proxy" in lines[0] and ":41000" in lines[0]


def test_readiness_fails_on_a_blocked_or_failing_job_with_its_reason():
    jobs = {
        "egress-proxy": _job("failing", detail="exited (rc 1)"),
        "gcp-minter": _job("blocked", label="GCP minter", detail="needs GCP_KEY"),
        "other": _job("starting", label="still coming"),
    }
    verdict, lines = supervisor.readiness(_record(jobs=jobs), 4242, {""})
    assert verdict == "fail"
    text = "\n".join(lines)
    assert "GCP minter" in text and "needs GCP_KEY" in text and "exited (rc 1)" in text
    assert "still coming" not in text  # the verdict names what's broken, not what's pending


def test_readiness_names_whose_job_stops_a_worktree_launch():
    # A worktree's launch also needs main (every build goes through main's proxy), so a job of
    # main's can stop it — the line must say it's main's, or the fix reads as the worktree's.
    jobs = {"gcp-minter": _job("blocked", label="GCP minter", detail="needs GCP_KEY")}
    verdict, lines = supervisor.readiness(
        _record(worktrees=["", "feat"], jobs=jobs), 4242, {"", "feat"}
    )
    assert verdict == "fail" and lines == ["GCP minter (main): BLOCKED — needs GCP_KEY"]


def test_readiness_ignores_jobs_of_a_worktree_this_launch_does_not_need():
    jobs = {
        "egress-proxy": _job("up"),
        "egress-proxy@other": _job("blocked", wt="other", detail="can't bind :41010"),
    }
    record = _record(worktrees=["", "other"], jobs=jobs)
    assert supervisor.readiness(record, 4242, {""}) == ("ready", [])


def _ready_world(monkeypatch, records, *, holder=4242):
    """await_ready over a scripted sequence of published records (the last one repeats)."""
    feed = list(records)
    monkeypatch.setattr(supervisor.devmode, "in_box", lambda: False)
    monkeypatch.setattr(supervisor, "which", lambda _x: "/usr/bin/podman")
    monkeypatch.setattr(supervisor.config, "active_worktree", lambda: "")
    monkeypatch.setattr(supervisor, "_supervisor_running", lambda: holder is not None)
    monkeypatch.setattr(supervisor, "_holder_info", lambda: (holder, "fp"))
    monkeypatch.setattr(
        supervisor, "_read_ready", lambda: feed.pop(0) if len(feed) > 1 else feed[0]
    )
    monkeypatch.setattr(supervisor.time, "sleep", lambda _s: None)


def test_await_ready_returns_once_every_needed_job_is_up(monkeypatch, capsys):
    starting = _record(jobs={"egress-proxy": _job("starting", detail="not answering yet")})
    up = _record(jobs={"egress-proxy": _job("up")})
    _ready_world(monkeypatch, [None, starting, up])
    assert supervisor.await_ready() is True
    assert "✗" not in capsys.readouterr().err


def test_await_ready_refuses_loudly_on_a_blocked_job(monkeypatch, capsys):
    jobs = {"gcp-minter": _job("blocked", label="GCP minter", detail="needs GCP_KEY")}
    _ready_world(monkeypatch, [_record(jobs=jobs)])
    assert supervisor.await_ready() is False
    err = capsys.readouterr().err
    assert "✗" in err and "GCP minter" in err and "needs GCP_KEY" in err and "fy host logs" in err


def test_await_ready_gives_up_after_the_wait_naming_what_is_pending(monkeypatch, capsys):
    jobs = {"egress-proxy": _job("starting", detail="not answering on :41000 yet")}
    _ready_world(monkeypatch, [_record(jobs=jobs)])
    monkeypatch.setattr(supervisor, "READY_WAIT", 0.0)
    assert supervisor.await_ready() is False
    err = capsys.readouterr().err
    assert "✗" in err and ":41000" in err and "fy host logs" in err


def test_await_ready_refuses_an_unregistered_worktree_at_once(monkeypatch, capsys):
    # The supervisor runs nothing for a worktree the host never recorded — waiting can't help.
    _ready_world(monkeypatch, [_record()])
    monkeypatch.setattr(supervisor.config, "active_worktree", lambda: "feat")
    monkeypatch.setattr(supervisor.devmode, "worktree_keys", lambda: [""])
    monkeypatch.setattr(supervisor, "_read_ready", lambda: pytest.fail("waited on the record"))
    assert supervisor.await_ready() is False
    err = capsys.readouterr().err
    assert "feat" in err and "not registered" in err and "fy worktree add feat" in err


def test_await_ready_is_a_noop_where_there_is_no_host_supervisor(monkeypatch):
    monkeypatch.setattr(supervisor, "_read_ready", lambda: pytest.fail("read the record"))
    monkeypatch.setattr(supervisor.devmode, "in_box", lambda: True)
    assert supervisor.await_ready() is True
    monkeypatch.setattr(supervisor.devmode, "in_box", lambda: False)
    monkeypatch.setattr(supervisor, "which", lambda _x: None)
    assert supervisor.await_ready() is True


def test_ensure_background_marks_the_launching_worktree_and_holds_it(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor.config, "active_worktree", lambda: "feat")
    monkeypatch.setattr(supervisor.devmode, "worktree_keys", lambda: ["", "feat"])
    monkeypatch.setattr(supervisor, "_launch_fd", None)
    supervisor.ensure_background()
    marker = supervisor.config.launches_dir() / f"{os.getpid()}.json"
    assert json.loads(marker.read_text()) == {"worktree": "feat"}
    assert supervisor.devmode.launching_worktrees() == {"feat"}  # held: this launcher lives
    held = supervisor._launch_fd
    assert held is not None
    os.close(held)  # what dying does to the lock
    supervisor._launch_fd = None
    assert supervisor.devmode.launching_worktrees() == set() and not marker.exists()


def test_tick_reports_a_checkout_with_nothing_adopted_as_unserved(monkeypatch, tmp_path):
    # Skipped by the tick (nothing adopted ⇒ nothing runs), so it must not read as served: a
    # worktree's build would otherwise go ahead toward main's proxy port with nothing on it.
    _gate_world(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_report_config_drift", lambda wt, cfg: wt != "")
    _tick_with(monkeypatch, tmp_path, {}, {}, {})
    record = json.loads(supervisor.config.supervisor_ready_file().read_text())
    assert "" in record["unserved"] and "fy config adopt" in record["unserved"][""]


def test_readiness_refuses_at_once_when_a_needed_checkout_is_unserved():
    record = _record(worktrees=["", "feat"])
    record["unserved"] = {"": "main: nothing adopted — `fy config adopt` there"}
    verdict, lines = supervisor.readiness(record, 4242, {"", "feat"})
    assert verdict == "fail" and "fy config adopt" in lines[0]


# ── the operator's verbs: status · restart · logs ─────────────────────────────────────────────


def _verbs(
    monkeypatch,
    tmp_path,
    *,
    running=False,
    reason=None,
    heartbeat: float | None = 1.0,
    holder=(111, "fp"),
):
    """Wire status/restart/logs over _patch: a mutable fake of the lock holder + heartbeat."""
    spawns = _patch(monkeypatch, tmp_path)
    log = tmp_path / "host-supervisor.log"
    monkeypatch.setattr(supervisor.config, "supervisor_log_file", lambda: log)
    monkeypatch.setattr(supervisor.config, "project", lambda: "acme")
    monkeypatch.setattr(supervisor.config, "active_worktree", lambda: "")
    st = {"running": running, "holder": holder, "reason": reason, "heartbeat": heartbeat}
    monkeypatch.setattr(supervisor, "_supervisor_running", lambda: st["running"])
    monkeypatch.setattr(supervisor, "_holder_info", lambda: st["holder"])
    monkeypatch.setattr(supervisor, "_holder_stale_reason", lambda: st["reason"])
    monkeypatch.setattr(supervisor, "_heartbeat_age", lambda: st["heartbeat"])
    (tmp_path / "host-supervisor.lock").write_text("111 fp\n")
    return spawns, st, log


def test_status_down_says_how_to_start_and_fails(monkeypatch, tmp_path, capsys):
    _verbs(monkeypatch, tmp_path)
    assert supervisor.status() == 1
    out = capsys.readouterr().out
    assert "not running" in out and "`fy host restart`" in out


def test_status_running_current_passes_and_shows_the_last_heal(monkeypatch, tmp_path, capsys):
    _, _, log = _verbs(monkeypatch, tmp_path, running=True)
    log.write_text(
        "2026-09-22T10:00:00Z [host] git-heal: repo: stale index fast-forwarded (a… → b…)\n"
        "2026-09-22T10:00:01Z [host] something else\n"
    )
    assert supervisor.status() == 0
    out = capsys.readouterr().out
    assert "● running — pid 111" in out and "egress-proxy" in out
    assert "last index heal: 2026-09-22T10:00:00Z [host] git-heal: repo: stale index" in out


def test_status_running_stale_code_fails_and_names_restart(monkeypatch, tmp_path, capsys):
    _verbs(monkeypatch, tmp_path, running=True, reason="the installed foldyard code changed")
    assert supervisor.status() == 1
    out = capsys.readouterr().out
    assert "needs a restart" in out and "code changed — `fy host restart`" in out


def test_restart_starts_one_when_none_runs_and_waits_for_it(monkeypatch, tmp_path, capsys):
    spawns, st, _ = _verbs(monkeypatch, tmp_path, holder=(None, None), heartbeat=None)

    def _fake_popen(cmd, **kw):  # the spawned supervisor takes the lock and ticks
        spawns.append(cmd)
        st.update(running=True, holder=(4242, "fp"), heartbeat=0.5)
        return types.SimpleNamespace(pid=4242)

    monkeypatch.setattr(supervisor.subprocess, "Popen", _fake_popen)
    bounced: list = []
    monkeypatch.setattr(supervisor, "_bounce_holder", lambda: bounced.append(1) or True)
    assert supervisor.restart() == 0
    assert spawns == [["foldyard", "host", "run"]] and bounced == []
    assert "✓ host supervisor running (pid 4242)" in capsys.readouterr().out


def test_restart_replaces_a_running_one_even_when_healthy(monkeypatch, tmp_path):
    _, st, _ = _verbs(monkeypatch, tmp_path, running=True)
    order: list = []

    def _bounce():
        order.append("bounce")
        st.update(running=False, holder=(111, "fp"))  # the old holder's stamp lingers
        return True

    def _fake_popen(cmd, **kw):
        order.append("spawn")
        st.update(running=True, holder=(5555, "fp"), heartbeat=0.2)
        return types.SimpleNamespace(pid=5555)

    monkeypatch.setattr(supervisor, "_bounce_holder", _bounce)
    monkeypatch.setattr(supervisor.subprocess, "Popen", _fake_popen)
    assert supervisor.restart() == 0 and order == ["bounce", "spawn"]


def test_restart_does_not_spawn_over_a_holder_it_could_not_stop(monkeypatch, tmp_path):
    spawns, _, _ = _verbs(monkeypatch, tmp_path, running=True)
    monkeypatch.setattr(supervisor, "_bounce_holder", lambda: False)
    assert supervisor.restart() == 1 and spawns == []


def test_restart_reports_a_supervisor_that_never_comes_up(monkeypatch, tmp_path, capsys):
    # The OLD holder's stamp + a fresh-looking heartbeat must not read as the new one being up.
    spawns, _, _ = _verbs(monkeypatch, tmp_path, running=True)
    monkeypatch.setattr(supervisor, "_bounce_holder", lambda: True)
    monkeypatch.setattr(supervisor, "RESTART_READY_WAIT", 0.3)
    assert supervisor.restart() == 1 and len(spawns) == 1
    assert "didn't come up" in capsys.readouterr().err


def test_logs_tails_the_last_n_lines(monkeypatch, tmp_path, capsys):
    _, _, log = _verbs(monkeypatch, tmp_path)
    log.write_text("".join(f"line {i}\n" for i in range(100)))
    assert supervisor.logs(lines=3) == 0
    assert capsys.readouterr().out == "line 97\nline 98\nline 99\n"


# What reaches the log can carry terminal control sequences: a child daemon's output is written
# straight into it, and an older foldyard wrote box-chosen names raw. `fy host logs` writes each
# line with them gone (a colour code too), tabs kept.
_RAW_LINE = "a\x1b]52;c;aGk=\x07 \x1b[31mred\x1b[0m\tb\x9b2J\N{RIGHT-TO-LEFT OVERRIDE}c\r\n"
_CONTROLS = {"\x1b", "\x07", "\x9b", "\r", "\N{RIGHT-TO-LEFT OVERRIDE}"}


def test_logs_writes_each_line_inert(monkeypatch, tmp_path, capsys):
    _, _, log = _verbs(monkeypatch, tmp_path)
    log.write_text(f"first\n{_RAW_LINE}last\n")
    assert supervisor.logs() == 0
    out = capsys.readouterr().out
    assert out == "first\na]52;c;aGk= red\tb2Jc\nlast\n"


def test_logs_follow_writes_what_arrives_inert(monkeypatch, tmp_path, capsys):
    _, _, log = _verbs(monkeypatch, tmp_path)
    log.write_text("first\n")
    naps: list[float] = []

    def nap(seconds: float) -> None:
        if naps:
            raise KeyboardInterrupt
        naps.append(seconds)
        with log.open("a") as f:
            f.write(_RAW_LINE)

    monkeypatch.setattr(supervisor.time, "sleep", nap)
    assert supervisor.logs(follow=True) == 0
    out = capsys.readouterr().out
    assert "red\tb" in out and not _CONTROLS & set(out)


def test_logs_follow_carries_on_into_the_file_a_rotation_starts(monkeypatch, tmp_path, capsys):
    _, _, log = _verbs(monkeypatch, tmp_path)
    log.write_text("first\n")
    naps: list[float] = []

    def nap(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 1:
            with log.open("a") as f:
                f.write("last before\n")
            log.rename(tmp_path / "host-supervisor.20261201T000000Z.log")
            log.write_text("after\n")
        elif len(naps) > 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(supervisor.time, "sleep", nap)
    assert supervisor.logs(follow=True) == 0
    assert capsys.readouterr().out == "first\nlast before\nafter\n"


def test_logs_without_a_log_says_so(monkeypatch, tmp_path, capsys):
    _verbs(monkeypatch, tmp_path)
    assert supervisor.logs() == 1 and "no supervisor log yet" in capsys.readouterr().err


def test_the_verbs_refuse_in_the_box(monkeypatch, tmp_path, capsys):
    spawns, _, _ = _verbs(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor.devmode, "in_box", lambda: True)
    assert supervisor.status() == 1 and supervisor.restart() == 1 and supervisor.logs() == 1
    assert spawns == [] and "runs on the host" in capsys.readouterr().err


# ── the proxy's live settings: written, not restarted for ────────────────────────────────


def _live_spec(tmp_path, data: dict, *, label: str = "egress proxy") -> dict:
    return {
        "cmd": ["proxy"],
        "env": {"LIVE_FILE": str(tmp_path / "proxy-live.json")},
        "live": {"path": str(tmp_path / "proxy-live.json"), "data": data},
        "requires": [],
        "port": None,
        "label": label,
    }


def test_sync_live_writes_the_file_whole_and_only_on_change(tmp_path, capsys):
    spec = _live_spec(tmp_path, {"rules": [], "default_deny": True, "passthrough": []})
    path = tmp_path / "proxy-live.json"
    assert supervisor._sync_live("egress-proxy", spec, running=False) is True
    assert json.loads(path.read_text())["default_deny"] is True
    inode = path.stat().st_ino
    assert supervisor._sync_live("egress-proxy", spec, running=True) is False  # unchanged: no write
    assert path.stat().st_ino == inode
    spec["live"]["data"]["default_deny"] = False
    assert supervisor._sync_live("egress-proxy", spec, running=True) is True
    assert path.stat().st_ino != inode  # renamed into place, never rewritten under the reader
    assert not list(tmp_path.glob("*.tmp"))
    # A change reaching a RUNNING proxy is reported: the "started …" line no longer says it.
    assert "egress-proxy settings updated" in capsys.readouterr().out


def test_a_posture_change_rewrites_the_live_file_and_keeps_the_proxy(monkeypatch, tmp_path):
    # THE regression: a mode switch restarted mitmdump and cut an apt download mid-package. Now a
    # change confined to the live settings reaches the running proxy through the file.
    specs = iter(
        [
            _live_spec(
                tmp_path, {"rules": [{"host": "a"}], "default_deny": True, "passthrough": []}
            ),
            _live_spec(tmp_path, {"rules": [], "default_deny": True, "passthrough": []}),
        ]
    )
    current: dict = {}
    events: list[str] = []

    class FakeChild:
        def __init__(self, name, spec):
            self.name, self.spec = name, spec
            self.signature = repr((spec["cmd"], sorted(spec["env"].items())))
            self.started_at = 0.0
            self.proc = types.SimpleNamespace(returncode=None)
            events.append(f"start:{name}")

        def alive(self):
            return True

        def stop(self):
            events.append(f"stop:{self.name}")

    def desired(mode):
        current["spec"] = next(specs)
        return {"egress-proxy": current["spec"]}

    monkeypatch.setattr(supervisor, "_stamp_heartbeat", lambda: None)
    monkeypatch.setattr(supervisor, "load_host_env", lambda: None)
    monkeypatch.setattr(supervisor.allowlist, "sweep", lambda: None)
    monkeypatch.setattr(supervisor.githeal, "sweep", lambda log: None)
    monkeypatch.setattr(supervisor.devmode, "up_worktrees", lambda: [""])
    monkeypatch.setattr(supervisor.devmode, "worktree_config", _fake_cfg)
    monkeypatch.setattr(supervisor, "expire_user_modes", lambda: {})
    monkeypatch.setattr(supervisor.devmode, "desired_daemons", desired)
    monkeypatch.setattr(supervisor.devmode, "env_defaults", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "read", lambda: _NO_POSTURE)
    monkeypatch.setattr(supervisor.devmode, "daemon_status", lambda mode: {})
    monkeypatch.setattr(supervisor.devmode, "write_mirror", lambda *a, **k: None)
    monkeypatch.setattr(supervisor, "Child", FakeChild)

    children: dict = {}
    supervisor.reconcile_once(children, {})
    live = tmp_path / "proxy-live.json"
    assert json.loads(live.read_text())["rules"] == [{"host": "a"}]  # written BEFORE the spawn
    supervisor.reconcile_once(children, {})
    assert events == ["start:egress-proxy"]  # never stopped
    assert json.loads(live.read_text())["rules"] == []


def test_a_scrubbing_daemon_runs_without_host_env_keys(monkeypatch, tmp_path):
    # The supervisor's environment carries every axis's host.env secret. The proxy reads the names
    # its rules declare from host.env itself, so its process gets none of them; an operator's own
    # export (ambient) stays, since it wins over host.env for the addon too.
    host_env = tmp_path / "host.env"
    host_env.write_text("SECRET_ONE=s1\nAMBIENT_TWO=from-file\n")
    monkeypatch.setattr(supervisor.config, "host_env_file", lambda: host_env)
    monkeypatch.setenv("AMBIENT_TWO", "exported")
    monkeypatch.delenv("SECRET_ONE", raising=False)
    monkeypatch.setattr(supervisor, "_host_env_ambient", None)
    monkeypatch.setattr(supervisor, "_host_env_loaded", set())
    supervisor.load_host_env()
    assert supervisor.os.environ["SECRET_ONE"] == "s1"

    seen: list[dict] = []

    def fake_popen(cmd, env: dict, **_):
        seen.append(env)
        return types.SimpleNamespace(pid=1, poll=lambda: None)

    monkeypatch.setattr(supervisor.subprocess, "Popen", fake_popen)
    spec = {"cmd": ["proxy"], "env": {"X": "1"}, "label": "p", "scrub_host_env": True}
    supervisor.Child("egress-proxy", spec)
    assert "SECRET_ONE" not in seen[-1] and seen[-1]["AMBIENT_TWO"] == "exported"
    assert seen[-1]["X"] == "1"
    supervisor.Child("gcp-minter", {**spec, "scrub_host_env": False})
    assert seen[-1]["SECRET_ONE"] == "s1"  # a daemon that reads its secrets from env keeps them


def test_a_live_file_that_cannot_be_written_does_not_stop_the_tick(tmp_path, monkeypatch, capsys):
    spec = _live_spec(tmp_path, {"rules": []})
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    spec["live"]["path"] = str(blocker / "proxy-live.json")  # its parent is a file: mkdir fails
    assert supervisor._sync_live("egress-proxy", spec, running=True) is False
    assert "couldn't write" in capsys.readouterr().out


def test_a_derived_default_is_not_inherited_by_the_proxy(monkeypatch, tmp_path):
    # The supervisor setdefaults env_defaults into its own env. Inherited, such a value would read
    # as an operator export in the proxy and shadow the live file's defaults — a changed GH_APP_ID
    # (or another worktree's) would never reach the minter. Strip what the supervisor derived.
    monkeypatch.delenv("GH_APP_ID", raising=False)
    monkeypatch.setenv("OPERATOR_EXPORT", "mine")
    monkeypatch.setattr(supervisor, "_derived_loaded", set())
    supervisor.apply_env_defaults({"GH_APP_ID": "123", "OPERATOR_EXPORT": "derived"})
    assert supervisor.os.environ["GH_APP_ID"] == "123"  # the supervisor still has it (requires)
    assert supervisor.os.environ["OPERATOR_EXPORT"] == "mine"  # setdefault: the export wins

    seen: list[dict] = []

    def fake_popen(cmd, env: dict, **_):
        seen.append(env)
        return types.SimpleNamespace(pid=1, poll=lambda: None)

    monkeypatch.setattr(supervisor.subprocess, "Popen", fake_popen)
    supervisor.Child(
        "egress-proxy", {"cmd": ["p"], "env": {}, "label": "p", "scrub_host_env": True}
    )
    assert "GH_APP_ID" not in seen[-1] and seen[-1]["OPERATOR_EXPORT"] == "mine"


# ── held requests: the proxy answered a keyless dummy while its axis was at rest ─────────────


def _held_row(axis: str = "codex") -> str:
    row = {"ts": "2026-09-26T10:00:00+00:00", "method": "GET", "host": "chatgpt.com"}
    return json.dumps({**row, "path": "/backend-api/codex/responses", "status": 401, "held": axis})


def _held_world(monkeypatch, tmp_path) -> tuple[Path, list[tuple[str, str]]]:
    monkeypatch.setenv("FOLDYARD_LOG_DIR", str(tmp_path))
    notified: list[tuple[str, str]] = []
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: notified.append((t, b)))
    return tmp_path / "egress.jsonl", notified


def test_a_held_request_notifies_once_per_axis_at_rest(monkeypatch, tmp_path):
    log, notified = _held_world(monkeypatch, tmp_path)
    log.write_text(_held_row() + "\n")  # from before this supervisor started: history, not news
    supervisor._report_held("", {"codex": "off"})
    assert notified == []

    with log.open("a") as f:
        f.write(_held_row() + "\n" + _held_row() + "\n")
    supervisor._report_held("", {"codex": "off"})
    assert len(notified) == 1
    title, body = notified[0]
    assert "codex" in title.lower() and "`fy mode codex=on`" in body and "Mac" not in body

    with log.open("a") as f:  # the agent retrying: the same fact, not a new one
        f.write(_held_row() + "\n")
    supervisor._report_held("", {"codex": "off"})
    assert len(notified) == 1


def test_a_held_request_notifies_again_after_the_axis_was_on(monkeypatch, tmp_path):
    log, notified = _held_world(monkeypatch, tmp_path)
    log.touch()
    supervisor._report_held("", {"codex": "off"})
    with log.open("a") as f:
        f.write(_held_row() + "\n")
    supervisor._report_held("", {"codex": "off"})
    supervisor._report_held("", {"codex": "on"})  # switched on (or re-armed)…
    with log.open("a") as f:  # …and at rest again (the TTL ran out): a fresh off, a fresh push
        f.write(_held_row() + "\n")
    supervisor._report_held("", {"codex": "off"})
    assert len(notified) == 2


def test_held_rows_are_per_axis_and_ignore_a_row_logged_before_the_flip_on(monkeypatch, tmp_path):
    log, notified = _held_world(monkeypatch, tmp_path)
    log.touch()
    supervisor._report_held("", {"codex": "off", "claude": "on"})
    with log.open("a") as f:  # claude's row was logged just before its mode went on
        f.write(_held_row("claude") + "\n" + _held_row("codex") + "\n")
    supervisor._report_held("", {"codex": "off", "claude": "on"})
    assert len(notified) == 1 and "codex" in notified[0][0].lower()


def test_held_rows_survive_log_rotation_and_partial_lines(monkeypatch, tmp_path):
    log, notified = _held_world(monkeypatch, tmp_path)
    log.write_text("x" * 500 + "\n")
    supervisor._report_held("", {"codex": "off"})
    row = _held_row()
    with log.open("a") as f:  # the proxy mid-write: no newline yet
        f.write(row[:20])
    supervisor._report_held("", {"codex": "off"})
    assert notified == []
    log.replace(tmp_path / "egress.20260926T100000Z.jsonl")  # rotated: a fresh, SHORTER file
    log.write_text(row + "\n")
    supervisor._report_held("", {"codex": "off"})
    assert len(notified) == 1


def test_the_tick_reports_held_requests_per_worktree(monkeypatch, tmp_path):
    _gate_world(monkeypatch, tmp_path)
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(supervisor, "_report_held", lambda wt, mode: seen.append((wt, mode)))
    _tick_with(monkeypatch, tmp_path, {}, {}, {})
    assert seen == [("", {"gcp": "sa"})]


# ── overlapping injection rules: reported, never left to rule order (ADR-0031 decision 4) ────


def _overlap_world(monkeypatch) -> tuple[list[str], list[tuple[str, str]]]:
    from pbt import clashing_pair

    monkeypatch.setattr(supervisor.devmode, "registry", clashing_pair)
    logged: list[str] = []
    notified: list[tuple[str, str]] = []
    monkeypatch.setattr(supervisor, "log", logged.append)
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: notified.append((t, b)))
    return logged, notified


def test_an_overlap_is_logged_once_per_change_and_notified_on_the_edge(monkeypatch):
    # The supervisor can't refuse a state it inherits (an older foldyard's file, a config adopted
    # while both were on): the proxy injects neither rule, and the operator is TOLD — once per
    # change in the log, one push when it starts — never every tick.
    logged, notified = _overlap_world(monkeypatch)
    both = {"a": "on", "b": "on"}
    supervisor._report_inject_overlaps("", both)
    supervisor._report_inject_overlaps("", both)
    assert len(logged) == 1 and "a=on and b=on" in logged[0] and "neither" in logged[0]
    assert len(notified) == 1 and "a and b both inject on api.x.test/v1" in notified[0][1]

    supervisor._report_inject_overlaps("", {"a": "on", "b": "off"})  # resolved
    assert len(logged) == 2 and logged[1].startswith("✓")
    supervisor._report_inject_overlaps("", {"a": "on", "b": "off"})
    assert len(logged) == 2 and len(notified) == 1

    supervisor._report_inject_overlaps("feat", both)  # per worktree, named
    assert "[worktree feat]" in logged[-1] and "worktree feat" in notified[-1][0]
    assert len(notified) == 2


def test_the_tick_reports_overlaps_per_worktree(monkeypatch, tmp_path):
    _gate_world(monkeypatch, tmp_path)
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        supervisor, "_report_inject_overlaps", lambda wt, mode: seen.append((wt, mode))
    )
    _tick_with(monkeypatch, tmp_path, {}, {}, {})
    assert seen == [("", {"gcp": "sa"})]


# ── code that moved under a running supervisor ─────────────────────────────────────────


class _Watch:
    """A codeident.Watch whose answer the test sets."""

    def __init__(self):
        self.answer = False

    def moved(self) -> bool:
        return self.answer


def test_a_supervisor_whose_code_moved_says_so_once_and_publishes_it(monkeypatch, tmp_path):
    _gate_world(monkeypatch, tmp_path)
    monkeypatch.setattr(supervisor, "_blocked", {})
    monkeypatch.setattr(supervisor, "_notify", lambda t, b: None)
    logged: list[str] = []
    monkeypatch.setattr(supervisor, "log", logged.append)
    watch = _Watch()
    monkeypatch.setattr(supervisor, "_code_watch", watch)
    monkeypatch.setattr(supervisor, "_code_moved_said", False)

    def tick() -> dict:
        _tick_with(monkeypatch, tmp_path, {}, {}, {})
        return json.loads(supervisor.config.supervisor_ready_file().read_text())

    assert tick()["code_moved"] is False
    watch.answer = True
    for _ in range(5):
        assert tick()["code_moved"] is True
    said = [m for m in logged if "changed on disk" in m]
    assert len(said) == 1 and "`fy host restart`" in said[0]
    watch.answer = False  # switched back: the record follows, the log stays at its one line
    assert tick()["code_moved"] is False
    watch.answer = True
    assert tick()["code_moved"] is True
    assert len([m for m in logged if "changed on disk" in m]) == 1


def test_the_supervisor_fingerprint_is_codeidents_taken_once(monkeypatch):
    monkeypatch.setattr(supervisor, "_fingerprint", None)
    calls: list[int] = []
    monkeypatch.setattr(supervisor.codeident, "fingerprint", lambda p=None: calls.append(1) or "f")
    assert supervisor._code_fingerprint() == supervisor._code_fingerprint() == "f"
    assert calls == [1]
