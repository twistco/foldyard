#!/usr/bin/env python3
"""What this checkout's config asks the HOST to allow — the widenings inventory (`fy config
widenings`) and its doctor row.

Everything else in foldyard answers "is the posture what it claims?". This answers the question
underneath it: **what did we agree to, and where is it written?** Three kinds of config statement
loosen a host-side control, and each is easy to lose track of:

  - **capture exemptions** (``[proxy] passthrough``) — hosts the proxy tunnels un-decrypted.
    ``@all`` is one token that resolves to ~200 hosts; nothing anywhere showed that number, so
    "the proxy decrypts" read as "everything is logged" when it never meant that.
  - **injection targets** — the host each mechanism delivers a real credential to. Some are fixed
    in package code (claude, codex, copilot), some are config (an ``[[inject]]`` row, its host
    declared or pinned by its kind). The difference
    matters, so the report states it per row rather than listing them all as equals.
  - **agent steering** (the ``system_prompt`` of ``[claude]``/``[codex]``/``[copilot]``, and the
    ``[claude.settings]`` / ``[codex.config]`` overrides the launchers pass to the CLI) — repo-
    controlled input to a
    privileged actor. Not a credential, same shape (`docs/security.md`). The settings tables are
    reported by KEY rather than by value: they reach the agent as ``--settings``/``-c``, which is
    where a ``hooks`` or ``permissions`` entry would live. Copilot's prompt is the one with no
    settings table: the CLI has no ad-hoc config override, so only the prompt row applies.

And one thing that is not a widening but reads exactly like one: **keys that no longer do
anything**. ``[proxy] allow`` was deleted when grants moved host-side (ADR-0023); a config still
carrying it looks locked down and isn't. Silently ignoring a key that means
"security" is how a stale config outlives the change that broke it — so :data:`IGNORED_KEYS` names
them with the verb that replaces them, and that's what makes the doctor row WARN.

The report also names the blocks a ``disabled = true`` SUBTRACTS (``config.merge_config``). That's
a narrowing, not a widening — but it's the one config statement whose effect is an absence, so if
the inventory didn't say it, nothing would.

Deliberately NOT counted: ``[[box.tools]]``, ``[box].bootstrap``, ``[project].compose``,
``[ports]``. They run code, but in the yard — the blast radius the VM already owns. Mixing them in
would make the report unreadable and imply the two tiers are comparable.

Reads the ADOPTED config on the host (:mod:`foldyard.configpin`), so it describes what the host is
actually running, not what the working tree proposes. Stdlib only; plugin imports are lazy.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import config, configpin
from .registrylogins import OPT_IN
from .term import printable

# Well-known hosts that serve git over HTTPS. The proxy refuses a git push by its URL
# (`egress_proxy._is_git_push`), which it can't see inside a passthrough tunnel — so one of these
# tunnelled blind is named. Any other tunnelled host is covered by the general line: a self-hosted
# git server is a literal like any other.
_GIT_HOSTS = ("github.com", "gist.github.com", "gitlab.com", "bitbucket.org")

# Config keys foldyard once honoured and now IGNORES, with the replacement to print. A stale
# config that still carries one reads as a control that isn't there — naming it is the whole point
# of this table, so an entry stays here permanently rather than being cleaned up a release later.
IGNORED_KEYS: dict[str, str] = {
    "proxy.allow": (
        "grants moved to the host-side allow-store (outside the repo mount, so the box can't "
        "widen its own allowlist) — re-add with `fy allow add <host> --level permanent`, or "
        "declare the hosts under `[proxy] recommend` (with a why) for the host to OFFER at adoption"
    ),
    "inject.minter": (
        "consumer token-service COMMANDS were removed — a token service is a packaged kind or "
        "an installed plugin, never a string the host executes (ADR-0023)"
    ),
    "inject.token_env": (
        "the token var is DERIVED from the switch (FY_INJECT_<SWITCH>) — a declared one is "
        "ignored, so a config rule can't point at another mechanism's secret"
    ),
    "plugins.github": (
        'REMOVED (ADR-0031): GitHub is `[[inject]]` rows now — a `kind = "github-app"` row per '
        'App, and a `kind = "gh-cli"` emergency row for your own token; `fy up` refuses until '
        "the table is replaced, and prints the rows. Its `permissions` has no successor: the App "
        "installation's own permissions are the box's scope"
    ),
    "vscode.workspace_file": (
        "`fy code` always attaches to the checkout folder (ADR-0026) — the generated multi-root "
        "workspace, and the in-box generator that produced it, are no longer run; move the "
        "extensions it collected into `[vscode] extensions` and its settings into "
        "`[vscode.settings]`, then delete the file and the generator"
    ),
}

# Config VALUES foldyard once honoured and now ignores, with what to say: the key itself is still
# read (a `[machine] compose = "vm"` says what happens anyway, so it is never reported), only these
# values do nothing. Kept for good, as IGNORED_KEYS is.
IGNORED_VALUES: dict[str, str] = {
    "machine.compose": (
        "since 0.16.0 the compose client always runs in the VM, never on your computer: a value "
        'other than "vm" is ignored, so delete the line'
    ),
    "project.compose_env.FY_REGISTRY_AUTH_FILE": (
        "since 0.16.0 the compose client and the stack's builds run in the VM, where the auth "
        "file you export under this name doesn't reach, so it hands no login to anything: drop "
        "the name, and pull a private image into the VM once yourself (`fy docs stack`, Private "
        "images)"
    ),
    "ports": (
        "a [ports] key is exported to your recipes and passed into the box, so it must be a "
        "port's name: upper case with PORT as a word in it (APP_PORT, PG_PORT), and not one "
        "foldyard or the engine reads itself (FY_*, DOCKER_*, …). Any other (PYTHONPATH, "
        "IN_DEVBOX, …) could change what runs on your computer, so it's ignored, never exported "
        "or passed into the box: rename it"
    ),
}

# Config that runs code in the YARD, not on the host. Listed by name in the report's footer so its
# absence from the widenings above reads as a decision rather than an oversight.
BOX_SCOPED = (
    "[[box.tools]]",
    "[box].bootstrap",
    "[box].warmup",
    "[project].compose",
    "[ports] *_PORT numbers",  # what's passed; any other key is ignored and reported (`_ignored`)
)


# Which FILE a widening came from. The distinction is load-bearing for the question every reader
# actually has — "does this apply to my colleagues too?" — because `foldyard.local.toml` is
# gitignored and per-developer, and it WINS the deep merge. A shared prompt steers everyone's
# agent; a local one steers yours.
SHARED, LOCAL, DEFAULT = "foldyard.toml", "foldyard.local.toml", "built-in default"


@dataclass(frozen=True)
class Target:
    """One host a real credential is delivered to, and where that host was decided."""

    host: str
    source: str  # what declares it, e.g. `[[inject]] penpot` / `[claude] keyless = "oauth"`
    active: bool  # is its axis on right now?
    from_config: bool  # True = the host is repo config; False = fixed in package code
    origin: str = DEFAULT  # which file declares it (SHARED / LOCAL / DEFAULT)
    # What the credential was last probed to grant, as report lines (see `_scope_lines`); () for a
    # kind whose probe reads no scope.
    scope: tuple[str, ...] = ()
    # Why an ACTIVE target's credential isn't injected right now, one line per overlap: another
    # switch's rule claims the same host and path, so the proxy holds both back
    # (`Registry.injecting_rules`). Still listed — the declaration widens again once one is off.
    held_back: tuple[str, ...] = ()


@dataclass(frozen=True)
class Exposure:
    label: str  # "main" / "worktree feat"
    adopted: str  # digest of the adopted config ("" when nothing is adopted yet)
    drifted: bool  # …and the checkout differs from it
    in_box: bool
    bundle_refs: list[str] = field(default_factory=list)  # @refs that resolved
    unknown_refs: list[str] = field(default_factory=list)  # @refs that matched no bundle
    literals: list[str] = field(default_factory=list)  # hosts/globs declared in this file
    declared: bool = True  # was `passthrough` declared at all (vs defaulted)?
    hosts: int = 0  # resolved passthrough patterns
    wildcards: int = 0  # …of which `*.suffix` globs
    passthrough_origin: str = DEFAULT
    # Well-known git hosts the passthrough tunnels blind: the proxy can't refuse a push to them.
    blind_git_hosts: list[str] = field(default_factory=list)
    targets: list[Target] = field(default_factory=list)
    prompts: list[tuple[str, int, str]] = field(default_factory=list)  # (key, lines, origin)
    # (key, the setting keys it declares, origin) for the CLI-config tables the launchers pass on
    # — `[claude.settings]` → `--settings <json>`, `[codex.config]` → one `-c` per leaf.
    agent_config: list[tuple[str, list[str], str]] = field(default_factory=list)
    # (dotted path, origin) for blocks switched off with `disabled = true`. Subtraction leaves no
    # trace in the resolved config — the table is simply gone — so it is reported from the raw
    # files, or "why is there no codex row?" has no answer anywhere.
    disabled: list[tuple[str, str]] = field(default_factory=list)
    # (host, why, status) — status: granted / pending / declined / store unreadable. The repo can
    # only ASK; the status says what THIS host's operator answered (`fy allow sync` / the gate).
    recommended: list[tuple[str, str, str]] = field(default_factory=list)
    recommend_origin: str = DEFAULT
    # `[proxy] recommend` entries that are neither a host nor a path grant, as written: ignored,
    # so the ask never reaches anyone — said here, or a typo'd path would silently ask for nothing.
    recommend_dropped: list[str] = field(default_factory=list)
    # (key, values, fix, origin)
    ignored: list[tuple[str, list[str], str, str]] = field(default_factory=list)
    # (old spelling, new spelling, origin) for renamed keys still written the old way. Still
    # honoured (config.RENAMED_KEYS aliases them), so this is a nudge to rename, not a gap.
    renamed: list[tuple[str, str, str]] = field(default_factory=list)
    # A pinned file of the tree's that is there but isn't read, when the tree is what's reported
    # (in the box, or nothing adopted): it reads as absent, so the report says it isn't
    # describing that file (configpin's Drift.refused_note).
    unread: str = ""
    # `[vscode]` declared, and where: the editor attach `fy code` sets up forwards the host's SSH
    # agent + git credentials into the box (Dev Containers does; no setting stops it) — the one
    # declared surface that carries a push path IN. Reported so the neutralisation is a known
    # decision, not a surprise `fy verify` row.
    vscode_origin: str | None = None
    # (names, origin) for `[project] compose_env`: host variables handed to the compose client,
    # which runs in the VM over box-writable compose files. None = not declared.
    compose_env: tuple[list[str], str] | None = None
    # (network, port, why) from `[machine] firewall_allow`: direct, so no proxy, log or allowlist.
    openings: list[tuple[str, int, str]] = field(default_factory=list)
    openings_origin: str = DEFAULT
    openings_error: str = ""  # an invalid entry's refusal: reported, not raised
    wall: bool = False
    host_wall: bool = False  # the same wall enforced on the HOST too (hostwall.py)
    enforcing: bool = False  # the egress wall's allowlist (host-owned)

    @property
    def concerns(self) -> list[str]:
        """The findings that make the doctor row WARN: config that reads as a control but isn't."""
        out = [
            f"`{key}` is IGNORED ({_plural(len(values), 'entry', 'entries')})"
            for key, values, _fix, _origin in self.ignored
        ]
        out += [f"unknown passthrough bundle @{printable(ref)}" for ref in self.unknown_refs]
        if self.recommend_dropped:
            n = len(self.recommend_dropped)
            out.append(f"`proxy.recommend` ignores {_plural(n, 'entry', 'entries')}")
        out += [f"`{old}` was renamed to `{new}`" for old, new, _origin in self.renamed]
        if self.unread:
            out.append(self.unread)
        if self.openings_error:
            out.append(self.openings_error.removeprefix("✗ "))
        return out


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _files(cfg: config.Config) -> tuple[dict, dict]:
    """``(foldyard.toml, foldyard.local.toml)`` parsed SEPARATELY, so each widening can name the
    file it came from. Reads the ADOPTED copies on the host (what's running) and the working tree
    in the box (what a box session can see)."""
    drift = configpin.inspect(cfg)
    files = drift.tree if (config.in_box() or not drift.pinned_exists) else drift.pinned
    shared, local = (configpin._parse(files[name]) for name in configpin.PINNED_FILES)
    return shared, local


