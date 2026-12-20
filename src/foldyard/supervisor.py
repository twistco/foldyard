#!/usr/bin/env python3
"""The host supervisor — the ONE host-side process per project that runs the credential daemons.

Reads the authoritative mode file (devmode.py) every couple of seconds and reconciles
the daemons to it: switching an injector on rewrites the proxy's live rule set,
setting an axis to off stops its daemon, and a lapsed `user` TTL kills the daemon AND
writes the axis back to off (the structural guarantee that emergencies never linger). The tick
never runs compose for it: a running stack the lapse changed is reported (a notification and a
`fy doctor` row), not recreated.
Each tick also stamps a project-shared liveness heartbeat (so the launch paths can tell a
healthy holder from a wedged one) and refreshes each active worktree's mirror with daemon
health so box sessions' `fy mode` shows live status. Capability probes ride the tick too:
when an axis's merged verdict flips, the supervisor posts a macOS notification (lapse AND
heal), and a heal recreates the consumer's `[resnapshot_on_capability]` services on a worker
thread — boot-snapshotted credentials only re-fetch by rebooting.

Always detached: `fy up` / `fy box up` start it with the VM (:func:`ensure_background`) and
`fy machine stop` stops it with the VM, so a running VM always has its supervisor — the box's
egress rides its proxy. Nobody owns a terminal for it; the operator's handles are `fy host`
(status), `fy host restart` and `fy host logs`. There is deliberately no `stop`: a VM without
its supervisor is a box whose every request is refused. `fy host run` (hidden) is the process
itself — the command the detached launch spawns — not something to run by hand.

Daemon env (GH_APP_ID etc.) loads from ~/.foldyard/<project>/host.env (KEY=VALUE
lines; the process env wins on conflict). Stdlib only; host only.
"""

from __future__ import annotations

import atexit
import contextlib
import dataclasses
import enum
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from shutil import which
from typing import BinaryIO

from . import (
    allowlist,
    attribution,
    codeident,
    config,
    configpin,
    credscope,
    devmode,
    githeal,
    monitorhooks,
    monitorlog,
    transcripts,
    worktree_registry,
)
from .plugins import CapabilityProbe
from .term import printable

TICK_SECONDS = 2.0
RESTART_BACKOFF = 10.0
MISSING_ENV_NAG = 30.0
# How long after a daemon's launch its axis makes NO capability claim. The tick probes before it
# spawns, so a rung's first tick (and a restarted supervisor's) would otherwise probe a port
# nothing has bound yet — a failure cached for the probe's whole interval, shown beside a `● up`
# daemon row, and a spurious DEGRADED→recovered notification pair on every launch.
DAEMON_WARMUP_SECONDS = 10.0
# A live supervisor stamps its heartbeat every tick (~2s, plus per-tick daemon probes); a stamp
# this old while the singleton lock is HELD means the reconcile loop is wedged.
HEARTBEAT_STALE_SECONDS = devmode.HEARTBEAT_STALE_SECONDS
# Graceful stop of a bounced supervisor: its shutdown stops each child with its own 5s
# terminate→kill window, so give the whole process a generous SIGTERM budget before SIGKILL.
BOUNCE_TERM_WAIT = 20.0
BOUNCE_KILL_WAIT = 5.0


# The log is every child daemon's output too, so one runaway child could fill the disk: a mitmproxy
# crash loop wrote 52k tracebacks, each repeating a ~190 KB request-body chunk, 10 GB in an hour
# (2026-12-14). So a line is cut past LOG_LINE_MAX bytes, and the file rotates past LOG_MAX_BYTES
# to a dated backup (``config.rotated_logs``' naming, as the egress log's), keeping LOG_BACKUPS.
LOG_LINE_MAX = 8 * 1024
LOG_MAX_BYTES = 16 << 20
LOG_BACKUPS = 3
_BACKUP_STAMP = re.compile(r"\d{8}T\d{6}Z")


class _LogLines:
    """A byte stream cut into ISO-8601-stamped lines (UTC), each at most :data:`LOG_LINE_MAX` bytes
    after its stamp: a longer one keeps its head and says how many bytes were cut. A line still
    arriving is held back, so a stamp never lands mid-line, and only its first LOG_LINE_MAX bytes
    are held, so a line that never ends can't grow the supervisor."""

    def __init__(self) -> None:
        self._head = b""
        self._cut = 0

    @property
    def held(self) -> bytes:
        return self._head

    def feed(self, data: bytes) -> bytes:
        out = b""
        while True:
            end = data.find(b"\n")
            part = data if end < 0 else data[:end]
            room = LOG_LINE_MAX - len(self._head)
            self._head += part[:room]
            self._cut += max(0, len(part) - room)
            if end < 0:
                return out
            out += self._line()
            data = data[end + 1 :]

    def _line(self) -> bytes:
        line = self._head
        if self._cut:
            line += f" … [{self._cut} more bytes cut]".encode()
        self._head, self._cut = b"", 0
        stamp = datetime.now(UTC).isoformat(timespec="milliseconds")
        return stamp.encode() + b" " + line + b"\n"


def _rotation_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


class _RotatingLog:
    """The supervisor's log file, moved aside to ``<stem>.<UTC-stamp><suffix>`` once it grows past
    :data:`LOG_MAX_BYTES`, with the oldest of those pruned to :data:`LOG_BACKUPS`. Only files named
    that way are pruned: an operator's own copy beside it stays. Other processes' lines
    (:func:`append_log`) open the file by name, so one racing a rotation lands in the backup.
    Every failure is swallowed: logging must never stop the supervisor. An exception out of
    :meth:`write` would end the pump thread, and with nothing draining fd 1/2 the supervisor and
    mitmdump would block as soon as the pipe filled."""

    def __init__(self, path: Path) -> None:
        self.path = path
        # Lives as long as the pump. None after a reopen failed: the next write opens it afresh.
        self._file: BinaryIO | None = open(path, "ab", buffering=0)

    def write(self, data: bytes) -> None:
        try:
            if self._file is None:
                self._file = open(self.path, "ab", buffering=0)
            self._file.write(data)
            if os.fstat(self._file.fileno()).st_size > LOG_MAX_BYTES:
                self._rotate()
        except Exception:  # anything: see the class docstring
            pass

    def _rotate(self) -> None:
        path = self.path
        backup = path.with_name(f"{path.stem}.{_rotation_stamp()}{path.suffix}")
        if backup.exists():
            return  # a second rotation within the second: the next write tries again
        os.replace(path, backup)
        # Pruned before the reopen, which needs nothing from it: a reopen that keeps failing
        # mustn't let the backups pile up.
        ours = [
            p
            for p in config.rotated_logs(path)
            if _BACKUP_STAMP.fullmatch(p.name[len(path.stem) + 1 : -len(path.suffix) or None])
        ]
        for stale in ours[: max(0, len(ours) - LOG_BACKUPS)]:
            with contextlib.suppress(OSError):
                stale.unlink()
        old, self._file = self._file, None  # if the reopen fails, the next write tries again
        if old is not None:
            old.close()
        self._file = open(path, "ab", buffering=0)
        self._file.write(
            _LogLines().feed(f"[host] log rotated: earlier lines are in {backup.name}\n".encode())
        )


def tee_stdio_to_logfile() -> None:
    """Mirror this process's stdout+stderr — AND its child daemons' (mitmdump etc.), which inherit
    the fds — to ``host-supervisor.log``, while keeping whatever the parent gave us (a terminal for
    /dev/null for the detached launch, a terminal under a debugger). So the TUI's
    log pane + a post-mortem ALWAYS have the proxy's output, however the supervisor was started.

    Done at the fd level (not just in ``log()``) so the children's output is captured too. Routes
    fd 1/2 through a pipe a daemon thread copies to both the real fd and the log file, whose copy
    is bounded: each line cut at :data:`LOG_LINE_MAX`, the file rotated (:class:`_RotatingLog`).
    Best-effort: any failure leaves plain stdout untouched — logging must never stop the supervisor
    booting."""
    try:
        log_path = config.supervisor_log_file()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        logf = _RotatingLog(log_path)  # lives for the process lifetime (the pump thread)
        real_out = os.dup(1)  # the terminal (fg) or /dev/null (bg) — keep writing here too
        r, w = os.pipe()
        os.dup2(w, 1)  # fd 1/2 now feed the pipe; print() + children inherit these
        os.dup2(w, 2)
        os.close(w)
    except OSError:
        return  # couldn't set up the tee → carry on with plain stdout

    def pump() -> None:
        lines = _LogLines()
        with os.fdopen(r, "rb", buffering=0) as pipe:
            for chunk in iter(lambda: pipe.read(4096), b""):
                try:
                    os.write(real_out, chunk)  # terminal / devnull — raw, unchanged
                except OSError:
                    pass
                # The FILE copy (TUI tail + post-mortem) gets an ISO-8601 UTC prefix per line, so
                # both our [host] lines and mitmdump's inherited output carry a DATE — a bare
                # HH:MM:SS can't tell which day a line is from (this bit us on a stale run).
                logf.write(lines.feed(chunk))

    threading.Thread(target=pump, daemon=True).start()


def _stamp_log_lines(buf: bytes) -> tuple[bytes, bytes]:
    """Prefix each COMPLETE line in ``buf`` with an ISO-8601 UTC timestamp, cut as
    :class:`_LogLines` cuts it; return (stamped bytes, leftover partial line). A trailing fragment
    with no newline is held back for the next read so a stamp never lands mid-line."""
    lines = _LogLines()
    return lines.feed(buf), lines.held


def append_log(message: str) -> None:
    """Write one stamped line into ``host-supervisor.log`` from ANOTHER process — the posture
    reconcile runs in ``fy mode`` (or the TUI), whose output only ever reached that terminal, so
    ``fy host logs`` had no trace of whether a mode change re-rendered the stack (#33). Same
    ISO-8601 stamp as the tee; one short append is atomic under ``O_APPEND``, so it can't tear the
    supervisor's own lines. Best-effort: logging must never fail a mode change."""
    try:
        path = config.supervisor_log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        stamped, _ = _stamp_log_lines(f"{message}\n".encode())
        with open(path, "ab") as f:
            f.write(stamped)
    except OSError:
        pass


def _pidfile():
    return config.state_dir() / "host-supervisor.pid"


def _running_pid() -> int | None:
    """The pid of a background supervisor we launched, if it's still alive — else None (also
    clears a stale pidfile). Best-effort: a launcher dedup hint, NOT the supervisor's own state
    (the singleton lock is the real liveness signal)."""
    try:
        pid = int(_pidfile().read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)  # signal 0 = liveness probe, doesn't actually signal
        return pid
    except OSError:
        _pidfile().unlink(missing_ok=True)  # stale → self-heal
        return None


def _lockfile() -> Path:
    return config.state_dir() / "host-supervisor.lock"


# The held singleton lock fd. Kept open for the WHOLE process lifetime once `main` acquires it, so
# flock survives until the supervisor exits/crashes — then the OS drops it with the fd, leaving no
# stale state to clean up. Module-global because there's exactly one supervisor per process.
_lock_fd: int | None = None

# Computed once per process (see _code_fingerprint).
_fingerprint: str | None = None


def _code_fingerprint() -> str:
    """Cheap identity of the RUNNING foldyard code (:func:`codeident.fingerprint`), taken once per
    process. Editable installs (the normal `just install`) point it at the source checkout, so
    editing/updating foldyard changes it. The supervisor stamps it into the singleton lock at
    startup so launchers (`fy host`, `fy up` via ``ensure_background``) can tell a CURRENT
    supervisor from a STALE one — a long-lived supervisor computes daemon specs/allowlists from the
    code loaded at ITS start (the minter-allowlist-snapshot class of bug), and nothing short of a
    restart refreshes that. A running supervisor watches for the same change (:func:`_check_code`).
    """
    global _fingerprint
    if _fingerprint is None:
        _fingerprint = codeident.fingerprint()
    return _fingerprint


# Watches this supervisor's code on disk against the fingerprint it started with (_check_code),
# made at the first tick; and whether the log has said it moved, which it says once per process.
_code_watch: codeident.Watch | None = None
_code_moved_said = False


def _check_code() -> bool:
    """Whether foldyard's code on disk differs from what this supervisor started with: published
    each tick (``code_moved`` in the readiness record), so `fy tui` can say to restart it. The
    first time it does, the log says so too, ONCE for the life of the process however often the
    code moves after. The supervisor keeps running what it loaded: the next `fy up`, `fy box up`
    or `fy host restart` replaces it (:func:`_holder_stale_reason`), and an operator who hasn't
    run one would otherwise learn of the mismatch only when an import fails between the two."""
    global _code_watch, _code_moved_said
    if _code_watch is None:
        _code_watch = codeident.Watch(_code_fingerprint())
    moved = _code_watch.moved()
    if moved and not _code_moved_said:
        _code_moved_said = True
        log(
            "foldyard's code changed on disk since this supervisor started; it keeps running the "
            "code it loaded. `fy host restart` (or the next `fy up`) runs the new code."
        )
    return moved


