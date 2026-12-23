"""``foldyard init`` — scaffold a ``foldyard.toml`` for a new project (ADR-0013).

One writer (:func:`render`) emits a single, opinionated starter: a LOCKED-DOWN, stack-less
Lima dev box you can safely build and poke, with the agents and the full feature set present
but COMMENTED — so a first run is safe, and growing the config is uncommenting, in the order
the file itself teaches. There is deliberately no interactive wizard: the template is the guide.
Only the project name + VM sizing are parameterised (typer flags), plus ``--with``, which writes
named blocks already uncommented; everything else is the same curated boilerplate every project
starts from.

A second writer (:func:`render_local`) emits ``foldyard.local.toml.example``, the committed
template for the gitignored per-developer overlay. It ships WITH the scaffold rather than being
something each project reinvents, because the overlay is where two things belong that the shared
file structurally can't hold: personal posture (whose Claude/Codex subscription, how big this
laptop is), and ``disabled = true`` — the only way to opt OUT of a block the team committed.

Stdlib only — a host command that stays import-light like the rest of the CLI. The machine is
auto-init'd on the first ``foldyard box up`` (``machine.ensure``), so the flow is
``foldyard init … && foldyard box up``.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from . import compat, mountwrite

# config defaults mirrored here so `init` writes the SAME numbers foldyard would otherwise
# fall back to (config.machine_resources defaults: cpus=4, memory=8192 MiB, disk=60 GiB).
DEFAULT_CPUS = 4
DEFAULT_MEMORY_MIB = 8192
DEFAULT_DISK_GIB = 60

# Box/host-generated files foldyard writes NEXT TO this config — the VM-visible staging dirs
# (proxy CA, Claude transcripts, staged foldyard/gcp assets) regenerated on box-up/`fy up`, and
# the `.dev-mode.json` posture mirror the host drops in `dev_vm_dir()` (default: the repo root).
# None are ever committed. `init` fences them into the consumer's .gitignore under these
# sentinels so a re-run refreshes the block in place instead of appending a duplicate.
# (Consumer-declared artifacts — `[project].ensure_dirs`, auth0-sim .certs-local/ — are NOT
# here: a bare scaffolded box never generates them and their paths are the consumer's to
# choose, so the consumer's own .gitignore covers them.)
GITIGNORE_BEGIN = "# >>> foldyard (managed) — do not edit inside this block >>>"
GITIGNORE_END = "# <<< foldyard (managed) <<<"
GITIGNORE_ENTRIES = (
    ".devbox-ca/",
    ".devbox-claude/",
    ".devbox-codex/",
    ".devbox-copilot/",
    ".devbox-foldyard/",
    ".dev-mode.json",
    # The per-developer overlay itself. It holds each person's keyless credential CHOICE (never a
    # secret — those live in the host's ~/.foldyard) and their `disabled` opt-outs, and it WINS the
    # merge, so committing one silently re-points everyone else's posture. Recursive so a worktree's
    # copy is ignored too; the committed `.example` beside it is what the team shares.
    "**/foldyard.local.toml",
    # Not written by foldyard: where an agent's own worktree tool makes one in a box (Claude Code's
    # default), inside the checkout so its path is the same on both sides (docs/git.md).
    ".claude/worktrees/",
)

# The template `init` writes beside the config — committed, unlike what it's a template FOR.
LOCAL_EXAMPLE = "foldyard.local.toml.example"

# The commented blocks `fy init --with` can write ACTIVE: only those that work exactly as the
# scaffold writes them. [[inject]] needs your App's ids and [box].image a Dockerfile, so an active
# copy of either would be a config that fails, not a shortcut.
BLOCKS = ("claude", "codex", "copilot", "vscode")


def parse_blocks(values: list[str]) -> frozenset[str]:
    """``--with`` values (repeated and/or comma-separated) as a set of :data:`BLOCKS`. Raises
    ``ValueError`` naming every unknown one."""
    names = {n.strip() for v in values for n in v.split(",") if n.strip()}
    if unknown := sorted(names - set(BLOCKS)):
        named = ", ".join(map(repr, unknown))
        raise ValueError(f"--with: no block {named} — one of {', '.join(BLOCKS)}")
    return frozenset(names)


def _running_version() -> str:
    """The foldyard doing the scaffolding — what the file it writes is written FOR."""
    from . import __version__

    return __version__


@dataclass
class InitOptions:
    name: str
    cpus: int = DEFAULT_CPUS
    memory_mib: int = DEFAULT_MEMORY_MIB
    disk_gib: int = DEFAULT_DISK_GIB
    #: The version stamped as the scaffold's floor. Defaults to the ``fy`` running `init`;
    #: a field rather than a lookup inside :func:`render` so the writer stays pure + testable.
    version: str = field(default_factory=_running_version)
    #: The :data:`BLOCKS` written ACTIVE instead of commented (``fy init --with``).
    blocks: frozenset[str] = frozenset()
    #: ``[project] private = true``: the project doesn't use foldyard (``fy init --private``).
    private: bool = False


#: Stand-in for an unorderable running version in the file's EXAMPLE lines (the commented
#: recommendation, the reasons-ledger key). A real number rather than a `"…"` placeholder or the
#: unorderable string itself: these lines are meant to be uncommented VERBATIM, and a version
#: :func:`foldyard.compat._parse` refuses is silently inert once they are — which is the exact
#: failure this file's floor exists to prevent.
_EXAMPLE_VERSION = "0.1.0"


def _orderable(version: str) -> str:
    """``version`` if compat can order it, else :data:`_EXAMPLE_VERSION`."""
    return version if compat._parse(version) is not None else _EXAMPLE_VERSION


def _version_lines(version: str) -> list[str]:
    """The declared version window for a freshly scaffolded repo (:mod:`foldyard.compat`).

    The floor is stamped with the ``fy`` that WROTE the file, which is the only version the
    scaffold is known to be right for — and the honest starting point for a key whose whole job is
    to be raised, in the same commit, by whatever later adds a setting an older ``fy`` can't
    honour. It matters more than it looks: ``config`` reads the TOML with ``.get()`` and no schema,
    so an old ``fy`` against a newer ``foldyard.toml`` doesn't fail — it ignores the keys it
    doesn't know and does the old thing, silently. A floor is the only thing that turns that into
    an error, and a floor nobody wrote is a floor of zero.

    The recommendation + the reasons ledger ship COMMENTED, like the rest of the file: they are
    about a project's history with the tool, which a repo on day one has none of.

    When the running version can't be ordered (``0+unknown`` from a bare source-tree import, or a
    local build — :func:`foldyard.compat._parse` returns None for both), the key is written
    COMMENTED. A floor foldyard itself would ignore reads as protection and is none, and guessing
    a number from a build that won't say what it contains is worse than leaving the line to a
    human."""
    known = compat._parse(version) is not None
    lines = [
        "# The foldyard this file was written for, as a FLOOR — `fy` REFUSES to run in this",
        "# checkout below it. Not fussiness: an older fy doesn't fail on config it doesn't",
        "# understand, it ignores those keys silently and does the old thing. Raise this in the",
        "# same commit as any setting that needs a newer fy, and the two can never come apart.",
    ]
    if known:
        lines.append(f'min_foldyard_version = "{version}"')
    else:
        lines += [
            f"# (fy could not tell its own version here — it reported {version!r} — so this is",
            "#  left commented rather than stamped with a number that means nothing. Replace the",
            "#  example below with the oldest fy this repo should accept.)",
            f'# min_foldyard_version = "{_EXAMPLE_VERSION}"',
        ]
    shown = _orderable(version)
    lines += [
        f'# recommended_foldyard_version = "{shown}"   # a NUDGE, never a block: printed on',
        "#                     # `fy up` / `fy box up` / `fy host restart` when you're behind it. Raise it",
        "#                     # for a version worth having; leave the floor for one you must have.",
    ]
    return lines


def _slug(name: str) -> str:
    """A safe container/volume/network prefix from a project name (lowercase, alnum + ``-``)."""
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "project"


#: The agent prompt the scaffold offers, as written COMMENTED (`system_prompt = """` … `"""`):
#: [claude]'s, and — only when ``--with codex`` / ``--with copilot`` writes it active — the
#: variant for that agent too.
_AGENT_PROMPT = [
    '# system_prompt = """',
    "# You are root in this project's foldyard dev box, started by `fy claude` with permission",
    "# prompts skipped. Orientation, so you don't have to re-derive it:",
    "#",
    "# The isolation is REAL but this is not a locked-down shell. `DOCKER_HOST`/`CONTAINER_HOST` are",
    "# preset and you have FULL engine access through them — `docker`/`podman` run/exec/build,",
    "# compose, the lot. What bounds you is the machine underneath: a ROOTLESS VM that mounts",
    "# ONLY this repo, with a VM firewall whose sole way out is the allowlisting proxy on the",
    "# user's computer. So the blast radius is this repo plus this project's containers — never",
    "# that computer. Prove it any time with `fy verify` (expect ALL PASS).",
    "#",
    "# `fy` works in here for the read and box verbs: `fy verify`, `fy box shell|ps`, and",
    "# `fy mode` to SEE the credential mode — the mode is SET on the user's computer, not in",
    "# here, and so are egress grants. A second checkout beside this one is `fy worktree add <name>`,",
    "# then `WORKTREE=<name> fy <verb>`.",
    "#",
    "# Git: read and commit locally, but you CANNOT push — no credential in here reaches the",
    "# origin, by design. The user pushes from their computer.",
    "#",
    "# Egress that fails is the allowlist doing its job, not a bug to route around. Report the",
    "# blocked hostname and ask the user to `fy allow add <hostname>`; the grant store",
    "# lives outside this box, out of your reach.",
    "#",
    "# You may not be alone: several sessions can attach to this one box and checkout. You run",
    "# as root, so files you create land root-owned.",
    "#",
    "# Depth on demand, both version-matched to the foldyard running here — never a web search",
    "# or a clone of the project, which would describe a different version: the `foldyard`",
    "# SKILL in .claude/skills/ (the model — modes, egress, why a change didn't take), and",
    "# `fy docs` for the manual (`fy docs` lists topics; `fy docs modes`, `fy docs adr-0007`).",
    '# """',
]


