"""Keyless agent auth — the credential taxonomy + the host-side capture of the real secret.

The prize (ADR-0008): the box runs Claude Code / Codex / GitHub Copilot with a PLACEHOLDER
credential and the egress proxy rewrites it in flight with the real one, which lives ONLY in
``~/.foldyard/<project>/host.env`` on the host — never in the box, never in the repo. The same shape
as an ``[[inject]]`` rule (a dummy in the box + the ``static_token`` minter on the host).

This module owns two things, both stdlib-only so the agent plugins can import the taxonomy on the
registry hot path:

  - **The taxonomy** (:data:`CLAUDE_KEYLESS`, :data:`CLAUDE_KEYLESS_HOST`): per keyless MODE, the
    box env var to bake a dummy into, the auth HEADER the client then emits, the DUMMY value, and —
    for the OAuth/``authorization`` case the ``value_prefix`` the proxy must prepend (``Bearer ``).
    The plugin reads this to derive its :class:`~foldyard.plugins.InjectRule` + dummy ``box_args``;
    the capture below reads it to know which host.env var to store under.

  - **The capture** (:func:`classify`, :func:`ensure_cred`): on ``fy box up`` (host, TTY) with a
    keyless mode configured and no matching cred in host.env yet, prompt ONCE for "an API key or
    token", classify it by prefix (no need to ask which — ``sk-ant-api`` → Claude key,
    ``sk-ant-oat`` → Claude OAuth, ``sk-`` → OpenAI/Codex key, ``github_pat_`` → a Copilot-only
    fine-grained PAT), and append it to host.env. Copilot's broader ``oauth`` rung mints its token
    host-side instead, so nothing is pasted or stored for it. The
    I/O (prompt/echo) is injected so the logic is pure + unit-testable.

And one posture convenience beside them, :func:`seed_posture`: a worktree's FIRST adoption mirrors
main's keyless axes into its posture, so its box comes up injectable. It reaches into devmode only
when called (lazily), keeping the import above stdlib-only.
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import shlex
import stat
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Config

# ── the keyless credential taxonomy ────────────────────────────────────────────────────────────

# The Anthropic host whose auth header the Claude keyless injector rewrites.
CLAUDE_KEYLESS_HOST = "api.anthropic.com"

# Claude keyless modes → how the box authenticates keylessly. ``env`` is the var the box bakes a
# ``dummy`` into (so the client sends ``header``); the proxy overwrites ``header`` on
# CLAUDE_KEYLESS_HOST with the real value from the SAME-named host.env var. ``value_prefix`` is what
# the proxy prepends to that value (egress_proxy.py overwrites verbatim, so the ``Bearer `` for the
# OAuth ``authorization`` case is carried here — the bare token stays in host.env).
#   api-key  — ``sk-ant-api…`` keys: ``x-api-key`` carries the key bare (no prefix).
#   oauth    — ``sk-ant-oat…`` tokens (≈1yr, no refresh → static injection): the client sends
#              ``authorization: Bearer <token>`` (+ auto ``anthropic-beta``), so prepend Bearer.
# ``how`` is the one-line "where do I get this?" hint echoed at the capture prompt (below) — so a
# first-timer isn't left guessing what to paste. ``prefix`` is what a real value starts with: the
# Secret the agent plugin declares globs on it, and it must agree with ``_CLASSIFY`` below.
CLAUDE_KEYLESS: dict[str, dict[str, str]] = {
    "api-key": {
        "env": "ANTHROPIC_API_KEY",
        "header": "x-api-key",
        "dummy": "sk-ant-dummy",
        "value_prefix": "",
        "how": "create one at https://console.anthropic.com/settings/keys",
        "prefix": "sk-ant-api",
    },
    "oauth": {
        "env": "CLAUDE_CODE_OAUTH_TOKEN",
        "header": "authorization",
        "dummy": "sk-ant-oat-dummy",
        "value_prefix": "Bearer ",
        "how": "run `claude setup-token` on your computer to mint one",
        "prefix": "sk-ant-oat",
    },
}

# The OpenAI host whose Authorization header the Codex keyless injector rewrites, and the Codex
# modes. ``api-key``: the box bakes a dummy ``OPENAI_API_KEY``; the client sends ``Authorization:
# Bearer <dummy>``; the proxy rewrites it with ``Bearer `` + the real key from host.env. (ChatGPT-
# subscription/OAuth keyless is deferred — see config.codex_keyless — so it's absent here.)
CODEX_KEYLESS_HOST = "api.openai.com"
CODEX_KEYLESS: dict[str, dict[str, str]] = {
    "api-key": {
        "env": "OPENAI_API_KEY",
        "header": "Authorization",
        "dummy": "sk-dummy",
        "value_prefix": "Bearer ",
        "how": "create one at https://platform.openai.com/api-keys",
        "prefix": "sk-",
    },
}


# The GitHub Copilot CLI's keyless targets. The box bakes a dummy ``COPILOT_GITHUB_TOKEN`` and the
# proxy rewrites ``Authorization`` in flight. Copilot talks to a PLAN-SPECIFIC API host
# (business/individual/enterprise), and it ALWAYS validates the token against ``api.github.com``
# before any Copilot call — so every host that can carry it is listed, rather than guessing which
# plan the operator's seat is on. A rule names the dummy (so a shared host can tell this credential
# from another's), and ``any_scheme`` (set by the plugin) covers the schemes a GitHub client may
# use: ``Bearer <dummy>``, ``token <dummy>``, or the bare value. The proxy overwrites the header on
# those hosts, so a token obtained in the box is never forwarded.
#   ``api-key`` — a Copilot-ONLY fine-grained PAT (``github_pat_…``): resource owner your personal
#                 account, Account permissions → Copilot Requests, NO repository access. It is
#                 injected on api.github.com with no path limit, so it must be able to do nothing
#                 there but Copilot — that is how "the credential owns its scope" (ADR-0031) holds.
#                 OAuth/user tokens (``gho_``/``ghu_``) are NOT accepted here: they carry your whole
#                 GitHub identity, and classic ``ghp_`` PATs are refused by Copilot itself.
#   ``oauth``   — no paste: the host-side ``gh-cli`` minter supplies `gh auth token`, so it is the
#                 same broad token the ``gh-cli`` kind injects on an emergency switch. The plugin
#                 therefore limits its api.github.com rule to ``/copilot_internal/`` and makes the
#                 switch emergency (TTL + auto-revert); the token still reaches Copilot's own hosts,
#                 including the GitHub MCP endpoint, which is what the time limit bounds.
COPILOT_KEYLESS_HOSTS = (
    "api.github.com",  # token validation + `copilot_internal/*` (the first call of every session)
    "api.githubcopilot.com",
    "api.individual.githubcopilot.com",
    "api.business.githubcopilot.com",
    "api.enterprise.githubcopilot.com",
    "copilot.github.com",
    "cafe.github.com",  # Copilot auth/entitlement
    "exp.business.githubcopilot.com",  # business-plan experiments/config
)
# ``prefix`` is empty for oauth: nothing is pasted or stored for that rung, so there is no shape for
# the classifier to name. `value_prefix` belongs to the api-key rung only (the static minter returns
# the bare PAT); the gh-cli minter already returns `Bearer <token>`.
COPILOT_KEYLESS: dict[str, dict[str, str]] = {
    "api-key": {
        "env": "COPILOT_GITHUB_TOKEN",
        "header": "Authorization",
        "dummy": "gho_foldyarddummy",
        "value_prefix": "Bearer ",
        "how": (
            "create a fine-grained PAT (github_pat_…) at "
            "https://github.com/settings/personal-access-tokens/new — resource owner your personal "
            "account, Account permissions → Copilot Requests only, NO repository access"
        ),
        "prefix": "github_pat_",
    },
    "oauth": {
        "env": "COPILOT_GITHUB_TOKEN",
        "header": "Authorization",
        "dummy": "gho_foldyarddummy",
        "value_prefix": "",
        "how": "no paste — `fy mode copilot=on ttl=30m` uses `gh auth token` on your computer",
        "prefix": "",
    },
}


# Codex ChatGPT-subscription keyless: the box can't use a dummy ENV var (chatgpt mode reads
# ~/.codex/auth.json, not OPENAI_API_KEY), so it's structurally different from the api-key modes
# above and handled directly in the codex plugin. The proxy injects Authorization on this host+path;
# the account_id is baked into the box's dummy auth.json (an identifier, not a secret), and the
# Bearer access token is minted+refreshed host-side from the host's real auth.json. The paths are
# the API and the startup "workspace routing discovery" (codex ≥ 0.157), which aborts the session on
# a 401 — each named exactly, so the session reaches nothing else on chatgpt.com.
CODEX_CHATGPT_HOST = "chatgpt.com"
CODEX_CHATGPT_PATH_PREFIXES = ("/backend-api/codex", "/backend-api/wham/accounts/check")
_FAR_FUTURE_EXP = 4102444800  # 2100-01-01 — codex refreshes at exp-5min, so this never triggers


def codex_auth_json_path() -> Path:
    """The host's Codex credential file the ChatGPT minter reads/refreshes:
    ``$CODEX_HOME``/auth.json (default ``~/.codex/auth.json``). The same path codex itself uses,
    so there's ONE source of truth — the minter refreshing it keeps a real codex on the host
    working too."""
    base = os.environ.get("CODEX_HOME")
    return (Path(base) if base else Path.home() / ".codex").expanduser() / "auth.json"


def codex_account_id(path: Path | None = None) -> str | None:
    """The ChatGPT ``account_id`` from the host's ``auth.json`` (``tokens.account_id``), or ``None``
    if absent/unreadable/not-chatgpt. Read host-side at box-up to bake into the box's dummy
    auth.json (so codex sends the right ``ChatGPT-Account-Id`` header). An id, not a secret."""
    try:
        data = json.loads((path or codex_auth_json_path()).read_text())
    except (OSError, ValueError):
        return None
    tokens = data.get("tokens")
    return tokens.get("account_id") if isinstance(tokens, dict) else None


def _dummy_jwt(exp: int) -> str:
    """A structurally-valid JWT (dummy, unverified signature) carrying just an ``exp`` claim. codex
    reads ``exp`` to decide whether to refresh (it never verifies its OWN token's signature), so a
    far-future exp makes the box's codex treat the dummy as fresh and NEVER refresh it (it would
    otherwise hit the dummy refresh token). The signature segment must be NON-EMPTY — codex rejects
    a JWT whose third segment is empty with "invalid ID token format" — so emit a fixed dummy one.
    Not on the hot path — built only when box_bootstrap writes the file."""

    def seg(obj: dict) -> str:
        return (
            base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode())
            .rstrip(b"=")
            .decode()
        )

    signature = base64.urlsafe_b64encode(b"fy-dummy-signature").rstrip(b"=").decode()
    return f"{seg({'alg': 'none', 'typ': 'JWT'})}.{seg({'exp': exp})}.{signature}"


def codex_chatgpt_dummy_token() -> str:
    """The dummy access (and id) token in the box's ChatGPT auth.json — deterministic, so the
    proxy can recognise it on the wire while the axis is at rest."""
    return _dummy_jwt(_FAR_FUTURE_EXP)


def dummy_codex_auth_json(account_id: str) -> str:
    """The box's dummy ``~/.codex/auth.json`` for ChatGPT keyless: ``auth_mode: chatgpt`` + a
    far-future-exp dummy access/id token (so codex in the box never refreshes) + a dummy refresh
    token + the REAL ``account_id`` (so it emits the right ``ChatGPT-Account-Id``). codex thus sends
    ``Authorization: Bearer <dummy>`` + the account header, and the proxy overwrites the Bearer with
    the freshly-minted real token in flight. The real access/refresh tokens never enter the box."""
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": {
                "id_token": codex_chatgpt_dummy_token(),
                "access_token": codex_chatgpt_dummy_token(),
                "refresh_token": "fy-dummy-refresh-token-never-used",
                "account_id": account_id,
            },
            "last_refresh": "2099-01-01T00:00:00Z",
        },
        indent=2,
    )


def at_rest_message(agent: str, axis: str) -> str:
    """What the proxy tells the box's agent when it sends its dummy with ``axis`` at rest (the
    :class:`~foldyard.plugins.HeldCredential` answer). The agent prints it as the API's error, so
    it has to carry the fix — and say where to run it, since the box can't."""
    return (
        f"foldyard: {agent}'s credential mode is off (or its time limit ran out), so this box "
        f"only holds a placeholder token and the proxy did not send this request. Switch it on "
        f"from your computer, not in the box: `fy mode {axis}=on` (or `fy tui`)."
    )