def acquire_singleton() -> bool:
    """Become THE supervisor for this project, or report that someone else already is.

    Takes a non-blocking exclusive ``flock`` on ``state_dir/host-supervisor.lock`` and HOLDS it for
    the process lifetime (the fd is intentionally never closed). One project ⇒ one state dir ⇒ one
    proxy on :8088 ⇒ one supervisor — this is the structural guarantee that EVERY launch path
    (``fy host restart``, the detached ``ensure_background`` from any worktree) converges on a
    single owner instead of two daemons fighting over the port. Returns True if we got the lock,
    False if a live supervisor holds it. Self-healing: the lock releases automatically on death, so
    a crashed supervisor never blocks the next one (no pidfile staleness to reason about).

    On success the holder's pid + code fingerprint are written INTO the lock file (the flock is on
    the fd, so the content is free metadata) — that's what lets a later launch detect a stale
    holder (`_holder_stale_reason`) and bounce it instead of leaving old code in charge.

    Best-effort on its OWN failure: if the lock file can't even be opened, return True rather than
    refuse to boot — losing the singleton guard is better than losing the proxy entirely."""
    global _lock_fd
    try:
        path = _lockfile()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return True  # can't create the lock file → don't let that stop the supervisor booting
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False  # another supervisor holds it
    _lock_fd = fd  # keep open → the lock is held until this process exits
    try:  # stamp holder metadata (pid + code fingerprint, then its checkout) for staleness probes
        os.ftruncate(fd, 0)
        meta = f"{os.getpid()} {_code_fingerprint()}\n{devmode.main_repo()}\n"
        os.pwrite(fd, meta.encode(), 0)
    except OSError:
        pass  # metadata is advisory; the lock itself is what matters
    return True


def _holder_info() -> tuple[int | None, str | None]:
    """(pid, fingerprint) the current lock holder stamped at its startup — (None, None) when the
    file is empty/unreadable (a pre-metadata supervisor, or one that never wrote it)."""
    try:
        parts = _lockfile().read_text().partition("\n")[0].split()
    except OSError:
        return None, None
    pid = int(parts[0]) if parts and parts[0].isdigit() else None
    return pid, (parts[1] if len(parts) > 1 else None)


def _holder_checkout() -> str | None:
    """The main checkout the current lock holder serves (its second metadata line) — None when it
    didn't say (a supervisor from before the line existed)."""
    try:
        line = _lockfile().read_text().split("\n")[1].strip()
    except (OSError, IndexError):
        return None
    return line or None


def _holder_pids() -> list[int]:
    """PIDs to signal when bouncing the lock holder: the stamped pid when it's alive, else
    whoever has the lock file open per ``lsof`` (covers pre-metadata supervisors — the exact
    processes a launcher must never `pkill` by name, because other projects' supervisors run
    the same binary). Excludes this process. [] when nothing can be identified."""
    pid, _ = _holder_info()
    if pid and pid != os.getpid():
        try:
            os.kill(pid, 0)
            return [pid]
        except OSError:
            pass  # stamped pid is dead — fall through to lsof
    if not which("lsof"):
        return []
    try:
        out = subprocess.run(
            ["lsof", "-t", str(_lockfile())], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(tok) for tok in out.split() if tok.isdigit() and int(tok) != os.getpid()]


def _stamp_heartbeat() -> None:
    """Write the current time to the PROJECT-shared heartbeat (``config.heartbeat_file``) — the
    liveness signal the launch paths read via :func:`_heartbeat_age`. Called once per reconcile
    tick, so a supervisor whose loop stops ticking goes stale within ``HEARTBEAT_STALE_SECONDS``.
    Best-effort: a write hiccup must never crash the loop (a briefly-missing stamp reads as
    'unknowable', not 'wedged', so it never triggers a false bounce)."""
    try:
        config.heartbeat_file().write_text(devmode._iso(devmode.now()) + "\n")
    except OSError as e:
        log(f"heartbeat: write failed: {e}")


def _heartbeat_age() -> float | None:
    """Seconds since the supervisor last stamped its PROJECT-shared heartbeat (its per-tick liveness
    signal, :func:`_stamp_heartbeat`) — or None when unknowable (no stamp yet / unreadable). Read on
    the launch path to distinguish a healthy holder from a wedged one. NOT the per-worktree mirror:
    that only refreshes while a worktree's box is up, so a down worktree's stale mirror used to read
    as 'the reconcile loop is wedged' and bounce a healthy supervisor. (The reader lives in
    devmode — `daemon_status` gates a published blocked-daemon claim on the same freshness.)"""
    return devmode.heartbeat_age()


def _holder_stale_reason() -> str | None:
    """Why the CURRENT lock holder should be bounced — or None when it's current and healthy.
    Called by the launch paths (`fy host`, `fy up`) when the singleton lock is already held:
    a supervisor snapshots code (daemon specs, minter allowlists) at ITS start, so 'running' is
    not enough — it must also be running the code that's installed NOW, and its reconcile loop
    must actually be ticking."""
    _pid, fingerprint = _holder_info()
    if fingerprint is None:
        return "it predates the supervisor health metadata (restarting once upgrades it)"
    if fingerprint != _code_fingerprint():
        return "the installed foldyard code changed since it started"
    # It serves the checkout it was launched from — its worktree registry, its adopted config — so
    # a launch from another checkout of the same project would never be served.
    serves = _holder_checkout()
    if serves is not None and serves != (here := str(devmode.main_repo())):
        return f"it serves {serves}, not {here}"
    age = _heartbeat_age()
    if age is not None and age > HEARTBEAT_STALE_SECONDS:
        return f"its heartbeat is {int(age)}s old — the reconcile loop looks wedged"
    return None


def _bounce_holder() -> bool:
    """Stop the current lock holder so a fresh supervisor can take over: SIGTERM (its shutdown
    stops every child daemon cleanly), wait for the flock to release, escalate to SIGKILL only
    if it won't die (orphaned daemons are then reaped by the successor's
    ``reap_orphan_listener`` on the port-conflict path). True iff the lock is free afterwards."""
    pids = _holder_pids()
    if not pids:
        return not _supervisor_running()  # nothing identifiable to signal
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + BOUNCE_TERM_WAIT
    while _supervisor_running() and time.monotonic() < deadline:
        time.sleep(0.25)
    if _supervisor_running():
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        deadline = time.monotonic() + BOUNCE_KILL_WAIT
        while _supervisor_running() and time.monotonic() < deadline:
            time.sleep(0.25)
    return not _supervisor_running()


def _supervisor_running() -> bool:
    """True iff another process already holds the singleton lock (a live supervisor). A best-effort
    launcher probe distinct from ``acquire_singleton``: it briefly tries the lock and immediately
    releases it (closing the fd), so it never competes with the real holder. Lets
    ``ensure_background`` skip spawning a doomed second supervisor in the common case — even one
    whose proxy hasn't bound :8088 yet, which the port probe alone would miss. False on any error
    (then the other guards + the authoritative ``main`` lock still apply)."""
    try:
        fd = os.open(_lockfile(), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False  # we got it → nobody's running
    except OSError:
        return True  # already held → a supervisor is live
    finally:
        os.close(fd)  # releases our probe lock (and the hold, if we just got it)


def stop() -> int:
    """Stop this project's host supervisor — ``fy machine stop``'s, with its VM, never alone (a
    VM without its supervisor is a box whose egress is refused, which is why there is no
    ``fy host stop``). The singleton lock scopes the signal to this project; once no machine
    remains, there is no box that needs its proxy or checkout mirror. ``fy up`` / ``fy box up``
    launch a fresh supervisor before they create or start a box.

    Keep this separate from ``_bounce_holder``'s launcher use: a stop is an intentional teardown,
    so it clears the detached-launch hint as well and reports a failed shutdown to its caller.
    """
    if not _supervisor_running():
        _pidfile().unlink(missing_ok=True)
        return 0
    if not _bounce_holder():
        print("✗ couldn't stop the host supervisor.", file=sys.stderr)
        return 1
    _pidfile().unlink(missing_ok=True)
    print("✓ host supervisor stopped.")
    return 0


# ── the operator's verbs: `fy host` (status) · `fy host restart` · `fy host logs` ──────────────

# How long `restart` waits for the fresh supervisor to take the lock and tick once.
RESTART_READY_WAIT = 15.0
# The log tail `status` searches for the last index heal — the heal logs only when it acts, so
# this is a bound on reading, not a claim that older heals don't matter.
_HEAL_SCAN_BYTES = 512 * 1024


def _refuse_in_box(verb: str) -> int | None:
    if devmode.in_box():
        print(
            f"ℹ `{verb}` runs on the host: the supervisor, its state and its log live there, "
            "outside this box. From in here, `fy mode` shows the daemons' published status.",
            file=sys.stderr,
        )
        return 1
    return None


def _age(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 86400}d{s % 86400 // 3600:02d}h"


def _last_heal(log_path: Path) -> str | None:
    """The last index-heal line in the supervisor's log (``githeal`` logs only when it heals or
    refuses), or None when the tail holds none."""
    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - _HEAL_SCAN_BYTES))
            tail = f.read().decode(errors="replace")
    except OSError:
        return None
    hits = [line for line in tail.splitlines() if "git-heal:" in line]
    return hits[-1].strip() if hits else None


def status() -> int:
    """`fy host` / `fy host status`: this project's supervisor — running or not, pid, uptime,
    whether it runs the installed code, its reconcile heartbeat, the current worktree's daemons,
    and the last index heal. 0 when it is running current code with a live heartbeat, 1
    otherwise (so a script can gate on it, like `fy state` on drift)."""
    if (rc := _refuse_in_box("fy host")) is not None:
        return rc
    project = config.project()
    log_path = config.supervisor_log_file()
    if not _supervisor_running():
        print(f"host supervisor [{project}]: ○ not running")
        print("  `fy host restart` starts it (`fy up` / `fy box up` start it with the VM too).")
        print(f"  log: {log_path}")
        return 1
    pid, _ = _holder_info()
    try:
        since = f", up {_age(time.time() - _lockfile().stat().st_mtime)}"
    except OSError:
        since = ""
    reason = _holder_stale_reason()
    mark = "● running" if reason is None else "⚠ running, needs a restart"
    print(f"host supervisor [{project}]: {mark} — pid {pid if pid else '?'}{since}")
    if reason is not None:
        print(f"  {reason} — `fy host restart`")
    age = _heartbeat_age()
    print(f"  heartbeat: {'unknown' if age is None else _age(age) + ' ago'}")
    wt = config.active_worktree()
    daemons = devmode.daemon_status(devmode.read()["mode"])
    if not daemons:
        print(f"  daemons ({wt or 'main'}): none — the current mode demands none")
    else:
        print(f"  daemons ({wt or 'main'}):")
    for name, d in sorted(daemons.items()):
        state = (
            f"○ BLOCKED — {d['blocked']}"
            if d.get("blocked")
            else ("● up" if d.get("up") else "○ DOWN")
        )
        print(f"    {d.get('label', name)} :{d.get('port')} {state}")
    heal = _last_heal(log_path)
    print(f"  last index heal: {heal if heal else 'none in the recent log'}")
    print(f"  log: {log_path}  (`fy host logs -f`)")
    return 0 if reason is None else 1


def restart() -> int:
    """`fy host restart`: replace this project's supervisor with a fresh one — or start it when
    none is running — then wait for it to take the lock and tick once, so the verdict printed is
    the new process's, not a hope."""
    if (rc := _refuse_in_box("fy host restart")) is not None:
        return rc
    # The operator is at a terminal: this is an adopt/revert/ignore moment like `fy up`'s.
    configpin.gate("fy host restart")
    # The spawned pid need not be the one that takes the lock (`foldyard` on PATH may be a
    # wrapper), so "up" is judged as: a holder that isn't the old one, ticking.
    old = _holder_info()[0] if _supervisor_running() else None
    if old is not None or _supervisor_running():
        print("▶ stopping the running supervisor…", file=sys.stderr)
        if not _bounce_holder():
            print(
                f"✗ couldn't stop it — kill the pid in {_lockfile()}, then retry.", file=sys.stderr
            )
            return 1
    _pidfile().unlink(missing_ok=True)
    pid = _spawn()
    if pid is None:
        return 1
    deadline = time.monotonic() + RESTART_READY_WAIT
    while time.monotonic() < deadline:
        holder = _holder_info()[0]
        age = _heartbeat_age()
        if _supervisor_running() and holder not in (None, old) and age is not None and age < 5:
            print(f"✓ host supervisor running (pid {holder}).")
            return 0
        time.sleep(0.25)
    print(
        f"✗ the new supervisor (pid {pid}) didn't come up within {int(RESTART_READY_WAIT)}s — "
        "`fy host logs` shows why.",
        file=sys.stderr,
    )
    return 1


def _inert(text: str) -> str:
    """Log text as `fy host logs` writes it: each line with its control sequences and characters
    gone (:func:`guestcompose.printable`). A child daemon's output goes into the log as it wrote
    it, and an older foldyard wrote box-chosen names raw, so the file can carry an escape sequence
    the box chose; foldyard's own lines now show those as their escapes, which this keeps."""
    from .guestcompose import printable as clean

    return "\n".join(clean(line) for line in text.split("\n"))


