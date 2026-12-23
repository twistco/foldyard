"""foldyard configuration & path resolution (consumer-side).

Answers the rest of the package's "where/what/which" questions, project-agnostically:

  - **Where is the consumer repo?** (``repo_root``)
  - **What is the project called?** (``project`` — prefixes the host state dir)
  - **What names the stack?** (``project_prefix``, ``app_service``) and **which
    ports / compose files does it use?** (``port_bases``, ``compose_files``)
  - **Which container engine drives it?** (``engine`` — podman, or a refusal)
  - **How is the rootless machine sized/named?** (``machine_name``, ``machine_resources``)
  - **Where does host-side posture state live?** (``~/.foldyard/<project>/`` —
    deliberately OUTSIDE the repo mount, so nothing in the VM/box can escalate its
    own posture; ADR-0006)
  - **Where do the dev-VM assets live?** (``dev_vm_dir`` — compose overrides and the
    gitignored mode mirror. DATA PATHS ONLY: the credential minters and the egress-proxy
    addon are packaged, because the host must never execute a file from the mount —
    ADR-0023.)

Every project-specific value is lifted out of the package and read from here, so
foldyard works for any consumer that ships a ``foldyard.toml`` (docs/configuration.md).
Sources, in priority order: explicit env vars (always win — the SPIKE rule that
explicit env beats mode-derived config), then ``foldyard.local.toml`` (gitignored,
per-developer; deep-merged over the next — and able to SUBTRACT a block with
``disabled = true``, see :func:`merge_config`), then ``foldyard.toml`` in the repo
root, then sensible defaults. Stdlib only — this runs on the host system python3 and
in the box, on the recipe hot path.
"""

from __future__ import annotations

import contextvars
import ipaddress
import json
import math
import os
import re
import subprocess
import sys
import threading
import tomllib
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator


def _git_toplevel(start: Path) -> Path | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip())
    except Exception:
        pass
    return None


# ── resolved-config object + ambient binding (per-consumer / per-worktree) ─────────────
# A ``Config`` is a foldyard config resolved for ONE consumer checkout + worktree: its repo
# root, its worktree key, and its parsed+merged ``foldyard.toml``. Today config is read through
# ~50 module-level functions backed by an lru-cached ambient parse; that works per-invocation
# (the recipes set ``FOLDYARD_REPO``/``WORKTREE`` for the active checkout) but a LONG-LIVED
# process — ``fy host``'s supervisor, the TUI — needs to resolve several worktrees' configs at
# once (the per-consumer registry + per-worktree posture; see the per-consumer-registry-plan doc).
#
# So a ``Config`` can be BOUND for the duration of a ``with config.using(cfg): …`` block: while
# bound, every module function (and therefore every plugin reading ``config.X()``) resolves
# against ``cfg`` instead of the ambient env/CWD. This keeps the module-function API (so plugins
# and the test suite's ``monkeypatch.setattr(config, "X", …)`` are unchanged) while letting the
# registry + state paths be an explicit function of a resolved config.


@dataclass(frozen=True)
class Config:
    """A foldyard config resolved for one consumer checkout + worktree (the unit the registry
    and posture state key on). Bind it with :func:`using`; build one with :func:`resolve`.
    Attribute access for any module-level config function (``cfg.gcp_project()``,
    ``cfg.mode_file()``) runs that function under this config's binding — one implementation,
    no duplication."""

    repo_root: Path
    worktree: str  # "" = the main checkout; otherwise the worktree dir name
    toml: dict
    # What NAMES the project for a worktree, registered or not, adopted or not: main's identity
    # (:func:`worktree_identity`), which beats the worktree's own config. Empty for main's own,
    # but in a box, where it is what your computer baked in.
    identity: dict = field(default_factory=dict)
    # The main checkout, for a worktree on your computer (registered or not): known when the
    # config is made, so nothing asks git in ``repo_root`` — whose ``.git`` file the box can write,
    # naming a git dir (and a "main") of its choosing — which main it belongs to. None for main's
    # own config, and in the box.
    main: Path | None = None

    def has_table(self, name: str) -> bool:
        """Does this config DECLARE the top-level table ``name`` (even empty)? The opt-in
        signal for config-gated plugins (the core/declared split, registry plan Step C)."""
        return isinstance(self.toml.get(name), dict)

    def __getattr__(self, name: str) -> Any:
        # Ergonomic delegation: cfg.<module-config-fn>(…) == that function under `with using(self)`.
        # Only public module-level callables qualify; everything else is a real attribute error.
        if not name.startswith("_"):
            fn = globals().get(name)
            if callable(fn):

                def bound(*args: Any, **kwargs: Any) -> Any:
                    with using(self):
                        return fn(*args, **kwargs)

                return bound
        raise AttributeError(name)


_BOUND: contextvars.ContextVar[Config | None] = contextvars.ContextVar(
    "foldyard_config", default=None
)


@contextmanager
def using(cfg: Config) -> Iterator[Config]:
    """Bind ``cfg`` as the active config for the duration of the block: every config function
    (and every plugin reading ``config.X()``) resolves against it. Restores the previous binding
    on exit, so it nests and is exception-safe."""
    token = _BOUND.set(cfg)
    try:
        yield cfg
    finally:
        _BOUND.reset(token)


def bound_config() -> Config | None:
    """The currently-bound :class:`Config`, or ``None`` when resolving ambiently."""
    return _BOUND.get()


def active_worktree() -> str:
    """The active worktree key — a bound config's wins; else the ``WORKTREE`` env var the
    recipes/box export ("" ⇒ the main checkout). Kept here (not just in ``stack``) so posture
    state + the registry can key on the same worktree the stack does."""
    bound = _BOUND.get()
    if bound is not None:
        return bound.worktree
    return os.environ.get("WORKTREE", "")


def worktree_offset(name: str) -> int:
    """A worktree's 1..89 host-port offset, 0 for the main checkout (``""``): ``stack``'s, so a
    worktree's PER-WORKTREE DAEMON PORTS (proxy listener, gcp minter) line up with its stack/app
    ports (ADR-0016 — the proxy port is per-worktree). Not memoized: the host's record can change
    under a long-lived supervisor or TUI (a worktree removed and added again, a pin taking its
    offset), and a stale answer would serve its proxy where its box no longer looks."""
    if not name:
        return 0
    from . import stack  # lazy: stack imports config at module load

    return stack._offset(name)


def worktree_suffix() -> str:
    """``""`` for the main checkout, else ``"@<worktree>"`` — the per-worktree DAEMON-NAME suffix so
    the one supervisor can reconcile N proxy/minter listeners without name clashes (main stays the
    bare ``egress-proxy``/``gcp-minter`` name + base port, byte-identical to the single-worktree
    world)."""
    wt = active_worktree()
    return f"@{wt}" if wt else ""


def _daemon_port_base(env_var: str, legacy: int, slot: int) -> int:
    """A host daemon family's base port: explicit env override → the project's allocated band
    (``ports.project_base``) + the family's slot. Per-PROJECT (not just per-worktree) because
    every project's supervisor binds its daemons on the one host — a shared base made two
    projects' supervisors reap each other's proxies forever (see ports.py). In-box there's no
    registry (it lives in the host's ``~/.foldyard``), so ``box_up`` PINS both env vars into the
    box at create; the legacy pre-band base is only the fallback for boxes created before that."""
    env = os.environ.get(env_var)
    if env:
        return int(env)
    if in_box():
        return legacy
    from . import ports  # lazy: keep the module import-light (config is imported everywhere)

    return ports.project_base(project()) + slot


def proxy_port_base() -> int:
    """The egress-proxy base port for THIS PROJECT (``FY_PROXY_PORT`` env wins, else the
    allocated band's proxy slot). Worktrees offset from here (:func:`proxy_port`); the VM wall
    and its ``environment.d`` proxy env use the base directly."""
    from . import ports

    return _daemon_port_base("FY_PROXY_PORT", 8088, ports.PROXY_SLOT)


def machine_ssh_port() -> int:
    """The Lima VM's pinned ssh forward: a port of this project's band, so it can't collide
    with another project's (see :mod:`foldyard.podman_desktop` for why it is pinned at all)."""
    from . import ports

    return ports.project_base(project()) + ports.SSH_SLOT


def gcp_minter_port_base() -> int:
    """The gcp-minter base port for THIS PROJECT (``GCP_MINTER_PORT`` env wins, else the
    allocated band's minter slot — a disjoint 90-port span, so no worktree's minter can land on
    another worktree's proxy port, which the old 9-apart 8079/8088 bases allowed)."""
    from . import ports

    return _daemon_port_base("GCP_MINTER_PORT", 8079, ports.MINTER_SLOT)


def proxy_port() -> int:
    """The egress-proxy listen port for the active worktree: :func:`proxy_port_base` +
    :func:`worktree_offset`. Per-worktree because a box can't be told apart by the proxy on a shared
    port — every box hits ``host.containers.internal`` — so per-branch posture REQUIRES per-worktree
    ports (ADR-0016). The box's ``FY_PROXY`` and the supervisor's listener both derive
    from this, so they always agree."""
    return proxy_port_base() + worktree_offset(active_worktree())


def gcp_minter_port() -> int:
    """The gcp SA-token minter listen port for the active worktree: :func:`gcp_minter_port_base` +
    :func:`worktree_offset`. Per-worktree so each worktree's metadata-emulator forwards to
    ITS OWN minter (gated by THAT worktree's gcp rung) — a ``gcp=off`` worktree simply has no minter
    on its port, so its emulator gets no token (zero secrets), with no leak from a sibling worktree
    that runs ``gcp=sa``."""
    return gcp_minter_port_base() + worktree_offset(active_worktree())


def resolve(worktree: str | None = None, repo: Path | None = None) -> Config:
    """Resolve a :class:`Config` for a checkout. With no args, snapshots the AMBIENT config
    (env/CWD-resolved repo root + parsed toml + active worktree) — i.e. ``current()`` when
    nothing is bound. Pass ``repo`` to read a SPECIFIC checkout's ``foldyard.toml`` (a worktree
    on another branch may declare different tables), and ``worktree`` to key its posture state."""
    if repo is not None:
        root = Path(repo).expanduser().resolve()
        return Config(repo_root=root, worktree=worktree or "", toml=_tree_toml(root))
    return Config(
        repo_root=_repo_root_ambient(),
        worktree=active_worktree() if worktree is None else worktree,
        toml=_toml_ambient(),
    )


def current() -> Config:
    """The active config: the bound one if inside a :func:`using` block, else a fresh ambient
    snapshot. The explicit handle the registry + per-worktree state thread instead of reading
    ambient process globals."""
    return _BOUND.get() or resolve()


@lru_cache(maxsize=1)
def _repo_root_ambient() -> Path:
    """The consumer repo root, resolved from the AMBIENT process env/CWD (memoized). The
    public :func:`repo_root` consults a bound :class:`Config` context first (so a long-lived
    ``fy host``/TUI can resolve a different checkout per worktree) and falls back here. On your
    computer, where its records place it (:func:`placement_here`) first: that checkout, whatever
    the nearest ``foldyard.toml`` or git says."""
    placed = placement_here()
    if placed is not None and placed.checkout is not None:
        return placed.checkout
    if placed is not None and placed.main is not None:
        # Refused under a recorded main: that main, never what a `foldyard.toml` or git there
        # (the box's to plant) would name.
        return placed.main
    env = os.environ.get("FOLDYARD_REPO")
    if env:
        return Path(env).expanduser().resolve()
    cur = Path.cwd().resolve()
    for d in (cur, *cur.parents):
        if (d / "foldyard.toml").is_file():
            return d
    return (_git_toplevel(cur) or cur).resolve()


def in_project() -> bool:
    """Is there a foldyard project to act on? A bound :class:`Config`, an explicit
    ``FOLDYARD_REPO``, or a ``foldyard.toml`` in CWD or above. NOT the git/CWD fallbacks
    :func:`repo_root` keeps for code that already knows it's in one: a project verb run anywhere
    else would act on a made-up project named after the directory, writing state for it. On your
    computer, anywhere its records place (:func:`placement_here`) too, ``foldyard.toml`` or not."""
    if _BOUND.get() is not None or os.environ.get("FOLDYARD_REPO"):
        return True
    placed = placement_here()
    if placed is not None and placed.kind != "refused":
        return True
    cur = Path.cwd().resolve()
    return any((d / "foldyard.toml").is_file() for d in (cur, *cur.parents))


def repo_root() -> Path:
    """The consumer repo root. ``FOLDYARD_REPO`` wins (the recipes set it to
    ``justfile_directory()``); otherwise walk up from CWD to the ``foldyard.toml``
    marker, else fall back to the git top-level, else CWD. A bound :class:`Config`
    context (``with config.using(cfg): …``) overrides the ambient resolution."""
    bound = _BOUND.get()
    return bound.repo_root if bound is not None else _repo_root_ambient()


def clear_caches() -> None:
    """Drop the memoized AMBIENT resolution (repo root + parsed toml) so the next lookup
    re-resolves from env/CWD. Call after changing ``FOLDYARD_*`` env or writing ``foldyard.toml``
    (the allowlist + tests). A bound :class:`Config` is unaffected — it carries its own snapshot."""
    _repo_root_ambient.cache_clear()
    _toml_ambient.cache_clear()
    _identity_ambient.cache_clear()
    # …and the records it was placed by, so the next lookup reads them afresh: nothing read under
    # one test's state dir (or your computer's, before a test isolated it) answers the next.
    _RECORDS.clear()
    _PINNED.set(None)
    # The two main-checkout resolvers (stack.main_repo, devmode's per-checkout one) are memoized
    # for the same reason and invalidated by the same events (a test relocating the repo, a
    # rewritten foldyard.toml). Lazy + doubly guarded: config must not import either at module
    # scope (both import config); a caller that never loaded one has nothing to clear; and tests
    # routinely monkeypatch main_repo to a plain lambda, which has no cache_clear — clearing a
    # cache must never be what breaks their teardown.
    for module, fn in (
        ("stack", "main_repo"),
        ("stack", "main_checkout_of"),
        ("devmode", "_main_checkout"),
    ):
        loaded = sys.modules.get(f"{__package__}.{module}")
        clear = getattr(getattr(loaded, fn, None), "cache_clear", None)
        if clear is not None:
            clear()


def _deep_merge(base: dict, over: dict) -> dict:
    """Recursively merge ``over`` INTO a copy of ``base`` (override wins). Nested tables merge
    key-by-key — so a local ``[claude].keyless`` lands BESIDE the committed
    ``[claude].system_prompt`` rather than replacing the whole table. Non-dict values (incl. arrays
    / arrays-of-tables) are replaced wholesale."""
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


# The one key that SUBTRACTS. A deep merge can only ever add — which leaves no way to say "not for
# me" about a block the shared file declares, and several tables are PRESENCE-gated (`[claude]`,
# `[codex]`, `[vscode]`, every `[plugins.<name>]`): merely blanking their keys still leaves the
# table there, so the feature stays on. A colleague who doesn't have a Codex subscription would
# still get the CLI installed on box-up, a credential prompt at `fy box up`, and a codex row in
# `fy mode` — posture noise for a mechanism they don't use. `disabled = true` removes the block
# from the resolved document entirely, as if it had never been written.
DISABLE_KEY = "disabled"


def _prune_disabled(doc: dict) -> dict:
    """Drop every table carrying ``disabled = true`` (recursively, incl. entries in an
    array-of-tables), and the marker key itself from the tables that stay.

    Applied AFTER the merge, which is what makes the override direction work both ways: a local
    ``[codex] disabled = true`` deletes the shared table, and a local ``disabled = false`` puts a
    shared-disabled block back. Only a real TOML boolean counts, so a project that legitimately
    carries some other ``disabled`` value (a string, a number) keeps it."""
    out: dict = {}
    for key, value in doc.items():
        if key == DISABLE_KEY and isinstance(value, bool):
            continue  # the marker never survives into the resolved config
        if isinstance(value, dict):
            if value.get(DISABLE_KEY) is True:
                continue
            out[key] = _prune_disabled(value)
        elif isinstance(value, list) and any(isinstance(e, dict) for e in value):
            out[key] = [
                _prune_disabled(e) if isinstance(e, dict) else e
                for e in value
                if not (isinstance(e, dict) and e.get(DISABLE_KEY) is True)
            ]
        else:
            out[key] = value
    return out


# Keys that were RENAMED, as (table, old key, new key). The old spelling keeps working: each file
# is rewritten to the new names as it is read, BEFORE the merge (so a local file on the old name
# still overrides a shared one on the new). An alias rather than a refusal or an ignore, because
# ignoring `[machine] wall = true` would switch the VM firewall off without a word, and the host's
# adopted snapshot keeps the spelling it was adopted with across an upgrade. When a file carries
# both spellings the new one wins. `renamed_keys` names every old spelling still in use, for the
# `config widenings` doctor row and `fy config widenings`. `inject`/`require` are arrays of
# tables: the rename applies to each entry.
RENAMED_KEYS: tuple[tuple[str, str, str], ...] = (
    ("machine", "wall", "firewall"),
    ("machine", "host_wall", "host_firewall"),
    ("proxy", "default_deny", "enforce"),
    ("inject", "axis", "switch"),
    ("require", "axis", "switch"),
)


def _renamed_entry(entry: dict, old: str, new: str) -> dict:
    if old not in entry:
        return entry
    out = {k: v for k, v in entry.items() if k != old}
    out.setdefault(new, entry[old])
    return out


def _apply_renames(doc: dict) -> dict:
    """``doc`` with every :data:`RENAMED_KEYS` old spelling moved to its new name."""
    out = dict(doc)
    for table, old, new in RENAMED_KEYS:
        value = out.get(table)
        if isinstance(value, dict):
            out[table] = _renamed_entry(value, old, new)
        elif isinstance(value, list):
            out[table] = [_renamed_entry(e, old, new) if isinstance(e, dict) else e for e in value]
    return out


def renamed_keys(shared: dict, local: dict) -> list[tuple[str, str, bool]]:
    """``(old spelling, new spelling, declared in the LOCAL file)`` for every renamed key a
    checkout's files still use — e.g. ``("[machine] firewall", "[machine] firewall", False)``."""
    found: list[tuple[str, str, bool]] = []
    for in_local, doc in ((False, shared), (True, local)):
        for table, old, new in RENAMED_KEYS:
            value = doc.get(table)
            entries = [value] if isinstance(value, dict) else value
            if not isinstance(entries, list):
                continue
            if any(isinstance(e, dict) and old in e for e in entries):
                label = f"[[{table}]]" if isinstance(value, list) else f"[{table}]"
                found.append((f"{label} {old}", f"{label} {new}", in_local))
    return found


def merge_config(shared: dict, local: dict) -> dict:
    """Resolve one checkout's ``(foldyard.toml, foldyard.local.toml)`` pair into the document the
    rest of foldyard reads: move renamed keys to their new names (:data:`RENAMED_KEYS`), deep-merge
    the local overlay over the shared file, then apply :func:`_prune_disabled`.

    THE place the two files become one — the box/ambient parse here, the host's adopted snapshot in
    ``configpin.merged_toml`` — so the box, the supervisor and `fy config widenings` can never
    disagree about what a checkout declares."""
    return _prune_disabled(_deep_merge(_apply_renames(shared), _apply_renames(local)))


def disabled_blocks(shared: dict, local: dict) -> list[tuple[str, bool]]:
    """``(dotted path, declared in the LOCAL file)`` for every block :func:`merge_config` removes.

    Subtraction is invisible in the resolved config by construction — the block simply isn't there —
    so the surfaces that report what a checkout declares (`fy config widenings`) ask for it here
    rather than trying to spot an absence."""
    found: list[tuple[str, bool]] = []

    def walk(merged: dict, over: dict, path: str) -> None:
        for key, value in merged.items():
            if not isinstance(value, dict):
                continue
            where = f"{path}.{key}" if path else key
            local_here = over.get(key) if isinstance(over, dict) else None
            if value.get(DISABLE_KEY) is True:
                found.append((where, isinstance(local_here, dict) and DISABLE_KEY in local_here))
                continue  # a disabled block's own sub-tables go with it — one line, not a tree
            walk(value, local_here if isinstance(local_here, dict) else {}, where)

    walk(_deep_merge(shared, local), local, "")
    return found


class TooDeep(tomllib.TOMLDecodeError):
    """A TOML document nested deeper than ``tomllib`` can read (:func:`loads_toml`)."""

    def __init__(self, *_args: object) -> None:
        # Not TOMLDecodeError's own init: its arguments changed in 3.14 (msg, doc, pos), and the
        # old free-form ones warn there. The message is all a reader shows. ``*_args`` because a
        # copy or an unpickle calls this with the message it was made with.
        ValueError.__init__(self, "nested too deep to read")


def loads_toml(text: str) -> dict:
    """``tomllib.loads``, with a document nested too deep refused as a ``TOMLDecodeError``
    (:class:`TooDeep`), the same for the same bytes wherever it's called from.

    tomllib recurses about two frames per level of nested array or inline table, so somewhere
    near 500 ``[`` it raises ``RecursionError``, which no reader catching ``TOMLDecodeError``
    expects. And where is the CALLER's stack plus the file's nesting: called directly, one file
    could pass at the launch gate (adopted) and fail in the supervisor or the TUI (read as
    empty, a ``foldyard.local.toml``'s narrowings with it). So it parses in a thread of its own,
    which always starts from the same depth. A pre-scan with a fixed cap would need a TOML
    string lexer, and any mistake in it would refuse a working config.

    Every TOML file the box can write goes through here (a checkout's config, an edit to it),
    except the editable checkout's ``pyproject.toml``: ``foldyard._editable_version`` parses it
    itself, keeping the package's root module from importing this one, and catches
    ``RecursionError`` there. All that verdict picks is which version string ``fy`` reports."""
    parsed: list[dict] = []
    failed: list[BaseException] = []

    def parse() -> None:
        try:
            parsed.append(tomllib.loads(text))
        except BaseException as e:  # handed to the caller's thread, re-raised there
            failed.append(e)

    worker = threading.Thread(target=parse, name="foldyard-toml", daemon=True)
    worker.start()
    worker.join()
    if failed:
        if isinstance(failed[0], RecursionError):
            raise TooDeep from None
        raise failed[0]
    return parsed[0]