def held_dummy(taxonomy: dict, kind: str) -> tuple[str, str] | None:
    """``(header, the whole value the box sends)`` for a keyless ``kind``'s dummy, or ``None``."""
    spec = taxonomy.get(kind)
    return (spec["header"], spec["value_prefix"] + spec["dummy"]) if spec else None


def inject_spec(taxonomy: dict, host: str, kind: str, label: str) -> dict | None:
    """The ``[[inject]]``-style spec dict for a keyless mode (host + header + token_env + the scheme
    value_prefix + the dummy the box sends), or ``None`` if ``kind`` isn't in ``taxonomy``. The
    agent plugin feeds this to ``inject._spec_to_rule`` to build its
    :class:`~foldyard.plugins.InjectRule` — so claude + codex derive their rule identically,
    without either importing the other. Pure (no plugins import)."""
    spec = taxonomy.get(kind)
    if spec is None:
        return None
    return {
        "host": host,
        "header": spec["header"],
        "token_env": spec["env"],
        "value_prefix": spec["value_prefix"],
        # Static long-lived key/token — no rotation benefit to a 401 re-mint (re-reading the same
        # host.env value wouldn't fix a real 401).
        "replay_on_401": False,
        # The header value the box's client sends with the baked dummy — exactly, scheme included
        # (``held_dummy``): how a request on a host shared with another injector names this one.
        "dummies": (spec["value_prefix"] + spec["dummy"],),
        "label": label,
    }