def logs(lines: int = 50, follow: bool = False) -> int:
    """`fy host logs [-n N] [-f]`: the supervisor's log — its own lines and every child daemon's,
    ISO-stamped. ``-f`` keeps following until Ctrl-C, into the new file after a rotation and from
    the start of a truncated one. Written inert (:func:`_inert`)."""
    if (rc := _refuse_in_box("fy host logs")) is not None:
        return rc
    path = config.supervisor_log_file()
    try:
        f = open(path, "rb")
    except OSError:
        print(f"no supervisor log yet at {path} — `fy host restart` starts one.", file=sys.stderr)
        return 1
    try:  # not `with f`: a rotation swaps `f` for the new file, and that is the one to close
        size = os.fstat(f.fileno()).st_size
        f.seek(max(0, size - max(lines, 1) * 400))  # generous per-line budget, trimmed below
        chunk = f.read()
        if f.tell() > len(chunk) and b"\n" in chunk:
            chunk = chunk.split(b"\n", 1)[1]  # started mid-line
        tail = chunk.splitlines(keepends=True)[-lines:] if lines > 0 else []
        sys.stdout.write(_inert(b"".join(tail).decode(errors="replace")))
        sys.stdout.flush()
        if not follow:
            return 0
        try:
            while True:
                data = f.read()
                if data:
                    sys.stdout.write(_inert(data.decode(errors="replace")))
                    sys.stdout.flush()
                    continue
                time.sleep(0.5)
                try:
                    now = os.stat(path)
                except OSError:
                    continue  # briefly missing — keep the handle, retry next poll
                if now.st_ino != os.fstat(f.fileno()).st_ino:
                    # Rotated (_RotatingLog): finish the old file, then follow the new one.
                    rest = f.read()
                    if rest:
                        sys.stdout.write(_inert(rest.decode(errors="replace")))
                        sys.stdout.flush()
                    try:
                        replacement = open(path, "rb")
                    except OSError:
                        continue
                    f.close()
                    f = replacement
                elif now.st_size < f.tell():
                    f.seek(0)  # truncated in place
        except KeyboardInterrupt:
            return 0
    finally:
        f.close()


def _offer_recommended() -> None:
    """After the config gate on a launch verb — and, when the launch starts a supervisor, after the
    session/once grants that start ends have ended (:func:`ensure_background`) — offer any
    ``[proxy] recommend`` hosts the now-ADOPTED config carries that the operator hasn't answered
    yet (:func:`allowlist.offer_recommendations`).

    Ordering is the point — gate first, offer second — because the offer reads the adopted copy:
    a first `fy box up` on a locked-down repo adopts the config (Enter), is then offered its
    bootstrap hosts (pypi etc.) one consented yes at a time, and comes up with a working wall
    instead of a wall of refusals. An in-box edit to `recommend` can at most queue an ask that
    surfaces AFTER the operator reviews that edit at adoption. Best-effort, like the gate: a
    broken offer must never stop the yard starting."""
    try:
        cfg = devmode.worktree_config(config.active_worktree())
        with config.using(cfg):
            # A `enforce = "learn"` seed opens its one learn window here, on the first launch
            # after adoption — before the offer, so the operator reads "learning" first.
            allowlist.seed_learning(lambda m: print(m, file=sys.stderr, flush=True))
            allowlist.offer_recommendations(
                interactive=sys.stdin.isatty(),
                prompt=input,
                echo=lambda m: print(m, file=sys.stderr, flush=True),
            )
    except SystemExit:
        raise
    except Exception as e:  # pragma: no cover — defensive: never block a launch verb
        print(f"⚠ couldn't offer the recommended egress hosts ({e})", file=sys.stderr, flush=True)


def ensure_background() -> int | None:
    """Launch `foldyard host` DETACHED so the always-on egress proxy (Phase A′) is up whenever the
    stack/box is — `machine up` calls this so a box that ALWAYS routes never hits a dead :8088.
    Host-only and idempotent: a no-op in the box, where there's no podman, when a live supervisor
    holds this project's singleton lock, or when our pidfile records a live launch. A listening
    daemon alone is deliberately NOT a no-op signal: a dead supervisor can leave its child proxy
    orphaned on :8088, and a new supervisor is what safely reaps and restages that child. Returns
    the launched pid, or None when it no-op'd.

    We do NOT move the supervisor's logic here — we just spawn `foldyard host run` (:func:`main`),
    which logs to the state dir. `fy host restart` is the operator's explicit twin of this.

    A HELD lock is not enough to no-op: the holder must also be CURRENT (same installed code)
    and healthy (heartbeat ticking) — see ``_holder_stale_reason``. A stale holder is bounced
    and replaced right here, so a plain `fy up` after updating foldyard refreshes the daemons
    (minter allowlists etc.) instead of leaving last week's supervisor in charge."""
    if devmode.in_box() or not which("podman"):
        return None
    _mark_launch()
    # Settle any foldyard.toml drift FIRST, on the caller's terminal (`fy up`/`fy box up` run this
    # in the foreground): the supervisor reconciles from the ADOPTED copy, so this is the operator's
    # adopt/revert/ignore moment. Before the "already running" short-circuit below, so a live
    # supervisor doesn't mean the prompt is skipped — adoption lands within a tick either way
    # (the running supervisor re-reads the pin, no bounce needed).
    configpin.gate("fy up")
    bounced = False
    if _supervisor_running():
        reason = _holder_stale_reason()
        if reason is None:
            _offer_recommended()
            return None  # a CURRENT supervisor holds the singleton lock — don't start a second
        print(f"▶ replacing the running host supervisor: {reason}…", file=sys.stderr)
        if not _bounce_holder():
            print(
                "⚠ couldn't stop the stale supervisor — leaving it in charge "
                f"(`fy host restart` retries; its pid is in {_lockfile()}).",
                file=sys.stderr,
            )
            return None
        bounced = True
    if not bounced:  # after a bounce, lingering daemons are orphans the successor will reap
        if _running_pid() is not None:
            _offer_recommended()
            return None  # we launched one recently; it may still be binding its ports
    # A supervisor starts here, and session/once grants end when one does. So this launch IS the
    # restart moment: end them now, THEN offer — an offer made before would skip a host whose
    # grant is about to go, and the operator's [s]ession/[o]nce answers would be wiped by the
    # supervisor starting a moment later — and tell that supervisor the clear is done. Only if it
    # IS done: after a failed clear (an unwritable or damaged store) the supervisor tries itself,
    # as it always has, rather than carry last session's grants across the restart — and nothing
    # is offered, since that clear would wipe a session/once answer (and a store that can't be
    # cleared can't take a grant either).
    try:
        allowlist.clear_ephemeral()
    except (OSError, SystemExit) as e:
        print(
            f"⚠ couldn't reset this session's egress grants: {e}\n"
            "  Recommended hosts will be offered at the next launch.",
            file=sys.stderr,
            flush=True,
        )
        return _spawn()
    _offer_recommended()
    return _spawn(grants_cleared=True)


# How long a launch waits for the supervisor's jobs (await_ready). Generous: a first tick asks the
# engine which boxes are up and runs due capability probes before it spawns anything.
READY_WAIT = 45.0