def _codex_prompt() -> list[str]:
    """[claude]'s prompt for a Codex session: its own launcher, and the skill as a FILE —
    Codex doesn't discover .claude/skills/, but it can read what `fy skill install` put there."""
    swaps = {
        "`fy claude`": "`fy codex`",
        "SKILL in .claude/skills/ (the model — modes": "SKILL, .claude/skills/foldyard/SKILL.md (modes",
    }
    out = list(_AGENT_PROMPT)
    for old, new in swaps.items():
        (i,) = [n for n, ln in enumerate(out) if old in ln]  # exactly one, or the prompt moved
        out[i] = out[i].replace(old, new)
    return out


def _copilot_prompt() -> list[str]:
    """[claude]'s prompt for a Copilot session. Only the launcher changes: Copilot discovers the
    same ``.claude/skills/`` directory (``copilot skill list`` says so), so the skill paragraph
    stays true as written."""
    out = list(_AGENT_PROMPT)
    (i,) = [n for n, ln in enumerate(out) if "`fy claude`" in ln]  # exactly one, or it moved
    out[i] = out[i].replace("`fy claude`", "`fy copilot`")
    return out


# The blocks `fy init --with <name>` can write ACTIVE (BLOCKS), each as written COMMENTED.
_CLAUDE = [
    "# [claude]",
    '# keyless = "oauth"      # Bearer on api.anthropic.com ← `claude setup-token` on your computer',
    '# # keyless = "api-key"  # x-api-key on api.anthropic.com ← from console.anthropic.com',
    "# # (on your own, keyless is fine here; on a team, put it in foldyard.local.toml — which",
    "# #  subscription you pay for is personal, and a shared one prompts every colleague)",
    *_AGENT_PROMPT,
]

_CODEX = [
    "# [codex]",
    '# keyless = "api-key"    # Authorization: Bearer ← OPENAI_API_KEY (captured to host.env)',
    '# # keyless = "chatgpt"  # ChatGPT subscription: a token service refreshes ~/.codex/auth.json',
    '# system_prompt = """…"""   # same key + same job as [claude]\'s above (paste that one);',
    "#                          # Codex takes it as a developer instruction, not a system prompt",
]

_COPILOT = [
    "# [copilot]",
    '# keyless = "api-key"  # experimental: Copilot-only fine-grained PAT (Copilot Requests only)',
    '# keyless = "oauth"    # experimental: your gh token, timed emergency switch (no paste)',
    '# system_prompt = """…"""   # same key + same job as [claude]\'s above (paste that one);',
    "#                          # written to $COPILOT_HOME/instructions/ as a personal",
    "#                          # instructions file — the CLI has no prompt flag",
]

_VSCODE = [
    "# [vscode]",
    '# extensions = ["anthropic.claude-code"]',
    "# [vscode.settings]",
    '# "remote.autoForwardPorts" = false',
]