def dummy_box_args(taxonomy: dict, kind: str) -> list[str]:
    """The ``-e <ENV>=<dummy>`` the box bakes so the client emits a (rewritable) auth header — for
    the keyless ``kind`` in ``taxonomy``, or ``[]`` if unknown. The real value never enters the box;
    the proxy overwrites it in flight. Shared by the claude + codex plugins' ``box_args``."""
    spec = taxonomy.get(kind)
    return ["-e", f"{spec['env']}={spec['dummy']}"] if spec else []


# ── no in-box login (ADR-0008, amended 2026-11-18) ───────────────────────────────────────────
#
# Keyless is the only supported way an agent is credentialed. A `[claude]`/`[codex]`/`[copilot]`
# without `keyless` is refused at launch (:func:`no_keyless_block`), and a login made in the box
# anyway — the box is root, so nothing can stop one — is found by `fy verify` and `fy doctor` in
# the files the agents themselves write it to. Read in the box, of the box's own files.


def no_keyless_here(table: str) -> str:
    """:func:`no_keyless_block` for the checkout this process is in. Whether it holds a
    ``foldyard.local.toml`` only chooses the hint, so a plain look at the path is enough."""
    from . import config

    local = config.repo_root() / "foldyard.local.toml"
    return no_keyless_block(table, config.active_worktree(), has_local=os.path.lexists(local))