def _read_ready() -> dict | None:
    try:
        record = json.loads(config.supervisor_ready_file().read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def readiness(record: dict | None, holder: int | None, needed: set[str]) -> tuple[str, list[str]]:
    """Judge a published readiness record for a launch that needs the ``needed`` worktrees served:
    ``("ready", [])``, ``("wait", why)`` or ``("fail", what)`` — failing on a blocked or failing
    job, whose reason is the fix. Only the CURRENT lock holder's record counts (a replaced
    supervisor's says nothing about its successor), and only while it is fresh."""
    if holder is None:
        return "wait", ["no supervisor holds this project's lock yet"]
    if not record or record.get("pid") != holder:
        return "wait", [f"the supervisor (pid {holder}) hasn't finished its first tick"]
    stamp = devmode._parse(str(record.get("at") or ""))
    age = (devmode.now() - stamp).total_seconds() if stamp else None
    if age is None or age > HEARTBEAT_STALE_SECONDS:
        when = "never" if age is None else f"{int(age)}s ago"
        return "wait", [f"the supervisor's last tick was {when} — it isn't ticking"]
    unserved = record.get("unserved") or {}
    refused = [str(unserved[wt]) for wt in sorted(needed) if wt in unserved]
    if refused:
        return "fail", refused
    missing = sorted(needed - set(record.get("worktrees") or []))
    if missing:
        names = ", ".join(wt or "main" for wt in missing)
        return "wait", [f"the supervisor hasn't picked up {names} yet"]
    jobs = [
        job
        for job in (record.get("jobs") or {}).values()
        if isinstance(job, dict) and (job.get("worktree") is None or job.get("worktree") in needed)
    ]

    def name(job: dict) -> str:  # whose job it is, when the launch needs more than one worktree's
        wt = job.get("worktree")
        if wt is None or len(needed) == 1:
            return str(job.get("label"))
        return f"{job.get('label')} ({wt or 'main'})"

    broken = [j for j in jobs if j.get("state") in ("blocked", "failing")]
    if broken:
        return "fail", [f"{name(j)}: {j['state'].upper()} — {j.get('detail')}" for j in broken]
    pending = [j for j in jobs if j.get("state") != "up"]
    if pending:
        return "wait", [f"{name(j)}: {j.get('detail') or j.get('state')}" for j in pending]
    return "ready", []


def await_ready() -> bool:
    """Wait for the host supervisor to run every job this launch needs — the current worktree's
    and main's (whose proxy every image build goes through) — before anything uses one. False,
    having said why on stderr, when a job is blocked or failing (its reason is the fix) or nothing
    is ready within :data:`READY_WAIT`: refusing here is what keeps that from surfacing later as a
    build's "connection refused". True at once in the box and where there's no host supervisor
    (:func:`ensure_background` launched none). Run it after any secret capture, which can unblock
    a daemon."""
    if devmode.in_box() or not which("podman"):
        return True
    wt = config.active_worktree()
    if wt and wt not in devmode.worktree_keys():
        print(
            f"✗ worktree {wt} is not registered with this computer, so the host supervisor runs "
            f"nothing for it. If it's yours: `fy worktree add {wt}`.",
            file=sys.stderr,
        )
        return False
    needed = {wt, ""}
    started = time.monotonic()
    told = False
    while True:
        holder = _holder_info()[0] if _supervisor_running() else None
        verdict, lines = readiness(_read_ready(), holder, needed)
        if verdict == "ready":
            return True
        waited = time.monotonic() - started
        if verdict == "fail" or waited >= READY_WAIT:
            head = (
                "✗ the host supervisor can't run what this launch needs:"
                if verdict == "fail"
                else f"✗ the host supervisor wasn't ready within {int(READY_WAIT)}s:"
            )
            print(head, file=sys.stderr)
            for line in lines:
                print(f"    {line}", file=sys.stderr)
            print(
                "  `fy host` shows its status, `fy host logs` why; `fy host restart` starts it "
                "afresh.",
                file=sys.stderr,
            )
            return False
        if not told and waited >= 1.0:
            print(f"▶ waiting for the host supervisor: {lines[0]}…", file=sys.stderr)
            told = True
        time.sleep(0.25)


# The fd holding this process's launch-marker lock (``_mark_launch``) — kept open, never closed, so
# the lock lives exactly as long as the process, like the singleton's ``_lock_fd``.
_launch_fd: int | None = None


def _mark_launch() -> None:
    """Tell the supervisor which worktree this process is bringing up, before its box exists
    (``devmode.launching_worktrees``): it then serves that worktree's daemons, and main's proxy
    every build goes through, from its next tick. The marker is LOCKED for this process's life —
    the supervisor sweeps one whose lock is free, so a launcher that dies any way at all (SIGKILL
    runs no atexit) stops being served. It is locked under a temporary name and renamed into
    place, so the supervisor never sees it unlocked. Best-effort: without it a launch is served
    once its box is up, as before."""
    global _launch_fd
    marker = config.launches_dir() / f"{os.getpid()}.json"
    staging = marker.with_suffix(".tmp")
    fd = None
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(staging, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(fd, (json.dumps({"worktree": config.active_worktree()}) + "\n").encode())
        os.replace(staging, marker)
    except OSError:
        if fd is not None:
            os.close(fd)
        staging.unlink(missing_ok=True)
        return
    if _launch_fd is not None:
        os.close(_launch_fd)  # a second launch in this process: its marker replaced the first
    _launch_fd = fd
    atexit.register(marker.unlink, missing_ok=True)


# Set by ensure_background on the supervisor it spawns after ending the session/once grants itself,
# so the supervisor doesn't end the ones the operator granted in between (see ensure_background).
GRANTS_CLEARED_ENV = "FY_EPHEMERAL_GRANTS_CLEARED"


def _spawn(*, grants_cleared: bool = False) -> int | None:
    """Launch `foldyard host run` detached; the launched pid, or None if it couldn't start."""
    env = os.environ.copy()
    env.pop(GRANTS_CLEARED_ENV, None)
    if grants_cleared:
        env[GRANTS_CLEARED_ENV] = "1"
    # No terminal here, and the spawned supervisor tees its OWN output to host-supervisor.log
    # (tee_stdio_to_logfile), so send the child's stdio to /dev/null — don't double-write the file.
    try:
        proc = subprocess.Popen(
            devmode.host_command(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,  # detach: survives this process, its own session/pgrp
            env=env,
        )
    except OSError as e:
        print(
            f"⚠ couldn't launch the host supervisor ({e}) — `fy host restart` retries",
            file=sys.stderr,
        )
        return None
    try:
        _pidfile().write_text(str(proc.pid))
    except OSError:
        pass
    print(
        f"▶ host supervisor started in the background (pid {proc.pid}). "
        "`fy host` shows its status, `fy host logs -f` follows its log.",
        file=sys.stderr,
    )
    return proc.pid


# Keys already in the environment when this supervisor first loaded host.env — an operator-exported
# var wins over host.env (the precedence load_host_env has always had via setdefault). Snapshotted
# ONCE (the None guard) so the per-tick reload can make host.env EDITS live — a keyless token
# captured AFTER the supervisor started, or a rotated secret — without ever clobbering that ambient
# override. A fresh `foldyard host` process starts with this None, so it snapshots its own env.
_host_env_ambient: frozenset[str] | None = None
# Every key a load put into os.environ FROM host.env (never shrinks: a key dropped from the file
# keeps its stale value in os.environ, and must stay stripped). What `scrub_host_env` removes.
_host_env_loaded: set[str] = set()
# Every key the supervisor itself DERIVED into os.environ (env_defaults, via setdefault). Stripped
# from a `scrub_host_env` daemon too: inherited, it would read as an operator export and shadow
# the live file's defaults, which can change (a new App id, another worktree's) without a restart.
_derived_loaded: set[str] = set()


def load_host_env() -> None:
    """Merge ``~/.foldyard/<project>/host.env`` into ``os.environ``. Called at startup AND every
    reconcile tick (see :func:`reconcile_once`), so a secret written to host.env AFTER the
    supervisor booted takes effect within one tick — no ``fy host --restart``. Closes the edge where
    a keyless token captured after `fy up` sat in host.env but the always-on egress proxy still
    refused to launch (its ``requires`` gate reads ``os.environ``), nagging that the token was
    "missing" while the box — which always routes through that proxy — had no network.

    Precedence is unchanged from the original ``setdefault``: a var already in the supervisor's
    ambient environment at boot wins; every other key host.env declares is authoritative and updates
    IN PLACE, so a rotated token propagates too. Re-reading a tiny file each tick is cheap."""
    global _host_env_ambient
    if _host_env_ambient is None:  # first load this process — freeze the ambient overrides
        _host_env_ambient = frozenset(os.environ)
    host_env = config.host_env_file()
    if not host_env.exists():
        return
    for line in host_env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in _host_env_ambient:
            continue  # an operator-exported var wins over host.env (original setdefault semantics)
        os.environ[key] = value.strip().strip("'\"")
        _host_env_loaded.add(key)


def apply_env_defaults(defaults: dict[str, str]) -> None:
    """``setdefault`` the posture's derived env into ours (an export or a host.env value wins),
    remembering which keys WE set — see :data:`_derived_loaded`."""
    for key, value in defaults.items():
        if key not in os.environ:
            _derived_loaded.add(key)
        os.environ.setdefault(key, value)


def _stage(pairs: list[tuple[str, str]]) -> None:
    """Snapshot each ``(src, dst)`` just before a daemon launches: copy src→dst when dst is missing
    or differs (idempotent). Lets a daemon point at a STABLE launch path instead of
    a working-tree file a git checkout could rewrite under a live process — e.g. the egress proxy's
    mitmdump addon (the proxy plugin's daemon ``stage``). Runs at every (re)launch, so a respawn
    re-snapshots fresh. A missing src is skipped (the cmd then fails visibly, as it would have)."""
    for src, dst in pairs:
        s, d = Path(src), Path(dst)
        if not s.exists():
            continue
        if not d.exists() or d.read_bytes() != s.read_bytes():
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(s, d)


class Child:
    def __init__(self, name: str, spec: dict):
        self.name = name
        self.spec = spec
        self.signature = repr((spec["cmd"], sorted(spec["env"].items())))
        self.started_at = time.monotonic()
        _stage(spec.get("stage", []))  # snapshot e.g. the proxy addon to its stable launch path
        env = dict(os.environ)
        if spec.get("scrub_host_env"):
            # A daemon that reads its secrets from host.env by NAME (the proxy) runs without the
            # values host.env put in OUR environment — every axis's secret, which it has no use
            # for as env and which would otherwise sit in its process environment.
            for key in _host_env_loaded | _derived_loaded:
                env.pop(key, None)
        self.proc = subprocess.Popen(spec["cmd"], env={**env, **spec["env"]})
        log(f"started {name} (pid {self.proc.pid}): {spec['label']}")

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        log(f"stopped {self.name}")


def log(message: str) -> None:
    print(f"[host] {message}", flush=True)


def expire_user_modes() -> dict:
    """Apply TTLs to the AUTHORITATIVE file: lapsed axes flip to their default rung, durably —
    and the posture SETTLES coherent: a dependent axis the expiry would strand on an error
    combination (a rung that can only fail without the identity it consumed) cascades down to
    its default in the SAME atomic write (devmode.settle_incoherent), so an emergency lapse
    always lands on a posture that works offline instead of one that errors until the next
    interactive `fy mode`.

    It never reconciles the stack, and asks neither the engine nor the compose files: compose in
    the tick can outlast the heartbeat (and get a healthy supervisor bounced), and the box can
    stall it. A lapse that changes what the stack should run is recorded and SAID instead (a
    notification, and the `fy doctor` row, which asks whether the stack has caught up,
    devmode._stack_lapse_check). The token service stops with the level either way, so nothing
    new is minted meanwhile."""
    lapsed = devmode.read(apply_expiry=False)
    live = devmode.read(apply_expiry=True)  # the expired levels off, and what they strand settled
    changed = {a: r for a, r in lapsed["mode"].items() if r != live["mode"][a]}
    if changed:
        gone = lapsed["expires"].keys() - live["expires"].keys()
        expired = {a: r for a, r in changed.items() if a in gone}
        lowered = {a: r for a, r in changed.items() if a not in gone}
        flips = {a: live["mode"][a] for a in changed}
        if lowered:
            log(
                "TTL expiry strands dependent switches — settling "
                + ", ".join(f"{a}={flips[a]}" for a in lowered)
            )
        log(f"TTL expired → {', '.join(f'{a}={r}' for a, r in flips.items())}")
        settled = live["mode"]
        # The signatures set_mode compares: a lapse that leaves them equal (an injected header)
        # changes nothing compose runs. Recorded BEFORE the mode write, so a supervisor that dies
        # between the two records it again on its next tick, where a lapse already written back
        # would never come round.
        shapes_stack = config.has_compose_stack() and devmode.posture_signature(
            lapsed["mode"]
        ) != devmode.posture_signature(settled)
        news = devmode.record_stack_lapse(expired, lowered) if shapes_stack else []
        # force: an expiry is a de-escalation and must NEVER be refused — if settle couldn't
        # fully resolve it (no single downgrade helps), that's surfaced by `fy mode` and gates
        # the next interactive set instead of crashing the supervisor loop.
        devmode.set_mode(flips, force=True, reconcile=False)
        if news:
            _tell_stack_lapse(news)
        return settled
    return live["mode"]


def _tell_stack_lapse(entries: list[dict]) -> None:
    """Push a lapse that changes what this checkout's stack should run (its record's new
    ``entries``). The supervisor doesn't ask whether the stack runs (an engine call the tick
    can't afford to wait on), so the message says what a running one still has, and the
    `fy doctor` row says whether it does."""
    message = devmode.lapse_message(entries, running=False)
    wt = config.active_worktree()
    where = f" [worktree {wt}]" if wt else ""
    named = [e for e in entries if not e.get("lowered")]
    levels = ", ".join(f"{e['switch']}={e['level']}" for e in named)
    log(f"⚠ stack{where}: {message}")
    _notify(f"fy {config.project()}: {levels} lapsed{where}", message)


# Capability-probe results, keyed (worktree, probe name, the probed axis's rung). Each entry
# holds the last result plus the MONOTONIC deadline for the next run — real time on purpose, not
# devmode.now(): a `fy clock` fast-forward must lapse TTLs without stampeding every probe at
# once. The rung is part of the key because a probe closure bakes in the identity of the rung it
# was built for (gcp=sa probes the app SA; gcp=user your own token) — a rung change must never
# serve the previous rung's cached verdict for up to an interval. Module-global because there's
# one supervisor per process (like _lock_fd).
_probe_state: dict[tuple[str, str, str], dict] = {}


def _warming_axes(
    axis_daemon: dict[str, str | None],
    desired: Collection[str],
    children: dict[str, Child],
    blocked: Collection[str] = (),
) -> set[str]:
    """The axes whose DESIRED daemon cannot answer a probe yet: about to be spawned (no child,
    and no spawn gate holding it — the probes run before the spawn), or launched under
    ``DAEMON_WARMUP_SECONDS`` ago and still binding. Two things are deliberately NOT warming,
    because waiting on them would silence a real problem: a child that already died (a
    crash-loop is a degradation, probed as one), and a daemon a spawn gate holds back
    (``blocked`` — last tick's gate verdicts: missing host.env, a foreign listener on its port,
    exec failure) — it is never going to bind, and the gcp port probe exists precisely to name
    a foreign listener shadowing the port, which with the listener there FIRST is the probe's
    to say."""
    now = time.monotonic()
    out: set[str] = set()
    for axis, daemon in axis_daemon.items():
        if daemon is None or daemon not in desired:
            continue
        child = children.get(daemon)
        if child is None:
            if daemon not in blocked:
                out.add(axis)
        elif child.alive() and now - child.started_at < DAEMON_WARMUP_SECONDS:
            out.add(axis)
    return out


def run_capability_probes(wt: str, mode: dict, warming: Collection[str] = ()) -> dict[str, dict]:
    """Run worktree ``wt``'s DUE capability probes and return its merged capability map:
    axis → {ok, detail, checked}. An axis in ``warming`` (its daemon not yet answerable — see
    ``_warming_axes``) is not probed and makes no claim; a verdict cached from before the
    daemon's launch is dropped, so the axis is probed FRESH once warm rather than served the
    pre-launch failure for the rest of the interval.
    Probes come from the plugins (``capability_probes`` — "does
    the credential chain this rung promises actually work right now?"); results are cached
    per-probe until ``interval`` elapses, so the per-tick cost is one dict lookup. A probe that
    raises reads as failing (a broken probe must surface, not crash the tick). When one axis has
    several probes, a failing one wins (the axis is only as healthy as its weakest link). An
    axis whose probes all disappeared (rung back at default) simply drops out of the map —
    clearing its published state — and this worktree's stale cache entries are pruned, so a
    disabled-then-re-enabled probe starts fresh instead of resurrecting an old verdict."""
    results: dict[str, dict] = {}
    active_keys: set[tuple[str, str, str]] = set()
    for probe in devmode.capability_probes(mode):
        key = (wt, probe.name, mode.get(probe.switch, ""))
        if probe.switch in warming:
            _probe_state.pop(key, None)
            continue
        active_keys.add(key)
        state = _probe_state.get(key)
        if state is None or time.monotonic() >= state["due"]:
            # A due probe may legitimately take seconds (a gcloud call with its own ≤20s
            # timeout). Re-stamp the heartbeat before EACH one so consecutive due probes can't
            # accumulate past HEARTBEAT_STALE_SECONDS and get a healthy supervisor bounced
            # mid-probe (gcp=user runs two 20s-timeout probes back to back, in sync forever —
            # 40s > the 30s stale threshold). Each probe now spends its own budget against a
            # fresh stamp; the per-probe contract stays "timeout well under 30s".
            _stamp_heartbeat()
            try:
                ok, detail = probe.check()
            except Exception as e:
                ok, detail = False, f"probe crashed: {type(e).__name__}: {e}"
            if probe.scope is not None:
                _report_scope(probe)
            previous = state["ok"] if state else None
            state = {
                "ok": ok,
                "detail": detail,
                "checked": devmode._iso(devmode.now()),
                "due": time.monotonic() + probe.interval,
            }
            _probe_state[key] = state
            if not ok and previous is not False:  # new failure OR first probe failing
                log(f"⚠ capability {probe.name} ({probe.switch}) DEGRADED — {detail}")
            elif ok and previous is False:
                log(f"✓ capability {probe.name} ({probe.switch}) recovered — {detail}")
        merged = results.get(probe.switch)
        if merged is None or (merged["ok"] and not state["ok"]):
            results[probe.switch] = {
                "ok": state["ok"],
                "detail": state["detail"],
                "checked": state["checked"],
            }
    # Prune THIS worktree's entries whose probe (or its rung) is no longer active, so a
    # disabled-then-re-enabled probe can't resurrect a stale verdict from the old cache.
    for key in [k for k in _probe_state if k[0] == wt and k not in active_keys]:
        del _probe_state[key]
    return results


# (switch, credential identity) pairs whose scope the probe last FAILED to read, so a standing
# lapse is one log line, not one every probe interval.
_scope_unread_seen: set[tuple[str, str]] = set()


def _report_scope(probe: CapabilityProbe) -> None:
    """Record the scope ``probe``'s check just read, and say — once per change — that it changed
    (ADR-0031: foldyard reports a credential's scope rather than capping it, so a permission added
    on the provider's side, where no foldyard file changes, must still leave a line and a
    notification). The first observation of a credential is its baseline: logged, not pushed. An
    unread scope (None) keeps the record — an empty one would read as every permission removed —
    and says so once (:func:`_report_unread_scope`). Never raises into the tick."""
    key = (probe.switch, probe.scope_identity)
    try:
        scope = probe.scope() if probe.scope else None
        if scope is None:
            _report_unread_scope(probe)
            return
        event, changes = credscope.observe(probe.switch, scope, devmode._iso(devmode.now()))
    except Exception as e:  # a scope record must never take the tick down
        log(f"scope: {probe.switch}: couldn't record the credential's scope ({e})")
        return
    if key in _scope_unread_seen:
        _scope_unread_seen.discard(key)
        log(f"✓ {probe.switch}: the credential's scope is readable again ({scope.identity})")
    if event == "baseline":
        summary = credscope.summary({"permissions": scope.permissions, "reach": scope.reach})
        log(f"{probe.switch}: credential scope recorded ({scope.identity}) — {summary}")
    elif event == "changed":
        text = "; ".join(changes)
        log(f"⚠ {probe.switch}: the credential's scope changed ({scope.identity}) — {text}")
        _notify(f"fy {config.project()}: {probe.switch} scope changed", text)


def _report_unread_scope(probe: CapabilityProbe) -> None:
    """Say — once per lapse — that ``probe`` couldn't read its credential's scope, so what
    ``fy config widenings``/``fy mode`` show is the last good reading and may be stale; and mark
    the record so they say so too. Without this an unreadable answer froze the record silently,
    drift detection with it. Raises ``OSError`` from the mark (the caller logs it)."""
    key = (probe.switch, probe.scope_identity)
    if key in _scope_unread_seen:
        return
    record = (
        credscope.mark_unread(probe.switch, probe.scope_identity, devmode._iso(devmode.now()))
        if probe.scope_identity
        else None
    )
    _scope_unread_seen.add(key)
    which = f" ({probe.scope_identity})" if probe.scope_identity else ""
    shown = (
        f"the scope shown is from {record['checked']} and may be stale"
        if record
        else "none is recorded yet"
    )
    log(f"⚠ {probe.switch}: the probe couldn't read the credential's scope{which} — {shown}")


def write_capabilities(capabilities: dict[str, dict]) -> None:
    """Publish the probe results ({worktree: {axis: result}}; ``""`` = main) to the project
    state file `fy mode`/`fy state` read on the host. Skip creating the file while there's
    nothing to say (no active probes anywhere and no previous file) — but once it exists keep
    rewriting it, so results from a de-activated rung are cleared rather than lingering.
    Written to a sibling temp file + atomic replace so a concurrently-reading `fy mode` can
    never see a torn JSON."""
    path = config.capabilities_file()
    if not any(capabilities.values()) and not path.exists():
        return
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(capabilities, indent=2) + "\n")
        os.replace(tmp, path)
    except OSError as e:
        log(f"capabilities: write failed: {e}")
        tmp.unlink(missing_ok=True)


# The capability map most recently PUBLISHED ({worktree: {axis: result}}) — the baseline the
# per-axis edge detection diffs each tick's merged results against. Seeded from
# capabilities.json on first use, so a lapse recorded by a PREVIOUS supervisor still yields a
# heal edge after a restart (an in-memory-only baseline loses exactly that transition). None =
# not seeded yet. Module-global like _probe_state: one supervisor per process.
_published_caps: dict[str, dict] | None = None

# In-flight capability-heal recreates, keyed (worktree, axis) — a flapping probe must never
# stack a second recreate onto one still running.
_resnapshot_inflight: set[tuple[str, str]] = set()


def _capability_baseline() -> dict[str, dict]:
    """The last published capability map (seeding from the state file on first call)."""
    global _published_caps
    if _published_caps is None:
        try:
            raw = json.loads(config.capabilities_file().read_text())
        except (OSError, ValueError):
            raw = {}
        _published_caps = raw if isinstance(raw, dict) else {}
    return _published_caps


def capability_edges(
    previous: dict[str, dict], current: dict[str, dict]
) -> list[tuple[str, str, bool, str]]:
    """The per-axis capability TRANSITIONS between two published maps: ``(worktree, axis,
    now_ok, detail)`` for every axis whose MERGED verdict flipped. Diffing the merged maps —
    not the per-probe cache — means an axis backed by several probes only heals when its
    weakest link does (gcp=user's two chains can't fire an up edge while one still fails). A
    first observation counts as an edge only when it is FAILING: a supervisor booting into an
    active lapse must still say so, while booting into health is just normal. An axis that
    disappeared (rung back at default) is not an edge — deactivation isn't a heal."""
    edges: list[tuple[str, str, bool, str]] = []
    for wt, axes in current.items():
        prev_axes = previous.get(wt)
        if not isinstance(prev_axes, dict):
            prev_axes = {}
        for axis, result in axes.items():
            ok = bool(result.get("ok"))
            prev = prev_axes.get(axis)
            prev_ok = prev.get("ok") if isinstance(prev, dict) else None
            if (prev_ok is None and not ok) or (prev_ok is not None and bool(prev_ok) != ok):
                edges.append((wt, axis, ok, str(result.get("detail") or "")))
    return edges


def _advance_capability_baseline(capabilities: dict[str, dict]) -> list[tuple[str, str, bool, str]]:
    """Diff this tick's map against the baseline, advance the baseline, return the edges. The
    baseline advances even if the file write later fails — it's the supervisor's own memory (the
    file is just the cross-restart seed), and re-diffing against a stale baseline would fire the
    same notification every tick."""
    global _published_caps
    edges = capability_edges(_capability_baseline(), capabilities)
    _published_caps = capabilities
    return edges


def _osa_string(s: str) -> str:
    """``s`` as an AppleScript double-quoted string literal (backslash + quote escaped) — probe
    details flow in here and can carry quotes from gcloud error output."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _notify(title: str, body: str) -> None:
    """Best-effort macOS notification — the PUSH surface for capability edges.
    ``fy mode``/``fy state``/the TUI are pull surfaces: when the 12h PAM grant expires under a
    running stack nobody is looking at them, and the supervisor log line used to be the only
    trace (the gcp-elevate-lapse incident).

    Prefers ``terminal-notifier`` (brew) over ``osascript``: macOS SILENTLY DROPS
    ``display notification`` — exit 0, no error — when the calling terminal app (Ghostty,
    iTerm2, …) lacks notification permission, and most terminals never even appear in the
    Notifications settings pane until one delivery succeeds, so the permission can't be
    granted. terminal-notifier registers as its own Notification Center app and macOS prompts
    allow/deny on first use — delivery no longer depends on which terminal launched `fy host`.

    Gated on ``[host] notifications`` (default on); silently a no-op with neither tool on PATH
    (non-macOS hosts, CI); never raises and never blocks the tick for long (5s timeout)."""
    if not config.host_notifications():
        return
    if which("terminal-notifier"):
        cmd = ["terminal-notifier", "-title", title, "-message", body]
    elif which("osascript"):
        script = f"display notification {_osa_string(body)} with title {_osa_string(title)}"
        cmd = ["osascript", "-e", script]
    else:
        return
    try:
        subprocess.run(cmd, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _react_to_capability_edges(edges: list[tuple[str, str, bool, str]]) -> None:
    """Push each capability edge to the operator and, on a heal, kick the configured
    resnapshot (``[resnapshot_on_capability]``): services that snapshot credentials at boot
    re-fetch only by rebooting, so after a lapse the operator's ONLY job is the fix the
    DEGRADED notification names (e.g. ``just gcp-elevate``) — recovery, including the container
    recreate, is automatic. The recreate runs on a daemon worker thread: it shells out to compose
    (possibly slow), and the tick owns the heartbeat launchers use to spot a wedged supervisor
    — blocking here would get a healthy supervisor bounced mid-recreate."""
    for wt, axis, ok, detail in edges:
        where = f" [worktree {wt}]" if wt else ""
        if not ok:
            _notify(
                f"fy {config.project()}: {axis} DEGRADED{where}",
                detail or "capability chain failing",
            )
            continue
        cfg = devmode.worktree_config(wt)
        with config.using(cfg):
            services = config.resnapshot_on_capability().get(axis, [])
        body = detail or "capability chain healthy again"
        key = (wt, axis)
        if services and key not in _resnapshot_inflight:
            _resnapshot_inflight.add(key)
            threading.Thread(
                target=_resnapshot_worker,
                args=(cfg, wt, axis, services),
                daemon=True,
                name=f"resnapshot-{axis}" + (f"@{wt}" if wt else ""),
            ).start()
            body = f"recreating {', '.join(services)} — {body}"
        _notify(f"fy {config.project()}: {axis} recovered{where}", body)


def _resnapshot_worker(cfg: config.Config, wt: str, axis: str, services: list[str]) -> None:
    """The off-tick body of one capability-heal recreate. Binds the worktree's config itself —
    a fresh thread starts with an empty contextvar context, so the tick's binding never reaches
    here — and always clears its in-flight key, even on a crash, so a later heal can retry."""
    from . import stack  # deferred: keep the supervisor's import hot path stack-free

    label = ", ".join(services) + (f" [worktree {wt}]" if wt else "")
    try:
        with config.using(cfg):
            log(f"capability {axis} healed — recreating {label} (resnapshot_on_capability)")
            ok, summary = stack.recreate_services(services, worktree=wt)
        if ok:
            log(f"resnapshot: {summary}" + (f" [worktree {wt}]" if wt else ""))
        else:
            log(f"resnapshot: recreate FAILED for {label} — {summary}")
    finally:
        _resnapshot_inflight.discard((wt, axis))


# Config drift last REPORTED per worktree: the tree's digest while it differs from the adopted
# copy, "" while it matches. Keyed by worktree, module-global like _probe_state — one supervisor
# per process. Without it the tick would re-log (and re-notify) the same edit every 2 seconds.
_config_drift_seen: dict[str, str] = {}


# `_config_drift_seen`'s marker for "nothing adopted" (a digest is never this).
_UNADOPTED = "unadopted"

# The unregistered worktree dirs last reported, so the log line fires once per change.
_unregistered_seen: list[str] = []
_engine_refusals_seen: dict[str, str] = {}  # worktree → the refusal last said


def _publish_registered() -> None:
    """Keep the to-box's list of registered worktrees current (:mod:`foldyard.worktree_published`):
    one registered by an older foldyard, or before the to-box was there."""
    from . import worktree_published

    worktree_published.publish(devmode.main_repo())


def _report_unregistered() -> None:
    """Log — once per change — the worktree checkouts this host has no record of and therefore
    serves nothing for (:mod:`foldyard.worktree_registry`). Reporting only: that list is exactly
    the box-writable evidence the registry exists to stop trusting. Best-effort."""
    try:
        main = devmode.main_repo()
        stray = worktree_registry.unregistered(main, config.worktrees_root(main))
        if stray:
            from . import boxworktree  # one a box made is meant to be unregistered

            made = set(boxworktree.names(main))
            stray = [n for n in stray if n not in made]
    except OSError as e:  # pragma: no cover — unreadable worktrees root
        log(f"worktrees: registry check failed: {e}")
        return
    if stray == _unregistered_seen:
        return
    _unregistered_seen[:] = stray
    if stray:
        shown = [printable(n) for n in stray]  # the box names them
        fixes = ", ".join(f"`fy worktree add {n}`" for n in shown)
        log(
            f"⚠ worktrees not registered with this computer — running nothing for them: "
            f"{', '.join(shown)}. If they are yours: {fixes}."
        )


def _report_engine_refused(wt: str) -> None:
    """Say — once per change — that this checkout's adopted config or this computer has the engine
    refused (:class:`config.EngineRefused`). The tick carries on under it, reading the engine as
    unreachable, and a box that reads as down loses a worktree's daemons, so it must not be silent:
    a line in the log and a notification, and `fy doctor` says the same."""
    try:
        config.engine()
        refusal = ""
    except config.EngineRefused as e:
        refusal = " ".join(str(e).split())
    if refusal == _engine_refusals_seen.get(wt, ""):
        return
    _engine_refusals_seen[wt] = refusal
    where = f" [worktree {wt}]" if wt else ""
    if refusal:
        log(f"⚠ the engine is refused{where}: {refusal}")
        _notify(f"fy {config.project()}: the engine is refused{where}", refusal)
    else:
        log(f"✓ the engine is no longer refused{where}")


def _report_config_drift(wt: str, cfg: config.Config) -> bool:
    """Say — once per change — that this checkout's ``foldyard.toml`` differs from the copy the
    host adopted, and that the ADOPTED one is still what's running (:mod:`foldyard.configpin`);
    or that NOTHING is adopted, so nothing runs for it. Returns whether the checkout is adopted —
    False (fail closed) when that can't be read, since the tick then reconciles nothing for it.

    Reporting, never applying: that's the point of the pin. The macOS notification fires only on
    the clean→drifted edge (a file being rewritten repeatedly is one event to an operator, not
    twenty), while every distinct content gets its own log line so the sequence is
    reconstructable afterwards. Best-effort — a state-dir read hiccup must not break the tick."""
    try:
        drift = configpin.inspect(cfg)
    except OSError as e:  # pragma: no cover — unreadable state dir
        log(f"config: drift check failed: {e}")
        return False
    if not drift.pinned_exists:
        current = _UNADOPTED
    elif drift.changed:
        current = drift.tree_digest()
    else:  # matching, but for a file that isn't read: said once, like a drift
        current = f"unread:{','.join(sorted(drift.refused))}" if drift.refused else ""
    unread = drift.refused_note()
    previous = _config_drift_seen.get(wt)
    if current == previous:
        return drift.pinned_exists
    _config_drift_seen[wt] = current
    where = f" [worktree {wt}]" if wt else ""
    if current == _UNADOPTED:
        log(
            f"⚠ config{where}: foldyard.toml has never been adopted on this computer — RUNNING "
            "NOTHING for this checkout. On your computer: `fy config diff`, then `fy config adopt`."
        )
        return False
    if not current:
        if previous:  # drifted → clean: adopted, reverted, or edited back by hand
            log(f"✓ config{where}: the checkout matches the adopted foldyard.toml again")
        return True
    if not drift.changed:
        log(f"⚠ config{where}: {unread}.")
        return True
    log(
        f"⚠ config{where}: foldyard.toml differs from the copy this host adopted ({current}) — "
        "STILL RUNNING THE ADOPTED ONE. Review with `fy config diff`, then `fy config adopt` "
        "or `fy config revert` (`fy up`/`fy host restart` also ask)."
        + (f" {unread}." if unread else "")
    )
    if not previous or previous.startswith("unread:"):  # unread was no drift: this is the edge
        _notify(
            f"fy {config.project()}: config drift{where}",
            "foldyard.toml changed — the host keeps running the copy it adopted",
        )
    return True


# Where each worktree's egress log was last read to — (inode, byte offset) — so a tick reads only
# what the proxy appended since. First sight starts at the END: rows from before this supervisor
# started are history, not news. A new inode (rotated, recreated) restarts at 0.
_held_cursor: dict[str, tuple[int, int]] = {}
# (worktree, axis) pairs already pushed — until that axis is next seen not off, so an agent
# retrying against a held credential is one notification, and a fresh off (TTL lapse) another.
_held_notified: set[tuple[str, str]] = set()


def _new_held_axes(wt: str) -> set[str]:
    """Axes the proxy answered a held (at-rest keyless dummy) request for since the last tick,
    from this worktree's egress log. Only whole lines count: the proxy may be mid-write."""
    path = config.log_dir() / "egress.jsonl"
    try:
        ino = path.stat().st_ino
    except OSError:
        _held_cursor[wt] = (-1, 0)  # no log yet: whatever appears next is new
        return set()
    cursor = _held_cursor.get(wt)
    try:
        with path.open("rb") as f:
            if cursor is None:
                _held_cursor[wt] = (ino, f.seek(0, os.SEEK_END))
                return set()
            offset = cursor[1] if cursor[0] == ino else 0
            f.seek(offset)
            chunk = f.read()
    except OSError:
        return set()
    complete = chunk[: chunk.rfind(b"\n") + 1]
    _held_cursor[wt] = (ino, offset + len(complete))
    axes: set[str] = set()
    for line in complete.splitlines():
        if b'"held"' not in line:
            continue
        try:
            axis = json.loads(line).get("held")
        except (ValueError, AttributeError):
            continue
        if isinstance(axis, str) and axis:
            axes.add(axis)
    return axes


def _report_held(wt: str, mode: dict) -> None:
    """Push — once per axis at rest — that the proxy answered a placeholder credential (an agent's,
    or an ``[[inject]]`` row's ``box_env`` dummy) because its switch is off. The in-box reply only
    reaches a client that prints it (Codex's ChatGPT discovery never does), and the operator who
    can flip the switch is on this side."""
    axes = _new_held_axes(wt)
    for axis, value in mode.items():
        if value != "off":
            _held_notified.discard((wt, axis))
    where = f" [worktree {wt}]" if wt else ""
    for axis in sorted(axes):
        if mode.get(axis, "off") != "off" or (wt, axis) in _held_notified:
            continue  # on by now (a row from just before the flip), or already said
        _held_notified.add((wt, axis))
        fix = f"`fy mode {axis}=on` (or `fy tui`) on your computer"
        log(f"⏸ {axis}{where}: the proxy answered its placeholder credential (mode off) — {fix}")
        _notify(
            f"fy {config.project()}: {axis} credential off{where}",
            f"The box sent {axis}'s placeholder credential, but {axis} is off — {fix}",
        )


# The overlap messages last REPORTED per worktree (empty while there are none), so a standing
# overlap is one log line and one push, not one every tick.
_inject_overlaps_seen: dict[str, list[str]] = {}


def _report_inject_overlaps(wt: str, mode: dict) -> None:
    """Say — once per change — that two switches' injection rules claim one host and path, so the
    proxy injects neither (``Registry.injecting_rules``). ``fy mode`` refuses to create that, but
    the host can inherit it: a state file an older foldyard wrote, or an ``[[inject]]`` row adopted
    while both switches were on. Holding both back is silent by construction, so this is what keeps
    "my credential stopped working" from being a mystery. The notification fires on the edge into
    an overlap; every distinct overlap gets its own log line."""
    reg = devmode.registry()
    current = reg.overlap_issues(mode)
    previous = _inject_overlaps_seen.get(wt, [])
    if current == previous:
        return
    _inject_overlaps_seen[wt] = current
    where = f" [worktree {wt}]" if wt else ""
    if not current:
        log(f"✓ credentials{where}: no two switches inject on one host and path any more")
        return
    for msg in current:
        log(f"⚠ credentials{where}: {msg}")
    if not previous:
        first = reg.inject_overlaps(mode)[0]
        _notify(
            f"fy {config.project()}: credentials overlap{where}",
            f"{' and '.join(first.switches)} both inject on {first.place}, so the proxy injects "
            "neither until one is off — `fy mode` on your computer says how",
        )


def _port_listener_pids(port: int) -> list[int]:
    """PIDs LISTENing on TCP ``port`` (host ``lsof``). Best-effort: [] if lsof absent/errors."""
    if not which("lsof"):
        return []
    try:
        out = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for tok in out.split():
        try:
            pids.append(int(tok))
        except ValueError:
            pass
    return pids


def _is_our_daemon(pid: int, spec: dict) -> bool:
    """True iff ``pid``'s command line is THIS PROJECT's own instance of the daemon ``spec``
    describes — so reaping it is safe. Every reapable daemon launches a script STAGED under this
    project's state_dir (the proxy's mitmdump addon, the gcp-minter — see ``_stage``), and that
    staged path is the project-scoped marker we match on, not just "is a foldyard daemon":
    ANOTHER project's supervisor legitimately runs the same daemons under its own singleton lock,
    and matching any foldyard proxy made two supervisors whose ports collided reap each other's
    daemons in an endless fight (the pre-band-allocation boot-loop). A foreign project's daemon —
    like any unrelated service — takes the caller's nag path instead."""
    # The marker(s): the spec cmd's absolute path(s) under OUR state_dir. Matched as the full
    # staged path, not a bare state_dir substring: `~/.foldyard/app` is a prefix of a sibling
    # project's `~/.foldyard/app2`, so a substring test would misread app2's live daemon as ours
    # and reap it — re-opening the very mutual-reap boot-loop this scoping exists to end. The
    # trailing separator + full filename can't prefix-collide. (A daemon whose cmd stages nothing
    # under state_dir has no safe marker and is never reaped.)
    prefix = str(config.state_dir()) + os.sep
    markers = [tok for tok in spec.get("cmd", []) if tok.startswith(prefix)]
    if not markers:
        return False
    try:
        cmd = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    words = cmd.split()
    if not words:
        return False
    # AND require the daemon's executable: the staged path alone also matches an editor /
    # `cat`/`grep` that merely has the file on its command line — never reap those. Python daemons
    # match any python interpreter (an orphan may have been launched by an older foldyard venv's
    # `sys.executable`, e.g. python3.12 vs today's python3.13). A Python console script such as
    # mitmdump has a second legitimate process shape on macOS: `ps` exposes its shebang expansion
    # as `python /path/to/mitmdump ...`, rather than putting mitmdump in argv[0]. Accept that only
    # when argv[1] is the EXACT executable from the spec; the project-scoped staged marker below
    # remains independently required. Non-Python executables match on exact basename equality —
    # a substring test would misread a lookalike (`not-mitmdump`) as the daemon itself.
    spec_exe = spec["cmd"][0]
    exe = os.path.basename(spec_exe)
    argv0 = os.path.basename(words[0])
    direct_exec = ("python" in argv0) if "python" in exe else (exe == argv0)
    python_console_script = (
        "python" in argv0 and "python" not in exe and len(words) > 1 and words[1] == spec_exe
    )
    if not direct_exec and not python_console_script:
        return False
    return any(marker in cmd for marker in markers)


def reap_orphan_listener(name: str, port: int, spec: dict, spare: Collection[int] = ()) -> bool:
    """We hold the singleton lock, so nothing WE manage should be on ``port`` — yet it's occupied.
    That's an ORPHANED daemon from a supervisor that died without reaping its child
    (SIGKILL/crash): the flock is gone but the mitmdump/minter it spawned still holds the port,
    which would make our fresh daemon crash-loop on EADDRINUSE forever. Reap it so ``fy host`` is
    genuinely idempotent.

    ``spare`` is the pids this supervisor is running: one of those on the port is no orphan, though
    it looks exactly like one (two worktrees once resolved to one port, and each respawn killed the
    other's live proxy — ``_port_sharers`` now keeps that case from reaching here).

    Returns True if the port is free to bind afterwards, False if we couldn't free it — because a
    FOREIGN process or one of our own live daemons holds it (we refuse to kill either) or lsof
    can't see it. The caller then nags with the fix instead of crash-looping."""
    pids = _port_listener_pids(port)
    if any(pid in spare or not _is_our_daemon(pid, spec) for pid in pids):
        return False  # not an orphan of ours — never kill it; let the caller nag.
    for pid in pids:
        log(f"reaping orphaned {name} (pid {pid}) holding :{port} from a dead supervisor")
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + 3.0
    while devmode.probe(port) and time.monotonic() < deadline:
        time.sleep(0.1)
    if devmode.probe(port):  # ignored SIGTERM → SIGKILL
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        deadline = time.monotonic() + 2.0
        while devmode.probe(port) and time.monotonic() < deadline:
            time.sleep(0.1)
    return not devmode.probe(port)


def reconcile_once(children: dict[str, Child], nagged: dict[str, float]) -> None:
    """One supervisor tick: stamp the liveness heartbeat, refresh host.env (so newly-captured
    secrets are live), sweep project-wide allow grants, then reconcile every active worktree's
    desired daemon set into ``children``."""
    # Stamp the PROJECT-shared heartbeat first thing each tick: a launcher checking
    # _holder_stale_reason then sees a fresh tick, and a loop that later wedges (a hung probe/stop)
    # stops refreshing it and goes stale within HEARTBEAT_STALE_SECONDS. Project-level, not the
    # per-worktree mirror, so a worktree whose box is down doesn't read as a wedged supervisor.
    _stamp_heartbeat()
    code_moved = _check_code()

    # Re-read host.env every tick so a keyless token captured AFTER the supervisor started (e.g. the
    # `fy up` → capture-prompt ordering, or a token added from another session while this supervisor
    # holds the singleton lock) is live within a tick — the daemons' `requires` gate below reads
    # os.environ, so without this the always-on proxy stays down and the always-routing box loses
    # egress until a manual `fy host --restart`. load_host_env preserves ambient-var precedence.
    load_host_env()

    # Expire lapsed 'once' grants (rewrites the effective file the addon reads when something
    # changed, so the allow reverts live with no daemon restart). Best-effort — never crash the
    # reconcile loop on a transient file error. The egress allowlist is PROJECT-wide (shared by
    # every worktree's proxy), so it's swept once per tick, outside the per-worktree loop.
    try:
        allowlist.sweep()
    except OSError as e:
        log(f"allowlist: sweep failed: {e}")

    # Fast-forward each checkout's SHARED index after box-side commits (the split's staleness
    # illusion — phantom staged deletions in host GUIs). Conditional + non-destructive by design
    # (side-attributed, staged work carried or refused); self-guards + never raises. githeal.py.
    githeal.sweep(log)

    # Reconcile the UNION of every active worktree's desired daemons (ADR-0016 — the singleton
    # reconciles N postures). The ONE supervisor binds each worktree's config in
    # turn: expire its TTLs on ITS posture file, collect its uniquely-named proxy/minter daemons
    # (each on the worktree's offset port), and refresh ITS mirror. Daemon names carry a
    # "@<worktree>" suffix (main stays bare), so N listeners never collide; a worktree whose box
    # went down drops out of `desired` and its daemons are stopped just below.
    #
    # Mirrors go ONLY to checkouts whose box is genuinely up (`up_worktrees`): the mirror exists
    # for box sessions, and rewriting it every tick with no box up meant an idle supervisor kept
    # re-dropping `.dev-mode.json` into a clean checkout forever (dirtying release flows) — even
    # after the machine itself was deleted. Daemons keep the main fallback (`active_worktrees`)
    # so a box coming up always finds a live proxy + CA.
    up = devmode.up_worktrees()
    _publish_registered()
    _report_unregistered()
    active = devmode.active_worktrees(up)  # + any worktree a launch is bringing up, and main
    desired: dict[str, dict] = {}
    owner: dict[str, str] = {}  # daemon name → the worktree it serves (the readiness record's)
    unserved: dict[str, str] = {}  # worktree → why the tick runs nothing for it
    capabilities: dict[str, dict] = {}
    # worktree → (its config, its mode, the posture generation read before that mode)
    reconciled: dict[str, tuple[config.Config, dict, int]] = {}
    for wt in active:
        cfg = devmode.worktree_config(wt)  # the ADOPTED config for this checkout (configpin)
        with config.using(cfg):
            # Reconciling from the pin means a repo edit is silent by construction — so SAY it
            # happened, or "my config change did nothing" becomes the new mystery. A checkout with
            # NOTHING adopted gets nothing at all — no daemons, probes or mirror (configpin).
            if not _report_config_drift(wt, cfg):
                unserved[wt] = (
                    f"{wt or 'main'}: nothing adopted for it on this computer, so the supervisor "
                    "runs nothing for it — in that checkout: `fy config diff`, then "
                    "`fy config adopt`"
                )
                continue
            _report_engine_refused(wt)
            # BEFORE the mode: a flip between the two makes the mode newer than the generation,
            # so the record can only under-claim (a launch waits a tick longer), never claim a
            # flip this tick didn't apply.
            generation = devmode.generation()
            mode = expire_user_modes()
            _report_held(wt, mode)
            _report_inject_overlaps(wt, mode)
            # Fill in host-process env a plugin can derive from committed config (a Pulumi App
            # id, a deterministic SA email — see plugins.Plugin.env_defaults) BEFORE the
            # `requires` gate below reads os.environ, so a derivable value needs no host.env
            # entry at all. setdefault: an ambient export or a real host.env secret always wins.
            apply_env_defaults(devmode.env_defaults(mode))
            wanted = devmode.desired_daemons(mode)
            desired.update(wanted)
            owner.update(dict.fromkeys(wanted, wt))
            # Promote this checkout's agent transcripts into their durable host archive on the
            # configured interval (`[claude]/[codex] transcript_sync_seconds`; off by default).
            # Inside the bound block so it reads the ADOPTED config, and inside the `up` loop
            # because a box that's going away is already covered — box down / nuke / worktree
            # remove all call transcripts.sync_current on their way out.
            transcripts.sweep(log, wt, tick_seconds=TICK_SECONDS, notify=_notify)
            # Probe the EXTERNAL capability each active rung promises (PAM grant, ADC, token
            # validity) — due probes only; results feed the state file + this worktree's mirror
            # so `fy mode` on either side renders a DEGRADED axis instead of silent 401s.
            capabilities[wt] = run_capability_probes(
                wt,
                mode,
                warming=_warming_axes(devmode.axis_daemon(), desired, children, _blocked),
            )
            reconciled[wt] = (cfg, mode, generation)
    # Diff this tick's merged capability map against the last PUBLISHED one and react to the
    # edges: a lapse pushes a macOS notification (the mid-session surface `fy mode` can't be),
    # a heal additionally kicks the configured service resnapshot (consolidation proposal C).
    # Diffed against the published tier — seeded from capabilities.json — rather than the probe
    # cache, so edges are per-axis-merged and a lapse+heal spanning a supervisor restart still
    # fires.
    edges = _advance_capability_baseline(capabilities)
    write_capabilities(capabilities)
    _react_to_capability_edges(edges)

    for name in [n for n in children if n not in desired]:
        children.pop(name).stop()

    blocked_now: dict[str, str] = {}
    shared = _port_sharers(desired, children)
    for name, spec in desired.items():
        if name in shared:
            if (child := children.pop(name, None)) is not None:
                child.stop()
            blocked_now[name] = _sharing_reason(name, spec["port"], shared[name], nagged)
            continue
        # BEFORE the step: a spawn must find its live settings, and a running daemon picks a
        # change up from the file — the change that used to be a restart (see _sync_live).
        _sync_live(name, spec, running=name in children)
        step = _child_step(children.get(name), spec)
        if step in (ChildStep.KEEP, ChildStep.BACKOFF):
            continue
        if step is ChildStep.RESTART:
            log(f"{name} config changed — restarting")
            children.pop(name).stop()
        elif step is ChildStep.RESPAWN:
            exited = children.pop(name)
            log(f"{name} exited (rc {exited.proc.returncode}) — restarting")
        reason = _spawn_child(name, spec, children, nagged)
        if reason:
            blocked_now[name] = reason
    _publish_blocked(blocked_now, {name: spec["label"] for name, spec in desired.items()})
    check_liveness(desired, children)
    jobs = {}
    for name, spec in desired.items():
        state, detail = _daemon_job(spec, children.get(name), blocked_now.get(name))
        jobs[name] = {
            "label": spec["label"],
            "worktree": owner.get(name, ""),
            "state": state,
            "detail": detail,
        }
    _publish_ready(active, jobs, unserved, code_moved=code_moved)
    settled = {
        name: jobs[name]["state"] == "up" and _live_settled(spec) for name, spec in desired.items()
    }
    _publish_applied(reconciled, up, settled, capabilities)


def applied_record(
    mode: dict[str, str], generation: int, previous: dict, settled: Collection[str]
) -> dict:
    """What to record as applied: ``{"mode": {switch: level}, "generation": {switch: n}}``. A
    switch whose daemon has settled takes its level in ``mode`` at ``generation``, the posture's
    when the tick read it; one that hasn't keeps its earlier level and generation, or makes no
    claim if it had none. Per switch, so a crash-looping minter on one switch never holds back
    another's flip. The generation is what makes it an acknowledgment of a FLIP: turned off and on
    again within a tick, the earlier `on` is still the right level but an older generation, so a
    launch waiting on the second flip doesn't take it (box._await_proxy). A kept claim from a later
    generation than ``generation`` is dropped: the posture file was reset and its count started
    again, so that claim would acknowledge flips it never saw."""
    levels: dict[str, str] = {}
    generations: dict[str, int] = {}
    before, counted = previous.get("mode") or {}, previous.get("generation") or {}
    for axis, level in mode.items():
        if axis in settled:
            levels[axis], generations[axis] = level, generation
        elif axis in before and type(n := counted.get(axis)) is int and n <= generation:
            levels[axis], generations[axis] = before[axis], n
    return {"mode": levels, "generation": generations}


def _publish_applied(
    reconciled: dict[str, tuple[config.Config, dict, int]],
    up: list[str],
    settled: dict[str, bool],
    capabilities: dict[str, dict],
) -> None:
    """End of the tick, per reconciled worktree: record what it now has applied, then refresh its
    mirror (box up only). After the daemon loop on purpose. `fy mode` writes the mirror at once,
    but a flip reaches the proxy only when this tick writes its live settings, and the box's
    launch gate waits on the record (box._await_proxy): written here, it's never ahead of the
    daemons. A switch settles when its daemon is up and holds its settings, or when it has no
    daemon to wait for: none at all, or none this mode demands."""
    for wt, (cfg, mode, generation) in reconciled.items():
        with config.using(cfg):
            daemon_of = devmode.axis_daemon()
            done = {
                axis
                for axis in mode
                if (daemon := daemon_of.get(axis)) is None or settled.get(daemon, True)
            }
            try:
                previous = devmode.applied() or {}
                devmode.write_applied(applied_record(mode, generation, previous, done))
            except OSError as e:  # like the other state writers: say it, never stop the tick
                log(f"✗ {wt or 'main'}: couldn't record what is applied: {e}")
            if wt in up:
                # The mode as it stands NOW, not as the tick began: daemons can take a while to
                # start, and a flip meanwhile mustn't be overwritten with the older mode.
                current = devmode.read()
                devmode.write_mirror(
                    current["mode"],
                    current["expires"],
                    devmode.daemon_status(current["mode"]),
                    capabilities[wt],
                    generation=current["generation"],
                )


def _port_sharers(desired: dict[str, dict], children: dict[str, Child]) -> dict[str, str]:
    """The desired daemons whose port another desired daemon also wants: each → the one that keeps
    it. The one already serving keeps it (first come — a running box's proxy is never stopped for
    a newcomer), else the first by name, so a tick with neither running settles the same way every
    time. Serving means alive ON THAT PORT: a daemon a pin is moving onto it is still alive on its
    old one until this tick restarts it. Two worktrees on one port are two worktrees on one port
    OFFSET: the registry allocates disjoint ones, but a ``[worktree-offsets]`` pin, ``WT_OFFSET``
    or the fake minter's 10-port fold (``config.fakecred_port``) can still put two together."""
    by_port: dict[int, list[str]] = {}
    for name, spec in desired.items():
        if port := spec.get("port"):
            by_port.setdefault(port, []).append(name)
    shared: dict[str, str] = {}
    for held, names in by_port.items():
        if len(names) > 1:
            keeper = min(names, key=lambda n: (not _serves(children.get(n), held), n))
            shared.update({n: keeper for n in names if n != keeper})
    return shared


def _serves(child: Child | None, port: int) -> bool:
    return child is not None and child.alive() and child.spec.get("port") == port


def _sharing_reason(name: str, port: int, keeper: str, nagged: dict[str, float]) -> str:
    """Why ``name`` isn't started while ``keeper`` has its port — nagged like the spawn gates."""
    reason = (
        f"its port :{port} is {keeper}'s too, and only one can serve it — two worktrees resolve "
        "to one port. Your computer gives each worktree its own offset, so look for what overrides "
        "that: a `[worktree-offsets]` pin in the main checkout's foldyard.local.toml or WT_OFFSET "
        "(give one an offset no other worktree has); for the fake minter, offsets that differ by a "
        "multiple of 10 share its port"
    )
    if time.monotonic() - nagged.get(name, 0.0) > MISSING_ENV_NAG:
        log(f"✗ {name}: {reason}")
        nagged[name] = time.monotonic()
    return reason


def _sync_live(name: str, spec: dict, *, running: bool) -> bool:
    """Write ``spec["live"]`` — the settings a daemon re-reads without restarting (the proxy's
    rules, wall and passthrough) — when it differs from the file; True when it wrote. Whole, then
    renamed into place, so the reader sees the old file or the new one and never half of either.

    Reported when it reaches a RUNNING daemon: a posture change used to show up as a restart line
    naming the new label, and a change that happens silently is the "my change did nothing"
    mystery the adopted-config tick already refuses to create."""
    live = spec.get("live")
    if not live:
        return False
    path = Path(live["path"])
    text = _live_text(live)
    try:
        if path.read_text() == text:
            return False
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text)
        tmp.replace(path)
    except OSError as e:  # like the other state writers: log it, never stop the tick
        log(f"✗ {name}: couldn't write its live settings ({path}): {e}")
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        return False
    if running:
        log(f"{name} settings updated — {spec.get('label', '')} (no restart)")
    return True


def _live_text(live: dict) -> str:
    return json.dumps(live["data"], indent=2, sort_keys=True) + "\n"


def _live_settled(spec: dict) -> bool:
    """Whether a daemon's live settings are on disk as its spec says (True for a daemon with
    none): what it reads when it starts and re-reads on every request, so with the daemon up the
    next request meets them. False after a live-settings write that failed."""
    live = spec.get("live")
    if not live:
        return True
    try:
        return Path(live["path"]).read_text() == _live_text(live)
    except OSError:
        return False


class ChildStep(enum.Enum):
    """The per-daemon lifecycle decision — one explicit state machine instead of the implicit
    branch chain reconcile_once grew (mode-state consolidation proposal D). Pure decision,
    separated from its effects so it's unit-testable in isolation (`_child_step`)."""

    KEEP = "keep"  # alive, signature matches — nothing to do
    RESTART = "restart"  # alive, but the spec (cmd/env) changed — stop, then spawn fresh
    BACKOFF = "backoff"  # died young — wait out RESTART_BACKOFF before retrying
    RESPAWN = "respawn"  # exited after the backoff window — reap and spawn fresh
    SPAWN = "spawn"  # not running at all — spawn (spawn gates: env, port, exec)


def _child_step(child: Child | None, spec: dict) -> ChildStep:
    """Decide this tick's lifecycle step for one desired daemon (see :class:`ChildStep`)."""
    if child is None:
        return ChildStep.SPAWN
    if child.signature != repr((spec["cmd"], sorted(spec["env"].items()))):
        return ChildStep.RESTART
    if child.alive():
        return ChildStep.KEEP
    if time.monotonic() - child.started_at < RESTART_BACKOFF:
        return ChildStep.BACKOFF
    return ChildStep.RESPAWN


def _spawn_child(
    name: str, spec: dict, children: dict[str, Child], nagged: dict[str, float]
) -> str | None:
    """The spawn gates + launch for one desired daemon. Three ways NOT to spawn, each nagged at
    most every MISSING_ENV_NAG seconds: required env still missing (host.env not filled in yet),
    the port held by a FOREIGN process (our own orphan from a dead supervisor is reaped first —
    never one of the daemons we're running), or the exec itself failing.
    Returns the gate's reason (the same sentence the nag carries, minus "retrying") so the tick
    can publish it for the posture surfaces — or None once the daemon is launched."""
    missing = [k for k in spec["requires"] if not os.environ.get(k)]
    if missing:
        reason = f"needs {', '.join(missing)} — set in {config.host_env_file()}"
        if time.monotonic() - nagged.get(name, 0.0) > MISSING_ENV_NAG:
            log(f"✗ {name} {reason}; retrying")
            nagged[name] = time.monotonic()
        return reason
    # The port we're about to bind is already taken, yet we hold the singleton lock — so it's an
    # orphaned daemon from a dead supervisor. Reap it (idempotent restart); if we can't (a
    # foreign service holds it, or one of our own running daemons does), nag with the fix instead
    # of starting a doomed child that would crash-loop on EADDRINUSE every backoff.
    port = spec.get("port")
    if (
        port
        and devmode.probe(port)
        and not reap_orphan_listener(
            name, port, spec, spare={c.proc.pid for c in children.values() if c.alive()}
        )
    ):
        reason = (
            f"can't bind :{port} — another process is listening (this project's leftover "
            f"daemon would have been reaped, so it's foreign — `lsof -nP -iTCP:{port} "
            "-sTCP:LISTEN` to see whose). Free the port, or move this project's port range: edit "
            "~/.foldyard/ports.json or set FY_PROXY_PORT"
        )
        if time.monotonic() - nagged.get(name, 0.0) > MISSING_ENV_NAG:
            log(f"✗ {name} {reason}. Retrying")
            nagged[name] = time.monotonic()
        return reason
    try:
        children[name] = Child(name, spec)
        # Launched ⇒ the next gate (if any) nags at once rather than waiting out an old stamp.
        nagged.pop(name, None)
    except OSError as e:
        reason = f"can't start: {e} (mitmproxy installed?)"
        if time.monotonic() - nagged.get(name, 0.0) > MISSING_ENV_NAG:
            log(f"✗ {name} {reason}; retrying")
            nagged[name] = time.monotonic()
        return reason
    return None


# The daemons a spawn gate is currently holding back, name → {reason, since}: the supervisor's
# own memory between ticks (`since` is the first blocked tick), published each tick to
# `config.blocked_daemons_file` for the posture surfaces (devmode.daemon_status reads it, only
# while the heartbeat is fresh). A newly-blocked daemon also pushes one (macOS) notification — the
# gate's reason is the fix, and the log's 30s nag was the only place it used to reach.
_blocked: dict[str, dict] = {}


def _publish_blocked(blocked_now: dict[str, str], labels: dict[str, str]) -> None:
    global _blocked
    stamp = devmode._iso(devmode.now())
    merged = {
        name: {"reason": reason, "since": _blocked.get(name, {}).get("since") or stamp}
        for name, reason in blocked_now.items()
    }
    for name in blocked_now.keys() - _blocked.keys():
        _notify(f"foldyard: {labels.get(name, name)} not started", blocked_now[name])
    _blocked = merged
    path = config.blocked_daemons_file()
    if not merged and not path.exists():
        return  # nothing to say and never was — don't create the file
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(merged, indent=2) + "\n")
        os.replace(tmp, path)
    except OSError as e:
        log(f"blocked daemons: write failed: {e}")
        tmp.unlink(missing_ok=True)


