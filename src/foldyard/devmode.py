#!/usr/bin/env python3
"""Dev-posture mode state — the substrate behind `fy mode`, `fy host` and the TUI.

The stack has orthogonal credential switches, each from "zero secrets" up — a ladder like gcp's,
or an `[[inject]]` row's plain off/on:

  gcp:     off | logs | sa | user        github (an [[inject]] row):  off | on
    off    emulators only — zero secrets   off    no GitHub credential anywhere
    logs   dev box: read-only Cloud        on     the App's installation token,
           Logging (the box log-reader SA)        injected host-side by the egress
    sa     + apps hit real staging GCP            proxy (scope = the installation)
           (the app runtime SA)
    user   EMERGENCY: your own GCP identity inside the box

"Mode" is a desired posture, not a capability: the host-side daemons (`fy host`) are
the enforcement point — without them running, a mode grants nothing. Which is why the
state lives in TWO files:

  ~/.foldyard/<project>/dev-mode.json
                                 AUTHORITATIVE. Host home, NOT the shared repo mount, so
                                 nothing inside the VM/box can escalate its own posture
                                 by editing it. Only `fy mode …` on the host writes it.
  <repo>/<dev_vm_dir>/.dev-mode.json
                                 READ-ONLY MIRROR (gitignored), written by the host on
                                 every mode change + supervisor heartbeat so box
                                 sessions can SEE the posture (`fy mode`). Purely
                                 informational — no daemon ever grants based on it.

`user` modes are structurally ephemeral: they carry a TTL (default 1h, max 8h), every
reader treats a lapsed TTL as `off`, and the supervisor kills the daemon + writes the
axis back to `off` at expiry. Emergencies that need re-arming never become the default.

Stdlib only (runs on the host's system python3 and in the box). The TUI (tui.py) and the
supervisor (supervisor.py) import this module; the `foldyard` CLI (cli.py) routes to
its main():

  foldyard mode                    the dashboard (host: live probes; box: the mirror)
  foldyard mode gcp=user [ttl=1h]  set axes (host only); ttl applies to emergency rungs only
  foldyard mode env                shell `export` lines deriving recipe env from the
                                   mode (only as defaults — explicit env always wins)
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import getpass
import json
import math
import os
import re
import socket
import stat
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from . import config, configpin, mountwrite, worktree_registry
from .machine_backend import LimaBackend, retired_block
from .plugins import DoctorContext, registry
from .term import printable

if TYPE_CHECKING:
    from .box import EnvDrift

# Axes / rungs / blurbs / daemons / env / doctor checks are PLUGIN-defined (ADR-0015), and the
# ACTIVE set is now a function of the RESOLVED CONFIG (per-consumer-registry-plan.md Steps A/B):
# a different consumer/worktree can have a different axis set, and a long-lived `fy host`/TUI must
# see config changes. So the old import-time snapshot (AXES/MODE_BLURB/… frozen for the process
# lifetime) is gone — these are thin ACCESSORS that read the live registry on demand. The host
# state paths (mode file, mirror, host.env) are likewise read live via `config` rather than
# snapshotted, so they too track the active config/worktree. Everything below is the
# project-agnostic SPINE — it never names a specific credential mechanism.
DEFAULT_TTL = 3600
MAX_TTL = 8 * 3600

PODMAN_MACHINE = config.machine_name()
_BACKEND = LimaBackend()


def axes() -> dict[str, tuple[str, ...]]:
    """axis -> its rungs (rung 0 = the zero-secret default), from the active registry."""
    return registry().switch_levels()


def axis_defaults() -> dict[str, str]:
    """axis -> its zero-secret resting rung (rung 0; usually but not necessarily "off" — e.g.
    storage's "local", auth0's "sim"), from the active registry. Unset/invalid/expired values
    read as this."""
    return registry().switch_defaults()


def mode_blurb() -> dict[tuple[str, str], str]:
    """(axis, rung) -> one-line human description, from the active registry."""
    return registry().blurbs()


def axis_daemon() -> dict[str, str | None]:
    """axis -> the daemon name its status maps to (None ⇒ no daemon), from the active registry."""
    return registry().switch_daemon()


def emergency() -> dict[str, tuple[str, ...]]:
    """axis -> rungs that carry a TTL + auto-revert, from the active registry."""
    return registry().emergency_levels()


def in_box() -> bool:
    """The dev-box signature — delegates to config.in_box (the single source of truth;
    tests still monkeypatch devmode.in_box, which this and devmode's own callers use)."""
    return config.in_box()


def clock_offset() -> float:
    """TESTING clock skew (seconds) added to :func:`now` — ``fy clock ff 2h`` writes it, so TTL
    expiry / auto-revert / the settle cascade can be exercised live without waiting (see
    docs/testing-modes.md). ``FOLDYARD_CLOCK_OFFSET`` env wins (one-shot runs); else the
    host-side ``clock-offset`` state file, which a long-lived supervisor re-reads every ``now()``
    so a fast-forward lands within a tick. Missing/invalid = 0 — the normal, unskewed state."""
    env = os.environ.get("FOLDYARD_CLOCK_OFFSET")
    if env:
        try:
            return _sane_offset(float(env))
        except ValueError:
            return 0.0
    try:
        return _sane_offset(float(config.clock_offset_file().read_text().strip()))
    except (OSError, ValueError):
        return 0.0


# The skew ceiling (±10 years): far beyond any TTL test, small enough that the timedelta
# arithmetic in now() can never overflow datetime's range.
_MAX_CLOCK_OFFSET = 10 * 365 * 24 * 3600.0


def _sane_offset(offset: float) -> float:
    """0.0 for a non-finite or absurd parsed skew — a corrupt offset file (or an env typo like
    ``inf``) must read as "no skew", never crash the supervisor's now() arithmetic."""
    if not math.isfinite(offset) or abs(offset) > _MAX_CLOCK_OFFSET:
        return 0.0
    return offset


def now() -> datetime:
    offset = clock_offset()
    current = datetime.now(UTC)
    return current + timedelta(seconds=offset) if offset else current


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _parse(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return None


def parse_ttl(text: str) -> int:
    """'90s' / '30m' / '2h' / plain seconds → seconds, clamped to MAX_TTL."""
    text = text.strip().lower()
    mult = {"s": 1, "m": 60, "h": 3600}.get(text[-1:], None)
    seconds = int(text[:-1]) * mult if mult else int(text)
    if seconds <= 0:
        raise ValueError(f"ttl must be positive: {text!r}")
    return min(seconds, MAX_TTL)


# ── state files ────────────────────────────────────────────────────────────────────


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _relookup(path: Path) -> None:
    """Make the guest ask the share for ``path`` afresh before it is read. Over virtiofs the guest
    caches a name's lookup, so a file the HOST renamed over reads as missing until the entry times
    out: up to ~1 s on Lima's vz, 5 s on libkrun (libkrun#888, the guest dentry's
    ``entry_timeout``). The supervisor renames the mirror over every tick, so a box polling it hit
    that gap and read "no posture": every switch at its default and no ``written`` stamp. link(2)
    looks its target up as a create does, which always asks the server, then fails (EEXIST, EXDEV
    or EPERM: a directory is never linked) and creates nothing: the git shim's ``ln -dT / <name>``
    (``fy_relookup``). What remains is the host replacing the file during the read itself."""
    try:
        os.link("/", path)
    except OSError:
        pass


def _generation_of(raw: dict) -> int:
    """The posture's generation in a parsed posture file or mirror: a count every posture write
    (:func:`set_mode`) moves on by one, so a record of what the supervisor applied can say WHICH
    flip it acknowledges, not just which level (``supervisor.applied_record``). 0 before the first
    write, and for anything that isn't a whole number (the mirror is box-writable)."""
    value = raw.get("generation")
    return value if type(value) is int else 0


def generation() -> int:
    """This worktree's posture generation, from the authoritative file. Host only."""
    return _generation_of(_load(config.mode_file()))


def read(apply_expiry: bool = True, settle: bool = True) -> dict:
    """Current posture from the right source for where we run.

    Returns {"mode": {axis: value}, "expires": {axis: iso}, "written": iso|None,
    "daemons": {...}|None, "source": str}. With apply_expiry, a lapsed TTL reads as
    off, and a switch that can't work without it as lowered too (:func:`settle_incoherent`):
    what the supervisor writes back, so nothing reading meanwhile (`fy up` rendering the stack)
    sees a mode the supervisor won't write. ``settle=False`` leaves that to the caller
    (:func:`set_mode`, whose own updates may be what a stranded switch needs).
    """
    if in_box():
        src = config.mirror_file()
        _relookup(src)
    else:
        src = config.mode_file()
    raw = _load(src)
    rungs = axes()
    defaults = axis_defaults()
    # Unknown axes in the file (e.g. a renamed axis's stale key) are simply ignored; unset or
    # invalid values read as the axis's own default rung (rung 0 — not always "off").
    mode = {axis: raw.get(axis, defaults[axis]) for axis in rungs}
    for axis, value in mode.items():
        if value not in rungs[axis]:
            mode[axis] = defaults[axis]
    expires = {a: t for a, t in (raw.get("expires") or {}).items() if a in rungs}
    if apply_expiry:
        lapsed = False
        for axis, iso in list(expires.items()):
            exp = _parse(iso)
            if exp is None or exp <= now():
                mode[axis] = defaults[axis]
                del expires[axis]
                lapsed = True
        if lapsed and settle:
            mode.update(settle_incoherent(mode))
    return {
        "mode": mode,
        "expires": expires,
        "written": raw.get("written"),
        "daemons": raw.get("daemons"),
        "capabilities": raw.get("capabilities"),  # box mirror only; the host reads the state file
        "stack_lapse": raw.get("stack_lapse"),  # box mirror only; see stack_lapse()
        "applied": raw.get("applied"),  # box mirror only; the host reads applied()
        "generation": _generation_of(raw),
        "source": str(src),
    }


def write_mirror(
    mode: dict,
    expires: dict,
    daemons: dict | None,
    capabilities: dict | None = None,
    generation: int | None = None,
) -> None:
    """The informational copy on the shared mount, for box sessions. Host only. ``capabilities``
    is the supervisor's probe results for THIS worktree (axis → {ok, detail, checked}) so an
    in-box ``fy mode`` can render a DEGRADED axis; callers without probe results (``fy mode``
    itself) pass None and the mirror simply carries no capability claim until the next tick.
    ``generation`` is that of ``mode``, read with it: what a launch names as the flip it waits
    for (box._await_proxy)."""
    payload = {**mode, "expires": expires, "written": _iso(now()), "daemons": daemons or {}}
    if capabilities is not None:
        payload["capabilities"] = capabilities
    if generation is not None:
        payload["generation"] = generation
    # A COPY of the host's record of a lapse the running stack hasn't caught up with, so the box's
    # `fy doctor` can say it too. The host never reads it back from here (stack_lapse).
    if lapse := _load(config.stack_lapse_file()):
        payload["stack_lapse"] = lapse
    # Likewise a COPY of what the supervisor has applied, so a launch can wait for a flip to reach
    # the proxy (box._await_proxy). `fy mode` copies the record as it stands: the levels it just
    # set aren't applied until the supervisor says so.
    if record := _load(config.applied_file()):
        payload["applied"] = record
    # On the mount: never through a symlink the box planted there (mountwrite).
    data = (json.dumps(payload, indent=2) + "\n").encode()
    mountwrite.write_file(config.mirror_file(), data, within=config.repo_root())


def applied() -> dict | None:
    """What the supervisor has applied for this worktree (``supervisor.applied_record``):
    ``{"mode": {switch: level}, "generation": {switch: n}}``, or None before its first record (or
    for a file that isn't one). Host only: read from the host's state dir, never from the mirror
    the box can write."""
    raw = _load(config.applied_file())
    record = raw if isinstance(raw, dict) else {}
    levels, generations = record.get("mode"), record.get("generation")
    if not isinstance(levels, dict) or not isinstance(generations, dict):
        return None
    return {"mode": levels, "generation": generations}


def write_applied(record: dict) -> bool:
    """Store ``record`` as what is applied, when it differs from the stored one; True when it
    wrote. ``at`` is when it took effect, so an unchanged tick leaves the file alone. The
    supervisor's, once per tick; host only."""
    if applied() == record:
        return False
    path = config.applied_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({**record, "at": _iso(now())}, indent=2) + "\n")
    os.replace(tmp, path)
    return True


def missing_secrets(updates: dict[str, str]) -> list:
    """The host-side secrets the posture ``updates`` would produce needs and host.env lacks —
    asked of the PROSPECTIVE mode, before anything is written. The secret is consumed by the
    supervisor's proxy (which reloads host.env every tick), not the box, so the moment to ask
    for it is the posture change, whichever door it comes through: `fy mode …` prompts on a TTY,
    the TUI raises a modal, and `fy box up` re-checks the current posture as the backstop.
    Presence only, never provenance — see :class:`foldyard.plugins.Secret`."""
    from . import keyless

    mode = {**read(apply_expiry=True)["mode"], **updates}
    host_env = config.host_env_file()
    return [s for s in registry().secrets(mode) if not keyless.host_env_has(host_env, s.var)]


# Axes that existed and were removed, with what replaced them — so a habit, a script or an old
# doc naming one gets the answer instead of "unknown axis". A stale key in the state file is
# already ignored by `read`; this is only for the doors an operator types into.
RETIRED_AXES = {
    "capture": (
        "the proxy always decrypts + logs now, except the trusted `[proxy] passthrough` hosts "
        "(ADR-0029). Nothing to switch on."
    ),
    "github": (
        "GitHub is `[[inject]]` rows now (ADR-0031): a `github-app` row is its own off/on switch, "
        "and the old `user` level is a `gh-cli` row with `emergency = true`. `fy mode` lists the "
        "switches this project has."
    ),
}
# Levels of a retired switch whose NAME a consumer's `[[inject]]` row has since taken (the
# github-app row is conventionally `switch = "github"`): the switch is real again, so only the old
# levels are answered — with what replaced them rather than just the valid list.
RETIRED_LEVELS = {
    ("github", level): (
        "was the github plugin's level (ADR-0031): the App is `github=on`, and your own token is "
        "a `gh-cli` row's emergency switch (`fy mode` lists it — e.g. github-user=on)"
    )
    for level in ("app", "user")
}


def validate_updates(updates: dict[str, str]) -> None:
    """Refuse an unknown axis or rung. Shared by :func:`set_mode` and the doors that do work
    BEFORE it (the CLI's secret prompt), so a typo never stores a paste and then fails. A RETIRED
    name only answers as retired while no current switch has taken it."""
    rungs = axes()
    for axis, value in updates.items():
        if axis not in rungs and axis in RETIRED_AXES:
            raise SystemExit(f"✗ the {axis!r} switch was removed — {RETIRED_AXES[axis]}")
        if axis not in rungs:
            raise SystemExit(f"✗ unknown switch {axis!r} (have: {', '.join(rungs)})")
        if value not in rungs[axis] and (axis, value) in RETIRED_LEVELS:
            raise SystemExit(f"✗ {axis}={value} {RETIRED_LEVELS[(axis, value)]}")
        if value not in rungs[axis]:
            raise SystemExit(f"✗ {axis} mode {value!r} (have: {', '.join(rungs[axis])})")


def set_mode(
    updates: dict[str, str],
    ttl: int | None = None,
    force: bool = False,
    reconcile: bool = True,
    reconcile_sink: Callable[[str], None] | None = None,
) -> dict:
    """Apply axis updates to the authoritative file (+ mirror). Host only.

    ``force`` downgrades coherence ERRORS to printed warnings and applies anyway — for callers
    that must never be refused (the supervisor's TTL expiry is a de-escalation; the dependent
    axis it strands is surfaced by ``fy mode`` and blocks the NEXT interactive set instead).

    ``reconcile_sink`` routes the stack-profile reconcile's output (the TUI passes a log-pane sink
    so compose output doesn't bleed over the Textual UI; default None → stderr)."""
    if in_box():
        raise SystemExit(
            "✗ mode changes only happen on your computer: the box must not escalate its own mode "
            "(the authoritative file lives in your home directory, outside the shared mount)."
        )
    validate_updates(updates)
    # One posture write at a time, across processes (`fy mode`, the TUI, the supervisor's
    # expiry): each reads what the last wrote, so none undoes another's change and each moves
    # the generation on by one. The stack reconcile stays outside the lock, being slow.
    with _posture_lock():
        mode, expires, prev_posture = _write_posture(updates, ttl, force)
    new_posture = posture_signature(mode)
    # set_mode is the single host-side choke point every posture change routes through (CLI + TUI +
    # the supervisor's TTL expiry), so it's where the running stack is reconciled to the new
    # posture — whenever the posture SIGNATURE (derived env incl. COMPOSE_PROFILES, plus the
    # overlay -f list) changed: profile toggles (gcp=off→logs adds the metadata emulator) AND
    # overlay/env-only changes (llm=off→record flips TANGIBLE_LLM_MODE) both count. Best-effort +
    # already-up-only; see stack.reconcile_posture. `reconcile=False` lets the TUI apply the file
    # FIRST (instant button highlight) then run the slow compose reconcile off the UI thread via
    # `reconcile_stack`. The supervisor's expiry passes it too, and never reconciles: compose in
    # the tick can outlast the heartbeat, so it records the lapse instead (record_stack_lapse).
    if reconcile:
        reconcile_stack(prev_posture, new_posture, sink=reconcile_sink)
    return {
        "mode": mode,
        "expires": expires,
        "prev_posture": prev_posture,
        "new_posture": new_posture,
        # kept for display convenience (the TUI's notify line)
        "prev_profiles": prev_posture["env"].get("COMPOSE_PROFILES", ""),
        "new_profiles": new_posture["env"].get("COMPOSE_PROFILES", ""),
    }


def _write_posture(
    updates: dict[str, str], ttl: int | None, force: bool
) -> tuple[dict, dict, dict]:
    """:func:`set_mode`'s read, change and write of the posture file (+ mirror), under
    :func:`_posture_lock`. Returns the new mode and expiries, and the posture signature as
    written before."""
    emergency_rungs = emergency()

    state = read(apply_expiry=True, settle=False)
    mode, expires = state["mode"], state["expires"]
    written = read(apply_expiry=False)
    lapsed = written["expires"].keys() - expires.keys()
    # The "before" is the file AS WRITTEN, a lapsed level included: until something reconciles
    # it, the running stack still has what that level set up, and the supervisor's expiry writes
    # the lapse back without reconciling. So a change made after a lapse reconciles the lapsed
    # switch too, and the expiry itself sees the change it made.
    prev_posture = posture_signature(written["mode"])
    for axis, value in updates.items():
        mode[axis] = value
        if value in emergency_rungs.get(axis, ()):  # plugin-declared emergency rungs carry a TTL
            expires[axis] = _iso(now() + timedelta(seconds=ttl or DEFAULT_TTL))
        else:
            expires.pop(axis, None)
    # A lapse the supervisor hasn't written back yet: lower what it strands, as the expiry would,
    # but only after this command's updates (renewing the level keeps what needs it), never a
    # switch it sets, and saying so.
    if lapsed:
        for axis, value in settle_incoherent(mode, keep=updates).items():
            print(
                f"⚠ {printable(axis)}={printable(str(mode[axis]))} lowered to "
                f"{printable(value)}: a time limit ran out on what it needs",
                file=sys.stderr,
            )
            mode[axis] = value
            expires.pop(axis, None)

    # Coherence gate (plugin mode_issues, on the FULL prospective mode): an "error" combination
    # cannot function (e.g. llm=record without the identity it consumes), so refuse it — the
    # message carries the complete `fy mode a=x b=y` fix, and updates apply atomically, so a
    # de-escalation is never trapped (include the dependent axes in one command). "warn" rows
    # print (stderr) but the mode still applies.
    issues = registry().mode_issues(mode)
    errors = [msg for sev, msg in issues if sev == "error"]
    if errors and not force:
        raise SystemExit("✗ refusing an incoherent mode:\n  " + "\n  ".join(errors))
    for msg in errors:  # force: applied anyway, but say what's broken
        print(f"⚠ {msg}", file=sys.stderr)
    for sev, msg in issues:
        if sev == "warn":
            print(f"⚠ {msg}", file=sys.stderr)

    auth_file = config.mode_file()
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    # Every write moves the generation on, so the supervisor's record can say which flip it has
    # applied, and a launch never mistakes an earlier flip's record for this one's.
    generation = state["generation"] + 1
    auth_file.write_text(
        json.dumps({**mode, "expires": expires, "generation": generation}, indent=2) + "\n"
    )
    # Refresh an existing mirror, but CREATE one only while this checkout's box is up: `fy mode`
    # (and the supervisor's TTL expiry, which lands here) against a fully-down project must not
    # re-dirty a clean checkout — the supervisor seeds the mirror within a tick of a box-up.
    if config.mirror_file().exists() or config.active_worktree() in up_worktrees():
        write_mirror(mode, expires, daemon_status(mode), generation=generation)
    return mode, expires, prev_posture


@contextlib.contextmanager
def _posture_lock() -> Iterator[None]:
    """Held around :func:`_write_posture` and nothing slower. Its own lock file beside the
    posture file, so it never meets :func:`_lapse_lock`. Host only."""
    path = config.mode_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def posture_signature(mode: dict) -> dict:
    """Everything about a posture that shapes the RUNNING stack's compose config: the derived
    env (COMPOSE_PROFILES + the mode_env compose interpolates into service definitions) and the
    overlay ``-f`` list. The reconcile compares two of these to decide whether an already-up
    stack must be re-upped — comparing COMPOSE_PROFILES alone missed overlay/env-only posture
    changes (e.g. llm=off→record adds compose.llm.yml with no profile change)."""
    return {"env": derive_env(mode), "overlays": registry().compose_overlays(mode)}


def reconcile_stack(
    prev_posture: dict, new_posture: dict, sink: Callable[[str], None] | None = None
) -> bool:
    """Reconcile the running stack to a posture signature (see ``posture_signature``). Split out
    of set_mode so the TUI can apply the mode file synchronously (instant feedback) and run this
    — the slow compose subprocess — in a worker thread with a log-pane sink. Returns False when
    the compose run itself failed (the TUI surfaces that); True otherwise (incl. no-op paths).
    Routed through the stack SCOPE (reconcile.StackScope — the scope inventory), which
    delegates to stack.reconcile_posture. Lazy import: reconcile imports devmode."""
    from . import reconcile as reconcile_mod

    return reconcile_mod.StackScope().reconcile(
        prev_posture, new_posture, cfg=config.current(), sink=sink
    )


def settle_incoherent(mode: dict, keep: Collection[str] = ()) -> dict[str, str]:
    """Extra axis→default flips that make ``mode`` coherent — the expiry cascade (proposal E).

    TTL expiry is a forced de-escalation that must never be refused, but reverting one axis can
    strand a dependent one on a ``mode_issues`` *error* combination (a rung that can only fail
    without the identity it consumes). Rather than leave the stranded axis erroring until the
    next interactive ``fy mode``, settle: greedily flip non-default axes to their default while
    each flip strictly reduces the error count. Downgrades only — settling never raises a rung —
    so the worst case is "everything at rest", and an emergency lapse always lands on a posture
    that WORKS offline. Plugin-agnostic on purpose: it needs no structured dependency
    declaration, just the existing ``mode_issues`` gate, so any future axis participates for
    free. Returns only the extra flips (not the whole mode); {} when already coherent or when no
    single downgrade helps (then ``fy mode`` keeps surfacing the error, as before).

    Two switches whose injection rules overlap are left alone. An expiry only turns switches off,
    so it never creates an overlap, and resolving one it finds would mean picking which credential
    survives by declaration order, the same accident the overlap check exists to remove. The proxy
    injects neither side meanwhile (``Registry.injecting_rules``) and the operator decides.

    ``keep``: switches never lowered (the ones a `fy mode` command sets itself)."""

    def _errors(m: dict) -> list[str]:
        return [msg for sev, msg in registry().mode_issues(m, overlaps=False) if sev == "error"]

    flips: dict[str, str] = {}
    current = dict(mode)
    defaults = axis_defaults()
    while errors := _errors(current):
        for axis, default in defaults.items():
            if axis in keep or current.get(axis, default) == default:
                continue
            trial = {**current, axis: default}
            if len(_errors(trial)) < len(errors):
                current = trial
                flips[axis] = default
                break
        else:
            # No SINGLE downgrade reduces the errors — a combination may only clear together
            # (two dependent axes whose error mentions both). Coordinated fallback: try
            # everything-at-rest; if THAT is coherent, settle every non-default axis down.
            # Still downgrade-only; if even all-defaults errors (a plugin's unconditional
            # error), leave the posture visible rather than thrash.
            all_default = {**defaults, **{a: current[a] for a in keep if a in current}}
            if not _errors(all_default):
                flips.update(
                    {a: d for a, d in all_default.items() if current.get(a, d) != d},
                )
            break
    return flips


# ── daemons (what `fy host` must run for a mode) ─────────────────────────────────


def desired_daemons(mode: dict) -> dict[str, dict]:
    """name → spec for every host daemon this mode demands (merged across plugins)."""
    return registry().desired_daemons(mode)


def capability_probes(mode: dict) -> list:
    """The plugin capability probes this mode activates (merged across plugins) — run by the
    supervisor each tick (due ones only); see plugins.CapabilityProbe."""
    return registry().capability_probes(mode)


def read_capabilities() -> dict:
    """The supervisor's published probe results, worktree-keyed (``""`` = main):
    {wt: {axis: {ok, detail, checked}}}. Host side reads the project state file; in the box the
    per-worktree mirror carries this worktree's slice (see ``read()``), so callers there should
    prefer ``read()["capabilities"]``. Missing/unreadable = {} (no claim either way)."""
    return _load(config.capabilities_file())


def scope_summary(axis: str) -> str:
    """What ``axis``'s credential was last probed to grant, and how long ago, as one line
    (:mod:`foldyard.credscope`, ADR-0031), or ``""`` — a switch whose kind reads no scope, one not
    probed yet, or the box, which can't read the host's record. Offline: the supervisor's record,
    never the provider."""
    from . import credscope
    from .plugins.kinds import scope_identity

    if in_box():
        return ""
    for spec in config.inject_specs():
        if spec.get("switch") == axis:
            identity = scope_identity(spec)
            record = credscope.last(axis, identity) if identity else None
            if record is None:
                return ""
            return f"{credscope.summary(record)} ({credscope.freshness(record, now())})"
    return ""


def degraded_capabilities(mode: dict | None = None) -> list[tuple[str, str]]:
    """``(axis, detail)`` for every ACTIVE (non-default) axis whose probed capability is
    failing — the claim ``fy mode`` renders as ⚠ DEGRADED, packaged for verbs like ``fy up``
    that should not finish silently under a lapsed credential chain. Reads this worktree's
    slice from whichever tier is local (host: the state file; box: the mirror). Best-effort:
    a missing file/entry is "no claim", never a warning."""
    state = read()
    if mode is None:
        mode = dict(state["mode"])
    if in_box():
        capabilities = state.get("capabilities") or {}
    else:
        capabilities = read_capabilities().get(config.active_worktree(), {})
    defaults = axis_defaults()
    out: list[tuple[str, str]] = []
    for axis, value in mode.items():
        cap = capabilities.get(axis)
        if value != defaults.get(axis) and isinstance(cap, dict) and not cap.get("ok"):
            out.append((axis, str(cap.get("detail") or "capability probe failing")))
    return out


def probe(port: int, host: str | None = None) -> bool:
    # In-box, host daemon ports are probed at the guest→host address (config.host_alias: the Lima
    # host gateway IP).
    host = host or (config.host_alias() if in_box() else "127.0.0.1")
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


# A supervisor whose heartbeat is older than this is not ticking (wedged or dead): the launch
# paths bounce it, and any claim it published — a blocked daemon — lapses with it.
HEARTBEAT_STALE_SECONDS = 30.0


def heartbeat_age() -> float | None:
    """Seconds since the supervisor last stamped its PROJECT-shared heartbeat (once per tick) —
    or None when unknowable (no stamp yet / unreadable)."""
    try:
        stamp = _parse(config.heartbeat_file().read_text().strip())
    except OSError:
        return None
    if stamp is None:
        return None
    return (now() - stamp).total_seconds()


def blocked_daemons() -> dict[str, dict]:
    """The daemons the supervisor's spawn gates are holding back, ``{name: {reason, since}}``
    (``config.blocked_daemons_file``) — host-side only, and only while a live supervisor stands
    behind the claim: past ``HEARTBEAT_STALE_SECONDS`` the file is a dead supervisor's memory,
    not a fact about the daemon, so it reads as no claim. Box sessions get the mirror's copy
    via ``daemon_status`` instead. Missing/unreadable = {}."""
    if in_box():
        return {}
    age = heartbeat_age()
    if age is None or age > HEARTBEAT_STALE_SECONDS:
        return {}
    raw = _load(config.blocked_daemons_file())
    return {name: entry for name, entry in raw.items() if isinstance(entry, dict)}


def supervisor_code_moved() -> bool:
    """Does the host supervisor say foldyard's code on disk is no longer what it runs
    (``code_moved`` in its readiness record, ``supervisor._check_code``)? Then it wants a
    `fy host restart`. Host-side only, and, as with :func:`blocked_daemons`, only while a live
    supervisor stands behind the claim. A record without the field (an older supervisor) is no."""
    if in_box():
        return False
    age = heartbeat_age()
    if age is None or age > HEARTBEAT_STALE_SECONDS:
        return False
    record = _load(config.supervisor_ready_file())
    return isinstance(record, dict) and record.get("code_moved") is True


def daemon_status(mode: dict) -> dict[str, dict]:
    """name → {label, port, up[, blocked]} for every daemon ``mode`` demands. ``up`` is a live
    connect to the port from here; ``blocked`` is the supervisor's published gate reason, which
    OUTRANKS ``up`` on every surface — the port answering is exactly the lie a foreign listener
    tells (the VS Code forwarder incident), and the gate's own text carries the fix."""
    blocked = blocked_daemons()
    out: dict[str, dict] = {}
    for name, spec in desired_daemons(mode).items():
        row = {"label": spec["label"], "port": spec["port"], "up": probe(spec["port"])}
        if name in blocked:
            row["blocked"] = str(blocked[name].get("reason") or "held back by a spawn gate")
        out[name] = row
    return out


# ── recipe env derivation ──────────────────────────────────────────────────────────


def derive_env(mode: dict) -> dict[str, str]:
    """Recipe defaults the current mode implies (merged across plugins). Emitted as
    `export K="${K:-v}"` so an explicitly exported variable always wins over the mode file."""
    return registry().derive_env(mode)


def env_defaults(mode: dict) -> dict[str, str]:
    """HOST-process env defaults this mode's plugins can derive from committed config (merged
    across plugins) — see ``plugins.Plugin.env_defaults``. The supervisor applies these via
    ``os.environ.setdefault`` each tick, before daemon `requires` gates and launch env are read."""
    return registry().env_defaults(mode)


# ── workspaces (main + worktrees) — feeds the TUI's left column ────────────────────


def _engine_env() -> dict[str, str]:
    """Ambient env + the machine backend's engine socket (``DOCKER_HOST``/``CONTAINER_HOST``), for
    the read-only engine probes in this module (:func:`workspaces`, :func:`up_worktrees`,
    :func:`_box_env_hint`) and ``reconcile``'s scopes. ``stack.resolve()`` exports the socket for
    the real verbs; these probes shell the engine directly, and bare they only worked on the
    retired podman backend, whose ``podman machine init`` registered itself as podman's default
    connection; lima does not, so a bare ``podman ps`` missed a running lima box and the TUI
    said "no devbox" while `fy box shell` (which resolves) attached fine. A preset DOCKER_HOST
    (in-box, or an operator override) wins; a backend that can't name a socket yet (no machine)
    degrades to the ambient env — the probe then fails exactly as before ("engine unreachable").
    Never ``machine.ensure()`` here: a 5s TUI refresh must not provision a VM."""
    env = dict(os.environ)
    if env.get("DOCKER_HOST"):
        return env
    try:
        from . import machine  # lazy — keep devmode importable without the VM tier
    except Exception:
        return env
    sock = machine.existing_socket()
    if sock is None:
        return env
    env["DOCKER_HOST"] = sock
    env["CONTAINER_HOST"] = sock
    return env


def _parse_labels(raw: str) -> dict[str, str]:
    """The ``{{json .Labels}}`` field of one ``ps`` row: a JSON object from podman, a
    ``k=v,k=v`` string from docker, ``null`` for a container with no labels.

    Docker's string is not reversible in general, and one value the reconciler depends on holds
    commas: ``com.docker.compose.project.config_files`` is the ``-f`` list joined by ``,``. So the
    split is on a comma FOLLOWED BY a key (``key=``, where a label key never contains ``,`` or
    ``=``), which keeps ``a.yml,b.yml`` whole; a value carrying ``,word=`` would still split, and
    nothing foldyard reads has that shape."""
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items()}
    if isinstance(value, str):
        parts = re.split(r",(?=[^,=]+=)", value)
        return dict(part.split("=", 1) for part in parts if "=" in part)
    return {}


