"""The dev box — `foldyard box build|up|shell|down|ps` (the `[box]` table — docs/configuration.md).

A long-lived, per-worktree container ON the rootless machine, with the (worktree's) repo +
the machine's podman socket, so an agent inside drives the WHOLE stack exactly like the
engine verbs do. SAFE because the machine is rootless + mounts only the repo (the escape
test is refused — `foldyard verify`). Long-lived so MULTIPLE sessions attach as separate
`exec` shells into the ONE per-worktree box.

DELIBERATELY no ~/.ssh mount, no SSH-agent forwarding, no gh/GITHUB_TOKEN: the box gets the
full local git toolkit (via the mounted .git) but NO credential to reach the origin — prompt
injection / malicious deps can't push or exfiltrate via push. The one thing that DOES forward
credentials in is an editor attach (VS Code's Dev Containers: the host's SSH agent and git
credential store, unswitchable host-side) — neutralised in-box by ``_HARDEN_SNIPPET``.

Faithful port of the `devbox` recipe. Project-specific values come from `[box]`
in foldyard.toml (image · shadow_volumes · caches · warmup · env · sock_in_vm · tools ·
bootstrap); the credential box env/mounts (the proxy CA + env, the ``[[inject]]`` dummies, the gcp
metadata host + SA label) AND the agent/editor volumes + installs (Claude, VS Code) come from the plugins
(`registry().box_args` + `registry().box_bootstrap`), each gated on its config table — so a
table-less consumer gets a plain shell box. Core here keeps only the socket, the shared tools
prefix, caches, the foldyard self-install, and `fy claude` (the launcher).

VALIDATION CAVEAT: box CREATION can't be exercised from inside the box (it would recreate the
running box). The command assembly is golden-tested (engine mocked) + faithful to the recipe;
`up`/`build` want a host / fresh-box run. `shell`/`ps` are safe everywhere; `down`/`recreate` are
refused in a box.
"""

from __future__ import annotations

import contextlib
import fcntl
import getpass
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import IO, NamedTuple

from . import (
    boximage,
    boxmounts,
    boxworktree,
    buildlog,
    config,
    crossinject,
    crossmask,
    guestcompose,
    hostclock,
    hostgit,
    keyless,
    machine,
    mountwrite,
    sandbox,
    stack,
)
from .plugins import registry
from .term import printable

# TOML's bare-key alphabet, and its two non-finite floats — both for `_toml_value`/`_toml_key`,
# which render `[codex.config]` back into the TOML syntax `codex -c` parses.
_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_INF = float("inf")


def _err(*a: object) -> None:
    print(*a, file=sys.stderr, flush=True)


def _echo(cmd: list[str]) -> None:
    _err("+ " + " ".join(shlex.quote(c) for c in cmd))


def _ctx():
    """The resolved stack context (env carries PODMAN_PROJECT / FOLDYARD_CHECKOUT / the
    derived mode env that the plugin box_args read: FY_PROXY, GCP_METADATA_HOST, DEVBOX_SA)."""
    return stack.resolve()


def _names(ctx) -> tuple[str, str]:
    return f"{ctx.project}-devbox", f"{ctx.project}_default"


def shadow_volume(box: str, d: str) -> str:
    """The named volume box ``box`` mounts over its ``[box].shadow_volumes`` dir ``d``. A worktree a box
    made takes the name its own box would use (:mod:`foldyard.boxworktree`)."""
    return f"{box}-shadow-" + d.replace("/", "-").replace(".", "-")


def engine_env() -> tuple[str, dict]:
    """``(engine, env)`` for a one-off container run — no machine provisioning (``no_machine``), so a
    caller that only wants to run something in the yard doesn't create a VM to find out it can't.
    Used by ``worktree.init_config``, which runs the consumer's init script in a container instead of
    on the host."""
    ctx = stack.resolve(no_machine=True)
    return ctx.env.get("ENGINE") or config.engine(), ctx.env


def image_exists(engine: str, image: str, env: dict) -> bool:
    out = subprocess.run(
        [engine, "image", "inspect", image], env=env, capture_output=True, text=True
    )
    return out.returncode == 0


def _running(engine: str, box: str, env: dict) -> bool:
    out = subprocess.run(
        [engine, "ps", "-q", "-f", f"name=^{box}$", "-f", "status=running"],
        env=env,
        capture_output=True,
        text=True,
    )
    return bool(out.stdout.strip())


def _exists(engine: str, box: str, env: dict) -> bool:
    out = subprocess.run(
        [engine, "ps", "-aq", "-f", f"name=^{box}$"], env=env, capture_output=True, text=True
    )
    return bool(out.stdout.strip())