def _daemon_job(
    spec: dict, child: Child | None, blocked: str | None, probe: Callable[[int], bool] | None = None
) -> tuple[str, str]:
    """One desired daemon's ``(state, detail)`` for the readiness record: ``blocked`` (a spawn
    gate's reason), ``failing`` (it died young and waits out its backoff — a crash loop),
    ``starting`` (launched, its port not answering yet) or ``up``."""
    if blocked:
        return "blocked", blocked
    if child is not None and not child.alive():
        return (
            "failing",
            f"exited (rc {child.proc.returncode}) within {int(RESTART_BACKOFF)}s of starting — "
            "`fy host logs` shows why",
        )
    if child is None:
        return "starting", "not launched yet"
    port = spec.get("port")
    if port and not (probe or devmode.probe)(port):
        return "starting", f"not answering on :{port} yet"
    return "up", ""


# ── liveness: a daemon that stops answering is SAID, not just re-marked ──────────────────────────
# A daemon may declare `liveness`: a URL it answers itself, asked in proxy form on its port each
# tick. The readiness probe (devmode.probe) is a bare TCP connect, which the kernel completes into
# the backlog of a listener whose event loop has stalled, so a proxy that had stopped answering
# read as up and its stall left no trace on the host (2026-10-22: a box's apt timed out connecting
# for ~6 minutes under four parallel image builds). LIVENESS_MISSES misses in a row log the stall
# once, with the daemon's CPU (pegged: load; idle: blocked on something); the answer that ends it
# logs how long it lasted.
LIVENESS_TIMEOUT = 2.0
LIVENESS_MISSES = 2