def _activate(lines: list[str]) -> list[str]:
    """``lines`` with ONE comment level stripped — what a user gets by uncommenting them: a
    ``# # …`` guidance line survives as a plain TOML comment, the template's own convention."""
    return [ln.removeprefix("# ") if ln.startswith("# ") else ln.removeprefix("#") for ln in lines]


def _block(lines: list[str], active: bool) -> list[str]:
    return _activate(lines) if active else lines


def _codex(active: bool) -> list[str]:
    """[codex], which can't simply be uncommented: its commented ``system_prompt`` is a ``"…"``
    placeholder pointing at [claude]'s, and an ACTIVE one would orient the agent with an ellipsis.
    So the active block carries the prompt itself."""
    if not active:
        return _CODEX
    return [
        *_activate(_CODEX[:3]),
        "# [claude]'s prompt, told it's Codex: Codex takes it as a developer instruction, not a",
        "# system prompt.",
        *_activate(_codex_prompt()),
    ]


def _copilot(active: bool) -> list[str]:
    """[copilot], same treatment as [codex]: the active block carries the prompt itself instead of
    the ``"…"`` placeholder."""
    if not active:
        return _COPILOT
    return [
        *_activate(_COPILOT[:2]),
        "# [claude]'s prompt, told it's Copilot: it lands in $COPILOT_HOME/instructions/, so the",
        "# CLI loads it for every session in this box.",
        *_activate(_copilot_prompt()),
    ]


def _step_two(agents: list[str]) -> list[str]:
    """The header's step 2: uncomment an agent and recreate the box — or, when ``--with`` already
    declared one, just turn it on, since the first ``fy box up`` creates the box with it."""
    if not agents:
        return [
            "#   2. Uncomment ONE agent ([claude], [codex] or [copilot]), `fy config adopt`, then",
            "#      `fy box recreate` — the agent is installed when the box is CREATED, so a",
            "#      running box won't pick it up (with `keyless`, then `fy mode claude=on`,",
            "#      `codex=on` or `copilot=on`). Now an AI agent runs INSIDE the safe sandbox (it",
            "#      offers that agent's install hosts the same way). Use it to work out the rest",
            "#      of this config with you.",
        ]
    one = len(agents) == 1
    return [
        f"#   2. {'The agent' if one else 'Each agent'} below is ALREADY declared (`fy init --with`),"
        " so the first `fy box up`",
        "#      installs it, offers its install hosts and asks once (hidden) for its credential.",
        "#      Then turn its switch on and start it — an AI agent INSIDE the safe sandbox. Use it",
        "#      to work out the rest of this config with you:",
        *(f"#          fy mode {a}=on && fy {a}" for a in agents),
    ]