def _read_toml(path: Path) -> dict:
    """Parse one TOML file; best-effort ``{}`` if it's absent or malformed, nested too deep
    included (:func:`loads_toml`): env / defaults carry. Anything but a regular file is refused
    like an unreadable one (``mountwrite.read_regular``): the box can make it a FIFO, and the
    supervisor reads it."""
    from . import mountwrite  # lazy: config is imported everywhere, and mountwrite is stdlib-only

    try:
        return loads_toml(mountwrite.read_regular(path, limit=mountwrite.TEXT_LIMIT).decode())
    except (OSError, ValueError):  # absent, refused or malformed → contribute nothing
        return {}


def _tree_toml(root: Path) -> dict:
    """The checkout's WORKING-TREE config: ``<root>/foldyard.toml``, then ``foldyard.local.toml``
    (gitignored, per-developer) deep-merged OVER it — so personal posture (each dev's
    ``[claude]``/``[codex]`` ``keyless``, a private ``[[inject]]``, …) stays OUT of the shared,
    committed file and never imposes a credential prompt/warning on colleagues who don't use it —
    minus what the merge ``disabled``s (:func:`merge_config`). Best-effort: a missing or malformed
    file contributes ``{}``; env vars still win downstream over both."""
    return merge_config(
        _read_toml(root / "foldyard.toml"), _read_toml(root / "foldyard.local.toml")
    )


def _host_toml(root: Path) -> dict | None:
    """What the HOST runs for the checkout at ``root``: its ADOPTED snapshot (:mod:`configpin`,
    keyed by the checkout's path), or ``None`` when nothing usable is adopted. Never the tree."""
    from . import configpin  # lazy: configpin imports config

    return configpin.adopted_toml(root)


@lru_cache(maxsize=1)
def _toml_ambient() -> dict:
    """The AMBIENT config (the env/CWD-resolved checkout, nothing bound). In the box, the working
    tree (:func:`_tree_toml`). On the host, the ADOPTED snapshot — ``{}`` when nothing is adopted —
    because the tree is on the mount and every ambient read here has a host consequence: which VM
    and how it is walled, where state and secrets live, what ``verify`` exempts. Resolving each
    such field through the pin one at a time is how several stayed live (ADR-0022: the channel,
    not the field); this is the channel. Nothing for a directory in a worktrees root your computer
    didn't register, or a place it refuses (:func:`placement_here`)."""
    root = _repo_root_ambient()
    if in_box():
        return _tree_toml(root)
    placed = placement_here()
    if placed is not None and placed.kind in ("stray", "refused"):
        return {}
    return _host_toml(root) or {}


def ambient_adopted() -> bool:
    """Is the ambient checkout's config one the operator adopted? Always True in the box (there is
    nothing to adopt there). False means the host is reading an empty config — fine for a report,
    never a basis to provision anything (:func:`foldyard.machine.ensure` refuses)."""
    if in_box():
        return True
    placed = placement_here()
    if placed is not None and placed.kind in ("stray", "refused"):
        return False  # read as nothing (_toml_ambient), whatever was once adopted there
    return _host_toml(_repo_root_ambient()) is not None


def unadopted_notice() -> str | None:
    """What to tell the operator when the host is reading NOTHING for a checkout that has a
    ``foldyard.toml`` — it was never adopted — or None. Without it every un-gated verb reports the
    empty config's consequences as the config's ("[project].compose is unset", a project named
    after the directory). Ambient only: a bound config is an adopted one by construction."""
    if _BOUND.get() is not None or ambient_adopted():
        return None
    placed = placement_here()
    if placed is not None and placed.kind in ("stray", "refused"):
        return None  # nothing there is ever adopted: what fy says there is the refusal, or nothing
    # exists(), not is_file(): one the box made a FIFO (or that can't be read) is still a config
    # nobody adopted, not "no config here".
    if not (_repo_root_ambient() / "foldyard.toml").exists():
        return None  # nothing to adopt: the empty config IS this checkout's config
    return (
        "! this checkout's foldyard.toml isn't adopted — your computer reads no config for it "
        "until you adopt it.\n  `fy up` shows it and asks (or read it, then `fy config adopt`)."
    )


# ── a worktree is always its main's project ─────────────────────────────────────────────
# What NAMES the project is a fact about main: these keys (and these only) come from main for
# every worktree, registered or not, adopted or not, whatever its own config says. Each worktree
# took its own before, so a fresh one (an EMPTY config on your computer until adopted) was named
# after its directory — its own project, `~/.foldyard/<project>/` state dir, port band and machine
# — and one adopted from a branch that declares another `[project].name` was another project.
# `worktrees_root` with them: without it, a project that moved its worktrees leaves the CLI's
# worktree inference reading the checkout as main. On your computer from main's ADOPTED snapshot;
# in a box, from what your computer baked into it.

_IDENTITY = {"project": ("name", "prefix"), "machine": ("name", "backend", "worktrees_root")}


def _identity_keys(toml: dict) -> dict:
    """The identity keys (:data:`_IDENTITY`) ``toml`` declares."""
    got: dict[str, dict] = {}
    for table, keys in _IDENTITY.items():
        source = toml.get(table)
        if isinstance(source, dict):
            if picked := {k: source[k] for k in keys if k in source}:
                got[table] = picked
    return got


# The identity your computer names the project by (:func:`worktree_identity`, from main's ADOPTED
# copy), baked into a box at create (``box._create_env``): the box reads it rather than derive it
# from main's working tree, which may hold an edit nobody adopted — so the box names a worktree's
# stack, and main's, as your computer does. A box from before it reads main's tree.
BAKED_IDENTITY_ENV = "FY_MAIN_IDENTITY"


def _baked_identity() -> dict | None:
    """In a box, the identity your computer baked into it (:data:`BAKED_IDENTITY_ENV`): only the
    identity keys, only strings, and a project name — else ``None``."""
    try:
        data = json.loads(os.environ.get(BAKED_IDENTITY_ENV) or "null")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    got: dict[str, dict] = {}
    for table, keys in _IDENTITY.items():
        source = data.get(table)
        if isinstance(source, dict):
            got[table] = {k: source[k] for k in keys if isinstance(source.get(k), str)}
    return got if got.get("project", {}).get("name") else None


def worktree_identity(main: Path) -> dict:
    """The identity every worktree of ``main`` is named by: main's own. Its keys from main's
    ADOPTED config on your computer (main's tree in a box, unless your computer baked one in), and
    main's directory name when it declares no ``[project].name`` (what main itself resolves to).
    Never empty, so a worktree's own config never names it (:func:`_identity_value`), and nothing
    comes from the worktree's directory: for one your computer has no record of, that name is the
    box's choice."""
    if in_box() and (baked := _baked_identity()) is not None:
        return baked
    main = Path(main)
    got = _identity_keys(_tree_toml(main) if in_box() else (_host_toml(main) or {}))
    project = got.setdefault("project", {})
    if not project.get("name"):  # an empty one too: project() would fall back to the directory's
        project["name"] = main.name.lower()
    return got


def ignored_identity(toml: dict, identity: dict) -> list[tuple[str, object]]:
    """``("[table].key", value)`` for each identity key a worktree's own ``toml`` declares that its
    ``identity`` (its main's, :func:`worktree_identity`) doesn't: config that is not read, which
    the adoption review and the ``adopted config`` doctor row say. ``[]`` for main (no identity).
    The values are the checkout's, so box-written: print them through ``term.printable``."""
    if not identity:
        return []
    out: list[tuple[str, object]] = []
    for table, keys in _IDENTITY.items():
        own = toml.get(table)
        if not isinstance(own, dict):
            continue
        for key in keys:
            value = own.get(key)
            if value and value != identity.get(table, {}).get(key):
                out.append((f"[{table}].{key}", value))
    return out


# ── which project a directory is in: your computer's records ────────────────────────────
# One rule: your computer's records decide which project, and which checkout of it, a directory
# belongs to. The records are host state the box can't write: the main checkouts you adopted a
# config for (configpin), each one's registered worktrees (worktree_registry, written only by
# `fy worktree add`), and each one's worktrees root by its ADOPTED config, where that root is a
# directory for its worktrees alone. Anything the box can write — a `.git` file or directory, a
# repository nested in a checkout, a `foldyard.toml`, a link, a directory — may only make fy
# REFUSE, never steer it. Git isn't asked: its answer comes from a `.git` the box writes.
#
# Each record is matched by what the directory IS (device and inode, re-read on every lookup), so
# a path spelled in another case on a case-insensitive disk still matches, and a link the box puts
# where a record was never does. Walking up from where fy runs, the nearest record wins (a
# worktree or a root inside main's checkout).
#
# No fy project lies inside another's checkout (main or a registered worktree) or worktrees root:
# the outer box can write the inner project's files, and the inner box writes what the outer one
# reads, so the two walls would be bridged. Adopting one is refused (:func:`nesting_conflict`), and
# one adopted before that rule is skipped, said, and refused where it is. A project in a
# subdirectory of a repository that is no fy project (`mono/svc`) is fine.


class Placed(NamedTuple):
    """Where your computer's records place a directory (:func:`placement`). ``kind``:

    - ``"main"``: in an adopted main checkout (``checkout`` is ``main``),
    - ``"worktree"``: in ``main``'s registered worktree ``name`` at ``checkout``,
    - ``"stray"``: in directory ``name`` of main's worktrees root, which isn't registered — named
      for main, and nothing of its own is read,
    - ``"refused"``: fy won't act here, and ``why`` says so and what to do. ``within``: it is a
      worktree made outside fy inside
      the recorded main checkout ``within`` — whose box sees it at the same path, so a git hook's
      `fy box exec` there runs in that box (the CLI's callback).

    ``main`` is only ever from the records: what a ``.git`` there names is the box's to write, so it
    is at most a path a refusal suggests."""

    kind: str
    main: Path | None
    checkout: Path | None
    name: str = ""
    why: str = ""
    within: Path | None = None


class _Record(NamedTuple):
    kind: (
        str  # "main" | "worktree" | "root" | "nested" (a project adopted inside another's, skipped)
    )
    main: Path
    path: Path  # a root's: its real path, or as declared when inside main
    name: str = ""
    ident: tuple | None = None  # what ``path`` was when read, if it was its real path then
    held: frozenset = frozenset()  # a root: what main and its parents are (it must be none)
    below: tuple = ()  # a root inside main: its parts below main, which the box can write


def _ident(path: Path | str) -> tuple[int, int] | None:
    """What ``path`` is — its device and inode, a link's own (``lstat``)."""
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return None
    return st.st_dev, st.st_ino