def no_keyless_block(table: str, worktree: str = "", *, has_local: bool = False) -> str:
    """The refusal for a declared ``[claude]``/``[codex]``/``[copilot]`` with no ``keyless``: why,
    and the one line that fixes it, in the personal file — which credential you pay for is yours,
    and a ``keyless`` in the shared file prompts every colleague for one they may not have. In a
    ``worktree``, main's file usually says it already and the worktree's copy is what's missing,
    so it also says how to bring that along — unless it ``has_local`` a file of its own, which
    ``fy worktree init`` keeps: then the edit above is the fix. The name is printed inert: a box
    can make one."""
    kinds = {
        "claude": (
            ('"oauth"', "a token from `claude setup-token` on your computer"),
            ('"api-key"', "an Anthropic API key"),
        ),
        "codex": (
            ('"chatgpt"', "your ChatGPT subscription (`codex login` on your computer once)"),
            ('"api-key"', "an OpenAI API key"),
        ),
        "copilot": (
            ('"api-key"', "a Copilot-only fine-grained PAT (recommended)"),
            ('"oauth"', "your `gh` token, via a timed emergency switch"),
        ),
    }[table]
    choices = "".join(f"\n      keyless = {k:<11}# {why}" for k, why in kinds)
    text = (
        f"✗ [{table}] has no `keyless`: foldyard no longer supports logging in inside the box,\n"
        "    where the login is a real credential every box of the project can read (ADR-0008).\n"
        "    Choose how your computer supplies it, in foldyard.local.toml (personal, gitignored):\n"
        f"      [{table}]{choices}\n"
        "    (one of them), then retry; you'll be asked to adopt the change."
    )
    if worktree and not has_local:
        from .term import printable  # lazy: this module stays stdlib-only at import

        name = printable(shlex.quote(worktree))
        text += (
            "\n    This worktree has no foldyard.local.toml: if main's says it already,"
            "\n    `fy worktree init "
            f"{name}` on your computer copies main's adopted one."
        )
    return text


def claude_stored_login(config_dir: Path, state: Path | None = None) -> list[str]:
    """Where Claude Code has stored a real login under ``config_dir`` (its ``CLAUDE_CONFIG_DIR``):
    ``.credentials.json`` holding anything (its OAuth login), or a Console API key kept in
    ``.claude.json`` (``primaryApiKey``). A keyless box's Claude writes neither: its credential is
    the dummy in the environment. A ``.credentials.json`` that is empty or holds only empty values
    (whatever a logout leaves) is no login; one that can't be read counts, as Codex's ``auth.json``
    does — it exists only to hold a credential. An unreadable ``.claude.json`` is not a finding:
    it's Claude's state file, rewritten constantly, and a torn read isn't a credential. ``state``
    is where that state file is when it isn't in ``config_dir``: without ``CLAUDE_CONFIG_DIR``
    Claude keeps it beside ``~/.claude``, at ``~/.claude.json``."""
    found: list[str] = []
    creds = config_dir / ".credentials.json"
    if creds.exists():
        try:
            text = creds.read_text()
            held = json.loads(text) if text.strip() else {}
        except (OSError, ValueError):
            held = True  # can't vouch for it
        if held is True or not isinstance(held, dict) or any(held.values()):
            found.append(str(creds))
    state = state or config_dir / ".claude.json"
    try:
        data = json.loads(state.read_text())
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict) and data.get("primaryApiKey"):
        found.append(f"{state} (primaryApiKey)")
    return found


def codex_stored_login(codex_home: Path) -> list[str]:
    """``[auth.json]`` when Codex's ``auth.json`` under ``codex_home`` holds anything but foldyard's
    own dummy: a real ``OPENAI_API_KEY`` (``codex login --api-key``) or real ChatGPT tokens
    (``codex login``). ChatGPT keyless seeds :func:`dummy_codex_auth_json` there, whose tokens are
    the known dummies; api-key keyless writes no file. A file that can't be read as JSON counts:
    it exists only to hold a credential, so verify can't vouch for it."""
    path = codex_home / "auth.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return [str(path)]
    if not isinstance(data, dict):
        return [str(path)]
    key = data.get("OPENAI_API_KEY")
    if key and key != CODEX_KEYLESS["api-key"]["dummy"]:
        return [str(path)]
    tokens = data.get("tokens") or {}
    if not isinstance(tokens, dict):
        return [str(path)]
    dummies = {
        "id_token": codex_chatgpt_dummy_token(),
        "access_token": codex_chatgpt_dummy_token(),
        "refresh_token": "fy-dummy-refresh-token-never-used",
    }
    if any(tokens.get(name) and tokens[name] != dummy for name, dummy in dummies.items()):
        return [str(path)]
    return []


# A real GitHub credential can reach a box's Copilot home via the CLI's OWN `storeTokenPlaintext`
# setting (a token in the CLI-managed JSONC config.json when no system keychain exists). That file's
# shape is CLI-version-dependent and CLI-owned, so this looks for a token-SHAPED VALUE anywhere in
# it, never for a particular key — and never edits the file. The `loggedInUsers` rows are NOT the
# signal: a keyless session legitimately names its user there. Length floor keeps a key such as
# `gho_id` from reading as a credential; real tokens are 40+ characters. Only paths are returned,
# never the value itself, so a token cannot reach verify/doctor output or logs.
_COPILOT_TOKEN_SHAPE = re.compile(r"github_pat_[A-Za-z0-9_]{20,}|gh[pou]_[A-Za-z0-9_]{20,}")


def copilot_stored_token(copilot_home: Path) -> list[str]:
    """``$COPILOT_HOME/config.json`` when it holds a real-looking GitHub token: the path, or ``[]``.
    Unlike Codex's auth.json — a file that exists only to hold a credential — this file is ordinary
    CLI state, so its mere presence (or an unreadable one) is not a finding; only a token value is.
    foldyard's dummy is exempt. Read-only: foldyard never writes this CLI-managed JSONC file."""
    path = copilot_home / "config.json"
    try:
        text = path.read_text()
    except OSError:
        return []
    dummy = COPILOT_KEYLESS["api-key"]["dummy"]
    return [str(path)] if any(m != dummy for m in _COPILOT_TOKEN_SHAPE.findall(text)) else []