def render(opts: InitOptions) -> str:
    """The commented ``foldyard.toml`` body for ``opts``. Pure — easy to unit-test.

    The output is ACTIVE for a box-only lima+wall+proxy dev box, and COMMENTED for everything a
    project grows into (agents, then a stack + the rest). The header spells out the intended
    order so the file bootstraps itself.

    Credential switches ship COMMENTED like the rest — the keyless agents, and the two GitHub
    ``[[inject]]`` rows (an App token, and your own as an emergency switch): which credentials a
    project may use, and what its switches are called, is a team decision, so it belongs in the
    shared file, and a declared row is off until someone turns it on.

    Deliberately ABSENT (documented in docs/configuration.md instead): ``[[overlay]]`` and
    ``[[require]]`` — they couple the mode to a stack, and a scaffold has none yet. If a
    stack/overlay section is ever added here, ``[[require]]`` must ride along with it (they're one
    tier: an overlay creates the coupling a require declares); until then the onboarding pathway
    is the example consumer + compose-overlays.md's worked example."""
    prefix = _slug(opts.name)
    lines = [
        f"# foldyard config — {opts.name}",
        "# Generated by `foldyard init`. This starts as a LOCKED-DOWN, stack-less dev box you can",
        "# safely build and poke — then you GROW it by uncommenting, in this order:",
        "#   1. `fy box up` then `fy box shell` — a rootless Lima VM with ONLY this repo mounted, no",
        "#      push credential, and a firewall whose one way out is the allowlisting proxy on your",
        "#      computer. `fy verify` proves the isolation. The first `fy box up` starts the",
        "#      allowlist LEARNING for an hour: setup isn't refused, every host it would have refused",
        "#      is recorded, and then it ENFORCES by itself. `fy allow learn` grants what it saw in",
        "#      one reviewed batch ([proxy] below).",
        *_step_two([a for a in ("claude", "codex", "copilot") if a in opts.blocks]),
        "#   3. Uncomment a stack + the features at the bottom as the project needs them. Box",
        "#      settings are create-time too: adopt, then `fy box recreate`.",
        "# Resolution everywhere: explicit env var wins → foldyard.local.toml (gitignored,",
        "# per-developer overrides) → this file → built-in default. Keep what's PERSONAL out of",
        "# here: which agent subscription you pay for, how big your VM is, a pinned worktree port.",
        "# Those go in each developer's own copy of foldyard.local.toml.example (written beside this",
        "# file), which can also switch a block below OFF for one person with `disabled = true`.",
        "",
        "[project]",
        *(
            [
                "# Private to this clone: the project itself doesn't use foldyard, so git never",
                "# sees foldyard's files here (`fy docs private-config`).",
                "private = true",
            ]
            if opts.private
            else []
        ),
        # json.dumps escapes quotes/backslashes/control chars — JSON string syntax is valid
        # TOML basic-string syntax, so any name round-trips instead of breaking the parse.
        f"name = {json.dumps(opts.name)}",
        "# Container/volume/network name prefix (a worktree appends `-<name>`).",
        f'prefix = "{prefix}"',
        *_version_lines(opts.version),
        "# A compose stack to drive alongside the box — uncomment when you have one (step 3), add",
        "# its host ports under [ports] below and its service names to [proxy] no_proxy, and",
        "# extend [claude].system_prompt with the stack paragraph parked beside it (an agent that",
        "# knows the box but not the stack is half-lost).",
        '#   app = "app"                # the app service (fy shell target)',
        '#   app_port = "WEB_PORT"      # [ports] key shown in the TUI + opened by `fy open`',
        '#   compose = ["compose.yml"]  # compose files in -f order, relative to this dir',
        '#   worktree_init = "scripts/worktree-init.sh"  # copies gitignored files (.env…) into',
        "#                              # each new worktree; runs in a container, never on your computer",
        "# Why this repo wanted each foldyard it adopted. Both version messages list the entries",
        "# between the fy you have and the one you're being pointed at, so an upgrade prompt says",
        "# what you'd GAIN. A sub-table, so it must stay last in [project]:",
        "# [project.foldyard_version_reasons]",
        f'# "{_orderable(opts.version)}" = "the version this project started on"',
        "",
        "[machine]",
        "# A rootless Lima VM that mounts ONLY this repo, with the VM firewall on by default:",
        "# fail-closed, so the box's only way out is the allowlisting proxy on your",
        "# computer (below). Sizing applies at FIRST creation; to resize later:",
        "# `foldyard machine recreate`.",
        "#   firewall = false      # lima without the VM firewall: the box uses the proxy, but",
        "#                         # nothing stops a process that ignores it (cooperative only)",
        "#   host_firewall = true  # Linux: enforce the same firewall on your computer too",
        "#                         # (nftables; you install it once — `fy machine host-firewall`",
        "#                         # prints the steps). Only if every developer is on Linux: fy",
        "#                         # refuses to start where it can't (macOS, stock WSL2)",
        '#   runtime = "gvisor"    # (experimental) the box (and what it creates) under gVisor\'s',
        "#                         # userspace kernel: a kernel-exploit layer; ~1.2x on a test",
        "#                         # suite; edits from your computer need dev-server polling",
        '#   vmtype = "vz"         # the hypervisor, fixed when the VM is created. Unset, each',
        "#                         # computer gets the best it has: vz on macOS, qemu on Linux",
        "#                         # and WSL2. Name one only if every developer's computer has it",
        "firewall = true",
        f'name = "{prefix}"',
        f"cpus = {opts.cpus}",
        f"memory_mib = {opts.memory_mib}   # MiB — any whole number",
        f"disk_gib = {opts.disk_gib}",
        "",
        "# Egress proxy. Declaring [proxy] routes the box's egress through the proxy on your",
        "# computer — REQUIRED by the VM firewall (which otherwise leaves the box with no way out).",
        "# It decrypts and logs every request (the `passthrough` hosts aside).",
        '# `enforce = "learn"` starts the allowlist OBSERVING on the first `fy box up`/`fy up` for',
        "# an hour — nothing refused, every host it would refuse recorded — then ENFORCING, by",
        "# itself (it can't be left open by mistake):",
        "#     fy allow learn                        # review what it recorded, grant it in one go",
        "#     fy allow enforce learn --for 30m      # learn again, e.g. for a new dependency",
        "#     fy allow enforce on                   # enforce now",
        "# (`enforce = true` enforces from the first run instead; the recommendations below",
        "# are then how the box still builds — you're offered them before the first build.)",
        "# Grants are deliberately NOT config: they live in the allow-store on your computer,",
        "# outside the repo mount, so the box can't widen its own allowlist by editing a file it",
        "# can write. Blocked hosts show live in `fy tui`, where one keypress grants them (and the",
        "# allowlist pane under its Network Log manages grants + these offers). `enforce` here only",
        "# sets the FIRST answer — `fy allow enforce` is the switch from then on. Any keyless host",
        "# (below) is ALWAYS allowed implicitly — never list it.",
        "[proxy]",
        'enforce = "learn"',
        "# The repo can RECOMMEND hosts (this is how a team SHARES its allowlist): each entry is",
        "# OFFERED per host at `fy up`/`fy box up`/`fy allow sync`, and nothing is granted without",
        "# that yes — repo config asks, you answer. (`fy allow sync --yes` takes them all at",
        "# once, for an unattended setup with no terminal to answer on.) These cover box bootstrap,",
        "# so an enforcing allowlist comes up working after one round of consented yeses; the agents",
        "# below add their own install hosts to the same offer when you uncomment one. Add your",
        "# project's own hosts WITH a why (`fy allow learn` prints ready-made lines for these).",
        "recommend = [",
        '  { host = "pypi.org", why = "uv/pip — box bootstrap + deps" },',
        '  { host = "files.pythonhosted.org", why = "uv/pip package downloads" },',
        '  { host = "github.com", why = "git fetch/clone + release-asset redirects" },',
        '  { host = "objects.githubusercontent.com", why = "GitHub release assets — uv-managed Python" },',
        '  { host = "release-assets.githubusercontent.com", why = "GitHub release assets (newer host)" },',
        '  { host = "deb.debian.org", why = "apt — the [box].packages layer\'s system packages" },',
        '  { host = "registry-1.docker.io", why = "box image build — base image manifest/blobs" },',
        '  { host = "auth.docker.io", why = "box image build — Docker Hub auth token" },',
        '  { host = "production.cloudfront.docker.com", why = "box image build — Docker Hub blob CDN" },',
        '  { host = "production.cloudflare.docker.com", why = "box image build — Docker Hub\'s other blob CDN" },',
        '  { host = "ghcr.io", why = "box image build — the uv binary image layer" },',
        '  { host = "pkg-containers.githubusercontent.com", why = "box image build — ghcr.io blob storage" },',
        "]",
        '# passthrough = ["@jvm", "@linux"]   # the default: tunnelled UN-decrypted (Java, apt);',
        '#                                    # the rest is decrypted. ["@all"] = every bundle',
        '# no_proxy = ["{project}-db", "redis"]  # step 3: your stack\'s service names, reached',
        "#                                    # directly — through the proxy they hang, then 502",
        "",
        (
            "# ── Agents (step 2) ──────────────────────────────────────────────────────────────────────"
            if {"claude", "codex", "copilot"} & opts.blocks
            else "# ── Agents — uncomment ONE, then `fy box up` (step 2) ────────────────────────────────────"
        ),
        "# Claude Code (`fy claude`). Declaring [claude] installs it on box-up + mounts its persisted",
        "# config/transcripts. Keyless, always: the real token is injected at the proxy on your",
        "# computer, NEVER in the box (a [claude] without `keyless` is refused). `fy mode claude=on`",
        "# asks for it once (hidden) and stores it only on your computer.",
        "# system_prompt is appended via --append-system-prompt, so a fresh `fy claude` starts",
        "# oriented instead of re-deriving the box and getting it wrong. The one below WORKS as",
        "# written for a BOX-ONLY project — uncomment and go. It says nothing about a stack, so it",
        "# stays true at step 2; when you add compose at step 3, paste the follow-on paragraph",
        "# below it. Same progressive opt-in as the rest of this file.",
        *_block(_CLAUDE, "claude" in opts.blocks),
        "#",
        "# …and WHEN YOU ADD A COMPOSE STACK (step 3), append this paragraph to that prompt — it is",
        "# the half that only makes sense once there is a stack to drive:",
        "# #",
        "# # This project also drives a compose stack. `fy up | ps | logs [svc] | shell | down`",
        "# # runs it, and the engine you reach IS that running stack — a stray `rm -f` or `down`",
        "# # acts on it for real, including on another session's work. Reach its services by",
        "# # CONTAINER NAME, not localhost: you sit on the project network, and published ports",
        "# # are published to the user's computer, not to you.",
        "#",
        "#",
        "# Session config for the same CLI, merged over the box's own settings — the non-prompt half",
        "# of the same idea. Any key Claude's settings.json takes; `fy claude --settings` still wins.",
        "# [claude.settings]",
        "# showThinkingSummaries = true",
        "#",
        "# OpenAI Codex CLI (`fy codex`). Declaring [codex] installs it on box-up + mounts ~/.codex.",
        "# Native installer (a static binary — no node needed). Keyless like Claude: the proxy",
        "# injects on your computer, and a [codex] without `keyless` is refused. On a team,",
        "# `keyless` goes in foldyard.local.toml, as for [claude].",
        *_codex("codex" in opts.blocks),
        "#",
        "# Codex's config.toml keys, one `-c` per leaf (nested tables flatten to dotted paths):",
        "# [codex.config]",
        '# model_reasoning_summary = "auto"',
        "# tui = { raw_output_mode = false }",
        "#",
        "# GitHub Copilot CLI (`fy copilot`). Declaring [copilot] installs it on box-up + mounts",
        "# $COPILOT_HOME (settings + sessions). Keyless like Claude: the proxy injects the PAT on your",
        "# computer, in flight, and a [copilot] without `keyless` is refused. On a team, `keyless`",
        "# goes in foldyard.local.toml, as for [claude].",
        "# system_prompt works as it does for [claude], but the CLI has no prompt flag: `fy copilot`",
        "# writes it to $COPILOT_HOME/instructions/foldyard.instructions.md, a personal instruction",
        "# source it loads for every session.",
        *_copilot("copilot" in opts.blocks),
        "",
        "# ── GitHub — uncomment as you need it (step 3) ───────────────────────────────────────────",
        "# Two switches, both off until you turn one on; `fy docs github-app` sets up the App.",
        "# `github` is a GitHub App installation token minted on your computer — the App's",
        "# permissions on github.com are its scope. `github-user` is YOUR OWN `gh` token, an",
        "# emergency switch: `fy mode github-user=on ttl=30m`, and it switches itself off. Both",
        "# inject on api.github.com only: `git push` stays refused, but through the API the token",
        "# can do whatever it holds — the App's installation permissions (`fy config widenings`",
        "# shows what it was last read to grant), or ALL of yours for `github-user`, writes",
        "# included. The box holds a dummy GH_TOKEN for the proxy to replace; the packaged box",
        '# has no `gh`, so add `packages = ["gh"]` under [box]. A new row takes',
        "# `fy box recreate`.",
        "# [[inject]]",
        '# switch = "github"                 # the App\'s PEM → host.env FY_INJECT_GITHUB (prompted)',
        '# kind = "github-app"',
        '# app_id = "123456"',
        '# installation_id = "7654321"',
        '# box_env = { GH_TOKEN = "x" }',
        "#",
        "# [[inject]]",
        '# switch = "github-user"',
        '# kind = "gh-cli"',
        "# emergency = true",
        '# box_env = { GH_TOKEN = "x" }',
        "",
        "# ── The rest — uncomment as you grow (step 3) ────────────────────────────────────────────",
        "# Ports published on your computer, keyed by the env var your compose file reads.",
        "# In-container ports never move, so a second worktree's stack gets offset ports on your",
        "# computer and never collides.",
        "# [ports]",
        "# APP_PORT = 3000",
        "#",
        "# Your OWN toolchain image instead of foldyard's packaged generic box (engine client + git",
        "# + uv). Point it at a Dockerfile; foldyard injects the socket/CLI/proxy-CA at box-up.",
        "#",
        "# STOP THE BOX AND YOUR COMPUTER CLOBBERING EACH OTHER'S DEPS — the one thing every",
        "# project hits. The box mounts this checkout, so an in-tree build-artifact dir (.venv,",
        "# node_modules, target, .next) is the SAME directory your computer builds into: two",
        "# toolchains, two kernels, two uids, one dir. `shadow_volumes` masks each one with a",
        "# per-box named volume — the box gets its own copy at that path, your computer keeps its",
        "# own underneath, neither sees the other. It needs the two keys under it, not just itself:",
        "# a fresh shadow volume starts EMPTY (so `warmup` fills it), and it is a DIFFERENT",
        "# filesystem from the package cache (so the default hardlink import fails cross-device —",
        "# pin `env`). `warmup` installs must be FROZEN/locked: the lockfiles live on the mount,",
        "# and a resolving install would rewrite your computer's tree as root. `caches` is",
        "# optional — a warm cache that survives box recreation; pnpm ALSO needs its store pinned",
        "# there (npm_config_store_dir), or it relocates the store inside the node_modules volume",
        "# and re-downloads every time.",
        "# [box]",
        f'# image = {{ dockerfile = "box.Dockerfile", tag = "{prefix}-box:latest" }}',
        '# shadow_volumes = [".venv"]   # or ["web/node_modules", "rust/target"] — checkout-relative',
        '# warmup = [{ dir = ".", run = "uv sync --frozen" }]',
        '# env = { UV_LINK_MODE = "copy" }   # pnpm: npm_config_package_import_method = "copy"',
        f'# caches = [{{ volume = "{prefix}-uv-cache", path = ".cache/uv" }}]   # path is under HOME',
        "#",
        "# System packages, baked once into a cached layer on the box image (any package manager):",
        '# packages = ["postgresql-client", "just"]',
        "#",
        "# Hooks in the checkout that git runs in the box only (never on your computer):",
        '# git_hooks = ".githooks"',
        "#",
        "# Other tools, installed once per fresh box as MONITORED steps (reported ✓/✗):",
        "# [[box.tools]]",
        '# name = "pulumi"',
        '# install = "curl -fsSL https://get.pulumi.com | sh -s -- --install-root /opt/fy-tools --no-edit-path"',
        "#",
        "# VS Code attach (`fy code`) — persist the vscode-server volume across box recreations.",
        "# Extensions install on attach (config, not .vscode/extensions.json — the list decides",
        "# what YOUR COMPUTER installs, so it is read from the adopted copy); settings are applied to",
        "# the box's server.",
        *_block(_VSCODE, "vscode" in opts.blocks),
    ]
    return "\n".join(lines) + "\n"