def _stat_ident(path: Path | str) -> tuple[int, int] | None:
    """:func:`_ident`, through a link at ``path``."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return st.st_dev, st.st_ino


def _walked_ident(top: Path, parts: tuple) -> tuple[int, int] | None:
    """What ``top``/``parts`` is, reached one directory at a time and through no link
    (``O_NOFOLLOW``): the parts are the box's to write, and a check for a link and then a lookup
    that follows one is beaten by a swap between the two."""
    step = os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except (OSError, ValueError):
        return None
    try:
        for part in parts:
            nxt = os.open(part, step, dir_fd=fd)
            os.close(fd)
            fd = nxt
        st = os.fstat(fd)
        return st.st_dev, st.st_ino
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


def _stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _declared_root(main: Path, declared: object) -> Path:
    """``main``'s worktrees root as its adopted config declares it (``declared``), as a path (no
    link followed), as :func:`worktrees_root` places it — but never from
    ``FOLDYARD_WORKTREES_ROOT``: that is one invocation's word about one project. Raises on a value
    that names no path (``~nosuchuser``)."""
    if not declared:
        return Path(f"{main}-worktrees")
    path = Path(str(declared)).expanduser()
    return Path(os.path.normpath(path if path.is_absolute() else main / path))


def _lineage(path: str) -> list[str]:
    """``path`` and each directory above it, as strings (cheaper than ``Path.parents`` for the
    hundreds a cold read walks)."""
    out = [path]
    while (up := os.path.dirname(out[-1])) != out[-1]:
        out.append(up)
    return out


def _root_record(main: Path, root: Path, ident_of) -> _Record:
    held = frozenset(i for p in _lineage(str(main)) if (i := ident_of(p)) is not None)
    below: tuple = ()
    if str(root).startswith(os.path.join(str(main), "")):
        below = tuple(str(root)[len(str(main)) + 1 :].split(os.sep))
    elif (main_ident := ident_of(str(main))) is not None:  # spelled another way (case): by identity
        for parent in _lineage(str(root))[1:]:
            if ident_of(parent) == main_ident:
                below = root.relative_to(parent).parts
                break
    return _Record("root", main, root, ident=_ident(root), held=held, below=below)


def _live_ident(record: _Record) -> tuple[tuple[int, int] | None, bool]:
    """``(what the record's path is now, whether that is through a link)``. A path that is no
    longer what it was when read counts only while it is still its real path: a link swapped in for
    a directory above it would make it another project's directory of the same name."""
    ident = _ident(record.path)
    if ident == record.ident or os.path.realpath(record.path) == str(record.path):
        return ident, False
    return None, True


def _root_ident(record: _Record) -> tuple[int, int] | None:
    """What a root record claims now: ``None`` while it is no directory for worktrees alone —
    main, one holding main (`worktrees_root = ".."` claims only what the registry lists), or one
    reached through a link (inside main, walked one directory at a time: it would claim whatever
    the link points at)."""
    if record.below:
        ident = _walked_ident(record.main, record.below)
    else:
        ident = _live_ident(record)[0]
    return None if ident in record.held else ident


def _linked_admin(checkout: Path) -> Path | None:
    """The admin dir ``checkout``'s ``.git`` file names when it is a linked worktree's
    (``<git dir>/worktrees/<id>``, the name in any case), or ``None``. The box's to write: only
    ever a reason to refuse, or a path to suggest (:func:`_suggested_main`)."""
    gitdir = _gitdir_of(checkout)
    if gitdir is None or gitdir.parent.name.casefold() != "worktrees":
        return None
    # A whole git dir of its own that happens to sit in a `worktrees` directory
    # (`--separate-git-dir`) is no worktree's: it has objects, and no `commondir` naming another.
    whole = os.path.isdir(gitdir / "objects") and not os.path.lexists(gitdir / "commondir")
    return None if whole else gitdir


def _suggested_main(admin: Path) -> Path | None:
    """The main checkout a linked worktree's admin dir suggests (its git dir's parent, for a git
    dir that is a `.git`): a path for a refusal to name, never one fy acts on."""
    common = admin.parent.parent
    return common.parent if common.name.casefold() == ".git" else None


def _git_dir(main: Path) -> Path:
    """Main's git dir: its ``.git`` directory, or the one its ``.git`` file names
    (``--separate-git-dir``, a main that is a submodule). Box-writable, so only compared by
    identity, to tell whether a ``.git`` below points into it."""
    return _gitdir_of(main) or main / ".git"


def _is_worktree_of(checkout: Path, main: Path) -> bool:
    """``checkout``'s ``.git`` names an admin dir in main's git dir's ``worktrees``."""
    admin = _gitdir_of(checkout)
    wts = _stat_ident(_git_dir(main) / "worktrees")
    return admin is not None and wts is not None and _stat_ident(admin.parent) == wts


NESTED = (
    "fy doesn't support a project inside another one's checkout, since that one's box can write "
    "this one's files and this one's box what that one reads"
)


class _Claim(NamedTuple):
    """Where a record lies, for :func:`_judged`: by what its real path IS (device and inode) and
    what each existing directory above it is — never by how a path is spelled (case, Unicode
    normalisation), which a disk may ignore."""

    main: Path
    kind: str  # "main" | "worktree" | "root"
    path: Path
    ident: tuple | None  # what it is, if it exists
    up: tuple  # what each existing directory above it is, nearest first
    name: str = ""


def _claim(
    main: Path, kind: str, path: Path, ident_of, name: str = "", real_of=os.path.realpath
) -> _Claim:
    """``path``'s claim, by its real path (a link on the way is followed: callers that mustn't
    follow one check :func:`_linked` first). A directory that isn't there yet (a root before its
    first worktree) has no identity: it goes by its real path, folded as macOS's disks compare
    names (case, Unicode normalisation), which can only match another that isn't there either."""
    real = real_of(path)

    def what(p: str) -> tuple:
        ident = ident_of(p)
        if ident is not None:
            return ident
        folded = unicodedata.normalize("NFD", p).casefold() if sys.platform == "darwin" else p
        return ("path", folded)

    return _Claim(main, kind, path, what(real), tuple(what(p) for p in _lineage(real)[1:]), name)


def _linked(path: Path) -> bool:
    """Is ``path`` reached through a link (its real path isn't it)?"""
    return os.path.realpath(path) != os.path.normpath(path)


class _Overlaps:
    """Each claim by what it is and by each directory above it, to tell for another claim whether
    it is at, inside or around one."""

    def __init__(self, claims: Iterable[_Claim]):
        self.at: dict[tuple, list[_Claim]] = {}
        self.under: dict[tuple, list[_Claim]] = {}
        for claim in claims:
            if claim.ident is not None:
                self.at.setdefault(claim.ident, []).append(claim)
            for ident in claim.up:
                self.under.setdefault(ident, []).append(claim)

    def of(self, claim: _Claim, kinds: tuple[str, ...] = ("main", "worktree", "root")):
        """``(other, how)`` for each claim of another project's that ``claim`` is ``"at"``,
        ``"inside"`` (nearest first) or ``"around"``."""
        if claim.ident is not None:
            for other in self.at.get(claim.ident, ()):
                if other.main != claim.main and other.kind in kinds:
                    yield other, "at"
        for ident in claim.up:
            for other in self.at.get(ident, ()):
                if other.main != claim.main and other.kind in kinds:
                    yield other, "inside"
        if claim.ident is not None:
            for other in self.under.get(claim.ident, ()):
                if other.main != claim.main and other.kind in kinds:
                    yield other, "around"


def _root_spares(other: _Claim, how: str) -> bool:
    """A root inside another project's root isn't the one that bridges them: the outer one mounts
    the inner one's worktrees, never the other way round. So the outer one loses, and the inner one
    — perhaps a sibling's own `<main>-worktrees` under a root that holds them all — stands."""
    return other.kind == "root" and how == "inside"


def _inert(root: _Claim, main: _Claim) -> bool:
    """A root at or holding its own main (`worktrees_root = ".."`): it claims nothing, and isn't
    a claim on anyone else's directory either."""
    return root.ident is not None and (root.ident == main.ident or root.ident in main.up)


def _what(claim: _Claim) -> str:
    from .term import printable  # lazy: config is imported everywhere

    main = printable(str(claim.main))
    if claim.kind == "main":
        return f"{main}'s checkout"
    if claim.kind == "worktree":
        return f"{main}'s registered worktree '{printable(claim.name)}'"
    return f"{main}'s worktrees root"


def _judged(projects: dict[Path, list[_Claim]]) -> tuple[dict, dict, set, list]:
    """Which records stand, by where they lie (:data:`NESTED`): ``(stale, nested, dropped,
    problems)``. In order:

    - a main adopted before a worktree was always main's that is another main's REGISTERED worktree
      is that worktree (``stale``: its main → that claim);
    - a root claims nothing wherever it overlaps another project's main, registered worktree or
      root — at, inside or around it, but for inside another's root (:func:`_root_spares`)
      (``dropped``; and :func:`mount_conflict` refuses to mount it);
    - a main at or inside another project's checkout or registered worktree is skipped (``nested``:
      that one's mount holds it anyway);
    - a registered worktree at or inside another project's checkout or worktree claims nothing.

    A root at or holding its own main (`..`) is inert throughout. ``problems`` are ``(the mains
    they concern, text)``."""
    from .term import printable  # lazy: config is imported everywhere

    def shown(path: Path) -> str:
        return printable(str(path))

    problems: list[tuple[frozenset, str]] = []
    dropped: set[_Claim] = set()

    def drop(claim: _Claim, how: str, by: _Claim) -> None:
        dropped.add(claim)
        what = "worktrees root" if claim.kind == "root" else "registered worktree"
        problems.append(
            (
                frozenset({claim.main, by.main}),
                f"{shown(claim.main)}'s {what} {shown(claim.path)} is {how} {shown(by.path)}, "
                f"{_what(by)}: {NESTED}, so it claims nothing",
            )
        )

    live = {
        main: [c for c in claims if not (c.kind == "root" and _inert(c, claims[0]))]
        for main, claims in projects.items()
    }
    everyone = _Overlaps(c for claims in live.values() for c in claims)
    stale: dict[Path, _Claim] = {}
    for main, claims in live.items():
        for other, how in everyone.of(claims[0], ("worktree",)):
            if how == "at":
                stale[main] = other
                problems.append(
                    (
                        frozenset({main, other.main}),
                        f"{shown(main)} was adopted as a project of its own, but it is "
                        f"{_what(other)}: fy acts on it as that worktree, and doesn't read the "
                        "old adoption",
                    )
                )
                break
    alive = {m: c for m, c in live.items() if m not in stale}
    overlaps = _Overlaps(c for claims in alive.values() for c in claims)
    for claims in alive.values():
        for root in (c for c in claims if c.kind == "root"):
            for other, how in overlaps.of(root):
                if _root_spares(other, how):
                    continue
                drop(root, how, other)
                break
    nested: dict[Path, _Claim] = {}
    for main, claims in alive.items():
        for outer, how in overlaps.of(claims[0], ("main", "worktree")):
            if how == "around" or (how == "at" and outer.kind == "main"):
                continue  # one inside this checkout is that one's; at it, the same adopted twice
            nested[main] = outer
            problems.append(
                (
                    frozenset({main, outer.main}),
                    f"{shown(main)} is adopted as a project of its own {how} {shown(outer.path)}, "
                    f"{_what(outer)}: {NESTED}, so it acts on neither there. Move it out, or make "
                    f"it part of {shown(outer.main)}'s project",
                )
            )
            break
    survivors = _Overlaps(c for m, claims in alive.items() if m not in nested for c in claims)
    for main, claims in alive.items():
        if main in nested:
            continue
        for wt in (c for c in claims if c.kind == "worktree"):
            for other, how in survivors.of(wt, ("main", "worktree")):
                if how == "around" or (how == "at" and other.kind == "worktree"):
                    continue  # (two registries at one directory: refused where it is)
                drop(wt, how, other)
                break
    return stale, nested, dropped, problems


_RECORDS: list = []  # [(signature, records, problems, claims, linked)]: once per change of files


def _records() -> tuple[tuple[_Record, ...], tuple[tuple[frozenset, str], ...]]:
    """Every record that stands (see above), and what was wrong with each one that doesn't, as
    ``(the mains it concerns, text)``. Read again when the adoption markers or the registry
    directory change (by their stat), or a record that was reached through a link no longer is.
    Which stand is decided here, by what the records' real paths are (:func:`_judged`); one reached
    through a link when read neither stands nor counts against another. A record that can't be read
    is skipped and said (the ``worktrees`` doctor row): one project's bad value never stops fy in
    another."""
    return _read_records()[:2]


def _read_records() -> tuple:
    from . import configpin, worktree_registry  # lazy: both stdlib-only; configpin imports config
    from .term import printable  # lazy: config is imported everywhere

    pins, registry = configpin._pin_root(), worktree_registry._root()
    try:
        entries = sorted(os.listdir(pins))
    except OSError:
        entries = []
    signature = (
        str(pins),
        _stamp(pins),
        _stamp(registry),
        tuple((e, _stamp(pins / e / configpin.ADOPTED_MARKER)) for e in entries),
    )
    cached = _RECORDS[0] if _RECORDS else None  # read once: clear_caches may empty it meanwhile
    if cached is not None and cached[0] == signature and all(_linked(p) for p in cached[4]):
        return cached[1:4]
    seen: dict[str, tuple[int, int] | None] = {}  # mains share their parents: stat each once

    def ident_of(path: Path | str) -> tuple[int, int] | None:
        if (key := str(path)) not in seen:
            seen[key] = _stat_ident(key)
        return seen[key]

    links: dict[str, bool] = {}

    def through_a_link(path: Path) -> bool:  # :func:`_linked`, each shared prefix lstat'ed once
        for prefix in reversed(_lineage(os.path.normpath(path))):
            if prefix not in links:
                links[prefix] = os.path.islink(prefix)
            if links[prefix]:
                return True
        return False

    def real_of(path: Path) -> str:  # for a path with no link on the way, its real path
        return os.path.normpath(path)

    problems: list[tuple[frozenset, str]] = []
    linked: list[Path] = []
    built: dict[Path, list[_Record]] = {}
    projects: dict[Path, list[_Claim]] = {}
    for main, declared in configpin.adopted_worktrees_roots().items():
        if through_a_link(main):
            linked.append(main)
            problems.append((frozenset({main}), _through_a_link("main", main, main)))
            continue
        own = built[main] = [_Record("main", main, main, ident=_ident(main))]
        claims = projects[main] = [_claim(main, "main", main, ident_of, real_of=real_of)]
        for name, path in worktree_registry.recorded(main).items():
            if through_a_link(path):
                linked.append(path)
                problems.append((frozenset({main}), _through_a_link("worktree", main, path)))
                continue
            own.append(_Record("worktree", main, path, name, ident=_ident(path)))
            claims.append(_claim(main, "worktree", path, ident_of, name, real_of))
        try:
            root = _declared_root(main, declared)
        except (RuntimeError, ValueError, OSError) as e:  # `~nosuchuser`, a NUL in the path
            problems.append(
                (
                    frozenset({main}),
                    f"{printable(str(main))}'s [machine].worktrees_root "
                    f"{printable(repr(declared))} names no directory ({printable(str(e))}), so "
                    "it claims none",
                )
            )
            continue
        if through_a_link(root):
            linked.append(root)
            problems.append((frozenset({main}), _through_a_link("worktrees root", main, root)))
            continue
        own.append(_root_record(main, root, ident_of))
        claims.append(_claim(main, "root", root, ident_of, real_of=real_of))
    stale, nested, dropped, judged = _judged(projects)
    problems += judged
    gone = {(c.main, c.kind, c.path) for c in dropped}
    records = tuple(
        r
        for main, own in built.items()
        if main not in stale and main not in nested
        for r in own
        if (r.main, r.kind, r.path) not in gone
    ) + tuple(
        _Record("nested", outer.main, main, ident=_ident(main)) for main, outer in nested.items()
    )
    claims = tuple(
        c
        for main, own in projects.items()
        if main not in stale and main not in nested
        for c in own
        if not (c.kind == "root" and _inert(c, own[0]))
    )
    _RECORDS[:] = [(signature, records, tuple(problems), claims, tuple(linked))]
    return records, tuple(problems), claims


def recorded_mains() -> list[Path]:
    """The main checkouts your computer's records stand by (on your computer): every adopted one
    but one that is another's worktree or lies inside another project's (:func:`_judged`)."""
    return [] if in_box() else sorted(r.main for r in _records()[0] if r.kind == "main")


def _against_others(main: Path, mine: list[_Claim], *, mounting: bool = False) -> str | None:
    """Why ``mine`` (a would-be project's, or a would-be worktree's, claims) can't stand beside the
    other projects' (:data:`NESTED`), or ``None``. An adoption may make no overlap at all;
    ``mounting`` a root inside another's is let be (:func:`_root_spares`)."""
    from .term import printable  # lazy: config is imported everywhere

    def shown(path: Path) -> str:
        return printable(str(path))

    others = _Overlaps(c for c in _read_records()[2] if _stat_ident(c.main) != _stat_ident(main))
    for claim in mine:
        for other, how in others.of(claim):
            if claim.kind == "main" and how == "at" and other.kind == "main":
                continue  # the same checkout
            if mounting and _root_spares(other, how):
                continue
            what = {"main": "", "root": "the worktrees root ", "worktree": "the worktree "}
            if how == "around":
                return (
                    f"{what[claim.kind]}{shown(claim.path)} holds {shown(other.path)}, "
                    f"{_what(other)}: {NESTED}. Move one of them out"
                )
            return (
                f"{what[claim.kind]}{shown(claim.path)} is {how} {shown(other.path)}, "
                f"{_what(other)}: {NESTED}. Move it out to make it a project of its own, or make "
                f"it part of {shown(other.main)}'s project"
            )
    return None


def nesting_conflict(path: Path, worktrees_root: object = None) -> str | None:
    """Why the directory ``path`` can't be adopted as a project of its own (``configpin.adopt``,
    `fy init`), with ``worktrees_root`` as the tree to adopt declares it: it or its root (where it
    really is: a link on the way is followed) would lie at, inside or around another project's
    checkout, registered worktree or root (:data:`NESTED`). ``None`` when it can, and always in a
    box. Re-adopting a main that stands is no new nesting."""
    if in_box():
        return None
    main = Path(os.path.realpath(path))
    mine = [_claim(main, "main", main, _stat_ident)]
    try:
        root = _declared_root(main, worktrees_root)
    except (RuntimeError, ValueError, OSError):
        root = None
    if root is not None:
        claim = _claim(main, "root", root, _stat_ident)
        if not _inert(claim, mine[0]):
            mine.append(claim)
    return _against_others(main, mine)


def mount_conflict(main: Path, root: Path) -> str | None:
    """Why ``main``'s worktrees root ``root`` (as it is mounted: a link on the way is followed)
    mustn't be mounted: it lies at, inside or around another project's checkout, registered
    worktree or root, so that project's files would be in this one's VM (:data:`NESTED`). ``None``
    when it may, and always in a box. A root at or holding its own main (`..`) is let be."""
    if in_box():
        return None
    from .term import printable  # lazy: config is imported everywhere

    main = Path(os.path.realpath(main))
    claim = _claim(main, "root", Path(root), _stat_ident)
    if _inert(claim, _claim(main, "main", main, _stat_ident)):
        return None
    why = _against_others(main, [claim], mounting=True)
    if why is None:
        return None
    return (
        f"{why} — not mounted. Set [machine].worktrees_root to a directory of its own (then "
        f"`fy config adopt` in {printable(str(main))}); a VM made before keeps its mount until "
        "`fy machine recreate`"
    )


def refuse_mount_conflict(main: Path, root: Path) -> None:
    """:func:`mount_conflict`, said and exited on: every place that mounts the root or hands it to
    what does (``machine.ensure``/``recreate``, the stack's env that the box mounts from)."""
    if why := mount_conflict(main, root):
        print(f"✗ {why}", file=sys.stderr)
        raise SystemExit(1)


def claimed_elsewhere(path: Path, main: Path) -> str | None:
    """Why a new worktree of ``main`` can't be at ``path`` (`fy worktree add`): its root, inside
    main, is reached through a link there (the box's to swap); or where it really is lies at,
    inside or around another project's checkout, registered worktree or root (:data:`NESTED`)."""
    if in_box():
        return None
    from .term import printable  # lazy: config is imported everywhere

    main = Path(os.path.realpath(main))
    parent = Path(os.path.normpath(path)).parent
    if str(parent).startswith(os.path.join(str(main), "")):
        below = tuple(str(parent)[len(str(main)) + 1 :].split(os.sep))
        if _walked_ident(main, below) is None and os.path.lexists(parent):
            return (
                f"the worktrees root {printable(str(parent))} is inside {printable(str(main))} "
                "but reached through a link there, which fy doesn't follow"
            )
    return _against_others(main, [_claim(main, "worktree", Path(path), _stat_ident)])


def _nested_at(where: Path, records: tuple[_Record, ...]) -> _Record | None:
    """The project adopted inside another's before that was refused, at ``where``, if any — while
    its path is still its real one (a link swapped in above it would make it another directory)."""
    ident = _ident(where)
    for r in records:
        if r.kind == "nested" and ident is not None and _live_ident(r)[0] == ident:
            return r
    return None


def _through_a_link(kind: str, main: Path, path: Path) -> str:
    from .term import printable  # lazy: config is imported everywhere

    what = "the main checkout" if kind == "main" else f"a {kind} of {printable(str(main))}"
    return (
        f"{printable(str(path))} ({what}) is reached through a link now "
        f"({printable(os.path.realpath(path))}), so it claims nothing until that's undone "
        "(declare its real path)"
    )


def record_problems(main: Path | None = None) -> tuple[str, ...]:
    """What was wrong with each record :func:`placement` skipped (on your computer), or only those
    that concern ``main``'s project: what one project's box did is said in its own doctor alone."""
    if in_box():
        return ()
    records, problems = _records()
    found = problems + tuple(_index(records)[1])
    if main is None:
        return tuple(text for _, text in found)
    ident = _stat_ident(main)
    return tuple(
        text
        for mains, text in found
        if any(m == main or (ident is not None and _stat_ident(m) == ident) for m in mains)
    )


def _index(
    records: tuple[_Record, ...],
) -> tuple[dict[tuple[int, int], list[_Record]], list[tuple[frozenset, str]]]:
    """Each record by what its directory is NOW (:func:`_live_ident`, :func:`_root_ident`), and
    each one a link on the way kept out."""
    index: dict[tuple[int, int], list[_Record]] = {}
    problems: list[tuple[frozenset, str]] = []
    for record in records:
        if record.kind == "nested":
            continue
        if record.kind == "root":
            ident = _root_ident(record)
            linked = ident is None and os.path.lexists(record.path) and _linked(record.path)
            what = "worktrees root"
        else:
            ident, linked = _live_ident(record)
            what = record.kind
        if linked:
            problems.append(
                (frozenset({record.main}), _through_a_link(what, record.main, record.path))
            )
        if ident is not None:
            index.setdefault(ident, []).append(record)
    return index, problems


def _gitdir_of(checkout: Path) -> Path | None:
    """The git dir ``checkout``'s ``.git`` FILE names (a linked worktree's, a submodule's), or
    ``None``: no such file, or not that shape. A regular file only, never through a link, read
    without blocking (``mountwrite.read_regular``): the box writes it."""
    import stat

    from . import mountwrite  # lazy, and stdlib-only

    try:
        if not stat.S_ISREG(os.lstat(checkout / ".git").st_mode):
            return None  # a repository's own `.git` directory: no open needed to say so
        text = mountwrite.read_regular(checkout / ".git", limit=4096, follow=False).decode()
    except (OSError, ValueError):
        return None
    if not text.startswith("gitdir:"):
        return None
    return Path(os.path.normpath(checkout / text.removeprefix("gitdir:").strip()))


def _submodule(where: Path, main: Path) -> bool:
    """``where``'s ``.git`` is a FILE naming a git dir under ``modules/`` in main's git dir (main's,
    or a linked worktree's admin dir there): a submodule, whose files are the checkout's own. Read
    as part of the checkout it names no project; refused, fy would refuse in every submodule."""
    gitdir = _gitdir_of(where)
    common = _stat_ident(_git_dir(main))
    if gitdir is None or common is None:
        return False
    for parent in gitdir.parents:
        if _stat_ident(parent) == common:
            return "modules" in gitdir.parts[len(parent.parts) :]
    return False


def _refused(why: str, main: Path | None = None, checkout: Path | None = None, **kw) -> Placed:
    return Placed("refused", main, checkout, why=why, **kw)


def _made_outside_fy(
    top: Path, suggest: Path | None, main: Path | None = None, within: Path | None = None
) -> Placed:
    """The refusal for a worktree made outside fy at ``top``, suggesting ``suggest`` (a record's
    main, or the one its ``.git`` names); ``main`` and ``within`` only from the records."""
    from .term import printable  # lazy: config is imported everywhere

    run = f" Run fy from your main checkout: {printable(str(suggest))}" if suggest else ""
    return _refused(
        f"✗ {printable(str(top))} is a worktree made outside fy (plain `git worktree add`, or "
        f"Claude Code's own), which fy doesn't act in.{run}",
        main,
        within=within,
    )


def _placed_at(
    chain: list[Path], at: int, records: list[_Record], every: tuple[_Record, ...]
) -> Placed:
    """What the records found at ``chain[at]`` (``chain`` runs up from where fy runs) make of it;
    ``every`` is all of them, read once for the lookup."""
    from .term import printable  # lazy: config is imported everywhere

    def shown(path: Path) -> str:
        return printable(str(path))

    here = chain[at]
    # A main or a registered worktree is recorded for what it is; a root claims whatever is in it.
    # Another project's root declared on this very checkout claims none of it: one project's
    # adopted config must never stop fy in another.
    records = [r for r in records if r.kind != "root"] or records
    mains = {_stat_ident(r.main) or r.main for r in records}
    if len(mains) > 1:
        names = ", ".join(sorted({shown(r.main) for r in records}))
        claimed = chain[at - 1] if at and all(r.kind == "root" for r in records) else here
        return _refused(
            f"✗ fy can't tell which project {shown(claimed)} belongs to: the records of more than "
            f"one claim it ({names}). Run fy from its main checkout, and register it there "
            "(`fy worktree add <name>`)."
        )
    record = min(records, key=lambda r: ("main", "worktree", "root").index(r.kind))
    main = record.main
    if record.kind == "root":
        if at == 0:
            return _refused(
                f"✗ {shown(here)} is {shown(main)}'s worktrees root, not a checkout: fy acts in "
                f"{shown(main)} and its worktrees. Run fy from one of those.",
                main,
            )
        checkout, name, below = chain[at - 1], chain[at - 1].name, chain[: at - 1]
        # Named for main and reading nothing, a stray still goes by its directory's name
        # (`WORKTREE`), which must never be a registered worktree's elsewhere: that one's config
        # would be read for it.
        registered = next(
            (
                r.path
                for r in every
                # By name as a disk takes it: `FEAT` and `feat` are one directory on macOS.
                if r.kind == "worktree" and r.main == main and r.name.casefold() == name.casefold()
            ),
            None,
        )
        if registered is not None:
            return _refused(
                f"✗ {shown(checkout)} is in {shown(main)}'s worktrees root, but "
                f"'{printable(name)}' is the worktree registered at {shown(registered)}, so fy "
                "won't act on this one as either. Move it out of the root, or remove it.",
                main,
            )
    else:
        # The record's own path, not the walked one: the adoption is keyed by it (a path spelled
        # in another case on a case-insensitive disk reads nothing adopted).
        checkout, name, below = record.path, record.name, chain[:at]
    # Between where fy runs and the record, what the box wrote can only refuse: a linked worktree
    # made outside fy, or a repository or project of its own inside the checkout (:data:`NESTED`).
    for where in chain[:at]:  # a stray's own directory too: one adopted in a root before
        if (inner := _nested_at(where, every)) is not None:
            what = "worktrees root" if record.kind == "root" else "project's checkout"
            return _refused(
                f"✗ {shown(inner.path)} is adopted as a project of its own inside "
                f"{shown(record.path)}, {shown(main)}'s {what}: {NESTED}, so it acts on neither "
                f"there. Move it out, or make it part of {shown(main)}'s project.",
                main,
            )
    for where in below:
        if _linked_admin(where) is not None:
            return _made_outside_fy(
                where, main, main, within=main if record.kind == "main" else None
            )
    for where in below:
        found = [m for m in (".git", "foldyard.toml") if os.path.lexists(where / m)]
        if found == [".git"] and _submodule(where, main):
            continue
        if found:
            return _refused(
                f"✗ {shown(where)} is inside {shown(checkout)}, a checkout of {shown(main)}'s "
                f"project, but holds a {found[0]} of its own: {NESTED}. Move it out to make it a "
                f"project of its own, or run fy from {shown(checkout)}.",
                main,
            )
    if record.kind == "main" and (admin := _linked_admin(checkout)) is not None:
        return _made_outside_fy_or_bare(checkout, admin)  # adopted as a project before
    if record.kind == "worktree" and not _is_worktree_of(checkout, main):
        return _refused(
            f"✗ {shown(checkout)} is a worktree of {shown(main)} by your computer's records, "
            "but its .git doesn't say so (missing, emptied or pointing elsewhere), so fy "
            f"won't act in it. `git worktree repair {shown(checkout)}` run in {shown(main)} "
            "mends it.",
            main,
        )
    kind = "stray" if record.kind == "root" else record.kind
    return Placed(kind, main, checkout, name)


def _walk(chain: list[Path], index: dict, every: tuple[_Record, ...]) -> Placed | None:
    for at, here in enumerate(chain):
        if (records := index.get(_ident(here))) is not None:
            return _placed_at(chain, at, records, every)
    return None


def _unrecorded(chain: list[Path]) -> Placed | None:
    """No record holds it: a new project, adoptable as ever — unless it is a worktree made outside
    fy (plain `git worktree add`), which is never a project of its own."""
    from . import worktree_registry  # lazy, and stdlib-only

    top = next((d for d in chain if os.path.lexists(d / ".git")), None)
    admin = _linked_admin(top) if top is not None else None
    if top is None or admin is None:
        return None
    main = _suggested_main(admin)
    if main is not None and any(
        _ident(p) == _ident(top) for p in worktree_registry.recorded(main).values()
    ):
        from .term import printable  # lazy: config is imported everywhere

        return _refused(
            f"✗ {printable(str(top))} is a worktree of {printable(str(main))}, whose config your "
            f"computer hasn't adopted. Run fy from {printable(str(main))} first (`fy up` there "
            "asks)."
        )
    return _made_outside_fy_or_bare(top, admin)


def _made_outside_fy_or_bare(top: Path, admin: Path) -> Placed:
    """:func:`_made_outside_fy`, or, for a checkout of a bare repository (the `.bare/` plus
    `git worktree add main` layout), that: fy acts in no such checkout, so the way forward is a
    normal clone. Which one is told by the git dir's own config, which the box can write: it only
    picks the words of a refusal."""
    from . import mountwrite  # lazy, and stdlib-only
    from .term import printable  # lazy: config is imported everywhere

    common = admin.parent.parent
    try:
        text = mountwrite.read_regular(common / "config", limit=1 << 16, follow=False).decode()
    except (OSError, ValueError):
        text = ""
    if not re.search(r"(?im)^\s*bare\s*=\s*true\s*$", text):
        return _made_outside_fy(top, _suggested_main(admin))
    return _refused(
        f"✗ {printable(str(top))} is a checkout made from a bare repository "
        f"({printable(str(common))}), which fy doesn't act in. Use a normal clone as your main "
        "checkout (`git clone <url>`), and `fy worktree add <name>` there for more."
    )


def placement(start: Path) -> Placed | None:
    """Where your computer's records place the directory ``start`` (its real path): see
    :class:`Placed`. ``None`` when no record does — a new project — and always in a box, which
    isn't the trust boundary from its own side."""
    if in_box():
        return None
    return _placement(start, _records()[0])


def _placement(start: Path, every: tuple[_Record, ...]) -> Placed | None:
    real = Path(os.path.realpath(start))
    chain = [real, *real.parents]
    return _walk(chain, _index(every)[0], every) or _unrecorded(chain)


# Help and the project-free verbs act on no project: the CLI resolves them without the records
# (:func:`unplaced`), so they don't pay for reading every adopted project's.
_UNPLACED: contextvars.ContextVar[bool] = contextvars.ContextVar("unplaced", default=False)


@contextmanager
def unplaced() -> Iterator[None]:
    """Resolve the ambient config without your computer's records (:func:`placement_here` is
    ``None``): for what acts on no project — help, a project-free verb — whose only read of the
    project's config is the version window (``compat``). Everything memoized inside is dropped on
    the way out, so nothing resolved this way answers the verb that follows."""
    token = _UNPLACED.set(True)
    clear_caches()
    try:
        yield
    finally:
        _UNPLACED.reset(token)
        clear_caches()


# One verb, one placement: the CLI's front door pins what it placed (:func:`pin_placement`), so
# every reader after it sees that, not a later lookup a box's plant mid-verb could change. Per
# context (a thread starts without), and dropped with the caches (:func:`clear_caches`).
_PINNED: contextvars.ContextVar[tuple | None] = contextvars.ContextVar("pinned", default=None)


def pin_placement(placed: Placed | None) -> None:
    """Make ``placed`` what :func:`placement_here` answers until :func:`clear_caches`."""
    _PINNED.set((placed,))


def placement_here() -> Placed | None:
    """:func:`placement` for where fy runs: ``FOLDYARD_REPO``, else the working directory. Reached
    through a link (``FOLDYARD_REPO`` as written, or the shell's ``$PWD``) by a path that runs
    through a record, and the records place that path elsewhere than the real one, it is refused:
    you'd think you were in one project and fy would act on another. What the CLI pinned for this
    verb, once it has."""
    if _UNPLACED.get():
        return None
    pinned = _PINNED.get()
    return pinned[0] if pinned is not None else _placement_here()


def _placement_here() -> Placed | None:
    if in_box():
        return None
    env = os.environ.get("FOLDYARD_REPO")
    start = Path(env).expanduser() if env else Path.cwd()
    every = _records()[0]  # read once for both walks
    placed = _placement(start, every)
    if env:
        logical = Path(os.path.abspath(start))
    else:
        pwd = os.environ.get("PWD", "")
        try:
            if not os.path.isabs(pwd) or not os.path.samefile(pwd, start):
                return placed
        except OSError:
            return placed
        logical = Path(os.path.normpath(pwd))
    if logical == Path(os.path.realpath(start)):
        return placed
    seen = _walk([logical, *logical.parents], _index(every)[0], every)
    if seen is None or (placed is not None and placed.kind == "refused") or _same(seen, placed):
        return placed
    from .term import printable  # lazy: config is imported everywhere

    real = printable(os.path.realpath(start))
    return _refused(
        f"✗ {printable(str(logical))} is reached through a link: it is really {real}, which isn't "
        "the checkout the path you came by runs through. cd to its real path and run fy there: "
        f"{real}"
    )


def _same(a: Placed, b: Placed | None) -> bool:
    def ident(path: Path | None) -> tuple[int, int] | None:
        return _stat_ident(path) if path is not None else None

    return (
        b is not None
        and (a.kind, a.name) == (b.kind, b.name)
        and ident(a.main) == ident(b.main)
        and ident(a.checkout) == ident(b.checkout)
    )


@lru_cache(maxsize=1)
def _identity_ambient() -> dict:
    """The identity the ambient checkout inherits: its main's (:func:`worktree_identity`) wherever
    your computer's records place it under a main but not in main itself (a worktree, a stray, a
    place fy refuses), else ``{}``. In a box, what your computer baked in, for main too."""
    if in_box():
        return _baked_identity() or {}
    placed = placement_here()
    if placed is None or placed.main is None or placed.kind == "main":
        return {}
    return worktree_identity(placed.main)


def _identity_value(table: str, key: str) -> object:
    """``[table].key``: for a worktree, from the identity it inherits (bound or ambient) whatever
    its own config declares — which the adoption review and the doctor say is not read; for main,
    from its config."""
    bound = _BOUND.get()
    inherited = bound.identity if bound is not None else _identity_ambient()
    if inherited:
        return inherited.get(table, {}).get(key)
    return _table(table).get(key) or None


def _toml() -> dict:
    """The resolved ``foldyard.toml`` (+ local override). Consults a bound :class:`Config`
    context first — so building/reading a registry for a specific consumer or worktree sees
    THAT config — and falls back to the ambient (env/CWD-resolved) parse otherwise."""
    bound = _BOUND.get()
    return bound.toml if bound is not None else _toml_ambient()


def _table(name: str) -> dict:
    """A top-level ``foldyard.toml`` table as a dict ({} if absent or malformed)."""
    table = _toml().get(name)
    return table if isinstance(table, dict) else {}


def _project_table() -> dict:
    return _table("project")


_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _safe_name(value: object, source: str) -> str:
    """``value`` if it is one plain path component, else a loud refusal naming ``source``.

    Names reach host PATHS — ``~/.foldyard/<project>/`` (where ``host.env``'s pasted credentials,
    the supervisor lock and the allow-store live), the VM's own instance dir, slice and unit —
    and CLI arguments, and ``foldyard.toml`` is box-writable. So: no separator, no dot-name, no
    leading ``-`` (a flag to ``limactl``), nothing a shell or compose would split."""
    if isinstance(value, str) and _SAFE_NAME.fullmatch(value):
        return value
    raise SystemExit(
        f"✗ {source} {value!r} is not a plain name — use letters, digits, '.', '_' and '-', "
        "starting with a letter or digit"
    )


def project() -> str:
    """The project name — prefixes ``~/.foldyard/<project>/``. Resolved the SAME way
    under every python (env → toml → repo dir name) so the host's mode/host/tui all
    agree on one state dir. Held to :func:`_safe_name` whichever source it came from."""
    if env := os.environ.get("FOLDYARD_PROJECT"):
        return _safe_name(env, "FOLDYARD_PROJECT")
    if declared := _identity_value("project", "name"):
        return _safe_name(declared, "[project].name")
    return _safe_name(
        repo_root().name.lower(), "the checkout's directory name (set [project].name instead)"
    )


def _version_declaration(key: str) -> str | None:
    """One of the ``[project]`` version-window keys, or ``None``.

    Non-strings are ignored rather than coerced: TOML parses ``min_foldyard_version = 0.4``
    as a float, and a float has no third component — silently reading it as "0.4" would make
    the floor mean something the author did not write. See :mod:`foldyard.compat`.

    Read as text (:func:`foldyard.term.printable`): the file is box-writable, the version gate
    prints the value on your computer, and ``compat._parse`` orders ``"99<ESC>…"`` as 99. Escaped
    rather than refused, so a floor stays a floor."""
    from .term import printable

    value = _project_table().get(key)
    return printable(value) if isinstance(value, str) and value else None


def min_foldyard_version() -> str | None:
    """``[project].min_foldyard_version`` — the floor below which fy refuses to run here."""
    return _version_declaration("min_foldyard_version")


def recommended_foldyard_version() -> str | None:
    """``[project].recommended_foldyard_version`` — nudge-only; never blocks."""
    return _version_declaration("recommended_foldyard_version")


def foldyard_version_reasons() -> dict[str, object]:
    """``[project.foldyard_version_reasons]`` — why this repo wanted each foldyard it adopted.

    A ledger, not a field: entries are appended and never rewritten, so no reason can drift out
    of date with the version it describes. Values are typed ``object`` because they are whatever
    the consumer's TOML held — :func:`foldyard.compat.reasons_between` does the narrowing, and
    annotating ``str`` here would only hide that it has to. See :mod:`foldyard.compat`.

    Its keys and string values are read as text, as :func:`_version_declaration` reads a version:
    the gate prints them on your computer."""
    from .term import printable

    table = _project_table().get("foldyard_version_reasons")
    if not isinstance(table, dict):
        return {}
    return {printable(k): printable(v) if isinstance(v, str) else v for k, v in table.items()}


def dev_vm_rel() -> str:
    """The dev-VM asset dir as configured — the raw (usually relative) value.
    ``dev_vm_dir`` resolves it against ``repo_root``; ``foldyard.stack`` joins it onto
    the MAIN checkout instead (which differs from ``repo_root`` inside a worktree), so
    it needs the unresolved string. ``FOLDYARD_DEV_VM_DIR`` wins, then
    ``[project].dev_vm_dir``, then the repo root (``.``) — the project-agnostic default; a
    self-contained consumer keeps its (transitional) assets there, and sets ``dev_vm_dir``
    to relocate them (e.g. a project that tucks them under ``infra/...``).

    The ``[project]`` value must stay INSIDE the checkout — a relative path with no ``..`` or
    ``~``: the host writes there (the posture mirror, the staged proxy CA)."""
    if env := os.environ.get("FOLDYARD_DEV_VM_DIR"):
        return env
    declared = _project_table().get("dev_vm_dir")
    if not declared:
        return "."
    parts = Path(str(declared)).parts
    if Path(str(declared)).is_absolute() or ".." in parts or str(declared).startswith("~"):
        raise SystemExit(
            f"✗ [project].dev_vm_dir {declared!r} must be a path inside the checkout (relative, "
            "no '..' or '~')"
        )
    return str(declared)


def dev_vm_dir() -> Path:
    """TRANSITIONAL: the dev-VM asset dir (minters, proxy addon, compose overrides,
    the gitignored ``.dev-mode.json`` mirror) resolved against the repo root. Becomes
    plugin-owned later (ADR-0015)."""
    p = Path(dev_vm_rel()).expanduser()
    return p if p.is_absolute() else (repo_root() / p)


# ── environment detection ────────────────────────────────────────────────────────────


def in_box() -> bool:
    """True inside the dev box (vs the host that manages the rootless machine/native engine).

    The box signature is explicit: ``IN_DEVBOX=1``. A socket-shaped ``DOCKER_HOST`` is not enough,
    because Linux/WSL2 hosts can legitimately export a local podman socket and still be the host.
    Guards that mean "am I on the host?" must use this, not ``which("podman")``."""
    return os.environ.get("IN_DEVBOX") == "1"


# ── container engine ───────────────────────────────────────────────────────────────


# The container engines foldyard drives. An override must name one of these — see `engine()`.
ENGINE = "podman"


class EngineRefused(SystemExit, Exception):
    """foldyard won't drive the engine this config or computer points it at. Both at once, on
    purpose. As a :class:`SystemExit` a verb ends on the message, with no traceback. As an
    :class:`Exception` every probe's ``except Exception`` takes it for an engine it can't reach, so
    the long-running code asking the engine carries on: the supervisor is all that expires a mode
    or stops a daemon, and `[engine].cli` is a line a box can propose."""


def engine() -> str:
    """The container engine foldyard drives: podman, or a refusal. On your computer, in a box and in
    CI alike, because what's tested should be what runs.

    It drives the VM's rootless socket: the box mounts that same socket, and foldyard exports
    ``CONTAINER_HOST`` = that socket (see ``foldyard.stack``) so plain ``podman`` reaches it
    everywhere, including the box, where podman's *local* mode would otherwise be broken
    (nested-podman). A docker client is refused rather than supported: it would send the VM its
    registry logins from several places (``config.json``, the platform's credential store,
    ``DOCKER_AUTH_CONFIG``) with no one switch to stop it, where podman has one
    (:mod:`foldyard.registrylogins`).

    NOTE this is a DIFFERENT binary from ``limactl``: Lima creates the VM, this drives the socket
    it hands out. foldyard needs both.

    ``FOLDYARD_ENGINE`` and ``[engine].cli`` may only say so. `[engine].cli` is repo config, and
    this value is exec'd host-side by every engine verb (`fy up`, `fy box up`, the reconciler, the
    worktree init container), so taking any other string would let anything that can write the
    checkout choose a binary the host then runs, the hole ADR-0023 closed everywhere else."""
    explicit = os.environ.get("FOLDYARD_ENGINE") or _table("engine").get("cli")
    if explicit and explicit != ENGINE:
        why = (
            "A docker client would send the VM your registry logins, where a box could read them."
            if explicit == "docker"
            else "It's a name, never a path: this runs on your computer."
        )
        raise EngineRefused(
            f"✗ [engine] cli or FOLDYARD_ENGINE says {explicit!r}, and foldyard drives only podman."
            f"\n  {why}\n  Remove that line: `fy config diff` shows the adopted config, "
            "`fy config adopt` updates it."
        )
    if not _podman_on_path():
        raise EngineRefused(
            "✗ podman isn't installed, and foldyard drives only podman. Install it (your package "
            "manager;\n  `brew install podman` on macOS). In a box, add it to the image; in CI, "
            "`fy docs stack` has the recipe."
        )
    refuse_compose_provider(os.environ.get("PODMAN_COMPOSE_PROVIDER", ""))
    return ENGINE


def _podman_on_path() -> bool:
    from shutil import which

    return which(ENGINE) is not None


def refuse_compose_provider(provider: str) -> None:
    """The compose provider is podman-compose, foldyard's bundled one or your own. podman runs
    whatever ``PODMAN_COMPOSE_PROVIDER`` names, docker-compose is a docker client
    (``REGISTRY_AUTH_FILE`` means nothing to it), and any other name can't be vouched for. A name
    only catches a mistake: the value is your own export, which no box can set."""
    if provider and Path(provider).name != "podman-compose":
        raise EngineRefused(
            f"✗ PODMAN_COMPOSE_PROVIDER names {Path(provider).name!r}: foldyard runs only "
            "podman-compose,\n  because docker-compose would send the VM your registry logins, "
            "where a box could read them.\n  Unset it to use the one foldyard bundles."
        )


def engine_compose() -> list[str]:
    """The engine's compose entry point, e.g. ``["podman", "compose"]``."""
    return [engine(), "compose"]


# ── stack naming / ports / compose files ─────────────────────────────────────────────


def project_prefix() -> str:
    """Prefix for container/volume/network names. ``FOLDYARD_PROJECT_PREFIX`` wins,
    then ``[project].prefix``, then the project name (a worktree appends its own
    suffix — see ``foldyard.stack``)."""
    return str(
        os.environ.get("FOLDYARD_PROJECT_PREFIX")
        or _identity_value("project", "prefix")
        or project()
    )


def app_service() -> str:
    """The app's compose service name — target of ``shell``. ``FOLDYARD_APP`` wins,
    then ``[project].app``, then ``"app"``."""
    return os.environ.get("FOLDYARD_APP") or _project_table().get("app") or "app"


def app_port_key() -> str | None:
    """The ``[ports]`` key for the app's host-published port.

    This is explicit because port keys are consumer-defined: Foldyard must not assume names such
    as ``APP_PORT``. ``FOLDYARD_APP_PORT_KEY`` wins, then ``[project].app_port``; absent means the
    consumer has not configured a browsable app URL.
    """
    raw = os.environ.get("FOLDYARD_APP_PORT_KEY") or _project_table().get("app_port")
    return str(raw) if raw else None


def compose_files() -> list[str]:
    """Compose files in ``-f`` order, each relative to the active checkout (or absolute) —
    exactly what ``[project].compose`` declares, and EMPTY when it declares nothing. There is
    no default path: a consumer's stack is opted into in the toml (the scaffold, the quickstart
    and every consumer do this), and the old ``<dev_vm_dir>/compose.podman.yml`` fallback only
    ever sent a box-only project's ``fy ps`` into the compose provider's "missing files" error."""
    raw = _project_table().get("compose")
    if isinstance(raw, list) and raw:
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw:
        return [raw]
    return []


def has_compose_stack() -> bool:
    """Does this project drive a compose stack — i.e. does ``[project].compose`` declare one?
    The declaration is the gate, not a file on disk: a stack-less project's ``up`` has nothing
    to start (point the user at ``box up``), ``box up`` must create the ``{project}_default``
    network itself since no ``compose up`` will, and the other stack verbs say what they would
    have shown. A declared file that is missing on disk is a different thing — an error, see
    :func:`missing_compose_files`."""
    return bool(compose_files())


def missing_compose_files(checkout: Path) -> list[str]:
    """The declared compose files that aren't files under ``checkout`` (relative entries resolve
    against it; absolute ones stand). Non-empty means the config names a stack this checkout
    doesn't carry — a branch from before the file, a rename — which the stack verbs report as
    foldyard's own error rather than letting the compose provider dump its "missing files".
    ``is_file``, not ``exists``: a directory of that name (or an empty entry, which resolves to
    the checkout itself) is just as much not a compose file."""
    missing = []
    for f in compose_files():
        p = Path(f)
        if not (p if p.is_absolute() else Path(checkout) / p).is_file():
            missing.append(f)
    return missing


def external_network() -> bool:
    """Does FOLDYARD own the ``{project}_default`` network's lifecycle (``[project].
    external_network``, false if absent)? Opt-in per consumer: the compose file must
    declare ``networks.default`` with ``external: true`` and an explicit ``name`` (e.g.
    ``${COMPOSE_PROJECT_NAME}_default``). foldyard then pre-creates the network on
    ``up``/``shellenv``/``box up`` and best-effort-removes it on ``nuke``. Why opt in:
    the dev box is a non-compose container permanently attached to that network, so a
    compose-owned network makes every ``down`` warn about the removal compose can't do,
    and ``box up`` before the first ``up`` dies on the network not existing yet.
    Consumers whose compose stack owns its own networks just leave this unset."""
    return bool(_project_table().get("external_network"))


def compose_env() -> list[str]:
    """Names of the operator's environment variables the compose client in the VM may see, beyond
    foldyard's own resolved vars and a fixed passthrough (locale, ``COMPOSE_*`` …) — for a stack
    that means to read one, e.g. a registry token behind a bare build ``args:`` entry. The compose
    files are box-writable and ``${VAR}`` interpolation hands the value to a container the box can
    inspect, so every name here is a widening (``fy config widenings``). From
    ``[project].compose_env`` ([])."""
    raw = _project_table().get("compose_env")
    return [str(x) for x in raw if x] if isinstance(raw, list) else []


def ensure_dirs() -> list[str]:
    """Bind-mount source dirs (relative to the checkout) the compose file expects to
    pre-exist — created empty on ``up``. From ``[project].ensure_dirs`` ([]
    if absent)."""
    raw = _project_table().get("ensure_dirs")
    return [str(x) for x in raw] if isinstance(raw, list) else []


def private() -> bool:
    """``[project].private``: the project itself doesn't use foldyard, so this clone's foldyard
    files are untracked and hidden from git (ADR-0037, :mod:`foldyard.privatecfg`)."""
    return _project_table().get("private") is True


def worktree_init() -> str | None:
    """Optional per-project init script ``foldyard worktree add`` runs in each new
    worktree, as ``sh <script> --source <main-repo>`` with cwd = the new worktree — it
    copies the project's gitignored local config (env files, editor/agent settings)
    across. The path is relative to ``repo_root`` (or absolute). ``FOLDYARD_WORKTREE_INIT``
    wins, then ``[project].worktree_init``, else None (foldyard just creates the bare
    git worktree)."""
    return os.environ.get("FOLDYARD_WORKTREE_INIT") or _project_table().get("worktree_init") or None


def reclaim_script() -> str | None:
    """Optional ``[reclaim] script`` — the project's own space sweep (pnpm/uv cache prunes, test
    artefacts, …), run IN THE DEV BOX with cwd = the checkout after foldyard's engine-level
    sweeps, both by ``up`` under low headroom and by ``fy reclaim``. Checkout-relative path."""
    raw = _table("reclaim").get("script")
    # A non-string (a bool, a list, a table) is misconfiguration, not a path: never str() it
    # into a `sh <…>` argument.
    return raw if isinstance(raw, str) and raw else None


def port_bases() -> dict[str, int]:
    """Host-published port bases, keyed by the env-var name the compose file reads
    (e.g. ``APP_PORT``). A worktree adds a per-name offset to each. Empty when there's
    no ``[ports]`` table — then worktrees publish no offset ports (define ``[ports]``
    in ``foldyard.toml`` to enable second-stack-beside-main). A key may be a table,
    ``{ base = 3000, worktrees = "3001-3005" }``: its base is ``base`` (see :func:`port_pools`)."""
    return _bases_of(_table("ports"))


# What a `[ports]` key may be. Each key is exported (`fy shellenv`, which a recipe evals before it
# runs `fy up`, git or anything else) and passed into the box and the compose env, so a key is an
# environment variable set on your computer from adopted config: `PYTHONPATH`, `BASH_ENV`,
# `GIT_CONFIG_GLOBAL` or `IN_DEVBOX` would run what the box wrote there. So an ALLOW-list: a port's
# name, upper case with PORT as a word in it (APP_PORT, SUPABASE_DB_PORT, PORT_2) — and even then
# not one foldyard, the engine or its connection reads (FY_PROXY_PORT, GCP_MINTER_PORT,
# DOCKER_PORT).
_PORT_KEY = re.compile(r"(?:[A-Z][A-Z0-9]*_)*PORT(?:_[A-Z0-9]+)*")
_RESERVED_PORT_PREFIXES = ("MACHINE_", "PODMAN_", "DOCKER_", "CONTAINER_", "CONTAINERS_")


def ignored_port_key(name: str) -> bool:
    """Whether ``name`` can't be a ``[ports]`` key: not a port's name (:data:`_PORT_KEY`), or one
    foldyard, the engine or its connection reads from the environment. Such a key is ignored —
    never exported, never in the compose env or the box — and :func:`ignored_port_keys` names it
    (``fy doctor``, the adoption note)."""
    return (
        _PORT_KEY.fullmatch(name) is None
        or foldyard_owned(name)
        or name.startswith(_RESERVED_PORT_PREFIXES)
    )


def ignored_port_keys(table: dict | None = None) -> list[str]:
    """The ``[ports]`` keys :func:`ignored_port_key` ignores, sorted."""
    ports = _table("ports") if table is None else table
    return sorted(k for k in ports if ignored_port_key(str(k)))


def _bases_of(table: dict) -> dict[str, int]:
    """:func:`port_bases` of one ``[ports]`` table, less the keys it can't have
    (:func:`ignored_port_key`)."""
    out: dict[str, int] = {}
    for key, value in table.items():
        if ignored_port_key(str(key)):
            continue
        if isinstance(value, dict):
            value = value.get("base")
        if value is None or isinstance(value, bool):
            continue
        try:
            out[key] = int(value)
        except (TypeError, ValueError):
            continue
    return out


_POOL_RANGE = re.compile(r"^\s*(\d+)\s*-\s*(\d+)\s*$")
_BAND = 89  # a worktree's offsets: 1..89 (worktree_registry.SLOTS)


def _project_ports() -> dict:
    """The ``[ports]`` table the PROJECT's pools come from: its main checkout's, wherever `fy` runs.
    A pool is one list of ports every worktree draws from, recorded once for the project, so one
    checkout's config must define it — like ``[worktree-offsets]`` pins (``stack._pins``): on your
    computer main's ADOPTED config, in a box main's working tree. Read per checkout, a worktree on a
    branch cut before the pool published on its offset port run from inside it, and on its pooled
    port run from main (Tangible, 2026-11-19). Outside git, or in main itself, the ambient one."""
    from . import stack  # lazy: stack imports config at module load

    root = repo_root()
    bound = _BOUND.get()
    if bound is not None and bound.main is not None:  # a box-made dir: never ask git there
        main = Path(os.path.realpath(bound.main))
    else:
        main = stack.main_checkout_of(Path(root))
    if main is None or main == Path(os.path.realpath(root)):
        return _table("ports")
    return _checkout_ports(main)


def _checkout_ports(checkout: Path) -> dict:
    """The ``[ports]`` table of the checkout at ``checkout``, as `fy` run inside it reads it: on
    your computer its ADOPTED config (``{}`` before anything is adopted), in a box its tree."""
    toml = _tree_toml(checkout) if in_box() else (_host_toml(checkout) or {})
    ports = toml.get("ports")
    return ports if isinstance(ports, dict) else {}


def checkout_port_bases(checkout: Path) -> dict[str, int]:
    """:func:`port_bases` of the checkout at ``checkout`` (:func:`_checkout_ports`): the base a
    worktree's own `fy up` adds its offset to, where its branch moved a key's base from main's."""
    return _bases_of(_checkout_ports(checkout))


def _declared_pools(table: dict) -> tuple[dict[str, range], list[str]]:
    """Every ``[ports]`` key's ``worktrees`` pool as written in ``table``, and what's wrong with
    each that isn't a range of ports."""
    pools: dict[str, range] = {}
    problems: list[str] = []
    for key, value in table.items():
        if ignored_port_key(str(key)) or not isinstance(value, dict) or "worktrees" not in value:
            continue
        base = value.get("base")
        if not isinstance(base, int) or isinstance(base, bool):
            problems.append(f"[ports] {key}: a worktrees pool needs an integer base (main's port)")
            continue
        raw = value["worktrees"]
        m = _POOL_RANGE.match(raw) if isinstance(raw, str) else None
        lo, hi = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        if not m or not 1 <= lo <= hi <= 65535:
            problems.append(
                f'[ports] {key}: worktrees = {raw!r} isn\'t a range of ports like "3001-3005"'
            )
            continue
        pools[key] = range(lo, hi + 1)
    return pools, problems


def _pool_clashes(pools: dict[str, range], bases: dict[str, int]) -> list[str]:
    """A pool that overlaps another key's ports (its base, and the band its worktrees publish on),
    or another pool: a port there could be handed out twice. Its OWN band is fine — a worktree from
    before the pool still on it holds its port (:func:`foldyard.stack.claim_ports`)."""
    problems = []
    for key, pool in pools.items():
        for other, base in bases.items():
            if other == key:
                continue
            span = range(base, base + _BAND + 1)
            if pool.start < span.stop and span.start < pool.stop:
                problems.append(
                    f"[ports] {key}: its worktrees pool {pool.start}-{pool.stop - 1} overlaps "
                    f"{other}'s ports ({span.start}-{span.stop - 1})"
                )
        for other, theirs in pools.items():
            if other > key and pool.start < theirs.stop and theirs.start < pool.stop:
                problems.append(f"[ports] {key}: its worktrees pool overlaps {other}'s")
    return problems


def port_pools() -> dict[str, range]:
    """The ``[ports]`` keys whose worktrees take a port from a fixed pool instead of base +
    offset — ``APP_PORT = { base = 3000, worktrees = "3001-3005" }`` — for a port something outside
    allows only a few of (an OAuth tenant's callback URLs). ``fy worktree add`` gives each new
    worktree the lowest free one and refuses when none is. Empty while any pool has a problem
    (:func:`port_pool_problems`): a half-read pool could hand a port out twice."""
    table = _project_ports()
    pools, problems = _declared_pools(table)
    return {} if problems or _pool_clashes(pools, _bases_of(table)) else pools


def project_port_bases() -> dict[str, int]:
    """The project's ``[ports]`` bases: main checkout's, from the table :func:`port_pools` reads.
    What a pool sits beside — main's port, and the band of a worktree from before the pool — so read
    from the same checkout as the pool, never the ambient one, whose branch may not have the key."""
    return _bases_of(_project_ports())


def port_pool_problems() -> list[str]:
    """What's wrong with the ``[ports]`` pools — reported by ``fy worktree add`` (which refuses)
    and ``fy doctor``. Empty when every pool can be used."""
    table = _project_ports()
    pools, problems = _declared_pools(table)
    return problems + _pool_clashes(pools, _bases_of(table))


# ── egress proxy ────────────────────────────────────────────────────────────────────────


def proxy_enabled() -> bool:
    """True when the consumer opts INTO the egress proxy by declaring a ``[proxy]`` table (even
    an empty one). The proxy is the substrate injection + the egress log ride on, so absent ⇒
    the dev box gets no proxy CA mount / ``HTTPS_PROXY``/``NO_PROXY`` env (a generic, stack-less
    consumer stays clean). A DECLARED injector lights it up too, on or off, since the box is routed
    at create time — the proxy plugin asks the registry (``ProxyPlugin._opted_in``), not this."""
    return _toml().get("proxy") is not None


# What an undeclared `[proxy] passthrough` tunnels: only what still breaks under decryption once
# the box, every container, build steps and the guest's pulls trust the proxy CA — Java's own
# trust store (`@jvm`) and GnuTLS `apt` over HTTPS (`@linux`). Decrypting the rest of the
# toolchain measured within noise of tunnelling it (live, 2026-10-06).
DEFAULT_PASSTHROUGH = ("@jvm", "@linux")


def proxy_passthrough() -> list[str]:
    """``[proxy] passthrough`` — the TRUSTED hosts the egress proxy TLS-passes-through (does NOT
    MITM-decrypt); everything else is decrypted + full-logged. Entries are exact hosts,
    ``*.suffix`` globs, or ``@bundle`` refs (``@all`` = every built-in bundle), expanded by the
    proxy plugin. Absent ⇒ :data:`DEFAULT_PASSTHROUGH`; an explicit empty list ⇒ decrypt
    everything."""
    raw = _table("proxy").get("passthrough")
    if raw is None:
        return list(DEFAULT_PASSTHROUGH)
    return [str(x) for x in raw] if isinstance(raw, list) else []


def proxy_no_proxy() -> list[str]:
    """``[proxy] no_proxy`` — the consumer's OWN in-stack hostnames the dev box must reach
    directly, bypassing the egress proxy (they join the box's ``NO_PROXY``, and the walled VM's
    that every stack container gets — ``proxy.stack_no_proxy``). The proxy runs on
    the host and can't resolve a stack-network name, so a proxied call to one 502s — or hangs
    first, which is how a proxied emulator read reads as a mysteriously slow test.

    ``localhost``/``127.0.0.1`` are always included, and foldyard's own plugins add their own
    services via ``Plugin.no_proxy_hosts`` — so this list is only the consumer's stack:
    ``no_proxy = ["{project}-postgres", "redis", "minio"]``. ``{project}`` expands to the compose
    project name (the prefix container names carry), which is what lets one entry work across
    worktrees. Absent/malformed ⇒ ``[]``.

    **Entries may not contain a dot or a ``*``, and that restriction is load-bearing.** This is
    repo config, so the box can write it, and NO_PROXY is a stronger exemption than the ``[proxy]
    passthrough`` hole ADR-0022 closed: a bypassed host isn't merely un-decrypted, it never reaches
    the proxy at all — no capture, and no ``default_deny`` refusal. Stack hostnames are single DNS
    labels, so refusing dots admits every legitimate use and structurally excludes every public
    host — and refusing ``*`` closes the same hole by the other door, since a lone ``NO_PROXY=*``
    (and every ``*``-bearing glob) bypasses the proxy wholesale without ever carrying a dot. Such
    an entry is a typo or an attack, and both get the same loud refusal as ``[engine].cli``.

    The one dotted shape admitted is a name under ``.localhost`` (``supabase.localhost``): RFC 6761
    has resolvers answer those with loopback and never send them upstream, so in the box such a
    name reaches the box itself or an in-stack network alias — never a public host, which keeps
    the invariant. A consumer wants this when ONE URL must work from the browser on the host
    (where ``*.localhost`` is loopback) and from a container (where it is a compose alias on the
    gateway). Every label must be non-empty, so a bare ``.localhost`` suffix and a glob are
    still refused."""
    raw = _table("proxy").get("no_proxy")
    if not isinstance(raw, list):
        return []
    out = [str(x).strip() for x in raw if str(x).strip()]
    if bad := [h for h in out if not _no_proxy_entry_ok(h)]:
        raise SystemExit(
            f"✗ [proxy] no_proxy may not contain dotted names or wildcards: {', '.join(bad)}\n"
            "  Only in-stack service/container names (single DNS labels) belong here — a dotted\n"
            "  or `*` entry would exempt PUBLIC hosts from capture and from the allowlist.\n"
            "  (The exception is a name under `.localhost`, which can never be public.)\n"
            "  To reach an external host, grant it on your computer instead: `fy allow add <host>`."
        )
    return out


def _no_proxy_entry_ok(entry: str) -> bool:
    """A single DNS label, or non-empty labels under the reserved ``.localhost`` TLD."""
    if "*" in entry:
        return False
    labels = entry.split(".")
    if len(labels) == 1:
        return True
    return labels[-1].lower() == "localhost" and all(labels)


def proxy_recommend() -> list[dict]:
    """``[proxy] recommend`` — hosts this repo RECOMMENDS operators grant through the egress wall,
    each ``{host, why}``. ADVISORY BY CONSTRUCTION: the proxy never reads it; the host offers to
    import entries into the allow-store at the adoption gate / ``fy allow sync`` / the TUI, and an
    operator answers per host. That is the difference from the removed ``[proxy] allow``: repo
    config (box-writable) can ASK for egress here, but only a host-side yes turns it into a grant —
    the same repo-proposes/host-decides shape as config adoption itself. This is also how a team
    SHARES its allowlist: the list travels with the branch, the grants stay host-owned.

    Entries are ``{ host = "pypi.org", why = "…" }`` tables or bare host strings (``why`` then
    empty). ``host`` may be a PATH GRANT (``storage.googleapis.com/chrome-for-testing-public/``:
    reads under that prefix only), kept as the store keys it. ``when = "build"`` marks a host only
    an IMAGE BUILD needs: it isn't offered at launch but by the build gate when a build is refused,
    and granted for builds only — the runtime wall stays narrower. Every entry carries ``when``
    (``"build"`` or ``""``). ``redirects_to = [...]`` makes the entry a FOLLOW grant
    (:func:`foldyard.allowlist.grant_follow`): ``host`` is then the source (a path grant's shape)
    and each target a host, ``*.suffix`` glob or either with a path — offered and declined apart
    from a grant of the same key, and never for a build. Such an entry carries ``redirects_to``
    (normalised targets); others don't. Malformed entries and invalid keys are dropped rather
    than raising — this is read on prompt paths that must not crash — and
    :func:`proxy_recommend_dropped` names them for the widenings report.

    ``why`` is read as text (:func:`foldyard.term.printable`): it is only ever shown, beside the
    host, at the consent prompts and in the reports, and the file is box-writable. A key holding
    anything a terminal acts on is dropped, not escaped: it is what the operator says yes to, and
    no host has one."""
    return _proxy_recommend_parsed()[0]


def proxy_recommend_dropped() -> list[str]:
    """The ``[proxy] recommend`` entries :func:`proxy_recommend` ignores, each as written (cut
    short): a key that is neither a host nor a path grant, or an entry of the wrong type. Said
    by ``fy config widenings`` so an ignored entry is never a mystery."""
    return _proxy_recommend_parsed()[1]


def _proxy_recommend_parsed() -> tuple[list[dict], list[str]]:
    # stdlib-only, no cycle: allowlist never imports config-time
    from .allowlist import follow_source, follow_target, grant_key
    from .term import printable

    raw = _table("proxy").get("recommend")
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], [repr(raw)[:80]]  # `recommend = "pypi.org"`: a value, not a list of them
    out: list[dict] = []
    dropped: list[str] = []
    for entry in raw:
        when = ""
        follow: list[str] = []
        if isinstance(entry, str):
            host, why = entry, ""
        elif isinstance(entry, dict):
            host, why = str(entry.get("host") or ""), str(entry.get("why") or "")
            when = "build" if entry.get("when") == "build" else ""
            if "redirects_to" in entry:
                # A FOLLOW grant: `host` is the source, each target where it may redirect. All or
                # nothing — half a list would be offered as if it were the one written.
                targets = entry["redirects_to"]
                if isinstance(targets, str):
                    targets = [targets]
                parsed = (
                    [follow_target(t) if isinstance(t, str) else None for t in targets]
                    if isinstance(targets, list)
                    else [None]
                )
                if when or not parsed or None in parsed or follow_source(host) is None:
                    dropped.append(repr(entry)[:80])  # a build gets no follow: runtime only
                    continue
                follow = list(dict.fromkeys(t for t in parsed if t is not None))
        else:
            dropped.append(repr(entry)[:80])
            continue
        key = grant_key(host)
        if key is None or not key.isprintable():
            dropped.append(repr(host.strip() or entry)[:80])
        elif (key, bool(follow)) not in {(e["host"], bool(e.get("redirects_to"))) for e in out}:
            item: dict = {"host": key, "why": printable(why.strip()), "when": when}
            if follow:
                item["redirects_to"] = follow
            out.append(item)
    return out, dropped