def stored_login_rows(
    label: str, found: list[str], leaks: list[str], remove: str
) -> list[tuple[str, str]]:
    """`fy verify`'s rows for one agent in the box: a FAIL per stored login (``found``) and per
    credential env var holding more than the dummy (``leaks``), else one pass. ``remove`` is how
    to get rid of a stored login, said in the failure."""
    rows = [("fail", f"{label} login stored in the box: {path} — {remove}") for path in found] + [
        (
            "fail",
            f"{name} holds a real-looking {label} credential — the box should hold only the dummy",
        )
        for name in leaks
    ]
    return rows or [
        ("pass", f"no {label} login stored in the box (keyless: it stays on your computer)")
    ]


def stored_login_detail(found: list[str], remove: str) -> str:
    """`fy doctor`'s detail for a stored login: where, and how to remove it."""
    return f"real login stored in the box: {', '.join(found)} — {remove}"


def credential_env_leaks(taxonomy: dict, environ) -> list[str]:
    """The names, among ``taxonomy``'s credential env vars, that hold something other than
    foldyard's dummy for them. Unset or empty is fine: no credential at all."""
    out: list[str] = []
    for spec in taxonomy.values():
        value = environ.get(spec["env"], "")
        if value and value != spec["dummy"] and spec["env"] not in out:
            out.append(spec["env"])
    return out


# Prefix → (host.env var, human label). Order matters: the Claude ``sk-ant-…`` prefixes are more
# specific than the bare OpenAI ``sk-`` and so must be tested first. ``sk-proj-…`` (OpenAI project
# keys) falls under ``sk-``. This is the "no need to ask which" classifier from the design.
# GitHub tokens: only the Copilot-only fine-grained PAT is pasted at the keyless prompt. ``gho_``
# and ``ghu_`` carry the operator's whole GitHub identity — the `oauth` rung mints one host-side via
# `gh auth token` instead of storing it, so a paste is refused here. ``ghp_`` is absent on purpose:
# Copilot refuses classic PATs. An unrecognised value is stored nowhere.
_CLASSIFY: list[tuple[str, tuple[str, str]]] = [
    ("sk-ant-api", ("ANTHROPIC_API_KEY", "Claude API key")),
    ("sk-ant-oat", ("CLAUDE_CODE_OAUTH_TOKEN", "Claude OAuth token")),
    ("sk-", ("OPENAI_API_KEY", "OpenAI / Codex API key")),
    ("github_pat_", ("COPILOT_GITHUB_TOKEN", "GitHub fine-grained PAT (Copilot)")),
]


def classify(secret: str) -> tuple[str, str] | None:
    """Classify a pasted secret by prefix → ``(host.env var, label)``, or ``None`` if unrecognised
    (so the caller can reject it rather than store a mystery value under the wrong name)."""
    s = secret.strip()
    for prefix, who in _CLASSIFY:
        if s.startswith(prefix):
            return who
    return None


# ── host.env read / append (matches supervisor.load_host_env's KEY=VALUE parsing) ───────────────


def host_env_has(path: Path, var: str) -> bool:
    """True when host.env defines ``var`` with a NON-EMPTY value on a non-comment ``KEY=…`` line —
    the same parsing (and quote-stripping) the supervisor's ``load_host_env`` uses, so "present"
    here means "the minter will see a value". A bare ``KEY=`` placeholder counts as absent, or
    :func:`~foldyard.devmode.missing_secrets` would skip the prompt and the minter fail on
    an empty string."""
    return bool(host_env_value(path, var))


def host_env_value(path: Path, var: str) -> str:
    """``var``'s value from host.env, or ``""`` — the same KEY=VALUE parsing (and quote-stripping)
    the supervisor's ``load_host_env`` applies, so what a caller reads here is exactly what a minter
    will see in its environment: the LAST definition wins, as it does there. For CHECKING a secret's
    shape, never for logging it."""
    if not path.exists():
        return ""
    found = ""
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == var:
            found = value.strip().strip("'\"")
    return found