@dataclasses.dataclass
class _Stall:
    """A daemon's run of missed answers: since its first miss (monotonic), by which process, and
    that process's CPU time then."""

    since: float
    pid: int
    cpu: float | None
    misses: int = 0


_stalls: dict[str, _Stall] = {}  # daemon name → its current run of misses


def answers(port: int, url: str, timeout: float = LIVENESS_TIMEOUT) -> bool:
    """Whether the daemon on loopback ``port`` answers a proxy-form ``GET url`` with a 2xx within
    ``timeout``."""
    import http.client
    from urllib.parse import urlsplit

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", url, headers={"Host": urlsplit(url).netloc})
        return 200 <= conn.getresponse().status < 300
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _cpu_seconds(pid: int, proc: Path = Path("/proc")) -> float | None:
    """``pid``'s cumulative CPU time in seconds; None when it can't say. From ``/proc`` where it
    exists (clock-tick resolution), else ``ps -o time=`` (macOS gives hundredths). Sampled twice
    and differenced: ``ps -o %cpu`` is a lifetime average on Linux, so a proxy idle for a day and
    pegged for the stall would read as idle — the wrong side of what the figure is there to say."""
    try:
        # The command name, in parentheses, may hold spaces and parentheses itself: count the
        # fields after the last ")". utime and stime are fields 14 and 15 of the whole line.
        rest = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return (int(rest[11]) + int(rest[12])) / os.sysconf("SC_CLK_TCK")
    except FileNotFoundError:
        pass
    except (OSError, IndexError, ValueError):
        return None
    if not which("ps"):
        return None
    try:
        out = subprocess.run(
            ["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return _ps_time(out.strip())


def _ps_time(text: str) -> float | None:
    """``ps``'s cumulative CPU time, ``[[dd-]hh:]mm:ss[.ss]``, in seconds; None when unparseable."""
    days, _, clock = text.rpartition("-")
    try:
        parts = [float(p) for p in clock.split(":")]
        seconds = sum(v * 60**i for i, v in enumerate(reversed(parts)))
        return seconds + (int(days) * 86400 if days else 0)
    except ValueError:
        return None


def _cpu_share(stall: _Stall, used: float | None, now: float) -> float | None:
    """The CPU share (%) a stalled daemon used between its first miss and ``now``."""
    if used is None or stall.cpu is None or now <= stall.since:
        return None
    return (used - stall.cpu) / (now - stall.since) * 100


def check_liveness(
    desired: dict[str, dict],
    children: dict[str, Child],
    *,
    ask: Callable[[int, str], bool] | None = None,
    cpu_seconds: Callable[[int], float | None] | None = None,
) -> None:
    """Ask each running daemon that declares ``liveness`` (past its warm-up) whether it answers,
    all at once (several proxies can stall under the same load, and each holds its ask for the
    whole timeout), and log the edges (see the section comment). A daemon that exits, stops being
    desired or is restarted under its name drops its record: its restart is logged on its own.
    ``ask``/``cpu_seconds`` default to :func:`answers`/:func:`_cpu_seconds`, looked up per call so
    a monkeypatch reaches them."""
    ask = ask or answers
    cpu_seconds = cpu_seconds or _cpu_seconds
    now = time.monotonic()
    for name in [n for n in _stalls if n not in children or not children[n].alive()]:
        del _stalls[name]
    due: dict[str, tuple[Child, int, str]] = {}
    for name, spec in desired.items():
        child = children.get(name)
        url, port = spec.get("liveness"), spec.get("port")
        if not url or not port or child is None or not child.alive():
            continue
        if now - child.started_at < DAEMON_WARMUP_SECONDS:
            continue
        due[name] = (child, port, url)
    if not due:
        return
    with ThreadPoolExecutor(max_workers=len(due)) as pool:
        answered = dict(zip(due, pool.map(lambda d: ask(d[1], d[2]), due.values()), strict=True))
    for name, (child, port, _url) in due.items():
        pid = child.proc.pid
        stall = _stalls.get(name)
        if stall and stall.pid != pid:
            del _stalls[name]  # the misses were another process's
            stall = None
        if answered[name]:
            if stall and stall.misses >= LIVENESS_MISSES:
                log(f"✓ {name} answering again on :{port} after {_age(now - stall.since)}")
            _stalls.pop(name, None)
            continue
        if stall is None:
            stall = _stalls[name] = _Stall(since=now, pid=pid, cpu=cpu_seconds(pid))
        stall.misses += 1
        if stall.misses == LIVENESS_MISSES:
            share = _cpu_share(stall, cpu_seconds(pid), now)
            load = f", {share:.0f}% CPU since the first miss" if share is not None else ""
            log(
                f"⚠ {name} stopped answering on :{port} — no reply within "
                f"{LIVENESS_TIMEOUT:g}s, {LIVENESS_MISSES} probes running (pid {pid}{load}); "
                "requests through it wait or time out until it does"
            )


def _publish_ready(
    worktrees: list[str],
    jobs: dict[str, dict],
    unserved: dict[str, str] | None = None,
    *,
    code_moved: bool = False,
) -> None:
    """Write this tick's readiness record (``config.supervisor_ready_file``) — what a launch waits
    on (:func:`await_ready`). Every job the supervisor runs reports here: today its daemons; a job
    that isn't a daemon (a pull thread, say) adds its own ``{label, worktree, state, detail}`` row
    (``worktree`` None: the whole project's). ``unserved``: the worktrees it picked up but runs
    nothing for, each with why — a launch that needs one refuses with that, never reads its
    empty job list as ready. ``code_moved``: foldyard's code on disk is no longer what this
    supervisor runs (:func:`_check_code`)."""
    path = config.supervisor_ready_file()
    record = {
        "pid": os.getpid(),
        "at": devmode._iso(devmode.now()),
        "worktrees": worktrees,
        "unserved": unserved or {},
        "jobs": jobs,
        "code_moved": code_moved,
    }
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(record, indent=2) + "\n")
        os.replace(tmp, path)
    except OSError as e:
        log(f"readiness: write failed: {e}")
        tmp.unlink(missing_ok=True)


def main() -> int:
    """The supervisor process itself (`fy host run`, hidden) — what :func:`_spawn` launches."""
    if devmode.in_box():
        raise SystemExit("✗ the host supervisor runs on the host (the daemons need its creds).")
    # Settle config drift BEFORE the singleton check: a run that finds a healthy supervisor
    # already holding the lock returns 0 below — which would skip the gate in exactly the case
    # where a supervisor is running to be affected by the change. Adoption reaches it within a
    # tick either way (it re-reads the pin), so no bounce is needed.
    configpin.gate("fy host")
    _offer_recommended()
    if not acquire_singleton():
        # Someone already owns this project's daemons. If it's CURRENT and healthy, exit
        # cleanly — this is the idempotency backstop that makes the launch RACE-FREE: two
        # near-simultaneous `fy up`s, or a second worktree's `fy up`, all converge HERE instead
        # of racing to bind :8088 and restart-looping on EADDRINUSE. Bail BEFORE the tee so the
        # loser never touches the shared log either. But a holder running STALE code (or a
        # wedged loop) is bounced and replaced — a supervisor snapshots daemon specs/allowlists
        # at start, so a launch after a foldyard update must hand over to the new code.
        reason = _holder_stale_reason()
        if reason is None:
            print(
                "✓ a foldyard supervisor is already running and current for this project "
                f"({config.state_dir()}); leaving it in charge. (`fy host restart` replaces it.)",
                file=sys.stderr,
            )
            return 0
        print(f"▶ replacing the running supervisor: {reason}…", file=sys.stderr)
        if not _bounce_holder():
            print(
                "✗ couldn't stop the running supervisor — kill the pid in "
                f"{_lockfile()}, then `fy host restart`.",
                file=sys.stderr,
            )
            return 1
        deadline = time.monotonic() + 5.0
        while not acquire_singleton():
            if time.monotonic() > deadline:
                print("✗ singleton lock still held after stopping the supervisor.", file=sys.stderr)
                return 1
            time.sleep(0.2)
    # We now hold the singleton lock. Stamp the heartbeat immediately — BEFORE the (brief) init
    # below — so a concurrent launcher can't read a previous supervisor's lingering stale stamp and
    # bounce this freshly-booted one during the boot window.
    _stamp_heartbeat()
    tee_stdio_to_logfile()  # mirror our + the daemons' output to host-supervisor.log (TUI tails it)
    load_host_env()

    # Egress allowlist init: this IS the supervisor restart, so drop every 'until restart'
    # (session) and 'once' grant — they must not survive a restart — and (via clear_ephemeral →
    # write_effective) write the resolved effective file the proxy addon reads, so it exists from
    # the very first box request even before any grant. Best-effort: a write hiccup must not stop
    # the supervisor booting (and with default-deny on, a missing file fails safe — blocks).
    # Unless the launcher that spawned us already did (ensure_background: it clears, offers, then
    # spawns) — clearing again would end the grants the operator just gave at that offer. Popped,
    # so no daemon inherits it.
    launcher_cleared = os.environ.pop(GRANTS_CLEARED_ENV, None) == "1"
    try:
        if launcher_cleared:
            allowlist.write_effective()
        else:
            allowlist.clear_ephemeral()
    except OSError as e:
        log(f"allowlist: could not initialise the effective allowlist file: {e}")

    children: dict[str, Child] = {}
    nagged: dict[str, float] = {}
    stopping = False

    def shutdown(*_a):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    log(f"mode file: {config.mode_file()}   env: {config.host_env_file()}")
    log("supervising — change the mode with `fy mode …` or the TUI; `fy host restart` replaces me.")

    # The guest monitor's events (ADR-0032): pulled from the VM on their own thread, so an ssh
    # that stalls never holds up this loop's heartbeat. It idles while the monitor is off.
    monitorlog.start(log, lambda: stopping, notify=_notify)
    # …and the operator's hooks (host-only config, ~/.foldyard/<project>/monitor-hooks.toml), on
    # a third thread: a slow webhook or script never delays the pull.
    monitorhooks.start(log, lambda: stopping)
    # The engine's containers and their addresses, snapshotted for resolving the forwarder's
    # stamps at read time (ADR-0034): its own thread too, idle while attribution is off.
    attribution.start(log, lambda: stopping)

    try:
        while not stopping:
            reconcile_once(children, nagged)

            # (Each active worktree's mirror was refreshed inside the reconcile loop above.)
            # Sleep in small slices so Ctrl-C lands promptly.
            for _ in range(int(TICK_SECONDS / 0.2)):
                if stopping:
                    break
                time.sleep(0.2)
    finally:
        # However the loop ended: a daemon that outlives its supervisor has nothing to expire a
        # mode or stop it, and those children are in their own session, so they would.
        _shut_down(children)
    return 0


def _shut_down(children: dict[str, Child]) -> None:
    log("shutting down…")
    for child in children.values():
        child.stop()
    _publish_blocked({}, {})  # nothing is gated by a supervisor that isn't running
    config.supervisor_ready_file().unlink(missing_ok=True)  # …and nothing it ran is ready
    # Refresh every UP worktree's mirror so each box sees its daemons are now down (a down
    # box has no reader — don't recreate its mirror on the way out).
    for wt in devmode.up_worktrees():
        with config.using(devmode.worktree_config(wt)):
            state = devmode.read()
            devmode.write_mirror(
                state["mode"],
                state["expires"],
                devmode.daemon_status(state["mode"]),
                generation=state["generation"],
            )
    log("bye")


if __name__ == "__main__":
    sys.exit(main())