def proxy_default_deny_seed() -> str:
    """``[proxy] enforce`` (formerly ``default_deny``) as the seed it is: ``"on"`` (true),
    ``"off"`` (false / absent) or ``"learn"`` — observe for a bounded window on the first
    launch, then enforce (:func:`foldyard.allowlist.seed_learning`). Anything else keeps the
    historical truthiness, so a mistyped string reads as ``"on"`` — a typo must not loosen the
    allowlist."""
    raw = _table("proxy").get("enforce", False)
    if isinstance(raw, str) and raw.strip().lower() == "learn":
        return "learn"
    return "on" if raw else "off"


def proxy_default_deny() -> bool:
    """``[proxy] enforce`` — when true the egress proxy ENFORCES the allowlist: any host
    that isn't allowed (by a live grant in the host-side allow-store, or as an injector host) is
    REFUSED (a 403, never a connection to it). Absent ⇒ false: observe only, never blocks.
    ``"learn"`` enforces too, until a launch verb opens its first learn window
    (:func:`proxy_default_deny_seed`). This key only SEEDS the answer — enforcement is host-owned
    from then on (``fy allow enforce``, see :func:`foldyard.allowlist.default_deny`), and the
    per-host grants live exclusively in the store (``fy allow add``): a ``[proxy] allow`` list is
    IGNORED (:data:`foldyard.exposure.IGNORED_KEYS`)."""
    return proxy_default_deny_seed() != "off"