def append_host_env(path: Path, var: str, value: str) -> None:
    """Append ``VAR=value`` to host.env (creating it 0600), preserving any existing content. The
    file holds real secrets, so it lives OUTSIDE the repo mount (``config.host_env_file``) and is
    owner-only. We append rather than rewrite so a hand-edited host.env keeps its comments/order."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Owner-only from the first byte: an existing (possibly hand-made, looser) file is tightened
    # BEFORE the secret lands, and a new one is created 0600 at open — never written and chmod'd
    # after, which leaves the secret readable for a moment. A refused chmod propagates: better
    # no paste stored than one under a mode we can't vouch for.
    if path.exists():
        os.chmod(path, 0o600)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as fh:
        # One writer at a time: the read-modify-write is serialised on the file itself (an exclusive
        # flock held until close, as ports.py does for its registry), so two captures landing at
        # once — the TUI modal and a `fy up` prompt — can't each read the same body and have the
        # second's rewrite drop the first's line.
        fcntl.flock(fh, fcntl.LOCK_EX)
        body = fh.read()
        if body and not body.endswith("\n"):
            body += "\n"
        fh.seek(0)
        fh.truncate()
        fh.write(f"{body}{var}={value}\n")


def secret_ok(value: str, pattern: str, b64: bool) -> str | None:
    """Validate a pasted secret against a :class:`~foldyard.plugins.Secret`'s shape and return the
    string to STORE, or ``None`` when it doesn't match (so the caller stores nothing rather than a
    mystery value under the wrong name — the same rule as :func:`classify`).

    ``pattern`` is a GLOB (``fnmatch``: ``*``, ``?``, ``[seq]``), matched case-sensitively against
    the whole value — deliberately NOT a regex. It comes from a consumer's ``[[secret]]`` row, i.e.
    from repo config that anything able to write the checkout can edit, and feeding that to Python's
    backtracking ``re`` engine makes `fy box up` hangable by a crafted pattern (`(.*)*x` against a
    2 KiB paste). A glob can't nest quantifiers, so the whole class is gone rather than mitigated —
    and every real shape check here is a prefix or a substring anyway. ``|`` separates ALTERNATIVES
    (each a whole-value glob, any of which may match) — for a credential whose provider accepts
    several shapes, e.g. ``sk-ant-api*|sk-ant-oat*``.

    For a ``b64`` secret the paste must be valid base64 whose DECODED text matches, and the paste is
    stored verbatim. That's deliberately strict: host.env is single-line, so the declared ``how``
    hint ends in ``| base64`` and a raw multi-line PEM pasted into a single-line prompt would arrive
    truncated to its first line — which isn't valid base64, so it's refused loudly instead of stored
    as a broken key."""
    from fnmatch import fnmatchcase

    globs = [g for g in pattern.split("|") if g]
    if b64:
        try:
            decoded = base64.b64decode(value, validate=True).decode()
        except (ValueError, UnicodeDecodeError):
            return None
        return value if (not globs or any(fnmatchcase(decoded, g) for g in globs)) else None
    return value if (not globs or any(fnmatchcase(value, g) for g in globs)) else None


SECRET_FILE_MAX = 64 * 1024
"""The largest file a capture prompt reads for a base64 secret. A PEM private key is 2–4 KiB; a cap
keeps a mistyped path to something huge from being read whole into memory and onto one line."""


def secret_entry(value: str, secret) -> tuple[str | None, str]:
    """What one entry at a capture prompt stores for ``secret``: ``(to_store, note)``.

    A value that :func:`secret_ok` accepts is stored as it is (``note`` empty). For a ``b64`` secret
    the entry may instead be the FULL PATH of the file to store — the operator's own key file, read
    and encoded here, so the key never passes through their terminal: printing
    ``base64 < key.pem`` to copy it leaves it in scrollback and the clipboard, which a hidden prompt
    exists to avoid. The stored line is the same either way. ``note`` then names the file read.

    ``to_store`` is ``None`` when nothing should be stored, and ``note`` says why — WITHOUT
    repeating the entry: base64 may start with ``/``, so a mangled paste can look like a path, and
    what went into a hidden prompt stays hidden. Only a path that named a real file is shown.

    A relative path is never read: the prompt runs in the checkout, which the box can write, so a
    bare ``key.pem`` would be whatever the box put there. ``~/…`` and absolute paths are the
    operator's own choice; a terminal's quoting or backslash-escaping of a dragged-in path is
    undone first."""
    from .term import printable

    stored = secret_ok(value, secret.pattern, secret.b64)
    if stored is not None:
        return stored, ""
    shape = "doesn't look like " + printable(secret.label)  # a box can choose it (`ensure_secret`)
    if not secret.b64:
        return None, f"that {shape}"
    path = _entry_path(value)
    if path is None:
        return None, f"that {shape} (expected the key file's full path, or single-line base64)"
    raw, problem = _read_secret_file(path)
    if raw is None:
        return None, problem
    encoded = secret_ok(base64.b64encode(raw).decode(), secret.pattern, True)
    if encoded is None:
        return None, f"{path} {shape}"
    return encoded, f"read {path}"


def _entry_path(value: str) -> Path | None:
    """The absolute path a prompt entry names, else ``None``; expands ``~``. The entry as typed,
    when that names something: a backslash or a quote is an ordinary filename character, and
    decoding it away could name a DIFFERENT file. Otherwise undoes a terminal's quoting or
    backslash-escaping of a dragged-in path (one shell word)."""
    typed = value.strip()
    try:
        words = shlex.split(value)
    except ValueError:  # an unbalanced quote: take the entry as it was typed
        words = []
    # Not one shell word: a path pasted as it is (a file manager's "copy path" leaves spaces bare).
    decoded = words[0] if len(words) == 1 else typed
    for text in dict.fromkeys((typed, decoded)):
        try:
            path = Path(text).expanduser()
        except RuntimeError:  # `~someone/…` for an account this computer doesn't have
            continue
        # os.path.exists, not Path.exists: on Python ≤ 3.13 the latter RAISES for a path under a
        # directory you can't enter, before the read's own refusal is reached.
        if path.is_absolute() and (text == decoded or os.path.exists(path)):
            return path
    return None


def _read_secret_file(path: Path) -> tuple[bytes | None, str]:
    """``path``'s bytes, or ``None`` and the reason. A path that didn't open isn't named: the entry
    may not have been a path at all. One that opened was, so it's named — the operator can't see
    what a hidden prompt received. Non-blocking open + ``fstat`` on the opened descriptor: a FIFO
    would otherwise wait for a writer, and checking the type before opening would race a swap."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except IsADirectoryError:
        return None, f"{path} is not a file"
    except (OSError, ValueError):  # ValueError: an embedded NUL, which no path can hold
        return None, "no readable file at the path entered"
    if not stat.S_ISREG(os.fstat(fd).st_mode):  # a directory opens read-only on some systems
        os.close(fd)
        return None, f"{path} is not a file"
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(SECRET_FILE_MAX + 1)
    except OSError as exc:  # it opened, then the read failed: a flaky mount, a vanished device
        return None, f"{path} couldn't be read ({exc.strerror or type(exc).__name__})"
    if len(raw) > SECRET_FILE_MAX:
        return None, f"{path} is larger than a key file ({SECRET_FILE_MAX // 1024} KiB at most)"
    return raw, ""