def ps_labels(
    extra_args: list[str] | None = None, timeout: float = 5
) -> list[tuple[str, dict[str, str]]] | None:
    """``<engine> ps`` as ``(name, labels)`` per container — ``None`` when the engine is
    unreachable (the callers render that, never guess). ONE read-only probe shared by the
    workspace cards and the reconciler's stack tier.

    ``{{json .Labels}}``, deliberately NOT ``{{.Label "key"}}``: the per-key accessor is a
    template function podman's ps reporter only grew in 5.x — Ubuntu 24.04's podman 4.9.3 CLI
    answers ``can't evaluate field Label in type containers.psReporter``, and since a template
    error is a non-zero exit, every probe built on it read as "engine unreachable" on a Linux
    host while ``fy ps`` reached the VM fine (lima-host-e2e, 2026-09-17). ``.Labels`` exists on
    every podman and docker; :func:`_parse_labels` absorbs the two shapes."""
    try:
        out = subprocess.run(
            [
                config.engine(),
                "ps",
                *(extra_args or []),
                "--format",
                "{{.Names}}\t{{json .Labels}}",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_engine_env(),
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    rows = []
    for line in out.stdout.splitlines():
        if "\t" not in line:
            continue
        name, _, raw = line.partition("\t")
        rows.append((name, _parse_labels(raw)))
    return rows


def workspaces() -> list[dict]:
    """main + each worktree, with stack/devbox status from one engine call.

    Each entry: {name, path, project, registered, branch, app_port, containers (compose count,
    None if the engine is unreachable), devbox (bool)}. ``registered`` False = a checkout dir the
    host has no record of (:mod:`foldyard.worktree_registry`): shown, but not read.

    Anchored on the PRIMARY checkout (:func:`main_repo`), never ``config.repo_root()`` — the same
    anchor :func:`worktree_keys` uses, and for the same reason. Run from inside a worktree,
    ``repo_root()`` stops at THAT checkout's ``foldyard.toml``, so ``worktrees_root()`` resolved to
    a ``<worktree>-worktrees`` dir that doesn't exist: the list collapsed to one card labelled
    "main" whose path was the worktree, and no worktree could be seen or acted on from any worktree.
    The workspace SET is a property of the repo, not of where you happen to stand in it; where you
    stand picks the initial selection instead (:func:`current_workspace`).
    """
    repo = main_repo()
    wt_root = config.worktrees_root(repo)
    prefix = config.project_prefix()
    items: list[dict[str, Any]] = [
        {"name": "main", "path": str(repo), "project": prefix, "registered": True}
    ]
    if in_box():
        found = [(d.name, d) for d in sorted(wt_root.iterdir())] if wt_root.is_dir() else []
        found = [(n, d) for n, d in found if d.is_dir() and (d / ".git").exists()]
    else:
        # The host shows what it RECORDED (worktree_registry), at the recorded path; a checkout dir
        # it doesn't know is listed as such — and nothing (not even `git rev-parse`) runs in it.
        found = sorted(worktree_registry.checkouts(repo).items())
        for name in worktree_registry.unregistered(repo, wt_root):
            items.append(
                {"name": name, "path": str(wt_root / name), "project": f"{prefix}-{name}",
                 "registered": False, "branch": "", "app_port": None}
            )  # fmt: skip
    for name, d in found:
        items.append(
            {"name": name, "path": str(d), "project": f"{prefix}-{name}", "registered": True}
        )
    items[1:] = sorted(items[1:], key=lambda i: i["name"])
    rows = ps_labels(timeout=5)
    from . import worktree  # lazy: devmode is on the hot path

    listing = worktree._listing_once(repo, _CARD_GIT_TIMEOUT)  # one per refresh, not per card
    for item in items:
        wt = "" if item["name"] == "main" else item["name"]
        if item["registered"]:
            _describe_checkout(item, wt, listing)
        if rows is None:
            item["containers"] = None
            item["devbox"] = False
            continue
        item["containers"] = sum(
            1 for _, labels in rows if labels.get("com.docker.compose.project") == item["project"]
        )
        item["devbox"] = any(name == f"{item['project']}-devbox" for name, _ in rows)
    return items


# `fy tui` refreshes the cards on its event loop: no git asked for one may take longer than this.
_CARD_GIT_TIMEOUT = 3


def _describe_checkout(
    item: dict[str, Any], wt: str, listing: Callable[[], str | None] | None = None
) -> None:
    """A registered card's app port (from its adopted config) and branch: main's from git, a
    worktree's read from main's ``.git`` on your computer (``worktree._branch_shown``, sharing the
    refresh's ``listing``). Each git asked waits :data:`_CARD_GIT_TIMEOUT` at most."""
    try:
        with config.using(worktree_config(wt)):
            from . import stack  # lazy: devmode is on the hot path

            key = config.app_port_key()
            item["app_port"] = stack.worktree_port(key, wt) if key else None
    except Exception:
        # A worktree can temporarily contain an invalid/older foldyard.toml while switching
        # branches. Keep the card usable; the missing port makes the browser action explain
        # the config error when invoked rather than taking down the whole TUI refresh.
        item["app_port"] = None
    try:
        from . import worktree  # lazy: devmode is on the hot path

        path = Path(item["path"])
        item["branch"] = (
            worktree._branch_shown(main_repo(), path, listing=listing, timeout=_CARD_GIT_TIMEOUT)
            if wt
            else worktree._branch_of(path, timeout=_CARD_GIT_TIMEOUT)
        )
    except Exception:
        item["branch"] = ""


def main_repo() -> Path:
    """The MAIN checkout of the one ``fy`` is acting on (:func:`config.repo_root`) — git's common
    dir's parent, so it is main even when that checkout is a worktree, which is what
    ``FOLDYARD_REPO`` names when a consumer's recipe runs in one. Everything keyed "per project"
    anchors here — the worktree registry above all: ``fy worktree add`` records a worktree under
    main, so a lookup from inside the worktree must land on main too. Outside git, the checkout.
    A bound worktree config on your computer carries its main (``Config.main``): git there would
    read the ``.git`` file the box can write. Unbound on your computer, your computer's records
    say (``config.placement``), and git only where none does."""
    bound = config.bound_config()
    if bound is not None and bound.main is not None:
        return bound.main
    return _main_checkout(config.repo_root())


@lru_cache(maxsize=16)
def _main_checkout(root: Path) -> Path:
    """Memoized per checkout: hot paths (the supervisor tick, the TUI timer) ask repeatedly. Where
    your computer's records place ``root``, its main, and where they refuse, it says why and
    exits."""
    placed = config.placement(root)
    if placed is not None and placed.kind != "refused":
        return placed.main or root
    if placed is not None:
        print(placed.why, file=sys.stderr)
        raise SystemExit(1)
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return root
    common = out.stdout.strip()
    return Path(common).parent if out.returncode == 0 and common else root


# ── per-worktree reconcile set (the ONE supervisor serves N worktrees) ──────────────────


def worktree_keys() -> list[str]:
    """Every checkout the host may act on, as worktree keys (``""`` = the main checkout, then each
    worktree). The candidate set the supervisor + ``fy mode`` iterate; :func:`active_worktrees`
    narrows to the ones whose box is up.

    On the host that is the REGISTERED worktrees (:mod:`foldyard.worktree_registry`), never a
    listing of the worktrees root: that dir is box-writable, so a listing would let the box add
    checkouts — or symlinks to other checkouts — to what the supervisor reconciles. In the box
    (no host state, no secrets) the listing stays."""
    # Anchor on the PRIMARY checkout (main_repo), not config.repo_root(): a worktree-relative caller
    # (or a bound worktree config) makes repo_root() the active worktree, so worktrees_root() would
    # resolve to a bogus `<worktree>-worktrees` instead of the real sibling-worktrees dir.
    main = main_repo()
    if not in_box():
        return ["", *sorted(worktree_registry.checkouts(main))]
    keys = [""]
    wt_root = config.worktrees_root(main)
    if wt_root.is_dir():
        for d in sorted(wt_root.iterdir()):
            if d.is_dir() and (d / ".git").exists():
                keys.append(d.name)
    return keys


def current_workspace() -> str:
    """The workspace NAME (``"main"``, else a worktree's name) of the checkout ``fy`` was invoked
    from — the row the TUI opens on, so standing in a worktree selects that worktree's card instead
    of making you hunt for it in a list that now shows all of them.

    ``WORKTREE`` wins, else it's inferred from CWD via the SAME rule every stack/box verb uses
    (:func:`~foldyard.stack._active_worktree`) — so the TUI opens on the checkout a bare ``fy up``
    here would act on. Falls back to ``"main"`` when CWD is outside every checkout; a name with no
    card (a worktree dir git no longer tracks) is the caller's to resolve against the list it
    actually rendered.

    ``SystemExit`` is caught beside ``Exception`` (as ``cli``'s worktree pin does): that is what
    ``stack.main_repo`` raises from a non-git dir, and it is not an ``Exception`` — picking a
    default row must never be the thing that takes the TUI down.
    """
    from . import stack

    try:
        return stack._active_worktree(config.worktrees_root(main_repo())) or "main"
    except (Exception, SystemExit):
        return "main"


def up_worktrees() -> list[str]:
    """Worktree keys (``""`` = main) whose dev box is ACTUALLY up right now — [] when none is
    (or the engine is unreachable: a stopped/deleted machine has no up boxes by definition).
    One engine ``ps``. This is the set whose repo mirrors the supervisor may write; see
    :func:`active_worktrees` for the daemon-serving set, which keeps a main fallback."""
    prefix = config.project_prefix()
    # Mirror stack._context's PODMAN_PROJECT sanitization: worktree names can contain slashes
    # (e.g. a branch-derived name), which podman project/container names can't — keep this in
    # sync with the same replace() there so the two never compute different project names for
    # the same worktree.
    proj = {
        wt: (prefix if not wt else f"{prefix}-{wt.replace('/', '-')}") for wt in worktree_keys()
    }
    try:
        out = subprocess.run(
            [config.engine(), "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=5,
            env=_engine_env(),
        )
        if out.returncode != 0:
            return []
        names = set(out.stdout.split())
    except Exception:
        return []
    return [wt for wt, p in proj.items() if f"{p}-devbox" in names]


def launching_worktrees() -> set[str]:
    """Registered worktrees a host launch is bringing up right now (``config.launches_dir``: one
    marker per launching process, written by ``supervisor._mark_launch``). The launcher holds a
    lock on its marker for its whole life, and the kernel releases it however that ends — so a
    marker whose lock is free is a dead launcher's, swept here. Never judged by pid: a SIGKILLed
    launcher runs no cleanup, and its pid may already be another process's. The registry bounds
    the set — a marker never adds a checkout the host doesn't know."""
    out: set[str] = set()
    try:
        markers = list(config.launches_dir().glob("*.json"))
    except OSError:
        return out
    known = set(worktree_keys()) if markers else set()
    for marker in markers:
        try:
            fd = os.open(marker, os.O_RDONLY)
        except OSError:
            continue  # gone since the listing
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            pass  # held: its launcher is alive
        else:
            # Only the file we probed: a second launch in one process (same pid, same name)
            # renames its locked marker over this one BEFORE it releases the old lock, so by the
            # time ours succeeds the name may already be the live launcher's.
            try:
                if os.path.samestat(os.fstat(fd), os.stat(marker)):
                    marker.unlink(missing_ok=True)
            except OSError:
                pass  # gone already
            continue
        finally:
            os.close(fd)  # releases our probe lock, if we took it
        data = _load(marker)
        wt = data.get("worktree") if isinstance(data, dict) else None
        if isinstance(wt, str) and wt in known:
            out.add(wt)
    return out


def active_worktrees(up: list[str] | None = None) -> list[str]:
    """The set the one supervisor reconciles DAEMONS for: every worktree whose dev box is ``up``
    (:func:`up_worktrees` unless given; a posture change must never START a heavy stack, so only
    up boxes count — ADR-0016 guardrail) plus any a host launch is bringing up
    (:func:`launching_worktrees`) together with main, whose proxy port every image build goes
    through (``proxy.build_proxy_url``). Falls back to ``[""]`` (main) when that's empty or the
    engine is unreachable, so a box coming up always finds a live proxy + its CA. The fallback
    is daemon-only: mirror writes key on :func:`up_worktrees`, so an idle supervisor never
    keeps re-dropping ``.dev-mode.json`` into a checkout nothing is reading."""
    up = up_worktrees() if up is None else up
    launching = launching_worktrees()
    if launching:
        launching.add("")
    return list(dict.fromkeys([*up, *sorted(launching)])) or [""]


def worktree_config(wt: str) -> config.Config:
    """A resolved :class:`~foldyard.config.Config` for worktree ``wt`` (``""`` = main): repo_root
    is that checkout (so its mirror + ``dev_vm_dir`` resolve there) and ``worktree=wt`` (so its
    posture file, logs, and daemon ports all key on it). Bind it (``with config.using(…)``) to
    read/reconcile that worktree's posture.

    The TOML is that checkout's **adopted** copy, not its working tree (:func:`configpin.effective`)
    — this is the funnel every host-side consumer of a worktree's config goes through (the
    supervisor's reconcile loop, the TUI, ``fy state``), so pinning it here is what keeps a repo
    edit from reaching the host's credential daemons unattended. In the box, and before anything has
    been adopted, it falls back to the working tree exactly as before."""
    if not wt:
        bound = config.bound_config()
        if bound is not None and bound.worktree == "" and not os.environ.get("WORKTREE"):
            return bound
        cfg = config.resolve(worktree="", repo=main_repo())
        if in_box():  # named as your computer names it, from what it baked into the box
            cfg = dataclasses.replace(cfg, identity=config._baked_identity() or {})
        return configpin.effective(cfg)
    # Same primary-anchor as worktree_keys(): the sibling path must key off main_repo, not the
    # (possibly worktree) active checkout, or a bound-config caller resolves the wrong dir.
    main = main_repo()
    # Every worktree is in main's project: its state dir, port band and machine are main's, whatever
    # its own config declares, adopted or not (config.worktree_identity) — in a box too, so the
    # box names its stack as your computer does.
    identity = config.worktree_identity(main)
    if in_box():
        cfg = config.resolve(worktree=wt, repo=config.worktrees_root(main) / wt)
        return configpin.effective(dataclasses.replace(cfg, identity=identity))
    path = worktree_registry.checkouts(main).get(wt)
    if path is None:
        # Not a worktree the host recorded: read NOTHING from it. Resolving its path would follow a
        # box-made symlink to another checkout — and hand this worktree that checkout's adoption.
        return config.Config(
            repo_root=config.worktrees_root(main) / wt,
            worktree=wt,
            toml={},
            identity=identity,
            main=main,
        )
    # Its main is the one whose registry it's in: never asked of git there (Config.main). Nothing
    # adopted for it: an empty config — it runs nothing, but it is still the project's worktree.
    cfg = config.resolve(worktree=wt, repo=path)
    return configpin.effective(dataclasses.replace(cfg, identity=identity, main=main))


def branches() -> list[str]:
    """Existing branch names (local + remote, origin/ stripped, deduped) for the
    new-worktree picker. Local first, then remote-only ones, each group sorted."""
    repo = main_repo()
    try:
        out = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "for-each-ref",
                "--format=%(refname:short)",
                "refs/heads",
                "refs/remotes",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return []
    local, remote = [], []
    for ref in out.stdout.split():
        if ref.startswith("origin/"):
            name = ref[len("origin/") :]
            if name != "HEAD":
                remote.append(name)
        else:
            local.append(ref)
    seen, ordered = set(), []
    for name in sorted(local) + sorted(remote):
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def _decode(chunk: bytes | str | None) -> str:
    """A subprocess stream as text — the bytes `TimeoutExpired` carries, or an already-decoded
    stream, or None when nothing was captured."""
    if chunk is None:
        return ""
    return chunk.decode(errors="replace") if isinstance(chunk, bytes) else chunk


def _fy(args: list[str], timeout: float = 60, env_extra: dict | None = None) -> tuple[int, str]:
    """Run a `foldyard` (≡ `fy`) verb from the repo root (host only). Returns (rc, combined
    out). `env_extra` overlays the process env (e.g. WORKTREE=<name> to target a worktree).
    The full output is kept — in the command log (Doctor pane) and the durable actions log —
    because the TUI only toasts the last line, and a teardown that misbehaves is otherwise
    untraceable after the fact."""
    try:
        env = {**os.environ, **(env_extra or {})}
        out = subprocess.run(
            ["foldyard", *args],
            cwd=str(main_repo()),
            # stdin CLOSED. The TUI calls these while Textual owns the terminal in raw mode, and
            # an inherited stdin is still a TTY — so a verb that gates on `sys.stdin.isatty()`
            # (configpin.gate, on every launch verb) decides it may prompt, then blocks on an
            # `input()` nobody can see or answer, wedging `fy box up` from the TUI. Closed, the
            # gate correctly reads "no terminal here" and returns its actionable error instead.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        rc, output = out.returncode, _strip_ansi((out.stdout + out.stderr).strip())
    except subprocess.TimeoutExpired as e:
        # The partial output says WHERE the verb stuck — keep it. subprocess attaches it to the
        # exception as raw bytes (or None), per stream, even under text=True.
        partial = _strip_ansi((_decode(e.stdout) + _decode(e.stderr)).strip())
        note = f"timed out after {timeout:g}s"
        rc, output = 124, f"{partial}\n{note}" if partial else note
    except Exception as e:
        rc, output = 127, str(e)
    shown = [f"{k}={v}" for k, v in (env_extra or {}).items() if v] + ["foldyard", *args]
    _record_cmd(" ".join(shown), rc, output, kind="action")
    return rc, output


def create_worktree(name: str, branch: str) -> tuple[int, str]:
    """Shell out to `fy worktree add` (host only — it touches git + the machine).
    Returns (returncode, combined output). `name` is the worktree dir name."""
    if not name:
        return 1, "empty worktree name"
    return _fy(["worktree", "add", name, *([branch] if branch else [])], timeout=180)


def remove_worktree(name: str) -> tuple[int, str]:
    """Shell out to `fy worktree remove <name> --yes` (host only): tear down the worktree's dev box
    + stack (compose down + drop its volumes), archive its Claude transcripts, then git-remove the
    checkout. `--yes` skips the CLI's own prompt — the TUI shows its own confirmation first. The
    box+stack teardown is the slow part, so allow a generous timeout. Returns (rc, combined out)."""
    if not name or name == "main":
        return 1, "refusing to remove the main checkout"
    return _fy(["worktree", "remove", name, "--yes"], timeout=300)


def open_code(name: str) -> tuple[int, str]:
    """Open VS Code on a workspace via `fy code` (host only). `main` runs it at the repo
    root; a worktree targets it with `WORKTREE=<name> fy code`."""
    env_extra = {"WORKTREE": "" if name == "main" else name}
    return _fy(["code"], timeout=60, env_extra=env_extra)


def open_browser(name: str) -> tuple[int, str]:
    """Open a workspace's localhost app via ``fy open`` (host only)."""
    env_extra = {"WORKTREE": "" if name == "main" else name}
    return _fy(["open"], timeout=60, env_extra=env_extra)


def box_up(name: str) -> tuple[int, str]:
    """Create + start a workspace's dev box via `fy box up` (host only). The first run on a
    fresh image builds + warms deps, so allow a generous timeout."""
    env_extra = {"WORKTREE": "" if name == "main" else name}
    return _fy(["box", "up"], timeout=600, env_extra=env_extra)


def box_down(name: str) -> tuple[int, str]:
    """Stop + remove a workspace's dev box via `fy box down` (host only; login/CLI volumes
    are kept — that's `fy box down`'s own contract)."""
    env_extra = {"WORKTREE": "" if name == "main" else name}
    return _fy(["box", "down"], timeout=120, env_extra=env_extra)


def box_recreate(name: str) -> tuple[int, str]:
    """Recreate a workspace's dev box via `fy box recreate` (host only). ``--yes``: the TUI asked
    about the agents it ends before calling this. A create, so `box_up`'s timeout."""
    env_extra = {"WORKTREE": "" if name == "main" else name}
    return _fy(["box", "recreate", "--yes"], timeout=600, env_extra=env_extra)


def machine_state() -> str:
    """The rootless machine's state: 'running' | 'stopped' | 'unknown' (via the active
    backend — podman or Lima)."""
    return _BACKEND.state(PODMAN_MACHINE) or "unknown"


def machine_toggle() -> tuple[int, str]:
    """Start the machine if stopped, stop it if running (host only). Returns (rc, combined
    output). No-op with a clear message if the state is unknown. Uses the active backend's
    start/stop commands so the TUI still surfaces their raw output."""
    state = machine_state()
    if state == "running":
        return _run(_BACKEND.stop_argv(PODMAN_MACHINE), timeout=60)
    if state in ("stopped", "unknown"):
        return _run(_BACKEND.start_argv(PODMAN_MACHINE), timeout=180)
    return 1, f"machine state {state!r} — not toggling (run {_BACKEND.cli} machine ls)"


# ── doctor — "what can I even grant from here?" setup checks ───────────────────────


def _which(cmd: str) -> bool:
    from shutil import which

    return which(cmd) is not None


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _strip_ansi(text: str) -> str:
    """Drop terminal control sequences. gcloud (and friends) colour their output even
    when not on a tty; the raw ESC[…m bytes corrupt any downstream markup/parsing."""
    return _ANSI_RE.sub("", text)


# Ring buffer of subprocess calls (command + rc + captured output) so the TUI's Doctor
# tab can show what ran in the background. Two kinds: "doctor" probes, reset per doctor run
# via cmd_log_reset(), and "action" entries (the workspace verbs `_fy` runs), which survive
# the reset so a just-run teardown stays visible when you open the tab to look for it.
_CMD_LOG: list[dict] = []
_CMD_LOG_MAX = 200


def cmd_log_reset() -> None:
    _CMD_LOG[:] = [e for e in _CMD_LOG if e.get("kind") == "action"]


def cmd_log() -> list[dict]:
    return list(_CMD_LOG)


def actions_log_file() -> Path:
    """Durable copy of every `_fy` action (command, rc, full output). Project-shared under
    ``state_dir`` next to the supervisor log — NOT per-worktree, since the action may be the one
    deleting that worktree's posture dir."""
    return config.state_dir() / "tui-actions.log"


def _record_cmd(cmd_str: str, rc: int, output: str, kind: str) -> None:
    logged = _redact_for_log(cmd_str, rc, output)
    _CMD_LOG.append({"cmd": cmd_str, "rc": rc, "out": logged, "kind": kind})
    del _CMD_LOG[:-_CMD_LOG_MAX]
    if kind != "action":
        return
    try:  # best-effort: the action already ran, a log write must never turn it into a failure
        body = "".join(f"    {line}\n" for line in logged.splitlines())
        path = actions_log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(f"{_iso(now())} $ {cmd_str}  (rc={rc})\n{body}")
    except OSError:
        pass


# Commands whose SUCCESSFUL output is a credential (token / PEM). We still log the
# command and its rc, but never the secret it printed. (On failure the output is an
# error message, not the secret, so it's kept — it's what you need to debug.)
_SECRET_OUTPUT = (
    "print-access-token",
    "print-identity-token",
    "auth token",
    "secrets versions access",
)


def _redact_for_log(cmd_str: str, rc: int, output: str) -> str:
    if rc == 0 and output and any(s in cmd_str for s in _SECRET_OUTPUT):
        return "<output redacted — credential>"
    return output


def _run(cmd: list[str], timeout: float = 8) -> tuple[int, str]:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        rc, output = out.returncode, _strip_ansi((out.stdout or out.stderr).strip())
    except Exception as e:
        rc, output = 127, str(e)
    _record_cmd(" ".join(cmd), rc, output, kind="doctor")
    return rc, output  # callers still get the real output; only the log is redacted


def _result(ok: bool | None, name: str, good: str, bad: str) -> tuple[str, str, str]:
    return ("ok" if ok else "warn" if ok is None else "fail", name, good if ok else bad)


STREAM_TIMEOUT = 600.0  # run_stream's watchdog, unless the caller has a deadline of its own


def run_stream(
    cmd: list[str],
    on_line: Callable[[str], None],
    timeout: float = STREAM_TIMEOUT,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    stdin: bytes | None = None,
    on_spawn: Callable[[subprocess.Popen], None] | None = None,
    on_own: Callable[[str], None] | None = None,
) -> int:
    """Run ``cmd`` to completion, calling ``on_line(text)`` for each output line (stdout+stderr
    merged, ANSI-stripped), and return its exit code. For long-running, NON-INTERACTIVE
    subprocesses whose progress should stream live — the TUI's doctor fixes and the posture
    reconcile's compose — unlike ``_run`` (which buffers and has a short timeout). A watchdog
    kills the process after ``timeout`` seconds so a wedged command can't hang the worker
    forever. ``stdin``, when given, is written to it and closed (the guest compose client's
    payload). ``on_spawn`` gets the process, started in a process group of its own so the
    caller can stop it with what it started. ``on_own``: where this function's own lines go (it
    couldn't start, it was killed at ``timeout``), when they aren't the process's to share
    ``on_line`` with. Deliberately NOT logged to the command log: the
    live stream is the record, and double-logging would duplicate it under the fix output in the
    Doctor pane."""
    import threading

    own = on_own or on_line
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=stdin is None,
            bufsize=1 if stdin is None else -1,
            env=env,
            cwd=cwd,
            process_group=0 if on_spawn else None,
        )
    except Exception as e:
        own(f"✗ {e}")
        return 127
    if on_spawn:
        on_spawn(proc)
    if stdin is not None:
        return _run_stream_fed(
            proc, stdin, on_line, timeout, own_group=on_spawn is not None, on_own=own
        )
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    rc = 127
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            on_line(_strip_ansi(line.rstrip("\n")))
        rc = proc.wait()
    except BaseException:
        if on_spawn:  # its own group: the terminal's Ctrl-C didn't reach it
            stop_group(proc)
        raise
    finally:
        timer.cancel()
    if rc < 0:
        own(f"✗ process killed after {int(timeout)}s (timeout)")
    return rc


def _run_stream_fed(
    proc: subprocess.Popen,
    stdin: bytes,
    on_line: Callable[[str], None],
    timeout: float,
    *,
    own_group: bool = False,
    on_own: Callable[[str], None] | None = None,
) -> int:
    """:func:`run_stream`'s loop for a process fed ``stdin`` from a thread: a payload bigger than a
    pipe's buffer must not block the read of what the process says about it."""
    import threading

    assert proc.stdin is not None and proc.stdout is not None
    pipe = proc.stdin

    def feed() -> None:
        try:
            pipe.write(stdin)
            pipe.close()
        except OSError:  # it already exited: its code says why
            pass

    threading.Thread(target=feed, daemon=True).start()
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    rc = 127
    try:
        for raw in proc.stdout:
            on_line(_strip_ansi(raw.decode(errors="replace").rstrip("\r\n")))
        rc = proc.wait()
    except BaseException:
        if own_group:
            stop_group(proc)
        raise
    finally:
        timer.cancel()
    if rc < 0:
        (on_own or on_line)(f"✗ process killed after {int(timeout)}s (timeout)")
    return rc


# How long a process group gets to end on its SIGTERM before it is killed (`stop_group`).
_STOP_GRACE = 10.0


def stop_group(proc: subprocess.Popen) -> None:
    """End a process started in a process group of its own, with what it started: a SIGTERM, then
    a SIGKILL for whatever is still in the group after :data:`_STOP_GRACE` seconds, or at once on
    a second interrupt (Ctrl-C again). The group outlives its leader when a member ignores the
    SIGTERM, and its id can't be reused while it has one, so it is still the group asked about."""
    import contextlib
    import signal
    import time

    group = proc.pid
    try:
        os.killpg(group, signal.SIGTERM)
    except OSError:  # no member left
        return
    # A stopped group (Ctrl-Z, a debugger) only runs its SIGTERM handlers once continued.
    with contextlib.suppress(OSError):
        os.killpg(group, signal.SIGCONT)
    deadline = time.monotonic() + _STOP_GRACE
    try:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(_STOP_GRACE)
        while _has_members(group) and time.monotonic() < deadline:
            time.sleep(0.05)
    except (KeyboardInterrupt, SystemExit):  # asked again: the interrupt already on its way
        pass
    try:
        os.killpg(group, signal.SIGKILL)
    except OSError:  # all gone
        return
    deadline = time.monotonic() + 5.0  # for whoever adopted an orphan to reap it
    with contextlib.suppress(subprocess.TimeoutExpired, KeyboardInterrupt, SystemExit):
        proc.wait(5.0)
        while _has_members(group) and time.monotonic() < deadline:
            time.sleep(0.05)


def _has_members(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except OSError:  # one we may not signal (EPERM) is still a member
        return True
    return True


def host_command() -> list[str]:
    """The command that IS the host supervisor — ``foldyard host run`` (hidden), which
    ``supervisor.ensure_background`` / ``fy host restart`` launch detached. Prefer the
    ``foldyard`` console script beside this interpreter (the uv tool venv) so a launch starts its
    own install, falling back to whatever ``foldyard`` is on PATH."""
    local = Path(sys.executable).parent / "foldyard"
    return [str(local) if local.exists() else "foldyard", "host", "run"]


def _config_pin_check() -> tuple[str, str, str]:
    """Doctor row: is the checkout's ``foldyard.toml`` the one the host adopted? The pin makes a
    repo edit inert by design (:mod:`foldyard.configpin`), so the drift needs a PULL surface too —
    the supervisor's log line and its one-shot notification are easy to miss, and "my config change
    did nothing" is otherwise indistinguishable from a bug. WARN, never fail: the posture is safe
    either way; what's outstanding is a human decision."""
    cfg = worktree_config(config.active_worktree())
    try:
        drift = configpin.inspect(cfg)
    except OSError as e:  # pragma: no cover — unreadable state dir
        return _result(None, "adopted config", "", f"couldn't read the adopted copy: {e}")
    if not drift.pinned_exists:
        return _result(
            None,
            "adopted config",
            "",
            "nothing adopted yet — your computer runs nothing for this checkout; `fy config "
            "diff`, then `fy config adopt` (`fy up` also asks)",
        )
    unread = drift.refused_note()
    # A worktree's own [project].name and the rest of its identity keys aren't read (it is always
    # main's project): an adoption from before that rule, or one that came along, says so here.
    unnamed = configpin.identity_note(cfg.toml, cfg.identity)
    return _result(
        # None ⇒ WARN: safe posture, outstanding decision (or a file in it that isn't read)
        True if not (drift.changed or unread or unnamed) else None,
        "adopted config",
        f"foldyard.toml matches what the host runs ({drift.tree_digest()})",
        (
            "the checkout's foldyard.toml differs from the copy the host RUNS — `fy config diff`, "
            "then `fy config adopt` or `fy config revert`"
            if drift.changed
            else "matches what the host runs"
        )
        + (f"; {unread}" if unread else "")
        + (
            f"; {unnamed} (a rename on this branch takes effect once main adopts it)"
            if unnamed
            else ""
        ),
    )


def _worktree_registry_check() -> tuple[str, str, str]:
    """Doctor row: worktree checkouts the host has NO record of (:mod:`foldyard.worktree_registry`)
    and therefore runs nothing for — no daemons, no git heal. WARN, naming each and the verb that
    registers it, so a worktree that went quiet (every one did, once, when the registry landed)
    says why instead of looking broken. One a box made (:mod:`foldyard.boxworktree`) is meant to be
    unregistered: named, not warned about — by the box's own marker, so it says whose word it is."""
    main = main_repo()
    # Mounted, a root on another project's files bridges the two VMs: machine.ensure, recreate
    # and the stack refuse, and this says what to change.
    if why := config.mount_conflict(main, config.worktrees_root(main)):
        return _result(False, "worktrees", "", why)
    try:
        known = worktree_registry.checkouts(main)
        from . import boxworktree

        box_made = [n for n in boxworktree.names(main) if n not in known]
        stray = [
            n
            for n in worktree_registry.unregistered(main, config.worktrees_root(main))
            if n not in box_made
        ]
    except OSError as e:  # pragma: no cover — unreadable state dir
        return _result(None, "worktrees", "", f"couldn't read the worktree registry: {e}")
    # The box names those dirs: shown with their control characters as escapes (the TUI's doctor
    # tab shows this row too).
    box_made, stray = [printable(n) for n in box_made], [printable(n) for n in stray]
    fixes = "; ".join(f"`fy worktree add {n}`" for n in stray)
    # A record your computer couldn't read, or that doesn't stand, claims nothing: said here, in
    # the doctor of each project it concerns alone, never fatal (config._records).
    skipped = list(config.record_problems(main))
    return _result(
        True if not (stray or skipped) else None,
        "worktrees",
        f"{len(known)} registered"
        + (f"; made in a box (by its own word): {', '.join(box_made)}" if box_made else ""),
        "; ".join(
            ([f"not registered, so your computer runs nothing for them: {', '.join(stray)} — "
              f"{fixes}"] if stray else [])
            + skipped
        ),
    )  # fmt: skip


def _port_pool_check() -> Iterable[tuple[str, str, str]]:
    """Doctor row for ``[ports]`` pools (:func:`config.port_pools`), only where one is declared:
    FAIL on a pool foldyard can't use (``fy worktree add`` refuses then), WARN naming each
    registered worktree still publishing on its band — registered before the pool — with the verb
    that gives it a pool port, else how much of each pool is taken."""
    from . import stack  # lazy: devmode is on the hot path

    if problems := config.port_pool_problems():
        yield _result(False, "ports pool", "", "; ".join(problems))
        return
    pools = config.port_pools()
    if not pools:
        return
    try:
        recorded = stack.recorded_pool_ports()
        names = worktree_registry.names(main_repo())
    except OSError as e:  # pragma: no cover — unreadable state dir
        yield _result(None, "ports pool", "", f"couldn't read the worktree registry: {e}")
        return
    on_band = {  # no record, or one a changed pool left behind: on its band either way
        name: [key for key in pools if recorded.get(name, {}).get(key) not in pools[key]]
        for name in names
    }
    stray = [name for name, keys in on_band.items() if keys]
    band = [
        f"{name} ({key} {stack.worktree_port(key, name)})"
        for name in stray
        for key in on_band[name]
    ]
    fixes = "; ".join(f"`fy worktree add {n}`" for n in stray)
    holders = stack.pool_holders()
    taken = ", ".join(
        f"{key}: {len(holders.get(key, {}))} of {len(pool)} taken" for key, pool in pools.items()
    )
    yield _result(
        True if not band else None,
        "ports pool",
        taken,
        f"still on their band, from before the pool: {', '.join(band)} — {fixes}",
    )


def _rebase_leftover_check():
    """Doctor row: a ``git pull --rebase`` (or ``rebase --autostash``) that stopped before it
    began, leaving its state dir holding only the autostash (:func:`githeal.leftover_autostash`).
    It blocks the operator's every pull and — through the box's shim — every box commit, and
    ``rebase --abort`` can't clear it, so the shim's refusal points here. The recovery is PRINTED,
    never run (the host runs no git in the checkout): the stash is stored first, so the changes sit
    in ``git stash list`` before the directory goes, then applied by its id — never ``pop``, which
    takes whatever was stashed last and drops it. The reader's guards (age, ``index.lock``) can't
    PROVE git has stopped, so the operator is asked to check. One row per checkout, named for it:
    live UIs key rows by name. WARN: nothing is unsafe, a human step is outstanding. Silent when
    there is none."""
    import shlex

    from . import githeal

    try:
        found = githeal.leftover_autostashes()
    except Exception:  # pragma: no cover — a report must never break the doctor run
        return
    for name, lo in found:
        repo, state = shlex.quote(str(lo.checkout)), shlex.quote(str(lo.state))
        yield _result(
            None,
            f"leftover autostash ({name})",
            "",
            f"{lo.state} holds only the changes a `git pull --rebase` set aside before it stopped"
            " — not a rebase in progress; your pulls and the box's commits are refused until it"
            " goes\n      → once no git command is running on your computer:"
            f"\n        `git -C {repo} stash store -m autostash {lo.stash} && rm -r {state}`"
            f"\n        then `git -C {repo} stash apply {lo.stash}` to restore them — they stay in"
            " `git stash list` until you drop them",
        )


def _widenings_check() -> tuple[str, str, str]:
    """Doctor row: what the ADOPTED config asks the host to allow (see :mod:`foldyard.exposure`).
    Green rows carry the counts — the point is that ``passthrough = ["@all"]`` silently means ~200
    un-decrypted hosts — and it WARNS only for config that reads as a control and isn't (a
    ``[proxy] allow`` list nothing consumes, a bundle ref that matches no bundle)."""
    from . import exposure

    cfg = worktree_config(config.active_worktree())
    try:
        with config.using(cfg):
            row = exposure.doctor_row(exposure.collect(cfg, read(apply_expiry=True)["mode"]))
    except Exception as e:  # pragma: no cover — a report must never break the doctor run
        return _result(None, "config widenings", "", f"couldn't inventory the config: {e}")
    ok, name, detail = row
    return _result(ok, name, detail, detail)


def _experimental_check() -> tuple[str, str, str]:
    """Doctor row: the experimental features the ADOPTED config turns on, and what is unproven
    about each (:mod:`foldyard.experimental`). Never red — turning one on is a choice."""
    from . import experimental

    cfg = worktree_config(config.active_worktree())
    try:
        with config.using(cfg):
            ok, name, detail = experimental.doctor_row()
    except Exception as e:  # pragma: no cover — a report must never break the doctor run
        return _result(None, "experimental", "", f"couldn't read the config: {e}")
    return _result(ok, name, detail, detail)


def _inject_overlap_check(mode: dict) -> tuple[str, str, str]:
    """Doctor row: no two switches inject on one host and path (``Registry.inject_overlaps``).
    ``fy mode`` refuses to create an overlap, so a failing row means the state arrived some other
    way (an older foldyard's state file, an ``[[inject]]`` row adopted while both were on); the
    proxy injects neither side until one is off."""
    try:
        rows = registry().overlap_issues(mode)
    except Exception as e:  # pragma: no cover — a report must never break the doctor run
        return _result(None, "credential overlap", "", f"couldn't compare the rules: {e}")
    return _result(
        not rows,
        "credential overlap",
        "no two switches inject on one host and path",
        "; ".join(rows),
    )


def doctor(deep: bool = False):
    """Setup checks, yielded one at a time as (status, name, detail).

    status is ok|warn|fail, or 'running' — a placeholder emitted right before a
    networked check so a live UI can show a spinner on that line until the real result
    replaces it (keyed by name). The box-side checks are the spine's own; the host-side
    "what can this machine grant?" probes are PLUGIN-contributed (each plugin yields its
    own gcloud/gh/PAM/impersonation rows). deep=True adds the live IAM probes. A generator
    so callers render progressively; `list(doctor(...))` still collects everything.
    """
    # Shadowing hygiene for the ACTIVE checkout — the box half is a pure filesystem scan, the
    # stack half asks the running containers. Same answer and same fix on either side of the
    # mount, so both are yielded before the split rather than duplicated into each branch.
    yield from _version_window_check()
    yield from _git_config_check()
    yield from _private_check()
    yield from _shadow_volume_check()
    yield from _box_shadow_check()
    yield from _engine_refused_check()
    yield from _stack_shadow_check()
    yield from _stack_env_override_check()
    yield from _stack_container_env_check()
    yield from _stack_lapse_check()
    yield from _disk_headroom_check()

    if in_box():
        state = read()
        written = _parse(state["written"] or "")
        age = int((now() - written).total_seconds()) if written else None
        yield _result(
            None if age is None else age < 15,
            "mode mirror",
            f"fresh ({age}s old — supervisor heartbeat live)",
            "stale/missing — is the host supervisor running? `fy host` on the host",
        )
        yield _result(
            Path("/etc/dev-proxy-ca.pem").exists() or None,
            "egress proxy CA",
            "mounted + trusted (ambient — routing follows a declared [proxy])",
            "not mounted — there was no CA on your computer when this box was created: `fy host "
            "restart` there, then `fy box recreate` (the CA is mounted at create)",
        )
        yield from _git_shim_check()
        yield ("running", "engine socket", "")
        rc, _ = _run([config.engine(), "info", "--format", "ok"], timeout=5)
        yield _result(rc == 0, "engine socket", "reachable", "unreachable — DOCKER_HOST broken?")
        # Everything above reads state the box was HANDED. These probe whether the posture is
        # actually reaching the box — the case the mirror can't see, because a rule whose mint
        # fails host-side still leaves the axis "on" and the proxy daemon "up".
        # The mode is the mirror's (`read` in the box): a plugin probes only what's armed.
        ctx = DoctorContext(
            deep=deep, run=_run, which=_which, result=_result, probe=probe, mode=state["mode"]
        )
        yield from registry().box_doctor_checks(ctx)
        return

    # Host-side: one generic check, then each plugin's "what can this machine grant?" probes
    # (gcloud/ADC/PAM/impersonations from gcp; mitmproxy/CA from proxy; a kind's PEM from inject).
    # ctx hands the plugins devmode's own _run/_which/_result so their subprocess calls
    # still hit the redacting command log and render identically.
    ctx = DoctorContext(
        deep=deep, run=_run, which=_which, result=_result, probe=probe, mode=read()["mode"]
    )
    yield _result(
        _which("uv"),
        "uv",
        "installed",
        "missing — install uv (TUI, data tooling; `brew install uv` on macOS)",
    )
    yield _config_pin_check()
    yield _worktree_registry_check()
    yield from _port_pool_check()
    yield from _rebase_leftover_check()
    yield _widenings_check()
    yield _experimental_check()
    yield _inject_overlap_check(ctx.mode)
    yield from _podman_checks()
    yield from _ssh_port_check()
    yield from _to_box_check()
    yield from _host_wall_check()
    yield from _guest_monitor_check()
    yield from _forwarder_check()
    yield from _monitor_hooks_check()
    yield from registry().doctor_checks(ctx)


# Dependency trees a toolchain writes INTO the checkout — the dirs that need shadowing. Some
# names are ambiguous outside their ecosystem (`target` is a Rust build dir but also a perfectly
# ordinary folder name), so those carry a sibling-manifest guard: a hit only counts when the
# marker file sits next to it. Keeps the check quiet enough that a warn always means something.
_ARTIFACT_DIRS: dict[str, str] = {
    ".venv": "",
    "venv": "",
    "node_modules": "",
    "target": "Cargo.toml",
    ".next": "package.json",
}
_SCAN_MAX_DEPTH = 5  # `a/b/c/node_modules` is depth 4 in a monorepo; one level of headroom
_SCAN_PRUNE = {".git", ".jj", ".hg", ".svn"}


def _artifact_dirs(checkout: Path) -> list[str]:
    """EVERY checkout-relative dependency tree that exists on disk — the raw material both
    shadow checks work from (the box check subtracts what ``[box].shadow_volumes`` declares; the
    stack check subtracts what each container's volumes already mask).

    Walked by hand rather than with ``rglob`` so we can PRUNE: never descend into a match (a
    venv's own vendored node_modules is not a second finding), into VCS metadata, or past
    ``_SCAN_MAX_DEPTH``. ``os.scandir`` rather than ``Path.iterdir`` because its cached ``d_type``
    answers is-a-dir with NO extra syscall — the difference is 1.9s vs 0.25s on a monorepo over
    the box's virtiofs mount, where every stat is a two-hop round trip. Worth the lower-level
    code: doctor is the fast path and the TUI re-runs it on a timer."""
    found: list[str] = []
    root = str(checkout)

    def walk(d: str, depth: int) -> None:
        try:
            entries = list(os.scandir(d))
        except OSError:
            return  # unreadable dir (permissions, a race with a build) — not our business
        for e in entries:
            if e.name in _SCAN_PRUNE or not e.is_dir(follow_symlinks=False):
                continue
            marker = _ARTIFACT_DIRS.get(e.name)
            if marker is not None and (not marker or Path(d, marker).exists()):
                found.append(Path(e.path).relative_to(root).as_posix())
                continue  # matched (covered or not): never descend into a dependency tree
            if depth < _SCAN_MAX_DEPTH:
                walk(e.path, depth + 1)

    walk(root, 1)
    return sorted(found)  # scandir order is arbitrary; the rows must be stable across runs


def _shadow_volume_check():
    """The box mounts the checkout, so an in-tree dependency dir is the SAME directory the host
    builds into — two toolchains, two kernels, two uids, one dir, and they corrupt each other's
    installs. ``[box].shadow_volumes`` masks each one with a per-box named volume; nothing else
    detects the omission, because both sides just see a tree that keeps going wrong. WARN, never
    fail: sharing may be deliberate, and a project mid-setup shouldn't get a red row for it."""
    checkout = config.repo_root()
    covered = {d.strip("/") for d in config.box_shadow_volumes()}
    exposed = [d for d in _artifact_dirs(checkout) if d not in covered]
    if not exposed:
        # "declared": this row reads the config; whether the running box mounts them is the
        # `box shadowing` row's question (#91 — a declared dir isn't a shadowed one).
        detail = f"{len(covered)} declared, none left out" if covered else "none in the checkout"
        yield _result(True, "shadow volumes", detail, "")
        return
    # Wrapped, not truncated: a monorepo can expose a dozen dirs, and the whole point of the row
    # is that the list IS the fix — a "(+9 more)" would leave the reader to re-derive it.
    import textwrap

    listed = textwrap.fill(
        ", ".join(f'"{printable(d)}"' for d in exposed),  # the box names the dirs in the checkout
        width=88,
        initial_indent=" " * 10,
        subsequent_indent=" " * 10,
        break_long_words=False,
        break_on_hyphens=False,
    )
    n = len(exposed)
    yield _result(
        None,
        "shadow volumes",
        "",
        f"{n} dependency dir{'' if n == 1 else 's'} shared with the host — the two sides will"
        " corrupt each other's installs"
        "\n      → add to [box].shadow_volumes:\n" + listed + "\n"
        "        (+ [box].warmup to fill them — a fresh shadow volume is EMPTY; uv/pnpm also"
        " need a copy link mode)",
    )


def _box_shadow_check():
    """What the RUNNING box serving this checkout actually mounts (#91): each of its own
    ``[box].shadow_volumes`` dirs really a volume, and the same dirs of every other checkout it
    binds masked read-only (:mod:`foldyard.crossmask`) — as the box's kernel shows them, since a
    mask added while it ran never reaches ``inspect`` (:mod:`foldyard.crossinject`). A dir declared
    since its create is missing until a recreate, and a worktree's masks until `fy worktree add` or
    `fy box up` adds them to the running box (or a recreate); nothing else sees that, because the
    install just goes to your computer's disk. Yields nothing when no dirs are declared or
    there's no box to ask. WARN, never fail. In the box it asks its own box (its mount table),
    and it has no registry: the worktrees it expects are the ones it can see that your computer had
    registered when it created the box (:func:`foldyard.crossmask.registered`); the rest it lists
    apart, since only registering one (`fy worktree add`) lets a recreate mask it."""
    if not config.box_shadow_volumes():
        return
    try:
        from . import box, stack  # lazy: the box tier only when there's a box to ask

        main = stack.main_repo()  # memoized: in the box, git goes through the (slow) shim
        worktree = config.active_worktree()
        checkout = str(config.worktrees_root(main) / worktree) if worktree else str(main)
        name = f"{active_project()}-devbox"
        # 5 s per call, the live read (crossinject.check) included: measured 2026-10-27 at a
        # median 0.49 s / max 0.51 s on the podman backend (libkrun) and 0.13 / 0.15 s on Lima
        # (vz) — ssh, the guest's python3 and two engine reads. Past it the row reads the
        # engine's record and says so (MaskGaps.live).
        gaps = box._mask_gaps(
            config.engine(), name, _engine_env(), checkout=checkout, main=main, timeout=5
        )
    except (Exception, SystemExit):
        return
    if gaps is None:
        return
    from . import crossmask

    own, others, unregistered = gaps.own, gaps.others, gaps.unregistered
    if not (own or others or unregistered):
        dirs = config.box_shadow_volumes()
        n_masks = len(
            crossmask.targets(
                checkout, main, config.worktrees_root(main), crossmask.registered(main), dirs
            )[0]
        )
        n_own = len(dirs)
        yield _result(
            True,
            "box shadowing",
            f"{n_own} own dir{'' if n_own == 1 else 's'} shadowed, "
            f"{n_masks} in other checkouts masked ({name})",
            "",
        )
        return
    import shlex  # the names below can be box-writable dir names, in commands run on your computer

    lines = []
    if own:
        lines.append(f"      not shadowed (declared after {name} was created): {', '.join(own)}")
    if others:
        lines.append(
            f"      other checkouts' dirs not masked (added after {name} was created):\n"
            + "\n".join(
                f"          {m.path}  →  run there with: WORKTREE={shlex.quote(m.checkout)} "
                "fy box exec '<cmd>'"
                for m in others
            )
        )
        if in_box() and crossmask.baked_names() is None:
            # An older box: every checkout it can see stands in for the registry, so one your
            # computer never registered reads as late — and a recreate alone won't mask it.
            lines.append(
                f"      ({name} predates being told which worktrees your computer registered: one"
                " made outside `fy worktree add` stays unmasked after a recreate until"
                " `fy worktree add <name>` on your computer registers it)"
            )
    if (others or unregistered) and not gaps.live:
        # The box's own mounts couldn't be read in time (crossinject.check): this is what the
        # engine recorded at create, which never lists a mask `fy worktree add`/`fy box up` added.
        lines.append(
            f"      (from what the engine recorded when {name} was created: its live mounts"
            " couldn't be read just now, and a mask added since it started isn't in that record)"
        )
    if unregistered:
        lines.append(
            f"      not registered with your computer when {name} was created, so not masked"
            " (a box masks only registered worktrees):\n"
            + "\n".join(
                f"          {m.path}  ({m.checkout})"
                if crossmask.registrable(m.checkout)
                else f"          {m.path}  ({m.checkout!r} can't be registered under that name:"
                " rename the directory)"
                for m in unregistered
            )
        )
    pin = f"WORKTREE={shlex.quote(worktree)} " if worktree else ""
    where = " on your computer" if in_box() else ""
    recreate = f"`{pin}fy box recreate`"
    if unregistered and (hint := box._register_hint(unregistered)):
        # Registering comes first: a recreate before it masks them no better than this box does.
        fix = (
            f"\n      → on your computer, register each ({hint} — it asks before taking in an"
            " existing checkout, and says so if one already is), then recreate"
            f" {name}: {recreate}"
        )
    elif unregistered:
        fix = f"\n      → on your computer, {box._RENAME_FIRST}; then recreate {name}: {recreate}"
    elif not own:
        # Other checkouts' masks only: `fy box up` adds them to the running box (crossinject),
        # where the VM lets it; the recreate is the remedy that always works.
        fix = (
            f"\n      → `{pin}fy box up`{where} masks them in the running box, or recreate it"
            f"{where}: {recreate}"
        )
    else:
        fix = f"\n      → recreate it{where}: {recreate}"
    yield _result(
        None,
        "box shadowing",
        "",
        f"{name} lets an install land on your computer's disk:\n" + "\n".join(lines) + fix,
    )


def active_project() -> str:
    """The compose project name for the ACTIVE checkout — ``<prefix>`` for main, ``<prefix>-<wt>``
    for a worktree, matching what ``stack`` labels containers with (a ``/`` in the worktree name
    as ``-``, as ``stack._context`` has it). Derived from config alone, so the doctor rows that
    only need the name don't resolve the stack; the lapse row's drift verdict does, read-only
    (``stack.resolve(no_machine=True)`` never provisions a VM)."""
    worktree = config.active_worktree()
    prefix = config.project_prefix()
    return f"{prefix}-{worktree.replace('/', '-')}" if worktree else prefix


def stack_lapse() -> dict | None:
    """The record of a TTL lapse that changed what this checkout's stack should run
    (``config.stack_lapse_file``), or None: ``lapsed``, ``[{switch, level, label, at[, lowered]}]``,
    and ``since``, when it was last written (unix seconds; what a clearer compares,
    :func:`clear_stack_lapse`). Whether the stack has caught up isn't in it: `fy doctor` asks the
    drift verdict for that (:func:`_stack_lapse_check`).

    On your computer only the host's own record counts: the mirror is in the checkout, so the box
    can write it. In the box, the copy the host put there."""
    raw = read().get("stack_lapse") if in_box() else _load(config.stack_lapse_file())
    if not isinstance(raw, dict):
        return None
    lapsed = [e for e in raw.get("lapsed") or [] if isinstance(e, dict)]
    since = raw.get("since")
    if not lapsed or not isinstance(since, int | float):
        return None
    return {"lapsed": lapsed, "since": float(since)}


@contextlib.contextmanager
def _lapse_lock() -> Iterator[None]:
    """Held by the record's two writers, around a file read and write and nothing else (never an
    engine or compose call): the supervisor adding a lapse, and `fy up`, a mode change or
    `fy doctor` clearing one. So a clear never removes a lapse recorded after it read, and a
    lapse never writes back one just cleared."""
    path = config.stack_lapse_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def record_stack_lapse(expired: dict[str, str], lowered: dict[str, str]) -> list[dict]:
    """Note a TTL lapse that changes what this checkout's stack should run: the levels that
    expired and any switch lowered with them, each in its plugin's own words. Added to a standing
    record: another switch's entry stays unless its level is on again, and the same switch's is
    replaced. The supervisor's, before it writes the mode back (so a supervisor that dies between
    the two finds the lapse again). Returns the entries it added, written or not. Host only;
    best-effort."""
    import time

    blurbs = mode_blurb()
    at = _iso(now())
    entries = [
        {"switch": a, "level": r, "label": blurbs.get((a, r), ""), "at": at}
        | ({"lowered": True} if a in lowered else {})
        for a, r in {**expired, **lowered}.items()
    ]
    path = config.stack_lapse_file()
    try:
        with _lapse_lock():
            mode = read(apply_expiry=False)["mode"]
            standing = [
                e
                for e in (stack_lapse() or {}).get("lapsed", [])
                if e.get("switch") not in {**expired, **lowered}
                and mode.get(e.get("switch")) != e.get("level")
            ]
            record = {"lapsed": standing + entries, "since": time.time()}
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(record, indent=2) + "\n")
            os.replace(tmp, path)
    except OSError:
        pass
    return entries


def clear_stack_lapse(seen: dict | None) -> None:
    """Drop this checkout's lapse record, if it's still the one ``seen`` (what
    :func:`stack_lapse` returned before the caller looked at the stack): `fy up` or a mode
    change's reconcile just brought the running stack in line with the mode it read, or
    `fy doctor`'s verdict found it in line. A lapse recorded since is newer than that, so it
    stays. A no-op in the box, which can't write your computer's state (and reads only the
    mirror's copy). Best-effort."""
    if seen is None or in_box():
        return
    try:
        with _lapse_lock():
            current = stack_lapse()
            if current is not None and current["since"] == seen["since"]:
                config.stack_lapse_file().unlink(missing_ok=True)
    except OSError:
        pass


# What brings a running stack in line after a lapse: `fy up` recreates what the lapsed level
# shaped, then removes the services only it wanted (stack._dropped_mode_services), and a mode change
# does the same. `fy down` for a stack you'd rather stop: only an emulator a level started may be
# running, and `fy up` would start the whole stack.
LAPSE_FIX = "`fy up` brings it in line (or `fy down` stops it)"


def lapse_message(entries: list[dict], running: bool = True) -> str:
    """What a lapse left in the stack and how to bring it in line, in one line — the doctor row's
    and (``running=False``: the supervisor doesn't ask whether the stack runs) the notification's
    body. Each level in its plugin's own words (its ``fy mode`` blurb), and a switch lowered along
    with an expired one named as that."""

    def named(group: list[dict]) -> str:
        return "; ".join(
            f"{printable(str(e.get('switch')))}={printable(str(e.get('level')))}"
            + (f" ({printable(str(e['label']))})" if e.get("label") else "")
            for e in group
        )

    expired = [e for e in entries if not e.get("lowered")]
    lowered = [e for e in entries if e.get("lowered")]
    them = "they" if len(entries) > 1 else "it"
    if not expired:  # the expired level is on again; what was lowered with it isn't
        what = f"{named(lowered)}: lowered when a time limit ran out"
    else:
        its, it = ("its time limit", "it") if len(expired) == 1 else ("their time limits", "they")
        with_it = f", and {named(lowered)} was lowered with {it}" if lowered else ""
        what = f"{named(expired)}: {its} ran out{with_it}"
    if running:
        return f"{what}, but the running stack still has what {them} set up — {LAPSE_FIX}"
    return f"{what}; if the stack is running, it still has what {them} set up — {LAPSE_FIX}"


def _stack_lapse_check():
    """Doctor row: a TTL lapse (:func:`stack_lapse`) the running stack hasn't caught up with,
    with how to bring it in line. Whether it has is the stack scope's drift verdict, asked here
    and only while there's a record (what `fy state` shows, and what `fy up` would recreate):
    drift says so, a verdict that can't be had keeps the row without claiming the stack runs, and
    a stack in line (or down) reads ✓ once on your computer, which drops the record. The box can't
    drop it (its copy is the mirror's), so there the row just goes until your computer does. Not
    for a level that's on again. The supervisor never reconciles the stack itself, so this and its
    notification are how you hear of it, on your computer and in the box.

    The verdict rests on what the engine's labels and the compose render say, and the box can
    shape both: it may hide the row, or clear the record. That's acceptable only because the row
    is advisory: the token service stopped with the lapse, so nothing new is granted either way.
    WARN, for the same reason."""
    from . import reconcile

    record = stack_lapse()
    if record is None:
        return
    state = read()
    entries = [e for e in record["lapsed"] if state["mode"].get(e.get("switch")) != e.get("level")]
    if not entries:
        clear_stack_lapse(record)
        return
    name = "stack after a time limit"
    if not in_box():  # the box's doctor skips placeholders, and fy tui runs on your computer
        yield ("running", name, "")  # the verdict renders the stack (bounded): let a UI spin
    try:
        verdict = {row.status for row in reconcile.StackScope().rows(state)}
    except Exception:  # a doctor row never takes the report down: it just can't say
        verdict = {"unknown"}
    if verdict <= {"ok"}:
        if not in_box():  # resolves the placeholder, once: the record goes with it
            clear_stack_lapse(record)
            yield _result(True, name, "the stack has caught up with the mode", "")
        return
    yield _result(None, name, "", lapse_message(entries, running="drift" in verdict))


def _engine_refused_check():
    """The one thing the rows asking the engine can't say: that foldyard won't ask it, and why.
    They read that as an engine they can't reach. No row otherwise: whether it answers is theirs."""
    try:
        config.engine()
    except config.EngineRefused as e:
        yield ("fail", "engine", " ".join(str(e).split()))


def _stack_containers(project: str) -> list[tuple[str, dict]]:
    """``(name, inspect spec)`` for each RUNNING container of ``project`` but the devbox, from one
    ``ps`` + one batched ``inspect``; ``[]`` when the engine can't say. Bounded (5s + 15s), and
    shared by the doctor rows that ask the running stack (:func:`_stack_mounts`,
    :func:`_stack_container_env_check`).

    Scoped to the project label, which is what makes this worktree-correct: a worktree's stack is
    its own compose project (``<prefix>-<name>``) mounting its OWN checkout, so main's containers
    are invisible here and vice versa — otherwise every worktree would report main's paths. The
    devbox is skipped — it is the box rows' subject, and reporting it twice would just teach
    people to skim the rows."""
    try:
        engine, env = config.engine(), _engine_env()
        out = subprocess.run(
            [
                engine,
                "ps",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--format",
                "{{.Names}}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )
        if out.returncode != 0:
            return []
        names = [n for n in out.stdout.split() if n and not n.endswith("-devbox")]
        if not names:
            return []
        got = subprocess.run(
            [engine, "inspect", "--format", "json", *names],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
        specs = json.loads(got.stdout) if got.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError, config.EngineRefused):
        return []  # engine unreachable / unparsable — doctor's own engine row covers that
    result = []
    for i, spec in enumerate(specs if isinstance(specs, list) else []):
        if not isinstance(spec, dict):
            continue
        # Name each row from the SPEC, not from the `ps` list by position: `inspect` promises
        # nothing about order or about echoing back every argument, and a silent off-by-one here
        # would pin one service's findings on another's name — a finding that sends the reader to
        # the wrong container. Docker prefixes it with a slash, podman doesn't. The positional
        # fallback keeps an engine that omits Name behaving as before, and the devbox filter is
        # re-applied because it can no longer be guaranteed by the `ps` list alone.
        name = str(spec.get("Name") or "").lstrip("/") or (names[i] if i < len(names) else "")
        if name and not name.endswith("-devbox"):
            result.append((name, spec))
    return result


def _stack_mounts(project: str) -> list[tuple[str, list[tuple[str, str]], set[str]]]:
    """``(service, [(host_src, container_dest)], {masked_dests})`` for each running container of
    ``project`` (:func:`_stack_containers`).

    Only READ-WRITE binds count as exposure: a ``:ro`` mount of the checkout can't be clobbered by
    the container (Tangible's auth0-simulator mounts its harness read-only and rsyncs out of it,
    which is exactly right and must not be flagged)."""
    result = []
    for name, spec in _stack_containers(project):
        binds, masked = [], set()
        for m in spec.get("Mounts") or []:
            dest = (m.get("Destination") or "").rstrip("/")
            if not dest:
                continue
            if m.get("Type") == "bind":
                if m.get("RW"):
                    binds.append((str(m.get("Source") or "").rstrip("/"), dest))
            else:
                masked.add(dest)  # a named/anonymous volume shadows whatever is under it
        result.append((name, binds, masked))
    return result


def _version_window_check():
    """The consumer's declared foldyard version window (:mod:`foldyard.compat`).

    Yields nothing when the repo declares neither bound — "this consumer has no opinion" is
    not a finding. Reuses the same policy the CLI gate applies, so the row and the refusal can
    never disagree; the three outcomes map onto ok/warn/fail. Asks for the nudge
    unconditionally, ignoring ``FOLDYARD_NO_VERSION_NUDGE``: that variable silences a
    per-invocation nag, and someone running `fy doctor` is asking to be told everything.
    """
    minimum = config.min_foldyard_version()
    recommended = config.recommended_foldyard_version()
    if minimum is None and recommended is None:
        return

    from . import __version__
    from .compat import upgrade_hint, version_gate

    # No ledger passed on purpose: a doctor row is one line in a table, and the reasons are a
    # list. The row says WHERE you are; `fy up` says what you would gain by moving.
    message, blocked = version_gate(__version__, minimum, recommended, in_box=in_box())
    # The recreate, not a bare `fy box up` — see compat._fix for why the latter does nothing.
    fix = "`fy box recreate` from the host" if in_box() else f"`{upgrade_hint()}`"
    if blocked:
        yield ("fail", "foldyard version", f"{__version__} — repo needs >= {minimum}; run {fix}")
    elif message:
        # Either behind the recommendation, or a version we could not order at all (a local
        # dev build, a bare source import). Both are "worth knowing, not worth blocking".
        want = recommended or minimum
        yield ("warn", "foldyard version", f"{__version__} — repo expects {want}; run {fix}")
    else:
        # Past what the repo declares: point at the releases its config hasn't caught up with.
        from .changelog import declared, newer_than

        anchor = declared()
        behind = newer_than(anchor[0], __version__) if anchor else 0
        since = f"; {behind} release(s) since its {anchor[0]} — `fy changelog`" if anchor else ""
        yield (
            "ok",
            "foldyard version",
            f"{__version__} satisfies this repo's declared window" + (since if behind else ""),
        )


def _disk_headroom_check():
    """The VM's disk, asked of the engine so the answer is the same from either side of the
    mount (a host-side ``df`` would measure the host's disk instead of the store's).

    Yields nothing when the figure can't be read — no machine yet, a refused engine, a stopped
    VM — because "unknown" is not a finding. The threshold is stack's, shared with the ``fy
    up`` reclaim, so this row and that sweep can never disagree about what "low" means.

    Probed like every other read-only engine call in this module: through ``_engine_env`` (bare,
    it would miss a lima backend, which registers no default podman connection) and on the short
    probe budget, so a hung engine can't stall a TUI refresh."""
    from . import stack

    head = stack.disk_headroom(_engine_env(), timeout=5)
    if head is None:
        return
    yield _result(
        None if head.low else True,
        "engine disk",
        f"{head.render()} on the image/volume store",
        f"{head.render()} — a build can die mid-layer on 'no space left on device'. "
        f"`fy up` reclaims automatically at this level; to sweep now: fy reclaim",
    )


def _git_config_check():
    """The MAIN checkout's ``.git/config`` — one file on the shared mount, read by both kernels
    and rewritten under the lock→rename protocol ADR-0021 found non-atomic across them. A lost
    update leaves git DEGRADING rather than erroring: no remote, no ``core.bare``, refs still
    resolving — so it surfaced as ``fy verify``'s "remote UNREACHABLE … UNPROVEN", pointing at
    egress when the cause was a 25-byte config (issue #6). This row names it.

    fail = git's own init keys are gone (the signature: ``git init`` always writes
    ``repositoryformatversion`` + ``bare``, foldyard's pin never removes them); warn = intact but
    no remote (``verify`` can't prove the push refusal without an origin); absent outside a git
    repo — a scratch dir is not a finding."""
    from . import stack

    try:
        main = stack.main_repo()
    except SystemExit:
        return
    rc, out = _run(["git", "-C", str(main), "config", "--local", "--list"])
    if rc != 0:
        return
    keys = {ln.partition("=")[0] for ln in out.splitlines()}
    lost = [k for k in ("core.repositoryformatversion", "core.bare") if k not in keys]
    rc, out = _run(["git", "-C", str(main), "remote"])
    remotes = [r for r in out.splitlines() if r.strip()] if rc == 0 else []
    if lost:
        yield _result(
            False,
            "shared git config",
            "",
            f"{main / '.git' / 'config'} lost {', '.join(lost)} — the shared-mount lost update "
            "(issue #6). Restore `git config core.repositoryformatversion 0`, `core.bare false`, "
            "then your remotes + branch upstreams (FETCH_HEAD holds the last fetched URL)",
        )
        return
    yield _result(
        True if remotes else None,
        "shared git config",
        f"intact ({len(remotes)} remote{'s' if len(remotes) != 1 else ''}: {', '.join(remotes)})",
        "intact, but no remote — `fy verify` cannot prove the push refusal without an origin",
    )


def _private_check():
    """A private setup (``[project].private``, ADR-0037): git must see none of foldyard's files.
    fail = git tracks one (the next push carries it); warn = one git would show, or foldyard's
    block in ``.gitignore``. No row for an ordinary setup."""
    if not config.private():
        return
    from . import privatecfg

    # The checkout doctor runs in, never main from a worktree: each has its own index, and a file
    # force-added in a worktree is in that branch's next push.
    fails, warns = privatecfg.problems(config.repo_root())
    if fails or warns:
        yield ("fail" if fails else "warn", "private setup", "; ".join([*fails, *warns]))
        return
    yield ("ok", "private setup", "git sees none of foldyard's files")


# ── box git is foldyard's shim (ADR-0021) ─────────────────────────────────────────────────────
# Every box-side git protection — the per-kernel index split, the ref checks under git's own
# lock, the host-operation guard — lives in the shim the bootstrap writes to /usr/local/bin/git
# (`box._git_shim_step`). A consumer image with another git first on PATH, or a hooks dir that
# didn't install, switches all of it off without a sound. Known by CONTENT (its header — the same
# test the suite's hermetic PATH uses), never by path alone: a consumer's own wrapper can sit at
# /usr/local/bin/git too.
_GIT_SHIM_MARK = "foldyard git shim"
_HOOK_NAMES = re.compile(r'^FY_HOOK_NAMES="([^"]*)"', re.M)
# The box runs as root (`box up --user 0`, VS Code's remoteUser), and root writes anything, so
# "can the box user write it?" is always yes and asks nothing. What ownership buys is that no
# OTHER uid can: lefthook's hook sync, run as a non-root user, wrote its scripts into the hooks
# dir — and through its symlinks over the shim itself — until the dir was root-owned. So: owned
# by root, and writable by no one else (a group-write bit only for root's own group).
_ROOT_UID = 0
_ROOT_GID = 0
_SHIM_RECREATE = "`fy box recreate` on your computer re-runs the bootstrap"


def _git_on_path() -> str | None:
    """`git` as THIS process's PATH resolves it — the PATH the shell that ran `fy doctor` handed
    down, which is the shell an agent's git resolves in too. A login shell spawned here (`bash -lc
    'command -v git'`) would answer for the rc files instead: a different shell from the one in
    front of the operator, and no truer."""
    from shutil import which

    return which("git")


def _shim_hook_names(text: str) -> list[str] | None:
    """The hooks the shim routes through its hooks dir, from the INSTALLED shim's own list (the
    shim installs exactly these); ``None`` for a shim with no list — one from before the ref
    check, which has no hooks dir to route through."""
    m = _HOOK_NAMES.search(text)
    return m.group(1).split() if m else None


def _only_root_writes(path: Path, *, sticky_ok: bool = False) -> str | None:
    """Why ``path`` (not followed) isn't root's alone to change; ``None`` when it is, or when it
    doesn't exist (whether it should is the caller's question). ``sticky_ok``: a sticky directory
    others can write still passes — no one else can rename or replace ROOT's entries in it — for
    a directory whose only names that matter already exist and are checked themselves."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):  # its target's owner says nothing about who can swap the link
        return f"{path} is a symlink"
    if st.st_uid != _ROOT_UID:
        return f"{path} owned by uid {st.st_uid}, not root"
    if sticky_ok and st.st_mode & stat.S_ISVTX:
        return None
    if st.st_mode & stat.S_IWOTH or (st.st_mode & stat.S_IWGRP and st.st_gid != _ROOT_GID):
        return f"{path} writable by a non-root user"
    return None


def _git_shim_check():
    """In-box doctor rows for ``[box] git_index_split``: box git IS the shim, and its hooks are
    whole and root's alone. No rows when the split is off — nothing was asked for (the host-wall
    and ssh-port rows' precedent).

    fail = git isn't the shim, or its hooks aren't all installed: the index split / the ref
    checks / the repo's own hooks don't run, so box git can race your computer's git on the shared
    index or move a branch it just moved. warn = everything installed, but a non-root uid could
    rewrite it: the checks run today, so the exposure rather than the loss."""
    if not config.box_git_index_split():
        return
    found = _git_on_path()
    if not found:
        yield _result(
            False,
            "git shim",
            "",
            "no git on PATH — box git has no index split and no ref checks; " + _SHIM_RECREATE,
        )
        return
    real = os.path.realpath(found)
    try:
        with open(real, "rb") as f:
            is_shim = _GIT_SHIM_MARK.encode() in f.read(512)
        text = Path(real).read_text(errors="replace") if is_shim else ""
    except OSError:
        is_shim, text = False, ""
    yield _result(
        is_shim,
        "git shim",
        f"{found} is foldyard's shim (index split + ref checks)",
        f"{found}{f' → {real}' if real != found else ''} is not foldyard's shim — box git runs "
        "without the index split or the ref checks. The image puts another git ahead of "
        "/usr/local/bin on PATH (fix its PATH), or the shim's install failed: " + _SHIM_RECREATE,
    )
    if not is_shim:
        return

    # Where the shim looks for them: beside its REAL path (`${self%/*/*}/libexec`, self = readlink
    # -f "$0"), so a symlink to it on PATH still finds the one install.
    shim = Path(real)
    libexec = shim.parent.parent / "libexec"
    hooks, bindir = libexec / "foldyard-git-hooks", libexec / "foldyard-git-bin"
    names = _shim_hook_names(text)
    broken: list[str] = []
    if names is None:
        broken.append(f"the shim at {shim} predates the ref check (no hooks list)")
    elif not hooks.is_dir():
        broken.append(f"{hooks} missing")
    else:
        # A missing entry is a repo hook that silently never runs, or the ref check itself.
        stray = [n for n in names if os.path.realpath(hooks / n) != real]
        if stray:
            broken.append(f"{hooks} lacks the shim's entry for: {' '.join(stray)}")
    if names is not None and os.path.realpath(bindir / "git") != real:
        broken.append(f"{bindir}/git is not the shim")
    # Root's own entries are only as safe as the directories holding them: whoever can write
    # `bin` can rename the shim away and put a file of its own at its name, and likewise `libexec`
    # for the two dirs and the prefix for `libexec` (which the install makes). These three are the
    # ones the shim's own path arithmetic names (`${self%/*}`, `${self%/*/*}`, `…/libexec`); above
    # the prefix the path is shared with every program in the image (`/usr/bin/git` hangs off
    # `/usr` too), so a non-root-writable `/usr` is a compromised image, not an exposed shim.
    # Sticky is honoured for `libexec` alone: it stops a swap but not an ADDITION, and a new name
    # is harmless only there (the shim looks up nothing in it but its two dirs). In `bin` a planted
    # `readlink` runs first on PATH — the shim's first line; in the prefix a planted `sbin` does
    # the same; a new hook name is one git runs; `foldyard-git-bin` is first on a hook's PATH.
    exposed = [
        p
        for p in (
            *map(_only_root_writes, (shim, hooks, bindir, shim.parent, libexec.parent)),
            _only_root_writes(libexec, sticky_ok=True),
        )
        if p
    ]
    if broken:
        yield _result(
            False,
            "git shim hooks",
            "",
            f"{'; '.join(broken + exposed)} — the ref checks or the repo's own hooks don't run; "
            + _SHIM_RECREATE,
        )
        return
    yield _result(
        True if not exposed else None,
        "git shim hooks",
        f"installed, and only root can change them ({libexec})",
        f"{'; '.join(exposed)} — a non-root process in the box could rewrite them (and, through "
        "the hook links, the shim itself); " + _SHIM_RECREATE + " to reinstall them as root",
    )


def _stack_shadow_check():
    """The stack half of the shadow story: a compose service that bind-mounts part of the checkout
    shares its dependency dirs with the host exactly like an unshadowed box does, and no config
    file states that — only the running container knows. So ask IT, rather than parsing compose
    (podman-compose has no ``config --format json``, and foldyard stays stdlib-only on this path).

    Yields nothing when the stack isn't up: a stack-less project must not get a row about a stack,
    and "no containers" is not a finding. Which is why the 'running' placeholder is emitted only
    AFTER the containers are known — doctor's contract is that every placeholder is resolved by a
    later real row of the same name, and an unconditional one would leave a live UI spinning
    forever on a project that has no stack at all (pinned by test_tui's generator test)."""
    containers = _stack_mounts(active_project())
    if not containers:
        return
    yield ("running", "stack shadowing", "")  # the checkout scan below — let a live UI spin
    checkout = config.repo_root()
    dirs = _artifact_dirs(checkout)
    exposed: dict[str, list[str]] = {}
    for service, binds, masked in containers:
        for src, dest in binds:
            for rel in dirs:
                host = f"{checkout}/{rel}"
                if host != src and not host.startswith(src + "/"):
                    continue
                inside = dest + host[len(src) :]
                # A volume ON the path or on any PARENT of it shadows the dir — `/w:vol` protects
                # `/w/.venv` just as `/w/.venv:vol` does. Walk up rather than test equality.
                probe = inside
                while probe and probe != "/":
                    if probe in masked:
                        break
                    probe = probe.rsplit("/", 1)[0]
                else:
                    exposed.setdefault(rel, []).append(service)
    if not exposed:
        n = len(containers)
        yield _result(True, "stack shadowing", f"{n} container{'' if n == 1 else 's'} clean", "")
        return
    lines = "\n".join(
        f"          {printable(rel)}  →  {', '.join(sorted(set(svcs)))}"  # the box names `rel`
        for rel, svcs in sorted(exposed.items())
    )
    n = len(exposed)
    yield _result(
        None,
        "stack shadowing",
        "",
        f"{n} dependency dir{'' if n == 1 else 's'} left on the host mount by running services"
        "\n      → give each a named volume at that path in the service's compose `volumes:`\n"
        + lines,
    )


# What the walled VM provides in EVERY container it creates (machine-wall.sh): the proxy env
# podman propagates from the VM user's environment, the CA drop-in's trust env, and the npm
# drop-in's proxy settings. NO_PROXY isn't here: it's the consumer's to extend. The proxy and npm
# values are `config.wall_proxy_url()`, which the wall script is given; the CA paths are fixed in
# the script, so they're pinned against it by tests/test_devmode.py, like the names.
_STACK_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
STACK_CA_ENV = {
    "NODE_EXTRA_CA_CERTS": "/etc/fy-proxy-ca.pem",
    "SSL_CERT_FILE": "/etc/fy-proxy-ca-combined.pem",
    "REQUESTS_CA_BUNDLE": "/etc/fy-proxy-ca-combined.pem",
    "GIT_SSL_CAINFO": "/etc/fy-proxy-ca-combined.pem",
}
_STACK_NPM_ENV = ("npm_config_https_proxy", "npm_config_proxy")
STACK_PROVIDED_ENV = (*_STACK_PROXY_ENV, *STACK_CA_ENV, *_STACK_NPM_ENV)
# npm reads its settings case-insensitively, so `NPM_CONFIG_HTTPS_PROXY` overrides the same thing.
_NPM_PROVIDED = {n.lower() for n in STACK_PROVIDED_ENV if n.startswith("npm_config_")}
_STAGED_CA_DIR = ".devbox-ca"  # proxy.stage_ca_for_box: the box's copy, under the checkout


def _overriding_env(environment: object) -> list[str]:
    """The provided names a service's rendered ``environment`` sets to a NON-EMPTY value. An empty
    one is deliberate (a service that only talks to the stack blanks the proxy env), and a bare
    key passes the compose client's own value through — neither replaces foldyard's."""
    if isinstance(environment, dict):
        pairs = [(str(k), v) for k, v in environment.items()]
    elif isinstance(environment, list):
        pairs = [
            (str(e).split("=", 1)[0], str(e).split("=", 1)[1] if "=" in str(e) else None)
            for e in environment
        ]
    else:
        return []
    return [
        name
        for name, value in pairs
        if value is not None
        and str(value) != ""
        and (name in STACK_PROVIDED_ENV or name.lower() in _NPM_PROVIDED)
    ]


def _staged_ca_mounts(volumes: object) -> list[str]:
    """Bind sources under the staged ``.devbox-ca`` dir, short (``src:dst[:mode]``) or long form."""
    from pathlib import PurePosixPath

    sources = []
    for vol in volumes if isinstance(volumes, list) else []:
        if isinstance(vol, str):
            sources.append(vol.split(":", 1)[0])
        elif isinstance(vol, dict) and vol.get("type", "bind") == "bind":
            sources.append(str(vol.get("source") or ""))
    return [src for src in sources if _STAGED_CA_DIR in PurePosixPath(src).parts]


def stack_env_overrides(doc: dict) -> dict[str, list[str]]:
    """``{service: [what it sets]}`` for each service of a rendered compose config that sets what
    the walled VM already provides in every container (:data:`STACK_PROVIDED_ENV`, or a bind of
    the box's staged CA). A service's own setting wins over foldyard's, silently — which is how a
    project that wired these by hand before foldyard provided them keeps a stale proxy port, or a
    CA copy foldyard re-stages only for the box."""
    found: dict[str, list[str]] = {}
    services = doc.get("services")
    for name, svc in (services if isinstance(services, dict) else {}).items():
        if not isinstance(svc, dict):
            continue
        hits = _overriding_env(svc.get("environment"))
        hits += [
            f"the {_STAGED_CA_DIR} mount ({src})" for src in _staged_ca_mounts(svc.get("volumes"))
        ]
        if hits:
            found[str(name)] = hits
    return found


def _rendered_compose() -> dict | None:
    """The stack's rendered ``compose config``, or None when it can't be had — resolved read-only
    (never provisions the VM), bounded, and quiet: doctor's other rows already cover a missing
    worktree or a broken engine."""
    import time

    from . import stack  # lazy: stack imports devmode

    try:
        ctx = stack.resolve(no_machine=True)
        return stack._render_config(ctx, deadline=time.monotonic() + 20)
    except (Exception, SystemExit):
        return None


def _stack_env_override_check():
    """ADVISORY: compose settings that override what the walled VM gives every container. Only
    with the VM firewall on — that's when foldyard provides them (podman propagates the proxy env;
    the boot setup's drop-ins add the CA's and npm's) — and silent without a stack or a render.
    A warn, never a fail: a different value can be right (a private CA bundle)."""
    if not config.machine_wall() or not config.has_compose_stack():
        return
    if config.unadopted_notice() is not None:
        return  # the `adopted config` row says it; resolving would only print the refusal
    doc = _rendered_compose()
    if doc is None:
        return
    found = stack_env_overrides(doc)
    if not found:
        yield _result(
            True, "stack env overrides", "compose leaves foldyard's proxy and CA alone", ""
        )
        return
    lines = "\n".join(f"          {svc}: {', '.join(hits)}" for svc, hits in sorted(found.items()))
    n = len(found)
    yield _result(
        None,
        "stack env overrides",
        "",
        f"{n} service{'' if n == 1 else 's'} set{'s' if n == 1 else ''} what foldyard already"
        " provides in every container; yours takes precedence"
        "\n      → remove it unless you need a different value (e.g. a private CA) —"
        " `fy docs networking`\n" + lines,
    )


def stack_expected_env(proxy_url: str) -> dict[str, str]:
    """What the walled VM gives every container, name → value (:data:`STACK_PROVIDED_ENV`), for
    the proxy URL it was given (``config.wall_proxy_url()``)."""
    return {
        **dict.fromkeys(_STACK_PROXY_ENV, proxy_url),
        **STACK_CA_ENV,
        **dict.fromkeys(_STACK_NPM_ENV, proxy_url),
    }


class EnvFinding(NamedTuple):
    """One thing a running container's environment does differently from what foldyard provides.
    ``kind`` is ``ca`` (a CA variable with another value), ``proxy`` (a proxy or npm variable with
    another address) or ``missing`` (a container that uses the proxy lacks this one; ``value`` and
    ``expected`` stay empty)."""

    kind: str
    name: str
    value: str = ""
    expected: str = ""


def _env_dict(env: Iterable[str]) -> dict[str, str]:
    """``KEY=VAL`` entries as a dict, the last of a repeated key winning; entries without a name
    are dropped."""
    out: dict[str, str] = {}
    for entry in env:
        key, _, value = str(entry).partition("=")
        if key:
            out[key] = value
    return out


def stack_container_env_findings(
    envs: Mapping[str, Iterable[str]], expected: Mapping[str, str]
) -> dict[str, list[EnvFinding]]:
    """``{container: [findings]}`` for each running container whose EFFECTIVE environment
    (``inspect`` → ``Config.Env``, ``KEY=VAL`` entries) differs from what the walled VM provides
    (``expected``, :func:`stack_expected_env`). Effective, so it doesn't matter what set a value: an
    image's ``ENV``, compose, or the VM's defaults. Containers without findings are left out.

    - A provided name set to a different NON-EMPTY value: ``ca`` for a CA variable, ``proxy`` for
      a proxy or npm one (npm reads its settings in any case, so ``NPM_CONFIG_PROXY`` counts). A
      trailing slash on a proxy URL is the same proxy.
    - A container that uses the proxy (a non-empty ``HTTPS_PROXY`` or ``https_proxy``) with a CA
      or npm variable ABSENT: ``missing``. podman applies the VM's defaults when it creates a
      container, so one created before they existed has none until it is recreated.

    An empty value is deliberate and never a finding: blanking the proxy env is how a service that
    only talks to the stack keeps off the proxy, and such a container needs no CA either."""
    npm_names = {n.lower(): n for n in _STACK_NPM_ENV}
    found: dict[str, list[EnvFinding]] = {}
    for container, raw in envs.items():
        env = _env_dict(raw)
        hits: list[EnvFinding] = []
        for name, value in env.items():
            provided = name if name in expected else npm_names.get(name.lower())
            if provided is None or provided not in expected or value == "":
                continue
            want = expected[provided]
            if provided in STACK_CA_ENV:
                if value != want:
                    hits.append(EnvFinding("ca", name, value, want))
            elif value.rstrip("/") != want.rstrip("/"):
                hits.append(EnvFinding("proxy", name, value, want))
        if env.get("HTTPS_PROXY") or env.get("https_proxy"):
            present = {k.lower() if k.lower() in npm_names else k for k in env}
            hits += [
                EnvFinding("missing", name)
                for name in (*STACK_CA_ENV, *_STACK_NPM_ENV)
                if name in expected and name not in present
            ]
        if hits:
            order = {"proxy": 0, "ca": 1, "missing": 2}
            found[container] = sorted(hits, key=lambda f: order[f.kind])
    return found


def _container_env_lines(found: Mapping[str, list[EnvFinding]]) -> list[str]:
    """One line per finding, and one per container for everything it lacks."""
    lines = []
    for container, hits in sorted(found.items()):
        for f in hits:
            if f.kind == "proxy":
                why = "a stale or foreign proxy"
            elif f.kind == "ca" and f.name == "NODE_EXTRA_CA_CERTS":
                why = "Node adds it instead of foldyard's: it must hold the proxy's CA"
            elif f.kind == "ca":
                why = "replaces foldyard's trust: it must hold the proxy's CA"
            else:
                continue
            lines.append(f"{container}: {f.name}={f.value}, not foldyard's {f.expected} ({why})")
        if missing := [f.name for f in hits if f.kind == "missing"]:
            lines.append(
                f"{container}: uses the proxy without {', '.join(missing)}"
                " (created before the VM provided them)"
            )
    return lines


def _stack_container_env_check():
    """ADVISORY: what the stack's RUNNING containers ended up with, against what the walled VM
    provides. The compose row (:func:`_stack_env_override_check`) reads declarations; this one
    reads the effective environment, so it also sees an image's own ``ENV`` and a container
    created before the VM's defaults existed. Same guards as the compose row, silent when nothing
    runs or the engine can't say, bounded by :func:`_stack_containers`. A warn, never a fail."""
    if not config.machine_wall() or not config.has_compose_stack():
        return
    if config.unadopted_notice() is not None:
        return  # the `adopted config` row says it
    containers = _stack_containers(active_project())
    if not containers:
        return
    envs = {}
    for name, spec in containers:
        cfg = spec.get("Config")
        env = cfg.get("Env") if isinstance(cfg, dict) else None
        envs[name] = [str(e) for e in env] if isinstance(env, list) else []
    found = stack_container_env_findings(envs, stack_expected_env(config.wall_proxy_url()))
    n = len(envs)
    if not found:
        yield _result(
            True,
            "stack container env",
            f"{n} running container{'' if n == 1 else 's'} clean"
            " (foldyard's proxy and CA, or off the proxy)",
            "",
        )
        return
    kinds = {f.kind for hits in found.values() for f in hits}
    fixes = []
    if "missing" in kinds:
        fixes.append("recreate containers made before the VM's defaults: `fy down && fy up`")
    if kinds & {"ca", "proxy"}:
        fixes.append(
            "unless you need a different value (a CA bundle holding the proxy's CA), drop it from"
            " compose, or set foldyard's in compose over an image's"
        )
    n = len(found)
    yield _result(
        None,
        "stack container env",
        "",
        f"{n} running container{'' if n == 1 else 's'} differ{'s' if n == 1 else ''} from the"
        " proxy and CA settings foldyard provides"
        + "".join(f"\n      → {fix}" for fix in fixes)
        + " — `fy docs networking`\n"
        + "\n".join(f"          {line}" for line in _container_env_lines(found)),
    )


def _podman_checks():
    """Core (not plugin) host-side checks the whole stack rests on: the podman CLI is
    installed, and its machine is up (or at least ready to start). Host-only — the box has no
    podman (it IS the machine's guest), and doctor's in_box() branch returns before this. The
    machine check is a WARN (not a fail) when stopped/uninitialised: that's the expected
    pre-`fy up` state, and the TUI's `s` key (or `fy up`) brings it up from there."""
    have_podman = _which("podman")
    yield _result(
        have_podman,
        "podman CLI",
        "installed",
        "missing — install podman (your package manager; `brew install podman` on macOS)",
    )
    if not have_podman:
        return  # nothing to inspect without the CLI; the row above already flagged it
    if retired := config.retired_backend():
        yield _result(False, "machine backend", "", retired_block(retired).removeprefix("✗ "))
        return
    ok = _BACKEND.available()
    yield _result(
        ok, f"{_BACKEND.cli} CLI", "installed", f"missing — install it: {_BACKEND.install_hint}"
    )
    if not ok:
        return
    machine = PODMAN_MACHINE
    label = f"{_BACKEND.name} machine"
    state = machine_state()  # 'running' | 'stopped' | 'unknown' (unknown ⇒ not initialised)
    if state == "running":
        yield _result(True, label, f"{machine} running", "")
    elif state == "stopped":
        yield _result(None, label, "", f"{machine} stopped — `fy up` (or press s) starts it")
    else:
        yield _result(None, label, "", f"{machine} not initialised yet — `fy up` creates it")


def _ssh_port_check():
    """The Lima VM's ssh forward vs its band's port, where foldyard pins it at all (Podman
    Desktop followed — otherwise Lima picks one per start and any is fine). A stale pin (the
    band moved; a port leaked from elsewhere) makes Podman Desktop's entry point nowhere, and a
    start on a port that is taken waits forever for ssh. Silent when it matches."""
    from . import podman_desktop  # stdlib-only, but only this row needs it

    if not podman_desktop.following():
        return
    have, want = _BACKEND.ssh_port(PODMAN_MACHINE), config.machine_ssh_port()
    if not have or have == want:
        return
    yield _result(
        None,
        "ssh port",
        "",
        f"{PODMAN_MACHINE}'s ssh forward is :{have}, not its port range's :{want} — "
        "`fy machine stop` then `fy up` re-pins it",
    )


def _to_box_check():
    """ADR-0033's to-box (lima): shared READ-ONLY with the VM and every box, where the VM's share
    type enforces that outside the guest; otherwise there is none, and this says why. Read from
    the instance's effective config — no ssh. Silent before the VM exists."""
    if not _BACKEND.exists(PODMAN_MACHINE):
        return
    from . import boxmounts
    from .machine_backend import Mount

    vmtype = _BACKEND.vmtype(PODMAN_MACHINE)
    if not boxmounts.mount_type_for(vmtype):
        yield _result(
            True,
            "to-box",
            f"none — this VM's hypervisor ({vmtype or 'Lima’s default'}) can't make a share "
            "read-only outside the guest (vz or qemu can); a monitor hook's file goes where "
            "`--file` says",
            "",
        )
        return
    to_box = str(boxmounts.to_box_dir())
    want_type = boxmounts.mount_type_for(vmtype)
    listed = Mount(to_box, to_box, writable=False) in (_BACKEND.mount_set(PODMAN_MACHINE) or [])
    have_type = _BACKEND.mount_type(PODMAN_MACHINE)
    yield _result(
        (listed and have_type == want_type) or None,
        "to-box",
        f"shared read-only with the VM and every box ({to_box}; {vmtype}/{want_type})",
        f"shared by {have_type or 'an unknown type'}, not {want_type}, which can't hold it "
        "read-only outside the guest (Lima's override.yaml?) — `fy machine stop && fy up` refuses "
        "until it's fixed"
        if listed
        else "not shared yet — the VM's mount set predates it: `fy machine stop && fy up`",
    )


def _host_wall_check():
    """The operator's host-wall install (`[machine] host_firewall`, lima), PROBED — foldyard can't
    read the table back without root, and one that is there may hold the ID of a slice that no
    longer exists (a host reboot). Independent of the VM's lifecycle: the row is the same
    whether the VM is up or not, because the install is bound to the user manager, not the VM.
    Silent when the option is off — most consumers — so the row only ever appears where it
    means something."""
    if not config.machine_host_wall():
        return
    from . import hostwall  # stdlib-only, but only this row needs it

    fix = "`fy machine host-firewall` prints the files and the install steps"
    if not hostwall.available():
        yield _result(False, "host firewall", "", "wanted, but this host has no nft / cgroup v2")
        return
    if not hostwall.slice_path(PODMAN_MACHINE):
        yield _result(None, "host firewall", "", f"not set up — {fix} (and creates the slice)")
        return
    yield ("running", "host firewall", "")  # the probe below spawns a child — let a live UI spin
    res = hostwall.probe(PODMAN_MACHINE)
    yield _result(
        res.enforcing,
        "host firewall",
        f"enforcing ({res.detail()})",
        f"NOT enforcing ({res.error or res.detail()}) — {fix}",
    )


def _guest_monitor_check():
    """The guest monitor (`[machine] monitor = "observe"`, lima), read from the guest's OWN report
    over ssh as the VM user — never from the host's memory of what it recorded. Silent when the
    option is off. Never red: the monitor only observes, so "not observing" is a warning."""
    if config.machine_monitor() == "off":
        return
    from . import monitor  # only this row needs it

    if _BACKEND.state(PODMAN_MACHINE) != "running":
        yield _result(None, "guest monitor", "", "the VM isn't running — `fy up` starts it")
        return
    yield ("running", "guest monitor", "")  # ssh into the guest — let a live UI spin
    report = monitor.guest_report(_BACKEND, PODMAN_MACHINE)
    if report is None:
        yield _result(None, "guest monitor", "", "can't reach the VM over ssh to read its report")
        return
    problem = report.problem(monitor.render(True)[1])
    yield _result(
        None if problem else True,
        "guest monitor",
        f"observing (Tetragon {monitor.TETRAGON_VERSION}, {monitor.POLICY} loaded)",
        f"NOT observing — {problem}; `fy machine stop && fy up` re-provisions it",
    )
    yield from _monitor_events_check()


def _forwarder_check():
    """The attributing forwarder (`[machine] attribution = "record"`, lima), read from the guest's
    OWN report over ssh as the VM user. Silent when the option is off. Red when it isn't serving:
    it is the only way from a container to the proxy, so a forwarder that isn't serving means no
    egress for anything in the VM (it fails closed)."""
    if config.machine_attribution() == "off":
        return
    from . import forwarder  # only this row needs it

    if _BACKEND.state(PODMAN_MACHINE) != "running":
        yield _result(None, "forwarder", "", "the VM isn't running — `fy up` starts it")
        return
    yield ("running", "forwarder", "")  # ssh into the guest — let a live UI spin
    report = forwarder.guest_report(_BACKEND, PODMAN_MACHINE)
    if report is None:
        yield _result(None, "forwarder", "", "can't reach the VM over ssh to read its report")
        return
    problem = report.problem(forwarder.render(True)[1])
    yield _result(
        not problem,
        "forwarder",
        f"serving — proxy requests carry the container they came from ({_fwd_stats(report)})",
        f"NOT serving — {problem}; nothing in the VM reaches the proxy until it is: "
        "`fy machine stop && fy up` re-provisions it",
    )
    yield _snapshots_check()


def _snapshots_check():
    """Whether the supervisor is snapshotting the engine's containers — what a stamp's address is
    resolved against (:mod:`foldyard.attribution`). Stale: the Network Log can only show raw
    addresses for what happened since. Never red: the rows themselves are kept either way."""
    from . import attribution

    age = attribution.snapshots_age()
    if age is None:
        why = "none yet — is the supervisor running? `fy host`"
    elif age > 3 * attribution.SNAPSHOT_EVERY:
        why = f"the last was {age:.0f}s ago — is the supervisor running? `fy host`"
    else:
        why = ""
    return _result(
        None if why else True,
        "container snapshots",
        f"taken {age or 0:.0f}s ago — what the Network Log names a stamp's container from",
        f"{why}; until they run, the Network Log shows a stamp's raw address",
    )


def _fwd_stats(report) -> str:
    """The forwarder's own counts (``/run/fy-fwd/stats``), in words; ``"no traffic yet"``."""
    import json

    try:
        stats = json.loads(report.stats) if report.stats else {}
    except ValueError:
        stats = {}
    if not isinstance(stats, dict) or not any(stats.values()):
        return "no traffic yet"
    redialled = stats.get("redials", 0)
    return (
        f"{stats.get('bridge', 0)} from bridge containers, {stats.get('vm', 0)} from the VM's "
        f"own namespace, {stats.get('refused', 0)} refused"
        + (f", {redialled} slow connects re-dialled" if redialled else "")
    )


def _monitor_events_check():
    """Whether the guest's events are reaching this computer: the supervisor's pull, read from
    its cursor (no ssh here). Stale = the supervisor isn't pulling (`fy host restart`)."""
    import time

    from . import monitorevidence, monitorlog, monitorstore

    cur = monitorlog.Cursor.load()
    age = time.time() - cur.pulled if cur.pulled else None
    budget_note = monitorstore.budget_setting()[1]
    counts = f"{cur.stored} stored, {cur.gaps} lost in transit, {cur.forged} failed the signature"
    crossed = monitorlog.crossing_note()
    if cur.forged:
        why = f"{cur.forged} spool lines failed their signature — something altered them in transit"
    elif cur.error:
        why = f"the last pull failed: {monitorlog.printable(cur.error)}"
    elif age is None:
        why = "nothing pulled yet — is the supervisor running? `fy host`"
    elif age > 60:
        why = f"last pull {age:.0f}s ago — is the supervisor running? `fy host`"
    elif monitorstore.index_note():
        why = monitorlog.printable(monitorstore.index_note())
    elif budget_note:
        why = budget_note
    else:
        why = monitorevidence.note()
    if crossed:  # what the box did, before how the pull is doing
        why = f"{crossed}; `fy monitor` shows them" + (f" — and {why}" if why else "")
    yield _result(
        None if why else True,
        "monitor events",
        f"pulled {age or 0:.0f}s ago ({counts}); {monitorlog.store_summary()}; `fy monitor` "
        "shows them",
        why,
    )


def _monitor_hooks_check():
    """The operator's monitor hooks (host-only config), from the delivery state the supervisor
    saves — no ssh, so they show with the VM down too. Silent when the monitor is off. Warn,
    never fail: a hook forwards what `fy monitor` already holds."""
    if config.machine_monitor() == "off":
        return
    import time

    from . import monitorhooks, monitorstore

    hooks, errors = monitorhooks.load()
    if errors:
        yield _result(
            None,
            "monitor hooks",
            "",
            f"{len(errors)} skipped by the supervisor — {errors[0]}; `fy monitor hook`",
        )
    elif not hooks:
        yield _result(
            True,
            "monitor hooks",
            "none — the events stay in `fy monitor`; `fy monitor hook add` sends them on to a "
            "file, a program or a URL",
            "",
        )
    states, now = monitorhooks.load_state(), time.time()
    grew = monitorstore.last_event_recv()
    for hook in hooks:
        st = states.get(hook.name)
        kind, _ = monitorhooks.target(hook)
        why = "; ".join(monitorhooks.problems(st, now, grew))
        yield _result(
            None if why else True,
            f"monitor hook {hook.name}",
            f"{kind}: {monitorhooks.progress(hook, st, now)}",
            f"{kind}: {why} — `fy monitor hook`",
        )


def doctor_cli(deep: bool) -> int:
    marks = {"ok": "\033[32m✓\033[0m", "warn": "\033[33m○\033[0m", "fail": "\033[31m✗\033[0m"}
    print(
        f"Doctor — setup checks {'in the box' if in_box() else 'on your computer'}"
        + (" (deep: live IAM probes)" if deep else " (fast; `doctor deep` adds live IAM probes)")
    )
    worst = 0
    for status, name, detail in doctor(deep):
        if status == "running":
            continue  # live-UI spinner placeholder; the real result follows
        print(f"  {marks[status]} {name:<28} {detail}")
        worst = max(worst, {"ok": 0, "warn": 0, "fail": 1}[status])
    return worst


# ── the dashboard ──────────────────────────────────────────────────────────────────


def _countdown(iso: str) -> str:
    exp = _parse(iso)
    if exp is None:
        return "?"
    left = int((exp - now()).total_seconds())
    return f"{left // 60}m{left % 60:02d}s" if left > 0 else "EXPIRED"


def _box_env_drift(project: str | None = None) -> list[EnvDrift]:
    """How the running dev box's create-time env differs from the config's now (``box.env_drift``'s
    items); ``[]`` when it matches, there's no box, or nothing could be read. Best effort, via the
    engine.

    The same comparison `fy box up` makes on a running box, over the create path's own derivation
    — so this no longer keeps a copy of the creation rules (the keyless-only copy it had mis-fired
    on every at-rest box, 2026-09-26, and never saw `[[inject]]` or `[box].env`). What tracks the
    MODE is host-side and reconciled live (the proxy's rules, the gcp minter), so the box env never
    depends on a rung: only the config moving under it needs a new box. In the box, what only your
    computer knows (its clock, the proxy CA's host path) is left out."""
    project = project or os.environ.get("PODMAN_PROJECT") or config.project_prefix()
    try:
        from . import box  # lazy: the box tier is only needed when there's a box to compare

        mode_env = {k: os.environ.get(k, v) for k, v in derive_env(read()["mode"]).items()}
        return box.env_drift(
            config.engine(),
            f"{project}-devbox",
            {**_engine_env(), **mode_env},
            project=project,
            host_facts=not in_box(),
            timeout=5,
        )
    except (Exception, SystemExit):
        return []


def _box_env_hint_text(drift: Iterable[object]) -> str:
    """The one-line nag for ``drift``: `fy box up` alone keeps a running box, hence the recreate."""
    names = ", ".join(map(str, drift))
    return f"⚠ dev box env out of date ({names}) — apply with: fy box recreate"


def _box_env_hint(project: str | None = None) -> str | None:
    """:func:`_box_env_drift` as the dashboards' one-line nag; None when there's nothing to say.
    A difference in your computer's clock settings alone is said the same way — it's `fy state`
    (``reconcile.BoxEnvScope``) that counts it as a warning rather than drift."""
    drift = _box_env_drift(project)
    return _box_env_hint_text(drift) if drift else None


def show() -> int:
    state = read()
    mode, expires = state["mode"], state["expires"]

    if in_box():
        # The mirror is informational; daemon status comes from the supervisor's
        # heartbeat, with a live cross-check against the host where possible.
        written = _parse(state["written"] or "")
        age = int((now() - written).total_seconds()) if written else None
        stale = age is None or age > 15
        print(
            f"Dev mode (mirror: {state['source']}"
            + (f", {age}s old" if age is not None else "")
            + ")"
        )
        daemons = state["daemons"] or {}
    else:
        print(f"Dev mode (authoritative: {state['source']})")
        stale = False
        daemons = daemon_status(mode)

    defaults = axis_defaults()
    if all(v == defaults[a] for a, v in mode.items()):
        print("  fully offline — emulators only, zero secrets (the default)")

    # Capability-probe results (plugins' capability_probes, run by the supervisor): the box's
    # slice rides its mirror; the host reads the project state file keyed by worktree. A missing
    # entry is "no claim" — only a probed-and-failing capability marks an axis DEGRADED.
    degraded = dict(degraded_capabilities(mode))

    blurb = mode_blurb()
    axis_daemons = axis_daemon()
    emergency_rungs = emergency()
    for axis in axes():
        value = mode[axis]
        line = f"  {axis:<7} {value:<5} {blurb[(axis, value)]}"
        if axis in expires:
            line += f"   [expires in {_countdown(expires[axis])}]"
        if axis in degraded:
            line += f"   ⚠ DEGRADED — {degraded[axis]}"
        dn = axis_daemons.get(axis)  # axis → its daemon name (plugin-declared); None ⇒ no daemon
        daemon = daemons.get(dn) if dn else None
        if value != defaults[axis] and dn:
            if daemon:
                up = daemon.get("up")
                if daemon.get("blocked"):  # the supervisor refused to launch it — and says why
                    mark = f"○ BLOCKED — {daemon['blocked']}"
                else:
                    mark = "● up" if up else "○ DOWN — `fy host restart` on the host"
                if stale:
                    mark += " (status stale — supervisor heartbeat missing?)"
                line += f"   [{daemon.get('label', '')}: :{daemon.get('port')} {mark}]"
            else:
                line += "   [daemon status unknown]"
        print(line)
        scope = scope_summary(axis) if value != defaults[axis] else ""
        if scope:
            print(f"          scope: {scope}")

    if any(mode[axis] in emergency_rungs.get(axis, ()) for axis in axes()):
        print("  ⚠ EMERGENCY user-credential mode is ON — auto-reverts at expiry.")

    # The stored state can drift incoherent without a set (a TTL expiry reverts one axis while a
    # dependent one persists) — set_mode would refuse this combination, so surface it here too.
    for sev, msg in registry().mode_issues(mode):
        print(f"  {'✗' if sev == 'error' else '⚠'} {msg}")

    hint = _box_env_hint()
    if hint:
        print(f"  {hint}")
    if not in_box():
        wanted = desired_daemons(mode)
        if wanted and not all(d["up"] for d in daemons.values()):
            print("  host daemons down:  `fy host restart`  (`fy host` says why, `fy host logs`)")
        # Built from the LIVE axes (not a fixed string) so the advertised commands always match the
        # active registry — a different consumer/worktree can have a different axis set.
        axis_spec = " ".join(f"{axis}={'|'.join(rungs)}" for axis, rungs in axes().items())
        print(f"  change with:  fy mode {axis_spec} [ttl=1h]")
    return 0


# ── the test clock (fy clock — TTL machinery without the waiting) ───────────────────


def clock_cli(args: list[str]) -> int:
    """``fy clock`` — show/skew the posture clock (TESTING aid; docs/testing-modes.md).

    ``fy clock`` shows the current skew; ``fy clock ff 2h`` fast-forwards every devmode reader
    (TTL expiry, countdowns, the supervisor's revert+settle) by writing the host-side offset
    file; ``fy clock reset`` returns to real time. Host-only for writes — the box must not skew
    the host's view of time (the offset lives in the host home, like the mode file)."""
    offset = clock_offset()
    if not args:
        skew = f"+{int(offset)}s" if offset else "none (real time)"
        print(f"mode clock skew: {skew}   now(): {_iso(now())}")
        if offset:
            print("  reset with: fy clock reset")
        return 0
    if in_box():
        raise SystemExit("✗ clock changes are host-only (the box must not skew the host clock).")
    if args[0] == "reset":
        config.clock_offset_file().unlink(missing_ok=True)
        print(f"✓ mode clock reset to real time (now(): {_iso(now())})")
        return 0
    if args[0] == "ff" and len(args) == 2:
        text = args[1].strip().lower()
        mult = {"s": 1, "m": 60, "h": 3600}.get(text[-1:], None)
        try:
            seconds = int(text[:-1]) * mult if mult else int(text)  # unclamped, unlike parse_ttl
        except ValueError:
            raise SystemExit(f"✗ can't parse duration {args[1]!r} (use 90s / 30m / 2h)") from None
        if seconds <= 0 or seconds + offset > _MAX_CLOCK_OFFSET:
            raise SystemExit(
                f"✗ fast-forward must be positive and keep the total skew under "
                f"{int(_MAX_CLOCK_OFFSET)}s: {args[1]!r}"
            )
        path = config.clock_offset_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{int(offset) + seconds}\n")
        print(f"✓ mode clock fast-forwarded {text} (total skew +{int(offset) + seconds}s)")
        print("  the supervisor picks this up within a tick; `fy clock reset` undoes it.")
        return 0
    raise SystemExit(f"usage: foldyard clock [ff <90s|30m|2h>|reset] (got {' '.join(args)!r})")


# ── CLI ────────────────────────────────────────────────────────────────────────────


def _capture_secrets_for(updates: dict[str, str], asked: str) -> None:
    """Ask for what the prospective posture lacks BEFORE it is written: a Ctrl-C at the prompt
    then leaves the posture unchanged, and the proxy's warm-up never runs against an empty
    host.env. A REFUSED entry leaves it unchanged too, as the TUI's dialog does: the operator
    meant to give the key, and a switch armed without one only fails later. An empty entry is a
    choice (arm now, add the key later) and applies. Without a TTY it warns and carries on —
    same non-blocking contract as box-up. ``asked`` is the command's arguments as given, ``ttl=``
    included, for the rerun hint."""
    from . import keyless

    statuses = keyless.capture_secrets(
        config.host_env_file(),
        missing_secrets(updates),
        interactive=sys.stdin.isatty(),
        prompt=getpass.getpass,  # hides the paste — a real secret
        echo=lambda m: print(m, file=sys.stderr),
    )
    if "mismatch" in statuses:
        raise SystemExit(f"✗ mode unchanged — run `fy mode {asked}` again to give the key.")


def _refuse_a_ttl_nothing_carries(updates: dict[str, str]) -> None:
    """Only an emergency rung expires; ``set_mode`` drops a TTL on anything else. Accepting it
    would let the operator believe a posture lapses when it never will."""
    rungs = emergency()
    if any(value in rungs.get(axis, ()) for axis, value in updates.items()):
        return
    asked = " ".join(f"{axis}={value}" for axis, value in updates.items())
    ttld = ", ".join(f"{axis}={r}" for axis, rs in rungs.items() for r in rs) or "none here"
    raise SystemExit(
        f"✗ ttl= would be ignored: {asked} doesn't expire. Only emergency levels carry a TTL "
        f"({ttld}); drop the ttl, or mark an [[inject]] switch `emergency = true`."
    )


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "show"
    if cmd == "show":
        return show()
    if cmd == "set":
        updates: dict[str, str] = {}
        ttl: int | None = None
        for arg in argv[1:]:
            if "=" not in arg:
                raise SystemExit(f"✗ expected switch=value or ttl=…, got {arg!r}")
            key, value = arg.split("=", 1)
            if key == "ttl":
                ttl = parse_ttl(value)
            else:
                updates[key] = value
        if not updates:
            raise SystemExit("✗ nothing to set (e.g. `fy mode gcp=logs github=on ttl=1h`)")
        if ttl is not None:
            _refuse_a_ttl_nothing_carries(updates)
        if not in_box():  # set_mode refuses in-box anyway; don't prompt for a secret first
            validate_updates(updates)  # …nor for a mode set_mode would refuse
            _capture_secrets_for(updates, " ".join(argv[1:]))
        set_mode(updates, ttl)
        return show()
    if cmd == "env":
        state = read()
        for key, value in derive_env(state["mode"]).items():
            print(f'export {key}="${{{key}:-{value}}}"')
        return 0
    if cmd == "doctor":
        return doctor_cli(deep="deep" in argv[1:])
    if cmd == "clock":
        return clock_cli(argv[1:])
    if cmd == "workspaces":
        for ws in workspaces():
            stack = "engine?" if ws["containers"] is None else f"{ws['containers']} containers"
            box = "devbox up" if ws["devbox"] else "no devbox"
            name, branch, path = (printable(ws[k]) for k in ("name", "branch", "path"))
            print(f"  {name:<16} {branch:<28} {stack:<16} {box}   {path}")
        return 0
    raise SystemExit(
        f"usage: foldyard mode [show|set switch=value… [ttl=…]|env|doctor [deep]|clock|"
        f"workspaces] (got {cmd!r})"
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