def inject_specs() -> list[dict]:
    """The ``[[inject]]`` array-of-tables — each entry is a generic egress-injector spec the
    ``inject`` plugin turns into an on/off mode axis + one proxy ``InjectRule`` (a header OR
    query-param rewrite on ``host`` with a host-side token). Absent/malformed ⇒ ``[]``; non-dict
    entries are skipped. See :mod:`foldyard.plugins.inject`."""
    raw = _toml().get("inject")
    if not isinstance(raw, list):
        return []
    return [dict(entry) for entry in raw if isinstance(entry, dict)]


# ── rootless machine ──────────────────────────────────────────────────────────────────


def worktrees_root(default_base: Path) -> Path:
    """Parent dir holding sibling worktree checkouts (an extra machine mount).
    ``FOLDYARD_WORKTREES_ROOT`` wins, then ``[machine].worktrees_root`` (relative
    values resolve as siblings of ``default_base``), then ``<default_base>-worktrees``."""
    env = os.environ.get("FOLDYARD_WORKTREES_ROOT")
    if env:
        return Path(env).expanduser()
    toml = _identity_value("machine", "worktrees_root")
    if toml:
        p = Path(str(toml)).expanduser()
        return p if p.is_absolute() else (Path(default_base) / p).resolve()
    return Path(f"{default_base}-worktrees")


def worktree_base() -> str | None:
    """Git ref a BRAND-NEW worktree branch forks from (``fy worktree add`` with a branch that
    doesn't exist yet). ``FOLDYARD_WORKTREE_BASE`` wins, then ``[machine].worktree_base``; None →
    foldyard auto-detects the repo's default branch (``origin/HEAD``, then ``main``/``master``).
    Set this only when the default branch isn't discoverable (no origin, or a non-standard name) —
    the point is that a new worktree forks off the shared trunk, NOT off whatever branch the
    primary checkout happens to have out."""
    return (
        os.environ.get("FOLDYARD_WORKTREE_BASE") or _table("machine").get("worktree_base") or None
    )


def machine_name() -> str:
    """The project's Lima VM's name. ``PODMAN_MACHINE`` wins, then
    ``[machine].name``, then the project name — each held to :func:`_safe_name`."""
    if env := os.environ.get("PODMAN_MACHINE"):
        return _safe_name(env, "PODMAN_MACHINE")
    if declared := _identity_value("machine", "name"):
        return _safe_name(declared, "[machine].name")
    return project()


def retired_backend() -> str:
    """The backend ``MACHINE_BACKEND`` or ``[machine].backend`` still names when it isn't
    ``lima``, else ``""``. Lima is the only backend: ``native`` was retired (ADR-0027) and
    ``podman`` removed (ADR-0036). A name here is a config from before, so the VM verbs refuse it
    (:func:`machine_backend.retired_block`) rather than make an empty Lima VM beside the old
    one's data."""
    name = str(os.environ.get("MACHINE_BACKEND") or _identity_value("machine", "backend") or "")
    return "" if name.lower() in ("", "lima") else name.lower()


def _env_flag(*names: str) -> bool | None:
    """The first of ``names`` set in the environment, as a flag (1/true/on/yes ⇒ on); ``None`` when
    none is set. Several names = a renamed variable whose old spelling still works."""
    for name in names:
        env = os.environ.get(name)
        if env is not None:
            return env.strip().lower() in ("1", "true", "on", "yes")
    return None


def machine_wall() -> bool:
    """``[machine].firewall`` (formerly ``wall``) — provision the in-VM nftables egress firewall
    into the REAL lima machine, so
    the VM user's (and thus every container's) only way out is the host-side egress proxy at
    :data:`LIMA_HOST_GATEWAY` (fail-closed: egress that ignores the proxy env is REJECTED, not
    silently allowed).
    ``MACHINE_FIREWALL`` env wins (1/true/on/yes ⇒ on; ``MACHINE_WALL`` is the old spelling)."""
    env = _env_flag("MACHINE_FIREWALL", "MACHINE_WALL")
    if env is not None:
        return env
    return bool(_table("machine").get("firewall", False))


@dataclass(frozen=True)
class FirewallOpening:
    """One ``[machine] firewall_allow`` entry: TCP to ``to`` (a network, normalised) on ``port``."""

    to: str
    port: int
    why: str


# What an opening may never reach: your computer and LAN (0.8.0's guarantee), a tailnet, a
# cloud's metadata service, multicast, and v4 hidden in v6. Checked alongside the proxy's own
# predicate (allowlist.local_key), which is the authority; this list only adds to it.
_WALL_PROTECTED = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/127",
        "::ffff:0:0/96",
        "64:ff9b::/96",
        "64:ff9b:1::/48",  # local-use NAT64: Python before 3.11.10 calls it global
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)