def render_local(opts: InitOptions) -> str:
    """The committed ``foldyard.local.toml.example`` body — the template each developer copies to
    their own gitignored ``foldyard.local.toml``.

    Wholly COMMENTED, like the main scaffold: copying it must change nothing until a line is
    uncommented. It teaches the two things the shared file structurally can't — the personal half
    of posture (your keyless credential, your machine's sizing, your port pins), and ``disabled``,
    the only way to say "not for me" about a block the team committed."""
    lines = [
        f"# foldyard per-developer overrides — {opts.name}   (TEMPLATE — copy, don't edit in place)",
        "#",
        "#     cp foldyard.local.toml.example foldyard.local.toml",
        "#",
        "# The copy is GITIGNORED and yours alone. It is deep-merged OVER the committed",
        "# foldyard.toml — tables merge key-by-key, so a `keyless` here lands beside the shared",
        "# `system_prompt` rather than replacing the table. Full resolution order:",
        "#     explicit env var  →  foldyard.local.toml  →  foldyard.toml  →  built-in default",
        "# (arrays, including arrays-of-tables like [[inject]], are replaced WHOLESALE — redeclare",
        "# every entry you still want, not just the new one).",
        "#",
        "# What belongs here: anything true of YOU rather than of the project — which agent you pay",
        "# for, how big your machine is, which port a worktree must land on. Nothing secret: keyless",
        "# auth stores the real token on your computer (~/.foldyard/<project>/host.env), never in",
        "# the repo and never in the box.",
        "#",
        "# This file drives host-side credential injection, so your computer runs the copy you",
        "# ADOPTED:",
        "# after editing, `fy config adopt` (or answer the prompt at the next `fy up` / `fy box up`).",
        "",
        "# ── Turn a shared block OFF: `disabled = true` ───────────────────────────────────────────",
        "# The merge can otherwise only ADD, and several tables are PRESENCE-gated — declaring",
        "# [claude] / [codex] / [copilot] / [vscode] / [plugins.<name>] at all IS the opt-in — so",
        "# blanking their keys doesn't switch them off. `disabled = true` removes the block from the",
        "# resolved config as if it had never been written; the team keeps it, you don't get it. The",
        "# case it exists for: the repo commits [codex], you don't have a Codex subscription, and",
        "# you'd rather not have the CLI installed on box-up, be asked for a credential, or carry a",
        "# dead codex row in `fy mode`. Works at any depth ([plugins.<name>] too), and",
        "# `disabled = false` here puts a block back that the SHARED file disabled.",
        "# `fy config widenings` lists what you've removed.",
        "# [codex]",
        "# disabled = true",
        "",
        "# ── Keyless agent auth — the real credential never enters the box ────────────────────────",
        "# The box gets a DUMMY; the egress proxy swaps in the real token host-side, in flight. Which",
        "# one you use is personal, which is why it lives here: a `keyless` in the shared file makes",
        "# every colleague's `fy box up` prompt for a credential they may not have.",
        "#",
        "# Claude Code (`fy claude`) — pick ONE:",
        "#   oauth   — a long-lived OAuth token (sk-ant-oat…) from `claude setup-token`, run on",
        "#             your computer.",
        "#   api-key — an Anthropic API key (sk-ant-api…) from console.anthropic.com.",
        "# A TTY `fy box up` prompts once (hidden) and stores it host-side. Then `fy mode claude=on`.",
        "# `keyless` is required: a [claude] table without it is refused (there is no in-box login).",
        "# [claude]",
        '# keyless = "oauth"',
        "#",
        "# OpenAI Codex CLI (`fy codex`) — pick ONE:",
        "#   chatgpt — your ChatGPT subscription: the access token is minted and refreshed host-side",
        "#             from ~/.codex/auth.json on your computer (run `codex login` there once). No key.",
        "#   api-key — an OpenAI API key (sk-…), captured host-side like Claude's.",
        "# Then `fy mode codex=on`. Required here too: a [codex] table without `keyless` is refused.",
        "# `system_prompt` works here exactly as it does for [claude] — Codex takes it as a developer",
        "# instruction rather than a system prompt, but the effect (a session that starts oriented in",
        "# this box) is the same. Keep it in the SHARED file if it's about the project, not about you.",
        "# [codex]",
        '# keyless = "chatgpt"',
        '# system_prompt = """',
        "# …your orientation prompt for `fy codex`.",
        '# """',
        "#",
        "# GitHub Copilot CLI (`fy copilot`) — two keyless rungs. RECOMMENDED: `api-key`, a",
        "# fine-grained PAT with ONLY Account permissions → Copilot Requests, resource owner your",
        "# personal account (https://github.com/settings/personal-access-tokens/new; starts",
        "# `github_pat_`). It is injected on api.github.com, so it must do nothing else there: no",
        "# repository access, no workflow scope. Classic `ghp_` PATs are refused by Copilot.",
        "# If your seat can't use one, `oauth` reuses `gh auth token` on your computer — your whole",
        "# GitHub identity, so `fy mode copilot=on` becomes a timed emergency switch (`ttl=30m`) and",
        "# its api.github.com rule is limited to /copilot_internal/. Nothing is pasted or stored.",
        "# Captured host-side like the others; the box holds a dummy and the proxy swaps in the real",
        "# token. Then `fy mode copilot=on`. `keyless` is required: a [copilot] table without it is",
        "# refused (there is no in-box login).",
        "# A `[copilot] keyless` table needs api.github.com to itself: the two GitHub `[[inject]]`",
        "# rows below inject on that same host, so turn them off.",
        "# system_prompt works here exactly as it does for [claude]; `fy copilot` writes it into",
        "# $COPILOT_HOME/instructions/, which every session in this box loads.",
        "# [copilot]",
        '# keyless = "api-key"  # experimental (recommended)',
        '# keyless = "oauth"    # experimental: gh token, timed emergency switch',
        '# system_prompt = """',
        "# …your orientation prompt for `fy copilot`.",
        '# """',
        "",
        "# ── Your machine, not the project's ──────────────────────────────────────────────────────",
        "# The committed sizing suits the project; this suits your laptop. Sizing applies when the VM",
        "# is CREATED, so changing it later needs `fy machine recreate`.",
        "# [machine]",
        f"# cpus = {opts.cpus}",
        f"# memory_mib = {opts.memory_mib}   # MiB — any whole number",
        f"# disk_gib = {opts.disk_gib}",
        '# vmtype = "vz"   # the hypervisor, at creation: vz is macOS only, qemu everywhere',
        "#",
        "# Desktop notifications when a credential stops or starts working (macOS today).",
        "# [host]",
        "# notifications = false",
        "#",
        "# Your agent's own session settings, merged over the shared ones key by key.",
        "# [claude.settings]",
        '# model = "opus"',
        "",
        "# ── Pin a worktree's host-port offset ────────────────────────────────────────────────────",
        "# A worktree's ports are offset by 1..89, recorded per worktree on your computer so two",
        "# checkouts never collide. Pin a SMALL fixed offset when a worktree needs a KNOWN port —",
        "# the usual reason is a third-party service that only redirects to pre-registered callback",
        "# URLs (an identity provider allowing localhost:3000..3005, say). Every port shifts by the",
        "# same N, and a pinned offset is never given to another worktree. Read from the MAIN",
        "# checkout's file wherever `fy` runs; WT_OFFSET in the environment still wins.",
        "# [worktree-offsets]",
        "# my-worktree = 1",
        "",
        "# ── A private injector (e.g. your own MCP endpoint) ──────────────────────────────────────",
        "# A static token of your own, as its own on/off switch (`fy mode myservice=on`). The token",
        "# is read host-side from $FY_INJECT_MYSERVICE in ~/.foldyard/<project>/host.env; the box",
        "# holds only the dummy in `box_env`, which its client sends for the proxy to replace. While",
        "# the switch is on its host is allowed through the proxy — no grant needed.",
        "# An [[inject]] here REPLACES the shared file's rows WHOLESALE: copy in every row of",
        "# foldyard.toml you still want, or they're gone for you.",
        "# [[inject]]",
        '# switch = "myservice"',
        '# host   = "my-host.example.com"',
        '# header = "Authorization"',
        '# label  = "My private service"',
        '# box_env = { MYSERVICE_TOKEN = "x" }',
        "# emergency = true   # optional: `on` expires (default 1h) and switches itself off",
    ]
    return "\n".join(lines) + "\n"