def _baked_env(engine: str, box: str, env: dict, key: str) -> str | None:
    """The value of env var ``key`` baked into the running box at create time, or None. Used to
    detect config that a running box can't pick up live (it's frozen in the container's env)."""
    out = subprocess.run(
        [engine, "inspect", box, "--format", "{{range .Config.Env}}{{println .}}{{end}}"],
        env=env,
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        return None
    for line in out.stdout.splitlines():
        name, sep, val = line.partition("=")
        if sep and name == key:
            return val
    return None


def _oci_runtime(engine: str, box: str, env: dict) -> str:
    """The runtime the engine recorded for ``box`` at create (``runsc-fy`` under the gVisor
    posture, ``crun`` otherwise) — the fact, not the config's wish."""
    out = subprocess.run(
        [engine, "inspect", box, "--format", "{{.OCIRuntime}}"],
        env=env,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip() if out.returncode == 0 else ""


def _warn_stale_runtime(engine: str, box: str, env: dict) -> None:
    """The runtime a box runs under is fixed at create. A box created before ``[machine].runtime``
    was adopted keeps running under the VM's runtime (and vice versa), so an "already up" that
    said nothing would be reporting a hardened box that isn't. Best-effort, like the port-band
    nag: silent when the baked value can't be read."""
    baked = (_baked_env(engine, box, env, sandbox.BAKED_ENV) or "").strip()
    wanted = "gvisor" if sandbox.wanted() else ""
    if baked == wanted:
        return
    have = baked or "the VM engine's own runtime"
    want = wanted or "the VM engine's own runtime"
    print(
        f"⚠ dev box {box} runs under {have}, but [machine].runtime now asks for {want}. "
        "The runtime is fixed at create: `fy box recreate`."
    )


def _warn_stale_proxy_port(engine: str, box: str, env: dict) -> None:
    """A box created before its project's port band moved (foldyard upgrade that introduced bands,
    or a registry re-allocation) has ``FY_PROXY_PORT`` baked at the OLD base, while the host
    supervisor now serves the proxy at the NEW base — so the box's egress (incl. keyless agent
    auth) connection-refuses with nothing linking it to the move. Env can't change in a running
    box, so nag to recreate. Best-effort: silent if we can't read the baked value."""
    baked = _baked_env(engine, box, env, "FY_PROXY_PORT")
    if baked is None:
        return
    try:
        current = config.proxy_port_base()
    except (OSError, RuntimeError, ValueError):  # a nag must never crash `fy box up`
        return
    if baked.strip() and baked.strip() != str(current):
        print(
            f"⚠ dev box {box} was built for proxy port {baked.strip()}, but this project's proxy "
            f"now serves :{current} (its port range moved). The box's egress — including keyless "
            f"agent auth — will connection-refuse until you recreate it: `fy box recreate`."
        )
        return
    # The range held, but this worktree's offset moved: it had shared one with a sibling (their
    # names hash to one slot) until the host recorded each its own. The proxy URL names the port.
    was = (_baked_env(engine, box, env, "HTTPS_PROXY") or "").strip().rpartition(":")[2]
    now = env.get("FY_PROXY", "").rpartition(":")[2]
    if was and now and was != now:
        print(
            f"⚠ dev box {box} was built for proxy port {was}, but this worktree's proxy now serves "
            f":{now} (its port offset moved: it had shared one with another worktree, or a pin "
            f"changed). The box's egress will connection-refuse until you recreate it: "
            f"`fy box recreate`."
        )


def _warn_stale_pooled_ports(engine: str, box: str, env: dict) -> None:
    """A running box publishes each worktree it knows on the pooled port baked at create
    (``FY_WORKTREE_PORTS``), else on its band. `fy worktree add <name>` again moves a worktree onto
    the pool, and this box's `WORKTREE=<name> fy up` would still publish the old port. Name each
    worktree whose port moved since. One added since isn't stale: the box reads it from the to-box,
    or refuses it by name (``stack.PortsUnknown``). Best-effort: silent if anything can't be read."""
    try:
        raw = _baked_env(engine, box, env, "FY_WORKTREE_PORTS")
        if raw is None:
            return
        baked = json.loads(raw)
        if not isinstance(baked, dict):
            return
        pools, bases = config.port_pools(), config.port_bases()
        offsets = stack.worktree_offsets()
        moved = []
        for name, ports in sorted(stack.worktree_ports().items()):
            known = baked.get(name)
            if not isinstance(known, dict):
                continue
            for key, now in ports.items():
                was = known.get(key)
                if not (isinstance(was, int) and was in pools.get(key, ())):
                    was = bases[key] + offsets.get(name, stack._hashed_offset(name))
                if was != now:
                    moved.append(f"{name} ({key} {was} → {now})")
    except Exception:  # a nag must never crash `fy box up`
        return
    if moved:
        print(
            f"⚠ dev box {box} was made before these worktrees' ports moved to their [ports] pool: "
            f"{', '.join(moved)}. A stack it brings up for one would publish the old port; "
            "recreate it: `fy box recreate`."
        )


def _installed_foldyard(engine: str, box: str, env: dict) -> str | None:
    """The version of the foldyard a running box ACTUALLY has on its PATH, or None when nothing
    answers (no install, a broken one, or one too old to know ``--version``).

    Asked of the box rather than read from a create-time stamp: a stamp records what the host
    MEANT to install, and the bootstrap's foldyard step is skipped when a matching foldyard is
    already present — so on an image that bakes one, or a tool dir retained across recreates via
    ``[box].caches`` / a ``UV_TOOL_DIR`` pin in ``[box].env``, a stamp would report the host's
    version over whatever the box kept. The same ``bash -lc`` login-shell route as ``fy box exec``,
    so PATH resolves the install the way an attached shell would."""
    out = subprocess.run(
        [engine, "exec", box, "bash", "-lc", "foldyard --version"],
        env=env,
        capture_output=True,
        text=True,
    )
    got = out.stdout.strip().splitlines()
    return got[-1].strip() if out.returncode == 0 and got else None


def _warn_stale_foldyard(engine: str, box: str, env: dict) -> None:
    """Nag when a running box's foldyard is not the one the host now runs.

    The bootstrap installs foldyard only on a freshly CREATED box, so a host upgrade leaves the
    two sides on different versions indefinitely while every `fy box up` in between says "already
    up". It stays silent until something in the box misreads config an older fy ignores — at which
    point the symptom is a version-window refusal (compat.py) whose own fix is this recreate.

    Inequality rather than "older": a downgrade is drift too, and the box tracks the host either
    way. No answer at all (nothing installed, a broken install, a foldyard too old to know
    ``--version``) is drift as well — the recreate reinstalls it — like the absent
    CLAUDE_CONFIG_DIR/CODEX_HOME rows.
    """
    from . import __version__

    installed = _installed_foldyard(engine, box, env)
    if installed == __version__:
        return
    was = f"foldyard {installed}" if installed else "no working foldyard"
    print(
        f"⚠ dev box {box} has {was} installed, but your computer now runs foldyard {__version__}. The "
        "bootstrap that installs it runs only on a freshly created box, so `fy box up` alone "
        "won't move it: `fy box recreate`."
    )


def _warn_predates_box_dirs(engine: str, box: str, env: dict) -> None:
    """A box created before the to-box and from-box (ADR-0033) has no to-box, and binds its agents'
    transcripts into the checkout. It still works — the sync reads both places for this release —
    but both binds are create-time."""
    if not machine.from_box_mounted():
        return
    if _baked_env(engine, box, env, boxmounts.ENV_FROM_BOX) is not None:
        return
    agents = config.claude_enabled() or config.codex_enabled() or config.copilot_enabled()
    print(
        f"⚠ dev box {box} predates foldyard's to-box and from-box: it has no "
        f"{boxmounts.TO_BOX_IN_BOX}"
        + (" and binds its transcripts into the checkout" if agents else "")
        + ". Recreate it: `fy box recreate`."
    )


def _box_image_fingerprint(main: Path) -> str:
    """Fingerprint the inputs Foldyard owns for a dev-box image.

    A tag only says an image exists; it does not say it was built from the current Dockerfile.
    Track the Dockerfile plus configured build shape so ``box up`` can reject an obsolete cached
    image. Consumer files copied from the wider build context remain the consumer's responsibility
    (``fy box build`` explicitly rebuilds those).
    """
    return boximage.image_fingerprint(config.box_image(), main)


def _fingerprint(engine: str, kind: str, target: str, env: dict) -> str | None:
    """Read Foldyard's build fingerprint from an image or a running container."""
    cmd = [engine]
    if kind == "image":
        cmd.append("image")
    cmd += [
        "inspect",
        target,
        "--format",
        f'{{{{ index .Config.Labels "{boximage.FINGERPRINT_LABEL}" }}}}',
    ]
    out = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if out.returncode != 0:
        return None
    value = out.stdout.strip()
    return value if value and value != "<no value>" else None


def _attach_hint(worktree: str) -> str:
    return f"WORKTREE={worktree} fy box shell" if worktree else "fy box shell"


def _start_hint(worktree: str) -> str:
    return f"WORKTREE={worktree} fy box up" if worktree else "fy box up"


def _start_it(worktree: str) -> str:
    """The "start it" half of a not-running refusal. From a box it says where: `fy box up` runs
    only on your computer (an agent reaching a sibling's box with `WORKTREE=<name> fy box exec`)."""
    where = " on your computer" if config.in_box() else ""
    return f"start it{where}: {_start_hint(worktree)}"


class MaskGaps(NamedTuple):
    """What a running box lacks (:func:`_mask_gaps`)."""

    # Its own declared dirs that aren't a volume: declared after its create.
    own: list[str]
    # Registered checkouts' dirs it doesn't mask: a recreate adds them.
    others: list[crossmask.Mask]
    # In a box only: dirs of checkouts your computer hadn't registered when it created this box
    # (:func:`crossmask.unregistered`). No create masks those until `fy worktree add` registers one.
    unregistered: list[crossmask.Mask]
    # Whether the masks were read from the box's kernel (crossinject.check). False: from what
    # `inspect` recorded at create, which never lists a mask added while the box ran.
    live: bool = True


def _own_box(checkout: str) -> bool:
    """In a box: whether ``checkout`` is the one this box was created for (its baked
    ``FOLDYARD_CHECKOUT``) — the only box whose mount table it can read."""
    baked = os.environ.get("FOLDYARD_CHECKOUT", "")
    return bool(baked) and os.path.realpath(baked) == os.path.realpath(checkout)


def _mask_gaps(
    engine: str, box: str, env: dict, *, checkout: str, main: Path, timeout: float | None = None
) -> MaskGaps | None:
    """What the running ``box`` lacks of what a create would give it now (:mod:`crossmask`): its
    OWN ``[box].shadow_volumes`` dirs that aren't a volume, and other checkouts' dirs that aren't
    masked (a worktree added after it was created) — in a box, apart from those of checkouts your
    computer hadn't registered when it created the box. Masked means what the box's kernel shows
    (:func:`crossinject.check` — ``inspect`` never lists a mask added while it ran), else what
    ``inspect`` recorded at create. None when its mounts can't be read."""
    dirs = config.box_shadow_volumes()
    if not dirs:
        return MaskGaps([], [], [])
    out = subprocess.run(
        [engine, "inspect", box, "--format", "{{json .Mounts}}"],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if out.returncode != 0:
        return None
    try:
        mounts = json.loads(out.stdout)
    except ValueError:
        return None
    if not isinstance(mounts, list):
        return None
    wt_root = config.worktrees_root(main)
    volume = crossmask.note_volume()
    masks, _ = crossmask.targets(checkout, main, wt_root, crossmask.registered(main), dirs)
    unreg = crossmask.unregistered(main)
    # `targets` always adds the main checkout's masks; those are `masks`', not an unregistered one's.
    strays = [m for m in crossmask.targets(checkout, main, wt_root, unreg, dirs)[0] if m.checkout]
    if strays and _own_box(checkout):  # a box-made one's dirs hold volumes in this box
        from . import boxworktree

        held: set[str] = set()
        for n, p in unreg.items():
            held |= boxworktree.attached(boxworktree.volumes(p, n))
        strays = [
            m for m in strays if not any(m.path == h or m.path.startswith(f"{h}/") for h in held)
        ]
    live = crossinject.check(
        engine,
        box,
        env,
        [m.path for m in masks + strays],
        timeout=timeout or crossinject.TIMEOUT_S,
        mine=_own_box(checkout),
    )

    def lacking(wanted: list[crossmask.Mask]) -> list[crossmask.Mask]:
        if live is None:
            return crossmask.unmasked(mounts, wanted, volume)
        return [m for m in wanted if m.path not in live]

    return MaskGaps(
        crossmask.unshadowed(mounts, checkout, dirs),
        lacking(masks),
        lacking(strays),
        live=live is not None,
    )


def _checkout_label(name: str) -> str:
    return f"'{name}'" if name else "the main checkout"


def _inject_masks(
    engine: str, box: str, env: dict, masks: list[crossmask.Mask], main: Path
) -> crossinject.Injected:
    """:func:`crossinject.inject` for ``box``, saying one line per checkout it masked; the note
    volume made with the box's own image when there is none yet."""
    wt_root = config.worktrees_root(main)
    got = crossinject.inject(
        engine,
        box,
        env,
        masks,
        main=main,
        wt_root=wt_root,
        ensure_note=lambda image: _ensure_note(engine, image, env, main, wt_root),
    )
    left = {m.checkout for m, _ in got.left}
    for name in sorted({m.checkout for m in got.done} - left):
        print(f"✓ masked {_checkout_label(name)} in {box} without recreating it")
    return got


def _left_why(got: crossinject.Injected) -> str:
    """Why :func:`_inject_masks` left what it left, once per distinct reason."""
    return "; ".join(dict.fromkeys(why for _, why in got.left))


def _warn_mask_gaps(engine: str, box: str, ctx) -> None:
    """The already-up pass over :func:`_mask_gaps`: other checkouts' dirs the running box lacks
    are masked in it now (:func:`_inject_masks` — a box restarted outside foldyard, a worktree
    added while the VM was down); what that can't do, and its own dirs declared since its create
    (a shadow volume IS create-time), it names with the recreate. Best-effort, like the nags."""
    try:
        gaps = _mask_gaps(
            engine,
            box,
            ctx.env,
            checkout=ctx.env["FOLDYARD_CHECKOUT"],
            main=ctx.main,
            timeout=_DRIFT_TIMEOUT_S,
        )
    except (Exception, SystemExit):
        return
    if not gaps:
        return
    own, others, unregistered = gaps.own, gaps.others, gaps.unregistered
    if own:
        print(
            f"⚠ dev box {box} doesn't shadow {', '.join(own)} (declared in [box].shadow_volumes "
            "after it was created), so an install there lands on your computer's disk. "
            "Recreate it: `fy box recreate`."
        )
    why = ""
    if others and not config.in_box():
        try:
            got = _inject_masks(engine, box, ctx.env, others, ctx.main)
        except (Exception, SystemExit) as e:
            got = crossinject.Injected([], [(m, str(e)) for m in others], str(e))
        others, why = [m for m, _ in got.left], _left_why(got)
    if others:
        print(
            f"⚠ dev box {box} doesn't mask the dependency dirs of checkouts added after it was "
            f"created: {', '.join(m.path for m in others)}"
            + (f" (not while it runs: {why})" if why else "")
            + ". An install there from this box lands on your computer's disk — run it in that "
            "checkout's own box (`WORKTREE=<name> fy box exec '<command>'`), or recreate this one "
            "to mask them: `fy box recreate`."
        )
    if unregistered:  # only ever in a box: on your computer the registry is the whole list
        print(
            f"⚠ dev box {box} doesn't mask the dependency dirs of checkouts your computer hadn't "
            f"registered when it created the box: {', '.join(m.path for m in unregistered)}. "
            "A box masks only registered worktrees, so a recreate alone won't: register each on "
            f"your computer first ({_register_hint(unregistered) or _RENAME_FIRST}), then "
            "recreate this box there."
        )


# For a checkout whose directory name `fy worktree add` can't take (crossmask.registrable).
_RENAME_FIRST = "rename its directory to a name `fy worktree add` takes, then `fy worktree add` it"


def _register_hint(masks: list[crossmask.Mask]) -> str:
    """``fy worktree add <name>`` for each checkout in ``masks`` whose name it would take — it asks
    before taking in a checkout that already exists, and says so when one is already registered.
    The names are box-writable directory names and the command is run on your computer, so each is
    quoted and one it would refuse gets none (:func:`crossmask.registrable`). ``""`` when none."""
    names = sorted({m.checkout for m in masks if crossmask.registrable(m.checkout)})
    return ", ".join(f"`fy worktree add {shlex.quote(n)}`" for n in names)


def _late_boxes(
    main: Path, worktree: str, *, fresh: bool
) -> tuple[str, dict, list[tuple[str, list[crossmask.Mask]]]]:
    """``(engine, env, late)``: each RUNNING box of the project that doesn't mask worktree
    ``worktree``'s dependency dirs, with the masks it lacks. ``fresh``: the checkout was just made,
    so every box already running predates it — even one holding a mask at that path from an
    earlier worktree of the same name, which is pinned to the directory that was removed.
    Otherwise each box is asked (:func:`_mask_gaps`). Read-only, never provisions the VM."""
    from . import devmode  # lazy: devmode imports box lazily too

    engine, env = config.engine(), devmode._engine_env()
    dirs = config.box_shadow_volumes()
    if not dirs:
        return engine, env, []
    prefix = config.project_prefix()
    wt_root = config.worktrees_root(main)
    registered = crossmask.registered(main)
    boxes = {f"{prefix}-devbox": str(main)}
    boxes |= {f"{prefix}-{n}-devbox": str(wt_root / n) for n in registered if n != worktree}
    out = subprocess.run(
        [engine, "ps", "--filter", "status=running", "--format", "{{.Names}}"],
        env=env,
        capture_output=True,
        text=True,
        timeout=_DRIFT_TIMEOUT_S,
    )
    running = set(out.stdout.split()) if out.returncode == 0 else set()
    late = []
    for name, checkout in boxes.items():
        if name not in running:
            continue
        wanted = [
            m
            for m in crossmask.targets(checkout, main, wt_root, registered, dirs)[0]
            if m.checkout == worktree
        ]
        if not wanted:
            continue  # a box that couldn't mask it anyway (a path no engine can mount)
        if not fresh:
            gaps = _mask_gaps(
                engine, name, env, checkout=checkout, main=main, timeout=_DRIFT_TIMEOUT_S
            )
            if gaps is None:
                continue  # its mounts can't be read: no claim either way
            wanted = [m for m in wanted if m in set(gaps.others)]
            if not wanted:
                continue  # masks it
        late.append((name, wanted))
    return engine, env, late


def mask_running_boxes(main: Path, worktree: str, *, fresh: bool) -> list[str]:
    """Mask worktree ``worktree``'s dependency dirs in each running box that lacks them, without
    recreating it (:func:`_inject_masks`), for `fy worktree add`. Returns the boxes it couldn't,
    having said why, for the caller's recreate hint. Host-side: in a box it masks nothing."""
    engine, env, late = _late_boxes(main, worktree, fresh=fresh)
    still = []
    for name, wanted in late:
        got = _inject_masks(engine, name, env, wanted, main)
        if got.left:
            still.append(name)
            print(f"⚠ couldn't mask '{worktree}' in {name} while it runs: {_left_why(got)}")
    return still


def _ensure_note(engine: str, img: str, env: dict, main: Path, wt_root: Path) -> bool:
    """Create the project's note volume if it's missing and (re)write its one file — what an
    agent finds in a masked dir (:mod:`crossmask`). A throwaway container on the stack env (never
    the gVisor create socket: the VM's one store serves both), as root with no capabilities and no
    network. ``label=disable`` like the box itself, so the note never carries the filler's private
    SELinux label into a volume every box reads. Bounded: a wedged image costs the note, never
    `fy box up`. False only when the volume can't be created, so there is nothing to mount; a
    failed write still masks."""
    vol = crossmask.note_volume()
    if subprocess.run([engine, "volume", "inspect", vol], env=env, capture_output=True).returncode:
        create = [engine, "volume", "create", vol]
        _echo(create)
        if subprocess.run(create, env=env, capture_output=True).returncode != 0:
            return False
    fill = [
        engine,
        "run",
        "--rm",
        "-i",
        "--user",
        "0",
        "--cap-drop",
        "ALL",
        "--network",
        "none",
        "--security-opt",
        "label=disable",
        "-v",
        f"{vol}:{crossmask.FILL_AT}",
        img,
        "sh",
        "-c",
        crossmask.fill_script(),
    ]
    try:
        got = subprocess.run(
            fill,
            env=env,
            input=crossmask.note_text(main, wt_root),
            capture_output=True,
            text=True,
            timeout=_DRIFT_TIMEOUT_S,
        )
        # The project's own image printed it: the box's, so shown inert.
        said = (got.stderr or "").strip() or "no output"
        why = None if got.returncode == 0 else printable(said)
    except subprocess.TimeoutExpired:
        why = f"no answer in {_DRIFT_TIMEOUT_S}s"
    if why:
        print(
            f"⚠ couldn't write the note in {vol} ({why}) — other checkouts' dependency dirs are "
            "still masked read-only, without it."
        )
    return True


def _has_compose() -> bool:
    """Does this project ship a compose stack? When it doesn't, `compose up` owns no
    `{project}_default` network, so `box up` must create it itself — see
    `stack.ensure_network`. Shared with `stack.up` via `config.has_compose_stack`."""
    return config.has_compose_stack()


def _from_base_image(engine: str, img: str, expected: str, env: dict) -> bool:
    """Re-tag the base VM's box image as ``img`` when it is the image this project would build
    (same fingerprint) — the clone carried it in, so there is nothing to download or build."""
    if _fingerprint(engine, "image", boximage.BASE_BOX_TAG, env) != expected:
        return False
    print(f"▶ dev box image {img}: the base VM's, already in this VM (no build)")
    return subprocess.run([engine, "tag", boximage.BASE_BOX_TAG, img], env=env).returncode == 0


def _gated_build(
    cmd: list, tail: list, env: dict, context: str, what: str, *, log: str, in_vm: bool = False
) -> int:
    """Run one ``build`` through the build gate (``buildgate``), proxy build-args in between, its
    output into the build log ``log`` (``buildlog.BuildLog``), emptied by each attempt.
    ``in_vm``: the client runs in the guest (:mod:`foldyard.guestcompose`), where ``context`` must
    be visible, so it packs what the VM sees."""

    def build(proxy_url: str | None) -> int:
        # A walled build reaches the proxy as a TRUSTED BUILD (tunnelled, not decrypted — it has no
        # proxy CA), with the gate's per-build secret. Proxy build-args need no ARG line and never
        # persist into the image. Before the consumer's own build_args, so a consumer that sets a
        # proxy arg wins (last one counts).
        proxy_args = []
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy") if proxy_url else ():
            proxy_args += ["--build-arg", f"{key}={proxy_url}"]
        full = [*cmd, *proxy_args, *tail]
        shown = stack._redact_build_args(full)
        _echo(shown)

        def into(line: Callable[[str], None]) -> int:
            if in_vm:
                return guestcompose.stream_podman(full[1:], env, context, to=line)
            # Relayed, like the guest's: what a build prints is its Dockerfile's.
            return guestcompose.stream_here(full, env, context, to=line)

        return buildlog.run_build_logged(log, what, "+ " + shlex.join(shown), into)

    from . import buildgate

    return buildgate.run(build, what=what)


def _build_img(engine: str, main: Path, env: dict) -> int:
    img = config.box_image()
    # Build context: a consumer dockerfile builds against the repo root; the packaged generic
    # box carries its own `context` (the packaged assets dir) so it doesn't pull in the repo.
    context = img.get("context") or str(main)
    print(f"▶ building dev box image {img['tag']} (from {img['dockerfile']})…")
    cmd, tail = boximage.build_parts(engine, img, _box_image_fingerprint(main), context)
    # Only a project's own image moves: its context is the repo, which the box can write. The
    # packaged one's is foldyard's own files, which the VM can't see and the box can't write.
    in_vm = guestcompose.wanted() and not _packaged(img)
    rc = _gated_build(cmd, tail, env, context, "box image build", log="box-build", in_vm=in_vm)
    if rc != 0:
        stack._say_registry_logins()
    return rc


# `[box].packages` — system packages baked into a layer ON TOP of the box image, so a recreated box
# doesn't reinstall them through the wall on every bootstrap (`[[box.tools]]` runs per fresh box;
# this runs once per change). The layer detects the image's package manager itself, so foldyard
# never needs to know the distro; the NAMES are the consumer's, for the image they chose. Packages
# arrive as `sh -c` positional args ("$@"), never interpolated into the script. Bump the version
# when the rendered layer changes shape, so every existing layer is rebuilt.
_PACKAGES_LAYER_VERSION = 1
_PACKAGES_LABEL = "[box].packages"
_INSTALL_PACKAGES = r"""set -e
if command -v apt-get >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y --no-install-recommends "$@"
  rm -rf /var/lib/apt/lists/*
elif command -v apk >/dev/null 2>&1; then
  apk add --no-cache "$@"
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y "$@"
  dnf clean all
elif command -v microdnf >/dev/null 2>&1; then
  microdnf install -y "$@"
  microdnf clean all
elif command -v yum >/dev/null 2>&1; then
  yum install -y "$@"
  yum clean all
elif command -v zypper >/dev/null 2>&1; then
  zypper --non-interactive install --no-recommends "$@"
  zypper clean --all
elif command -v pacman >/dev/null 2>&1; then
  pacman -Sy --noconfirm --needed "$@"
  pacman -Scc --noconfirm
else
  echo "[box].packages: the box image has no package manager foldyard knows" \
    "(apt-get, apk, dnf, microdnf, yum, zypper, pacman) - install these in its Dockerfile: $*" >&2
  exit 1
fi
"""
# What an image's USER may be for the layer to restore it (`name`, `uid`, `name:group`).
_IMAGE_USER = re.compile(r"[A-Za-z0-9_.-]+(:[A-Za-z0-9_.-]+)?")


def _packages_tag(tag: str) -> str:
    """The layer's tag beside the box image's: ``acme-devbox:latest`` → ``acme-devbox-packages:latest``."""
    name, sep, version = tag.rpartition(":")
    if not sep or "/" in version:  # no tag at all (a `:` there is a registry port)
        return f"{tag}-packages"
    return f"{name}-packages:{version}"


def _packages_fingerprint(base_fp: str, base_id: str, packages: list[str]) -> str:
    """The layer's fingerprint: what the base SHOULD be (so an edited Dockerfile not yet rebuilt is
    drift), what it IS (so a rebuilt base rebuilds the layer), and the package list."""
    payload = {
        "base": base_fp,
        "base_id": base_id,
        "packages": packages,
        "version": _PACKAGES_LAYER_VERSION,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _image_id_user(engine: str, img: str, env: dict) -> tuple[str, str]:
    """An image's ID and its USER (``("", "")`` when it can't be inspected)."""
    out = subprocess.run(
        [engine, "image", "inspect", img, "--format", "{{.Id}}\t{{.Config.User}}"],
        env=env,
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        return "", ""
    image_id, _, user = out.stdout.strip().partition("\t")
    return image_id, user.strip()


def _packaged(img: dict) -> bool:
    """Whether ``img`` (a :func:`config.box_image`) is foldyard's packaged generic box."""
    return img["dockerfile"] == config.packaged_box_image(img["tag"])["dockerfile"]


# The image's USER and WORKDIR, each JSON-quoted so neither can split the other.
_USER_WORKDIR = "[{{json .Config.User}},{{json .Config.WorkingDir}}]"
# A USER's name or group that is the root the box runs as anyway (an empty group is the user's own).
_ROOT = frozenset({"", "0", "root"})


def _is_root(user: str) -> bool:
    """Whether a USER (``name``, ``uid``, ``name:group``) asks for root and group root."""
    name, _, group = user.strip().partition(":")
    return name in _ROOT and group in _ROOT


def _same_dir(workdir: str, checkout: str) -> bool:
    """Whether a WORKDIR is where the box starts anyway: unset, ``/``, or the checkout, however
    spelt (``<checkout>/``, ``//``)."""
    spelt = "/" + os.path.normpath(workdir).lstrip("/") if workdir else "/"
    return spelt in ("/", checkout)


def _image_user_workdir(engine: str, img: str, env: dict) -> tuple[str, str]:
    """The image's USER and WORKDIR (``("", "")`` when it can't be inspected or says nothing
    readable). The image is built from a Dockerfile the box can write: both are the box's text."""
    out = subprocess.run(
        [engine, "image", "inspect", img, "--format", _USER_WORKDIR],
        env=env,
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        return "", ""
    try:
        said = json.loads(out.stdout)
    except ValueError:
        return "", ""
    if not (isinstance(said, list) and len(said) == 2 and all(isinstance(s, str) for s in said)):
        return "", ""
    return said[0], said[1]


def _say_image_overrides(user: str, workdir: str, checkout: str, *, packaged: bool) -> None:
    """Say which of the image's USER and WORKDIR the box doesn't use (#240). The box always runs
    as root — in a rootless engine that is the VM's user, the one that can write the checkout —
    and starts in the checkout at the path it has on your computer, which git worktrees, the
    engine and the agents' transcripts rely on. foldyard's packaged image sets a WORKDIR for its
    own build, so nothing of yours is dropped there."""
    if packaged:
        return
    dropped = []
    if not _is_root(user):
        dropped.append(f"USER {printable(user)}")
    if not _same_dir(workdir, checkout):
        dropped.append(f"WORKDIR {printable(workdir)}")
    if not dropped:
        return
    verb = "aren't" if len(dropped) > 1 else "isn't"
    print(
        f"ℹ The box image's {' and '.join(dropped)} {verb} used: the box runs as root (the VM's "
        f"user, not your computer's root) in the checkout, at its path on your computer "
        f"({checkout})."
    )
    print("  Why: `fy docs configuration`, under [box] image.")


def _packages_dockerfile(base: str, user: str, packages: list[str]) -> str:
    """The layer: root for the install (an image may set a USER), then the image's USER back."""
    run = json.dumps(["/bin/sh", "-c", _INSTALL_PACKAGES, "fy-packages", *packages])
    lines = [f"FROM {base}"]
    if user:
        lines.append("USER 0")
    lines.append(f"RUN {run}")
    if user:
        lines.append(f"USER {user}")
    return "\n".join(lines) + "\n"


def _box_run_image(engine: str, img: str, base_fp: str, env: dict) -> tuple[str, str]:
    """``(image, fingerprint)`` the box runs: the base image as is, or its ``[box].packages``
    layer and the fingerprint that layer must carry."""
    packages = config.box_packages()
    if not packages:
        return img, base_fp
    base_id, _ = _image_id_user(engine, img, env)
    return _packages_tag(img), _packages_fingerprint(base_fp, base_id, packages)


def _ensure_packages_layer(
    engine: str, img: str, base_fp: str, env: dict, *, force: bool = False
) -> tuple[int, str]:
    """Build the ``[box].packages`` layer over ``img`` unless one with the current fingerprint is
    already there (``force``: build anyway — `fy box build`). Returns ``(rc, image to run)``."""
    packages = config.box_packages()
    if not packages:
        return 0, img
    base_id, user = _image_id_user(engine, img, env)
    layer = _packages_tag(img)
    if not base_id:  # its ID is in the layer's fingerprint, and the layer builds FROM it
        _err(f"✗ {_PACKAGES_LABEL}: can't inspect the box image {img} — the box was not started.")
        return 1, layer
    fingerprint = _packages_fingerprint(base_fp, base_id, packages)
    if not force and _fingerprint(engine, "image", layer, env) == fingerprint:
        return 0, layer
    if user and not _IMAGE_USER.fullmatch(user):
        _err(f"✗ {_PACKAGES_LABEL}: can't restore the box image's USER {user!r} after installing.")
        return 1, layer
    print(f"▶ baking {_PACKAGES_LABEL} into {layer}: {' '.join(packages)}…")
    with tempfile.TemporaryDirectory(prefix="fy-box-packages-") as context:
        dockerfile = Path(context) / "Dockerfile"
        dockerfile.write_text(_packages_dockerfile(img, user, packages))
        spec = {"dockerfile": str(dockerfile), "tag": layer}
        cmd, tail = boximage.build_parts(engine, spec, fingerprint, context)
        rc = _gated_build(
            cmd, tail, env, context, f"{_PACKAGES_LABEL} build", log="box-packages-build"
        )
    if rc != 0:
        _err(f"✗ {_PACKAGES_LABEL} build failed (see above) — the box was not started.")
    return rc, layer


def _image_probe_cmd(engine: str, img: str) -> list[str]:
    """The throwaway container :func:`_probe_image` reads the image through — also what the
    drift check (:func:`env_drift`) runs against a running box's image, so both ask the same
    source the same question."""
    return [
        engine,
        "run",
        "--rm",
        img,
        "sh",
        "-c",
        'printf "%s %s\\nlc_all=%s\\n" "$HOME" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"'
        ' "${LC_ALL:-}"; locale -a 2>/dev/null',
    ]


def _probe_image(engine: str, img: str, env: dict) -> tuple[str, str, list[str], str]:
    """Where the image puts HOME + where claude resolves its config (CLAUDE_CONFIG_DIR or
    ~/.claude), the locales it can load (``locale -a``) and its own ``LC_ALL``. The image bakes
    HOME=/home/vscode (its `vscode` user) and `--user 0` KEEPS that ENV, so even as root ~/.claude
    is /home/vscode/.claude — mount THERE, not /root. The locale facts ride the same throwaway
    container (no second start): ``_clock_env`` passes your time locale only when the image has
    it and no LC_ALL of its own overrides it."""
    out = subprocess.run(_image_probe_cmd(engine, img), env=env, capture_output=True, text=True)
    return _parse_image_probe(out.stdout)


def _parse_image_probe(stdout: str) -> tuple[str, str, list[str], str]:
    """:func:`_probe_image`'s answer: HOME, the claude config dir, the locales, ``LC_ALL``."""
    first, *rest = stdout.splitlines() or [""]
    parts = first.split()
    home = parts[0] if len(parts) >= 1 and parts[0] else "/home/vscode"
    claude = parts[1] if len(parts) >= 2 and parts[1] else f"{home}/.claude"
    lc_all = ""
    if rest and rest[0].startswith("lc_all="):
        lc_all = rest.pop(0).removeprefix("lc_all=").strip()
    return home, claude, [line.strip() for line in rest if line.strip()], lc_all


def _clock_env(image_locales: list[str], image_lc_all: str = "") -> list[str]:
    """``-e`` args that make the box show times as your computer does: its timezone (``TZ``)
    and its time locale (``LC_TIME`` — the 12/24-hour clock), each only when known. The locale
    goes only to an image that has it: a missing one falls back to C anyway, and perl warns about
    it on every run. A key ``[box].env`` sets is left to it — the opt-out (``TZ = "UTC"``): one
    value per key, so the winner is never the engine's pick between two ``-e``. The box only —
    the stack's containers stay on UTC. LC_ALL beats LC_TIME (glibc, and Claude Code's own
    ``LC_ALL || LC_TIME || LANG``), so under the image's or ``[box].env``'s LC_ALL none is passed —
    it would be silently ignored. The readers and their validation: ``hostclock``."""
    declared = config.box_env()
    args: list[str] = []
    if "TZ" not in declared and (tz := hostclock.zone()):
        args += ["-e", f"TZ={tz}"]
    locale = hostclock.time_locale()
    overridden = "LC_TIME" in declared or "LC_ALL" in declared or image_lc_all
    if not overridden and locale and hostclock.locale_available(locale, image_locales):
        args += ["-e", f"LC_TIME={locale}"]
    return args


def _create_env(
    env: dict,
    *,
    project: str,
    worktree: str,
    box_home: str,
    image_locales: list[str],
    image_lc_all: str,
    gvisor: bool,
) -> list[str]:
    """The core ``-e`` args `fy box up` creates the box with — the ONE derivation, which the
    already-up drift check (:func:`env_drift`) reads too, so the two cannot disagree. The plugins'
    share (proxy, CA, ``[[inject]]`` dummies, agents, gcp) is their ``box_args``, beside it.
    ``env`` is the resolved stack env: the checkout, the env override, the port values."""
    main = Path(env["MAIN_REPO"]) if env.get("MAIN_REPO") else stack.main_repo()
    env_args = [
        "-e",
        "DOCKER_HOST=unix:///var/run/docker.sock",
        "-e",
        "CONTAINER_HOST=unix:///var/run/docker.sock",
    ]
    if config.box_clean_docker_config():
        # Sidestep the editor-attach credsStore helper (255s under root, breaks even anonymous
        # compose pulls) — docker/compose read this foldyard-owned config instead of ~/.docker.
        # Seeded `{}` by the bootstrap; `docker login` writes here and still works.
        env_args += ["-e", f"DOCKER_CONFIG={box_home}/.docker-fy"]
    env_args += _clock_env(image_locales, image_lc_all)  # before [box].env, which may override it
    for key, value in config.box_env().items():
        env_args += ["-e", f"{key}={value.replace('~', box_home)}"]
    env_args += [
        "-e",
        f"FOLDYARD_CHECKOUT={env.get('FOLDYARD_CHECKOUT', '')}",
        "-e",
        f"FOLDYARD_ENV_OVERRIDE={env.get('FOLDYARD_ENV_OVERRIDE', '')}",
        "-e",
        f"WORKTREE={worktree}",
        "-e",
        f"PODMAN_PROJECT={project}",
        "-e",
        f"COMPOSE_PROJECT_NAME={project}",
        # PIN the project's host daemon port bases (allocated band, or the env override) into the
        # box: in-box port derivations (`fy mode` daemon probes, FY_PROXY re-derivation) can't
        # read the host's ~/.foldyard/ports.json registry, and both env vars already win over
        # allocation (config._daemon_port_base), so the box always agrees with the host that
        # created it.
        "-e",
        f"FY_PROXY_PORT={config.proxy_port_base()}",
        "-e",
        f"GCP_MINTER_PORT={config.gcp_minter_port_base()}",
        # …and every worktree's port offset, from the host's record (stack.worktree_offsets): the
        # box runs `fy` for any checkout it mounts, and two names can hash to one offset.
        "-e",
        f"FY_WORKTREE_OFFSETS={json.dumps(stack.worktree_offsets(), sort_keys=True)}",
        # …and the project's identity as your computer names it (from main's adopted copy), so the
        # box names its stacks the same way rather than from a tree that may hold an unadopted edit.
        "-e",
        f"{config.BAKED_IDENTITY_ENV}={json.dumps(config.worktree_identity(main), sort_keys=True)}",
        # The operator's home, for the in-box `fy verify` mount audit: the box's own HOME is
        # /root or /home/vscode, not the path a leaked host mount would carry.
        "-e",
        f"FY_HOST_HOME={Path.home()}",
    ]
    # …and their ports from a [ports] pool (stack.worktree_ports), which no offset gives. Baked
    # with no pool too, each worktree it knows with none: a pool adopted later then gives a
    # worktree added since a port this box can't know, and it refuses that one (stack._pooled)
    # rather than read "nothing baked" as a foldyard without pools and guess its offset port.
    env_args += [
        "-e",
        f"FY_WORKTREE_PORTS={json.dumps(stack.worktree_ports(), sort_keys=True)}",
    ]
    for key in config.port_bases():  # passthrough -e KEY (value flows from env below)
        env_args += ["-e", key]
    if gvisor:
        # A create-time property (like the port band): baked so the already-up nag and the
        # in-box `fy verify` row can compare the wish with the box they actually have.
        env_args += ["-e", f"{sandbox.BAKED_ENV}=gvisor"]
    env_args += [
        "-e",
        "IN_DEVBOX=1",
        "-e",
        "IS_SANDBOX=1",
        "-e",
        "DO_NOT_TRACK=1",
        "-e",
        "NEXT_TELEMETRY_DISABLED=1",
    ]
    return env_args


def _env_pairs(args: list[str]) -> dict[str, str | None]:
    """The ``NAME → value`` a run's ``-e`` args set, skipping every other flag's value (``-v``,
    ``--label`` — all ``box_args`` emits besides ``-e``). A bare ``-e NAME`` maps to None: the
    engine copies its value from the create env, so the args alone can't say what it was."""
    out: dict[str, str | None] = {}
    i = 0
    while i < len(args):
        if args[i].startswith("-") and i + 1 < len(args):
            if args[i] == "-e":
                name, sep, value = args[i + 1].partition("=")
                out[name] = value if sep else None
            i += 2
        else:
            i += 1
    return out


# What the drift check never compares, each for a reason other than "the config moved":
_DRIFT_IGNORED = frozenset(
    {
        # This box's identity: the check found the box BY its project, and the checkout and
        # worktree it was created for name the same box — they can't drift under it.
        "FOLDYARD_CHECKOUT",
        "WORKTREE",
        "PODMAN_PROJECT",
        "COMPOSE_PROJECT_NAME",
        # The operator's shell at create time (an env override file), not config.
        "FOLDYARD_ENV_OVERRIDE",
        # Your computer's home, for the in-box mount audit — a fact about the host, not config.
        "FY_HOST_HOME",
        # The port band: a move is `_warn_stale_proxy_port`'s (one change, one warning).
        "FY_PROXY_PORT",
        "GCP_MINTER_PORT",
        # Every worktree's offset: it changes whenever a worktree is added, no reason to recreate
        # this box. Its own offset moving is `_warn_stale_proxy_port`'s too.
        "FY_WORKTREE_OFFSETS",
        # …and their pooled ports, which change the same way: a worktree added since is refused
        # in the box by name (stack._pooled), and one the box knows that moved onto a pool is
        # `_warn_stale_pooled_ports`'s.
        "FY_WORKTREE_PORTS",
        # The runtime: `_warn_stale_runtime`'s.
        sandbox.BAKED_ENV,
        # ADR-0033's two VM paths: facts about the VM's mounts, not config — and a box from before
        # them is `_warn_predates_box_dirs`'s (one change, one warning).
        boxmounts.ENV_TO_BOX,
        boxmounts.ENV_FROM_BOX,
    }
)
# Compared by presence only: the proxy URLs carry the per-worktree proxy PORT, so their value moves
# with the band — again `_warn_stale_proxy_port`'s. (A bare `-e NAME` — the `[ports]` values, per
# band too — has no value to compare at all; see `_env_pairs`.)
_DRIFT_PRESENCE_ONLY = frozenset(
    {
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "https_proxy",
        "http_proxy",
        "npm_config_https_proxy",
        "npm_config_proxy",
    }
)
# Facts about your computer that a check run INSIDE the box can't see (its own clock settings
# aren't yours, and your proxy CA isn't at the host path there): left out of an in-box check.
_HOST_FACTS = frozenset({"TZ", "LC_TIME", "NODE_EXTRA_CA_CERTS"})
# The only values ever printed: the clock, where the value IS the news and holds nothing
# sensitive. Everything else is named only — a credential slot holds a dummy by design, but a
# `[box].env` value can be long, and the name is what you need to find it.
_DRIFT_SHOW_VALUES = frozenset({"TZ", "LC_TIME"})
# Your computer's clock settings (hostclock): they move when you travel, not when config is
# adopted, and a box on the old zone still works — so a difference is a warning, shown with its
# values, never drift that fails `fy state`. Every other name does, and so do these two when
# `[box].env` pins them (that is config). The same names as `_DRIFT_SHOW_VALUES` today, but a
# different question — which values are safe to print vs which differences break nothing.
_DRIFT_ADVISORY = frozenset({"TZ", "LC_TIME"})
# What the engine adds to every container's Config.Env (podman: container/HOME/HOSTNAME, TERM
# under -t) — neither the image's nor foldyard's, so never "no longer set".
_ENGINE_ADDED = frozenset({"PATH", "HOME", "HOSTNAME", "TERM", "container"})


@dataclass(frozen=True)
class EnvDrift:
    """One name whose value in a running box differs from what a create would give it now.
    ``what``: ``missing``, ``changed``, ``no longer set``, or ``<old> → <new>`` (the clock only).
    ``advisory``: your computer's clock settings (:data:`_DRIFT_ADVISORY`) — a warning, not
    drift."""

    name: str
    what: str
    advisory: bool = False

    def __str__(self) -> str:
        return f"{self.name}: {self.what}"


def _compare_env(
    expected: Mapping[str, str | None],
    baked: Mapping[str, str],
    *,
    image_env: Mapping[str, str] | None,
    ignore: Collection[str] = (),
    advisory: Collection[str] = _DRIFT_ADVISORY,
) -> list[EnvDrift]:
    """What differs, name by name, between the environment a box would be created with now
    (``expected``; None = present, value unknown) and the one it was (``baked``, its Config.Env).

    ``missing``: the config now sets a name the box lacks (a new ``[[inject]]`` row's dummy).
    ``changed``: both have it, with different values. ``no longer set``: the box holds a name
    neither the config, the image (``image_env`` — its own value; a different one was set at
    create) nor the engine accounts for — a removed row's dummy shadows a real in-box login, a
    removed ``[box].env`` pin still steers its tool. Without ``image_env`` that last can't be told
    from the image's own, so it isn't reported. A name in ``advisory`` is marked so: a
    warning, not drift (:data:`_DRIFT_ADVISORY`, less any ``[box].env`` pins)."""
    skip = _DRIFT_IGNORED | frozenset(ignore)
    out: list[EnvDrift] = []
    for name, want in expected.items():
        if name in skip:
            continue
        have = baked.get(name)
        if have is None:
            out.append(EnvDrift(name, "missing", name in advisory))
        elif want is None or name in _DRIFT_PRESENCE_ONLY or have == want:
            continue
        elif name in _DRIFT_SHOW_VALUES:
            out.append(EnvDrift(name, f"{have} → {want}", name in advisory))
        else:
            out.append(EnvDrift(name, "changed", name in advisory))
    if image_env is None:
        return out
    for name, have in baked.items():
        if name in skip or name in expected or name in _ENGINE_ADDED:
            continue
        if image_env.get(name) == have:
            continue
        out.append(EnvDrift(name, "no longer set", name in advisory))
    return out


def _env_list(raw: str) -> dict[str, str]:
    """A ``{{json .Config.Env}}`` list as a dict (raises on anything that isn't one)."""
    entries = json.loads(raw)
    if not isinstance(entries, list):
        raise ValueError("not a list")
    return dict(str(e).split("=", 1) for e in entries if "=" in str(e))


def _box_home_from(mounts: object, baked: dict[str, str]) -> str:
    """The box HOME the create probe found: the ``devbox_shell`` volume is mounted at
    ``<box home>/.devbox`` on every box, so its destination records it. The image's user (what the
    probe reads) can differ from the root the box runs as, so the box's own HOME is the fallback."""
    for m in mounts if isinstance(mounts, list) else []:
        dest = str(m.get("Destination") or "") if isinstance(m, dict) else ""
        if isinstance(m, dict) and m.get("Name") == "devbox_shell" and dest.endswith("/.devbox"):
            return dest.removesuffix("/.devbox")
    return baked.get("HOME") or "/home/vscode"


def env_drift(
    engine: str,
    box: str,
    env: dict,
    *,
    project: str,
    worktree: str | None = None,
    host_facts: bool = True,
    quiet_plugins: Collection[str] = (),
    ask_image: bool = False,
    timeout: float | None = None,
) -> list[EnvDrift]:
    """How the running ``box``'s environment differs from the one `fy box up` would create it
    with now (:func:`_compare_env`'s items), or ``[]`` when it matches or can't be read.

    The expected side is the create path's own derivation — :func:`_create_env` plus each plugin's
    ``box_args`` — fed what the box records of its create: the box HOME (its ``devbox_shell``
    mount) and the image's ``LC_ALL`` (its Config.Env). ``env`` is the resolved stack env (from
    `fy box up`) or the slimmer one `fy mode` builds; identity the box carries fills its gaps.
    ``host_facts`` False leaves out what only your computer knows (:data:`_HOST_FACTS`) for a
    check run in the box. ``quiet_plugins``: plugins whose names a dedicated row already reported.

    ``LC_TIME`` from your computer depends on the locales the IMAGE has, so only the image can
    judge it — never the running box, which may have gained one since and would then read
    "missing" for good (a recreate probes the image again). ``ask_image`` (`fy box up`) runs the
    create's own probe against the box's image id; without it (`fy mode`, `fy state`, every TUI
    refresh — no container start, no exec) ``LC_TIME`` is left out, as it is when the probe can't
    answer. A ``[box].env`` pin of it is passed whatever the image has, so it is always judged.
    """

    def run(cmd: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)

    out = run(
        [engine, "inspect", box, "--format", "{{json .Config.Env}}\n{{.Image}}\n{{json .Mounts}}"]
    )
    if out.returncode != 0:
        return []
    try:
        raw_env, image, raw_mounts = [*out.stdout.strip().split("\n"), "", ""][:3]
        baked = _env_list(raw_env)
        mounts = json.loads(raw_mounts) if raw_mounts else []
    except ValueError:
        return []
    if not baked:
        return []
    image_env: dict[str, str] | None = None
    if image:
        got = run([engine, "image", "inspect", image.strip(), "--format", "{{json .Config.Env}}"])
        try:
            image_env = _env_list(got.stdout) if got.returncode == 0 else None
        except ValueError:
            image_env = None
    box_home = _box_home_from(mounts, baked)
    # A `[box].env` pin is config, not your computer's: passed whatever the image has, so it is
    # judged on every path (and never advisory — see the return).
    pinned = config.box_env().keys()
    ignore = set() if host_facts else set(_HOST_FACTS - pinned)
    locales: list[str] = []
    if not ask_image:
        ignore |= {"LC_TIME"} - pinned
    elif host_facts and hostclock.time_locale():
        try:
            probed = run(_image_probe_cmd(engine, image.strip())) if image.strip() else None
        except (OSError, subprocess.SubprocessError):
            probed = None
        if probed is None or probed.returncode != 0:
            # unknown is not "none": that would read a baked one as stale
            ignore |= {"LC_TIME"} - pinned
        else:
            locales = _parse_image_probe(probed.stdout)[2]

    resolved = {
        **{k: baked[k] for k in ("FOLDYARD_CHECKOUT", "FOLDYARD_ENV_OVERRIDE") if k in baked},
        **env,
        "PODMAN_PROJECT": project,
    }
    expected = _env_pairs(
        _create_env(
            resolved,
            project=project,
            worktree=baked.get("WORKTREE", "") if worktree is None else worktree,
            box_home=box_home,
            image_locales=locales,
            image_lc_all=(image_env or {}).get("LC_ALL", ""),
            gvisor=sandbox.wanted(),
        )
    )
    # The plugins' share, each on its own so one that can't answer here (the proxy without its CA
    # — always, in the box) costs only its own names. The transcripts dirs are left out: their
    # box_args would create them on disk, and they only ever add a mount.
    plugin_env = {
        k: v
        for k, v in resolved.items()
        if k not in ("FY_TRANSCRIPTS", "FY_CODEX_TRANSCRIPTS", "FY_COPILOT_TRANSCRIPTS")
    }
    plugin_env["FY_BOX_HOME"] = box_home
    plugin_env["FY_CLAUDE_HOME"] = baked.get("CLAUDE_CONFIG_DIR") or f"{box_home}/.claude"
    complete = True
    plugins: dict[str, str | None] = {}
    for plugin in registry().plugins:
        try:
            pairs = _env_pairs(plugin.box_args(plugin_env))
        except SystemExit:
            complete = False
            continue
        if plugin.name in quiet_plugins:
            ignore |= set(pairs)
        plugins.update(pairs)
    # Engine order: a plugin's `-e` precedes the core args, so a core name wins a collision.
    expected = {**plugins, **expected}
    # A bare `-e NAME` the create env doesn't carry is one the engine skips: not expected here.
    ignore |= {n for n, v in expected.items() if v is None and n not in resolved}
    return _compare_env(
        expected,
        baked,
        image_env=image_env if complete else None,
        ignore=ignore,
        advisory=_DRIFT_ADVISORY - pinned,
    )


# Per engine call of `fy box up`'s drift check. Generous — the image probe starts a container, and
# a nested VM (WSL2) is slow to — but bounded: a wedged engine or a hanging `locale` in the image
# costs the nag, never `fy box up` itself.
_DRIFT_TIMEOUT_S = 30


def _warn_env_drift(engine: str, box: str, ctx, quiet_plugins: Collection[str] = ()) -> None:
    """Nag when the running box's environment no longer matches the config. Every name is fixed at
    create, so an `[[inject]]` row or a `[box].env` entry adopted since — or your computer's
    timezone — reaches the box only through a recreate, and an "already up" that said nothing left
    the new name silently absent. Best-effort, like the other nags: silent when unreadable."""
    try:
        drift = env_drift(
            engine,
            box,
            dict(ctx.env),
            project=ctx.project,
            worktree=ctx.worktree,
            quiet_plugins=quiet_plugins,
            ask_image=True,
            timeout=_DRIFT_TIMEOUT_S,
        )
    except (Exception, SystemExit):  # a nag must never crash (or hang) `fy box up`
        return
    if drift:
        # Only the clock moved: it's your computer that changed, not the config, and it's a
        # warning (`fy state` passes) — but still one line, with the same fix.
        source = (
            "your computer's clock settings" if all(d.advisory for d in drift) else "the config"
        )
        print(
            f"⚠ dev box {box}'s environment no longer matches {source} "
            f"({', '.join(map(str, drift))}). "
            "A box's environment is fixed when it's created: `fy box recreate`."
        )


# The base bootstrap scaffolding (runs once per fresh box). The native Claude installer (now the
# [claude] plugin's box_bootstrap) hardcodes ~/.local/bin/claude, so that dir must beat
# /opt/fy-tools/bin on PATH; an npm install would pin the stale prefix.
# Trust the egress-proxy MITM CA SYSTEM-WIDE when the proxy plugin mounted it (the box's
# box_args `-v …:/etc/dev-proxy-ca.pem`) — so curl, wget, apt, etc. verify proxied HTTPS, not just
# the runtimes that read NODE_EXTRA_CA_CERTS/REQUESTS_CA_BUNDLE/GIT_SSL_CAINFO. Additive (adds to
# the system roots), and handles both Debian/Ubuntu (update-ca-certificates) and Fedora/RHEL
# (update-ca-trust) bases. The box is recreated per `up`, so a box with no CA mounted simply leaves
# a clean store. A standalone snippet (prepended to _BASE_SCRIPT) so the capture e2e can run it.
#
# It ALSO builds the COMBINED bundle (/etc/dev-proxy-ca-combined.pem = system roots + mitm CA) that
# box_args points REQUESTS_CA_BUNDLE/GIT_SSL_CAINFO at. Phase A′ always-routes, and a trusted
# `[proxy] passthrough` host is tunnelled un-decrypted, presenting its REAL cert end-to-end — a
# mitm-only bundle would reject those. Built AFTER the system-trust install so the source bundle is fresh.
_CA_TRUST_SNIPPET = r"""
if [ -r /etc/dev-proxy-ca.pem ]; then
  if command -v update-ca-certificates >/dev/null; then          # Debian / Ubuntu
    cp /etc/dev-proxy-ca.pem /usr/local/share/ca-certificates/dev-proxy-ca.crt 2>/dev/null \
      && update-ca-certificates >/dev/null 2>&1 || echo "(dev-proxy CA system-trust install failed)"
  elif command -v update-ca-trust >/dev/null; then               # Fedora / RHEL
    cp /etc/dev-proxy-ca.pem /etc/pki/ca-trust/source/anchors/dev-proxy-ca.crt 2>/dev/null \
      && update-ca-trust >/dev/null 2>&1 || echo "(dev-proxy CA system-trust install failed)"
  fi
  combined=/etc/dev-proxy-ca-combined.pem
  for sys in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/cert.pem; do
    [ -r "$sys" ] && cat "$sys" /etc/dev-proxy-ca.pem > "$combined" 2>/dev/null && break
  done
  [ -r "$combined" ] || cp /etc/dev-proxy-ca.pem "$combined" 2>/dev/null || true   # no system bundle → mitm-only
fi
"""

# The PATH prepend, made idempotent. Four sites prepend the same two dirs — this snippet, the line
# it writes into ~/.bashrc, the `box shell` wrapper, and (outside foldyard) the image's own
# ~/.bashrc — and every one of them runs AGAIN in a nested shell: `box shell` execs `bash -l`, which
# re-reads ~/.profile → ~/.bashrc on top of what the wrapper just exported. None of them looked at
# what $PATH already held, so a box shell accumulated the same directories over and over (measured
# in a live box: 19 entries, 10 distinct). Resolution was never wrong — the first hit wins — but
# `which -a claude` then prints ONE install six times, which is precisely the signature of a
# leftover npm/`~/.claude/local` install, in the situation where you're hunting for exactly that.
#
# REMOVE-then-prepend, not skip-if-present: the ordering is load-bearing (see below — ~/.local/bin
# must beat /opt/fy-tools/bin), and skip-if-present would silently KEEP a parent shell's wrong
# order, quietly giving up the property that comment exists to protect. This is idempotent AND
# order-restoring. The substitution loops to fixpoint because one pass can't remove adjacent
# duplicates (`:a:a:` → `:a:`, non-overlapping matches). bash-only (`${p//…}`, `local`) — every
# site runs the script under `bash -lc`.
#
# Pre-existing boxes keep the old un-guarded line until they're recreated (~/.bashrc is on the
# container layer, so `fy up` regenerates it): harmless, because the block appended here runs
# after it and dedupes what it added.
_PATH_PREPEND_SNIPPET = r"""
fy_path_prepend() {   # drop existing occurrences, then prepend — idempotent, order-restoring
  local d p
  for d; do
    p=":$PATH:"
    while [ "${p//:$d:/:}" != "$p" ]; do p="${p//:$d:/:}"; done
    p="${p#:}"; p="${p%:}"
    PATH="$d${p:+:$p}"
  done
  export PATH
}
fy_path_prepend "/opt/fy-tools/bin" "$HOME/.local/bin"
"""

# What your terminal says about itself, passed to each `box shell` attach — podman's `exec -t`
# sets TERM=xterm and nothing else, so a TUI in the box picked a 16-colour palette (and Claude
# Code's "auto" theme its dark default). Per attach, not at create: the terminal is a fact about
# THIS session. No secrets, only what's set.
_TERMINAL_VARS = ("TERM", "COLORTERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION", "COLORFGBG")

# A forwarded TERM the box has no terminfo for (Ghostty's own `xterm-ghostty`, kitty's
# `xterm-kitty`) leaves bash and less "not fully functional"; fall back to one every image has.
# Asked of infocmp where the image has it, else of the terminfo database's own files (both of
# ncurses' layouts: first letter, or its hex), in ncurses' search order with TERMINFO_DIRS — an
# image without ncurses' tools is the one most likely to lack the entry. The colon split runs with
# globbing off (`set -f`), restored before returning.
_TERM_FALLBACK_SNIPPET = r"""
fy_term_known() {
  if command -v infocmp >/dev/null 2>&1; then infocmp "$1" >/dev/null 2>&1; return; fi
  local d c="${1:0:1}" dirs IFS=:
  dirs="${TERMINFO:-}:$HOME/.terminfo:${TERMINFO_DIRS:-}:/etc/terminfo:/lib/terminfo"
  dirs="$dirs:/usr/share/terminfo:/usr/lib/terminfo"
  set -f
  for d in $dirs; do
    [ -n "$d" ] && [ -n "$c" ] || continue
    if [ -e "$d/$c/$1" ] || [ -e "$d/$(printf %x "'$c")/$1" ]; then set +f; return 0; fi
  done
  set +f
  return 1
}
fy_term_known "$TERM" || export TERM=xterm-256color
"""


def _terminal_env() -> list[str]:
    """``-e`` args carrying :data:`_TERMINAL_VARS` from this process's terminal, each only when
    set."""
    return [arg for k in _TERMINAL_VARS if (v := os.environ.get(k)) for arg in ("-e", f"{k}={v}")]


# The host bridges an editor attach injects, neutralised in-box. VS Code's Dev Containers attach
# (`fy code`, or a manual "Attach to Running Container") runs its server IN the box and, with no
# setting to stop it, forwards the host's SSH agent (`vscode-ssh-auth-*.sock`) and its
# git-credential store (`GIT_ASKPASS` over `vscode-git-*.sock`) into every terminal it opens — two
# push paths in a box whose posture is "never push" — plus Dev Containers' own IPC
# (`vscode-remote-containers-ipc-*.sock`, whose HOST side runs `git credential fill` and the docker
# credential helpers for whoever asks, no setting consulted) and a host command channel
# (`VSCODE_IPC_HOOK_CLI` over `vscode-ipc-*.sock`, `BROWSER`/--openExternal: it drives the host's
# VS Code, URL opens included — an egress path around the proxy). `fy code` defuses what it can at
# the SOURCE, race-free: it launches VS Code with foldyard's own EMPTY ssh-agent (the attach
# forwards whatever the process holds, verbatim — only an unset var makes it find the host's real
# one; `vscode._empty_agent`), launches it with an empty git config so the host side of Dev
# Containers' IPC has no credential helper to run, pins `git.terminalAuthentication` off so
# `GIT_ASKPASS` isn't injected (the git extension's askpass socket is still created and still
# answers — hence the reaper), and keeps Dev Containers from writing its host credential helper
# into the box's git config. This snippet is the second layer, for what the source can't reach — a manual "Attach to
# Running Container" from an operator's own VS Code, an instance launched before this shipped, the
# IPC sockets nothing host-side can switch off — image-agnostic, in two parts. ENV hygiene:
# `harden.sh` unsets the vars, sourced at ~/.bashrc line 1 — BEFORE the interactive guard — so
# every bash (the attach's terminals, `fy claude`, `box shell`, a `bash -c`) inherits their
# absence. SOCKET removal: the sockets are usable by PATH regardless of the env, so a reaper
# unlinks them as they appear; (re)started from harden.sh — every shell — and from `fy code`
# before the attach. That is a MITIGATION, not a wall: the window between a socket appearing and
# the reaper's next pass is real, and a process already in the box can watch for one (inotify)
# and hard-link it to a name the reaper doesn't know before the unlink — which is why it is the
# second layer and not the first. The egress wall's :443 fence makes it moot for SSH regardless
# (`github.com:22` needs its own grant). Nothing foldyard ships uses the `code` CLI from inside the
# box (`fy open` refuses in-box), and the env scrub already unsets its var, so reaping its socket
# takes away nothing the scrub hadn't: `code <file>` in an attached terminal stops working either way.
# `fy verify` reports the vars and the sockets (verify._BRIDGE_SOCKET_GLOBS: the same names).
# Generalised from the harden script a consumer image carried — a load-bearing part of the posture
# that only one consumer had.
_BRIDGE_SOCKET_GLOBS = (
    "vscode-ssh-auth-*.sock",
    "vscode-git-*.sock",
    "vscode-remote-containers-ipc-*.sock",
    "vscode-ipc-*.sock",
)
# Where they land: /tmp; the per-user /tmp/user/<uid>/ (the git socket has been seen there);
# $XDG_RUNTIME_DIR, which VS Code prefers for its IPC handles on Linux; $TMPDIR, Dev Containers'
# choice when set. Read in the REAPER's env; the attach's server starts from the same container env,
# so the two normally agree — a server given its own XDG_RUNTIME_DIR/TMPDIR would not be covered.
_REAPER_PASS = (
    'for d in /tmp /tmp/user/* "${XDG_RUNTIME_DIR:-/tmp}" "${TMPDIR:-/tmp}"; do rm -f '
    + " ".join(f'"$d"/{g}' for g in _BRIDGE_SOCKET_GLOBS)
    + "; done"
)
_REAPER_LOOP = f"while :; do {_REAPER_PASS}; sleep 1; done"
# The running reaper's identity: `sh -c <loop> <name>` puts the name in its argv, derived from the
# loop text, so a box still running an OLDER loop (fewer globs) is recognised and replaced on the
# next harden.sh — "a live pid in the pidfile" alone would keep the old loop forever. Anything else
# at that pid is a recycled one (a restarted box) and is neither trusted nor killed.
_REAPER_NAME = "fy-bridge-reaper-" + hashlib.sha256(_REAPER_LOOP.encode()).hexdigest()[:12]
_HARDEN_SNIPPET = (
    r"""
mkdir -p "$HOME/.config/foldyard" && touch ~/.bashrc
cat > "$HOME/.config/foldyard/harden.sh" <<'FYHARDEN'
# foldyard: neutralise the host bridges an editor attach injects (fy docs security, § fy verify).
# Sourced at ~/.bashrc line 1, before the interactive guard, so every bash gets it.
unset VSCODE_IPC_HOOK_CLI
unset VSCODE_GIT_IPC_HANDLE GIT_ASKPASS VSCODE_GIT_ASKPASS_MAIN VSCODE_GIT_ASKPASS_NODE VSCODE_GIT_ASKPASS_EXTRA_ARGS
unset REMOTE_CONTAINERS_IPC REMOTE_CONTAINERS_SOCKETS REMOTE_CONTAINERS_DISPLAY_SOCK WAYLAND_DISPLAY
export BROWSER= SSH_AUTH_SOCK= GPG_AGENT_INFO=
fy_bridge_reaper() {  # unlink the attach's host-bridge sockets as they appear; one per box
  local pid="$HOME/.config/foldyard/bridge-reaper.pid" p args
  p=$(cat "$pid" 2>/dev/null)
  if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then
    args=$({ cat "/proc/$p/cmdline" 2>/dev/null || ps -ww -o args= -p "$p" 2>/dev/null; } | tr '\0' ' ')
    case "$args" in
      *"""
    + _REAPER_NAME
    + r"""*) return 0 ;;  # this snippet's reaper: already running
      *"while :; do "*vscode-ssh-auth-*) kill "$p" 2>/dev/null ;;  # an older loop: replace it
    esac  # anything else is a recycled pid (a restarted box), not a reaper: leave it be
  fi
  nohup sh -c '"""
    + _REAPER_LOOP
    + "' "
    + _REAPER_NAME
    + r""" >/dev/null 2>&1 </dev/null &
  echo $! > "$pid"
}
fy_bridge_reaper
FYHARDEN
grep -q "foldyard/harden.sh" ~/.bashrc || { printf '%s\n' 'source "$HOME/.config/foldyard/harden.sh" 2>/dev/null || true' | cat - ~/.bashrc > ~/.bashrc.fy && mv ~/.bashrc.fy ~/.bashrc; }
. "$HOME/.config/foldyard/harden.sh"
"""
)

# Base scaffolding the bootstrap runs FIRST (idempotent shell config, not an install): CA
# system-trust, the PATH + persisted-history ~/.bashrc edits, and the `run_step` helper that the
# MONITORED install steps (foldyard + plugins + consumer [[box.tools]]) call — so a failed step is
# REPORTED, not silently swallowed (the old `|| echo "(… failed)"`). run_step args: label · check
# (a shell guard; skip when it succeeds — empty = always run) · run (the install command).
_BASE_SCRIPT = (
    _CA_TRUST_SNIPPET
    + r"""
grep -q "fy_path_prepend" ~/.bashrc 2>/dev/null || cat >> ~/.bashrc <<'BASHPATH'"""
    + _PATH_PREPEND_SNIPPET
    + r"""BASHPATH
"""
    + _PATH_PREPEND_SNIPPET
    + r"""
# Persist bash history: the box is recreated per `up`, so $HOME (incl. ~/.bash_history) is
# ephemeral — point HISTFILE into ~/.devbox, an UNCONDITIONAL named volume (devbox_shell) mounted
# for every box. (It used to live in ~/.claude because that happened to be the only persisted
# volume — which silently lost history on any box without [claude], and put shell state in an
# agent's config dir.) Stays in-box: the volume is never bound out to the host. `history -a`
# flushes after each command so the multiple sessions sharing this box don't clobber each
# other's history on exit (default histappend only flushes whole-session on logout).
grep -q "devbox: persisted bash history" ~/.bashrc 2>/dev/null || cat >> ~/.bashrc <<'BASHHIST'
# devbox: persisted bash history (survives box recreation via the devbox_shell volume)
# One-time migration from the pre-devbox_shell location (only if the claude volume is mounted).
[ -f "$HOME/.claude/.bash_history" ] && [ ! -f "$HOME/.devbox/.bash_history" ] && cp "$HOME/.claude/.bash_history" "$HOME/.devbox/.bash_history" 2>/dev/null
export HISTFILE="$HOME/.devbox/.bash_history"
export HISTSIZE=100000
export HISTFILESIZE=200000
shopt -s histappend
case "$PROMPT_COMMAND" in
  *'history -a'*) ;;
  *) PROMPT_COMMAND="history -a${PROMPT_COMMAND:+; $PROMPT_COMMAND}" ;;
esac
BASHHIST
"""
    + _HARDEN_SNIPPET
    + r"""
# A Python for box-side scripting on ANY image. The box contract (ADR-0014) promises git + uv + an
# engine client — NEVER python: the packaged image is uv-first by design (debian:trixie-slim has no
# python3 at all), so a bare `python3` in a bootstrap step is the same defect class as a bare `npm`.
# uv's managed interpreter is already on disk by the time steps run — the `foldyard CLI` step
# provisions one — and `uv run` reaches it offline in ~15ms. `--no-project` so the checkout's own
# pyproject (the bootstrap runs with cwd=checkout) can never pull a project sync into a box step.
fy_python() {
  if command -v python3 >/dev/null 2>&1; then python3 "$@"; else uv run --no-project --quiet python "$@"; fi
}
_FY_BOOTSTRAP_FAILS=""
run_step() {  # label · check · run
  if [ -n "$2" ] && eval "$2" >/dev/null 2>&1; then printf '⏭ %s (present)\n' "$1"; return 0; fi
  printf '▶ %s…\n' "$1"
  if eval "$3"; then printf '✓ %s\n' "$1"; else
    printf '✗ %s (see output above)\n' "$1"; _FY_BOOTSTRAP_FAILS="$_FY_BOOTSTRAP_FAILS $1"
  fi
}
"""
)


def ensure_harden(engine: str, box: str, env: dict) -> bool:
    """(Re)apply :data:`_HARDEN_SNIPPET` in a running box: the file, the ~/.bashrc hook and the
    reaper — idempotent, so it runs on every `box up` of an existing box and before every `fy
    code` attach (the moment the bridges appear). Returns whether it applied; the caller decides
    what that means (`box up` warns, `fy code` refuses to attach)."""
    proc = subprocess.run(
        [engine, "exec", box, "bash", "-lc", _HARDEN_SNIPPET],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def _warmup_script(checkout: str) -> str:
    """Background dep warm-up from `[box].warmup` — FROZEN/LOCKED installs into the shadow
    volumes. MANDATORY frozen: the lockfiles live on the host bind mount, so a plain install
    that rewrote them would write the host tree as root (the uid clash these volumes avoid)."""
    lines = [
        "exec >>/tmp/devbox-deps.log 2>&1",
        'echo "=== deps warm started $(date -u +%FT%TZ) ==="',
    ]
    for step in config.box_warmup():
        d, run = step["dir"], step["run"]
        lines.append(f'echo "--- {run} ({checkout}/{d}) ---"')
        lines.append(
            f'(cd "{checkout}/{d}" && {run}) || echo "({run} failed in {d} — check egress/lockfile)"'
        )
    lines.append('echo "=== deps warm done $(date -u +%FT%TZ) ==="')
    return "\n".join(lines)


def stage_foldyard_for_box(checkout: str, here: str, src: Path) -> Path | None:
    """Build a foldyard wheel from the host source into a VM-visible dir under the checkout.

    For a consumer repo that does NOT vendor foldyard (e.g. homelab), the box can't
    ``uv tool install --editable {checkout}/foldyard`` — there's no such dir on the mount, and
    the machine virtiofs-mounts ONLY the repo + worktrees, so the host's foldyard source under
    ``~/.local/...`` is invisible to podman inside the VM. So when the host's foldyard is an
    EDITABLE install, build a wheel from its source into a gitignored ``.devbox-foldyard/`` under
    the checkout (which IS mounted) and hand the box that wheel path — the proxy-CA staging trick.
    The wheel pins the box to the exact host (WIP) version. Returns the staged wheel, or ``None``
    if the build fails — there is no fallback: the caller flags ``fy_stage_failed`` and the
    bootstrap's foldyard install FAILS CLOSED rather than drifting off an unpinned version.

    The checkout is box-writable, so ``uv`` builds into a private temp dir and only the finished
    wheel is copied in, through :mod:`mountwrite`: a ``.devbox-foldyard`` the box planted as a
    symlink would otherwise have the host delete every ``*.whl`` where it points, then build
    there."""
    with tempfile.TemporaryDirectory(prefix="fy-wheel-") as out:
        r = subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", out, str(src)],
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            _report_wheel_build_failure(r.stderr)
            return None
        wheels = sorted(Path(out).glob("*.whl"))
        if not wheels:
            return None
        return _stage_wheel(Path(checkout), Path(here) / ".devbox-foldyard", wheels[-1])


def _stage_wheel(checkout: Path, rel: Path, wheel: Path) -> Path:
    """Copy ``wheel`` to ``checkout/rel`` as the ONLY wheel there (a stale one would make the
    box's install ambiguous), beside uv's own ``*`` ignore file, following no symlink below
    ``checkout``. A planted one refuses, as the proxy CA's staging does."""
    try:
        mountwrite.write(checkout, rel / ".gitignore", b"*\n")
        for name in mountwrite.listdir(checkout, rel):
            if name.endswith(".whl") and name != wheel.name:
                mountwrite.unlink(checkout, rel / name)
        mountwrite.write(checkout, rel / wheel.name, wheel.read_bytes())
    except (OSError, ValueError) as e:
        raise SystemExit(
            f"✗ couldn't stage the foldyard wheel at {checkout / rel}: {e}\n"
            "  A directory on that path is a symlink or not a directory — the box can write the\n"
            "  checkout, so foldyard won't write through one. Remove it and retry."
        ) from None
    return checkout / rel / wheel.name


def _report_wheel_build_failure(stderr: str) -> None:
    # The TAIL, whole lines: uv reports resolution failures as a `×/├─▶/╰─▶` pyramid whose
    # LAST line is the root cause ("network was disabled", "tunnel error: unsuccessful") —
    # a char-count truncation kept the symptom and cut exactly the line that explains it.
    _err("  ✗ foldyard wheel build failed — the box's `fy` install will fail closed:")
    for line in stderr.strip().splitlines()[-12:]:
        _err(f"      {line}")
    proxies = [
        k
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY")
        if os.environ.get(k)
    ]
    if proxies:
        # The one real failure seen so far: a debugging shell exporting the egress proxy,
        # which under default_deny refuses pypi.org — so `uv build` can't fetch hatchling.
        _err(
            f"      (this shell exports {', '.join(proxies)} — the build fetches its build "
            "backend from PyPI through it; `unset` them or allow pypi.org)"
        )


def _foldyard_install_subst(checkout: str, here: str) -> dict[str, str]:
    """How the box should install foldyard, resolved host-side by how the host's foldyard is
    installed (the box image already ships ``uv``). Returns ``{fy_wheel, fy_version}`` placeholders
    the bootstrap's fallback chain reads. NEVER assumes an editable install:

    * repo VENDORS foldyard (``{checkout}/foldyard``) → both empty; the bootstrap installs editable
      from the mount (Tangible's live dogfood — picks up WIP source, no wheel rebuild needed);
    * else host is an EDITABLE dev install → build + stage a wheel (homelab: a host dev checkout
      driving a repo that doesn't vendor foldyard);
    * else host is a PUBLISHED install → pin the box to the host's version (``foldyard==X``)."""
    if (Path(checkout) / "foldyard" / "pyproject.toml").exists():
        return {"fy_wheel": "", "fy_version": ""}
    from .plugins import proxy  # lazy: keep the registry-load hot path import-light

    src = proxy._foldyard_src()
    if src is not None:
        wheel = stage_foldyard_for_box(checkout, here, src)
        if wheel is None:
            # There WAS source to install from and the build broke — flag it, so the box-side
            # fail-closed message points at the host build instead of claiming nothing existed.
            return {"fy_wheel": "", "fy_version": "", "fy_stage_failed": "1"}
        return {"fy_wheel": str(wheel), "fy_version": ""}
    try:
        return {"fy_wheel": "", "fy_version": metadata.version("foldyard")}
    except (
        Exception
    ):  # pragma: no cover — defensive; bootstrap falls back to `uv tool install foldyard`
        return {"fy_wheel": "", "fy_version": ""}


def _in_box() -> bool:
    """True when running INSIDE the dev box. The marker is explicit so a native Linux/WSL2 host
    with ``DOCKER_HOST`` set to its local podman socket is not mistaken for the box."""
    return os.environ.get("IN_DEVBOX") == "1"


def _claude_argv(prompt: str, settings: dict, args: list[str]) -> list[str]:
    """The `claude` argv: skip permission prompts (the box's rootless isolation IS the safety
    boundary) + the inline orientation prompt (when set) + the `[claude.settings]` overrides (when
    any), then the caller's extra args.

    `--settings` takes a file path OR a literal JSON string, and Claude MERGES what it finds into
    the settings hierarchy — so the table overrides per key rather than replacing the box's
    `~/.claude/settings.json`. It goes in BEFORE the caller's args so an explicit
    `fy claude --settings …` still wins."""
    argv = ["claude", "--verbose", "--dangerously-skip-permissions"]
    if prompt.strip():
        argv += ["--append-system-prompt", prompt]
    if settings:
        # default=str: TOML has date/time types JSON doesn't, and a settings value that can't be
        # encoded must not take down the launcher.
        argv += ["--settings", json.dumps(settings, default=str)]
    return argv + args


_POLL_S = 1.0  # how often the launch gate re-reads the mirror while it waits
_CATCH_UP_S = 10.0  # most it then waits for the proxy to take the flip (a stalled supervisor)


def _posture(axis: str) -> tuple[str, int]:
    """This axis's rung as the box sees it (the mirror, lapsed TTLs reading as off), and the
    posture generation it was written at: read together, so the pair names one flip."""
    from . import devmode

    state = devmode.read()
    return state["mode"].get(axis, "off"), state["generation"]


def _mode_of(axis: str) -> str:
    return _posture(axis)[0]


def _mirror_written() -> str | None:
    """When the mirror was last written — `fy mode` on the host, or a supervisor tick."""
    from . import devmode

    return devmode.read()["written"]


def _applied() -> dict | None:
    """What the host supervisor has applied, as the mirror carries it: ``{"mode": {switch:
    level}, "generation": {switch: n}}``. None when it carries no record (a supervisor still
    running code from before the record existed)."""
    from . import devmode

    record = devmode.read()["applied"]
    if not isinstance(record, dict):
        return None
    levels, generations = record.get("mode"), record.get("generation")
    if not isinstance(levels, dict) or not isinstance(generations, dict):
        return None
    return {"mode": levels, "generation": generations}


def _acknowledges(record: dict, axis: str, level: str, generation: int) -> bool:
    """Whether ``record`` says the supervisor has applied ``axis`` at ``level`` for the flip at
    ``generation`` or a later one. The level alone isn't enough: turned off and on again within a
    tick, the earlier `on` record still matches while the proxy holds the `off` settings."""
    applied_at = (record.get("generation") or {}).get(axis)
    return (
        (record.get("mode") or {}).get(axis) == level
        and type(applied_at) is int
        and applied_at >= generation
    )


def _await_proxy(axis: str, level: str, generation: int) -> None:
    """After the flip: `fy mode` writes the mirror at once, but the proxy only learns on the
    supervisor's next tick. The supervisor records a switch as applied once its daemon is up and
    holds its settings, at the posture's generation, and the mirror carries that record: wait
    until it shows ``axis`` at ``level`` for this flip (``generation``) or a later one. A
    supervisor from before the record: two mirror writes past the flip mean a whole tick has
    applied it. Bounded, so a stalled supervisor delays the launch rather than hanging it."""
    deadline = time.monotonic() + _CATCH_UP_S
    if (record := _applied()) is not None:
        while not _acknowledges(record, axis, level, generation) and time.monotonic() < deadline:
            time.sleep(_POLL_S / 4)
            record = _applied() or {}
        return
    seen = [_mirror_written()]
    while len(seen) < 3 and time.monotonic() < deadline:
        time.sleep(_POLL_S / 4)
        stamp = _mirror_written()
        if stamp != seen[-1]:
            seen.append(stamp)


def _await_credential(axis: str, agent: str, keyless_kind: str) -> bool:
    """Before a keyless agent launches: if its credential mode is off, say so and name the fix —
    which only the host can apply, so at a terminal WAIT for it (the supervisor refreshes the
    mirror within a tick), Enter launching anyway. Without a terminal (`fy codex exec …` from a
    script), warn and carry on. False = the operator cancelled.

    The front door only: a TTL lapsing mid-session, a bare `claude`/`codex`, or an editor's own
    agent binary never pass here — the proxy answers the dummy for those. No mirror (nothing
    published yet) is no claim, so no warning."""
    if not keyless_kind or not config.mirror_file().exists() or _mode_of(axis) != "off":
        return True
    _err(f"⏸ {agent}'s credential mode is off, so {agent} can't reach its API from this box.")
    _err(f"  Switch it on from your computer, not in the box: `fy mode {axis}=on` (or `fy tui`).")
    if not sys.stdin.isatty():
        return True
    _err("  Waiting for it… (Enter launches anyway, Ctrl-C cancels)")
    try:
        while (posture := _posture(axis))[0] == "off":
            ready, _, _ = select.select([sys.stdin], [], [], _POLL_S)
            if ready:
                sys.stdin.readline()
                return True
        level, generation = posture
        _err(f"✓ {axis}={level} — launching {agent} once the proxy has it…")
        _await_proxy(axis, level, generation)
    except KeyboardInterrupt:
        _err("")
        return False
    return True


def claude(args: list[str] | None = None) -> int:
    """`fy claude` — run Claude Code in the dev box, pre-oriented + skipping permission prompts
    . Refuses outside the box; needs `[claude]` in
     foldyard.toml (its plugin installs claude + mounts its volumes)."""
    if not _in_box():
        _err("✗ fy claude runs INSIDE the dev box ('fy box shell' first).")
        _err("  It skips permission prompts and trusts the rootless-machine boundary.")
        # The box's sessions are archived into this computer's Claude history (`transcripts`), so a
        # `claude --resume` here offers them, and `--continue` takes the latest unasked: text the box
        # wrote, read as this Claude's own past.
        _err("  Running `claude` on your computer instead? Don't resume a box's session there")
        _err("  (`--resume`, `--continue`, `/resume`): the box wrote it, and that Claude would act")
        _err("  on it as its own, with your access.")
        return 1
    if not shutil.which("claude"):
        _err("✗ claude not on PATH — add a [claude] table to foldyard.toml, then `fy box up`.")
        return 1
    if not config.claude_keyless():  # no in-box login (ADR-0008, amended 2026-11-18)
        _err(keyless.no_keyless_here("claude"))
        return 1
    if not _await_credential("claude", "Claude", config.claude_keyless()):
        return 130
    _seed_claude_config(config.repo_root())
    argv = _claude_argv(config.claude_system_prompt(), config.claude_settings(), args or [])
    os.execvpe(argv[0], argv, os.environ.copy())


# What a fresh box's Claude Code asked before its first prompt, answered: the bypass-mode warning
# (`fy claude` always launches with --dangerously-skip-permissions) and a theme that follows your
# terminal. Defaults, never overrides — a theme picked with /theme stays.
_CLAUDE_SETTINGS_DEFAULTS = {"theme": "auto", "skipDangerousModePermissionPrompt": True}


def _seed_claude_config(root: Path) -> None:
    """Pre-answer Claude Code's first-run prompts in the box: the defaults above into its
    ``settings.json``, and the trust dialog for ``root`` (the checkout; trust covers what's under it)
    into its ``.claude.json``. The dialog guards against the repo's own config — hooks, MCP servers
    — running, which in here reaches no further than the bypass-mode agent itself: the box is the
    boundary. Only into ``CLAUDE_CONFIG_DIR``, the volume foldyard mounted for Claude; best-effort,
    never blocks the launch."""
    home = os.environ.get("CLAUDE_CONFIG_DIR")
    if not home:
        return

    def trust(state: dict) -> dict:
        projects = state.get("projects", {})
        entry = projects.get(str(root), {}) if isinstance(projects, dict) else None
        if not isinstance(entry, dict) or entry.get("hasTrustDialogAccepted") is True:
            return state  # trusted already, or a shape Claude never writes: not ours to reshape
        entry = {**entry, "hasTrustDialogAccepted": True}
        return {**state, "projects": {**projects, str(root): entry}}

    # Every box of a project shares this volume: two launches from different worktrees each reading,
    # merging and replacing would lose one's trust entry. Ours take turns (Claude's own saves don't
    # take this lock — see _merge_json).
    try:
        with open(Path(home) / ".fy-seed.lock", "a") as lock:
            _flock_briefly(lock)
            _merge_json(Path(home) / "settings.json", lambda s: {**_CLAUDE_SETTINGS_DEFAULTS, **s})
            _merge_json(Path(home) / ".claude.json", trust)
    except OSError:  # no lock to be had: the prompts show, the launch goes on
        return


_SEED_LOCK_WAIT_S = 2.0  # a seed takes milliseconds; longer means a holder that isn't letting go


def _flock_briefly(f: IO[str]) -> None:
    """An exclusive flock on ``f``, waiting at most :data:`_SEED_LOCK_WAIT_S` — then
    ``BlockingIOError`` (an ``OSError``), so a held lock never stalls the launch."""
    deadline = time.monotonic() + _SEED_LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _merge_json(path: Path, update: Callable[[dict], dict]) -> None:
    """Rewrite a JSON object file through ``update``, atomically and only on a change. Claude's own
    file — so one that won't parse (corrupt, or caught mid-write) is left to Claude, not repaired.
    A running session re-reads it under its lock before saving, so it keeps what we add. We don't
    take that lock: a save landing between our read and replace (any box — the volume is shared)
    is lost, and the cost of that is one prompt shown again."""
    tmp = None
    try:
        current = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(current, dict) or (new := update(current)) == current:
            return
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(new, f, indent=2)
        os.replace(tmp, path)  # mkstemp's 0600, as Claude writes them
        tmp = None
    except (OSError, ValueError):
        return
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _toml_value(value: object) -> str:
    """One `[codex.config]` value as a TOML literal, because `codex -c key=value` parses the value
    AS TOML and silently falls back to a raw literal STRING when that parse fails — the same trap
    `_codex_argv` closes for the prompt, reached through every other key.

    JSON syntax is TOML syntax for strings, integers, floats and arrays, so `json.dumps` carries
    those. What it can't: booleans (`True`), inline tables (`:` vs `=`), non-finite floats
    (`Infinity`) and TOML's date/time types, which have no JSON form at all but whose `str()` IS
    their TOML spelling."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and (value != value or value in (_INF, -_INF)):
        return "nan" if value != value else ("inf" if value > 0 else "-inf")
    if isinstance(value, (int, float, str)):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):  # only reachable INSIDE an array — a table at any key flattens
        return (
            "{ "
            + ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items())
            + " }"
        )
    return str(value)  # date / time / datetime


def _toml_key(key: str) -> str:
    """A dotted-path segment, quoted only when it isn't a TOML bare key — so the common case stays
    `tui.raw_output_mode` and an exotic one still reaches codex as the key it was written as."""
    return key if _BARE_KEY.fullmatch(key) else json.dumps(key)


def _codex_overrides(table: dict, prefix: str = "") -> list[str]:
    """`[codex.config]` as `-c key=value` payloads, one per LEAF.

    Nested tables FLATTEN to Codex's dotted paths (`tui.raw_output_mode=false`) rather than being
    emitted as one inline table, because `-c tui={ … }` would REPLACE the whole `tui` table in the
    box's `~/.codex/config.toml` while the dotted path overrides only the leaf — the difference
    between "set one knob" and "drop every other knob under it"."""
    out: list[str] = []
    for key, value in table.items():
        path = f"{prefix}{_toml_key(str(key))}"
        if isinstance(value, dict):
            out += _codex_overrides(value, f"{path}.")
        else:
            out.append(f"{path}={_toml_value(value)}")
    return out


_CODEX_NO_DAEMON = "features.daemon_auto_start=false"


def _codex_argv(prompt: str, overrides: dict, args: list[str]) -> list[str]:
    """The `codex` argv: bypass approvals + its own sandbox (the box's rootless isolation IS the
    safety boundary) + the inline orientation prompt (when set) + the `[codex.config]` overrides
    (when any), then the caller's extra args.

    Codex has no `--append-system-prompt`. Its equivalent is the `developer_instructions` config
    key, delivered per-invocation with `-c`: it adds one more item to the developer message the
    model already receives (measured against `codex debug prompt-input` — one item added, none
    replaced), which is what makes it the analogue of Claude's flag. Deliberately NOT
    `base_instructions`, which REPLACES Codex's own base prompt rather than adding to it.

    The value is emitted as a QUOTED TOML string (json.dumps — JSON string syntax is valid TOML
    basic-string syntax, newlines included as `\\n` escapes), because `-c` parses the value as TOML
    and only falls back to a literal when that fails. A raw prompt therefore gets silently mangled
    whenever it happens to parse: `Be terse. "Ship it"` loses its final quote, and a prompt of
    `true` is a hard error ("invalid type: boolean"). Both verified against codex-cli 0.150.1.

    The overrides land AFTER the prompt and BEFORE the caller's args, because a repeated `-c` on
    the same key is LAST-WINS (verified with `codex debug prompt-input`, 0.150.1): so an explicit
    `[codex.config] developer_instructions` deliberately beats `system_prompt`, and a
    `fy codex -c …` on the command line beats both.

    First of all, Codex's shared background server is turned off (:data:`_CODEX_NO_DAEMON`).
    Codex 0.166 starts one by default and manages it with `ps`, which a box needn't have (the
    packaged image doesn't): there `codex` exits at once. And with the server the agent's turns
    run in it, not in the terminal's Codex — so stopping an `fy agent` session wouldn't stop its
    agent, and the thread file `fy agent resume` reads is the server's. As a `-c`, which an older
    Codex without the feature accepts (`--disable` and `--no-daemon` it refuses, 0.154), and
    first, so `[codex.config]` or the command line can turn it back on."""
    argv = ["codex", "--dangerously-bypass-approvals-and-sandbox", "-c", _CODEX_NO_DAEMON]
    if prompt.strip():
        argv += ["-c", f"developer_instructions={json.dumps(prompt)}"]
    for override in _codex_overrides(overrides):
        argv += ["-c", override]
    return argv + args


def codex(args: list[str] | None = None) -> int:
    """`fy codex` — run the OpenAI Codex CLI in the dev box, pre-oriented, bypassing approvals + its
    own sandbox (the rootless box IS the boundary; verified flag
    `--dangerously-bypass-approvals-and-sandbox`). Refuses outside the box; needs `[codex]` in
    foldyard.toml (its plugin installs codex)."""
    if not _in_box():
        _err("✗ fy codex runs INSIDE the dev box ('fy box shell' first).")
        _err("  It bypasses approvals and trusts the rootless-machine boundary.")
        return 1
    if not shutil.which("codex"):
        _err("✗ codex not on PATH — add a [codex] table to foldyard.toml, then `fy box up`.")
        return 1
    if not config.codex_keyless():  # no in-box login (ADR-0008, amended 2026-11-18)
        _err(keyless.no_keyless_here("codex"))
        return 1
    if not _await_credential("codex", "Codex", config.codex_keyless()):
        return 130
    argv = _codex_argv(config.codex_system_prompt(), config.codex_config(), args or [])
    os.execvpe(argv[0], argv, os.environ.copy())


def _copilot_argv(args: list[str]) -> list[str]:
    """The `copilot` argv: ``--allow-all`` = tools + file paths + URLs, no prompts (the box's
    rootless isolation IS the safety boundary), then the caller's extra args.

    The orientation prompt is NOT an argv: the CLI has no ``--append-system-prompt`` and no ad-hoc
    config override, so ``fy copilot`` writes it to ``$COPILOT_HOME/instructions/`` instead
    (:func:`_seed_copilot_instructions`). ``COPILOT_ALLOW_ALL=true`` in the launch environment adds
    the one thing ``--allow-all`` doesn't: trusting the working directory (its skills, plugins, MCP
    servers and hooks) — the same trust ``_seed_claude_config`` gives Claude's checkout."""
    return ["copilot", "--allow-all", *args]


def _seed_copilot_instructions(prompt: str) -> None:
    """Write the ``[copilot].system_prompt`` orientation into the Copilot home the volume mounts, as
    a personal instructions file the CLI loads for every session
    (``$COPILOT_HOME/instructions/foldyard.instructions.md``). An empty prompt REMOVES the file, so
    clearing the key in config is enough to stop orienting — no stale text left behind.

    Written atomically (temp file + rename). Every box of a project shares this volume, so two
    launches from different worktrees with DIFFERENT prompts race — last writer wins, and the text
    is a prompt, not state: identical prompts make the race invisible. Best-effort, never blocks
    the launch."""
    home = os.environ.get("COPILOT_HOME")
    if not home:
        return
    path = Path(home) / "instructions" / "foldyard.instructions.md"
    tmp: Path | None = None
    try:
        if not prompt.strip():
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(prompt if prompt.endswith("\n") else prompt + "\n")
        os.replace(tmp, path)
        tmp = None
    except OSError:  # no writable home: the session starts un-oriented rather than not at all
        return
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def copilot(args: list[str] | None = None) -> int:
    """`fy copilot` — run the GitHub Copilot CLI in the dev box, pre-oriented + skipping permission
    prompts (the box's rootless isolation IS the safety boundary). Refuses outside the box; needs
    `[copilot]` in foldyard.toml (its plugin installs the CLI + mounts its volume)."""
    if not _in_box():
        _err("✗ fy copilot runs INSIDE the dev box ('fy box shell' first).")
        _err("  It skips permission prompts and trusts the rootless-machine boundary.")
        return 1
    if not shutil.which("copilot"):
        _err("✗ copilot not on PATH — add a [copilot] table to foldyard.toml, then `fy box up`.")
        return 1
    if not config.copilot_keyless():  # no in-box login (ADR-0008, amended 2026-11-18)
        _err(keyless.no_keyless_block("copilot"))
        return 1
    if not _await_credential("copilot", "Copilot", config.copilot_keyless()):
        return 130
    _seed_copilot_instructions(config.copilot_system_prompt())
    argv = _copilot_argv(args or [])
    env = os.environ.copy()
    env["COPILOT_ALLOW_ALL"] = "true"  # also trusts the working directory (see _copilot_argv)
    # Run the CLI the box's bootstrap installed, not a background self-update (its cache dir is
    # ephemeral anyway, so an update would be re-downloaded every box).
    env["COPILOT_AUTO_UPDATE"] = "false"
    os.execvpe(argv[0], argv, env)


def _step_line(label: str, check: str, run: str) -> str:
    """One monitored step as a ``run_step`` call, shell-quoted so an arbitrary install command
    (pipes, quotes, newlines) survives intact into the box's bash, where ``run_step`` ``eval``s it."""
    return f"run_step {shlex.quote(label)} {shlex.quote(check)} {shlex.quote(run)}"


# foldyard's core dependencies that only the HOST runs: mitmproxy (the egress proxy — the box routes
# through it, never runs it), requests (that proxy's 401 re-issue) and PyJWT (the `github-app` minter,
# host-side beside the credentials).
# They are core so a plain `uv tool install foldyard` on the host is complete; the box, whose install
# foldyard drives itself, removes them with a uv override instead. pyproject's `dependencies` must
# name each (tests/test_box.py pins it), or the override silently stops removing anything.
HOST_ONLY_DEPS = ("mitmproxy", "requests", "pyjwt")


def _box_overrides() -> list[str]:
    """uv override lines that REMOVE :data:`HOST_ONLY_DEPS` from the box's install: an override
    whose marker can never hold replaces every requirement on that name, so uv drops the package
    (and whatever only it pulled in — cryptography, mitmproxy's Rust wheels)."""
    return [f'{name}; sys_platform == "never"' for name in HOST_ONLY_DEPS]


def _foldyard_run(checkout: str, subst: dict[str, str]) -> str:
    """The foldyard self-install command (Item-1 fallback chain) with the host-resolved wheel /
    version baked in; the in-box ``[ -d …/foldyard ]`` branch covers the vendored-repo case.

    Every branch installs with :func:`_box_overrides` — :data:`HOST_ONLY_DEPS` removed — because
    the box only ROUTES egress through the host's mitmdump proxy and never mints, so it runs neither.
    That keeps the box light and, crucially, shrinks its bootstrap egress: no
    cryptography/mitmproxy wheels to pull through the proxy just to get `fy` on PATH."""
    wheel, version = subst.get("fy_wheel", ""), subst.get("fy_version", "")
    repo = shlex.quote(f"{checkout}/foldyard")
    # Fail closed rather than `uv tool install foldyard` unpinned: an unpinned install would
    # silently drift from the tested version. But say WHY there was nothing to pick — "no wheel,
    # pinned version, or vendored source" sent an operator hunting for missing source when the
    # actual failure was the host-side wheel build, reported minutes earlier and scrolled away.
    if subst.get("fy_stage_failed"):
        why = (
            "the host-side foldyard wheel build FAILED (see the `fy box up` output on your computer) "
            "— fix that and re-run `fy box up`"
        )
    else:
        why = (
            "no wheel, pinned version, or vendored source — cannot pick a tested version to install"
        )
    # `--force` on EVERY branch: the step only runs when `_foldyard_check` found a stale foldyard
    # (or none), and a bare `uv tool install` of a spec matching the retained receipt reports
    # "already installed" and leaves the stale executable in place.
    # The overrides go through a temp file (uv reads them from a requirements file; its receipt
    # keeps the parsed entries, not the path, so a later `uv tool upgrade` in the box still drops
    # them), removed after with the install's own status kept as the step's.
    install = 'uv tool install --force --overrides "$_fy_ov"'
    lines = " ".join(shlex.quote(line) for line in _box_overrides())
    return (
        f"_fy_ov=$(mktemp) && printf '%s\\n' {lines} > \"$_fy_ov\" && "
        f"if [ -n {shlex.quote(wheel)} ] && [ -f {shlex.quote(wheel)} ]; then "
        f"{install} {shlex.quote(wheel)}; "
        f'elif [ -n {shlex.quote(version)} ]; then {install} "foldyard=={version}"; '
        f"elif [ -d {repo} ]; then {install} --editable {repo}; "
        f"else echo {shlex.quote(f'✗ foldyard: {why}')} >&2; exit 1; fi; "
        '_fy_rc=$?; rm -f "$_fy_ov"; [ "$_fy_rc" -eq 0 ]'
    )


def _foldyard_check() -> str:
    """The foldyard step's skip guard: present AND already the host's version.

    ``command -v foldyard`` alone skipped the install whenever a foldyard was on PATH in the fresh
    container — one baked into the consumer's image, or a uv tool dir retained across recreates
    (``[box].caches`` over ``~/.local``, a ``UV_TOOL_DIR`` pin in ``[box].env``) — so the very
    recreate `_warn_stale_foldyard` prescribes left the stale one in place. ``--version`` is eager
    in the CLI (answers before the version-window gate), so an old foldyard can still name itself;
    one too old to know the flag fails the guard and is reinstalled, which is the right outcome."""
    from . import __version__

    return f'[ "$(foldyard --version 2>/dev/null)" = {shlex.quote(__version__)} ]'


def _git_shim_step() -> tuple[str, str, str] | None:
    """The git index-split shim as a monitored bootstrap step (``[box].git_index_split``,
    default on): install the packaged ``assets/box/git-index-shim.sh`` to ``/usr/local/bin/git``
    so every PATH-resolved git in the box (agents, recipes, the VS Code server) writes
    ``<gitdir>/index-box`` instead of racing host-side git on the shared checkout's index
    (docs/adrs/0021-per-kernel-git-index-split.md). Runtime install — works on ANY consumer image, no
    Dockerfile required — and failure-tolerant by construction: a ✗ step (read-only bin dir,
    exotic image) just leaves the box on today's shared-index behaviour."""
    if not config.box_git_index_split():
        return None
    shim = (Path(__file__).resolve().parent / "assets" / "box" / "git-index-shim.sh").read_text()
    run = (
        "cat > /usr/local/bin/git <<'FY_GIT_SHIM_EOF'\n"
        f"{shim}"
        "FY_GIT_SHIM_EOF\n"
        "chmod 755 /usr/local/bin/git\n"
        "FY_GIT_SHIM_INSTALL_HOOKS=1 /usr/local/bin/git"  # the ref check's hooks dir, beside it
    )
    return ("git index shim (shared-checkout split)", "", run)


def _git_identity_step() -> tuple[str, str, str] | None:
    """Your computer's git ``user.name`` / ``user.email`` (:mod:`hostgit`) as a monitored
    bootstrap step: each written into the box's GLOBAL config only where it has none. That is the
    layer the box lacks — its HOME is new with every box — so git's own order still holds: the
    env (``[box].env``'s ``GIT_AUTHOR_*``) and a repo's own config win over it, and an image that
    bakes an identity keeps it.

    ``includeIf`` rules aren't followed (that would mean running git against the box-writable
    checkout on your computer), so when your global config has any, the step also says so —
    unless this repo already sets its own email, which wins anyway. None when there's nothing to
    fill and nothing to say."""
    identity = hostgit.identity()
    warn = hostgit.conditional_includes()
    if not identity and not warn:
        return None
    # `--includes`: an image may keep its identity in a file its global config includes.
    check = " && ".join(f"git config --global --includes --get {key}" for key in identity)
    lines = [
        f"git config --global --includes --get {key} >/dev/null || "
        f"git config --global {key} {shlex.quote(value)}"
        for key, value in identity.items()
    ]
    if warn:
        lines.append(
            "git config --local --get user.email >/dev/null 2>&1 || printf '%s\\n' "
            + shlex.quote(
                "⚠ git identity: your global git config has includeIf rules, which fy does not "
                "follow, so this box has your default identity. If this repo should commit as "
                "someone else: git config user.email <address> (in the repo, here or on your "
                "computer)."
            )
        )
    return ("git identity from your computer", check, "\n".join(lines))


# Where the box keeps `[box].git_hooks`: a file of its own that the box's global config includes
# for this checkout's git dirs alone, so the other repos in the box keep their own hooks.
_GIT_HOOKS_INCLUDE = "$HOME/.gitconfig-foldyard-hooks"


def _git_hooks_script(checkout: str, hooks: str) -> str:
    """Point git in the box at ``hooks`` (``[box].git_hooks``) for this checkout and its
    worktrees: ``core.hooksPath`` in :data:`_GIT_HOOKS_INCLUDE`, which the box's GLOBAL config
    includes by ``includeIf.gitdir`` on the main checkout's git dir. Never the shared
    ``.git/config``: git on your computer reads that, and would run hooks the box can rewrite.

    Two ``gitdir:`` entries because the pattern with a trailing slash matches what is INSIDE a
    directory, not the directory: ``<common>`` itself is the main checkout's git dir, and each
    worktree's is under ``<common>/worktrees/``. git reads both as glob patterns, so the path's
    ``[`` ``]`` ``*`` ``?`` and backslash are escaped first: a checkout at ``/work/app[1]``
    matches itself, never ``/work/app1``. A relative ``core.hooksPath`` is resolved from
    the top of whichever worktree runs the hook, so each runs its own checked-out copy.

    Idempotent (each ``git config`` replaces its value), so ``fy box up`` re-applies it to a box
    that is already running (:func:`ensure_git_hooks`). Fails with status 3, saying why, when the
    repo's own ``.git/config`` sets another ``core.hooksPath``: that wins over a global include.
    A subshell, so an ``exit`` ends this step rather than the bootstrap."""
    co, want = shlex.quote(checkout), shlex.quote(hooks)
    clash = shlex.quote(f"✗ git hooks: {_git_hooks_clash(hooks)}")
    return (
        "(\n"
        f"  c=$(git -C {co} rev-parse --path-format=absolute --git-common-dir) || exit 1\n"
        # The escape in bash itself (backslash first), so the step needs nothing beyond git.
        r"  g=${c//\\/\\\\}; g=${g//\[/\\[}; g=${g//\]/\\]}; g=${g//\*/\\*}; g=${g//\?/\\?}"
        "\n"
        f'  f="{_GIT_HOOKS_INCLUDE}"\n'
        f'  git config --file "$f" core.hooksPath {want} || exit 1\n'
        '  git config --global "includeIf.gitdir:$g.path" "$f" || exit 1\n'
        '  git config --global "includeIf.gitdir:$g/worktrees/.path" "$f" || exit 1\n'
        f'  [ "$(git -C {co} config --get core.hooksPath)" = {want} ] && exit 0\n'
        f"  printf '%s\\n' {clash} >&2\n"
        "  exit 3\n"
        ")"
    )


def _git_hooks_step(checkout: str) -> tuple[str, str, str] | None:
    """``[box].git_hooks`` as a monitored bootstrap step (:func:`_git_hooks_script`); None when
    it isn't set. No ``check``: it always runs, so a box gets it even where the shared config
    already names the same directory today."""
    hooks = config.box_git_hooks()
    if not hooks:
        return None
    return (f"git hooks from {hooks} (this checkout only)", "", _git_hooks_script(checkout, hooks))


def ensure_git_hooks(engine: str, box: str, env: dict, checkout: str) -> str | None:
    """(Re)apply ``[box].git_hooks`` in a running box, as :func:`ensure_harden` does the editor
    hygiene: a box created before the setting gets it at its next ``fy box up``, no recreate.
    With the setting off it removes :data:`_GIT_HOOKS_INCLUDE`, so a box that had it goes back to
    git's default without a recreate (the ``includeIf`` entries stay, naming a file git skips when
    it's missing). Returns why it failed, or None when it applied. The reason is foldyard's own
    text, chosen by exit status: the box's output never reaches your terminal."""
    hooks = config.box_git_hooks()
    if not hooks:
        proc = subprocess.run(
            [engine, "exec", box, "bash", "-lc", f'rm -f "{_GIT_HOOKS_INCLUDE}"'],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            return None
        return (
            f"[box].git_hooks is off, but removing {_GIT_HOOKS_INCLUDE} in the box failed, so git "
            "there may still run hooks it was given before. `fy box recreate` starts without them."
        )
    proc = subprocess.run(
        [engine, "exec", box, "bash", "-lc", _git_hooks_script(checkout, hooks)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if proc.returncode == 0:
        return None
    if proc.returncode == 3:
        return _git_hooks_clash(hooks)
    return "git in the box couldn't write its config"


def _git_hooks_clash(hooks: str) -> str:
    return (
        f"this repo's .git/config sets core.hooksPath, which wins over [box].git_hooks = "
        f'"{hooks}". Unset it (git config --unset core.hooksPath) or make it the same.'
    )


# The bootstrap's last word: the in-box `fy doctor`, once per NEW box. Nobody runs doctor in a box
# without a reason to suspect something, and the git shim rows guard against a change that only
# happens when a box is created (an image putting another git ahead of the shim on PATH, a hooks
# dir that didn't install) — so a new box reports its setup as it comes up.
#
# REPORT-ONLY. Doctor exits 1 on any fail row; `|| true` keeps that from becoming the bootstrap's
# status even under a `set -e` a consumer's `[box].bootstrap` left on (a function called in a `||`
# list runs with errexit ignored), and `_up` ignores the exec's status anyway. stdin is /dev/null,
# so nothing can prompt. Skipped quietly when the foldyard CLI isn't on PATH: the "foldyard CLI"
# step failed, and the summary just above already says so.
#
# The environment is the box's own (`_up`'s `run -e`): IN_DEVBOX=1 (doctor's in-box branch),
# DOCKER_HOST/CONTAINER_HOST (the engine rows), WORKTREE. The checkout is found from the cwd, and a
# step may have `cd`'d away, hence the explicit `cd`. PATH is this `bash -lc`'s — a login shell's,
# plus the `fy_path_prepend` of `_BASE_SCRIPT` — the same PATH a `fy box shell` builds, which is
# the one the `git shim` row should judge: it asks this process's PATH, not a fresh shell's.
# PYTHONUNBUFFERED because the exec has no TTY: block-buffered rows would arrive in one lump at
# exit, and a run the bound cuts short would lose them all.
#
# Bounded as a whole, though each engine/network call inside already is (5 s engine probes, the
# stack inspect's 15 s, 8 s git, github's 10 s curl — ~60 s worst case against a wedged engine,
# a second or two normally): a report must never be what holds `fy box up`, whatever a future row
# forgets. `timeout` isn't in the box contract (git + uv + an engine client), and an old busybox
# one wants `-t SECS`, so it is used only when `timeout 1 true` works; otherwise the run is
# unbounded rather than skipped.
_DOCTOR_BUDGET_S = 90


def _doctor_report(checkout: str) -> str:
    """The in-box `fy doctor` the bootstrap ends with (see the comment above)."""
    return f"""
fy_doctor_report() {{
  command -v foldyard >/dev/null 2>&1 || return 0
  local bound=
  timeout 1 true >/dev/null 2>&1 && bound="timeout {_DOCTOR_BUDGET_S}"
  printf '▶ fy doctor (in the box, report only)…\\n'
  (cd {shlex.quote(checkout)} && PYTHONUNBUFFERED=1 $bound foldyard doctor </dev/null)
  [ $? -eq 124 ] && [ -n "$bound" ] \\
    && printf '(fy doctor stopped after {_DOCTOR_BUDGET_S}s — run `fy doctor` in the box for the rest)\\n'
  return 0
}}
fy_doctor_report || true
"""


_REMOUNT_LINES = 50


def _remount_box_made(engine: str, box: str, env: dict, checkout: str, main: Path) -> None:
    """A running box's own worktrees' volumes, which a restart outside foldyard drops: asked of the
    box (:func:`boxworktree.mount_all`), only where there are such worktrees. Best-effort. What it
    answers is the box's word (its own foldyard, off its own PATH), so it is printed as that, and
    with nothing a terminal would act on."""
    from . import agents

    if not boxworktree.names(main):
        return
    cmd = [engine, "exec", "-w", checkout, box, "bash", "-lc", "foldyard worktree remount"]
    try:
        got = subprocess.run(
            cmd, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=60
        )
    except (OSError, subprocess.SubprocessError):
        return
    said = [ln for ln in got.stdout.splitlines() if ln.startswith("✓")]
    for line in said[:_REMOUNT_LINES]:
        print(f"  in the box: {agents._printable(line, 200)}")


def _remount_worktrees() -> str:
    """The bootstrap's last step before the doctor: a new box starts with none of the box-made
    worktrees' volumes (:mod:`foldyard.boxworktree`). Best-effort, and quiet where there are none."""
    return "command -v foldyard >/dev/null 2>&1 && foldyard worktree remount </dev/null || true"


def _bootstrap_script(
    checkout: str, here: str, env: dict, subst: dict[str, str] | None = None
) -> str:
    """The full one-time box bootstrap: base scaffolding + the monitored install steps (core
    foldyard + Claude, then each enabled plugin's, then the consumer's ``[[box.tools]]`` and
    free-form ``[box].bootstrap``), then a failure summary, then the in-box `fy doctor` as a
    report. Each step is reported ✓/⏭/✗."""
    if subst is None:
        subst = _foldyard_install_subst(checkout, here)
    steps: list[tuple[str, str, str]] = []
    if shim := _git_shim_step():  # first, so the rest of the bootstrap's git is already split
        steps.append(shim)
    if identity := _git_identity_step():  # before any step that might commit, or set its own
        steps.append(identity)
    if hooks := _git_hooks_step(checkout):  # likewise: a later step's commit runs the hooks
        steps.append(hooks)
    steps += [
        # Core: foldyard self-install. Claude/editor installs come from their gated plugins below.
        ("foldyard CLI", _foldyard_check(), _foldyard_run(checkout, subst)),
    ]
    steps += [(s["label"], s.get("check", ""), s["run"]) for s in registry().box_bootstrap(env)]
    for tool in config.box_tools():  # consumer toolchain (e.g. pulumi) — out of the package
        steps.append(
            (tool["name"], tool.get("check") or f"command -v {tool['name']}", tool["install"])
        )

    lines: list[str] = [_BASE_SCRIPT]
    if config.box_clean_docker_config():
        # Seed the clean DOCKER_CONFIG dir the run env points at (see _up's env_args) — kept
        # out of ~/.docker so an editor attach can't re-inject its root-broken credsStore.
        lines.append(
            'mkdir -p "$HOME/.docker-fy" && '
            '{ [ -f "$HOME/.docker-fy/config.json" ] || printf "{}" > "$HOME/.docker-fy/config.json"; }'
        )
    lines += [_step_line(*s) for s in steps]
    custom = config.box_bootstrap()
    if custom.strip():
        lines.append(_step_line("custom bootstrap", "", custom))
    lines.append(
        '[ -n "$_FY_BOOTSTRAP_FAILS" ] '
        '&& printf "⚠ bootstrap: step(s) failed:%s\\n" "$_FY_BOOTSTRAP_FAILS" || true'
    )
    lines.append(_remount_worktrees())
    lines.append(_doctor_report(checkout))  # LAST: it judges what the steps left behind
    return "\n".join(lines)


def _motd(box: str) -> str:
    return f"""
      ┌─ dev box ({box}) ─────────────────────────────────────────────────────
      │  Root in the dev image, on the rootless machine.
      │  DOCKER_HOST → the machine engine (bounded: repo + this machine only).
      │  This is one of possibly several sessions sharing this box + checkout.
      │
      │    fy claude                   # start the agent, pre-oriented (skips prompts)
      │    fy ps | logs | e2e | verify
      │
      │  Orientation: foldyard/README.md + AGENTS.md + docs/
      └──────────────────────────────────────────────────────────────────────
"""


def _capture_keyless() -> None:
    """Host-side, before box-up: for each agent whose ``keyless`` is on, make sure the real key/token
    is in host.env — prompting once on a TTY (classified by prefix), warning (not blocking) without
    one. No-op when no keyless is configured. The box never sees the secret; only the host.env var
    the proxy's minter reads. See :mod:`foldyard.keyless`."""
    # Codex ChatGPT mode's credential is the host's ~/.codex/auth.json (refreshed host-side), NOT a
    # host.env var — so it's not prompted for; just confirm it's there (warn, don't block).
    if config.codex_keyless() == "chatgpt":
        path = keyless.codex_auth_json_path()
        if keyless.codex_account_id(path):
            _err(
                f"✓ keyless Codex (ChatGPT): using {path} on your computer (refreshed host-side, never in the box)."
            )
        else:
            _err(
                f"⚠ keyless Codex (ChatGPT) is on but no usable {path} — run `codex login` (ChatGPT) on your computer first."
            )

    agents = (
        ("Claude", config.claude_keyless(), keyless.CLAUDE_KEYLESS),
        ("Codex", config.codex_keyless(), keyless.CODEX_KEYLESS),
    )
    for provider, mode, taxonomy in agents:
        if not mode or mode == "chatgpt":  # chatgpt handled above (auth.json, not host.env)
            continue
        spec = taxonomy.get(mode)
        if not spec:  # a mode with no host.env var (shouldn't happen for the api-key shapes)
            _err(f"⚠ {provider} keyless = {mode!r} isn't supported yet — no credential captured.")
            continue
        keyless.ensure_cred(
            config.host_env_file(),
            spec["env"],
            f"{provider} {mode} credential",
            interactive=sys.stdin.isatty(),
            # getpass hides the paste (no terminal echo / scrollback) — a real secret.
            prompt=getpass.getpass,
            echo=_err,
            how=spec.get("how", ""),
        )


def _warn_keyless_axis_at_rest() -> None:
    """Host-side, before box-up: a keyless agent whose posture axis is still at rest.

    This is the last step of the scaffold's step 2 ("uncomment ONE agent, then `fy box up`") and the
    easiest to skip, because nothing else looks wrong: declaring ``keyless`` is what CREATES the
    axis (``ClaudePlugin.axes`` returns nothing without it) but it does not ARM it, so the box comes
    up with its install, its volumes and its DUMMY credential — and then the agent 401s against an
    otherwise perfect box. The same failure the comment above ``_capture_keyless`` describes,
    reached from the other side: there the host had no token, here the posture won't let the proxy
    inject the one it has.

    Said HERE and not from ``fy mode``, deliberately. An axis at its default rung is the PRODUCT —
    secretless-by-default, armed for a session and TTL'd back down — so warning on every posture
    read would be nagging at a resting posture, and would be tuned out by the time it mattered. A
    session-starting verb is where "you are about to use this agent" is actually true.
    """
    from . import devmode

    declared = [
        (axis, table, kind)
        for axis, table, kind in (
            ("claude", "[claude]", config.claude_keyless()),
            ("codex", "[codex]", config.codex_keyless()),
        )
        if kind
    ]
    if not declared:  # no keyless ⇒ no axis to be off (a bare [claude] logs in inside the box)
        return
    try:
        mode = devmode.read(apply_expiry=True)["mode"]
    except Exception as e:  # pragma: no cover — a corrupt/absent mode file must not block box-up
        _err(f"⚠ couldn't read the mode to check the agent switches ({e}) — skipping.")
        return
    rungs, defaults = devmode.axes(), devmode.axis_defaults()
    for axis, table, kind in declared:
        rest = defaults.get(axis)
        if rest is None or mode.get(axis, rest) != rest:
            continue
        # The rung to suggest comes from the registry, not a literal "on": the axis belongs to the
        # plugin, and this message must not be the thing that goes stale if its rungs change.
        arm = next((r for r in rungs.get(axis, ()) if r != rest), "on")
        _err(
            f"⚠ {table}.keyless = {kind!r} is declared but the mode has {axis}={rest} — the box "
            f"gets only a dummy credential, so the agent cannot reach its API.\n"
            f"  Arm it: `fy mode {axis}={arm}`  (or `fy tui`, where one keypress flips it)."
        )


def _capture_secrets() -> None:
    """Host-side, before box-up: for every secret the CURRENT posture declares it needs (plugin
    ``secrets`` hooks + the consumer's ``[[secret]]`` rows), make sure it's in host.env — prompting
    once on a TTY, warning (never blocking) without one. This is the BACKSTOP: the posture change
    itself asks first (`fy mode …` / the TUI, via :func:`devmode.missing_secrets`), since the
    secret is consumed by the supervisor's proxy, not the box — box-up catches whatever arrived by
    another door (a worktree seeded with a posture, a `--no-tty` set). This is the declarative
    replacement for a consumer script that fetched the secret from a vault: foldyard checks
    presence and echoes the declared ``how`` hint for the human to run, and never executes it. See
    :class:`foldyard.plugins.Secret`."""
    from . import devmode

    try:
        mode = devmode.read(apply_expiry=True)["mode"]
    except Exception as e:  # pragma: no cover — a corrupt/absent mode file must not block box-up
        _err(f"⚠ couldn't read the mode to check declared secrets ({e}) — skipping.")
        return
    keyless.capture_secrets(
        config.host_env_file(),
        registry().secrets(mode),
        interactive=sys.stdin.isatty(),
        # getpass hides the paste (no terminal echo / scrollback) — a real secret.
        prompt=getpass.getpass,
        echo=_err,
    )


def _up(
    ctx, engine: str, box: str, net: str, *, recreate: bool = False, args: list[str] | None = None
) -> int:
    """`fy box up`, and with ``recreate`` `fy box recreate`: everything that can refuse runs
    first (the gates, the captures, the supervisor's readiness, the image build, the plugins'
    box args, the network check), and a running box is removed only right before its
    replacement is created, so a restart that can't go ahead leaves it as it was."""
    env = ctx.env
    img = config.box_image()["tag"]
    main = ctx.main
    checkout = env["FOLDYARD_CHECKOUT"]
    here = env.get("HERE") or config.dev_vm_rel()
    worktree = ctx.worktree

    # The box ALWAYS routes its egress through the host supervisor's always-on proxy (it's where
    # keyless agent-auth injection happens), so make sure that supervisor is up — launch it detached
    # if nothing's serving. `fy up` does this too, but a box-only flow (`fy box up` / `fy claude`
    # without a prior `fy up`) never would, leaving the box pointed at a dead :8088 even with axes
    # like penpot/capture marked "on" (a stored posture is NOT a running daemon). Idempotent +
    # Host-only (a no-op in the box, or when a supervisor already serves its daemons). Done before the
    # early-return so even an already-up box re-checks, and as early as this so the supervisor boots
    # while the capture prompts below run; `await_ready` then waits for its jobs.
    from . import supervisor

    supervisor.ensure_background()

    # Declared `[[secret]]` capture runs BEFORE the already-up early-return: a secret is read by
    # the HOST minter at mint time, so it matters whether the posture needs it, not whether the box
    # was just created. Turning a `github-app` switch on with a box already running must still
    # prompt for the PEM. Keyless agent creds are captured here too, for the same reason — the REAL token feeds the
    # host proxy's minter, not the container (only the DUMMY is baked at create time — nagged in the
    # already-up branch below). Keeping them below the return "because the dummy is create-time" is
    # how declaring [claude] on a running box got no prompt until `fy box down`, while the proxy
    # injected nothing and the box 401'd for days.
    _capture_secrets()
    _capture_keyless()
    # Above the early return for the same reason: arming an axis is host-side and needs no recreate,
    # so an already-up box is exactly where this is most likely to be the one thing still missing.
    _warn_keyless_axis_at_rest()
    # Before anything uses the supervisor's jobs — the first build reaches the proxy within a
    # second — and AFTER the captures: a daemon blocked on a secret they just stored unblocks on
    # the next tick instead of refusing the launch that fixed it.
    if not supervisor.await_ready():
        return 1

    expected_fingerprint = _box_image_fingerprint(main)

    prepared = False
    # A recreate of a running box: what `box down` does, but only once everything below that can
    # still refuse has had its chance (the build a changed box.Dockerfile or [box].packages needs,
    # which the egress wall can refuse; the plugins' box args; the network). The `if replacing:` block
    # before the create removes it.
    replacing = recreate and _running(engine, box, env)
    if replacing:
        if not _agents_may_stop(engine, box, env, args or []):
            print("Aborted — the box is still running.")
            return 1
        rc, img = _prepare_image(engine, img, main, expected_fingerprint, env)
        if rc != 0:
            print(f"✗ The box image didn't build: dev box {box} is still running, as it was.")
            return rc
        prepared = True

    if not replacing and _running(engine, box, env):
        _warn_stale_proxy_port(engine, box, env)  # a pre-band box strands on a dead proxy port
        _warn_stale_pooled_ports(engine, box, env)  # a worktree it knows moved onto a pool
        _warn_stale_runtime(engine, box, env)  # [machine].runtime is create-time too
        _, run_fingerprint = _box_run_image(engine, img, expected_fingerprint, env)
        if _fingerprint(engine, "container", box, env) != run_fingerprint:
            print(
                f"⚠ dev box {box} was built from an older image definition. Recreate it to pick "
                "up the current tools: `fy box recreate`."
            )
        # Config drift a running box CANNOT pick up live: the Claude install, volumes and dummy
        # credential are all create-time (claude.py box_args/box_bootstrap), so a box created
        # before [claude] was declared stays shell-only however often `fy box up` reruns. A box
        # created WITH [claude] bakes CLAUDE_CONFIG_DIR — its absence is the drift signal.
        quiet: set[str] = set()  # plugins whose drift a row below already names
        if config.claude_enabled() and _baked_env(engine, box, env, "CLAUDE_CONFIG_DIR") is None:
            quiet.add("claude")
            print(
                "⚠ [claude] is declared but this box was created without it (no Claude install, "
                "volumes or dummy credential). Recreate to add them: `fy box recreate`."
            )
        # Same drift, same signal, for codex: a box created WITH [codex] bakes CODEX_HOME. Without
        # this row the failure is SILENT and reads as an auth bug — the box has no codex, `fy codex`
        # says "add a [codex] table" (which you already did), and nothing points at the recreate.
        if config.codex_enabled() and _baked_env(engine, box, env, "CODEX_HOME") is None:
            quiet.add("codex")
            print(
                "⚠ [codex] is declared but this box was created without it (no Codex install, "
                "~/.codex volume or keyless seed). Recreate to add them: `fy box recreate`."
            )
        # And the same for copilot: a box created WITH [copilot] bakes COPILOT_HOME.
        if config.copilot_enabled() and _baked_env(engine, box, env, "COPILOT_HOME") is None:
            quiet.add("copilot")
            print(
                "⚠ [copilot] is declared but this box was created without it (no Copilot install "
                "or ~/.copilot volume). Recreate to add them: `fy box down && fy box up`."
            )
        _warn_env_drift(engine, box, ctx, quiet)  # every other create-time name
        _warn_mask_gaps(engine, box, ctx)  # and its mounts: shadows + other checkouts' masks
        _remount_box_made(engine, box, env, checkout, main)
        _warn_predates_box_dirs(engine, box, env)
        _warn_stale_foldyard(engine, box, env)
        if not ensure_harden(engine, box, env):  # a box from before the hygiene gets it here
            print(
                "⚠ couldn't (re)apply the in-box editor-attach hygiene (bash in the box failed) — "
                "`fy verify` in the box says what is exposed; `fy box recreate` rebuilds it."
            )
        if why := ensure_git_hooks(engine, box, env, checkout):  # [box].git_hooks, re-applied
            print(f"⚠ git hooks: {why}")
        print(f"✓ dev box {box} already up. Attach: {_attach_hint(worktree)}")
        return 0
    if not replacing and _exists(engine, box, env):
        subprocess.run(
            [engine, "rm", "-f", box], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    if not prepared:
        rc, img = _prepare_image(engine, img, main, expected_fingerprint, env)
        if rc != 0:
            return rc

    # Where the agents' transcripts bind out to on your computer: the checkout's own slot in the
    # from-box (ADR-0033) where the VM shares one — out of the checkout, so `git clean` and grep
    # never see them — else the legacy dirs inside the checkout (a VM from before the from-box).
    vm_from_box = machine.from_box_mounted()
    from_box = vm_from_box
    claude_out = f"{checkout}/{here}/.devbox-claude/projects"
    codex_out = f"{checkout}/{here}/.devbox-codex/sessions"
    copilot_out = f"{checkout}/{here}/.devbox-copilot/session-state"
    if from_box:
        # A name no slot can carry is one `fy worktree add` refuses, so this is all but
        # unreachable: it falls back to the legacy place, which the sync reads too.
        try:
            claude_out = str(boxmounts.from_box_dir() / boxmounts.claude_rel(worktree))
            codex_out = str(boxmounts.from_box_dir() / boxmounts.codex_rel(worktree))
            copilot_out = str(boxmounts.from_box_dir() / boxmounts.copilot_rel(worktree))
        except ValueError:
            from_box = False
    transcripts_dir = os.environ.get("DEVBOX_TRANSCRIPTS") or claude_out
    box_home, claude_in_box, image_locales, image_lc_all = _probe_image(engine, img, env)
    # Resolved HOME paths the agent/editor plugins' box_args need (they only get `env`): the box
    # HOME, where Claude resolves ~/.claude, and the host-side transcripts dir to bind in.
    env["FY_BOX_HOME"] = box_home
    env["FY_CLAUDE_HOME"] = claude_in_box
    env["FY_TRANSCRIPTS"] = transcripts_dir
    env["FY_CODEX_TRANSCRIPTS"] = os.environ.get("DEVBOX_CODEX_TRANSCRIPTS") or codex_out
    env["FY_COPILOT_TRANSCRIPTS"] = os.environ.get("DEVBOX_COPILOT_TRANSCRIPTS") or copilot_out
    # Mount the MAIN repo root (a worktree's `.git` points into it) + the WORKTREES ROOT, so every
    # box sees every sibling checkout: an agent can read/edit a worktree copy (the machine already
    # mounts this root — it was only the container that couldn't see it), and `worktree init_config`
    # can run the consumer's init script in here instead of on the host. Cross-worktree reach is
    # within the existing trust tier (ADR-0004: worktrees are your own code at equal trust); posture
    # state stays host-side, so no box gains another worktree's credentials.
    mounts = ["-v", f"{main}:{main}"]
    wt_root = config.worktrees_root(main)
    if wt_root.is_dir() and not str(wt_root).startswith(f"{main}/"):
        mounts += ["-v", f"{wt_root}:{wt_root}"]
    if checkout != str(main) and not str(checkout).startswith(f"{wt_root}/"):
        mounts += ["-v", f"{checkout}:{checkout}"]
    # The to-box (ADR-0033), read-only: what your computer publishes for every box of the project.
    # The `:ro` is defence in depth — the VM's own mount is read-only on the host's side.
    box_dirs: list[str] = []
    if vm_from_box:  # what the VM shares (verify's exemption), whether or not this box binds a slot
        box_dirs += ["-e", f"{boxmounts.ENV_FROM_BOX}={boxmounts.from_box_dir()}"]
    if machine.to_box_mounted():
        mounts += ["-v", f"{boxmounts.to_box_dir()}:{boxmounts.TO_BOX_IN_BOX}:ro"]
        box_dirs += ["-e", f"{boxmounts.ENV_TO_BOX}={boxmounts.to_box_dir()}"]

    # Shadow each in-tree build-artifact dir with a per-box named volume (uid-squash
    # workaround): the volume masks the host bind mount at that subpath.
    shadow_args = []
    for d in config.box_shadow_volumes():
        shadow_args += ["-v", f"{shadow_volume(box, d)}:{checkout}/{d}"]
    # …and every OTHER checkout this box binds gets those dirs masked read-only (crossmask): an
    # install there from this box would otherwise land on your computer's disk, shared with your
    # own tools. The worktrees come from the host's registry, never a listing of the mount.
    masks, unmaskable = crossmask.targets(
        checkout, main, wt_root, crossmask.registered(main), config.box_shadow_volumes()
    )

    # Stage the proxy CA under the checkout (VM-visible) before box_args mounts it — the machine
    # mounts ONLY repo + worktrees, so a CA under ~/.mitmproxy can't be bind-mounted. AMBIENT and
    # UNCONDITIONAL: the proxy plugin's box_args mounts the CA whenever it EXISTS (the ambient-CA
    # rule — trust pre-positioned regardless of routing), so staging MUST be just as ambient. Gating
    # staging on proxy_enabled/an injector marker (as this once did) leaves MITMPROXY_CA at its host default
    # ~/.mitmproxy/… for a proxy-less box; box_args then ambient-mounts that NON-VM-visible host
    # path and `podman run` dies with `statfs …: no such file or directory`. stage_ca_for_box
    # no-ops (returns None) when no CA exists, so calling it always is safe for a truly CA-less box.
    from .plugins import proxy  # lazy: keep the registry-load hot path import-light

    proxy.stage_ca_for_box(checkout, here)

    # Credential box env/mounts from the plugins (proxy CA+env, [[inject]] dummies; gcp metadata).
    try:
        plugin_args = registry().box_args(env)
    except SystemExit as e:
        _err(str(e))
        return 1

    # Core box volumes: the engine socket, the shared on-PATH tools prefix (foldyard + consumer
    # [[box.tools]]), and the configured caches. The agent/editor volumes (Claude config/native +
    # transcripts, vscode-server) come from the gated claude/vscode plugins' box_args above.
    # Under the gVisor posture the box's OWN engine socket is the NARROWED runsc socket (the
    # filter): everything the box creates (siblings, the stack from an in-box `fy up`) runs under
    # gVisor too, and the filter strips the runtime opt-out from every create, so the box cannot
    # opt itself or a sibling out by choosing a socket OR by asking for another runtime.
    gvisor = sandbox.wanted()
    sock_in_vm = sandbox.box_socket() if gvisor else config.box_sock_in_vm()
    agent_vols = [
        "-v",
        f"{sock_in_vm}:/var/run/docker.sock",
        "-v",
        "devbox_tools:/opt/fy-tools",
        # Agent-neutral persisted shell state (bash history — see the _BASE_SCRIPT HISTFILE
        # block). Unconditional like devbox_tools, so a shell-only box keeps history too.
        "-v",
        f"devbox_shell:{box_home}/.devbox",
    ]
    for cache in config.box_caches():
        agent_vols += ["-v", f"{cache['volume']}:{box_home}/{cache['path'].lstrip('/')}"]

    env_args = _create_env(
        env,
        project=ctx.project,
        worktree=worktree,
        box_home=box_home,
        image_locales=image_locales,
        image_lc_all=image_lc_all,
        gvisor=gvisor,
    )

    # Who creates `{project}_default` before the box attaches? Stack-less project → nobody
    # else ever will; external_network consumer → foldyard owns it (compose declares it
    # external), which is what lets `box up` run before any `up`. Create it (no-op once it
    # exists). A compose-OWNED network is compose's to create — pre-creating it would lack
    # compose's labels and break the stack's first `up` — so a missing one means the stack
    # has never been up: say so instead of dying on podman's cryptic "network not found".
    if not _has_compose() or config.external_network():
        stack.ensure_network(engine, net, env)
    elif not stack.network_exists(engine, net, env):
        _err(f"✗ network {net} doesn't exist yet — it's created by the stack's first up:")
        _err("      foldyard up")
        _err("  (or set [project].external_network in foldyard.toml + declare the network")
        _err("  external in compose to let foldyard own it — then box up works standalone).")
        return 1

    mask_args: list[str] = []
    if masks and _ensure_note(engine, img, env, main, wt_root):
        mask_args = crossmask.run_args(crossmask.note_volume(), masks)
        print(
            f"  other checkouts' dependency dirs → read-only ({len(masks)}; an install there "
            "runs in that checkout's own box)"
        )
    elif masks:
        unmaskable = [m.path for m in masks] + unmaskable
        print(f"⚠ couldn't create the note volume {crossmask.note_volume()}.")
    if unmaskable:
        print(
            "⚠ not masked in this box, so an install there from it lands on your computer's disk: "
            + ", ".join(unmaskable)
        )

    # Both resolved before the old box goes, since either can refuse: the gVisor create endpoint
    # (no ssh target), and the wheel the new box installs foldyard from (a host editable install
    # builds one).
    create_env = sandbox.engine_env(env, machine.BACKEND, machine.MACHINE) if gvisor else env
    fy_subst = _foldyard_install_subst(checkout, here)
    if replacing and fy_subst.get("fy_stage_failed"):
        print(
            f"✗ Couldn't build foldyard for the new box (above); dev box {box} is still running, "
            "as it was."
        )
        return 1
    if replacing:
        # Everything above that could refuse has passed: the old box goes now, and only now.
        if _remove(engine, box, env) is None:
            print(
                f"✗ Couldn't remove dev box {box}: it's still running, as it was "
                f"(`{engine} rm -f {box}` refused)."
            )
            return 1
        print(f"✓ dev box {box} removed (login/CLI volumes kept) — creating it again…")
    if from_box:
        from . import transcripts

        # The legacy bind-out is dead from here (its bind is create-time, the old box is gone):
        # moved into the slot each agent now binds, or archived and kept where it binds elsewhere.
        def _slot(enabled: bool, override: str, out: str) -> Path | None:
            return Path(out) if enabled and not os.environ.get(override) else None

        claude_slot = _slot(config.claude_enabled(), "DEVBOX_TRANSCRIPTS", claude_out)
        codex_slot = _slot(config.codex_enabled(), "DEVBOX_CODEX_TRANSCRIPTS", codex_out)
        try:
            # Each slot this box binds, checked again now that no box can race it: the old one
            # ran until `_remove`, after `box_args` had made the slots, so it could have swapped
            # one for a link, whether or not there is a legacy tree to move.
            for slot in (claude_slot, codex_slot):
                if slot is not None:
                    boxmounts.ensure_bind_source(slot)
            transcripts.migrate_legacy(
                Path(checkout), here, claude_to=claude_slot, codex_to=codex_slot
            )
        except OSError as e:
            # A link in the slot, planted by the old box after the slot was checked and before it
            # was removed: nothing can race this check, and the create would bind through it.
            gone = " The old box has been removed." if replacing else ""
            _err(f"✗ Not creating dev box {box}: its from-box slot refused a write ({e}).{gone}")
            _err("  Look at what is in that slot on your computer, remove it, then `fy box up`.")
            return 1
    print(f"▶ starting long-lived dev box {box} (network {net})…")
    _say_image_overrides(
        *_image_user_workdir(engine, img, env), checkout, packaged=_packaged(config.box_image())
    )
    if config.claude_enabled():
        print(
            f"  claude home → {claude_in_box} (in box); transcripts → {transcripts_dir} (on your computer; survives nuke)"
        )
    if config.codex_enabled():
        print(f"  codex sessions → {env['FY_CODEX_TRANSCRIPTS']} (on your computer; survives nuke)")
    if config.copilot_enabled():
        print(
            f"  copilot sessions → {env['FY_COPILOT_TRANSCRIPTS']} (on your computer; survives nuke)"
        )

    run = [
        engine,
        "run",
        "-d",
        "--user",
        "0",
        "--security-opt",
        "label=disable",
        "--name",
        box,
        "--network",
        net,
        *mounts,
        *shadow_args,
        *mask_args,
        *plugin_args,
        "-w",
        checkout,
        *agent_vols,
        *env_args,
        *box_dirs,
        # A real PID 1 that reaps. `sleep` never waits, so every orphan handed to it stayed a
        # zombie for the box's life — one per `git commit` (2.47's detached auto-maintenance) —
        # until the box hit podman's 2048-pid limit and thread creation aborted its agents.
        "--init",
        img,
        *boxworktree.start_argv("sleep", "infinity"),
    ]
    _echo(run)
    # ONLY the create goes through the runsc socket (the runtime is decided by the SOCKET a
    # container is created through, never by a flag the box could omit); probes, exec and the
    # build stay on the stack env — both services share the VM's one libpod store.
    created = subprocess.run(
        run,
        env=create_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    # What the engine said about the box's image, cleaned (its stdout is only the new id).
    for line in (created.stderr or "").splitlines():
        guestcompose.show(line)
    if created.returncode != 0:
        _err("✗ dev box create failed")
        return 1
    if gvisor and sandbox.RUNTIME not in (got := _oci_runtime(engine, box, env)):
        # Fail closed: never bootstrap (and hand credentials to) a box outside the posture.
        _err(
            f"✗ dev box {box} came up under runtime {got or 'unknown'!r}, not gVisor "
            f"({sandbox.RUNTIME}) — the VM's gVisor setting was not applied; removing it. "
            "`fy up` re-provisions the gVisor socket (machine ensure); then retry."
        )
        subprocess.run([engine, "rm", "-f", box], env=env, stdout=subprocess.DEVNULL)
        return 1

    # One-time MONITORED install steps (core foldyard + Claude, plugins, consumer [[box.tools]]),
    # then warm deps in the background. Output streams through so each step's ✓/⏭/✗ is visible,
    # relayed with its control sequences stripped: the steps run the box's tools and code.
    # foldyard self-install resolves its source host-side (vendored repo → editable; else a staged
    # wheel from an editable host install; else a PyPI version pin) so `fy` works even in a repo
    # that doesn't vendor foldyard (e.g. homelab) — never assumes an editable checkout on the mount.
    guestcompose.stream_here(
        [engine, "exec", box, "bash", "-lc", _bootstrap_script(checkout, here, env, fy_subst)],
        env,
    )
    if not os.environ.get("DEVBOX_SKIP_DEPS") and config.box_warmup():
        print("▶ warming deps in background (log: /tmp/devbox-deps.log inside the box)…")
        subprocess.run(
            [engine, "exec", "-d", box, "bash", "-lc", _warmup_script(checkout)], env=env
        )

    print("✓ up. Attach a session (repeatable for multiple sessions):")
    print(f"    {_attach_hint(worktree)}")
    return 0


def main(cmd: str = "shell", args: list[str] | None = None) -> int:
    if cmd in ("recreate", "down") and config.in_box():
        # From in here the removal would end this very process half-way, and the agent that asked
        # for it, with nothing left to create the box again. Another worktree's box is refused too:
        # it may hold somebody else's session. Guidance, not a wall: a box has the engine.
        if cmd == "recreate":
            _err("✗ `fy box recreate` removes the box it runs in — run it from your computer.")
        else:
            _err(
                "✗ `fy box down` would end this box, or another worktree's, and every session in "
                "it — run it from your computer. A worktree you're done with goes, box and all, by "
                "`fy worktree remove <name>` there; in here that takes the ones a box made."
            )
        return 1
    # Fail fast on unmet host prereqs before _ctx() creates the machine.
    if cmd in ("up", "recreate"):
        from . import preflight

        preflight.check_or_abort(f"fy box {cmd}")
        # An agent table with no `keyless` would be a box someone logs into: refused (ADR-0008,
        # amended 2026-11-18), after the gate so it reads the adopted config.
        if agents := preflight.agent_issues():
            for block in agents:
                _err(block)
            return 1
        # After the gate (it reads the adopted config), before _ctx() can start the VM: a
        # `[box].env` that sets a name foldyard owns is refused before anything is started,
        # removed or built.
        try:
            config.box_env()
            config.box_git_hooks()  # read again at bootstrap, after the old box is gone
        except SystemExit as e:
            _err(str(e))
            return 1
    if cmd in ("up", "recreate", "build"):  # a malformed [box].packages, before anything is built
        try:
            config.box_packages()
        except SystemExit as e:
            _err(str(e))
            return 1
    if cmd in ("down", "ps") and not stack.engine_reachable("stop" if cmd == "down" else "show"):
        # Read/teardown verbs must never provision the VM _ctx() would ensure. A `box down`
        # with no machine still clears the posture mirror below on the up path; with the VM
        # gone the box is gone too, so drop the mirror here as well.
        if cmd == "down":
            config.mirror_file().unlink(missing_ok=True)
        return 0
    if cmd in ("shell", "exec"):
        # These need the box already RUNNING, which a stopped VM rules out — refuse from the
        # read-only probe rather than let _ctx() boot the machine only to say "not running".
        wt = config.active_worktree()
        if not stack.engine_reachable("attach to", _start_hint(wt)):
            # `exec --skip-if-down` is the git-hook path: a down box is its clean no-op.
            return 0 if cmd == "exec" and "--skip-if-down" in (args or []) else 1
    ctx = _ctx()
    engine = config.engine()
    box, net = _names(ctx)
    env = ctx.env

    if cmd == "exec":
        return _exec(engine, box, ctx, env, args or [])
    if cmd == "build":
        # A walled build's egress is the supervisor's proxy, and `fy box build` may be the first
        # host verb since the VM started.
        from . import supervisor

        supervisor.ensure_background()
        if not supervisor.await_ready():
            return 1
        rc = _build_img(engine, ctx.main, env)
        tag = config.box_image()["tag"]
        if rc == 0:
            rc, tag = _ensure_packages_layer(
                engine, tag, _box_image_fingerprint(ctx.main), env, force=True
            )
        if rc == 0:
            print(f"✓ built {tag}. Start the box: fy box up")
        return rc
    if cmd in ("up", "recreate"):
        return _up(ctx, engine, box, net, recreate=cmd == "recreate", args=args or [])
    if cmd == "shell":
        if not _running(engine, box, env):
            _err(f"dev box {box} not running — {_start_it(ctx.worktree)}")
            return 1
        # Same idempotent prepend the bootstrap uses, not a raw `PATH=…:$PATH` — this exec's
        # `bash -l` re-reads the rc files on top of whatever we set here, which is how the box's
        # PATH used to grow a fresh copy of both dirs on every attach.
        script = (
            f'{_PATH_PREPEND_SNIPPET}{_TERM_FALLBACK_SNIPPET}\ncat <<"MOTD"\n{_motd(box)}\nMOTD\n'
            "exec bash -l"
        )
        return subprocess.run(
            [engine, "exec", "-it", *_terminal_env(), box, "bash", "-lc", script], env=env
        ).returncode
    if cmd == "down":
        if _running(engine, box, env) and not _agents_may_stop(engine, box, env, args or []):
            print("Aborted — the box is still running.")
            return 1
        removed = _remove(engine, box, env)
        if removed is None:
            print(f"✗ Couldn't remove dev box {box}: `{engine} rm -f {box}` refused.")
            return 1
        if removed:
            print(f"✓ dev box {box} stopped (login/CLI volumes kept).")
        else:
            print(f"(no dev box {box})")
        # The posture mirror exists FOR box sessions; with the box gone it's just an untracked
        # file dirtying the checkout (release flows choke on it). `box up` + the supervisor
        # reseed it while a box is up.
        config.mirror_file().unlink(missing_ok=True)
        return 0
    if cmd == "ps":
        return subprocess.run(
            [
                engine,
                "ps",
                "-a",
                "-f",
                f"name=^{box}$",
                "--format",
                "table {{.Names}}\t{{.Status}}\t{{.Networks}}",
            ],
            env=env,
        ).returncode
    _err("usage: foldyard box {build|up|recreate|shell|exec|down|ps}")
    return 2


def _prepare_image(
    engine: str, img: str, main: Path, expected_fingerprint: str, env: dict
) -> tuple[int, str]:
    """The image a create runs: built (or re-tagged from the base VM's) when its definition
    changed, then `[box].packages` layered on. Returns the build's exit code and that image."""
    if _fingerprint(engine, "image", img, env) != expected_fingerprint and not _from_base_image(
        engine, img, expected_fingerprint, env
    ):
        rc = _build_img(engine, main, env)
        if rc != 0:
            return rc, img
    return _ensure_packages_layer(engine, img, expected_fingerprint, env)


def _remove(engine: str, box: str, env: dict) -> bool | None:
    """Remove the box's container (its login/CLI volumes stay); False when there was none, None
    when the engine refused (the box is still there).

    Belt-and-suspenders: promote this box's transcripts to the durable host store before we drop
    the container. The bound-out dir survives the removal, but archiving here keeps the host's
    `claude --resume` in sync. Best-effort — never block a teardown. Lazy import avoids a
    stack↔transcripts cycle."""
    from . import transcripts

    transcripts.sync_current(env)
    if not _exists(engine, box, env):
        return False
    if subprocess.run([engine, "rm", "-f", box], env=env, stdout=subprocess.DEVNULL).returncode:
        return None
    return True


def _agents_may_stop(engine: str, box: str, env: dict, args: list[str]) -> bool:
    """Before `box down` removes a running box: name the `fy agent` sessions still running in it,
    which go with it, and on a terminal ask (``--yes``, or no terminal — the TUI, which asks for
    itself, a script, `fy worktree remove` after its own confirm — says so and carries on)."""
    from . import agents

    live = agents.live_in(engine, box, env)
    if not live:
        return True
    _err(f"⚠ {len(live)} agent session(s) still running in {box} will be stopped with it:")
    for s in live:
        _err(f"    {s.name}  ({s.agent or '?'}, {s.state}){f'  id {s.id}' if s.id else ''}")
    if "--yes" in args or not sys.stdin.isatty():
        return True
    # Drop anything typed before the question was on screen: an early keystroke isn't an answer,
    # and a stray "y" mustn't confirm a teardown.
    with contextlib.suppress(Exception):
        import termios

        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    try:
        return input("Stop them and remove the box? (y/N): ").strip() in ("y", "Y")
    except EOFError:
        return False


def _exec(engine: str, box: str, ctx, env: dict, args: list[str]) -> int:
    """Run a command NON-interactively in the running dev box, at the caller's cwd (the repo is
    bind-mounted at the same path in the box, so platform/ on the host is platform/ in the box).
    The primitive behind git hooks dispatching into the box: `foldyard box exec '<shell-cmd>'`.

    `--skip-if-down` makes a stopped box a clean no-op (exit 0 + note) instead of an error — for
    hooks that shouldn't block a host-side commit when the box is down (CI stays the backstop)."""
    skip_if_down = "--skip-if-down" in args
    rest = [a for a in args if a != "--skip-if-down"]
    if not rest:
        _err("usage: foldyard box exec [--skip-if-down] <shell-command> [args…]")
        return 2
    # One arg → a ready shell string (the hooks path; preserves the command's own quoting);
    # multiple → join them shell-safely (the `fy box exec ls -la` ergonomic path).
    script = rest[0] if len(rest) == 1 else shlex.join(rest)
    if not _running(engine, box, env):
        hint = _start_hint(ctx.worktree)
        if skip_if_down:
            _err(f"(dev box {box} not running — skipping; start it with `{hint}` or run inside it)")
            return 0
        _err(f"dev box {box} not running — {_start_it(ctx.worktree)}")
        return 1
    # Login shell so PATH (pnpm/node/uv) matches an attached `fy box shell`. Relayed: the git hooks
    # run this during a `git commit` on your computer, and what a hook prints is the box's. Only
    # what goes to your terminal is cleaned: a file or a pipe gets the bytes as they are, since that
    # output is data (`> dump.sql`, `| xargs -0`). Nothing changes for the command: with no `-i`
    # its stdin was never yours, and with no `-t` its output was already a pipe in the box. Its exit
    # code is the hook's, so a failing one still blocks the commit.
    return guestcompose.stream_here(
        [engine, "exec", "-w", os.getcwd(), box, "bash", "-lc", script],
        env,
        clean_only_terminals=True,
    )