def machine_firewall_allow() -> list[FirewallOpening]:
    """``[machine] firewall_allow`` — direct TCP openings in the VM firewall, for a client that
    can't use an HTTP proxy (cloud-sql-proxy's instance dial). Each is ``{ to, port, why }``: one
    IP address (never a range or a name: nothing resolves at boot), one TCP port, and a reason. On
    your computer this is the adopted config, so the box can't widen it. Refuses a bad entry.

    The ``why`` is read as text (:func:`foldyard.term.printable`): it is only ever printed, by the
    widenings report and `fy verify`."""
    from .term import printable

    raw = _table("machine").get("firewall_allow", [])

    def bad(why: str) -> SystemExit:
        return SystemExit(f"✗ [machine] firewall_allow: {why}")

    if not isinstance(raw, list):
        raise bad("must be a list of { to, port, why } tables")
    out: list[FirewallOpening] = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) - {"to", "port", "why"}:
            raise bad(f"{entry!r} must be a table with only to, port and why")
        to, port, why = entry.get("to"), entry.get("port"), entry.get("why")
        try:
            net = ipaddress.ip_network(str(to), strict=True)
        except ValueError:
            raise bad(f"to = {to!r} must be an IP address (no host names)")
        # One address each: every one opened is somewhere the box can send unseen, and cloud
        # neighbours are other tenants. Loosening later breaks nobody; tightening would.
        if net.num_addresses != 1:
            raise bad(f"to = {to!r} is a range: list each address as its own entry")
        from .allowlist import local_key

        # The proxy's own predicate too (non-global, and v4 wrapped in 6to4/Teredo/mapped v6).
        if any(net.overlaps(p) for p in _WALL_PROTECTED if p.version == net.version) or local_key(
            str(net.network_address)
        ):
            raise bad(f"to = {to!r} reaches a private, local or reserved range")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise bad(f"port = {port!r} for {to} must be one TCP port, 1-65535")
        if port == 53:
            raise bad(f"{to} port 53: the wall lets DNS reach local resolvers only")
        if not isinstance(why, str) or not why.strip():
            raise bad(f"{to} port {port} needs a why")
        opening = FirewallOpening(str(net), port, printable(why.strip()))
        if all((o.to, o.port) != (opening.to, opening.port) for o in out):
            out.append(opening)
    return out


def machine_host_wall() -> bool:
    """``[machine] host_firewall`` (formerly ``host_wall``) — ALSO enforce the firewall on the
    HOST, matching the VM process's own traffic by its cgroup scope with host nftables
    (:mod:`foldyard.hostwall`), so a guest-kernel exploit that flushes the VM firewall still
    leaves through a host that rejects everything but this project's daemon ports. The tier above
    ``firewall``: needs it (preflight enforces), and a host
    that HAS nftables + cgroup v2 — Linux; asked for on a host that can't deliver it is a hard
    stop, never a silent downgrade. The table is the OPERATOR's install (``fy machine
    host-wall`` prints it and the steps; ADR-0028) — foldyard probes it on every ``fy up``,
    never loads it. ``MACHINE_HOST_FIREWALL`` env wins (1/true/on/yes ⇒ on; ``MACHINE_HOST_WALL``
    is the old spelling)."""
    env = _env_flag("MACHINE_HOST_FIREWALL", "MACHINE_HOST_WALL")
    if env is not None:
        return env
    return bool(_table("machine").get("host_firewall", False))


_MACHINE_RUNTIMES = ("", "gvisor")


def machine_runtime() -> str:
    """``[machine].runtime`` — the sandbox the dev box (and everything the box creates) runs
    under: ``""`` (the VM engine's own runtime, crun) or ``"gvisor"`` (layer ③: runsc, a
    userspace kernel between the box and the VM kernel — :mod:`foldyard.sandbox`). A MACHINE
    posture: ``machine ensure`` provisions it in the VM, and the box's own engine socket defaults
    to it, so the box cannot opt itself or a sibling out. Only the postures foldyard knows how to
    provision are accepted — never a runtime path or command from config (ADR-0023). Changing it
    means recreating the box (``fy box recreate``) and, on Lima, restarting the VM: its
    boot provisioning points ``machine.ENGINE_SOCK_IN_VM`` at the filtered socket.
    ``MACHINE_RUNTIME`` env wins."""
    raw = os.environ.get("MACHINE_RUNTIME")
    if raw is None:
        raw = _table("machine").get("runtime", "")
    name = str(raw or "").strip().lower()
    if name not in _MACHINE_RUNTIMES:
        raise SystemExit(
            f'✗ [machine].runtime must be "gvisor" or unset (the engine\'s own runtime), '
            f"not {name!r} — it names a sandbox foldyard provisions, never a runtime binary."
        )
    return name


_MACHINE_MONITORS = ("off", "observe", "observe-files")


def machine_monitor() -> str:
    """``[machine].monitor`` — the guest monitor (:mod:`foldyard.monitor`, ADR-0032): ``"off"``
    (the default) or ``"observe"``, a root eBPF collector (Tetragon) provisioned into the lima VM
    at boot that RECORDS process, connection and selected file activity and enforces nothing
    (``"observe-files"``: the same, and containers' writes under a few system directories).
    Only the levels foldyard knows how to provision are accepted — never a collector, policy or
    command from config (ADR-0023). Changing it re-provisions at boot (``fy machine stop && fy
    up``). ``MACHINE_MONITOR`` env wins."""
    raw = os.environ.get("MACHINE_MONITOR")
    if raw is None:
        raw = _table("machine").get("monitor", "off")
    level = str(raw or "off").strip().lower()
    if level not in _MACHINE_MONITORS:
        raise SystemExit(
            '✗ [machine].monitor must be "observe", "observe-files" or "off" (the default), '
            f"not {level!r} — it "
            "names a monitoring level foldyard provisions, never a collector or a policy."
        )
    return level


_MACHINE_ATTRIBUTIONS = ("off", "record")


def machine_attribution() -> str:
    """``[machine].attribution`` — the attributing forwarder (:mod:`foldyard.forwarder`,
    ADR-0034): ``"off"`` (the default) or ``"record"``, a root forwarder provisioned into the lima
    VM at boot that stamps every connection to the egress proxy with the container it came from,
    so the network log can say who asked. It records; nothing is decided on the stamp yet. Only
    the levels foldyard knows how to provision are accepted. Changing it re-provisions at boot
    (``fy machine stop && fy up``). ``MACHINE_ATTRIBUTION`` env wins."""
    raw = os.environ.get("MACHINE_ATTRIBUTION")
    if raw is None:
        raw = _table("machine").get("attribution", "off")
    level = str(raw or "off").strip().lower()
    if level not in _MACHINE_ATTRIBUTIONS:
        raise SystemExit(
            f'✗ [machine].attribution must be "record" or "off" (the default), not {level!r} — '
            "it names a level foldyard provisions, never a program or a rule."
        )
    return level


# Lima's documented guest→host address: the user-mode network's host gateway, which the usernet
# forwards to the host (the same trick gvproxy plays with host.containers.internal, different
# constant). Lima also writes it into the guest's /etc/hosts as `host.lima.internal`, but that
# alias is invisible inside a podman CONTAINER in the guest — so foldyard emits the literal IP.
LIMA_HOST_GATEWAY = "192.168.5.2"


def wall_proxy_url() -> str:
    """The proxy URL the walled VM's podman hands every container it creates (``HTTP_PROXY`` and
    friends, and npm's pair): the host gateway and THIS PROJECT's main proxy port. VM-level, so
    not per-worktree. One function for both sides: ``machine`` passes it to the wall script, and
    ``fy doctor``'s ``stack container env`` row expects it in running containers."""
    return f"http://{LIMA_HOST_GATEWAY}:{proxy_port_base()}"


def host_alias() -> str:
    """The address a CONTAINER in the machine uses to reach the host-side foldyard daemons (egress
    proxy, gcp minter). Under Lima ``host.containers.internal`` resolves to the VM's own gateway —
    NOT the host — so this is Lima's guest→host address (:data:`LIMA_HOST_GATEWAY`): container →
    pasta → VM → usernet → host.
    Emitting the literal IP sidesteps podman's alias machinery entirely (no containers.conf
    provisioning, works for already-created VMs). ``FY_HOST_ALIAS`` env is the escape hatch (e.g.
    a customised Lima network whose host gateway differs)."""
    explicit = os.environ.get("FY_HOST_ALIAS")
    if explicit:
        return explicit
    return LIMA_HOST_GATEWAY


def machine_vmtype() -> str:
    """``[machine].vmtype`` — the Lima DRIVER (hypervisor) the VM runs on, e.g. ``"vz"`` or
    ``"qemu"``. ``MACHINE_VMTYPE`` env wins. ``""`` (the default) means "resolve it from what
    this host actually offers" — see :meth:`machine_backend.LimaBackend.resolve_vmtype`.

    This exists because the VMM is a security decision and was previously an accident. Lima's
    own default is ``vz`` on macOS and ``qemu`` everywhere else, applied silently; QEMU is
    ~2M lines emulating decades of hardware and is where essentially every published VM-escape
    CVE lives, so which one you get should not depend on an unexamined ``runtime.GOOS`` branch
    inside a dependency. See docs/archive/firecracker-and-microvm-backends.md.

    Lima-only, and **create-only** — like mounts and sizing, a live instance's vmType cannot be
    edited; changing it means ``fy machine recreate``."""
    return str(os.environ.get("MACHINE_VMTYPE") or _table("machine").get("vmtype") or "").lower()


def machine_release_files() -> int:
    """``[machine].release_files`` — how often, in seconds, the VM drops the shared files nothing
    is using, so your computer can close them (:mod:`foldyard.guestfiles`); ``0`` is off. Default:
    on. Only a period the kernel takes is accepted: it lands in a script root runs. Changing it
    re-provisions at boot (``fy machine stop && fy up``). ``MACHINE_RELEASE_FILES`` env wins."""
    from . import guestfiles  # lazy: only the boot script's render asks

    low, high = guestfiles.MIN_SECONDS, guestfiles.MAX_SECONDS
    raw: object = os.environ.get("MACHINE_RELEASE_FILES")
    if not raw:  # empty is unset, as for the other MACHINE_* variables; "0" is off
        raw = _table("machine").get("release_files", guestfiles.DEFAULT_SECONDS)
    elif re.fullmatch(r"[0-9]+", str(raw)):
        raw = int(str(raw))
    if not isinstance(raw, int) or isinstance(raw, bool) or not (raw == 0 or low <= raw <= high):
        raise SystemExit(
            f"✗ [machine].release_files must be 0 (off) or {low} to {high} seconds, not {raw!r}."
        )
    return raw


def machine_resources() -> dict[str, str]:
    """The VM's sizing as strings. Env (``MACHINE_CPUS`` /
    ``MACHINE_MEMORY`` MiB / ``MACHINE_DISK`` GiB) wins, then ``[machine]``, then
    modest defaults."""
    m = _table("machine")
    return {
        "cpus": str(os.environ.get("MACHINE_CPUS") or m.get("cpus") or 4),
        "memory": str(os.environ.get("MACHINE_MEMORY") or m.get("memory_mib") or 8192),
        "disk": str(os.environ.get("MACHINE_DISK") or m.get("disk_gib") or 60),
    }


# ── dev box ([box]; ADR-0014) ──────────────────────────────────────────────────


def _box_table() -> dict:
    return _table("box")


def box_image() -> dict:
    """The dev-box base image: ``{dockerfile, tag, context?, target?, build_args?}`` (PLAN
    §7.4). When the consumer declares ``[box].image`` with a ``dockerfile`` it's repo-root-
    relative and the build context defaults to the repo root; ``tag`` defaults to
    ``<prefix>-devbox:latest``; ``target`` selects a multi-stage stage.

    When NO ``[box].image`` is declared, fall back to foldyard's **packaged generic box**
    (``src/foldyard/assets/box/Dockerfile`` — engine client + git + uv): an absolute
    ``dockerfile`` with the packaged dir as ``context`` (the generic box must not depend on
    repo contents). Lets a stack-less project ``foldyard box up`` with no Dockerfile to author
    (ADR-0013)."""
    img = _box_table().get("image")
    if isinstance(img, dict) and img.get("dockerfile"):
        img = dict(img)
        img.setdefault("tag", f"{project_prefix()}-devbox:latest")
        return img
    return packaged_box_image(f"{project_prefix()}-devbox:latest")


def packaged_box_image(tag: str) -> dict:
    """foldyard's packaged generic box under ``tag`` — project-free, so the base VM
    (:mod:`foldyard.basevm`) can build the very image a project's ``box up`` would."""
    box_dir = Path(__file__).resolve().parent / "assets" / "box"
    return {"dockerfile": str(box_dir / "Dockerfile"), "context": str(box_dir), "tag": tag}


def box_sock_in_vm() -> str:
    """The rootless podman socket path INSIDE the VM (bind-mounted to the box's
    /var/run/docker.sock). ``PODMAN_SOCK_IN_VM`` wins, then ``[box].sock_in_vm``, then Lima's
    rootless ``/run/user/<uid>/podman/podman.sock``."""
    explicit = os.environ.get("PODMAN_SOCK_IN_VM") or _box_table().get("sock_in_vm")
    if explicit:
        return explicit
    from .machine_backend import LimaBackend  # lazy: machine_backend imports config

    return LimaBackend().guest_socket()


def box_shadow_volumes() -> list[str]:
    """In-tree build-artifact dirs (relative to the checkout) shadowed with per-box named
    volumes — the bind-mount uid-squash workaround. From ``[box].shadow_volumes`` ([])."""
    raw = _box_table().get("shadow_volumes")
    return [str(x) for x in raw] if isinstance(raw, list) else []


def box_caches() -> list[dict]:
    """Shared caches mounted into the box: ``[{volume, path}]`` where ``path`` is relative
    to the box's HOME. From ``[box].caches`` ([])."""
    raw = _box_table().get("caches")
    out = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("volume") and item.get("path"):
                out.append({"volume": str(item["volume"]), "path": str(item["path"])})
    return out


def box_warmup() -> list[dict]:
    """Background dependency warm-up steps run after box-up: ``[{dir, run}]`` (each ``run``
    in ``<checkout>/<dir>``). From ``[box].warmup`` ([])."""
    raw = _box_table().get("warmup")
    out = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("dir") and item.get("run"):
                out.append({"dir": str(item["dir"]), "run": str(item["run"])})
    return out


# What foldyard itself bakes into the box (box._up, the proxy/gcp/agent plugins' box_args).
# Neither `[box].env` nor an `[[inject]]` row's `box_env` may set one: rerouting the proxy, the
# engine socket or the CA bundle from config meant for the project's own environment would be a
# box-wiring knob hiding in the wrong table. Compared upper-cased, so `https_proxy` is as refused
# as `HTTPS_PROXY`. tests/test_box.py checks the list against a box with every plugin on.
FOLDYARD_BOX_ENV = frozenset(
    {
        # the engine + the box's own identity
        "CONTAINER_HOST",
        "DOCKER_HOST",
        "DOCKER_CONFIG",
        "IN_DEVBOX",
        "IS_SANDBOX",
        "WORKTREE",
        "PODMAN_PROJECT",
        "COMPOSE_PROJECT_NAME",
        # proxy routing + the CA trust that makes it work
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "GIT_SSL_CAINFO",
        "SSL_CERT_FILE",
        "CLOUDSDK_CORE_CUSTOM_CA_CERTS_FILE",
        "NODE_EXTRA_CA_CERTS",
        # the gcp metadata emulator
        "GCE_METADATA_HOST",
        "GCE_METADATA_IP",
        "GCE_METADATA_ROOT",
        "GCP_MINTER_PORT",
        # the agents' homes, and the keyless dummies foldyard bakes for them
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        # the shell basics
        "PATH",
        "HOME",
        "SHELL",
        "USER",
    }
)
FOLDYARD_BOX_PREFIXES = ("FY_", "FOLDYARD_")

# Where a refused `[box].env` name has a setting of its own — what the override was usually after.
_PROXY_INSTEAD = (
    "the box's egress goes through foldyard's proxy; to reach a host it refuses, grant it on "
    "your computer: `fy allow add <host>`"
)
_CA_INSTEAD = (
    "the box already trusts the proxy's CA beside the system roots; a private CA belongs in the "
    "box image's system trust store, which that bundle includes"
)
_BOX_ENV_INSTEAD = {
    "DOCKER_CONFIG": "`[box] clean_docker_config = false` keeps the image's own docker config",
    "FY_GIT_SHIM_OFF": "`[box] git_index_split = false` turns the box's git shim off",
    "NO_PROXY": "`[proxy] no_proxy` lists the in-stack names that skip the proxy",
    "HTTPS_PROXY": _PROXY_INSTEAD,
    "HTTP_PROXY": _PROXY_INSTEAD,
    "ALL_PROXY": _PROXY_INSTEAD,
    "SSL_CERT_FILE": _CA_INSTEAD,
    "REQUESTS_CA_BUNDLE": _CA_INSTEAD,
    "GIT_SSL_CAINFO": _CA_INSTEAD,
    "NODE_EXTRA_CA_CERTS": _CA_INSTEAD,
}


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def env_name(name: str) -> bool:
    """True for a plain environment-variable name. Checked BEFORE :func:`foldyard_owned`: the box
    emits ``-e {name}={value}`` and the engine splits at the first ``=``, so a quoted TOML key like
    ``"HTTPS_PROXY=x"`` would set ``HTTPS_PROXY`` without ever reading as it."""
    return _ENV_NAME.fullmatch(name) is not None


def foldyard_owned(name: str) -> bool:
    """True for an env name foldyard sets in the box itself (:data:`FOLDYARD_BOX_ENV`, or an
    ``FY_``/``FOLDYARD_`` name), in any case."""
    upper = name.upper()
    return upper in FOLDYARD_BOX_ENV or upper.startswith(FOLDYARD_BOX_PREFIXES)


def box_env() -> dict[str, str]:
    """The project's own environment in the box (e.g. tool-cache pinning). ``~`` in a value is
    left for the box to expand against its HOME. From ``[box].env`` ({}).

    A name foldyard sets in the box itself is refused (:func:`foldyard_owned`): the box's ``-e``
    order would let it silently override the proxy, CA and engine wiring, or silently lose to
    foldyard's identity block. ``TZ``/``LC_TIME`` are the project's to set (they override the
    clock foldyard copies from your computer)."""
    raw = _box_table().get("env")
    env = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    if malformed := [name for name in env if not env_name(name)]:
        raise SystemExit(
            f"✗ [box].env: {', '.join(map(repr, malformed))} isn't an environment-variable name "
            "([A-Za-z_][A-Za-z0-9_]*).\n  Rename or remove it in [box].env."
        )
    if refused := [name for name in env if foldyard_owned(name)]:
        lines = [
            f"✗ [box].env sets {'names' if len(refused) > 1 else 'a name'} foldyard sets in the "
            f"box itself: {', '.join(refused)}",
            "  [box].env is your project's environment. These wire the box to foldyard (its proxy,",
            "  CA trust, engine socket and identity), so an override would quietly undo that.",
        ]
        lines += [
            f"  {name}: {_BOX_ENV_INSTEAD[name.upper()]}."
            for name in refused
            if name.upper() in _BOX_ENV_INSTEAD
        ]
        lines.append("  Remove them from [box].env.")
        raise SystemExit("\n".join(lines))
    return env


def box_tools() -> list[dict]:
    """Consumer-defined one-time tool installs, run as MONITORED bootstrap steps:
    ``[{name, check?, install}]``. ``check`` is a shell guard (skip when it succeeds — defaults
    to ``command -v <name>``); ``install`` is the command. Keeps project-specific toolchain
    (e.g. pulumi) OUT of the foldyard package. From ``[[box.tools]]`` ([])."""
    raw = _box_table().get("tools")
    out = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("name") and item.get("install"):
                step = {"name": str(item["name"]), "install": str(item["install"])}
                if item.get("check"):
                    step["check"] = str(item["check"])
                out.append(step)
    return out


# A package name as the image's package manager reads it, plus the version pins they take
# (`nodejs=20.*` for apt, `python3-3.12*` for dnf, `curl@edge` for apk). No whitespace or shell
# metacharacters: the list is rendered into the layer's RUN line (quoted as well, belt and braces).
_PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+_:=~@*-]*")


def box_packages() -> list[str]:
    """System packages baked into a cached layer on top of the box image (``box._packages_layer``)
    instead of reinstalled by every fresh box's bootstrap. Sorted and deduplicated, so reordering
    the list rebuilds nothing. From ``[box].packages`` ([]); a name that isn't a package name is
    refused, so a typo is a message rather than a failed build."""
    raw = _box_table().get("packages")
    if raw is None:
        return []
    names = [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []
    if not isinstance(raw, list) or len(names) != len(raw):
        raise SystemExit(
            '✗ [box].packages must be a list of package names, e.g. packages = ["nodejs", "just"].'
        )
    if bad := [name for name in names if not _PACKAGE.fullmatch(name)]:
        raise SystemExit(
            f"✗ [box].packages: {', '.join(map(repr, bad))} isn't a package name "
            "(letters, digits and . + _ : = ~ @ * -, starting with a letter or digit).\n"
            "  Fix or remove it in [box].packages."
        )
    return sorted(set(names))


def box_bootstrap() -> str:
    """Free-form shell the consumer wants run once per fresh box, after the structured steps —
    an escape hatch for setup that doesn't fit ``[[box.tools]]``. From ``[box].bootstrap`` ("")."""
    raw = _box_table().get("bootstrap")
    return str(raw) if isinstance(raw, str) else ""


# A hooks directory as `[box].git_hooks` names it: relative to the checkout and inside it, in plain
# path characters (it goes into the box's git config and into messages). No `.`/`..` components.
_GIT_HOOKS_DIR = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.][A-Za-z0-9_.-]*)*")