def _write_local_example(target: Path, opts: InitOptions, *, force: bool) -> str:
    """Write ``foldyard.local.toml.example`` beside the config. Returns a status word ("written" |
    "kept") for the caller to report. Never clobbers without ``--force``: this template is meant to
    grow into a project's own menu of overrides, and a re-run of `init` must not throw that away.
    A link counts as there, and ``--force`` replaces it: the checkout may be box-writable, and
    writing through one would put the template in whatever file of yours it names ("linked")."""
    path = target / LOCAL_EXAMPLE
    if os.path.lexists(path) and not force:
        return "linked" if path.is_symlink() else "kept"
    mountwrite.write(target, LOCAL_EXAMPLE, render_local(opts).encode())
    return "written"


def _gitignore_block() -> str:
    """The managed foldyard section, sentinels included (no trailing newline)."""
    return "\n".join(
        [
            GITIGNORE_BEGIN,
            "# Box/host-generated files foldyard writes beside foldyard.toml, and agents' own",
            "# worktrees; never commit.",
            *GITIGNORE_ENTRIES,
            GITIGNORE_END,
        ]
    )


def _update_gitignore(target: Path) -> str:
    """Ensure ``target/.gitignore`` carries the managed foldyard block. Idempotent: a re-run
    replaces the block in place rather than appending a duplicate. Returns a status word
    ("created" | "added" | "updated" | "unchanged" | "linked") for the caller to report.

    The checkout may be box-writable, so nothing here follows a link: every write replaces the
    name (:func:`mountwrite.write`). A ``.gitignore`` that is a link is left alone ("linked"),
    neither written through (it may name a file of yours) nor replaced (it may be a colleague's
    own): git doesn't read a ``.gitignore`` that's a link, so the block would do nothing there."""
    path = target / ".gitignore"
    block = _gitignore_block()
    if path.is_symlink():
        return "linked"
    if not os.path.lexists(path):
        mountwrite.write(target, ".gitignore", (block + "\n").encode())
        return "created"
    # A FIFO or a device there is refused (OSError), not read; so is a link swapped in meanwhile.
    # Git reads it as bytes, so one that isn't UTF-8 works: every byte is kept (surrogateescape).
    raw = mountwrite.read_regular(path, limit=mountwrite.TEXT_LIMIT, follow=False)
    existing = raw.decode(errors="surrogateescape")
    st = os.lstat(path)  # the rewrite keeps the file's permissions (a link swapped in: the default)
    mode = stat.S_IMODE(st.st_mode) & 0o777 if stat.S_ISREG(st.st_mode) else None
    fenced = re.compile(re.escape(GITIGNORE_BEGIN) + r".*?" + re.escape(GITIGNORE_END), re.DOTALL)
    if fenced.search(existing):
        # A function replacement (not the string form) so re never touches `\`/`\g` in block.
        updated = fenced.sub(lambda _: block, existing)
        if updated == existing:
            return "unchanged"
        mountwrite.write(target, ".gitignore", updated.encode(errors="surrogateescape"), mode=mode)
        return "updated"
    # Append after whatever's there, separated by exactly one blank line.
    prefix = existing if existing.endswith("\n") else existing + "\n"
    if not prefix.endswith("\n\n"):
        prefix += "\n"
    data = (prefix + block + "\n").encode(errors="surrogateescape")
    mountwrite.write(target, ".gitignore", data, mode=mode)
    return "added"