def ensure_secret(
    host_env: Path,
    secret,
    *,
    interactive: bool,
    prompt: Callable[[str], str],
    echo: Callable[[str], None],
) -> str:
    """Make sure a declared :class:`~foldyard.plugins.Secret` is in host.env, prompting once on a
    host TTY. Same status words as :func:`ensure_cred` (``present`` / ``skipped`` / ``stored`` /
    ``mismatch`` / ``empty``) and the same non-blocking contract: without a TTY it WARNS and carries
    on, because a missing credential must never stop the box from booting — the minter degrades that
    one host (the proxy logs the mint failure) while everything else works.

    ``secret.how`` is echoed as the "where do I get this?" line and is **never executed** — the
    human runs it themselves and pastes the result. See :class:`~foldyard.plugins.Secret`.

    Pure but for the injected ``prompt``/``echo``, like :func:`ensure_cred`. ``label`` and ``how``
    are shown as text (:func:`foldyard.term.printable`): either can carry what a box wrote — a
    ``[[secret]]`` row's words, an ``[[inject]]`` row's switch and host — and this is the prompt a
    credential is pasted into."""
    from .term import printable

    if host_env_has(host_env, secret.var):
        return "present"
    label, how = printable(secret.label), printable(secret.how)
    if not interactive:
        echo(
            f"⚠ {label} isn't in {host_env} (${secret.var}) — the mode that needs it "
            f"can't mint until it's set. Run `fy mode …` or `fy box up` on your computer with a "
            "TTY to be prompted."
        )
        return "skipped"
    where = "stored on your computer at 0600, never in the box or the repo"
    if secret.b64:
        # The file's path first: foldyard encodes it, so the key never shows on a screen.
        echo(f"▶ {label}: give its file's full path, or paste it as base64 ({where}).")
    else:
        echo(f"▶ {label}: paste it ({where}).")
    if how:
        echo(f"  (get it with: {how})")
    if secret.b64:
        echo("  (drag the file onto this window, then press Enter — nothing shows as you do)")
    value = prompt("  value (hidden): ").strip()
    if not value:
        echo(
            "  (nothing entered — skipped; set it later from a TTY on your computer: `fy mode …` "
            "or `fy box up`.)"
        )
        return "empty"
    to_store, note = secret_entry(value, secret)
    if to_store is None:
        echo(f"✗ {note} — stored nothing, so nothing wrong-shaped reaches the token service.")
        return "mismatch"
    append_host_env(host_env, secret.var, to_store)
    echo(
        f"✓ {note + ', ' if note else ''}stored {label} in {host_env} (0600). The token "
        "service on your computer reads it when it mints."
    )
    return "stored"


def capture_secrets(
    host_env: Path,
    secrets: Iterable,
    *,
    interactive: bool,
    prompt: Callable[[str], str],
    echo: Callable[[str], None],
) -> list[str]:
    """:func:`ensure_secret` over every secret a posture declares (``registry().secrets(mode)``),
    returning the statuses in order. The one loop behind both host-side doors to a posture —
    `fy mode …` (asked of the mode ABOUT to be set, before it is written) and `fy box up` (the
    backstop, asked of the current one) — so the two can't drift on what a missing secret means."""
    return [
        ensure_secret(host_env, secret, interactive=interactive, prompt=prompt, echo=echo)
        for secret in secrets
    ]


def ensure_cred(
    host_env: Path,
    expected_var: str,
    expected_label: str,
    *,
    interactive: bool,
    prompt: Callable[[str], str],
    echo: Callable[[str], None],
    how: str = "",
) -> str:
    """Make sure ``expected_var`` is in host.env, prompting once on a TTY if not. Returns a status:

      - ``"present"`` — already set (nothing to do).
      - ``"skipped"`` — not set but no TTY: warn (the host user must add it) and carry on (box-up
        must NOT block on a missing keyless cred — the box still boots, just can't reach Anthropic).
      - ``"stored"`` — prompted, classified, and appended under ``expected_var``.
      - ``"mismatch"`` / ``"empty"`` — the pasted value didn't classify to ``expected_var`` (or was
        blank): explain and store NOTHING, so the proxy never injects a wrong-shaped secret.

    Pure but for the injected ``prompt``/``echo`` (so tests drive it with no real stdin)."""
    if host_env_has(host_env, expected_var):
        return "present"
    if not interactive:
        echo(
            f"⚠ keyless is on but ${expected_var} isn't in {host_env} — the box will hold only a "
            f"dummy, can't reach the provider. Set it on your computer (a TTY `fy box up` prompts)."
        )
        return "skipped"
    echo(
        f"▶ keyless auth: paste your {expected_label} (stored on your computer, never in the box)."
    )
    if how:
        echo(f"  ({how})")
    # The paste is hidden (no echo) — see box.py's getpass prompt — so it never lands in scrollback.
    secret = prompt("  key/token (hidden): ").strip()
    if not secret:
        echo("  (nothing entered — skipped; the box holds only a dummy until you set it.)")
        return "empty"
    who = classify(secret)
    if who is None or who[0] != expected_var:
        got = who[1] if who else "an unrecognised value"
        echo(
            f"✗ that looks like {got}, but [claude].keyless expects a {expected_label} "
            f"(${expected_var}). Stored nothing — fix [claude].keyless or paste the right value."
        )
        return "mismatch"
    append_host_env(host_env, expected_var, secret)
    echo(
        f"✓ stored your {expected_label} in {host_env} (0600). The proxy will inject it in flight."
    )
    return "stored"