def box_git_hooks() -> str:
    """The checkout's hooks directory that git in the BOX uses (``core.hooksPath``), set in the
    box's own git config for this checkout and its worktrees only (``box._git_hooks_script``), so
    git on your computer runs none of it unless you set it there too. From ``[box].git_hooks``
    (``""``: git's default, ``.git/hooks``). A path that leaves the checkout is refused."""
    raw = _box_table().get("git_hooks")
    if raw is None or raw == "":
        return ""
    path = raw.rstrip("/") if isinstance(raw, str) else ""
    if not _GIT_HOOKS_DIR.fullmatch(path) or {".", ".."} & set(path.split("/")):
        raise SystemExit(
            f"✗ [box].git_hooks = {raw!r} isn't a directory inside the checkout. Name it relative "
            'to the checkout, e.g. git_hooks = ".githooks".'
        )
    return path


def box_clean_docker_config() -> bool:
    """Point the box's ``DOCKER_CONFIG`` at a foldyard-owned clean config dir
    (``~/.docker-fy``, seeded ``{}`` by the bootstrap) instead of ``~/.docker``. Why: editor
    attaches (VS Code Dev Containers) write a ``credsStore`` credential helper into
    ``~/.docker/config.json`` that exits 255 under the box's root user, and the docker-compose
    provider calls it even for anonymous pulls — failing every image resolve. The clean config
    sidesteps that; ``docker login`` still works (it writes creds into the clean config).
    Opt out with ``[box] clean_docker_config = false`` to keep the image/editor-provided
    ``~/.docker`` (e.g. a setup that genuinely needs its credential helper). Default ON."""
    raw = _box_table().get("clean_docker_config")
    return raw if isinstance(raw, bool) else True


def box_git_index_split() -> bool:
    """Install the git index-split shim (``/usr/local/bin/git``) in the box bootstrap, so
    box-side git writes ``<gitdir>/index-box`` instead of racing host-side git on the shared
    checkout's ``.git/index`` (the two-kernel virtiofs backends' lockfile-atomicity gap — see
    docs/adrs/0021-per-kernel-git-index-split.md). Default ON; turning it off (or the install step
    failing) just leaves today's shared-index behaviour — nothing depends on the shim being
    present. From ``[box].git_index_split`` (true)."""
    raw = _box_table().get("git_index_split")
    return raw if isinstance(raw, bool) else True


# ── claude / vscode plugins ([claude] / [vscode]) ────────────────────────────
# Gated like [proxy]: the table's PRESENCE (even empty) opts the box into the feature, so a
# table-less consumer gets a plain shell box (no agent install, no agent/editor volumes).


def claude_enabled() -> bool:
    """True when the consumer declares a ``[claude]`` table — installs Claude Code on box-up and
    mounts its persisted config/native-version/transcripts volumes. Absent ⇒ shell-only box."""
    return _toml().get("claude") is not None


def claude_system_prompt() -> str:
    """Inline box-orientation prompt ``fy claude`` passes via ``--append-system-prompt``. From
    ``[claude].system_prompt`` (""). ``fy init`` seeds a generic default; edit it in place."""
    raw = _table("claude").get("system_prompt")
    return _with_private_note(str(raw) if isinstance(raw, str) else "")


def claude_settings() -> dict:
    """``[claude.settings]`` — a settings table ``fy claude`` passes to ``--settings`` as JSON (the
    flag takes a file path OR a literal JSON string). Claude Code MERGES it into the settings
    hierarchy, so it overrides the box's ``~/.claude/settings.json`` per key rather than replacing
    it — the config-shaped sibling of ``system_prompt``, for the session knobs that aren't a prompt
    (``model``, ``env``, ``permissions``, …).

    Deep-merged like every table, so a personal ``[claude.settings] model`` in
    ``foldyard.local.toml`` lands beside the shared ones. Empty/absent ⇒ ``{}`` (no flag)."""
    raw = _table("claude").get("settings")
    return raw if isinstance(raw, dict) else {}


def claude_keyless() -> str:
    """``[claude].keyless`` — opt the box into KEYLESS Claude auth: NO real key/token in the box,
    the egress proxy injects the real one (held in ``host.env`` on the host) in flight, exactly like
    an ``[[inject]]`` rule. Returns the mode the box's dummy + the proxy rule are derived from:

      - ``"api-key"`` (``true`` is an alias) — dummy ``ANTHROPIC_API_KEY``; rewrite ``x-api-key`` on
        ``api.anthropic.com`` from the real key in host.env.
      - ``"oauth"`` — dummy ``CLAUDE_CODE_OAUTH_TOKEN``; rewrite ``authorization`` with ``Bearer ``
        + the real ``sk-ant-oat…`` token (≈1yr, static — no refresh-minter needed).

    Absent/false/unrecognised ⇒ ``""``, which a declared ``[claude]`` is refused with: there is no
    in-box login (ADR-0008, amended 2026-11-18; ``preflight.agent_issues``)."""
    raw = _table("claude").get("keyless")
    if raw is True or raw == "api-key":
        return "api-key"
    if raw == "oauth":
        return "oauth"
    return ""


def _transcript_sync_seconds(table: str) -> float:
    """``[<table>].transcript_sync_seconds`` — how often the supervisor promotes that agent's
    bound-out transcripts into its durable host archive while a session is running. ``0``/absent
    (the default) ⇒ off: transcripts are still archived, just only at ``box down``/``nuke``.

    Read HOST-side from the ADOPTED config (the supervisor binds ``devmode.worktree_config``), so a
    tree edit needs ``fy config adopt`` before it takes effect. Non-numeric, ``≤0`` and boolean
    values all read as off — this is an interval, and a config typo must not become a hot loop."""
    raw = _table(table).get("transcript_sync_seconds")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return 0.0
    return float(raw) if raw > 0 else 0.0


def claude_transcript_sync_seconds() -> float:
    """``[claude].transcript_sync_seconds`` — see :func:`_transcript_sync_seconds`."""
    return _transcript_sync_seconds("claude")


def codex_transcript_sync_seconds() -> float:
    """``[codex].transcript_sync_seconds`` — see :func:`_transcript_sync_seconds`."""
    return _transcript_sync_seconds("codex")


def copilot_transcript_sync_seconds() -> float:
    """``[copilot].transcript_sync_seconds`` — see :func:`_transcript_sync_seconds`."""
    return _transcript_sync_seconds("copilot")


def vscode_enabled() -> bool:
    """True when the consumer declares a ``[vscode]`` table — mounts the vscode-server volume so
    ``fy code`` (VS Code attach) reuses its server across box recreations. Absent ⇒ no volume."""
    return _toml().get("vscode") is not None


def vscode_extensions() -> list[str]:
    """``[vscode] extensions`` — the marketplace ids ``fy code`` auto-installs on attach, carried
    in the attached-container config. Config rather than the checkout's ``.vscode/extensions.json``
    on purpose: a UI-kind extension installs on the HOST (into the operator's shared extensions
    dir), and the recommendations file is mount data the box can write — so the list lives where
    the adopt gate reviews it (ADR-0026). ``[]`` when absent or malformed, never a partial list."""
    raw = _table("vscode").get("extensions")
    if not isinstance(raw, list) or not all(isinstance(e, str) for e in raw):
        return []
    return [e for e in raw if isinstance(e, str)]


def _non_json_leaf(value: object, path: str) -> str | None:
    """The dotted path of the first value under ``value`` that JSON cannot carry, or ``None``.
    TOML has types JSON does not — dates, times, datetimes — and ``json.dumps`` meets them as a
    traceback, so they are refused at the read instead."""
    if value is None or isinstance(value, (str, bool, int)):
        return None
    if isinstance(
        value, float
    ):  # TOML has nan/inf; json.dumps emits NaN/Infinity, which is not JSON
        return None if math.isfinite(value) else path
    if isinstance(value, dict):
        for k, v in value.items():
            if (bad := _non_json_leaf(v, f"{path}.{k}" if path else str(k))) is not None:
                return bad
        return None
    if isinstance(value, list):
        for i, v in enumerate(value):
            if (bad := _non_json_leaf(v, f"{path}[{i}]")) is not None:
                return bad
        return None
    return path


def vscode_settings() -> dict:
    """``[vscode.settings]`` — VS Code settings ``fy code`` carries in the attached-container
    config, so Dev Containers applies them to the box's server (machine scope) on attach. Data,
    not code: settings can't execute, which is why this is a table and lifecycle hooks are not
    a key. Read from the ADOPTED copy like the extensions. ``{}`` when absent or not a table; a
    value JSON can't carry (a TOML date/time) is a config error, named by key."""
    raw = _table("vscode").get("settings")
    if not isinstance(raw, dict):
        return {}
    if (bad := _non_json_leaf(raw, "")) is not None:
        raise SystemExit(
            f"✗ [vscode.settings] {bad}: not a JSON value (a TOML date/time?) — the settings go "
            "into VS Code's JSON attached-container config, so only strings, numbers, booleans, "
            "arrays and tables can be carried."
        )
    return dict(raw)


def codex_enabled() -> bool:
    """True when the consumer declares a ``[codex]`` table — installs the OpenAI Codex CLI on
    box-up and mounts its persisted ``~/.codex`` (auth.json) volume. Absent ⇒ no Codex."""
    return _toml().get("codex") is not None


def codex_keyless() -> str:
    """``[codex].keyless`` — opt the box into KEYLESS Codex auth: NO real key in the box, the egress
    proxy injects the real ``OPENAI_API_KEY`` (held in ``host.env`` on the host) in flight, like the
    Claude/``[[inject]]`` injectors. Modes:

      - ``"api-key"`` (``true`` aliases it) — dummy ``OPENAI_API_KEY``; rewrite ``Authorization``
        with ``Bearer `` + the real key on ``api.openai.com``.
      - ``"chatgpt"`` — use your ChatGPT SUBSCRIPTION: the box holds a dummy ``~/.codex/auth.json``
        (far-future-exp JWT so it never refreshes), and the proxy injects the *current* access token
        (refreshed host-side from the host's real ``~/.codex/auth.json`` by the
        :mod:`~foldyard.plugins.codex_chatgpt_token` minter) onto Codex's paths on ``chatgpt.com``.

    Absent/false/unrecognised ⇒ ``""``, which a declared ``[codex]`` is refused with: there is no
    in-box login (ADR-0008, amended 2026-11-18; ``preflight.agent_issues``)."""
    raw = _table("codex").get("keyless")
    if raw is True or raw == "api-key":
        return "api-key"
    if raw == "chatgpt":
        return "chatgpt"
    return ""


def codex_system_prompt() -> str:
    """Inline box-orientation prompt ``fy codex`` prepends to the session. From
    ``[codex].system_prompt`` (""), the same key and the same job as :func:`claude_system_prompt` —
    only the delivery differs, because Codex has no ``--append-system-prompt``: it goes in as a
    DEVELOPER INSTRUCTION (``codex -c developer_instructions=…``, see ``box._codex_argv``)."""
    raw = _table("codex").get("system_prompt")
    return _with_private_note(str(raw) if isinstance(raw, str) else "")


def _with_private_note(prompt: str) -> str:
    """``prompt``, followed in a private setup by the note telling the agent so: foldyard's own
    words, so they follow the installed version rather than a copy in each config."""
    if not private():
        return prompt
    from . import privatecfg  # lazy: privatecfg reaches configpin, which imports this module

    return privatecfg.with_note(prompt)


def codex_config() -> dict:
    """``[codex.config]`` — config overrides ``fy codex`` passes as ``-c key=value``, the same job
    :func:`claude_settings` does for Claude and the same shape Codex's own ``~/.codex/config.toml``
    has, so a knob is written here exactly as you'd write it there::

        [codex.config]
        model_reasoning_summary = "auto"
        tui = { raw_output_mode = false }

    NESTED tables are fine: ``box._codex_overrides`` flattens them to Codex's dotted paths
    (``tui.raw_output_mode``), which override a single leaf rather than replacing the whole table.
    Empty/absent ⇒ ``{}`` (no ``-c`` beyond the prompt)."""
    raw = _table("codex").get("config")
    return raw if isinstance(raw, dict) else {}


def copilot_enabled() -> bool:
    """True when the consumer declares a ``[copilot]`` table — installs the GitHub Copilot CLI on
    box-up and mounts its persisted ``~/.copilot`` (settings, sessions) volume. Absent ⇒ no Copilot
    in the box. The table also needs ``keyless``: there is no in-box login."""
    return isinstance(_toml().get("copilot"), dict)


def copilot_keyless() -> str:
    """``[copilot].keyless`` — opt the box into KEYLESS Copilot auth: NO real token in the box, the
    egress proxy supplies the real one host-side, like the Claude/Codex/``[[inject]]`` injectors.
    Modes:

      - ``"api-key"`` (``true`` aliases it) — the recommended rung. A Copilot-ONLY fine-grained PAT
        (``github_pat_…``: personal-account resource owner, Account permissions → Copilot Requests,
        no repository access) is captured into ``host.env``; the box bakes a dummy
        ``COPILOT_GITHUB_TOKEN`` and the proxy rewrites ``Authorization`` with ``Bearer `` + that
        PAT on every Copilot API host (:data:`foldyard.keyless.COPILOT_KEYLESS_HOSTS`). Its scope is
        why an unpath-limited rule on ``api.github.com`` is fine here.
      - ``"oauth"`` — no paste and nothing stored: the packaged ``gh-cli`` minter runs `gh auth
        token` on your computer. That is your whole GitHub identity, so the ``on`` level is an
        emergency with a TTL and the ``api.github.com`` rule is limited to ``/copilot_internal/``.

    Classic ``ghp_`` PATs are refused by Copilot; ``gho_``/``ghu_`` pastes are refused at the
    capture prompt — use ``oauth`` for a token from `gh`. Absent/false/unrecognised ⇒ ``""``, which
    a declared ``[copilot]`` is refused with: there is no in-box login (ADR-0008, amended
    2026-11-18; ``preflight.agent_issues``)."""
    raw = _table("copilot").get("keyless")
    if raw is True or raw == "api-key":
        return "api-key"
    if raw == "oauth":
        return "oauth"
    return ""


# GitHub logins are alphanumeric or single hyphens, 1–39 chars, never starting/ending with a hyphen.
# Validating here keeps `--user` from being read as another `gh` flag when the minter forwards it.
_GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")


def copilot_oauth_user() -> str:
    """``[copilot].oauth_user`` — the github.com login whose host-side ``gh`` token the Copilot
    ``oauth`` rung mints. Optional: ``""`` (absent or empty) means the active github.com account,
    which the minter pins explicitly so a GHE default host can never win. Ignored by ``api-key``
    (and reported by preflight if set there). An invalid login reads as ``""`` and is reported by
    :func:`foldyard.preflight.issues` rather than silently ignoring the typo."""
    raw = _table("copilot").get("oauth_user")
    if not isinstance(raw, str):
        return ""
    login = raw.strip()
    return login if _GITHUB_LOGIN.fullmatch(login) else ""


def copilot_system_prompt() -> str:
    """Box-orientation prompt for a Copilot session. From ``[copilot].system_prompt`` (""), the same
    key and the same job as :func:`claude_system_prompt` — only the delivery differs, because the
    Copilot CLI has no ``--append-system-prompt`` and no ad-hoc config override: ``fy copilot``
    writes it to ``$COPILOT_HOME/instructions/foldyard.instructions.md``, one of the personal
    instruction sources the CLI loads for every session (see ``box._seed_copilot_instructions``)."""
    raw = _table("copilot").get("system_prompt")
    return str(raw) if isinstance(raw, str) else ""


# ── gcp-metadata plugin config ([plugins.gcp-metadata]) ────────────────────────────────


def _gcp_table() -> dict:
    plugins = _toml().get("plugins")
    table = plugins.get("gcp-metadata") if isinstance(plugins, dict) else None
    return table if isinstance(table, dict) else {}


def gcp_metadata_declared() -> bool:
    """True when the consumer declares ``[plugins.gcp-metadata]`` (even empty) — the opt-in that
    LOADS the gcp plugin (registry plan Step C). A generic repo that declares none never sees the
    gcp axis/daemon/box-wiring. The axis additionally self-gates on ``gcp_project`` (Step D)."""
    plugins = _toml().get("plugins")
    return isinstance(plugins, dict) and isinstance(plugins.get("gcp-metadata"), dict)


def gcp_project() -> str:
    """GCP project whose SAs the metadata-emulator minter impersonates. ``GCP_PROJECT``
    wins, then ``[plugins.gcp-metadata].project``, else empty (gcp modes need it set)."""
    return os.environ.get("GCP_PROJECT") or _gcp_table().get("project") or ""


def gcp_sa_labels() -> dict:
    """SA local-parts by role, e.g. ``{"app": "app-runtime", "box": "log-reader"}`` —
    from ``[plugins.gcp-metadata].sa_labels`` ({} if absent)."""
    labels = _gcp_table().get("sa_labels")
    return labels if isinstance(labels, dict) else {}


# ── the retired [plugins.github] table (ADR-0031) ──────────────────────────────────────


def _github_table_in(doc: dict) -> dict | None:
    plugins = doc.get("plugins")
    table = plugins.get("github") if isinstance(plugins, dict) else None
    return table if isinstance(table, dict) else None


def retired_github_table() -> dict | None:
    """``[plugins.github]`` if this checkout's resolved config still declares it (on the host, the
    ADOPTED copy — never the working tree), else None.

    The table was REMOVED, not deprecated (ADR-0031, a clean break like ADR-0023's ``[[inject]]
    minter``): GitHub is two ``[[inject]]`` kinds now, and nothing loads the table any more — so a
    config still carrying it has had its GitHub access go silently quiet. ``fy up`` refuses it
    (``preflight``), printing :func:`github_table_replacement`. A table only in the tree isn't
    looked for: the adopt gate shows it first, and refusing on the tree's say-so would let anything
    that can write the checkout block the operator's launch."""
    return _github_table_in(_toml())


def github_table_replacement(table: dict) -> str:
    """The ``[[inject]]`` rows that replace a ``[plugins.github]`` table, as TOML to paste —
    computed from the table's own values so the refusal is one paste from a working config. The
    App becomes a ``github-app`` row (its ``repo`` the one entry of ``repositories``, and the dummy
    ``GH_TOKEN`` the box used to get ambiently its ``box_env``); the old ``user`` level a COMMENTED
    ``gh-cli`` row, since that one is an opt-in emergency. ``permissions`` has no successor: the
    App installation's permissions are the scope now. A table without an App identity (an
    emergency-only consumer) gets the App row commented, with placeholders, so pasting the block
    never yields a row that fails to load."""
    app_id, installation_id = table.get("app_id"), table.get("installation_id")
    repo = table.get("repo")
    app = [
        "[[inject]]",
        'switch = "github"               # `fy mode github=on` (was github=app)',
        'kind = "github-app"',
        f"app_id = {json.dumps(str(app_id or '<the App' + chr(39) + 's id>'))}",
        f"installation_id = {json.dumps(str(installation_id or '<its installation id>'))}",
    ]
    if repo:
        app.append(f"repositories = [{json.dumps(str(repo))}]")
    app.append('box_env = { GH_TOKEN = "x" }')
    if not (app_id and installation_id):
        app = [f"# {line}" for line in app]
    user = [
        "# The old `user` level — your own gh token, push included; `on` expires by itself:",
        "# [[inject]]",
        '# switch = "github-user"         # `fy mode github-user=on` (was github=user)',
        '# kind = "gh-cli"',
        "# emergency = true",
        '# box_env = { GH_TOKEN = "x" }',
    ]
    return "\n".join([*app, "", *user]) + "\n"


def _overlay_path(raw: object) -> Path | None:
    """A configured compose-override value → an absolute Path (checkout-relative resolves
    against the repo root), or None when unset/empty."""
    if not raw:
        return None
    p = Path(str(raw)).expanduser()
    return p if p.is_absolute() else (repo_root() / p)


def overlays_declared() -> list[dict]:
    """The ``[[overlay]]`` array-of-tables — each entry ``{file, when, [env]}`` declaratively
    layers a compose overlay onto the ``-f`` chain when the mode matches ``when``. This is the
    config-only replacement for the per-plugin ``compose_overlays`` hooks: a consumer expresses
    WHICH overlay layers under WHICH posture entirely in ``foldyard.toml``, no plugin code. Entry
    order = ``-f`` order (later overrides earlier — the compose stacking discipline). Non-dict
    rows are ignored."""
    raw = _toml().get("overlay")
    return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []


def _when_matches(when: object, mode: dict) -> bool:
    """An ``[[overlay]]`` entry's ``when`` (a dict of ``axis = value`` or ``axis = [values]``)
    matches ``mode`` iff EVERY named axis holds one of its values — AND across keys, OR within a
    list. A missing/empty ``when`` always matches (an unconditional base overlay)."""
    if not when:
        return True
    if not isinstance(when, dict):
        return False
    for axis, expected in when.items():
        allowed = expected if isinstance(expected, list) else [expected]
        if mode.get(axis) not in allowed:
            return False
    return True


def when_matches(when: object, mode: dict) -> bool:
    """Public alias of :func:`_when_matches` — the SAME ``when`` semantics for every config table
    that gates on posture (``[[overlay]]``, ``[[secret]]``), so a consumer learns one rule."""
    return _when_matches(when, mode)


def secret_specs() -> list[dict]:
    """The ``[[secret]]`` array-of-tables — each entry declares a host-side secret a posture needs
    present in host.env: ``var`` (required), ``label``, ``how`` (the "where do I get this?" hint,
    PRINTED at the capture prompt and never executed), ``pattern`` (an fnmatch GLOB the value must
    match, with ``|``-separated whole-value alternatives allowed — still globs, not a regex, because
    this field is repo-controlled: see ``keyless.secret_ok``),
    ``base64`` (store encoded — host.env is single-line), ``when`` (posture gate, same semantics as
    ``[[overlay]]``). Absent/malformed ⇒ ``[]``; non-dict entries are skipped, and FIELD validation
    is the registry's (loud, at merge — see ``Registry.secrets``). See
    :class:`foldyard.plugins.Secret`."""
    raw = _toml().get("secret")
    if not isinstance(raw, list):
        return []
    return [dict(entry) for entry in raw if isinstance(entry, dict)]