def _install_agent_skill(target: Path, *, force: bool) -> None:
    """Drop the bundled ``foldyard`` skill into ``<target>/.claude/skills/`` as part of scaffolding.

    An agent in a fresh box needs to know what it CAN'T do (push, grant itself credentials, widen
    its own egress) before it wastes a session discovering it — and the version-matched place for
    that is the packaged skill, not prose copied into each consumer's CLAUDE.md, which is exactly
    what rots. Best-effort and never fatal: a repo with its own skill of that name keeps it (no
    ``--force``), and a failure leaves a scaffolded config that still works.

    ``config.repo_root()`` is what ``skills.install`` writes under, so bind the freshly scaffolded
    directory — ``init`` legitimately runs from outside the target, and the ambient resolution
    would otherwise walk up to some other checkout's ``foldyard.toml``."""
    from . import config, skills

    with config.using(config.resolve(worktree="", repo=target)):
        dest = target / ".claude" / "skills" / "foldyard"
        if os.path.lexists(dest) and not force:
            return  # already there — a re-run must not clobber a consumer's edits
        skills.install("foldyard", force=True)


def init(
    *,
    path: str = ".",
    name: str = "",
    cpus: int = DEFAULT_CPUS,
    memory: int = DEFAULT_MEMORY_MIB,
    disk: int = DEFAULT_DISK_GIB,
    force: bool = False,
    blocks: list[str] | None = None,
    private: bool = False,
) -> int:
    """Write ``<path>/foldyard.toml``. Returns a process exit code. ``private``: for a project
    that doesn't use foldyard, nothing git would see (:func:`_init_private`)."""
    target = Path(path).expanduser().resolve()
    dest = target / "foldyard.toml"
    try:
        active = parse_blocks(blocks or [])
    except ValueError as e:
        print(f"✗ {e}")
        return 1
    if private and (refusal := _private_refusal(target)):
        print(refusal)
        return 1
    if os.path.lexists(dest) and not force:  # a link counts, even one that leads nowhere
        if private:
            return _init_private(target, convert=True)
        print(f"✗ {dest} already exists — pass --force to overwrite.")
        return 1
    opts = InitOptions(
        name=name or target.name,
        cpus=cpus,
        memory_mib=memory,
        disk_gib=disk,
        blocks=active,
        private=private,
    )
    writing = dest  # the file an error is about: a .gitignore the box made a FIFO is refused
    try:
        target.mkdir(parents=True, exist_ok=True)
        # Replaces a link rather than writing through it: the checkout may be box-writable.
        mountwrite.write(target, "foldyard.toml", render(opts).encode())
        writing = target / LOCAL_EXAMPLE
        local_status = "private" if private else _write_local_example(target, opts, force=force)
        writing = target / ".gitignore"
        gitignore_status = "unchanged" if private else _update_gitignore(target)
    except OSError as e:
        print(f"✗ could not write {writing}: {e}")
        return 1
    floor = f" (floor: foldyard >= {opts.version})" if compat._parse(opts.version) else ""
    print(f"✓ wrote {dest}{floor}")
    if active:
        declared = " ".join(f"[{b}]" for b in BLOCKS if b in active)
        print(f"✓ declared {declared} active (--with): the first `fy box up` creates the box with")
        print("  them, so there's nothing to uncomment and no box to recreate for them.")
    if local_status == "written":
        print(f"✓ wrote {target / LOCAL_EXAMPLE} (per-developer overrides — commit this template)")
    elif local_status == "linked":
        print(f"⚠ kept {target / LOCAL_EXAMPLE} as it is: it's a link, and fy init never")
        print("  writes through one (`--force` replaces it with the template)")
    if gitignore_status == "linked":
        print(f"⚠ left {target / '.gitignore'} as it is: it's a link, and git doesn't read a")
        print("  .gitignore that's a link. Ignore these in a .gitignore that's a plain file, or in")
        print(f"  .git/info/exclude:\n    {' '.join(GITIGNORE_ENTRIES)}")
    elif gitignore_status != "unchanged":
        verb = "created" if gitignore_status == "created" else "updated"
        print(f"✓ {verb} {target / '.gitignore'} (box-generated dirs + foldyard.local.toml)")
    _install_agent_skill(target, force=force)
    if private:
        return _init_private(target, convert=False)
    print("  A locked-down, stack-less Lima box. Next: `fy prereq` (what this computer still")
    print("  needs; `--fetch` bakes the base VM), then `fy box up` and `fy box shell`. The file")
    print("  itself guides what to uncomment next.")
    return 0