def _origin(shared: dict, local: dict, *path: str) -> str:
    """Which file supplies ``path`` (local wins the deep merge, as it does everywhere)."""

    def has(doc: dict) -> bool:
        for key in path:
            if not isinstance(doc, dict) or key not in doc:
                return False
            doc = doc[key]
        return True

    return LOCAL if has(local) else SHARED if has(shared) else DEFAULT


def _shared_note(origin: str) -> str:
    if origin == LOCAL:
        return "  (foldyard.local.toml — yours only, gitignored)"
    return "  (foldyard.toml — shared with the team)" if origin == SHARED else ""


def _passthrough_parts(entries: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Split the declared ``passthrough`` entries into (@refs that resolve, @refs that don't,
    literal hosts/globs). An unknown ref expands to nothing — it trusts LESS, never more — which
    makes it a silent typo, hence its own bucket."""
    from .plugins._passthrough_bundles import BUNDLES

    refs, unknown, literals = [], [], []
    for entry in entries:
        if not entry.startswith("@"):
            literals.append(entry)
        elif entry == "@all" or entry[1:] in BUNDLES:
            refs.append(entry)
        else:
            unknown.append(entry[1:])
    return refs, unknown, literals


def _covers(patterns: list[str], host: str) -> bool:
    """Does a passthrough list tunnel ``host``? The proxy's matching: exact, or ``*.suffix`` for
    subdomains only (``allowlist._matches``)."""
    from .allowlist import _matches  # lazy, as collect's other allowlist reads

    return _matches(host, patterns)


def _targets(
    cfg: config.Config, mode: dict, origin: str, shared: dict, local: dict
) -> list[Target]:
    """Every injection target this config can produce:

    1. the ``[[inject]]`` rows — config-declared hosts (or the host a row's kind pins), on or off
       (a declared-but-off injector is a latent widening the operator should see BEFORE arming
       it). Every row is its own line: two rows on one host are two credentials, not one,
    2. the rules the CURRENT mode activates (the packaged plugins: claude, codex, copilot),
    3. the rules another rung WOULD activate — asked of the REGISTRY rather than derived from host
       constants here, so a mechanism with an unusual shape reports as it actually behaves (Codex's
       ChatGPT rung injects on ``chatgpt.com/backend-api/codex``, not on the API host, and a report
       that guessed would quietly name the wrong destination).
    """
    from .plugins import registry
    from .plugins.inject import token_var
    from .plugins.kinds import DEFAULT, KINDS

    reg = registry(cfg)
    owned = reg.switch_rules(mode)
    held = _held_back(reg.inject_overlaps(mode))
    out: list[Target] = []
    seen: set[str] = set()

    def add(
        where: str,
        source: str,
        active: bool,
        cfg_host: bool,
        org: str = DEFAULT,
        held_back: tuple[str, ...] = (),
        distinct: bool = False,
    ) -> None:
        # `distinct`: a rule the mode activates is a credential of its own even where another sits
        # on the same host and path (that is exactly an overlap), so it's never folded by place.
        if where in seen and not distinct:
            return
        seen.add(where)
        out.append(Target(where, source, active, cfg_host, origin=org, held_back=held_back))

    for spec in config.inject_specs():
        kind = KINDS.get(str(spec.get("kind", DEFAULT)))
        axis = str(spec.get("switch") or "")
        host = str(spec.get("host") or (kind.host if kind else ""))
        if not (axis and host and kind):
            continue
        where = host + str(spec.get("path_prefix") or "")
        # Not added to `seen`: a LATENT packaged rule on the same place is a second credential,
        # not the row's — header-disjoint injectors may share a host (ADR-0031 decision 4,
        # amended), so arming it can add a credential there beside the row's.
        out.append(
            Target(
                host=where,
                source=f"[[inject]] {axis} ({kind.name}; {kind.source(token_var(axis))})",
                active=mode.get(axis, "off") != "off",
                from_config=True,
                origin=origin,
                scope=_scope_lines(axis, spec),
                held_back=tuple(
                    line for rule in owned.get(axis, []) for line in held.get(rule, ())
                ),
            )
        )
    # The rows' own active rules are in proxy_rules too; they were listed above, under the row.
    listed = {
        rule for spec in config.inject_specs() for rule in owned.get(str(spec.get("switch")), [])
    }
    for rule in reg.proxy_rules(mode):  # what the CURRENT posture activates
        if rule in listed:
            continue
        where, label = rule.host + rule.path_prefix, rule.label or "packaged injector"
        add(where, label, True, False, held_back=held.get(rule, ()), distinct=True)
    # A rung's rules are every rule its hypothetical mode would arm, so the latent pass skips what
    # is listed already: the current posture's rules, and any row's (the row's own line has it).
    current = set(reg.proxy_rules(mode))
    rows = {str(spec.get("switch")) for spec in config.inject_specs()}
    for axis, rungs in reg.switch_levels().items():  # …and what another rung would
        if not rungs or mode.get(axis, rungs[0]) != rungs[0]:
            continue  # already armed — its rules came from the pass above
        for rung in rungs[1:]:
            hypo = {**mode, axis: rung}
            rows_own = {
                rule
                for row, rules in reg.switch_rules(hypo).items()
                if row in rows
                for rule in rules
            }
            for rule in reg.proxy_rules(hypo):
                if rule in current or rule in rows_own:
                    continue
                add(
                    rule.host + rule.path_prefix,
                    f"{rule.label or 'packaged injector'} — arms with `fy mode {axis}={rung}`",
                    False,
                    False,
                    _origin(shared, local, axis, "keyless"),
                )
    return out


def _held_back(overlaps: list) -> dict:
    """Each rule the proxy holds back (``Registry.injecting_rules``) → why, one line per overlap it
    is in, in the words and with the commands ``fy mode``'s error row uses."""
    from .plugins import overlap_fix

    out: dict = {}
    for overlap in overlaps:
        fix = overlap_fix(overlap)
        for i, rule in enumerate(overlap.rules):
            if overlap.combined:
                on = ", ".join(
                    f"{s}={v}" for s, v in zip(overlap.switches, overlap.levels, strict=True)
                )
                line = (
                    f"⚠ HELD BACK: {overlap.place} would get more than one credential with "
                    f"{on or 'every switch at rest'}, so the proxy injects none of them there."
                )
            else:  # a plain pair: rules[i] is switches[i]'s (`Registry.inject_overlaps`)
                line = (
                    f"⚠ HELD BACK: overlaps `{overlap.switches[1 - i]}` on {overlap.place}, so "
                    "the proxy injects neither credential there."
                )
            out.setdefault(rule, []).append(f"{line} {fix}" if fix else line)
    return {rule: tuple(lines) for rule, lines in out.items()}


def _scope_lines(switch: str, spec: dict) -> tuple[str, ...]:
    """What the row's credential was last probed to grant (ADR-0031: foldyard reports the scope a
    credential carries rather than capping it). From the supervisor's record, OFFLINE — a report
    never calls the provider — and only the record for the credential this row names, so a changed
    ``installation_id`` never shows the previous App's permissions as the new one's."""
    from . import credscope, devmode
    from .plugins.kinds import scope_identity

    identity = scope_identity(spec)
    if not identity:
        return ()
    if config.in_box():
        return ("scope: recorded on your computer, where `fy config widenings` shows it",)
    record = credscope.last(switch, identity)
    if record is None:
        return (
            "scope: not yet probed — the supervisor reads it while the switch is on "
            f"(`fy mode {switch}=on`)",
        )
    now = devmode.now()
    checked = str(record.get("checked") or "?")
    age = credscope.ago(checked, now)
    lines = [f"scope (probed {checked}{', ' + age if age else ''}): {credscope.summary(record)}"]
    permissions = record["permissions"]
    unknown = credscope.unrecognised(permissions)
    known = [name for name in credscope.elevated(permissions) if name not in unknown]
    if known:
        lines.append(
            f"⚠ write or admin: {', '.join(known)} — what the box can change through this "
            "credential"
        )
    if unknown:
        levels = ", ".join(f"{name}:{permissions[name]}" for name in unknown)
        lines.append(f"⚠ a level foldyard doesn't recognise, treated as write or admin: {levels}")
    if record.get("unread"):
        unread = str(record["unread"])
        lines.append(
            f"⚠ may be stale: the probe couldn't read the scope at {unread} "
            f"({credscope.ago(unread, now) or '?'}) and hasn't since; this is the last reading"
        )
    return tuple(lines)


def _prompts(shared: dict, local: dict) -> list[tuple[str, int, str]]:
    """``(key, line count, origin)`` for every repo-controlled prompt prepended to an agent."""
    prompts = []
    for key, text in (
        ("[claude].system_prompt", config.claude_system_prompt()),
        ("[codex].system_prompt", config.codex_system_prompt()),
        ("[copilot].system_prompt", config.copilot_system_prompt()),
    ):
        if text.strip():
            table = key.strip("[]").split("].")[0]
            prompts.append(
                (
                    key,
                    len(text.strip().splitlines()),
                    _origin(shared, local, table, "system_prompt"),
                )
            )
    return prompts


def _agent_config(shared: dict, local: dict) -> list[tuple[str, list[str], str]]:
    """``(key, declared setting keys, origin)`` for the agent-CLI config tables.

    Reported by KEY, not by value: the point is which knobs the repo turns on someone's agent
    (``hooks``, ``permissions``, ``model``), and the values are one `fy config diff` away. Codex's
    are the flattened dotted paths the launcher actually emits, so what's listed here is what
    reaches the CLI."""
    from .box import _codex_overrides

    tables = (
        ("claude", "settings", sorted(config.claude_settings())),
        # …the flattened dotted paths, so what's listed is exactly what the `-c` flags carry.
        ("codex", "config", [o.partition("=")[0] for o in _codex_overrides(config.codex_config())]),
    )
    return [
        (f"[{table}.{sub}]", keys, _origin(shared, local, table, sub))
        for table, sub, keys in tables
        if keys
    ]


def _ignored(
    cfg: config.Config, shared: dict, local: dict
) -> list[tuple[str, list[str], str, str]]:
    """Which :data:`IGNORED_KEYS` this config actually carries, with the values it declares — so the
    report names them (`fy allow add github.com …`) instead of saying "something here is stale"."""
    found: list[tuple[str, list[str], str, str]] = []
    proxy = cfg.toml.get("proxy")
    if isinstance(proxy, dict) and isinstance(proxy.get("allow"), list):
        found.append(
            (
                "[proxy] allow",
                [str(h) for h in proxy["allow"]],
                IGNORED_KEYS["proxy.allow"],
                _origin(shared, local, "proxy", "allow"),
            )
        )
    vscode = cfg.toml.get("vscode")
    if isinstance(vscode, dict) and vscode.get("workspace_file") is not None:
        found.append(
            (
                "[vscode] workspace_file",
                [str(vscode["workspace_file"])],
                IGNORED_KEYS["vscode.workspace_file"],
                _origin(shared, local, "vscode", "workspace_file"),
            )
        )
    github = config.retired_github_table()
    if github is not None:
        found.append(
            (
                "[plugins.github]",
                [f"{key} = {value}" for key, value in github.items()],
                IGNORED_KEYS["plugins.github"],
                _origin(shared, local, "plugins", "github"),
            )
        )
    machine = cfg.toml.get("machine")
    compose = machine.get("compose") if isinstance(machine, dict) else None
    if compose is not None and str(compose).strip().lower() != "vm":
        found.append(
            (
                "[machine] compose",
                [printable(repr(compose))],
                IGNORED_VALUES["machine.compose"],
                _origin(shared, local, "machine", "compose"),
            )
        )
    if OPT_IN in config.compose_env():
        found.append(
            (
                f"{OPT_IN} in [project] compose_env",
                [OPT_IN],
                IGNORED_VALUES[f"project.compose_env.{OPT_IN}"],
                _origin(shared, local, "project", "compose_env"),
            )
        )
    ports = cfg.toml.get("ports")
    if isinstance(ports, dict) and (reserved := config.ignored_port_keys(ports)):
        found.append(
            (
                "[ports]",
                [printable(k) for k in reserved],
                IGNORED_VALUES["ports"],
                _origin(shared, local, "ports"),
            )
        )
    inject_origin = _origin(shared, local, "inject")
    for key in ("minter", "token_env"):
        rows = [e for e in config.inject_specs() if e.get(key)]
        if rows:
            found.append(
                (
                    f"[[inject]] {key}",
                    [f"{e.get('switch', '?')} = {e[key]}" for e in rows],
                    IGNORED_KEYS[f"inject.{key}"],
                    inject_origin,
                )
            )
    return found


def collect(cfg: config.Config, mode: dict) -> Exposure:
    """Gather ``cfg``'s widenings. Bind ``cfg`` first (``with config.using(cfg)``) — every helper
    reads through the module config functions, so the caller's binding is what selects the
    checkout."""
    from .allowlist import (
        build_hosts,
        covered,
        declined,
        declined_follows,
        default_deny,
        describe,
        follow_covered,
        live_follows,
        live_hosts,
    )
    from .plugins.proxy import _resolve_passthrough

    drift = configpin.inspect(cfg)
    shared, local = _files(cfg)
    entries = config.proxy_passthrough()
    refs, unknown, literals = _passthrough_parts(entries)
    resolved = _resolve_passthrough(entries)
    proxy = cfg.toml.get("proxy")
    runtime, for_builds, refused = live_hosts(), build_hosts(), declined()
    follows, unfollowed = live_follows(), declined_follows()

    def status(e: dict) -> str:
        if "*" in refused:
            return "store unreadable"
        if e.get("redirects_to"):  # a follow grant: answered apart from the source's own grant
            if follow_covered(e["host"], e["redirects_to"], follows):
                return "granted"
            return "declined" if e["host"] in unfollowed else "pending"
        # A build grant lets only a host-started build through; it answers a build ask only.
        # A whole-host grant answers a path ask (allowlist.covered).
        if covered(e["host"], runtime) or (
            e.get("when") == "build" and covered(e["host"], for_builds)
        ):
            return "granted"
        return "declined" if e["host"] in refused else "pending"

    recommended = [(describe(e), e["why"], status(e)) for e in config.proxy_recommend()]
    # SystemExit is a BaseException: raised here it would end `fy doctor` partway through.
    try:
        openings, openings_error = config.machine_firewall_allow(), ""
    except SystemExit as e:
        openings, openings_error = [], str(e)
    return Exposure(
        label=drift.label,
        adopted=drift.pinned_digest(),
        drifted=drift.changed,
        unread=drift.refused_note() if (config.in_box() or not drift.pinned_exists) else "",
        in_box=config.in_box(),
        bundle_refs=refs,
        unknown_refs=unknown,
        literals=literals,
        declared=isinstance(proxy, dict) and proxy.get("passthrough") is not None,
        hosts=len(resolved),
        wildcards=sum(1 for h in resolved if h.startswith("*.")),
        blind_git_hosts=[h for h in _GIT_HOSTS if _covers(resolved, h)],
        passthrough_origin=_origin(shared, local, "proxy", "passthrough"),
        targets=_targets(cfg, mode, _origin(shared, local, "inject"), shared, local),
        prompts=_prompts(shared, local),
        agent_config=_agent_config(shared, local),
        disabled=[
            (f"[{path}]", LOCAL if in_local else SHARED)
            for path, in_local in config.disabled_blocks(shared, local)
        ],
        recommended=recommended,
        recommend_origin=_origin(shared, local, "proxy", "recommend"),
        recommend_dropped=config.proxy_recommend_dropped(),
        ignored=_ignored(cfg, shared, local),
        renamed=[
            (old, new, LOCAL if in_local else SHARED)
            for old, new, in_local in config.renamed_keys(shared, local)
        ],
        vscode_origin=_origin(shared, local, "vscode") if config.vscode_enabled() else None,
        compose_env=(
            (config.compose_env(), _origin(shared, local, "project", "compose_env"))
            if config.compose_env()
            else None
        ),
        openings=[(o.to, o.port, o.why) for o in openings],
        openings_origin=_origin(shared, local, "machine", "firewall_allow"),
        openings_error=openings_error,
        wall=config.machine_wall(),
        host_wall=config.machine_host_wall(),
        enforcing=default_deny(),
    )


def render(exp: Exposure) -> list[str]:
    """The full inventory, as lines. Ordered by how much a reader should care: what isn't
    decrypted, where credentials go, what steers the agent, what's stale.

    Every line is read as text (:func:`foldyard.term.printable`) on its way out: most carry what
    the config wrote, which the box can write — and an entry made of escapes could erase the line
    naming the widening before it. Only the printed copy: the values in ``exp`` stay the data the
    proxy matches."""
    if exp.in_box:
        where = f"[{exp.label} · box view: this checkout, not the copy the host adopted]"
    elif not exp.adopted:
        where = f"[{exp.label} · nothing adopted yet — this is the working tree]"
    elif exp.drifted:
        where = f"[{exp.label} · adopted {exp.adopted} — the checkout DIFFERS (`fy config diff`)]"
    else:
        where = f"[{exp.label} · adopted {exp.adopted}]"
    out = [f"Repo-declared widenings — what foldyard.toml asks the HOST to allow   {where}", ""]
    if exp.unread:
        out += [f"  ⚠ {exp.unread}.", ""]

    if exp.openings_error:
        out.append(f"  ⚠ {exp.openings_error.removeprefix('✗ ')}")
        out.append("    The VM never applies an invalid list; fix the entry.")
        out.append("")
    if exp.openings:
        out.append(
            f"  direct openings      [machine] firewall_allow{_shared_note(exp.openings_origin)}"
        )
        out.append("    These bypass the proxy: not logged, not decrypted, no allowlist.")
        for net, port, why in exp.openings:
            out.append(f"    {net} tcp/{port} — {why}")
        out.append("")

    out.append(f"  capture exemptions   [proxy] passthrough{_shared_note(exp.passthrough_origin)}")
    source = (
        " ".join(exp.bundle_refs)
        if exp.declared
        else f"not declared → defaults to {' '.join(config.DEFAULT_PASSTHROUGH)}"
    )
    out.append(
        f"    {source} → {_plural(exp.hosts, 'host', 'hosts')} · "
        f"{_plural(exp.wildcards, 'wildcard suffix', 'wildcard suffixes')}"
        if exp.hosts
        else f"    {source or '(empty list)'} → nothing exempt: every host is decrypted"
    )
    if exp.hosts:
        out.append("    These are TLS-tunnelled: SNI only, no method/path/body logged.")
        out.append("    Nor is a git push through one refused: the proxy sees a push only where it")
        out.append("    decrypts.")
    if exp.blind_git_hosts:
        out.append(
            f"    ⚠ git pushes to {', '.join(exp.blind_git_hosts)} can't be refused: a credential "
            "that reaches the box could push there."
        )
    out.append(
        f"    Declared literally here: {', '.join(exp.literals)}"
        if exp.literals
        else "    Declared literally here: none — every entry resolves to package data."
    )
    for ref in exp.unknown_refs:
        out.append(f"    ⚠ @{ref} matches no bundle — it expands to NOTHING (a typo trusts LESS)")
    out.append("")

    out.append("  injection targets   where a minted credential is delivered")
    if not exp.targets:
        out.append("    none — no injector is declared or active.")
    for t in exp.targets:
        state = ("ON · HELD BACK" if t.held_back else "ON") if t.active else "off"
        out.append(f"    {t.host}   ← {t.source}  [{state}]{_shared_note(t.origin)}")
        out += [f"      {line}" for line in t.held_back]
        out.append(
            "      Host is REPO CONFIG: adopting a change here re-points the credential."
            if t.from_config
            else "      Host fixed in package code, not config."
        )
        out += [f"      {line}" for line in t.scope]
    out.append("")

    if exp.prompts or exp.agent_config:
        out.append("  agent steering")
        for key, lines, origin in exp.prompts:
            who = "every colleague's agent" if origin == SHARED else "your agent"
            out.append(f"    {key} — {lines} lines prepended to {who}.{_shared_note(origin)}")
        for key, keys, origin in exp.agent_config:
            who = "every colleague's agent" if origin == SHARED else "your agent"
            out.append(
                f"    {key} — {_plural(len(keys), 'setting', 'settings')} passed to {who} on the "
                f"command line: {', '.join(keys)}.{_shared_note(origin)}"
            )
        out.append("")

    if exp.recommended:
        out.append(
            "  recommended egress   [proxy] recommend — the repo ASKS, this host answers"
            f"{_shared_note(exp.recommend_origin)}"
        )
        for host, why, status in exp.recommended:
            mark = {"granted": "✓", "declined": "✗"}.get(status, "·")
            out.append(f"    {mark} {host}{' — ' + why if why else ''}  [{status}]")
        if any(status == "pending" for _h, _w, status in exp.recommended):
            out.append("    Answer the pending ones with `fy allow sync` (or the TUI).")
        out.append("")
    if exp.recommend_dropped:
        out.append(
            "  ignored recommendations   [proxy] recommend entries that are neither a host nor a"
            f" path grant{_shared_note(exp.recommend_origin)}"
        )
        for entry in exp.recommend_dropped:
            out.append(f"    ✗ {entry}")
        out.append(
            "    A host is `pypi.org` or `*.example.com`; a path grant `host/dir/` (no glob, port,"
            " query or `..`)."
        )
        out.append("")

    if exp.disabled:
        out.append("  disabled blocks   declared, then switched off with `disabled = true`")
        for path, origin in exp.disabled:
            who = "for everyone" if origin == SHARED else "on this machine only"
            out.append(
                f"    {path} — removed from the resolved config, {who}.{_shared_note(origin)}"
            )
        out.append("")

    if exp.vscode_origin is not None:
        out.append(f"  editor attach   [vscode] — `fy code`{_shared_note(exp.vscode_origin)}")
        out.append(
            "    The attach forwards the SSH agent VS Code holds and its git-credential store "
            "into the box:"
        )
        out.append(
            "    `fy code` hands it an EMPTY agent (by construction) and defaults the git bridge "
            "off (workspace"
        )
        out.append(
            "    settings can re-arm it); the box unsets + reaps either way; the allowlist fences "
            "CONNECT to :443."
        )
        out.append("    `fy verify` in the box reports what is left, incl. a re-armed workspace.")
        out.append("")

    if exp.compose_env is not None:
        names, origin = exp.compose_env
        out.append(f"  host environment   [project] compose_env{_shared_note(origin)}")
        out.append(f"    {', '.join(names)}")
        out.append("    Passed to the compose client, which runs in the VM: a `${NAME}` in any")
        out.append(
            "    compose file hands the value to a container — readable from the box, which can "
            "edit them."
        )
        out.append("")

    if exp.ignored:
        out.append("  ⚠ ignored keys — these read as security config, but nothing consumes them")
        for key, values, fix, origin in exp.ignored:
            out.append(
                f"    {key} — {_plural(len(values), 'entry', 'entries')}: "
                f"{', '.join(values)}{_shared_note(origin)}"
            )
            out.append(f"      {fix}")
        out.append("")

    if exp.renamed:
        out.append("  ⚠ renamed keys — still honoured under the old name; rename them")
        for old, new, origin in exp.renamed:
            out.append(f"    {old} → {new}{_shared_note(origin)}")
        out.append("")

    out.append(f"  Not counted — runs in the VM, not on your computer: {' · '.join(BOX_SCOPED)}")
    opened = (
        f", {_plural(len(exp.openings), 'direct opening', 'direct openings')}"
        if exp.openings
        else ""
    )
    wall = (
        f"VM firewall ON{' (host firewall too)' if exp.host_wall else ''}{opened}"
        if exp.wall
        else "VM firewall OFF — proxy routing is cooperative"
    )
    allowlist = "allowlist ENFORCING" if exp.enforcing else "allowlist observing only"
    out.append(f"  Context: egress {wall} · {allowlist}.")
    if not exp.wall:
        out.append("    So the exemptions above bound what is LOGGED, not what can leave.")
    return [printable(line) for line in out]


def doctor_row(exp: Exposure) -> tuple[bool | None, str, str]:
    """``(ok, good, bad)`` for :func:`foldyard.devmode._config_pin_check`'s sibling row. WARN only
    for :attr:`Exposure.concerns` — config that reads as a control and isn't. Declaring a literal
    passthrough host or an injector is legitimate; it belongs in the report, not in a nag that
    never goes away."""
    detail = f"{exp.hosts} hosts exempt from capture"
    targets = [t for t in exp.targets if t.active and not t.held_back]
    detail += f", {len(targets)} injector target{'' if len(targets) == 1 else 's'} live"
    held = sum(1 for t in exp.targets if t.active and t.held_back)
    if held:
        # The `credential overlap` row fails with the fix; this one only keeps its count honest.
        detail += f", {held} held back by an overlap"
    pending = sum(1 for _h, _w, status in exp.recommended if status == "pending")
    if pending:
        # A pending recommendation is an outstanding OFFER, not a misconfiguration — it rides the
        # green row's detail (the gate and `fy allow sync` already ask) rather than WARNing.
        detail += f", {pending} recommended host{'' if pending == 1 else 's'} unanswered"
    if exp.concerns:
        # None ⇒ WARN, like the `adopted config` row: the posture is safe, the CONFIG is
        # misleading. A fail would say the yard is unsafe, which it isn't.
        return (None, "config widenings", f"{'; '.join(exp.concerns)} — `fy config widenings`")
    return (True, "config widenings", f"{detail} — `fy config widenings`")