def matching_overlays(mode: dict) -> list[Path]:
    """The ``[[overlay]]`` files whose ``when`` matches ``mode``, resolved to absolute paths in
    declaration (= ``-f``) order. Per entry the path is ``$<env>`` (when the entry names an ``env``
    escape-hatch var and it is set) else ``file``; a checkout-relative value resolves against the
    repo root. Unset/empty paths are skipped. The registry lays these down ahead of any overlay a
    plugin still adds programmatically (see :meth:`Registry.compose_overlays`)."""
    out: list[Path] = []
    for entry in overlays_declared():
        if not _when_matches(entry.get("when"), mode):
            continue
        env_var = entry.get("env")
        raw = (os.environ.get(env_var) if isinstance(env_var, str) else None) or entry.get("file")
        path = _overlay_path(raw)
        if path:
            out.append(path)
    return out


def requires_declared() -> list[dict]:
    """The ``[[require]]`` array-of-tables — each entry declares one cross-axis coherence
    requirement as consumer config: while ``axis`` sits at a rung in ``when``, ``needs`` must
    sit at a rung in ``accepts``. This is the config tier of :class:`~foldyard.plugins.Requires`
    (same evaluator, same semantics): a WIRING-dependent coupling — e.g. llm=record/live needs
    gcp=sa only because THIS consumer's ``[[overlay]]`` routes real LLM traffic through
    Vertex/ADC — lives here next to the overlays that cause it, and can reference config-defined
    axes (an ``[[inject]]`` credential) no plugin file could name. Intrinsic couplings stay
    in-code on the plugin's own :attr:`~foldyard.plugins.Switch.requires`. Non-dict rows are
    ignored (like ``[[overlay]]``); FIELD validation is the registry's (loud, at construction —
    see ``Registry.__init__``), since only it knows the loaded axes."""
    raw = _toml().get("require")
    return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []


def overlay_when_axes() -> set[str]:
    """Every axis name any ``[[overlay]]`` entry references in its ``when`` — an axis is "wired"
    (something actually layers on it) iff it appears here. A plugin self-gates an OPTIONAL axis on
    this: e.g. gcp's ``storage`` axis appears only when an overlay layers on ``storage=staging``,
    so a rung that would change nothing is never offered."""
    axes: set[str] = set()
    for entry in overlays_declared():
        when = entry.get("when")
        if isinstance(when, dict):
            axes.update(when)
    return axes


# ── auth0-sim plugin config ([plugins.auth0-sim]) ──────────────────────────────────────


def _auth0_sim_table() -> dict:
    plugins = _toml().get("plugins")
    table = plugins.get("auth0-sim") if isinstance(plugins, dict) else None
    return table if isinstance(table, dict) else {}


def auth0_sim_declared() -> bool:
    """True when the consumer declares ``[plugins.auth0-sim]`` (even empty) — the opt-in that
    LOADS the auth0-sim plugin (registry plan Step C), so a generic repo never gets a ``dump`` axis
    it can't back. The axis additionally self-gates on the same table (Step D)."""
    plugins = _toml().get("plugins")
    return isinstance(plugins, dict) and isinstance(plugins.get("auth0-sim"), dict)


def auth0_sim_dir() -> str:
    """Repo-relative dir holding the consumer's Auth0-simulator harness — its
    ``.certs-local/`` is where the mkcert localhost cert lands (the cert doctor checks read
    it). ``FOLDYARD_AUTH0_SIM_DIR`` wins, then ``[plugins.auth0-sim].sim_dir`` ("" if absent,
    which disables the cert checks)."""
    return os.environ.get("FOLDYARD_AUTH0_SIM_DIR") or _auth0_sim_table().get("sim_dir") or ""


def auth0_sim_container() -> str:
    """The simulator's compose-service / container suffix (full name = ``<prefix>-<suffix>``) —
    used to bounce it when serving a freshly-generated cert. ``FOLDYARD_AUTH0_SIM_CONTAINER``
    wins, then ``[plugins.auth0-sim].container``, default ``auth0-sim``."""
    return (
        os.environ.get("FOLDYARD_AUTH0_SIM_CONTAINER")
        or _auth0_sim_table().get("container")
        or "auth0-sim"
    )


# ── llm plugin config ([plugins.llm]) ────────────────────────────────────────────────


def llm_declared() -> bool:
    """True when the consumer declares ``[plugins.llm]`` (even empty) — the opt-in that LOADS
    the llm plugin (registry plan Step C), so a generic repo never gets an ``llm`` axis whose
    rungs change nothing."""
    plugins = _toml().get("plugins")
    return isinstance(plugins, dict) and isinstance(plugins.get("llm"), dict)


def fakecred_declared() -> bool:
    """True when the consumer declares ``[plugins.fakecred]`` (even empty) — the opt-in that
    LOADS the fake-credential TESTING plugin (docs/testing-modes.md): a zero-secret axis pair +
    fake minter + toggleable capability for exercising the whole mode/TTL/daemon/probe machinery
    on a real host without any real credential."""
    plugins = _toml().get("plugins")
    return isinstance(plugins, dict) and isinstance(plugins.get("fakecred"), dict)


def fakecred_port() -> int:
    """The fake minter's listen port: ``FAKECRED_PORT`` env wins, else the project band's
    headroom slot (band + 190) + the worktree offset FOLDED INTO the 10-port headroom. The real
    daemons get disjoint 90-port spans (ports.py); a testing daemon doesn't warrant widening the
    band, so two worktrees whose offsets collide mod 10 can collide here — the supervisor's
    port-conflict nag surfaces it, which is itself the machinery this plugin exists to
    exercise."""
    return _daemon_port_base("FAKECRED_PORT", 8290, 190) + (worktree_offset(active_worktree()) % 10)


def state_dir() -> Path:
    """The PROJECT-shared host state root, OUTSIDE the repo mount (ADR-0006 — nothing in the
    VM/box can escalate its own posture). Shared by every
    worktree: the one supervisor lock, the identity ``host.env``, and the egress allow-store all
    live here. Per-worktree POSTURE (mode, logs, mirror) lives under :func:`posture_dir`."""
    env = os.environ.get("FOLDYARD_STATE_DIR")
    return Path(env).expanduser().resolve() if env else Path.home() / ".foldyard" / project()


def posture_dir() -> Path:
    """The PER-WORKTREE posture state dir (ADR-0016 — posture state splits from
    identity state): ``<state_dir>/main`` for the primary checkout, ``<state_dir>/worktrees/<n>``
    for a worktree. So two worktrees on different branches hold different postures under the ONE
    supervisor — as they already have their own stack/box/ports. The supervisor binds each
    worktree's config and reads/writes here; the lock + ``host.env`` stay at :func:`state_dir`
    (identity is a machine fact, not a branch fact).

    Worktrees nest under ``worktrees/`` — NOT siblings of ``main`` — so a worktree literally NAMED
    ``main`` can't collide with the primary checkout's ``main/`` (that collision made a mode change
    to one silently change the other). The primary's label is ``main`` whatever BRANCH it has out:
    a positional name (the repo-root checkout), not a branch assertion."""
    wt = active_worktree()
    return state_dir() / ("main" if not wt else f"worktrees/{wt}")


def mode_file() -> Path:
    """This worktree's authoritative posture file. ``FOLDYARD_MODE_FILE`` wins; otherwise
    ``<posture_dir>/dev-mode.json``. LEGACY fallback (one-time, main only): a pre-per-worktree
    install kept this at ``<state_dir>/dev-mode.json`` — if the new per-worktree file doesn't exist
    yet but that legacy one does, keep using it, so a ``fy host`` upgrade doesn't silently reset the
    main checkout to offline. Worktrees always use the new path."""
    env = os.environ.get("FOLDYARD_MODE_FILE")
    if env:
        return Path(env).expanduser()
    new = posture_dir() / "dev-mode.json"
    if not new.exists() and not active_worktree():
        legacy = state_dir() / "dev-mode.json"
        if legacy.exists():
            return legacy
    return new


def stack_lapse_file() -> Path:
    """This worktree's record of a TTL lapse that changed what its stack should run: the levels
    that lapsed (``devmode.record_stack_lapse``, from the supervisor). `fy up`, a mode change's
    reconcile and `fy doctor` finding the stack in line drop it; `fy doctor` reads it here on your
    computer, and the box reads the copy :func:`foldyard.devmode.write_mirror` puts in the
    mirror."""
    return posture_dir() / "stack-lapse.json"


def applied_file() -> Path:
    """This worktree's record of what the supervisor has APPLIED — per switch, the level and the
    posture generation it took effect at, its daemon up and holding its settings
    (``supervisor.applied_record``). Written by the supervisor
    only; the box reads the copy :func:`foldyard.devmode.write_mirror` puts in the mirror, which
    is what a keyless launch waits on after a flip (``box._await_proxy``)."""
    return posture_dir() / "applied.json"


def host_env_file() -> Path:
    """The SHARED identity env (App IDs, PEM secret names) — one per project, not per worktree
    (the minters serving every branch read it). ``FOLDYARD_HOST_ENV`` wins, else
    ``<state_dir>/host.env``."""
    env = os.environ.get("FOLDYARD_HOST_ENV")
    return Path(env).expanduser() if env else state_dir() / "host.env"


def supervisor_log_file() -> Path:
    """The ONE supervisor's combined log — its stdout/stderr plus every child daemon's, teed by
    ``supervisor.tee_stdio_to_logfile``. PROJECT-shared (under :func:`state_dir`), NOT per-worktree:
    there's a single supervisor per project reconciling every worktree's daemons, so its own process
    log is a project fact. Keeping it here means the TUI's Mode pane finds the same file whichever
    worktree is in focus, and a bounce+relaunch from any worktree keeps appending to it instead of
    the log hopping between per-worktree dirs. (The per-daemon JSONLs — ``egress.jsonl`` /
    ``gcp-minter.jsonl`` — stay per-worktree under :func:`log_dir`.) ``FOLDYARD_SUPERVISOR_LOG``
    wins, else ``<state_dir>/host-supervisor.log``."""
    env = os.environ.get("FOLDYARD_SUPERVISOR_LOG")
    return Path(env).expanduser().resolve() if env else state_dir() / "host-supervisor.log"


def tui_log_file() -> Path:
    """What `fy tui` reported and would otherwise lose with its toast: each warning and error, and
    the traceback of each exception the TUI caught (``tui._record``). PROJECT-shared beside
    :func:`supervisor_log_file`, since one TUI shows every worktree. ``<state_dir>/tui.log``."""
    return state_dir() / "tui.log"


def heartbeat_file() -> Path:
    """The supervisor's PROJECT-shared liveness stamp: it writes the current time here once per
    reconcile tick, and the launch paths (`fy up`, `fy host`) read its age to tell a healthy holder
    from a wedged one (``supervisor._holder_stale_reason``). Project-level, deliberately NOT a
    per-worktree ``.dev-mode.json`` mirror: the one supervisor only refreshes a worktree's mirror
    while THAT worktree's box is up, so a down/just-created worktree has a legitimately stale mirror
    — reading it as the liveness signal made a fresh `fy up` bounce a perfectly healthy supervisor.
    ``FOLDYARD_HEARTBEAT_FILE`` wins, else ``<state_dir>/host-supervisor.heartbeat``."""
    env = os.environ.get("FOLDYARD_HEARTBEAT_FILE")
    return Path(env).expanduser() if env else state_dir() / "host-supervisor.heartbeat"


def capabilities_file() -> Path:
    """The supervisor's PROJECT-shared capability-probe results (plugin
    ``capability_probes`` — "does the credential chain this posture promises actually work
    right now?"). Written once per tick when a probe ran, read by ``fy mode``/``fy state`` on
    the host (box sessions read the copy stamped into their mirror). Observed state only —
    nothing grants or blocks based on it. ``FOLDYARD_CAPABILITIES_FILE`` wins, else
    ``<state_dir>/capabilities.json``."""
    env = os.environ.get("FOLDYARD_CAPABILITIES_FILE")
    return Path(env).expanduser() if env else state_dir() / "capabilities.json"


def credential_scopes_file() -> Path:
    """What each credential was last OBSERVED to grant (:mod:`foldyard.credscope`, ADR-0031): kept
    by the supervisor's probes, read OFFLINE by `fy config widenings` and `fy mode`. Unlike
    :func:`capabilities_file` it outlives the switch going off — a latent credential's scope is
    still worth showing. ``FOLDYARD_CREDENTIAL_SCOPES_FILE`` wins, else
    ``<state_dir>/credential-scopes.json``."""
    env = os.environ.get("FOLDYARD_CREDENTIAL_SCOPES_FILE")
    return Path(env).expanduser() if env else state_dir() / "credential-scopes.json"


def blocked_daemons_file() -> Path:
    """The supervisor's PROJECT-shared record of the daemons a spawn gate is holding back —
    ``{name: {reason, since}}`` — the gate's own fix (missing host.env key, a foreign listener
    on the port, exec failure), which used to live only in the supervisor log's nag while every
    posture surface probed the port itself and said "run `fy host`". Rewritten each tick; read
    by ``devmode.daemon_status`` on the host, and only while the supervisor's heartbeat is fresh
    (a dead supervisor's claim is no claim). ``FOLDYARD_BLOCKED_DAEMONS_FILE`` wins, else
    ``<state_dir>/blocked-daemons.json``."""
    env = os.environ.get("FOLDYARD_BLOCKED_DAEMONS_FILE")
    return Path(env).expanduser() if env else state_dir() / "blocked-daemons.json"


def supervisor_ready_file() -> Path:
    """The supervisor's PROJECT-shared readiness record, rewritten each tick: its pid, the
    worktrees it served and every job's state (``up`` · ``starting`` · ``blocked`` · ``failing``)
    — what the launch paths wait on before anything uses a job (``supervisor.await_ready``).
    ``FOLDYARD_SUPERVISOR_READY_FILE`` wins, else ``<state_dir>/supervisor-ready.json``."""
    env = os.environ.get("FOLDYARD_SUPERVISOR_READY_FILE")
    return Path(env).expanduser() if env else state_dir() / "supervisor-ready.json"


def launches_dir() -> Path:
    """One marker per host launch in progress (``<pid>.json``: the worktree it brings up), so the
    supervisor serves that worktree before its box exists. Host state, outside the mount — the box
    can't widen what the supervisor reconciles. ``FOLDYARD_LAUNCHES_DIR`` wins, else
    ``<state_dir>/launches``."""
    env = os.environ.get("FOLDYARD_LAUNCHES_DIR")
    return Path(env).expanduser() if env else state_dir() / "launches"


def _host_table() -> dict:
    """The optional ``[host]`` table — host-side supervisor behaviour knobs."""
    raw = _toml().get("host")
    return raw if isinstance(raw, dict) else {}


def host_notifications() -> bool:
    """Should the supervisor post macOS notifications on capability transitions (a credential
    chain lapsing or healing)? Default ON — the push surface exists precisely for the operator
    who is in a browser/editor when the 12h PAM grant expires, not watching ``fy host``.
    ``[host] notifications = false`` opts out."""
    raw = _host_table().get("notifications")
    return True if raw is None else bool(raw)


def resnapshot_on_capability() -> dict[str, list[str]]:
    """``[resnapshot_on_capability]``: axis → compose services the supervisor recreates when that
    axis's capability probe flips failing→ok (mode-state consolidation proposal C). For a service
    that snapshots credentials ONCE at boot (a startup secret fetch frozen into import-time
    state), a healed chain is useless until it reboots — the recreate re-runs the boot fetch under
    the recovered capability AND the current posture (``stack.recreate_services``). Malformed
    entries are dropped, never raised: this is read on the supervisor tick."""
    raw = _toml().get("resnapshot_on_capability")
    if not isinstance(raw, dict):
        return {}
    return {
        axis: [str(s) for s in services]
        for axis, services in raw.items()
        if isinstance(services, list) and services
    }


def clock_offset_file() -> Path:
    """TESTING aid: seconds added to :func:`foldyard.devmode.now` (``fy clock``), so TTL
    machinery — expiry, auto-revert, the settle cascade — can be exercised live without
    waiting hours or touching the system clock. Host-side state (outside the repo mount), so
    nothing in the box can skew the host's view of time. Absent = no skew (the normal state).
    ``FOLDYARD_CLOCK_OFFSET`` (env, seconds) wins over the file for one-shot test runs."""
    return state_dir() / "clock-offset"


def allow_store_file() -> Path:
    """Authoritative live egress grants (once / until-restart), in the host home OUTSIDE the repo
    mount — so nothing in the box can grant its own egress (mirrors :func:`mode_file`)."""
    env = os.environ.get("FOLDYARD_ALLOW_STORE")
    return Path(env).expanduser() if env else state_dir() / "allow-store.json"


def allow_effective_file() -> Path:
    """The resolved effective allowlist the egress proxy daemon re-reads per request: the
    allow-store's live grants (once / session / permanent), expired entries dropped — repo config
    contributes nothing (a ``[proxy] allow`` list is IGNORED; grants are host-owned, see
    :mod:`foldyard.allowlist`). Written by the host; read by the standalone proxy addon (which
    can't import foldyard) via ``ALLOW_FILE``."""
    env = os.environ.get("FOLDYARD_ALLOW_FILE")
    return Path(env).expanduser() if env else state_dir() / "allow-effective.json"


def build_tokens_file() -> Path:
    """The live image-build secrets, as SHA-256 hashes → expiry (see :mod:`foldyard.buildgate`):
    what unlocks build-scoped grants at the proxy. Written by the host; read by the proxy addon via
    ``BUILD_TOKENS_FILE``. ``FOLDYARD_BUILD_TOKENS`` wins."""
    env = os.environ.get("FOLDYARD_BUILD_TOKENS")
    return Path(env).expanduser() if env else state_dir() / "build-tokens.json"


def forwarder_key_file() -> Path:
    """The attributing forwarder's HMAC key (ADR-0034, :mod:`foldyard.forwarder`): host-kept,
    project-wide (one VM per project), embedded root-only into the guest by the forwarder's boot
    script, and read by the proxy addon by PATH from its live settings — never from its env."""
    return state_dir() / "forwarder.key"


def log_dir() -> Path:
    """This worktree's host-daemon logs (egress proxy, gcp minter, supervisor). Per-worktree so
    each branch's proxy listener logs separately. ``FOLDYARD_LOG_DIR`` wins, else
    ``<posture_dir>/logs``."""
    env = os.environ.get("FOLDYARD_LOG_DIR")
    return Path(env).expanduser().resolve() if env else posture_dir() / "logs"


def main_log_dir() -> Path:
    """The MAIN checkout's host-daemon logs, from any worktree: where the main proxy listener
    writes, which is the one image builds reach (building isn't per-worktree). Same override as
    :func:`log_dir`."""
    env = os.environ.get("FOLDYARD_LOG_DIR")
    return Path(env).expanduser().resolve() if env else state_dir() / "main" / "logs"


# How many bytes to read from the END of each (rotated) JSONL log when a TUI panel tails it.
# The panels show at most a few hundred recent lines; at ~150–250 B/line this tail comfortably
# covers >1000 lines, so we never re-read the whole multi-MB (decrypted, per-request) file just
# to slice the last N. Overridable for tests / very wide lines.
LOG_TAIL_BYTES = int(os.environ.get("FOLDYARD_LOG_TAIL_BYTES", str(256 * 1024)))


def _tail_lines(path: Path, max_bytes: int) -> list[str]:
    """The trailing non-blank lines of ``path``, reading at most ``max_bytes`` from its end (so a
    huge log isn't fully read). The first line of a mid-file read is likely partial, so it's
    dropped when we didn't start at byte 0."""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - max_bytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # partial first line from seeking into the middle of a record
    return [ln for ln in lines if ln.strip()]


def rotated_logs(log: Path) -> list[Path]:
    """The dated backups of ``log`` (``<stem>.<UTC-stamp><suffix>``, e.g.
    ``egress-proxy.20260616T141530Z.jsonl``), oldest→newest. The stamp is a sortable basic-ISO time,
    so lexical sort is chronological. The live ``<stem><suffix>`` (one dot) is never matched."""
    try:
        return sorted(log.parent.glob(f"{log.stem}.*{log.suffix}"))
    except OSError:
        return []


def tail_jsonl(log: Path, limit: int) -> list[dict]:
    """The last ``limit`` parsed JSON objects across the live log + its dated backups (see
    :func:`rotated_logs`), oldest→newest. Reads only the TAIL of each file (see
    :data:`LOG_TAIL_BYTES`) and parses at most ``limit`` lines, so the per-tick cost is bounded no
    matter how big the log has grown — the fix for the TUI panels re-parsing a multi-MB capture log
    every second. Backups are only touched when the live file is short (e.g. just after a
    rotation). Malformed lines are skipped. Shared by the proxy + gcp panels so they can't drift."""
    lines = _tail_lines(log, LOG_TAIL_BYTES)
    if len(lines) < limit:  # live file short → prepend dated backups, newest first, until enough
        for backup in reversed(rotated_logs(log)):
            lines = _tail_lines(backup, LOG_TAIL_BYTES) + lines
            if len(lines) >= limit:
                break
    out: list[dict] = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def mirror_file() -> Path:
    """The read-only, gitignored posture mirror the box sees (informational; the host
    daemons remain the enforcement point). Lives in the dev-VM dir on the shared
    mount so box sessions can read it."""
    return dev_vm_dir() / ".dev-mode.json"