def _private_refusal(target: Path) -> str | None:
    """Why ``target`` can't be set up private, or ``None``: it must be a clone's main checkout
    (the exclude list is the clone's), and git must track none of foldyard's files there."""
    from . import privatecfg

    if not privatecfg.is_main_checkout(target):
        return (
            f"✗ --private needs a git clone's main checkout: {target} has no .git directory.\n"
            "  (In a worktree, run it in the main checkout: worktrees get their copy from there.)"
        )
    found = privatecfg.tracked(target)
    if found is None:
        return (
            f"✗ couldn't ask git which files it tracks in {target} (`git ls-files` failed), so\n"
            "  whether this setup can be private is unknown. Check `git status` there first."
        )
    if found:
        return (
            f"✗ git tracks {', '.join(found)} here, so this setup can't be private. If it's yours,\n"
            "  take it out of your branch's history before anything is pushed (`fy docs\n"
            "  private-config`); if the project ships it, it uses foldyard: plain `fy init`."
        )
    return None


def _init_private(target: Path, *, convert: bool) -> int:
    """The private half of `fy init --private` (ADR-0037): foldyard's ignore block in the clone's
    own ``.git/info/exclude`` (and out of ``.gitignore``, for a setup made the usual way), no team
    template, and ``private = true`` in a config kept as it is when ``convert``. Everything written
    from here goes through :mod:`mountwrite`: a clone used with foldyard is box-writable."""
    from . import mountwrite, privatecfg

    try:
        marked = ""
        if convert:
            # Never through a link: one the box planted would have your computer copy the file it
            # names into the checkout.
            text = privatecfg.read_nofollow(target, Path("foldyard.toml")) or ""
            marked = privatecfg.mark_private(text)
            if marked != text:
                mountwrite.write(target, "foldyard.toml", marked.encode())
                print(f"✓ marked {target / 'foldyard.toml'} private ([project] private = true)")
        gitignore = privatecfg.drop_gitignore_block(target)
        example = target / LOCAL_EXAMPLE
        if example.is_file() and privatecfg.tracked_paths(target, LOCAL_EXAMPLE) == []:
            mountwrite.unlink(target, LOCAL_EXAMPLE)
            print(f"✓ removed {example} (a template for a team; there's none here)")
        exclude = privatecfg.write_exclude(target)
    except (OSError, ValueError) as e:  # ValueError: a file that isn't UTF-8
        print(f"✗ couldn't set up {target} privately: {e}")
        return 1
    if gitignore == "linked":
        print(f"⚠ left {target / '.gitignore'} as it is: it's a link, and git doesn't read a")
        print(f"  .gitignore that's a link. {privatecfg.EXCLUDE} hides foldyard's files instead.")
    elif gitignore:
        print(f"✓ took foldyard's block back out of .gitignore ({gitignore})")
    if exclude != "unchanged":
        print(f"✓ hid foldyard's files with {target / privatecfg.EXCLUDE} (this clone only)")
    if left := privatecfg.unhidden(target):
        print(f"⚠ git would still show {', '.join(left)}: add it to {privatecfg.EXCLUDE}")
    if convert and ".fy/" in marked:
        print("  Worktrees now get their copy from foldyard: `[project].worktree_init` and the")
        print("  .fy/ script it names can go, as can the private-setup paragraph in system_prompt")
        print("  (foldyard adds its own).")
    print("  Private: git sees none of foldyard's files here, and the agent is told so. Next:")
    print("  `fy config diff`, `fy config adopt`, then `fy box up` (`fy docs private-config`).")
    return 0