# ── the worktree's keyless posture, seeded from main ───────────────────────────────────────────


def _keyless_axes(config) -> tuple[tuple[str, str], ...]:
    """Each agent axis with its ``keyless`` kind in the bound config (``""`` when it has none)."""
    return (
        ("claude", config.claude_keyless()),
        ("codex", config.codex_keyless()),
        ("copilot", config.copilot_keyless()),
    )


def seed_posture(wt_cfg: Config, before: Config | None = None) -> dict[str, str]:
    """Mirror the main checkout's KEYLESS AI-assistant posture (the ``claude``/``codex``/``copilot``
    axes) into a worktree's posture file, so its keyless box comes up injectable. Called by
    :func:`foldyard.configpin.adopt` at every adoption of a worktree — wherever that happens
    (``fy worktree add``, the launch gate, ``fy config adopt``, the TUI) — with ``wt_cfg`` being
    what was just adopted and ``before`` what it replaces (``None`` at the FIRST adoption). Only
    the axes this adoption first gives a ``keyless`` are considered: all of them at a first
    adoption, and later the one a newly copied ``foldyard.local.toml`` brings — a worktree adopted
    before it had main's personal file would otherwise keep ``claude`` off for good. An adoption
    that changes something else never seeds: main turning an axis on afterwards is not this
    worktree's choice. Returns the axes it set (``{}`` for none).

    Why this is needed: posture is per-worktree and a fresh worktree has no ``dev-mode.json``, so
    every axis reads its rung-0 default (off). With ``claude``/``codex``/``copilot`` off, the
    worktree's own
    egress proxy installs NO token-inject rule on its per-worktree port — so codex/claude in the
    worktree box send the far-future *dummy* token, 401, then try to refresh with the dummy refresh
    token and fail with *"Your access token could not be refreshed."* The real creds are already
    project-shared host-side (the proxy mints them from the host's ``~/.codex/auth.json`` /
    ``host.env``); the only missing piece is this worktree's posture being ON. So we seed posture —
    NOT creds (copying the rotating ``auth.json`` into the box would spawn a second, unsynchronised
    refresher and corrupt the token). And at the first ADOPTION, not at ``add``: the ``keyless``
    keys are read from the worktree's adopted config, which a worktree has none of until then.

    Scope + safety: a worktree only, never main (main is the source). Only the keyless-configured
    assistant axes, mirroring main's ACTUAL values (off stays off), so this never escalates a
    worktree beyond what main already runs, and never touches the credentialed cloud axes
    (gcp/storage/github/…). An axis the worktree's posture file already sets is the operator's
    choice (a lost adoption re-made finds one) and is left alone. That includes an ``off`` the
    operator never chose: ``set_mode`` writes EVERY axis into the file, so any earlier write to the
    worktree's posture leaves explicit offs behind. Fail-safe by design — the guard can only keep
    an axis off, never turn one on. A non-keyless developer (no
    ``[claude]``/``[codex]``/``[copilot]`` ``keyless`` in their local toml) gets a no-op. Written
    with
    ``reconcile=False``: nothing of the worktree is up before its first adoption (the launch verbs
    refuse an unadopted checkout), and the supervisor reconciles from the posture file. Best-effort
    — a hiccup here must not fail the adoption that called it."""
    from . import config, devmode

    name = wt_cfg.worktree
    if not name:
        return {}
    try:
        had: set[str] = set()
        if before is not None:
            with config.using(before):
                had = {axis for axis, on in _keyless_axes(config) if on}
        with config.using(wt_cfg):
            keyless_axes = [axis for axis, on in _keyless_axes(config) if on and axis not in had]
            if not keyless_axes:
                return {}
            try:
                already = json.loads(config.mode_file().read_text())
            except (OSError, ValueError):
                already = {}
            if not isinstance(already, dict):
                already = {}
        with config.using(devmode.worktree_config("")):
            main_mode = devmode.read(apply_expiry=True)["mode"]
        updates = {
            a: main_mode[a]
            for a in keyless_axes
            if a not in already and main_mode.get(a, "off") != "off"
        }
        if not updates:
            return {}
        with config.using(wt_cfg):
            devmode.set_mode(updates, reconcile=False)
        print(
            "▶ seeded keyless mode from main: "
            + ", ".join(f"{a}={v}" for a, v in updates.items())
            + f"  (its box will inject on `WORKTREE={name} fy box up`)",
            file=sys.stderr,
            flush=True,
        )
        return updates
    except (Exception, SystemExit) as e:  # a convenience, never fatal: set_mode can refuse too
        print(
            f"  (couldn't seed keyless mode — set it manually with `fy mode`: {e})",
            file=sys.stderr,
            flush=True,
        )
        return {}
