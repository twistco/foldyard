"""mitmproxy addon — inject a minted Authorization header for specific hosts.

A standalone reimplementation of claude-sandbox's `[[proxy.inject]]` for the podman dev
box (we run our OWN proxy instead of depending on claude-sandbox). It runs on the HOST —
where the minter's gcloud ADC + GitHub egress live — as the box's egress proxy. For each
request to an injected host it OVERWRITES the Authorization header with a token obtained
by running a host command (the minter, `gh-app-token`), caches the token for the ttl the
minter reports, and re-mints + re-issues the request once on an upstream 401. When the minter
fails, the request is not forwarded: the proxy answers it with a 502 naming the minter's reason,
and keeps answering so for a few seconds rather than re-run a minter that just failed. A mint
never runs on mitmproxy's event loop, so a slow one holds up only the requests that need it.

The security property this buys: the token is added host-side, in flight, so it NEVER
materialises inside the container (not as env, not as a file) — the evolution of the old
exec-injection-of-a-token-file model. The token the minter returns is itself already
≤1h and scoped to one repo + pull_requests/issues (see gh-app-token), so a header that
somehow leaked still self-expires and can do nothing else.

Run it with mitmdump (`fy host` does this for you; the supervisor passes the project's
allocated band port — config.proxy_port() — as --listen-port):
    mitmdump -s egress_proxy.py --listen-host 127.0.0.1 --listen-port 41000

The same addon doubles as a pure CAPTURE proxy: with INJECT_HOST (or INJECT_COMMAND) empty it
injects NOTHING — it just logs every proxied request to PROXY_LOG_FILE, so all dev-box egress is
observable through the one proxy without any credential in play. Injection and capture compose: a
github mode logs everything AND rewrites api.github.com; no injector logs everything and rewrites
nothing.

Phase A′ — the box ALWAYS routes through this (always-on) proxy, so CAPTURE_MODE decides what it
does with HTTPS it isn't injecting:
  - CAPTURE_MODE=full        → MITM-decrypt + log every request, except PASSTHROUGH_HOSTS. What
                               foldyard always sends (ADR-0029 removed the `capture` axis).
  - CAPTURE_MODE=passthrough → blind-tunnel HTTPS without terminating TLS (the box does end-to-end
                               TLS against the REAL cert) and log only an SNI-level row — host +
                               time, no method/path/status. Kept for standalone use of the addon.
The injector host (api.github.com) is ALWAYS decrypted, whatever CAPTURE_MODE is, because we must
read + rewrite its Authorization header. Plain HTTP is always logged in full (it's cleartext, so
there's nothing to passthrough).

LOCAL ADDRESSES are refused in every mode, observing included. This proxy runs on your computer,
so whatever it dials is dialled FROM there: a name or address that leads to loopback, your network
(the private ranges, a tailnet's CGNAT range, IPv6 unique-local) or link-local reaches services
that were never offered to the box — a dev server on localhost, a router, a cloud's metadata
endpoint. Such a dial goes out only on a grant naming that exact address (``fy allow add
127.0.0.1:8123``), never on a wildcard or the name it was asked by. Names are judged by the answer
mitmproxy connects to, not a lookup of ours, so DNS rebinding can't split the two (see
``Injector.server_connect``). The one dial that isn't mitmproxy's is a 401 re-issue
(``Injector._reissue_401``), which ``requests`` resolves on its own and the guard doesn't see. It
only re-sends to an ``[[inject]]`` host from the adopted config, whose DNS the box doesn't control,
after mitmproxy's own dial to that name was allowed.

Config via env (read once at startup). foldyard's supervisor sets LIVE_FILE, which moves the
rules, the wall switch and the passthrough list out of the env and makes them live:
  LIVE_FILE         a JSON file {"rules": [<rule>, ...], "default_deny": bool, "passthrough":
                    [<pattern>, ...], "push_hosts": [<host>, ...]} (plus "held" and "overlaps":
                    where the proxy answers a request itself, and "origin": {"key_file",
                    "record"} — the attributing forwarder's stamp, see _verify_origin), re-read
                    when it changes (per hook + once a second) with no restart. When set,
                    INJECT_*, DEFAULT_DENY, PASSTHROUGH_HOSTS and PUSH_HOSTS are ignored.
                    "push_hosts": the hosts a push-capable credential is being injected on now,
                    spelled as its rules' "host" — a git push SENT to one of them is forwarded
                    rather than refused (see _is_git_push), matched as a rule matches
                    (_injects_on). Anything but a list of non-empty strings lifts nothing; an old
                    supervisor's "allow_push" is ignored.
                    Unreadable/malformed ⇒ fail closed (no rules, the wall enforcing, nothing
                    tunnelled, pushes refused everywhere). A change that narrows the policy
                    closes the open connections it no longer allows (see Injector.refresh).
  HOST_ENV_FILE     host.env: where a live rule's declared `env` names are resolved (this
                    process's env first — the operator's exports — then the file), re-read when it
                    changes.
Without LIVE_FILE:
  INJECT_RULES      a JSON LIST of injection rules (the multi-injector contract) — one proxy
                    rewriting N hosts, each with its OWN minter + token cache + 401 retry:
                      [{"host","command","header"?,"value_prefix"?,"query_param"?,
                        "path_prefix"?,"retry_401"?,"ca_bundle"?,"dummies"?,"any_scheme"?,
                        "switch"?}, ...]
                    When set (non-empty) it WINS over the single INJECT_* vars below. Each object
                    is the same shape as one rule; an entry missing host or command is dropped.
                    EMPTY (default) → fall back to the legacy single-rule env below.
                    Where several rules match one request, the one whose `dummies` (what the box
                    sends in that rule's header/query param) it carries injects; a request
                    carrying none or more than one is answered, never sent (see `_rule_for`).
  INJECT_HOST       host to inject for           (default: api.github.com); EMPTY → no
                    injection (capture-only: log every request, rewrite nothing). The legacy
                    single-rule path: used only when INJECT_RULES is empty.
  INJECT_COMMAND    command that mints the token (default: gh-app-token); must print
                    JSON {"value": "<header value>", "ttl": <seconds>} on stdout. EMPTY →
                    no injection (capture-only), same as an empty INJECT_HOST
  CAPTURE_MODE      "full" → MITM-decrypt + log every HTTPS request EXCEPT the trusted
                    PASSTHROUGH_HOSTS (default, back-compat); "passthrough" → blind-tunnel ALL
                    HTTPS not bound for the injector host (no decrypt; real certs end-to-end) and
                    log an SNI-only row. Plain HTTP and the injector host are always decrypted +
                    logged in full regardless.
  PASSTHROUGH_HOSTS comma-list of TRUSTED hosts to blind-tunnel even under CAPTURE_MODE=full
                    (we already trust them + don't need request-level detail; keeps bulk-download
                    hosts fast). Exact hosts or "*.suffix" globs (subdomain match, not the bare
                    domain — Claude Code Web allow-list semantics). Empty → decrypt everything
                    under "full". Ignored under "passthrough" (everything is tunnelled anyway).
  DEFAULT_DENY      "1" → ENFORCE the egress allowlist: refuse any host that isn't allowed
                    (by ALLOW_FILE or the injector host) with a 403 on the request — HTTPS on
                    :443 inside a tunnel the proxy answers itself, never dialling the host; any
                    other port at CONNECT — and cancel any upstream dial no grant covers.
                    Empty/anything else → off (capture/passthrough only, never blocks — the
                    pre-allowlist behaviour). This is the static switch; toggling it restarts the
                    daemon. The live, no-restart part is ALLOW_FILE (re-read per request).
  ALLOW_FILE        path to the resolved effective allowlist JSON the host rewrites on every
                    grant: {"default_deny": <bool>, "allow": ["host"/"*.suffix", ...],
                    "build_allow": [...]}. An entry with a path, "host/prefix/", is a PATH GRANT:
                    only GET/HEAD under that prefix, decrypted, never blind (see
                    Injector._path_granted) — in "build_allow", for a host-started build only.
                    "follow": [{"from": "host/prefix/", "to": ["*.suffix/path/", ...]}] are the
                    FOLLOW grants: a redirect read from under "from" to a URL a "to" covers lets
                    the box read that exact URL for a minute (Injector._vouch_redirect). Re-read
                    per request (mtime-cached) so a host-side `allow` takes effect with NO daemon
                    restart. Missing/malformed ⇒ NO extra allows (fail toward MORE blocking). Only
                    consulted when DEFAULT_DENY is on. Empty → no allowlist file (allow nothing
                    beyond the injector host under default-deny).
  INJECT_HEADER     header to overwrite          (default: Authorization)
  INJECT_VALUE_PREFIX  string PREPENDED to the minted value before injection (e.g. "Bearer " for
                    an OAuth `authorization` header). The header is overwritten verbatim, so the
                    minter returns the BARE token and the scheme is added here. EMPTY (default) →
                    inject the minted value unchanged.
  INJECT_QUERY_PARAM inject the minted value as this URL QUERY PARAM instead of a header
                    (e.g. "userToken" → ?userToken=<value>, for a server that authenticates via
                    the query string). Set → takes precedence over INJECT_HEADER. EMPTY (default)
                    → header injection.
  INJECT_PATH_PREFIX only inject on requests whose path starts with this (e.g. "/mcp"), so one
                    host can serve an app AND a separately-injected endpoint. EMPTY (default) →
                    inject on every request to the host.
  INJECT_RETRY_401  "1" → on a 401 from the host, invalidate + re-mint + re-issue the
                    request once, handing the retried response back to the client
                    (default: "1")
  INJECT_RETRY_CA_BUNDLE  CA bundle the 401 re-issue verifies the upstream against. Empty
                    → system trust (correct for api.github.com). A path pins a specific
                    cert (used by the e2e to trust its self-signed upstream). TLS is never
                    disabled.
  PUSH_HOSTS        comma-list of hosts a git push is forwarded to instead of refused (the
                    standalone spelling of LIVE_FILE's "push_hosts"; exact hosts, as a rule's).
                    Empty (default) → refused on any host the proxy decrypts — a blind tunnel
                    (passthrough) can't be seen into.
  PROXY_LOG_FILE    JSONL network log of every proxied response (ts, method, host,
                    path, status, injected, replayed; passthrough/blocked/mint_failed rows
                    add a flag; a refused git push is a blocked row with `push`). Default
                    ~/.foldyard/logs/egress.jsonl (foldyard's supervisor overrides this with
                    the per-project ~/.foldyard/<project>/logs path) —
                    OUTSIDE the repo on purpose (the shared mount must not carry an
                    egress log the box can read-write). "" disables. Rotated to dated
                    backups (<name>.<UTC-stamp>.jsonl) past PROXY_LOG_MAX_BYTES.
  PROXY_LOG_MAX_BYTES  rotate the live log past this many bytes (default 5 MiB).
  PROXY_LOG_BACKUPS    how many dated backups to keep (default 5; 0 = none), pruned
                    oldest-first — so the footprint is bounded at ~(BACKUPS+1)×MAX_BYTES.

Deps: pip install mitmproxy. Minters carry their OWN deps: consumer minter scripts (e.g. the
github plugin's gh-app-token) are launched via ``uv run --script`` and declare PEP 723 inline
metadata, so nothing minter-specific lives in this proxy's environment.
"""

import asyncio
import ipaddress
import json
import logging
import os
import posixpath
import re
import shlex
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote

# mitmproxy is provided at runtime by mitmdump (and stubbed in tests); a bare static-analysis env
# without it shouldn't surface a missing-import error for this standalone, out-of-tree addon.
from mitmproxy import ctx, http, tls  # pyright: ignore[reportMissingImports]


class _DropConnectChatter(logging.Filter):
    """Suppress mitmproxy's per-connection 'connect'/'disconnect' termlog lines (client AND server).

    foldyard health-probes the proxy port every few seconds (``devmode.probe`` opens a bare TCP
    socket just to test the daemon is listening), and mitmproxy logs every accepted-then-closed
    socket as a connect+disconnect pair at INFO — so an empty liveness probe floods the host log
    with noise lines, drowning real traffic. Actual egress is logged to PROXY_LOG_FILE by this
    addon, so these connection-lifecycle lines are pure duplication.

    Two message shapes, both on the ``mitmproxy.proxy.server`` logger (see its ``proxy/server.py``):
      - ``client connect`` / ``client disconnect`` — bare, exact-match.
      - ``server connect {addr}`` / ``server disconnect {addr}`` — carry the upstream address, so
        they need a PREFIX match, not equality. Genuine failures use distinct prefixes
        (``error establishing server connection:``, ``server connection to … killed before
        connect:``) and so are NOT swallowed — only the success/teardown INFO lines are.

    Filtering the source logger drops the record before it reaches any handler (logger filters
    aren't applied on propagation, but these log directly here)."""

    _NOISE = frozenset({"client connect", "client disconnect"})
    _NOISE_PREFIXES = ("server connect ", "server disconnect ")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return msg not in self._NOISE and not msg.startswith(self._NOISE_PREFIXES)


class _DropWebsocketPingPong(logging.Filter):
    """Suppress mitmproxy's per-frame WebSocket ping/pong termlog lines, e.g.::

        Received WebSocket ping from server (payload: b'_\\xfaf\\xde')
        Received WebSocket pong from client (payload: b'_\\xfaf\\xde')

    A live WebSocket (e.g. the platform's dev HMR / any long-poll) heartbeats every few seconds,
    and mitmproxy logs EVERY ping and pong frame at INFO — pure keep-alive noise that livestreams
    into the host log and buries real egress. The proxy layer emits these via ``commands.Log`` on
    the SAME ``mitmproxy.proxy.server`` logger as the connect/disconnect chatter above (see
    ``proxy/layers/websocket.py`` → ``proxy/server.py`` ``self.log``), and only Ping/Pong frames are
    logged this way (data messages go through a hook, not a Log command) — so a ``Received WebSocket
    ping``/``pong`` prefix match is exact and drops nothing real. Filtering the source logger drops
    the record before any handler (incl. the supervisor's log tee) ever writes it."""

    _NOISE_PREFIXES = ("Received WebSocket ping", "Received WebSocket pong")

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.getMessage().startswith(self._NOISE_PREFIXES)


class _DropStreamingNotice(logging.Filter):
    """Suppress mitmproxy's ``Streaming response from {host}.`` line. It marked the rare body past
    ``stream_large_bodies``; now that every success is relayed as it arrives (see
    :func:`_relays_as_it_arrives`), it is one INFO line per request — the egress log's job, in the
    host log. Logged on the same ``mitmproxy.proxy.server`` logger (``proxy/layers/http``'s
    ``start_response_stream``). Its request twin stays: an upload past 1 MiB is still rare."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.getMessage().startswith("Streaming response from ")


logging.getLogger("mitmproxy.proxy.server").addFilter(_DropConnectChatter())


# What mitmproxy's `HttpStream.start_request_stream` raises when asked to stream a request an addon
# has answered: the shape `_answer_streamed_requests` patches, and only that.
_STREAMED_ANSWER_ERROR = "Can't set a response and enable streaming at the same time"


def _answer_streamed_requests(layers=None, events=None) -> str | None:
    """Make mitmproxy send the proxy's own answer to a request whose body it chose to stream.

    ``stream_large_bodies`` marks a request whose declared length is past the threshold for
    streaming before ``requestheaders`` runs, and a body of unknown length once its buffer passes
    it. Either way mitmproxy then calls ``HttpStream.start_request_stream``, which raises if the
    flow has a response: the refusal never reached the client, the stream was left waiting for
    headers, and every chunk after it crashed again with its bytes in the traceback (10 GB of
    supervisor log from one refused upload, 2026-12-14). No hook can avoid it, so this wraps that
    one method: with a response set, it sends the response as mitmproxy does for one an addon set
    on a buffered request, then drops the rest of the body and finishes the flow when it ends.

    Patched only when the method still raises that error, so a mitmproxy that changed it is left
    alone (and the addon resets such a request instead, :meth:`Injector._reset_answered_stream`).
    Returns None once patched, else why not. ``tests/test_proxy_wall_e2e.py`` is what notices a
    mitmproxy release that changed it. Reported upstream as mitmproxy/mitmproxy#8714: remove this
    once a release answers such a request itself."""
    try:
        if layers is None:
            from mitmproxy.proxy.layers import (
                http as layers,  # pyright: ignore[reportMissingImports]
            )
        if events is None:
            from mitmproxy.proxy.layers.http import (  # pyright: ignore[reportMissingImports]
                _events as events,
            )
        stream_cls = layers.HttpStream
        original = stream_cls.start_request_stream
        if getattr(original, "_egress_proxy", False):
            return None
        for name in ("send_response", "check_killed", "flow_done", "state_done"):
            getattr(stream_cls, name)
        headers_hook, end = layers.HttpResponseHeadersHook, events.RequestEndOfMessage
        import inspect

        if _STREAMED_ANSWER_ERROR not in inspect.getsource(original):
            return "mitmproxy's start_request_stream has changed"
    except Exception as e:  # anything: the proxy must load whatever mitmproxy it runs on
        return f"mitmproxy's HTTP layer isn't the one this addon patches ({type(e).__name__}: {e})"

    def answer(stream):
        stream.flow.request.stream = False
        stream.request_body_buf.clear()
        answered = False

        def state_drop_request_body(event):
            # Nothing goes upstream: the caller's "wait for the response" is already over.
            stream.server_state = stream.state_done
            if isinstance(event, end):
                stream.client_state = stream.state_done
                if answered:
                    yield from stream.flow_done()
            yield from ()

        stream.client_state = state_drop_request_body
        stream.flow.response.timestamp_start = time.time()
        yield headers_hook(stream.flow)
        if (yield from stream.check_killed(True)):
            return
        yield from stream.send_response()
        answered = True

    def start_request_stream(self):
        if self.flow.response:
            return (yield from answer(self))
        return (yield from original(self))

    start_request_stream._egress_proxy = True  # pyright: ignore[reportFunctionMemberAccess]
    stream_cls.start_request_stream = start_request_stream
    return None


# None once mitmproxy answers a streamed request the proxy answered; else why it doesn't, logged
# at `running` (as a warning: an ERROR at startup makes mitmproxy exit).
_STREAMED_ANSWER_MISSING = _answer_streamed_requests()
logging.getLogger("mitmproxy.proxy.server").addFilter(_DropWebsocketPingPong())
logging.getLogger("mitmproxy.proxy.server").addFilter(_DropStreamingNotice())


class _DropRefusedDial(logging.Filter):
    """Suppress mitmproxy's two lines for a dial ``server_connect`` refused (``server connection
    to … killed before connect: …`` and ``Unable to establish TLS connection with server …``,
    the latter advising ``connection_strategy=lazy``). Every refused HTTPS connection draws one —
    its ClientHello asks for the dial (see ``http_connect``) — and its row is in the egress log.
    Matched on the refusal's own text, so a real connection failure is never swallowed."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return _DIAL_REFUSED not in message and _LOCAL_REFUSED not in message


# The error `server_connect` sets on a dial it refuses — and so what _DropRefusedDial matches.
_DIAL_REFUSED = "refused by the foldyard allowlist (no grant covers this host)"
# The start of the error a dial to a LOCAL address gets (`Injector._refuse_local`), whichever way
# it was refused — the box's client is shown the rest: the address, and the grant that allows it.
_LOCAL_REFUSED = "refused by the foldyard proxy: a local address"

logging.getLogger("mitmproxy.proxy.server").addFilter(_DropRefusedDial())

_HTTPS_PORT = 443  # the one port a bare host grant covers at CONNECT
_HTTP_PORT = 80  # …and, for a request seen in the clear, this one

# A path grant (``host/prefix``) lets through only reads: no method that sends a body or changes
# anything, so what reaches the host is a URL under the prefix and nothing else.
_PATH_METHODS = frozenset({"GET", "HEAD"})
# Percent-encodings a server may decode into a separator or a dot segment AFTER the prefix was
# checked (`%2e%2e`, `%2f`, `%5c`), or decode twice (`%25`): a path carrying one is refused.
_ENCODED_SEPARATOR = re.compile(r"%(?:2e|2f|5c|25)", re.IGNORECASE)
# What a path grant's path may hold — foldyard's `allowlist._PATH_CHARS`, duplicated because this
# addon runs standalone (a test pins the two equal). Narrower than what `_plain_path` judges: a
# suggested grant outside it would only be refused by `fy allow add`.
_GRANT_PATH_CHARS = re.compile(r"[A-Za-z0-9\-._~!$&'()*+,;=:@%/]+")
# How long a redirect's target is remembered, and how many: enough to name the redirect on the
# refusal of the request that follows it, never a growing table.
_REDIRECT_MEMORY_SECONDS = 120.0
_REDIRECT_MEMORY_MAX = 256
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# A FOLLOW grant (ALLOW_FILE's `follow`: a source path prefix and the targets it may redirect to)
# lets the box read the one URL such a redirect named, exactly, for a short while — the target
# chosen by the source's response, never by the box (ADR-0029, amended 2026-11-16). How long a
# vouched URL stays usable, how many are kept, and how many redirects a chain may follow.
_VOUCH_SECONDS = 60.0
_VOUCH_MAX = 256
_VOUCH_HOPS = 3
# What a follow target's host may hold (after `*.`): a DNS name, nothing a glob or a port hides in.
_TARGET_HOST_CHARS = re.compile(r"[a-z0-9.-]+")

# The 403 body the box sees for a host the allowlist refuses. Grants are made on the host
# machine (never from the box), so the body says where the fix is run.
_REFUSED_BODY = (
    b"refused by the foldyard allowlist - grant it on your computer: `fy allow add <host>`\n"
)

# The proxy-URL user an image BUILD reaches us as (foldyard's `plugins/proxy.BUILD_TUNNEL_USER`,
# duplicated because this addon runs standalone; a test pins the two equal). A connection carrying
# it WITH a live build secret as the password is blind-tunnelled rather than decrypted — after the
# wall — to a host granted as a whole. A host granted for builds only by PATH, and a host the wall
# refuses, are answered and decrypted as for the box: the walled VM's build steps trust our CA
# (ADR-0029), and a client that doesn't fails its handshake and gets the CONNECT's row. The user
# alone is public: the box can present it, so it earns nothing (see `_trusted_build`).
_BUILD_TUNNEL_USER = "fy-build"


def _basic_credentials(value: str | None) -> tuple[str, str] | None:
    """A Basic ``Proxy-Authorization`` header's (user, password), or None. Never raises."""
    import base64
    import binascii

    scheme, _, token = (value or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        user, _, password = base64.b64decode(token.strip(), validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    return user, password


def _is_build_marker(value: str | None) -> bool:
    """True when a Proxy-Authorization header is the build marker: Basic, user = the marker (any
    password — clients differ in what they send for an empty one). Never raises."""
    import base64
    import binascii

    scheme, _, token = (value or "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        user = base64.b64decode(token.strip(), validate=True).decode().partition(":")[0]
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    return user == _BUILD_TUNNEL_USER


def _valid_held(entry: object) -> bool:
    """A live ``held`` entry the addon can act on: the strings it matches and answers with, and
    where the dummy travels (a header, or a ``query_param``)."""
    return (
        isinstance(entry, dict)
        and all(isinstance(entry.get(k), str) and entry[k] for k in ("host", "dummy", "body"))
        and any(isinstance(entry.get(k), str) and entry[k] for k in ("header", "query_param"))
    )


def _valid_overlap(entry: object) -> bool:
    """A live ``overlaps`` entry the addon can act on: where (a host, and a path prefix if any)
    and what to answer there."""
    return (
        isinstance(entry, dict)
        and all(isinstance(entry.get(k), str) and entry[k] for k in ("host", "message"))
        and isinstance(entry.get("path_prefix", ""), str)
    )


def _overlap_body(message: str) -> bytes:
    """The proxy's own answer where two switches both claim a host and path, so it injects
    neither (``overlaps``). Forwarded, the box's dummy drew the provider's 401 ("Bad
    credentials"): a broken credential, to anyone reading it, while the fix is a mode change on
    the host. A 502 like a failed mint's — the fault is host-side, not the box's credential —
    carrying the message ``fy mode`` shows, which names both switches and the command to run."""
    text = (
        f"foldyard did not send this request: {message}"
        " (on your computer: the mode can't be changed from the box)"
    )
    return json.dumps({"message": text}).encode()


def _unnamed_body(host: str | None, rules: list, carried: int) -> bytes:
    """The proxy's own answer where several credentials share a host and path and the request
    named none of them — or more than one — by the dummy it carries in each one's place. Sent with
    the wrong one, a client gets a credential it never asked for; sent with none, the upstream's
    401 reads as a broken credential. A 502 like an overlap's (the proxy didn't send it), naming
    the switches and where each one's placeholder goes, so the client that sent it can be found."""
    places = ", ".join(
        f"`{r.switch or r.label()}`'s in "
        + (f"the {r.query_param} query parameter" if r.query_param else f"the {r.header} header")
        for r in rules
    )
    which = "none" if carried == 0 else "more than one"
    text = (
        f"foldyard did not send this request: {host} has more than one credential on "
        f"({places}), and this request carried {which} of their placeholders, so it is not "
        "clear which credential it is for. Send exactly one: the client's own placeholder, from "
        "the environment variable foldyard set for it in the box."
    )
    return json.dumps({"message": text}).encode()


def _misdirected_body(host: str | None, path: str, rule, stray: tuple[str, str]) -> bytes:
    """The proxy's own answer to a request carrying another credential's placeholder where only
    ``rule`` applies — outside the path that credential covers. Sent on, it would go out on
    ``rule``'s credential beside the placeholder: one client's credential on another's request."""
    switch, scope = stray
    text = (
        f"foldyard did not send this request: it carries `{switch}`'s placeholder, but "
        f"`{switch}`'s credential is only for {scope}, and {host}{path.split('?')[0]} is outside "
        f"it, where only `{rule.switch or rule.label()}`'s applies. Widen `{switch}`'s path "
        "prefix to cover this path, or send the other client's own placeholder."
    )
    return json.dumps({"message": text}).encode()


# An HTTP auth scheme (RFC 9110 §11.1's token, in the shape real ones take: `Bearer`, `token`,
# `Basic`, `Bot`…) — what a client may put before a credential it was handed bare.
_AUTH_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9._~+-]*$")


def _carries_dummy(value: str | None, dummy: str, any_scheme: bool) -> bool:
    """Whether a credential value IS the dummy. Exact by default (an agent's entry carries its own
    scheme). ``any_scheme`` also takes the dummy after ONE auth-scheme word — an ``[[inject]]``
    row's dummy reaches the header through whatever client the box runs (`gh` writes
    ``token x``, most others ``Bearer x``) — but never as part of a longer value."""
    if value is None:
        return False
    if value == dummy:
        return True
    scheme, sep, rest = value.strip().partition(" ")
    return any_scheme and bool(sep) and bool(_AUTH_SCHEME.match(scheme)) and rest.strip() == dummy


def _held_place(entry: dict) -> str:
    """Where a ``held`` entry's dummy sits, keyed as :meth:`_Rule.place` keys a rule's."""
    param = entry.get("query_param")
    return f"q:{param}" if param else f"h:{str(entry.get('header') or 'Authorization').lower()}"


def _host_matches(host: str | None, patterns: list[str]) -> bool:
    """Exact host match, or ``*.suffix`` wildcard (matches SUBDOMAINS, not the bare domain) —
    Claude Code Web's allow-list semantics, so its published list drops in unchanged. Used to
    decide which hosts the ``full`` path blind-tunnels instead of decrypting."""
    if not host:
        return False
    for p in patterns:
        if p.startswith("*."):
            if host.endswith(p[1:]):  # "*.foo.com" → endswith ".foo.com": a.foo.com ✓, foo.com ✗
                return True
        elif host == p:
            return True
    return False


def _plain_path(path: object) -> str | None:
    """A request path (origin-form, query included) as the path a path grant is judged on — the
    part before the query — or None when it can't be judged safely: not absolute, a ``.``/``..``
    segment (``..;x`` too, which some servers read as ``..``), an empty segment inside it
    (``//``), a backslash, a percent-encoded separator, dot or percent, or a character that isn't
    printable ASCII. A server that normalised any of those could serve a path outside the prefix
    the raw path was matched against."""
    if not isinstance(path, str):
        return None
    path = path.split("?", 1)[0]
    if not path.startswith("/") or "\\" in path or "#" in path:
        return None
    if _ENCODED_SEPARATOR.search(path) or any(not ("!" <= c <= "~") for c in path):
        return None
    segments = path[1:].split("/")
    for i, seg in enumerate(segments):
        if not seg and i != len(segments) - 1:
            return None  # `//` — only the trailing slash may leave a segment empty
        if seg.split(";", 1)[0] in (".", ".."):
            return None
    return path


def _path_grant(key: str) -> tuple[str, str] | None:
    """A path grant's ``(host, prefix)`` — ``storage.googleapis.com/chrome-for-testing-public/``
    → ``("storage.googleapis.com", "/chrome-for-testing-public/")`` — or None for a host key or a
    malformed one. Exact host only: no ``*.`` glob, no port (a path grant covers what a bare one
    does, :443 and cleartext :80), and a prefix of at least one segment that :func:`_plain_path`
    accepts as it stands. foldyard's ``allowlist.path_grant`` is the same rule with a narrower
    character set (it writes the keys); a test holds that every key it accepts parses the same
    here."""
    host, sep, rest = key.partition("/")
    if not sep or not host or host.startswith("*.") or ":" in host or "?" in rest:
        return None
    prefix = "/" + rest
    if prefix == "/" or _plain_path(prefix) != prefix:
        return None
    return (_norm_host(host) or "", prefix) if host == host.strip() else None


def _under(path: str, prefix: str) -> bool:
    """Is ``path`` at or under ``prefix``, on a segment boundary? ``/a/b`` covers ``/a/b`` and
    ``/a/b/c``, never ``/a/bc``; ``/a/b/`` covers what is below it."""
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def _path_grants(keys: list[str]) -> dict[str, tuple[str, ...]]:
    """The path grants among ``keys``, by host. A malformed one grants nothing."""
    out: dict[str, set[str]] = {}
    for key in keys:
        parsed = _path_grant(key)
        if parsed is not None and parsed[0]:
            out.setdefault(parsed[0], set()).add(parsed[1])
    return {host: tuple(sorted(prefixes)) for host, prefixes in out.items()}


def _follow_target(key: object) -> tuple[str, str] | None:
    """A follow grant's target ``(host, prefix)`` — ``*.blob.core.windows.net/actions-results/``
    → ``("*.blob.core.windows.net", "/actions-results/")``, a bare host → ``(host, "")`` (any
    path) — or None. The host may be a ``*.suffix`` glob: the redirect names the exact host and
    the pattern only bounds it. A DNS name: no port, and a top-level label with a letter, so no
    pattern holds an address (and a vouched address is refused again:
    :meth:`Injector._vouch_redirect`). A prefix is judged as a path grant's.
    foldyard's ``allowlist.follow_target`` is the same rule; a test holds the two equal."""
    if not isinstance(key, str) or not key or key != key.strip():
        return None
    raw_host, sep, rest = key.partition("/")
    host = _norm_host(raw_host) or ""
    bare = host[2:] if host.startswith("*.") else host
    if not _TARGET_HOST_CHARS.fullmatch(bare) or "." not in bare or not all(bare.split(".")):
        return None
    if not any(c.isalpha() for c in bare.rsplit(".", 1)[-1]):
        return None  # a top-level label of digits: an address (`*.0.0.1` holds 127.0.0.1)
    if not sep:
        return host, ""
    prefix = "/" + rest
    if prefix == "/" or "?" in rest or _plain_path(prefix) != prefix:
        return None
    return host, prefix


def _follow_rules(value: object) -> tuple[tuple[str, str, str, tuple[tuple[str, str], ...]], ...]:
    """ALLOW_FILE's ``follow`` → ``(key, source host, source prefix, targets)`` per rule, the key
    the source as foldyard stores it. Fails closed: an entry whose source isn't a path grant
    (:func:`_path_grant` — an exact host and at least one segment, never a whole host), or that
    names no valid target, follows nothing; an invalid target is never followed to."""
    if not isinstance(value, list):
        return ()
    out = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        source, to = entry.get("from"), entry.get("to")
        parsed = _path_grant(source) if isinstance(source, str) else None
        if parsed is None or not parsed[0] or not isinstance(to, list):
            continue
        targets = tuple(t for t in map(_follow_target, to) if t is not None)
        if targets:
            out.append((parsed[0] + parsed[1], parsed[0], parsed[1], targets))
    return tuple(out)


def _follows_to(host: str, path: str, targets: tuple[tuple[str, str], ...]) -> bool:
    """Does one of a follow grant's ``targets`` hold ``host`` + ``path`` (a judged plain path)?"""
    return any(_host_matches(host, [h]) and (not p or _under(path, p)) for h, p in targets)


def _outside_body(host: str, prefixes: tuple[str, ...]) -> bytes:
    """The 403 for a request on a host granted only for some paths, outside them."""
    granted = ", ".join(f"{host}{p}" for p in prefixes)
    return (
        f"refused by the foldyard allowlist - {host} is granted only for GET/HEAD under "
        f"{granted}; grant more on your computer: `fy allow add {host}/<path>/`\n"
    ).encode()


def _suggested_path_grant(host: str, path: str, method: str) -> str | None:
    """The narrowest useful path grant for a refused request — its host and first segment, shell-
    quoted — or None when none would let it through: not a read (a path grant passes GET/HEAD
    alone), off the default port (a path grant has none), or a path it can't be shaped on — one
    ``fy allow add`` would refuse included (:data:`_GRANT_PATH_CHARS`). The path is the box's and
    a grant may hold ``$ ( ) ; &``, so the command is quoted: pasted bare, ``host/$(id)/`` would
    run ``id`` on your computer."""
    if method not in _PATH_METHODS or ":" in host:
        return None
    plain = _plain_path(path)
    segments = plain[1:].split("/") if plain else []
    first = segments[0] if segments else ""
    # Its first directory — or, for a top-level file, the file itself: `host/f/` covers only what
    # is below `/f` (`_under`), so it would leave the request it was printed for refused. The
    # shape allowlist.path_scopes offers in the TUI.
    prefix = f"/{first}/" if len(segments) > 1 else f"/{first}"
    if not first or not _GRANT_PATH_CHARS.fullmatch(prefix):
        return None
    return shlex.quote(f"{host}{prefix}")


def _grant_advice(key: str, path: str, method: str) -> str:
    """``fy allow add`` for a refused request: a path grant first when one would serve, then the
    whole host (``key``: ``host:port`` off the default port). Both quoted: a host that passes
    ``valid_host`` may still hold ``$ ( ) ;`` — a plain one prints unchanged."""
    whole = f"`fy allow add {shlex.quote(key)}`"
    narrow = _suggested_path_grant(key, path, method)
    return f"`fy allow add {narrow}` (or the whole host: {whole})" if narrow else whole


def _redirect_body(host: str, path: str, method: str, via: str) -> bytes:
    """The 403 for a refused request that a granted host's redirect sent here: the redirect is the
    likely reason, and a path grant the narrow fix."""
    return (
        f"refused by the foldyard allowlist - {via} redirected here, and {host} isn't granted. "
        f"Grant it on your computer: {_grant_advice(host, path, method)}\n"
    ).encode()


def _build_only_body(key: str, path: str, method: str) -> bytes:
    """The 403 for the box's request to a host (``key``: ``host:port`` off the default port)
    granted to image builds alone: the grant it sees listed doesn't reach it, and widening it is
    the operator's call — narrowest first (:func:`_grant_advice`)."""
    return (
        f"refused by the foldyard allowlist - {key} is granted for image builds only, not for "
        f"the box. To let the box reach it, on your computer: {_grant_advice(key, path, method)}\n"
    ).encode()


def _injects_on(dest: str | None, host: str | None) -> bool:
    """Does a rule naming ``host`` inject on a request sent to ``dest`` (its :func:`_destination`)?
    That one host exactly: a rule has no wildcard form. The ONE host match for injection
    (:meth:`_Rule.matches`) and for the push lift (``Injector._push_lifted``), so the lift can't
    reach a host the push-capable credential doesn't."""
    return bool(host) and dest == host


def _push_hosts(value: object) -> list[str]:
    """LIVE_FILE's ``push_hosts``, failing closed: anything but a list of non-empty strings — one
    bad entry included — lifts the push refusal NOWHERE, rather than on the entries that parse."""
    if not isinstance(value, list) or not all(isinstance(h, str) and h for h in value):
        return []
    return list(value)


_MISMATCH_BODY = (
    b"refused by the foldyard proxy - the request's Host header names a different host than the"
    b" one it is sent to\n"
)

# The 403 body for a git push (`_is_git_push`) while no push-capable mode is on. text/plain, so git
# prints it: its smart-HTTP client shows a text/plain error body as `remote: …` lines.
_PUSH_REFUSED_BODY = (
    b"refused by the foldyard proxy - the box doesn't push; push from your computer\n"
)
# On the response to a push the proxy let through because a push-capable mode is on: how the box
# (`fy verify`) tells "allowed by the mode" from "not refused because the proxy couldn't see it".
_PUSH_HEADER = "x-foldyard-push"
_PUSH_ALLOWED = "allowed by the active mode"
_RECEIVE_PACK = "git-receive-pack"


def _is_git_push(path: str) -> bool:
    """Is this request (its origin-form path, query included) half of a git smart-HTTP push?

    A push is ``GET <repo>/info/refs?service=git-receive-pack`` (discovery), then
    ``POST <repo>/git-receive-pack``; a fetch is the same with ``git-upload-pack``. So the URL
    alone tells them apart, whatever the host and whatever credential rides along: the path's
    last segment IS ``git-receive-pack``, or a ``service`` parameter is that.

    The client this is for is NOT git — it's a box process holding a credential, writing its own
    HTTP and picking its own host — so the spellings that count are the ones a SERVER still routes
    to receive-pack, not the one git sends. Compared after percent-decoding, case-insensitively
    (ASP.NET/IIS routing ignores case), with a backslash read as a slash (IIS), ``;params`` cut
    from every segment (servlet containers strip them: Bitbucket DC, Gerrit), then dot segments
    resolved (servlet containers and IIS do, before routing: ``x/git-receive-pack/.`` and
    ``…/git-receive-pack/y/..`` are receive-pack; ``…/git-receive-pack/..`` is its parent) and
    trailing slashes dropped (Spring MVC's old trailing-slash match); ``;`` also separates query
    parameters. None of that can turn a fetch into a match: nothing a fetch sends ends in
    receive-pack under any spelling. Split on ``?`` by hand: ``urlsplit`` reads a ``//x`` path as
    an authority. (``normpath`` keeps a leading ``//``, and leaves ``..`` past the root at the
    root — both harmless here: only the last segment is read.)"""
    route, _, query = path.partition("?")
    route = unquote(route.partition("#")[0]).replace("\\", "/")
    route = "/".join(segment.split(";", 1)[0] for segment in route.split("/"))
    last = posixpath.normpath(route).rsplit("/", 1)[-1] if route else ""
    if last.lower() == _RECEIVE_PACK:
        return True
    return any(
        name.strip().lower() == "service" and value.strip().lower() == _RECEIVE_PACK
        for name, value in parse_qsl(
            query.partition("#")[0].replace(";", "&"), keep_blank_values=True
        )
    )


def _norm_host(host: str | None) -> str | None:
    """Hostnames compare case-insensitively and without a trailing root dot."""
    return host.lower().rstrip(".") if host else host


def _address(text: object) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """``text`` as an IP address (a bracketed or zone-scoped v6 one too), or None for a name."""
    try:
        return ipaddress.ip_address(str(text).strip("[]").split("%", 1)[0])
    except ValueError:
        return None


def _upstream_key(server) -> object:
    """One upstream connection's identity: mitmproxy's own id for it, else where it landed."""
    return getattr(server, "id", None) or tuple(getattr(server, "peername", None) or ())


def _is_local(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Is ``ip`` somewhere other than the public internet — the proxy's own computer (loopback),
    its network (the private ranges, CGNAT's — a tailnet's — and IPv6's unique-local), link-local
    (a cloud's metadata service at 169.254.169.254), or nowhere routable at all? The proxy runs ON
    your computer, so a dial to any of these reaches a service there, or beside it, that was never
    offered to the box. A v6 address that carries a v4 one (mapped, 6to4, Teredo) is judged by
    what it carries as well."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_local(ip.ipv4_mapped)
        if (ip.sixtofour is not None and _is_local(ip.sixtofour)) or (
            ip.teredo is not None and _is_local(ip.teredo[1])
        ):
            return True
    return not ip.is_global or ip.is_multicast


def _destination(request) -> str | None:
    """The host a request is actually SENT to: the CONNECT target, and inside its tunnel the
    address mitmproxy dials — never the client's Host header / ``:authority``, which the client
    writes freely (mitmproxy's ``pretty_host`` prefers it, and warns it can be spoofed). Every
    decision — the wall, injection, the log — is made on this."""
    return _norm_host(request.host)


def _client_id(flow) -> str | None:
    """The id of the client connection ``flow`` arrived on (what an origin is bound to)."""
    return getattr(getattr(flow, "client_conn", None), "id", None)


def _claim_mismatch(request) -> bool:
    """Does the request NAME a host (Host header / ``:authority``) other than its destination? A
    forward-proxy client never has a reason to, so it is refused outright: judged on the claim, a
    request could pass the wall and carry an injected credential to a host that is neither."""
    claimed = _norm_host(request.pretty_host)
    return bool(claimed) and claimed != _destination(request)


def _with_query_param(url: str, name: str, value: str) -> str:
    """Return ``url`` with query param ``name`` set to ``value`` (replacing any existing copy).
    Used by the 401 re-issue when injecting a query param rather than a header — the live request
    already carries the param (set in the ``request`` hook), but a rotated token needs the fresh
    value put back into the URL we re-issue against."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != name]
    pairs.append((name, value))
    return urlunsplit(parts._replace(query=urlencode(pairs)))


# The name foldyard's supervisor asks for (``GET http://<this>/``) to learn the event loop still
# answers — a bare TCP connect can't: the kernel completes it for a listener that has stalled.
# Answered here, before the wall, with nothing dialled and no row logged. ``.invalid`` never
# resolves (RFC 2606), so it can't shadow a real host. Duplicated as ``proxy.LIVENESS_URL``.
_LIVENESS_HOST = "foldyard-liveness.invalid"


def _is_liveness(request) -> bool:
    return (
        request.method == "GET"
        and request.scheme == "http"
        and request.host == _LIVENESS_HOST
        and request.path == "/"
    )


_DEFAULT_LOG = str(Path.home() / ".foldyard" / "logs" / "egress.jsonl")
# Rotate the log to a DATED backup (egress-proxy.<UTC-stamp>.jsonl) once it grows past this, then
# prune to the newest PROXY_LOG_BACKUPS — so the on-disk footprint is bounded (decrypted flows log
# every request, so the log fills fast) while keeping readable, timestamped history (foldyard's
# config.tail_jsonl/rotated_logs read this exact naming). Both knobs are env-tunable.
_LOG_MAX_BYTES = int(os.environ.get("PROXY_LOG_MAX_BYTES", str(5 * 1024 * 1024)))
_LOG_BACKUPS = int(os.environ.get("PROXY_LOG_BACKUPS", "5"))
# On a 4xx/5xx, capture this many bytes of the (decrypted) response body into the log entry so the
# Network Log shows WHY it failed (e.g. an auth-token parse error), not just the status code.
_ERROR_BODY_MAX = 1024
# The client's User-Agent, kept on request + would-block rows so a learned host says WHICH TOOL
# reached it (npm/…, uv/…, curl/…) without instrumenting the box. Capped: it is untrusted text.
_UA_MAX = 120
# A would-block row is written at most once per host per this many seconds: observing a package
# install would otherwise write one per connection (hundreds to the same registry) and rotate the
# log away. The review needs "this host, this tool, first/last seen" — not every connection.
_WOULD_BLOCK_EVERY = 60.0
# …and the per-host timestamps behind that limit are bounded: one entry per distinct refused host
# would otherwise grow for ever on a proxy seeing generated hostnames.
_WOULD_BLOCK_MAX = 4096


def _redact_param(path: str, name: str) -> str:
    """``path`` with the value of query parameter ``name`` replaced by ``‹redacted›`` — the
    injector's credential, which it wrote into the URL, never reaches the egress log. Everything
    else in the path is kept as sent (ADR-0029 logs full paths)."""
    from urllib.parse import unquote_plus

    base, sep, query = path.partition("?")
    if not sep:
        return path
    parts = []
    for part in query.split("&"):
        key = part.split("=", 1)[0]
        # Compared DECODED (mitmproxy writes `auth[token]` as `auth%5Btoken%5D`); logged as sent.
        parts.append(f"{key}=‹redacted›" if unquote_plus(key) == name else part)
    return base + "?" + "&".join(parts)


def _user_agent(request) -> str:
    """The request's User-Agent, capped, or '' — never raises (logging must not break the proxy)."""
    try:
        return str(request.headers.get("user-agent", ""))[:_UA_MAX]
    except Exception:
        return ""


def _relays_as_it_arrives(status: int) -> bool:
    """Whether a response's body goes to the box as the upstream sends it, rather than whole once it
    has ended. mitmproxy buffers by default, and ``stream_large_bodies`` only switches a body of
    unknown length over once 1 MiB has piled up — so a streamed model reply (``text/event-stream``,
    chunked) reached the box all at once at its end: no first token, and no keep-alive ``ping``
    event to hold the client's idle timeout off, until the reply was over.

    The addon reads a response body for two things, both on an error: the 401 re-issue, which
    REPLACES the response in the ``response`` hook (its headers must not have gone to the client
    yet), and the network log's error snippet (``status >= 400``). Every other response with a body
    is relayed as it arrives — by status, not content type, so NDJSON, gRPC and long downloads are
    covered too and nothing has to name a streaming format. Not a posture: the same for every
    flow, whatever the rules, so it never reaches the proxy's launch env (ADR-0030)."""
    return 200 <= status < 400


def _error_snippet(response) -> str:
    """A short, single-line text snippet of an error response body for the Network Log. Returns ''
    when there's no readable body (empty, binary, or a decode/read failure) — never raises, because
    logging must not break the proxy."""
    try:
        raw = response.content  # decoded (de-chunked/decompressed) bytes, or None if not buffered
    except Exception:
        return ""
    if not raw:
        return ""
    text = raw[:_ERROR_BODY_MAX].decode("utf-8", "replace")
    return " ".join(text.split())[:_ERROR_BODY_MAX]  # collapse whitespace → one tidy line


# What EVERY minter gets: enough to run a program and reach the network, and nothing else.
# HOME matters (gh reads ~/.config/gh, the Codex minter its auth.json); the proxy vars matter
# because a minter on a host machine behind a mandatory egress proxy has no other way out.
_MINTER_BASE_ENV = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)


def _minter_env(env_keys: tuple[str, ...], values: dict[str, str] | None = None) -> dict[str, str]:
    """The environment a minter subprocess runs with: the base above plus the names its own rule
    declared — NOT this process's whole environment.

    mitmdump is a child of the supervisor, which merges ALL of `host.env` into its environment
    (every axis's secret, for every mechanism). Inheriting that gave each minter — and anything it
    ran — the full credential set for the price of one mint, which is a blast radius no minter
    needs:
    the github minter has no business reading the Anthropic key. Withholding is cheap and each
    plugin already knows exactly which vars its minter reads."""
    env = {k: os.environ[k] for k in _MINTER_BASE_ENV if k in os.environ}
    # A live-configured rule carries its secrets resolved (see `_resolve_secrets`); the legacy env
    # path still reads this process's environment.
    source = os.environ if values is None else values
    env.update({k: source[k] for k in env_keys if k in source})
    return env


def _read_host_env(path: Path | None) -> dict[str, str]:
    """``host.env``'s ``KEY=VALUE`` lines, parsed exactly as the supervisor's ``load_host_env``
    does (blank/comment lines skipped, surrounding quotes stripped). Missing/unreadable → ``{}``."""
    if path is None:
        return {}
    try:
        text = path.read_text()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip("'\"")
    return out


def _resolve_secrets(
    keys, host_env: dict[str, str], defaults: dict[str, str] | None = None
) -> dict[str, str]:
    """The values of ``keys`` a rule's minter may read: this process's environment first (the
    operator's own exports — the supervisor strips host.env's keys from it, so what remains is
    ambient, and ambient has always won), else ``host.env``, else the live file's derived
    ``defaults`` (non-secret identity a plugin computes from committed config — the supervisor's
    ``env_defaults``, same precedence as its ``setdefault``). Absent names are simply absent."""
    out: dict[str, str] = {}
    for key in keys:
        if key in os.environ:
            out[key] = os.environ[key]
        elif key in host_env:
            out[key] = host_env[key]
        elif defaults and key in defaults:
            out[key] = str(defaults[key])
    return out


def _file_stamp(path: Path | None) -> tuple[int, int, int] | None:
    """Identity + mtime + size: a writer that renames a new file into place (the supervisor)
    always changes the inode, so this can't miss a same-second rewrite the way mtime alone can."""
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


# 20+ unbroken chars from the base64/token alphabet: longer than any word a human-written
# diagnosis needs, shorter than every credential a minter handles (gh App tokens, JWT
# segments, OAuth access tokens are all well past 20). Paths/URLs can match too — redacting
# a path from a traceback is a price worth paying to never log a token.
_TOKEN_RUN_RE = re.compile(r"[A-Za-z0-9_+/=.-]{20,}")


def _redact_token_runs(text: str) -> str:
    return _TOKEN_RUN_RE.sub("‹redacted›", text)


def _mint_failure_detail(e: BaseException) -> str:
    """
    The minter's OWN reason, not just ``returned non-zero exit status 1``.

    Minters write a diagnosis to stderr and exit 1 by contract (e.g. "github_app_token: GitHub
    returned 404 — …"), but `subprocess.run(check=True)` captures stderr and `CalledProcessError`
    stringifies to the exit status alone. Dropping that text is the difference between a log line
    that names the broken credential and one that sends whoever reads it hunting: the whole
    symptom is `gh` getting 401s inside the box, where the host log is the only witness.

    stdout is deliberately NOT included at any level — that's where the minted token comes back.
    stderr is diagnostic *by contract*, but a crashing minter can still echo a half-minted
    credential (or argv/env carrying one) into a traceback, so token-shaped runs are redacted
    before any of it reaches the log — the prose of a diagnosis survives, opaque blobs don't.

    The BOX reads this too (:func:`_mint_failed_body`), so it leaves out what the box must not
    see: no command (the caller's log line adds that, host-side only), no path an ``OSError``
    names (argv[0] — a host path), and the catch-all's text redacted like stderr, since it can
    quote stdout (``int()`` of a malformed ``ttl``). What remains IS the minter's stderr, and the
    redaction only catches token-SHAPED runs: a short secret a minter prints there reaches the
    box, so a minter's stderr must stay a diagnosis, never a value.
    """
    if isinstance(e, subprocess.CalledProcessError):
        detail = (e.stderr or "").strip()
        if not detail:
            return f"exit {e.returncode}, no stderr"
        # Last lines first: a traceback's useful line is at the end.
        lines = detail.splitlines()
        tail = " / ".join(lines[-3:])
        return f"exit {e.returncode}: {_redact_token_runs(tail)[:500]}"
    if isinstance(e, subprocess.TimeoutExpired):
        return f"no output after {e.timeout}s — token service hung"
    if isinstance(e, json.JSONDecodeError):
        # The token rides in this stdout, so report the shape of the failure, never the bytes.
        return f"token service stdout was not the expected JSON ({e.msg} at position {e.pos})"
    if isinstance(e, KeyError):
        return f"token service JSON is missing the {e} key (expected 'value' and 'ttl')"
    if isinstance(e, OSError) and e.strerror:
        return f"{type(e).__name__}: {e.strerror}"  # not str(e): that appends the filename
    return f"{type(e).__name__}: {_redact_token_runs(str(e))[:500]}"


# How long a failed mint answers for its rule before the minter is run again. Clients retry a 5xx
# (the Anthropic SDK and Claude Code back off from about half a second), so without it every retry
# of every request re-ran a minter that had just failed: up to its 30 s timeout each time, each
# logged at ERROR. Long enough to absorb a burst of retries and the parallel requests an agent
# makes; short enough that a fix foldyard can't see (an App installation accepted, the network
# back) is picked up within a client's own retries. The usual fix needs no wait at all: a secret
# pasted into host.env re-creates the rule (`Injector._refresh_live`), and a new rule remembers
# nothing.
_MINT_FAILURE_MEMORY = 15.0


class _MintFailure:
    """What :meth:`_Rule.token` returns instead of a value when the minter failed: the reason,
    carried WITH the result rather than left on the rule, where a concurrent mint could overwrite
    it before the request that failed reads it."""

    __slots__ = ("reason",)

    def __init__(self, reason: str) -> None:
        self.reason = reason  # _mint_failure_detail's text: no command, token-shaped runs redacted


def _mint_failed_body(host: str | None, reason: str, *, refused: bool = False) -> bytes:
    """The proxy's own answer when a rule's mint failed. Forwarded, the box's dummy credential drew
    the upstream's 401 ("Bad credentials"), which names neither the cause nor where it is fixed,
    and an agent spent an hour on the wrong one. ``message`` is the key gh and most API clients
    print; a client that prints the raw body shows it too. Generic across every rule: unlike a held
    credential's 401 there is no provider shape to mimic, because this is not an auth answer — the
    fault is host-side, which is the 502's point.

    ``refused`` is the 401 re-issue: that request DID go upstream, with the cached token the
    upstream then refused, so it must not be told it was never sent — only a first mint failing
    answers INSTEAD of the request."""
    if refused:
        what = f"{host} after it refused the one this request carried (401)"
    else:
        what = f"{host}, so this request was not sent"
    message = (
        f"foldyard could not mint a credential for {what}: {reason}"
        " (on your computer, `fy host logs` has the details)"
    )
    return json.dumps({"message": message}).encode()


class _Rule:
    """One injection rule — a host whose auth this proxy rewrites, with its OWN minted-token cache.

    The proxy carries a SET of these (the multi-injector "rule set": github + claude + codex + any
    ``[[inject]]`` can all be live at once), each minting + caching independently. Built either from
    one entry of the ``INJECT_RULES`` JSON the foldyard proxy plugin emits, or — back-compat — from
    the legacy single ``INJECT_HOST``/``INJECT_COMMAND``/… env, which the proxy plugin still
    emits whenever there is exactly ONE rule."""

    def __init__(self, spec: dict, secrets: dict[str, str] | None = None) -> None:
        # The resolved values of `env_keys` for a live-configured rule (None → read os.environ).
        self._secrets = secrets
        self.key: str | None = None  # the live file's identity for this rule (see `refresh`)
        self.host = spec.get("host") or None
        self.command = spec.get("command") or None
        self.header = spec.get("header") or "Authorization"
        # Prepended to the minted value (e.g. "Bearer " for an OAuth `authorization` header): we
        # overwrite the header VERBATIM, so the minter/host.env carry the bare token + the scheme is
        # added here. Inject as a URL query param instead when query_param is set (XOR header).
        self.value_prefix = spec.get("value_prefix") or ""
        self.query_param = spec.get("query_param") or None
        # Only inject under this path prefix (e.g. "/mcp"), so one host can serve an app AND an
        # injected endpoint; empty → the whole host. Re-mint + re-issue once on a 401 if retry_401.
        self.path_prefix = spec.get("path_prefix") or None
        self.retry_401 = bool(spec.get("retry_401", True))
        # `verify` for the 401 re-issue: a CA-bundle path pins trust (the e2e points this at its
        # self-signed upstream); empty → system trust. TLS is never disabled.
        ca_bundle = spec.get("ca_bundle") or ""
        self.verify: str | bool = ca_bundle if ca_bundle else True
        # The host env var names THIS minter is allowed to see (declared by the contributing
        # plugin as `InjectRule.env`). Everything else is withheld — see `_minter_env`.
        self.env_keys = tuple(str(k) for k in (spec.get("env") or ()))
        # What the box sends where this rule injects (`InjectRule.dummies`): where several rules
        # match one request, the one whose dummy it carries is the one it asked for (`_rule_for`).
        # Exact unless `any_scheme`, as a held entry's. None → this rule can't be named.
        dummies = spec.get("dummies")
        self.dummies = tuple(
            d for d in (dummies if isinstance(dummies, list) else ()) if isinstance(d, str) and d
        )
        self.any_scheme = spec.get("any_scheme") is True
        self.switch = str(spec.get("switch") or "")  # what turns it on, for `_unnamed_body`
        # This rule's own cached value + the monotonic time it stops being usable, behind a
        # lock because they are read/written from more than one thread: the `running` hook
        # warms every rule on its own thread while the request path may already be calling
        # token(). Without it the two mint concurrently (defeating the warm-up) and, worse,
        # a reader can observe a fresh _value against the previous _expires_at — a token
        # handed out as valid long after it isn't, or vice versa.
        self._lock = threading.Lock()
        self._value: str | None = None
        self._expires_at: float = 0.0
        # The last mint's failure and when it happened, answered for _MINT_FAILURE_MEMORY instead
        # of running the minter again; a successful mint clears it. Behind the same lock.
        self._failure: _MintFailure | None = None
        self._failed_at: float = 0.0
        # The mint the event loop is waiting on (see `atoken`), shared by every request that
        # arrives while it runs. Touched on the loop only, so it needs no lock.
        self._inflight: asyncio.Future | None = None
        self._inflight_forced = False  # does the shared call above mint for sure (see atoken)?

    @property
    def active(self) -> bool:
        """A rule injects only with BOTH a host and a minter; one without (the capture-only env)
        contributes nothing — the Injector drops it so ``injecting`` reflects real rules only."""
        return bool(self.host and self.command)

    def matches(self, host: str | None, path: str) -> bool:
        """True when this rule should inject on a request: its host, and — if a path prefix is set —
        a path under it. Lets one host serve both an app and a separately-injected endpoint."""
        if not _injects_on(host, self.host):
            return False
        return not self.path_prefix or path.startswith(self.path_prefix)

    def label(self) -> str:
        """The rule as a person would find it when no switch is named: its host and path."""
        return f"{self.host}{self.path_prefix or ''}"

    def place(self) -> str:
        """Where this rule writes (`apply`), as a key: a query param, or a header without case."""
        return f"q:{self.query_param}" if self.query_param else f"h:{self.header.lower()}"

    def _mint(self) -> str:
        """Run this rule's host minter and cache its {value, ttl}. Raises on failure."""
        assert self.command, "minter command must be set before _mint() (active implies it)"
        out = subprocess.run(
            shlex.split(self.command),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
            env=_minter_env(self.env_keys, self._secrets),
        ).stdout
        data = json.loads(out)
        self._value = str(data["value"])
        # Refresh a little before the reported ttl; the minter already subtracts its own safety
        # margin, this is belt-and-braces against clock skew on long-lived flows.
        self._expires_at = time.monotonic() + max(0, int(data["ttl"]) - 30)
        ctx.log.info(f"egress_proxy: minted token for {self.host} (ttl≈{data['ttl']}s)")
        return self._value

    def token(self, *, force: bool = False, warm: bool = False) -> str | _MintFailure:
        """The value to inject, or — when the minter failed — a :class:`_MintFailure` naming why,
        which the request path answers the box with instead of forwarding its dummy. A failure is
        remembered for :data:`_MINT_FAILURE_MEMORY` and answered from memory meanwhile, ``force``
        included (see :meth:`_settled`)."""
        # Held across the mint, so a warm-up and a concurrent request collapse to ONE
        # subprocess: the second caller waits and then sees the fresh cache. The minter has
        # its own 30s timeout, which bounds how long that wait can be.
        with self._lock:
            settled = self._settled(force)
            if settled is not None:
                return settled
            try:
                value = self._mint()
            except Exception as e:
                # WARN on the startup warm-up (`warm`), ERROR on the request path. Not
                # cosmetic: mitmproxy's ErrorCheck addon EXITS the process when anything logs
                # at ERROR during startup, so one rule whose credential is missing from
                # host.env would kill the whole proxy — which the supervisor respawns, forever
                # — cutting egress for every host whose credential was fine. Same invariant
                # `requires` protects (a proxy that won't launch connection-refuses every box
                # request): degrade ONE host, never all egress. The request path is past the
                # startup window, so it keeps the loud level. Logged here, per minter RUN — a
                # failure answered from memory logs nothing, so a retrying client can't flood it.
                report = ctx.log.warn if warm else ctx.log.error
                detail = _mint_failure_detail(e)
                # Lead with the HOST: that's the axis a reader is trying to identify, and
                # the command alone makes them map a module path back to a mode by hand.
                report(f"egress_proxy: mint failed for {self.host} — {detail} [{self.command}]")
                self._failure, self._failed_at = _MintFailure(detail), time.monotonic()
                return self._failure
            self._failure = None
            return value

    def _settled(self, force: bool) -> str | _MintFailure | None:
        """What :meth:`token` answers without running the minter — a live cached value (unless
        ``force``), else a failure still inside its window — or None. The caller holds the lock.

        ``force`` (a 401 re-issue: the upstream refused the cached value) skips the value but
        NOT a remembered failure. The two say different things: a cached value can be wrong
        without the cache knowing, which is what the 401 reveals; a failure is the minter's own
        answer from seconds ago, and a 401 says nothing new about it. Re-running it there would
        undo the memory exactly when it matters — a revoked token draws a 401 for every request
        still in flight with it, one minter run each."""
        now = time.monotonic()
        if not force and self._value is not None and now < self._expires_at:
            return self._value
        if self._failure is not None and now - self._failed_at < _MINT_FAILURE_MEMORY:
            return self._failure
        return None

    def _cached(self, force: bool) -> str | _MintFailure | None:
        """:meth:`_settled` without waiting for the lock: a mint holding it (the warm-up's)
        means None — wait for that mint off the loop."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return self._settled(force)
        finally:
            self._lock.release()

    async def atoken(self, *, force: bool = False) -> str | _MintFailure:
        """:meth:`token` for the event loop, which must never wait on a minter: mitmproxy runs
        every connection's hooks on that one loop, so a mint run there (up to its 30 s timeout)
        froze ALL proxied traffic, not just this host's — and clients retry a 502, once per
        retry. A cached answer is returned at once; otherwise the mint runs on a worker thread
        and the request awaits it, while other requests carry on.

        Requests that arrive while it runs await the SAME mint instead of queueing behind the
        lock, one worker thread each — on a hung minter enough of those would fill the default
        executor and stall every other rule's mint behind them. ``shield``: a request that goes
        away (the client hung up) must not cancel the mint the others are waiting on.

        A `force` caller joins only a FORCED call. A plain one may not mint at all: started because
        the warm-up held the lock (:meth:`_cached` reads that as "nothing"), it can return the
        still-cached token — the very one the upstream just refused. So `force` lets a plain call
        finish, then forces its own (or joins a forced one started meanwhile)."""
        cached = self._cached(force)
        if cached is not None:
            return cached
        while True:
            flight = self._inflight
            if flight is None or flight.done():
                flight = asyncio.ensure_future(asyncio.to_thread(self.token, force=force))
                self._inflight, self._inflight_forced = flight, force
                flight.add_done_callback(lambda done: self._landed(done))
                return await asyncio.shield(flight)
            if self._inflight_forced or not force:
                return await asyncio.shield(flight)
            await asyncio.shield(flight)  # a plain lookup: let it land, then mint for ourselves

    def _landed(self, flight: asyncio.Future) -> None:
        """Forget the shared call once it lands — unless a newer one has already replaced it."""
        if self._inflight is flight:
            self._inflight, self._inflight_forced = None, False

    def invalidate(self) -> None:
        """Forget the cached value, so the next request mints afresh — unless a failure is still
        remembered: that is the minter's answer, not the refused token's, and stands its window."""
        with self._lock:
            self._value = None
            self._expires_at = 0.0

    def apply(self, request, value: str) -> None:
        """Inject the minted value — a URL query param or, by default, an OVERWRITTEN header (the
        box only ever sends a dummy). ``value_prefix`` (e.g. "Bearer ") is added here so the
        minter/host.env keep the bare token. A ``request.query`` assignment reflects in the URL."""
        value = self.value_prefix + value
        if self.query_param:
            request.query[self.query_param] = value
        else:
            request.headers[self.header] = value


# ── the attributing forwarder's stamp (ADR-0034) ──────────────────────────────────────
#
# On a walled Lima VM with `[machine] attribution = "record"`, every connection from the VM reaches
# this proxy through foldyard's forwarder, which writes ONE `X-Fy-Origin` header into the first
# request head it carries — where the connection came from, under an HMAC keyed by a file only the
# host and root in the guest can read — and parses nothing after that head. So the stamp is bound
# to the CLIENT CONNECTION here, never to one request: a 407 retry, a keep-alive request and every
# request decrypted inside a CONNECT arrive without one and inherit the first head's verdict. Any
# stamp header on a later head was written by the client (the forwarder strips those and adds its
# own only to the first), so it is stripped and never trusted. No stamp header ever goes upstream.

_ORIGIN_HEADER = "X-Fy-Origin"
_UNATTRIBUTED = "unattributed"  # no stamp: not through the forwarder (a host-side client, say)
_FORGED = "forged"  # a stamp that didn't verify, or more than one on the first head


def _verify_origin(values: list[str], key: bytes | None) -> dict | str:
    """The first head's stamp headers → the verified fields (``mac`` dropped), or why not."""
    if not values:
        return _UNATTRIBUTED
    if len(values) != 1 or key is None:
        return _FORGED
    import hashlib
    import hmac

    fields, sep, mac = values[0].rpartition("; mac=")
    want = hmac.new(key, fields.encode(), hashlib.sha256).hexdigest()
    if not sep or not hmac.compare_digest(want, mac.strip()):
        return _FORGED
    out = {}
    for pair in fields.split("; "):
        k, eq, v = pair.partition("=")
        if not eq or not k:
            return _FORGED
        out[k] = v
    if out.pop("v", None) != "1":
        return _FORGED
    return out


class Injector:
    def __init__(self) -> None:
        # The injection rule SET. INJECT_RULES (a JSON list) wins — the multi-injector rules the
        # foldyard proxy plugin emits; else the legacy single INJECT_HOST/COMMAND/… env. That is
        # NOT a compatibility shim: the plugin emits those keys for every single-rule config.
        #
        # With LIVE_FILE set (foldyard's supervisor always sets it) the rules, the wall switch and
        # the passthrough list come from that file instead, re-read whenever it changes — so a
        # posture change reaches a RUNNING proxy and nothing in flight is cut (see `refresh`).
        live = os.environ.get("LIVE_FILE", "")
        self.live_path = Path(live) if live else None
        host_env = os.environ.get("HOST_ENV_FILE", "")
        self.host_env_path = Path(host_env) if host_env else None
        self._live_stamp: tuple | None = None
        self._observing_since: str | None = None
        self._running = False
        self._warm_threads: list[threading.Thread] = []
        self._set_rules([] if self.live_path else self._load_rules())
        # Dummies at rest (LIVE_FILE's `held`): answered here with the fix, never forwarded.
        self.held: list[dict] = []
        self.held_hosts: set[str] = set()
        # Where two switches' rules overlap and so neither injects (LIVE_FILE's `overlaps`):
        # answered here with the message, never forwarded with the dummy.
        self.overlaps: list[dict] = []
        self.overlap_hosts: set[str] = set()
        # Phase A′: what to do with HTTPS we aren't injecting — "full" (decrypt+log) or
        # "passthrough" (blind-tunnel + SNI-log). Default "full" keeps the pre-A′ behaviour for
        # any caller that doesn't set CAPTURE_MODE.
        self.capture_mode = os.environ.get("CAPTURE_MODE", "full")
        # Trusted hosts to blind-tunnel even under "full" (don't decrypt — fast + low-noise).
        self.passthrough_hosts = [
            h for h in os.environ.get("PASSTHROUGH_HOSTS", "").split(",") if h
        ]
        log_file = os.environ.get("PROXY_LOG_FILE", _DEFAULT_LOG)
        self.log_path = Path(log_file) if log_file else None
        # Egress wall: when DEFAULT_DENY is on, refuse any host not in the allowlist. The static
        # switch is read once (toggling it restarts the daemon); the `allow` patterns live in
        # ALLOW_FILE, re-read per request (mtime-cached) so a host-side grant lands with no restart.
        self.default_deny = os.environ.get("DEFAULT_DENY", "") == "1"
        # A git push is refused except on the hosts a push-capable credential is injected on
        # (LIVE_FILE's `push_hosts`; standalone, PUSH_HOSTS). None by default, like a missing file.
        self.push_hosts = [h for h in os.environ.get("PUSH_HOSTS", "").split(",") if h]
        allow_file = os.environ.get("ALLOW_FILE", "")
        self.allow_path = Path(allow_file) if allow_file else None
        self._allow_mtime: float = -1.0
        self._allow_patterns: list[str] = []
        # The path grants (ALLOW_FILE's "allow" entries with a path), host → prefixes. Kept out of
        # `_allow_patterns`, so nothing that judges a whole host can mistake one for a host grant.
        self._path_grants: dict[str, tuple[str, ...]] = {}
        # (client id, host) pairs that may dial a host granted only for paths: a connection whose
        # ClientHello the proxy saw (so it is decrypted and every request in it judged), or a
        # cleartext request a path grant let through. A raw-TCP tunnel is neither, and is refused
        # its dial. Dropped on disconnect.
        self._path_dials: set[tuple[str, str]] = set()
        # (host, path) a granted host's redirect pointed at → (the redirecting host, when): named
        # on the refusal of the request that follows, so the operator sees why the host came up.
        self._redirects: dict[tuple[str, str], tuple[str, float]] = {}
        # The follow grants (ALLOW_FILE's `follow`, see `_follow_rules`), and what they vouched
        # for: (host, path with query) a follow grant's source redirected to → (rule key, the
        # redirecting host, links so far, when, the judged path without its query). Bounded and
        # short-lived, like `_redirects` — but this one ALLOWS: that exact URL, read-only, while
        # its rule still targets it (`_vouch_for`).
        self._follows: tuple[tuple[str, str, str, tuple[tuple[str, str], ...]], ...] = ()
        self._vouched: dict[tuple[str, str], tuple[str, str, int, float, str]] = {}
        # (client id, host) → the keys of the rules whose vouched reads went out on that
        # connection (h2 may carry several): that host stays judged request by request for it
        # (never blind, raw bytes never relayed) until it closes, so a download outlives the
        # vouch — and ends when any of those rules stops reaching the host (`_sweep`). Dropped
        # on disconnect and on close.
        self._vouch_conns: dict[tuple[str, str], set[str]] = {}
        # host key → monotonic time of its last would-block row (see _WOULD_BLOCK_EVERY).
        self._would_block_seen: dict[str, float] = {}
        # The live build secrets' hashes → expiry (BUILD_TOKENS_FILE, written by the host's build
        # gate): a connection presenting one is a build the host started — tunnelled, attributed
        # to the build in the log, and allowed the build-scoped grants (ALLOW_FILE's
        # `build_allow`). The bare marker is none of those.
        tokens = os.environ.get("BUILD_TOKENS_FILE", "")
        self.tokens_path = Path(tokens) if tokens else None
        self._tokens_stamp: tuple | None = None
        self._tokens: dict[str, float] = {}
        self._build_patterns: list[str] = []
        # The build-scoped path grants (`build_allow` entries with a path), host → prefixes: a
        # build reaches them decrypted and judged request by request, as the box does its own.
        self._build_path_grants: dict[str, tuple[str, ...]] = {}
        # Client connections whose CONNECT carried a live build secret: tunnelled, not decrypted,
        # when the wall let the host through as a whole (see _BUILD_TUNNEL_USER); their requests
        # are the build's either way (its grants, its rows). Dropped on disconnect.
        self._build_clients: set[str] = set()
        # Every connection a CONNECT let through, by client id: what `_sweep` re-judges when the
        # policy narrows (see `refresh`). Dropped on disconnect.
        self._conns: dict[str, dict] = {}
        # Upstream connections that LANDED on a local address, by client id → {upstream id:
        # (address, port, reached by name)}: from `server_connected`'s peer, so a name that
        # resolved there counts, and a cleartext request (no CONNECT, no `_conns` entry) too. By
        # the upstream's own id: one client may hold two to the same address and port (concurrent
        # HTTP/2 requests to an HTTP/1 upstream), and one ending must forget only itself. A dial
        # there is judged in every mode, so `_sweep` re-judges these in every mode: a revoked
        # grant closes them.
        self._local_dials: dict[str, dict[object, tuple[str, int, bool]]] = {}
        # Client connections carrying a raw TCP tunnel (`tcp_start`): bytes no request hook sees,
        # so a path grant is no grant for them when `_sweep` re-judges them. Dropped on disconnect.
        self._raw_clients: set[str] = set()
        # Connections whose CONNECT the proxy answered itself, with no upstream dialled (see
        # `http_connect`), by client id → the refusal row still owed for it: written when a
        # request inside is refused (its own, fuller row replaces it), or when the connection
        # ends without one (a client that doesn't trust our CA, one that spoke no HTTP). None
        # for a host the proxy answers there (``held``/``overlaps``), which owes no row.
        self._answered: dict[str, dict | None] = {}
        # Client connections that presented a live build secret on a cleartext request the wall
        # let through on a build-scoped grant — so `server_connect` lets that dial out too.
        self._build_requesters: set[str] = set()
        # The resolver `_guard_resolver` put on the event loop (at the first dial), to vet names.
        self._guard = None
        self._policy_dirty = False
        # The attributing forwarder's stamp (LIVE_FILE's `origin`; see _verify_origin). Off — no
        # key file named — nothing is read, stripped or recorded: today's behaviour exactly.
        self.origin_on = False  # a key file is named: stamps are verified and ALWAYS stripped
        self.origin_record = False  # …and every row says whose it is, `unattributed` included
        self._origin_key: bytes | None = None
        self._origin_key_stamp: tuple | None = None
        self._origin_key_path: Path | None = None
        # client connection id → its first head's verdict (fields, or why not). Dropped on
        # disconnect.
        self._origins: dict[str, dict | str] = {}
        if self.live_path is not None:
            self.refresh()  # the first read: rules, wall and passthrough all come from the file

    def _set_rules(self, rules: list[_Rule]) -> None:
        self.rules = rules
        self.inject_hosts = {r.host for r in rules}
        self.injecting = bool(rules)

    def refresh(self) -> bool:
        """Pick up any policy change — the live settings, the allowlist — and close the open
        connections the new policy would not have allowed; True when something changed. Called at
        the top of every hook and once a second by ``_watch`` (an idle tunnel sends no requests,
        and a narrowing must still reach it).

        The restart this replaced cut every connection, which also cut the ones a narrowing no
        longer allows. Keeping that property without the collateral means re-judging each one:
        a connection whose CONNECT the wall would now refuse is closed, and so is a blind tunnel
        the policy would now decrypt (its host left the passthrough list, or became an injector's).
        Widening closes nothing."""
        changed = self._refresh_live()
        self._refresh_allow()
        if self._policy_dirty:
            self._policy_dirty = False
            changed = True
            self._sweep()
        return changed

    def _refresh_live(self) -> bool:
        """Re-read LIVE_FILE (and the host.env its rules' secrets come from) if either changed;
        True when it did.

        A rule whose spec AND resolved secrets are unchanged keeps its object — so its cached
        token survives a posture change that only touched other rules. A new or changed rule
        starts cold and, once the proxy is running, is warmed off the request path (at WARN, as
        at startup: one host's missing credential is never all egress). An unreadable or
        malformed file fails CLOSED — no rules, the wall enforcing, nothing tunnelled blind —
        like ALLOW_FILE: a parse error never widens egress."""
        if self.live_path is None:
            return False
        stamp = (_file_stamp(self.live_path), _file_stamp(self.host_env_path))
        if stamp == self._live_stamp:
            return False
        first = self._live_stamp is None
        self._live_stamp = stamp
        try:
            data = json.loads(self.live_path.read_text())
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as e:
            ctx.log.warn(f"egress_proxy: live settings unreadable ({e}) — failing closed")
            data = {}
        host_env = _read_host_env(self.host_env_path)
        defaults = data.get("defaults") if isinstance(data.get("defaults"), dict) else {}
        previous = {getattr(r, "key", None): r for r in self.rules}
        rules: list[_Rule] = []
        fresh: list[_Rule] = []
        specs = data.get("rules")
        for spec in specs if isinstance(specs, list) else []:
            if not isinstance(spec, dict):
                continue
            secrets = _resolve_secrets(spec.get("env") or (), host_env, defaults)
            key = json.dumps([spec, secrets], sort_keys=True)
            rule = previous.get(key)
            if rule is None:
                rule = _Rule(spec, secrets)
                rule.key = key
                fresh.append(rule)
            if rule.active:
                rules.append(rule)
        self._set_rules(rules)
        # A new learn window: rows rate-limited before it must not hide a host inside it.
        observing = data.get("observing_since")
        if not first and observing != self._observing_since:
            self._would_block_seen = {}
        self._observing_since = observing
        self.default_deny = data.get("default_deny", True) is not False
        # Fail closed the other way round: only a well-formed host list lifts the push refusal,
        # and only on those hosts — an absent field, a malformed one, a malformed file or a missing
        # one all refuse everywhere. An old supervisor's every-host `allow_push` lifts nothing.
        self.push_hosts = _push_hosts(data.get("push_hosts"))
        held = data.get("held")
        self.held = [h for h in held if _valid_held(h)] if isinstance(held, list) else []
        self.held_hosts = {h["host"] for h in self.held}
        overlaps = data.get("overlaps")
        self.overlaps = [
            {**o, "host": _norm_host(o["host"])}  # compared with the destination, which is normed
            for o in (overlaps if isinstance(overlaps, list) else [])
            if _valid_overlap(o)
        ]
        self.overlap_hosts = {o["host"] for o in self.overlaps}
        passthrough = data.get("passthrough")
        self.passthrough_hosts = (
            [str(h) for h in passthrough if h] if isinstance(passthrough, list) else []
        )
        origin = data.get("origin") if isinstance(data.get("origin"), dict) else {}
        key_file = origin.get("key_file")
        self._origin_key_path = Path(key_file) if isinstance(key_file, str) and key_file else None
        self.origin_on = self._origin_key_path is not None
        self.origin_record = self.origin_on and origin.get("record") is True
        self._origin_key_stamp = None  # re-read the key on the next connection
        if not first:
            enforce = "on" if self.default_deny else "off"
            hosts = ", ".join(sorted(r.host for r in rules if r.host)) or "none"
            lifted = f" except on {', '.join(self.push_hosts)}" if self.push_hosts else ""
            ctx.log.info(
                f"egress_proxy: settings reloaded — injecting {hosts}; allowlist enforce {enforce};"
                f" git push refused{lifted}"
            )
        if self._running:
            self._warm([r for r in fresh if r.active])
        self._policy_dirty = True
        return True

    def _warm(self, rules: list[_Rule]) -> None:
        threads = [
            threading.Thread(
                target=lambda r=r: r.token(warm=True), daemon=True, name=f"egress-warm-{r.host}"
            )
            for r in rules
        ]
        # Only the warm-ups still running are kept (for the tests to join): this runs on every
        # reload that brings a new rule, for as long as the proxy lives.
        self._warm_threads = [t for t in self._warm_threads if t.is_alive()] + threads
        for t in threads:
            t.start()

    async def _watch(self) -> None:
        """Poll the live settings once a second, so a change lands even on a proxy with no new
        requests — an idle tunnel sends none, and a narrowing must still reach it."""
        while True:
            await asyncio.sleep(1)
            try:
                self.refresh()
            except Exception as e:  # the watcher must outlive any one bad read
                ctx.log.warn(f"egress_proxy: live settings refresh failed: {e}")

    def done(self) -> None:
        watcher = getattr(self, "_watcher", None)
        if watcher is not None:
            watcher.cancel()

    def _load_rules(self) -> list[_Rule]:
        """Build the injection rule set. ``INJECT_RULES`` (a JSON list of rule objects) is the
        multi-injector contract; absent/empty/malformed falls back to ONE rule from the legacy
        single-injector env (defaults preserve the historical github behaviour for the bash recipe).
        Capture-only (empty host/command) yields no active rule, so ``injecting`` is then False."""
        raw = os.environ.get("INJECT_RULES", "")
        if raw:
            try:
                specs = json.loads(raw)
            except ValueError:
                ctx.log.error(
                    f"egress_proxy: INJECT_RULES is not valid JSON — injecting nothing: {raw[:200]}"
                )
                specs = []
            rules = [_Rule(s) for s in specs if isinstance(s, dict)]
            return [r for r in rules if r.active]
        legacy = _Rule(
            {
                "host": os.environ.get("INJECT_HOST", "api.github.com"),
                "command": os.environ.get("INJECT_COMMAND", ""),
                "header": os.environ.get("INJECT_HEADER", "Authorization") or "Authorization",
                "value_prefix": os.environ.get("INJECT_VALUE_PREFIX", ""),
                "query_param": os.environ.get("INJECT_QUERY_PARAM", ""),
                "path_prefix": os.environ.get("INJECT_PATH_PREFIX", ""),
                "retry_401": os.environ.get("INJECT_RETRY_401", "1") == "1",
                "ca_bundle": os.environ.get("INJECT_RETRY_CA_BUNDLE", ""),
                "env": [k for k in os.environ.get("INJECT_ENV_KEYS", "").split(",") if k],
            }
        )
        return [legacy] if legacy.active else []

    def _rule_for(self, flow: http.HTTPFlow) -> _Rule | None:
        """The rule that should inject on this request, or None (capture-only / non-target).
        HTTPS only, by scheme: a cleartext request to a target host — even on :443 — gets no
        credential, on the way out (`request`) or on a 401 re-issue (`response`).

        One rule matching the host and path is THE rule, whatever the request carries — exactly as
        before rules could share a host — save a request carrying only the dummy of another
        credential on that host (on or at rest, whatever its path), in another place, which gets
        that one's held answer or `_misdirected`'s instead. Several
        (header-disjoint injectors: the registry lets rules share a host and path only when each
        writes its own place and the box sends a dummy for each) → the one rule whose dummy the
        request carries in that rule's place, else none: a request naming none of them, or more
        than one, gets no credential (`_unnamed` answers it). Never the first match: on a shared
        host that writes one client's credential onto another client's requests.

        Once a rule has written this request's credential, only a rule writing that same place is
        its rule: should the one it named go away in flight, the other left alone on the host must
        not re-issue its 401 (`response`) with a second credential the request never asked for."""
        matching = self._matching(flow)
        if len(matching) <= 1:
            rule = matching[0] if matching else None
            # ...unless the request names only ANOTHER credential on this host, in a place the
            # rule doesn't write: the lone rule would send it out on its own credential, beside the
            # other's dummy. It gets that credential's held answer, or `_misdirected`'s. (In the
            # rule's own place the rule overwrites the dummy, and an active rule wins.)
            if rule is not None and not self._names(flow, rule) and self._stray(flow, rule):
                rule = None
        else:
            named = [rule for rule in matching if self._names(flow, rule)]
            rule = named[0] if len(named) == 1 else None
        sent = flow.metadata.get("egress_proxy_sent")
        if rule is not None and sent and rule.place() not in sent:
            return None
        return rule

    def _matching(self, flow: http.HTTPFlow) -> list[_Rule]:
        """Every rule whose host and path this request matches (see `_injectable`)."""
        dest = self._injectable(flow)
        if dest is None:
            return []
        return [rule for rule in self.rules if rule.matches(dest, flow.request.path)]

    @staticmethod
    def _names(flow: http.HTTPFlow, rule: _Rule) -> bool:
        """Does this request carry one of ``rule``'s dummies in the place it injects? Read as the
        box SENT it: once a rule has written its credential there (`_on_request`), the dummy it
        replaced is what counts — so the 401 re-issue and the log find the rule the request
        named, not whichever the minted value happens to look like."""
        sent = flow.metadata.get("egress_proxy_sent") or {}
        if rule.place() in sent:
            value = sent[rule.place()]
        elif rule.query_param:
            value = flow.request.query.get(rule.query_param)
        else:
            value = flow.request.headers.get(rule.header)
        return any(_carries_dummy(value, d, rule.any_scheme) for d in rule.dummies)

    def _unnamed(self, flow: http.HTTPFlow) -> tuple[list[_Rule], int] | None:
        """The rules that share this request's host and path when it names none of them, or more
        than one (:meth:`_rule_for` gives it no credential), with how many it named; else None."""
        matching = self._matching(flow)
        if len(matching) <= 1:
            return None
        named = sum(self._names(flow, rule) for rule in matching)
        return None if named == 1 else (matching, named)

    def _stray(self, flow: http.HTTPFlow, rule: _Rule) -> tuple[str, str] | None:
        """Another credential on this request's host whose dummy it carries, in a place ``rule``
        doesn't write — an active rule's or a resting switch's, whatever path that one covers:
        (its switch, the host and path it injects on); else None."""
        request = flow.request
        dest = _destination(request)
        for other in self.rules:
            if other is rule or other.host != dest or other.place() == rule.place():
                continue
            if self._names(flow, other):
                return other.switch or other.label(), other.label()
        for entry in self.held:
            if entry["host"] != dest or _held_place(entry) == rule.place():
                continue
            param = entry.get("query_param")
            value = request.query.get(param) if param else request.headers.get(entry["header"])
            if _carries_dummy(value, entry["dummy"], entry.get("any_scheme") is True):
                return str(entry.get("axis") or ""), dest + (entry.get("path_prefix") or "")
        return None

    def _misdirected(self, flow: http.HTTPFlow) -> tuple[_Rule, tuple[str, str]] | None:
        """The lone rule on this request's host and path, and the other credential the request
        names instead (:meth:`_stray`), when :meth:`_rule_for` defers to that one; else None."""
        matching = self._matching(flow)
        if len(matching) != 1 or self._names(flow, matching[0]):
            return None
        stray = self._stray(flow, matching[0])
        return (matching[0], stray) if stray else None

    @staticmethod
    def _injectable(flow: http.HTTPFlow) -> str | None:
        """The destination of a request a rule may inject on, else None: HTTPS only, and only
        where destination, Host header and TLS SNI all agree — a credential goes to the host the
        connection really reaches, never to one the client merely names."""
        if flow.request.scheme != "https":
            return None
        dest = _destination(flow.request)
        if _claim_mismatch(flow.request):
            return None
        sni = _norm_host(getattr(getattr(flow, "client_conn", None), "sni", None))
        if sni and sni != dest:
            return None
        return dest

    def _overlap_for(self, flow: http.HTTPFlow) -> dict | None:
        """The ``overlaps`` entry this request falls under, or None — matched exactly as the
        rules it holds back would have matched it (:meth:`_rule_for`), whatever credential the
        box sent: those rules would have overwritten it either way."""
        dest = self._injectable(flow)
        if dest is None:
            return None
        for entry in self.overlaps:
            if dest == entry["host"] and flow.request.path.startswith(entry.get("path_prefix", "")):
                return entry
        return None

    def _held_for(self, flow: http.HTTPFlow) -> dict | None:
        """The ``held`` entry this request's credential is the dummy of, or None. HTTPS only (a
        dummy in the clear is left to the wall), and only the dummy (see :func:`_carries_dummy`):
        anything else the box sends to that host — a real credential, or none at all — meets the
        wall like any other request. Any port — answering sends nothing anywhere; it is the
        CONNECT exemption that stays 443-only."""
        request = flow.request
        if request.scheme != "https":
            return None
        for entry in self.held:
            if _destination(request) != entry["host"] or not request.path.startswith(
                entry.get("path_prefix") or ""
            ):
                continue
            param = entry.get("query_param")
            value = request.query.get(param) if param else request.headers.get(entry["header"])
            if _carries_dummy(value, entry["dummy"], entry.get("any_scheme") is True):
                return entry
        return None

    # ── egress allowlist (the default-deny wall) ───────────────────────────────
    def _origin_key_now(self) -> bytes | None:
        """The forwarder's key (its file's text, as the forwarder keys with it), re-read when the
        file changes. Unreadable ⇒ ``None``: every stamp then reads ``forged``, never trusted."""
        path = self._origin_key_path
        if path is None:
            return None
        stamp = _file_stamp(path)
        if stamp != self._origin_key_stamp:
            self._origin_key_stamp = stamp
            try:
                text = path.read_text().strip()
            except OSError:
                text = ""
            self._origin_key = text.encode() if len(text) == 64 else None
        return self._origin_key

    def _bind_origin(self, flow: http.HTTPFlow) -> None:
        """Take the stamp off ``flow``'s request head; on the connection's FIRST head, its verdict
        becomes the connection's. Every head, first or not, leaves without a stamp header."""
        if not self.origin_on:
            return
        values = list(flow.request.headers.get_all(_ORIGIN_HEADER))
        if values:
            del flow.request.headers[_ORIGIN_HEADER]
        client = getattr(flow, "client_conn", None)
        if client is None or client.id in self._origins:
            return  # a later head: whatever it carried was the client's
        self._origins[client.id] = _verify_origin(values, self._origin_key_now())

    def _with_origin(self, entry: dict, client_id: str | None) -> dict:
        """``entry`` with whose connection it was, when there is something to say: a verified
        stamp or a forged one always, ``unattributed`` only while recording is on."""
        verdict = self._origins.get(client_id) if client_id is not None else None
        if verdict is None and self.origin_record:
            verdict = _UNATTRIBUTED
        if verdict is not None and (self.origin_record or verdict != _UNATTRIBUTED):
            entry["origin"] = verdict
        return entry

    def _refresh_allow(self) -> None:
        """Re-read ALLOW_FILE when its mtime changes, so a host-side `allow` grant takes effect
        with NO daemon restart. Fail toward MORE blocking: a missing/unreadable/malformed file
        leaves the allow set EMPTY — a parse error never widens egress."""
        before = self._grant_state()
        if self.allow_path is None:
            self._clear_grants()
        else:
            try:
                mtime = self.allow_path.stat().st_mtime
            except OSError:
                self._clear_grants()
                self._allow_mtime = -1.0
                mtime = None
            if mtime is not None and mtime != self._allow_mtime:
                self._allow_mtime = mtime
                try:
                    data = json.loads(self.allow_path.read_text())
                    data = data if isinstance(data, dict) else {}
                except (OSError, ValueError):
                    data = {}
                allow, build = data.get("allow", []), data.get("build_allow", [])
                allow = [str(p) for p in allow] if isinstance(allow, list) else []
                self._allow_patterns = [p for p in allow if "/" not in p]
                self._path_grants = _path_grants([p for p in allow if "/" in p])
                # A build's path entry is a path grant for builds, never read as its host.
                build = [str(p) for p in build] if isinstance(build, list) else []
                self._build_patterns = [p for p in build if "/" not in p]
                self._build_path_grants = _path_grants([p for p in build if "/" in p])
                # Runtime only: a follow lets whoever sent the request read where it was sent,
                # and a runtime grant answers a build as it does the box.
                self._follows = _follow_rules(data.get("follow"))
        if self._grant_state() != before:
            self._policy_dirty = True  # a grant came or went: `refresh` re-judges open tunnels

    def _grant_state(self) -> tuple:
        return (
            self._allow_patterns,
            self._build_patterns,
            self._path_grants,
            self._build_path_grants,
            self._follows,
        )

    def _clear_grants(self) -> None:
        self._allow_patterns, self._build_patterns = [], []
        self._path_grants, self._build_path_grants = {}, {}
        self._follows = ()

    def _allowed(self, host: str | None) -> bool:
        """True if `host` may egress under default-deny: any injector host is always exempt (we must
        reach it to mint), else it must match an ALLOW_FILE pattern (exact or ``*.suffix``)."""
        if host in self.inject_hosts:
            return True
        self._refresh_allow()
        return _host_matches(host, self._allow_patterns)

    def _path_prefixes(self, host: str | None, build: bool = False) -> tuple[str, ...]:
        """The prefixes ``host`` is granted for when it isn't granted as a whole: the runtime path
        grants, and for a ``build`` the build-scoped ones too — unless a grant covers the whole
        host for that client (a build's own whole-host grant is tunnelled, as before). Empty
        otherwise."""
        if not host:
            return ()
        self._refresh_allow()
        if self._allowed(host) or (build and self._build_granted(host, _HTTPS_PORT, _HTTPS_PORT)):
            return ()
        prefixes = self._path_grants.get(host, ())
        if build and host in self._build_path_grants:
            prefixes = tuple(sorted({*prefixes, *self._build_path_grants[host]}))
        return prefixes

    def _path_only(self, host: str | None, build: bool = False) -> bool:
        """Is ``host`` reached (by this client: a ``build`` or the box) for some requests and not
        as a whole — granted for some paths, or holding a URL a follow grant vouched for
        (:meth:`_vouched_only`)? Such a host is reached only decrypted, request by request
        (:meth:`_path_granted`, :meth:`_vouch_for`): its CONNECT is answered in the proxy, its
        dial waits for a ClientHello, and it is never blind-tunnelled."""
        return bool(self._path_prefixes(host, build)) or self._vouched_only(host, build)

    def _vouched_only(self, host: str | None, build: bool = False) -> bool:
        """Does ``host`` hold a live vouched URL, or a connection one went out on, and no grant of
        the whole host (to this client)?"""
        if not host or host not in self._vouch_hosts():
            return False
        return not (self._allowed(host) or (build and self._build_granted(host, 443, 443)))

    def _vouch_hosts(self) -> set[str]:
        """The hosts a follow grant reaches right now: each live vouched URL's, and each open
        connection's a vouched read went out on — while the rule that vouched still targets it
        (:meth:`_rule_reaches`)."""
        self._refresh_allow()
        now = time.monotonic()
        live = {
            host
            for (host, _), (key, _, _, at, path) in self._vouched.items()
            if now - at <= _VOUCH_SECONDS and self._rule_reaches(key, host, path)
        }
        return live | {
            host
            for (_, host), keys in self._vouch_conns.items()
            if any(self._rule_reaches(key, host) for key in keys)
        }

    def _rule_reaches(self, key: str, host: str, path: str | None = None) -> bool:
        """Does the follow grant ``key`` reach ``host`` NOW — one of its current targets' host
        patterns holds it, and, given a judged ``path``, that target's prefix holds the path too?
        A rule's key is its source, which outlives a change to its targets. Judged on the rules
        as last read: the caller refreshes them once (`_refresh_allow` stats the file), not this
        per voucher."""
        for rule_key, _source, _prefix, targets in self._follows:
            if rule_key != key:
                continue
            if path is None:
                if any(_host_matches(host, [h]) for h, _ in targets):
                    return True
            elif _follows_to(host, path, targets):
                return True
        return False

    @staticmethod
    def _plain_read(request) -> bool:
        """Is ``request`` a READ and nothing more: GET or HEAD, no body, no ``Upgrade`` (a
        WebSocket or h2c would turn one read into a channel)? What a path grant and a vouched URL
        let through, and nothing else."""
        if request.method not in _PATH_METHODS:
            return False
        headers = request.headers
        if "upgrade" in headers or "transfer-encoding" in headers:
            return False
        if headers.get("content-length", "0").strip() not in ("", "0"):
            return False
        return not request.raw_content  # judged with its body in (`request`, no `requestheaders`)

    def _path_granted(self, request, build: bool = False) -> bool:
        """Does a path grant let ``request`` through? Only a read (:meth:`_plain_read`), on the
        ports a bare grant covers (HTTPS :443, cleartext :80), at or under a granted prefix of its
        destination, judged on the raw path before the query — and a path :func:`_plain_path`
        can judge at all."""
        host = _destination(request)
        prefixes = self._path_prefixes(host, build)
        if not host or not prefixes:
            return False
        default = _HTTPS_PORT if request.scheme == "https" else _HTTP_PORT
        if request.port != default or not self._plain_read(request):
            return False
        path = _plain_path(request.path)
        return path is not None and any(_under(path, p) for p in prefixes)

    def _vouch_for(self, request) -> tuple[str, str, int] | None:
        """The follow grant that vouched for ``request`` — ``(rule key, the redirecting host,
        links so far)`` — or None. Only a read (:meth:`_plain_read`), over HTTPS on :443, of
        EXACTLY the URL the redirect named, query included, while the vouch is live and its rule
        still targets that host and path: nothing about the request is the box's choice but
        whether to send it."""
        host = _destination(request)
        if not host or request.scheme != "https" or request.port != _HTTPS_PORT:
            return None
        if not self._plain_read(request):
            return None
        hit = self._vouched.get((host, str(request.path)))
        if hit is None:
            return None
        key, via, hops, at, path = hit
        self._refresh_allow()
        if time.monotonic() - at > _VOUCH_SECONDS or not self._rule_reaches(key, host, path):
            return None
        return key, via, hops

    def _follow_rule(self, flow: http.HTTPFlow) -> tuple[tuple, int] | None:
        """The follow grant ``flow``'s redirect is judged under, with the links before it: the
        rule whose source prefix holds the request (none before it), else — for a request a
        follow grant vouched for — that rule again, one link further, up to :data:`_VOUCH_HOPS`.
        HTTPS on :443 only: a redirect read in the clear could be anyone's."""
        request = flow.request
        source = _destination(request)
        if not source or request.scheme != "https" or request.port != _HTTPS_PORT:
            return None
        self._refresh_allow()
        path = _plain_path(request.path)
        if path is not None:
            for rule in self._follows:
                if rule[1] == source and _under(path, rule[2]):
                    return rule, 0
        prior = flow.metadata.get("egress_proxy_vouched")
        if isinstance(prior, tuple) and prior[2] < _VOUCH_HOPS:
            for rule in self._follows:
                if rule[0] == prior[0]:
                    return rule, prior[2]
        return None

    def _vouch_redirect(self, flow: http.HTTPFlow) -> None:
        """Vouch for where a follow grant's source redirected: the ``Location`` an upstream sent
        (decrypted: the proxy read it from the real host, never from the box), when it is an
        ``https`` URL on :443 to a NAME one of the rule's targets holds, on a path
        :func:`_plain_path` can judge. The box may then read that URL, exactly, for
        :data:`_VOUCH_SECONDS` (:meth:`_vouch_for`) — the one URL the source chose. An address is
        never followed: a target names DNS hosts, and an address is a grant of its own."""
        response = flow.response
        if response is None or response.status_code not in _REDIRECT_STATUSES:
            return
        location = response.headers.get("location")
        if not location:
            return
        found = self._follow_rule(flow)
        if found is None:
            return
        (key, _source_host, _prefix, targets), hops = found
        from urllib.parse import urljoin, urlsplit

        try:
            target = urlsplit(urljoin(flow.request.url, location))
            port = target.port
        except ValueError:
            return
        host = _norm_host(target.hostname)
        if target.scheme != "https" or port not in (None, _HTTPS_PORT) or not host:
            return
        if target.username is not None or target.password is not None or _address(host):
            return
        path = _plain_path(target.path or "/")
        if path is None or not _follows_to(host, path, targets):
            return
        now = time.monotonic()
        stale = [k for k, v in self._vouched.items() if now - v[3] > _VOUCH_SECONDS]
        for stale_key in stale:
            del self._vouched[stale_key]
        while len(self._vouched) >= _VOUCH_MAX:
            del self._vouched[next(iter(self._vouched))]
        url = path + (f"?{target.query}" if target.query else "")
        via = _destination(flow.request) or ""
        self._vouched.pop((host, url), None)  # re-inserted last: the newest is evicted last
        self._vouched[(host, url)] = (key, via, hops + 1, now, path)
        ctx.log.info(f"egress_proxy: {via} redirected to {host} — followed (follow grant {key})")

    def _note_redirect(self, flow: http.HTTPFlow) -> None:
        """Remember where a redirect points when it leaves its host for one the box can't reach
        as a whole: the request that follows it — refused, most likely — then names the host that
        sent it there (``via``). Bounded and short-lived; it only explains, never allows."""
        response = flow.response
        if response is None or response.status_code not in _REDIRECT_STATUSES:
            return
        location = response.headers.get("location")
        source = _destination(flow.request)
        if not location or not source:
            return
        from urllib.parse import urljoin, urlsplit

        try:
            target = urlsplit(urljoin(flow.request.url, location))
        except ValueError:
            return
        host = _norm_host(target.hostname)
        if not host or host == source or self._allowed(host):
            return
        now = time.monotonic()
        stale = [k for k, (_, at) in self._redirects.items() if now - at > _REDIRECT_MEMORY_SECONDS]
        for key in stale:
            del self._redirects[key]
        while len(self._redirects) >= _REDIRECT_MEMORY_MAX:
            del self._redirects[next(iter(self._redirects))]
        self._redirects[(host, target.path or "/")] = (source, now)

    def _redirected_from(self, host: str | None, path: object) -> str | None:
        """The host whose redirect lately pointed at ``host`` + ``path`` (`_note_redirect`)."""
        if not host or not isinstance(path, str):
            return None
        hit = self._redirects.get((host, path.split("?", 1)[0]))
        if hit is None or time.monotonic() - hit[1] > _REDIRECT_MEMORY_SECONDS:
            return None
        return hit[0]

    # ── network log (read by the TUI's Network tab) ────────────────────────────
    def _rotate(self) -> None:
        """Rotate the live log to a dated backup (<stem>.<UTC-stamp><suffix>) and prune to the
        newest _LOG_BACKUPS — readable, timestamped history that stays bounded, vs a single
        overwritten .1. The naming matches foldyard's config.rotated_logs glob."""
        log = self.log_path
        assert log is not None
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        log.replace(log.with_name(f"{log.stem}.{stamp}{log.suffix}"))
        backups = sorted(log.parent.glob(f"{log.stem}.*{log.suffix}"))
        for old in backups[:-_LOG_BACKUPS] if _LOG_BACKUPS > 0 else backups:
            try:
                old.unlink()
            except OSError:
                pass

    def _write_entry(self, entry: dict, client_id: str | None = None) -> None:
        """Append one JSONL row to the egress log, rotating first if it's grown past the cap —
        with whose connection it was (:meth:`_with_origin`). Logging must NEVER break the proxy —
        swallow write errors with a warning."""
        if self.log_path is None:
            return
        entry = self._with_origin(entry, client_id)
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if self.log_path.exists() and self.log_path.stat().st_size > _LOG_MAX_BYTES:
                self._rotate()
            with self.log_path.open("a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError as e:
            ctx.log.warn(f"egress_proxy: network log write failed: {e}")

    def _log_flow(self, flow: http.HTTPFlow) -> None:
        if flow.response is None:
            return
        entry = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "method": flow.request.method,
            "host": _destination(flow.request),
            "path": self._logged_path(flow)[:200],
            "status": flow.response.status_code,
            # What THIS request carried — not "its host has an injector": a path outside the
            # rule's prefix leaves with the box's own dummy (a failed mint doesn't leave at all).
            "injected": bool(flow.metadata.get("egress_proxy_injected")),
            "replayed": bool(flow.metadata.get("egress_proxy_retried")),
        }  # fmt: skip
        if flow.metadata.get("egress_proxy_mint_failed"):
            entry["mint_failed"] = True  # the proxy's own 502: nothing (more) went upstream
        if flow.metadata.get("egress_proxy_overlap"):
            entry["overlap"] = True  # the proxy's own 502 too: nothing went upstream
        if flow.metadata.get("egress_proxy_unnamed"):
            entry["unnamed"] = True  # the proxy's own 502 too: the request named no credential
        if flow.metadata.get("egress_proxy_misdirected"):
            entry["misdirected"] = True  # the proxy's own 502 too: it named one that isn't here
        if self._build_flow(flow):
            entry["build"] = True  # a host-started build's request, decrypted (a path grant)
        # A follow grant let it in: the host whose redirect named it.
        followed = flow.metadata.get("egress_proxy_followed")
        if followed:
            entry["followed"] = followed
        ua = _user_agent(flow.request)
        if ua:
            entry["ua"] = ua
        # Error responses carry the reason in their body — capture a short snippet so "injected=True
        # but 401, why?" is answerable at a glance instead of by re-running the failing client.
        if flow.response.status_code >= 400:
            snippet = _error_snippet(flow.response)
            if snippet:
                entry["error_body"] = snippet
        self._write_entry(entry, _client_id(flow))

    def _logged_path(self, flow: http.HTTPFlow) -> str:
        """The request path as logged: a query-param injector's credential redacted (its rule
        wrote the minted value into the URL — the header case never reaches the path)."""
        path = flow.request.path
        rule = self._rule_for(flow)
        for name in {flow.metadata.get("egress_proxy_redact"), rule.query_param if rule else None}:
            if name:
                path = _redact_param(path, name)
        return path

    def _log_passthrough(
        self, host: str | None, *, build: bool = False, client_id: str | None = None
    ) -> None:
        """An SNI-level row for a blind-tunnelled (not decrypted) HTTPS connection: host + time
        only — TLS hides method/path/status. The Network Log panel renders `passthrough` rows as
        a `tls tunnel` marker; ``build`` says it was tunnelled because an image build asked, not
        because the host is on the passthrough list. No host (no SNI) → nothing to log."""
        if not host:
            return
        entry = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "method": "",
            "host": host,
            "path": "",
            "status": 0,
            "injected": False,
            "replayed": False,
            "passthrough": True,
        }  # fmt: skip
        if build:
            entry["build"] = True
        self._write_entry(entry, client_id)

    def _log_blocked(
        self,
        host: str | None,
        request=None,
        *,
        mismatch: bool = False,
        push: bool = False,
        build: bool = False,
        client_id: str | None = None,
    ) -> None:
        """A row for a request the proxy REFUSED (:meth:`_blocked_entry`). No host → nothing."""
        entry = self._blocked_entry(host, request, mismatch=mismatch, push=push, build=build)
        if entry is not None:
            self._write_entry(entry, client_id)

    def _blocked_entry(
        self,
        host: str | None,
        request=None,
        *,
        mismatch: bool = False,
        push: bool = False,
        build: bool = False,
    ):
        """The row for a refused request — no upstream is ever contacted, so there's no real
        status (we synthesise a 403). The Network Log panel keys off ``blocked`` to paint it red
        and offer an 'allow' action. With the refused ``request``, the row carries what was asked
        — its method, and its path unless it was a ``CONNECT`` (the row a refused HTTPS host gets
        only when no request inside its tunnel was seen: see ``http_connect``) — its User-Agent
        and, when it carried a live build secret (or came inside a connection whose CONNECT did:
        ``build``), ``build``: what `fy box build`/`fy up` read back to offer the host (never the
        bare marker, or the box could put its own hosts in that offer). ``mismatch``: refused for
        naming another host in its Host header, not by the allowlist — granting the host is not
        the fix. ``push``: refused for being a git push
        (:func:`_is_git_push`) — nor is it then. ``build_only``: anyone but a build refused a host
        granted to builds alone (:meth:`_build_only`), so the row says why the grant didn't count.
        No host → None."""
        if not host:
            return None
        entry = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "method": "",
            "host": host,
            "path": "",
            "status": 403,
            "injected": False,
            "replayed": False,
            "blocked": True,
        }  # fmt: skip
        if mismatch:
            entry["mismatch"] = True
        if push:
            entry["push"] = True
        if build:
            entry["build"] = True
        if request is not None:
            entry["method"] = str(request.method)
            if request.method != "CONNECT":
                entry["path"] = str(request.path)[:200]
            ua = _user_agent(request)
            if ua:
                entry["ua"] = ua
            if self._trusted_build(request):
                entry["build"] = True
            if request.method != "CONNECT":
                if self._path_prefixes(host, build):
                    entry["outside"] = True  # the host is granted for some paths, not this one
                via = self._redirected_from(_destination(request), request.path)
                if via:
                    entry["via"] = via  # a redirect from that granted host sent it here
        if not (mismatch or push or entry.get("build")) and self._build_only(host):
            entry["build_only"] = True
        return entry

    def _build_only(self, key: str) -> bool:
        """Is ``key`` (a host, or ``host:port``) granted to a host-started build — as a whole or
        for some paths? Asked of a refusal that wasn't the build's: such a grant never widens
        the box's wall (``build_allow``), but the operator sees it listed, so the row says so."""
        self._refresh_allow()
        return _host_matches(key, self._build_patterns) or key in self._build_path_grants

    def _refusal_body(self, request, build: bool = False) -> bytes:
        """The 403 a refused request gets: the generic one, or — when the host is granted (to
        this client) for some paths, granted to builds alone (and this isn't one), or a granted
        host's redirect sent the request here — one that names that, and the grant that would let
        it through."""
        host = _destination(request)
        prefixes = self._path_prefixes(host, build)
        if host and prefixes:
            return _outside_body(host, prefixes)
        default = _HTTPS_PORT if request.scheme == "https" else _HTTP_PORT
        key = host if request.port == default else f"{host}:{request.port}"
        if host and not build and self._build_only(key):
            return _build_only_body(key, str(request.path), str(request.method))
        via = self._redirected_from(host, request.path)
        if host and via:
            return _redirect_body(key, str(request.path), str(request.method), via)
        return _REFUSED_BODY

    def _settle_answered(self, client_id: str | None) -> None:
        """Write the refusal row an answered connection still owes (see ``_answered``), once."""
        if client_id is None:
            return
        entry = self._answered.get(client_id)
        if entry is not None:
            self._answered[client_id] = None
            self._write_entry(entry, client_id)

    def _log_held(self, flow: http.HTTPFlow, axis: str) -> None:
        """A row for a dummy the proxy answered itself (``held``: the axis at rest) —
        nothing went upstream. Not ``blocked``: granting the host is not the fix, the mode is."""
        entry = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "method": flow.request.method,
            "host": _destination(flow.request),
            "path": flow.request.path[:200],
            "status": 401,
            "injected": False,
            "replayed": False,
            "held": axis,
        }  # fmt: skip
        ua = _user_agent(flow.request)
        if ua:
            entry["ua"] = ua
        self._write_entry(entry, _client_id(flow))

    def _log_would_block(self, key: str | None, request, client_id: str | None = None) -> None:
        """While the wall only OBSERVES (``fy allow enforce off``, or a learn window): a row for a
        host enforcement WOULD have refused — the same policy check as the wall, so the set
        ``fy allow learn`` offers is exactly what enforcing would need, ports included. Nothing
        is refused. Rate-limited per host (:data:`_WOULD_BLOCK_EVERY`). No host → nothing."""
        if not key:
            return
        now = time.monotonic()
        last = self._would_block_seen.get(key)
        if last is not None and now - last < _WOULD_BLOCK_EVERY:
            return
        if len(self._would_block_seen) >= _WOULD_BLOCK_MAX:
            self._would_block_seen = {
                k: t for k, t in self._would_block_seen.items() if now - t < _WOULD_BLOCK_EVERY
            }
            if len(self._would_block_seen) >= _WOULD_BLOCK_MAX:
                self._would_block_seen = {}  # all recent: forgetting costs only extra rows
        self._would_block_seen[key] = now
        entry = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "method": "",
            "host": key,
            "path": "",
            "status": 0,
            "injected": False,
            "replayed": False,
            "would_block": True,
        }  # fmt: skip
        ua = _user_agent(request)
        if ua:
            entry["ua"] = ua
        self._write_entry(entry, client_id)

    # ── mitmproxy hooks ──────────────────────────────────────────────────────────
    def running(self) -> None:
        """Pre-mint every rule's token at proxy start, so the first request to each host finds it
        cached instead of waiting for a slow first mint (e.g. ``uv run --script`` resolving a
        minter's PEP 723 env on a cold cache). The request path no longer mints on the event
        loop (:meth:`_Rule.atoken`), so this saves that one request's wait, not all egress.
        Fire-and-forget daemon threads: a warm failure just logs (at WARN — ``warm=True``; an
        ERROR here makes mitmproxy exit, see ``token``). Handles kept on ``self`` so tests can
        join."""
        self._running = True
        if _STREAMED_ANSWER_MISSING:
            ctx.log.warn(
                f"egress_proxy: {_STREAMED_ANSWER_MISSING}, so a request the proxy answers whose "
                "body mitmproxy streams (past stream_large_bodies) is reset rather than answered"
            )
        self._warm(list(self.rules))
        if self.live_path is not None:
            try:
                self._watcher = asyncio.get_running_loop().create_task(self._watch())
            except RuntimeError:
                pass  # no event loop (the unit tests): the hooks still refresh per request

    def http_connect(self, flow: http.HTTPFlow) -> None:
        """The egress wall for proxied HTTPS. The box reaches every HTTPS host through an explicit
        CONNECT to this proxy, and this hook fires on that CONNECT BEFORE any tunnel/TLS. The
        decrypt-vs-passthrough choice is ``tls_clienthello``'s job for hosts we DO allow.

        A refused host on :443 is not refused HERE: the proxy answers the CONNECT itself (a 200,
        which also skips mitmproxy's eager upstream dial — no packet reaches the host), decrypts
        the tunnel, and refuses each request inside with the 403 — so its row names the method,
        path and User-Agent rather than only ``CONNECT host``. Nothing can leave that tunnel:
        ``_on_request`` refuses every request, and ``server_connect`` refuses any dial to an
        ungranted host whichever layer attempts it. Two layers DO attempt one: the ClientHello
        (mitmproxy's eager strategy handshakes the upstream before the client, and its TlsConfig
        sets that after this addon's ``tls_clienthello`` runs, so no script can turn it off) and
        a client that speaks raw TCP past the 200. The refused dial never opens a socket, and
        mitmproxy then completes the client's handshake with our certificate anyway. A client
        that doesn't trust our CA fails that handshake and gets the CONNECT row.
        Refused at CONNECT still, with the readable 403: another port (no request to read in a
        non-TLS tunnel). A build (a live secret in Proxy-Authorization) is answered and decrypted
        like the box: the walled VM's build steps trust our CA, so its refused request's row names
        the path — what the build gate offers a path grant from. A build client that doesn't trust
        the CA (Java, GnuTLS, the gVisor posture's runtime) fails the handshake and gets the
        CONNECT's row, attributed to the build as before.

        The PORT is fenced too: a host grant means ``host:443``. CONNECT is a raw TCP tunnel — a
        client that speaks something other than TLS through it is relayed as-is — so a bare host
        grant used to let ``github.com:22`` out, and with an SSH agent forwarded into the box by an
        editor attach that is a push path (seen live, 2026-09-17). Another port needs its own
        grant, ``host:port`` (``fy allow add github.com:22``), so the blocked row carries the port
        and the TUI's allow action offers exactly that."""
        self.refresh()
        self._bind_origin(flow)
        client_id = _client_id(flow)
        host = _destination(flow.request)
        port = flow.request.port
        if _claim_mismatch(flow.request):
            flow.response = http.Response.make(403, _MISMATCH_BODY)
            key = host if port == _HTTPS_PORT else f"{host}:{port}"
            self._log_blocked(key, flow.request, mismatch=True, client_id=client_id)
            return
        build = self._trusted_build(flow.request)
        if self._connect_ok(host, port, build) or (
            build and self._build_granted(host, port, _HTTPS_PORT)
        ):
            self._note_build(flow)
            if not self._dial_ok(host, port, build):
                # held/overlaps: answered in the proxy, never sent. A host granted only for paths:
                # answered too, so nothing is dialled until a ClientHello asks (`_path_dials`).
                self._answer_connect(flow, None)
            return
        key = host if port == _HTTPS_PORT else f"{host}:{port}"
        if not self.default_deny:
            # Observing: let it through, but record that enforcing would refuse it — the CONNECT
            # carries the client's User-Agent even for a host that is then tunnelled blind.
            self._log_would_block(key, flow.request, client_id)
            self._note_build(flow)
            return
        if host and port == _HTTPS_PORT:
            client = getattr(flow, "client_conn", None)
            if build and client is not None:
                # The build's: its requests inside are attributed to it and judged on its grants.
                # Not `_note_build` — nothing the wall let through, so nothing for `_sweep`.
                self._build_clients.add(client.id)
            self._answer_connect(flow, self._blocked_entry(key, flow.request))
            return
        # Off :443 nothing inside is decrypted, so this is the box's only answer: say so here too.
        build_only = not build and self._build_only(key)
        body = _build_only_body(key, "", "CONNECT") if build_only else _REFUSED_BODY
        flow.response = http.Response.make(403, body)
        self._log_blocked(key, flow.request, client_id=client_id)

    def _answer_connect(self, flow: http.HTTPFlow, owed: dict | None) -> None:
        """Establish the tunnel in the proxy, without an upstream: mitmproxy dials eagerly only
        when the CONNECT has no response yet. The 200 is mitmproxy's own (no headers — a
        Content-Length on a CONNECT 200 breaks some clients); ``owed`` is the row the connection
        logs if no request inside it is refused (see ``_answered``)."""
        response = http.Response.make(200, b"")
        response.headers.pop("content-length", None)
        flow.response = response
        client = getattr(flow, "client_conn", None)
        if client is not None:
            self._answered[client.id] = owed

    def _dial_ok(
        self, host: str | None, port: int, build: bool, client_id: str | None = None
    ) -> bool:
        """May the proxy open a connection to ``host:port``? Every grant that lets a request or a
        tunnel through, whichever hook judged it — the union of the CONNECT policy, the
        cleartext one (a bare grant on :80), and, for a build, its build-scoped grants — so this
        never refuses what the hooks allow, and never allows a host nothing grants. With the
        wall observing, anything — by name; where it LEADS is judged apart, in every mode (a
        local address: ``server_connect``).

        A host granted only for paths is dialled for ``client_id`` alone, once that connection
        has earned it (:attr:`_path_dials`): its ClientHello was seen, so every request in it is
        decrypted and judged, or a cleartext request in it passed :meth:`_path_granted`. A raw
        TCP tunnel to it never has, and is refused here."""
        if not self.default_deny:
            return True
        if self._allowed_connect(host, port) or (port == _HTTP_PORT and self._granted(host)):
            return True
        if (
            port in (_HTTPS_PORT, _HTTP_PORT)
            and host is not None
            and client_id is not None
            and (client_id, host) in self._path_dials
            and self._path_only(host, build)
        ):
            return True
        return build and (
            self._build_granted(host, port, _HTTPS_PORT)
            or self._build_granted(host, port, _HTTP_PORT)
        )

    def server_connect(self, data) -> None:
        """The wall at the one place every upstream connection is opened: a dial to a host no
        grant covers is cancelled (mitmproxy's documented ``server.error``) before any socket,
        whichever layer asked for it. Inside a tunnel the proxy answered (``http_connect``) a dial
        is expected — the ClientHello asks for one — and refused quietly: the connection's row is
        the refused request's, or its CONNECT's when it ends without one. Anywhere else a hook
        should have refused first, so the dial is logged as a refusal of its own.

        A dial the grants allow is then judged by where it LEADS, observing or enforcing alike: a
        local address (:func:`_is_local` — your computer, its network) only on a grant naming that
        address (:meth:`_local_granted`). An address is judged here; a name where it resolves, by
        the guard this installs (:meth:`_guard_resolver`) — the answer mitmproxy then connects to,
        so a name that resolves somewhere public for a check and to loopback for the dial can't
        slip between the two."""
        self.refresh()
        address = getattr(data.server, "address", None)
        if not address:
            return
        host, port = _norm_host(str(address[0])), int(address[1])
        client_id = getattr(getattr(data, "client", None), "id", None)
        build = client_id in self._build_clients or client_id in self._build_requesters
        if self._dial_ok(host, port, build, client_id):
            ip = _address(host)
            if ip is None:
                if not self._guard_resolver():
                    data.server.error = (
                        f"{_LOCAL_REFUSED} can't be told apart from a public one here: this "
                        "proxy can't vet name resolution, so it dials no name"
                    )
            elif _is_local(ip) and not self._local_granted(ip, port, build):
                data.server.error = self._refuse_local(host, ip, port, client_id)
            return
        data.server.error = _DIAL_REFUSED
        if client_id in self._answered:
            return
        key = host if port == _HTTPS_PORT else f"{host}:{port}"
        self._log_blocked(key, client_id=client_id)
        ctx.log.info(f"egress_proxy: refused a connection to {key} (not granted)")

    def _local_granted(
        self,
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
        port: int,
        build: bool,
        *,
        by_name: bool = False,
    ) -> bool:
        """Is there a grant for exactly this local address? Only one that NAMES it — never a
        wildcard, never the name it was reached by, never an injector's exemption: the operator
        wrote ``fy allow add 127.0.0.1:8123`` meaning that service and nothing else. The port rule
        is every grant's — a bare address covers :443 and cleartext :80, ``address:port`` that
        port — and a build-scoped grant counts for a build. An IPv6 address can't be granted (a
        grant can't spell one), so it is always refused. A path grant on the address counts only
        for a dial to the address itself (``by_name`` false), whose requests are each judged against
        it — never for a name resolving there, granted as a whole host."""
        self._refresh_allow()
        bare = str(ip)
        keys = {bare if port == _HTTPS_PORT else f"{bare}:{port}"}
        if port == _HTTP_PORT:
            keys.add(bare)
        patterns = self._allow_patterns + (self._build_patterns if build else [])
        if any(key in patterns for key in keys):
            return True
        # A path grant naming this address names it too (typed, like any local grant): the dial
        # it allows is still only a connection that earned it (`_dial_ok`). Not a name's answer:
        # that name's own grant would carry every request to the address, not one read.
        paths = bare in self._path_grants or (build and bare in self._build_path_grants)
        return not by_name and port in (_HTTPS_PORT, _HTTP_PORT) and paths

    def _refuse_local(
        self,
        name: str | None,
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
        port: int,
        client_id: str | None,
    ) -> str:
        """Log the refusal of a dial to a local address and return the error the box is shown.
        The row's host is the grant that would allow it (what was REACHED, not the name asked
        for), marked ``local`` so no one-click or batch path offers it (allowlist.local_key):
        that grant is typed on purpose or not at all."""
        key = str(ip) if port == _HTTPS_PORT else f"{ip}:{port}"
        entry = self._blocked_entry(key)
        assert entry is not None  # key is never empty
        entry["local"] = True
        if name and name != str(ip):
            entry["name"] = name
        self._write_entry(entry, client_id)
        target = f"{name} ({ip})" if name and name != str(ip) else str(ip)
        how = (
            "only an IPv4 address can be granted"
            if ip.version == 6
            else f"to let the box reach exactly it, on your computer: `fy allow add {key}`"
        )
        ctx.log.info(f"egress_proxy: refused a connection to {target}:{port} (a local address)")
        return f"{_LOCAL_REFUSED} — {target} is on your computer or its network; {how}"

    def _guard_resolver(self) -> bool:
        """Make the running event loop vet every name it resolves (:meth:`_vet`) — what mitmproxy
        dials an upstream NAME through (``asyncio.open_connection`` → ``loop.getaddrinfo``; an
        address skips it, which is why ``server_connect`` judges those itself). Vetting the very
        answer it connects to is what makes the check hold: a name resolving to a public address
        for a lookup of ours and to loopback for mitmproxy's (DNS rebinding: TTL 0 and a second
        answer — there are public services that hand out exactly that) never reaches the second.
        Installed at the first dial, and again at any dial that finds it no longer the loop's
        resolver (it is ours to keep in place, not to assume). Its cost: anything else this process
        resolves on the loop is vetted too, so the proxy listens on an ADDRESS (``--listen-host
        127.0.0.1``, which never resolves). False where the loop won't take it (none here does):
        the caller then dials no name at all rather than one it can't judge."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return True  # no event loop (the unit tests drive the hooks directly): nothing dials
        resolve = loop.getaddrinfo
        if resolve is self._guard:
            return True

        async def getaddrinfo(host, port, *args, **kwargs):
            return self._vet(host, port, await resolve(host, port, *args, **kwargs))

        try:
            # An instance attribute shadows the method base_events calls as self.getaddrinfo.
            setattr(loop, "getaddrinfo", getaddrinfo)  # noqa: B010 — assigning a method is a type error
        except (AttributeError, TypeError) as e:
            ctx.log.warn(f"egress_proxy: can't vet name resolution on this event loop ({e!r})")
            return False
        self._guard = getaddrinfo
        return True

    def _vet(self, host: object, port: object, infos: list) -> list:
        """A resolution without the local addresses the grants don't name — what the dial may then
        try, since it tries only what this returns — or, when that leaves nothing, the OSError
        mitmproxy reports as the dial's error. So a name with a public and a local answer reaches
        only the public one, and ``localhost`` on a granted ``127.0.0.1`` skips its ``::1``.
        Runtime grants only — a lookup can't tell whose it is — so a build reaches a local
        service by its address."""
        number = int(port) if str(port).isdigit() else 0
        kept, refused = [], None
        for info in infos:
            ip = _address(info[4][0])
            if (
                ip is not None
                and _is_local(ip)
                and not self._local_granted(ip, number, False, by_name=True)
            ):
                # Name a v4 answer when there is one: only that can be granted (`localhost`'s ::1
                # often comes first).
                if refused is None or (refused.version == 6 and ip.version == 4):
                    refused = ip
            else:
                kept.append(info)
        if not kept and refused is not None:
            raise OSError(self._refuse_local(_norm_host(str(host)), refused, number, None))
        return kept

    def _trusted_build(self, request) -> bool:
        """Did this request present a LIVE build secret (not just the public marker)?"""
        creds = _basic_credentials(request.headers.get("Proxy-Authorization"))
        if creds is None or creds[0] != _BUILD_TUNNEL_USER or self.tokens_path is None:
            return False
        stamp = _file_stamp(self.tokens_path)
        if stamp != self._tokens_stamp:
            self._tokens_stamp = stamp
            tokens: dict[str, float] = {}
            try:
                doc = json.loads(self.tokens_path.read_text())
                for digest, expires in (doc.get("tokens") or {}).items():
                    tokens[str(digest)] = datetime.fromisoformat(expires).timestamp()
            except (OSError, ValueError, TypeError, AttributeError):
                tokens = {}  # unreadable ⇒ no build is trusted (fail toward MORE blocking)
            self._tokens = tokens
        import hashlib

        expires = self._tokens.get(hashlib.sha256(creds[1].encode()).hexdigest())
        return expires is not None and expires > time.time()

    def _build_flow(self, flow: http.HTTPFlow) -> bool:
        """Is ``flow`` a host-started build's request? Its own Proxy-Authorization (a cleartext
        request, or a CONNECT) presents a live secret, or it came inside a connection whose
        CONNECT did — a decrypted request carries no proxy header of its own."""
        client = getattr(flow, "client_conn", None)
        if client is not None and client.id in self._build_clients:
            return True
        return self._trusted_build(flow.request)

    def _build_granted(self, host: str | None, port: int, default_port: int) -> bool:
        """The build-scoped grants, with the same port rule as the runtime ones."""
        if not host:
            return False
        self._refresh_allow()
        key = host if port == default_port else f"{host}:{port}"
        return _host_matches(key, self._build_patterns)

    def _note_build(self, flow: http.HTTPFlow) -> None:
        """Remember a CONNECT that got through (granted, or let through while observing): for
        ``_sweep``, and — when it carried a live build secret — so ``tls_clienthello`` tunnels it.
        The bare marker is an ordinary box connection: decrypted unless on ``passthrough``."""
        client = getattr(flow, "client_conn", None)
        if client is None:
            return
        build = self._trusted_build(flow.request)
        if build:
            self._build_clients.add(client.id)
        self._conns[client.id] = {
            "host": _destination(flow.request),
            "port": flow.request.port,
            "blind": None,  # the tunnelled SNI target once tls_clienthello tunnels it
            "build": build,  # tunnelled, and may use build-scoped grants
        }

    def server_connected(self, data) -> None:
        """Remember a connection that landed on a local address (see ``_local_dials``)."""
        client_id = getattr(getattr(data, "client", None), "id", None)
        server = getattr(data, "server", None)
        peer, address = getattr(server, "peername", None), getattr(server, "address", None)
        if client_id is None or not peer or not address:
            return
        ip = _address(str(peer[0]))
        if ip is None or not _is_local(ip):
            return
        by_name = _address(str(address[0])) is None
        dials = self._local_dials.setdefault(client_id, {})
        dials[_upstream_key(server)] = (str(ip), int(peer[1]), by_name)
        # Judged again as it lands: a revoke between the dial's check and here swept before this
        # was recorded, and nothing sweeps again until the next policy change.
        build = client_id in self._build_clients or client_id in self._build_requesters
        raw = client_id in self._raw_clients
        if not self._local_granted(ip, int(peer[1]), build, by_name=by_name or raw):
            port = int(peer[1])
            key = str(ip) if port == _HTTPS_PORT else f"{ip}:{port}"
            self._close(client_id, key, "its local address isn't granted now")

    def server_disconnected(self, data) -> None:
        client_id = getattr(getattr(data, "client", None), "id", None)
        server = getattr(data, "server", None)
        dials = self._local_dials.get(client_id) if client_id is not None else None
        if dials is None or server is None:
            return
        dials.pop(_upstream_key(server), None)
        if not dials:
            self._local_dials.pop(client_id, None)

    def client_disconnected(self, client) -> None:
        self._local_dials.pop(client.id, None)
        self._raw_clients.discard(client.id)
        self._settle_answered(client.id)  # its CONNECT row, if nothing inside was refused
        self._answered.pop(client.id, None)
        self._build_clients.discard(client.id)
        self._build_requesters.discard(client.id)
        self._conns.pop(client.id, None)
        self._origins.pop(client.id, None)
        self._path_dials = {pair for pair in self._path_dials if pair[0] != client.id}
        self._vouch_conns = {k: v for k, v in self._vouch_conns.items() if k[0] != client.id}

    def _tunnel(self, target: str | None, build: bool) -> bool:
        """Would a TLS connection to ``target`` be blind-tunnelled now? (``tls_clienthello``.)"""
        if target in self.inject_hosts | self.held_hosts | self.overlap_hosts:
            return False
        if self._path_only(target, build):
            return False  # its paths are judged request by request: never blind, a build's too
        return build or self.capture_mode != "full" or _host_matches(target, self.passthrough_hosts)

    def _sweep(self) -> None:
        """Close each open connection the current policy would not have allowed (see `refresh`)."""
        for client_id, conn in list(self._conns.items()):
            host, port, blind = conn["host"], conn["port"], conn["blind"]
            refused = self.default_deny and not (
                self._connect_ok(host, port, conn["build"])
                or (conn["build"] and self._build_granted(host, port, _HTTPS_PORT))
            )
            # A raw tunnel can't be judged request by request: a host left granted only for
            # paths is no grant for it (`tcp_message` would refuse its next bytes anyway).
            if client_id in self._raw_clients and self._path_only(host, conn["build"]):
                refused = self.default_deny
            decrypt_now = blind is not None and not self._tunnel(blind, conn["build"])
            if not (refused or decrypt_now):
                continue
            key = host if port == _HTTPS_PORT else f"{host}:{port}"
            why = "the allowlist refuses it now" if refused else "it is decrypted now"
            self._close(client_id, key, why)
        # Each connection a vouched read went out on, judged by the rules whose reads it carried
        # — never by what else reaches its host (another rule's vouch, a path grant): one of them
        # gone, or no longer targeting the host, ends it, and the client reconnects to be judged
        # afresh. Its CONNECT may never have been let through (answered before the vouch, so not
        # in `_conns`): this is then the only thing that ties it to a rule.
        for (client_id, host), keys in list(self._vouch_conns.items()):
            if not self.default_deny or (client_id, host) not in self._vouch_conns:
                continue  # observing, or closed above (`_close` drops its entries)
            if all(self._rule_reaches(key, host) for key in keys):
                continue
            build = client_id in self._build_clients or client_id in self._build_requesters
            whole = build and self._build_granted(host, _HTTPS_PORT, _HTTPS_PORT)
            if self._allowed(host) or whole:
                continue  # granted as a whole: the wall would let its CONNECT through now
            self._close(client_id, host, "its follow grant no longer reaches it")
        for client_id, dials in list(self._local_dials.items()):
            if client_id not in self._local_dials:  # closed by the loop above
                continue
            build = client_id in self._build_clients or client_id in self._build_requesters
            raw = client_id in self._raw_clients
            for address, port, by_name in list(dials.values()):
                ip = ipaddress.ip_address(address)
                # `by_name` drops the path grants, which a raw tunnel can't use either.
                if not self._local_granted(ip, port, build, by_name=by_name or raw):
                    key = address if port == _HTTPS_PORT else f"{address}:{port}"
                    self._close(client_id, key, "its local address isn't granted now")
                    break

    def _close(self, client_id: str, key: str, why: str) -> None:
        """Close one client connection (and so its upstream). mitmproxy has no public API for a
        connection without a flow — a blind tunnel is exactly that — so this reaches its
        ``proxyserver`` addon's connection table, pinned by the real-mitmdump e2e."""
        self._conns.pop(client_id, None)
        self._local_dials.pop(client_id, None)
        self._raw_clients.discard(client_id)
        self._build_clients.discard(client_id)
        self._vouch_conns = {k: v for k, v in self._vouch_conns.items() if k[0] != client_id}
        try:
            handler = ctx.master.addons.get("proxyserver").connections[client_id]
            handler.close_connection(handler.client)
        except Exception as e:
            ctx.log.warn(f"egress_proxy: couldn't close the connection to {key} ({why}): {e!r}")
            return
        ctx.log.info(f"egress_proxy: closed the connection to {key} — {why}")

    def _connect_ok(self, host: str | None, port: int, build: bool = False) -> bool:
        """The CONNECT policy plus the ``held`` and ``overlaps`` hosts on :443 — let through so
        the proxy can decrypt and answer there — and the hosts granted (to this client: a
        ``build``'s path grants count for it) only for paths, whose requests are judged one by
        one; every request inside still meets ``_on_request``'s wall."""
        answered = self.held_hosts | self.overlap_hosts
        if port == _HTTPS_PORT and (host in answered or self._path_only(host, build)):
            return True
        return self._allowed_connect(host, port)

    def _allowed_connect(self, host: str | None, port: int) -> bool:
        """The CONNECT policy: the host granted (:meth:`_allowed`) on :443, else ``host:port``
        granted explicitly."""
        return self._allowed(host) if port == _HTTPS_PORT else self._granted_port(host, port)

    def _allowed_plain(self, host: str | None, port: int, scheme: str) -> bool:
        """The policy for a request the proxy sees in the clear — cleartext HTTP, or HTTPS it
        decrypted — by SCHEME: a bare grant covers HTTPS on :443 (as CONNECT does, injector
        exempt) and cleartext on :80 (apt, redirects; no exemption — a minted credential never
        leaves in the clear); anything else, ``http://host:443/`` included, needs ``host:port``."""
        if scheme == "https" and port == _HTTPS_PORT:
            return self._allowed(host)
        if scheme != "https" and port == _HTTP_PORT:
            return self._granted(host)
        return self._granted_port(host, port)

    def _granted(self, host: str | None) -> bool:
        """The host matches a grant (no injector exemption)."""
        self._refresh_allow()
        return _host_matches(host, self._allow_patterns)

    def _granted_port(self, host: str | None, port: int) -> bool:
        if not host:
            return False
        self._refresh_allow()
        return _host_matches(f"{host}:{port}", self._allow_patterns)

    def tls_clienthello(self, data: tls.ClientHelloData) -> None:
        """Decide, before the TLS handshake, whether to MITM-decrypt this connection or blind-
        tunnel it (passthrough). Fires only for TLS (plain HTTP never reaches here, so it's always
        decrypted+logged).

          - The injector host is ALWAYS decrypted — we must read + rewrite its Authorization
            header — regardless of CAPTURE_MODE.
          - CAPTURE_MODE=passthrough → ``ignore_connection`` (mitmproxy relays the raw bytes; the
            box completes TLS end-to-end against the REAL upstream cert) and log an SNI row.
          - CAPTURE_MODE=full → fall through → mitmproxy terminates TLS and the request/response
            hooks log the decrypted request.
        """
        self.refresh()
        client = getattr(getattr(data, "context", None), "client", None)
        if client is not None:
            # A host granted only for paths: a ClientHello means TLS the proxy terminates (its
            # CONNECT was answered, so the early return below decrypts), and every request inside
            # is judged — the dial that handshake asks for may now go out (`_dial_ok`).
            conn = self._conns.get(client.id)
            if (
                conn is not None
                and conn["port"] == _HTTPS_PORT
                and self._path_only(conn["host"], conn["build"])
            ):
                self._path_dials.add((client.id, conn["host"]))
        if client is not None and client.id in self._answered:
            # A tunnel the proxy answered itself (``http_connect``): decrypted, never blind — its
            # requests are what the wall answers.
            return
        # The target host: the SNI if the client sent one, else the CONNECT target address (a
        # client reaching a bare IP sends no SNI). We must identify the injector host either way,
        # so it's NEVER tunnelled — even when addressed by IP — or we couldn't rewrite its header.
        sni = _norm_host(data.client_hello.sni)
        try:
            addr = data.context.server.address
            dest = _norm_host(addr[0]) if addr else None
        except AttributeError:
            dest = None
        target = sni or dest
        # An injector host is always decrypted (to rewrite its header), whatever the mode — and a
        # held or overlap one (to answer there).
        always = self.inject_hosts | self.held_hosts | self.overlap_hosts
        if target in always or dest in always:
            return
        if sni and dest and sni != dest:
            return  # names a host it isn't reaching: decrypt, so the request hooks judge it
        conn = self._conns.get(client.id) if client is not None else None
        if client is not None and client.id in self._build_clients:
            data.ignore_connection = True  # a trusted build, on a host granted as a whole
            self._log_passthrough(target, build=True, client_id=client.id)
            if conn is not None:
                conn["blind"] = target
            return
        # Blind-tunnel (no decrypt, real certs end-to-end, SNI-only log) when either we're in
        # passthrough mode (tunnel everything) OR we're in full mode but the host is
        # trusted. Otherwise (full mode, untrusted host) fall through → mitmproxy decrypts + the
        # request/response hooks log the full request — the surprising egress worth scrutinising.
        if self.capture_mode != "full" or _host_matches(target, self.passthrough_hosts):
            data.ignore_connection = True
            self._log_passthrough(target, client_id=client.id if client is not None else None)
            if conn is not None:
                conn["blind"] = target

    def tcp_start(self, flow) -> None:
        """One row for a raw TCP tunnel: a CONNECT whose client spoke neither TLS nor HTTP (SSH,
        say), which no other hook sees, so a granted one left no trace at all. Raw bytes inside a
        tunnel the proxy decrypted are ``tcp_message``'s, not a tunnel of their own. Keyed by what
        the box asked for (``host:port``, the grant's spelling), marked ``local`` when it leads to
        your computer or its network."""
        client = getattr(flow, "client_conn", None)
        address = getattr(getattr(flow, "server_conn", None), "address", None)
        if client is None or getattr(client, "tls_established", False) or not address:
            return
        self._raw_clients.add(client.id)
        conn = self._conns.get(client.id) or {}
        host = conn.get("host") or _norm_host(str(address[0]))
        port = conn.get("port") or int(address[1])
        entry = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "method": "TCP",
            "host": host if port == _HTTPS_PORT else f"{host}:{port}",
            "path": "",
            "status": 0,
            "injected": False,
            "replayed": False,
            "tunnel": True,
        }  # fmt: skip
        ip = _address(str(address[0]))
        if client.id in self._local_dials or (ip is not None and _is_local(ip)):
            entry["local"] = True
        if conn.get("build"):
            entry["build"] = True
        self._write_entry(entry, client.id)

    def tcp_message(self, flow) -> None:
        """Raw bytes inside a decrypted tunnel to a host granted only for paths are never relayed.
        mitmproxy hands a decrypted connection whose first bytes don't look like HTTP (a leading
        CRLF is enough, and a server may still read a request after one) to its raw TCP layer,
        which relays without a request hook — so a path grant would otherwise be a tunnel to the
        whole host. The layer sends a message's content after this hook, so emptying it stops it;
        the connection is then closed and the refusal logged once. A host granted as a whole
        keeps its tunnel, as before."""
        server = getattr(flow, "server_conn", None)
        address = getattr(server, "address", None)
        host = _norm_host(str(address[0])) if address else None
        client_id = getattr(getattr(flow, "client_conn", None), "id", None)
        build = client_id is not None and client_id in self._build_clients
        ip = _address(host) if host else None
        # A local address is judged in every mode (its dial was), so its raw bytes are too.
        enforced = self.default_deny or (ip is not None and _is_local(ip))
        # A connection dialled only to be judged request by request stays so, whatever changed
        # since: a vouched URL lapsing must not turn its tunnel into a raw one.
        earned = (
            client_id is not None and host is not None and (client_id, host) in self._path_dials
        )
        if not enforced or not (self._path_only(host, build) or earned):
            return
        if flow.messages:
            flow.messages[-1].content = b""
        if flow.metadata.get("egress_proxy_raw_refused"):
            return
        flow.metadata["egress_proxy_raw_refused"] = True
        entry = self._blocked_entry(host, build=build)
        if entry is not None:
            entry["method"] = "TCP"
            entry["outside"] = True
            if ip is not None and _is_local(ip):
                entry["local"] = True
            self._write_entry(entry, client_id)
        if client_id is not None:
            self._close(client_id, str(host), "raw bytes to a host granted only for paths")

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        """Decide, once the upstream's headers are in, whether to relay the body as it arrives
        (:func:`_relays_as_it_arrives`). mitmproxy reads ``response.stream`` right after this hook;
        a response the proxy answered itself (a refusal, a held or failed mint) never reaches it."""
        self._mark_push_allowed(flow)
        self._vouch_redirect(flow)
        self._note_redirect(flow)
        if flow.response is not None and _relays_as_it_arrives(flow.response.status_code):
            flow.response.stream = True

    def _push_lifted(self, dest: str | None) -> bool:
        """Is a git push SENT to ``dest`` (a :func:`_destination`, never the Host header) let
        through? Only on a ``push_hosts`` entry, matched exactly as a rule's host. Host-wide: a
        rule's ``path_prefix`` isn't carried, so a FUTURE push-capable kind scoped to a path would
        lift the whole host — carry the prefix in the live file before adding one. (gh-cli has no
        prefix, and its host, ``api.github.com``, serves no receive-pack.)"""
        return any(_injects_on(dest, host) for host in self.push_hosts)

    @staticmethod
    def _mark_push_allowed(flow: http.HTTPFlow) -> None:
        """Say on the response that a push went past the refusal because a push-capable mode is on
        (``_PUSH_HEADER``). Upstream answers get it in ``responseheaders`` — before a streamed body
        relays the headers — and the proxy's own answers (the wall, a held dummy) in
        ``response``."""
        if flow.metadata.get("egress_proxy_push_allowed") and flow.response is not None:
            flow.response.headers[_PUSH_HEADER] = _PUSH_ALLOWED

    async def requestheaders(self, flow: http.HTTPFlow) -> None:
        """Where a request is judged and its credential written: the headers are in, the body
        isn't. With ``stream_large_bodies`` set, a body past the threshold goes upstream as it
        arrives and ``request`` fires only once it's gone — too late for a header. A long Claude
        conversation (>1 MiB) reached Anthropic with the box's dummy token that way (401 "OAuth
        access token is invalid", 2026-09-23). Refusing here also means a refused request never
        streams its body anywhere.

        Async so a mint can be awaited (:meth:`_Rule.atoken`) rather than run on the event loop.
        mitmproxy runs each hook as its own task and holds THIS flow until it completes — the
        streaming decision included, which it reads after the hook — so nothing about the flow
        changes, and every other connection keeps moving meanwhile."""
        await self._on_request(flow)
        if flow.response is not None and flow.request.stream and _STREAMED_ANSWER_MISSING:
            self._reset_answered_stream(flow)
            return
        if flow.metadata.get("egress_proxy_path_read") and flow.response is None:
            # A read has no body, but over HTTP/2 the headers can't promise that: a HEADERS frame
            # may leave its stream open for DATA with no content-length, and mitmproxy streams a
            # body past `stream_large_bodies` upstream before `request` could look at it. So the
            # read is streamed through a filter that keeps nothing, at any size; a bodyless one
            # (its stream ended with the headers) is never streamed at all. Only a read that is
            # leaving: mitmproxy refuses a stream on a request the proxy answered itself.
            flow.request.stream = self._no_body(flow, _destination(flow.request))

    async def request(self, flow: http.HTTPFlow) -> None:
        """Fires after ``requestheaders`` (after a buffered body, or after a streamed one has gone
        upstream). The work happened there; this only covers a caller that skips that hook —
        and a path-granted read's trailers, which arrive after its body (HTTP/2) and which
        mitmproxy sends upstream only after this hook: header fields the box chose once the head
        had been judged, so a read drops them as it drops its body."""
        await self._on_request(flow)
        if flow.metadata.get("egress_proxy_path_read") and flow.request.trailers:
            flow.request.trailers = None
            ctx.log.info(
                "egress_proxy: dropped the trailers of a read a path grant let through to "
                f"{_destination(flow.request)}"
            )

    async def _on_request(self, flow: http.HTTPFlow) -> None:
        self.refresh()
        self._bind_origin(flow)  # first, on every head: no stamp header may go upstream
        if flow.metadata.get("egress_proxy_judged"):
            return
        flow.metadata["egress_proxy_judged"] = True
        if _is_liveness(flow.request):
            flow.response = http.Response.make(204)
            flow.metadata["egress_proxy_liveness"] = True
            return
        self.refresh()
        host, port = _destination(flow.request), flow.request.port
        default = _HTTPS_PORT if flow.request.scheme == "https" else _HTTP_PORT
        if _claim_mismatch(flow.request):
            # Refused whether or not the wall enforces: never a legitimate forward-proxy request.
            flow.response = http.Response.make(403, _MISMATCH_BODY)
            flow.metadata["egress_proxy_blocked"] = True
            key = host if port == default else f"{host}:{port}"
            self._log_blocked(key, flow.request, mismatch=True, client_id=_client_id(flow))
            self._owe_nothing(flow)
            return
        # A git push, on any host and whatever credential it carries: refused unless it is sent
        # to a host a push-capable credential is injected on right now — the box's "never push"
        # posture shouldn't rest on no credential ever reaching it, and the emergency switch's
        # token reaches only its own host(s). Before everything below, the wall included: granting
        # the host is not the fix, and nothing leaves either way. In `requestheaders`, so a push
        # body never streams.
        if _is_git_push(flow.request.path):
            if not self._push_lifted(host):
                flow.response = http.Response.make(
                    403, _PUSH_REFUSED_BODY, {"content-type": "text/plain; charset=utf-8"}
                )
                flow.metadata["egress_proxy_blocked"] = True
                key = host if port == default else f"{host}:{port}"
                self._log_blocked(key, flow.request, push=True, client_id=_client_id(flow))
                self._owe_nothing(flow)
                return
            flow.metadata["egress_proxy_push_allowed"] = True
        # Two switches on, both claiming this host and path, so neither injects: answer with the
        # fix rather than send the dummy to draw a 401. Before the wall, like the held answer
        # below — nothing leaves — and before it too: the switches here are on, not at rest.
        overlap = self._overlap_for(flow) if self._rule_for(flow) is None else None
        if overlap is not None:
            flow.response = http.Response.make(
                502, _overlap_body(overlap["message"]), {"content-type": "application/json"}
            )
            flow.metadata["egress_proxy_overlap"] = True  # logged by `response`, as a mint failure
            return
        # A dummy with its switch at rest: answer with the fix before the wall, since the
        # host is not granted (it needn't be — nothing leaves). A matching rule would inject.
        held = self._held_for(flow) if self._rule_for(flow) is None else None
        if held is not None:
            flow.response = http.Response.make(
                401, held["body"].encode(), {"content-type": "application/json"}
            )
            flow.metadata["egress_proxy_held"] = True
            self._log_held(flow, str(held.get("axis") or ""))
            return
        # Several credentials on this host and path, and the request named none of them, or more
        # than one, by the dummy each one's client sends: answered, never sent — with the wrong
        # credential it reaches a client that never asked for it, with none it draws a 401. Before
        # the wall, like the answers above: nothing leaves.
        unnamed = self._unnamed(flow)
        if unnamed is not None:
            rules, carried = unnamed
            flow.response = http.Response.make(
                502,
                _unnamed_body(_destination(flow.request), rules, carried),
                {"content-type": "application/json"},
            )
            flow.metadata["egress_proxy_unnamed"] = True  # logged by `response`, as an overlap
            return
        # One credential applies here, and the request carries another's placeholder — outside the
        # path that one covers: answered too, rather than sent out on the credential it didn't name.
        misdirected = self._misdirected(flow)
        if misdirected is not None:
            rule, stray = misdirected
            flow.response = http.Response.make(
                502,
                _misdirected_body(_destination(flow.request), flow.request.path, rule, stray),
                {"content-type": "application/json"},
            )
            flow.metadata["egress_proxy_misdirected"] = True  # logged by `response`, as an overlap
            return
        # The egress wall for plain HTTP (cleartext never CONNECTs, so http_connect can't catch it):
        # refuse a disallowed host — or port: `http://host:8080/` is as much a tunnel past a host
        # grant as CONNECT :22 — here, before it leaves the box. Inside a tunnel http_connect
        # answered for a refused host, this is where its HTTPS requests are refused.
        allowed = self._allowed_plain(host, port, flow.request.scheme)
        build = self._build_flow(flow)
        if not allowed and self._path_granted(flow.request, build):
            allowed = True
            flow.metadata["egress_proxy_path_read"] = True  # `requestheaders` drops any body
            client_id = _client_id(flow)
            if client_id is not None and host:
                self._path_dials.add((client_id, host))  # a cleartext request: its dial follows
        vouch = self._vouch_for(flow.request)
        if vouch is not None:
            # Looked up whatever else allows the request: a link of a chain may be granted on its
            # own, and its redirect is still judged under the rule (`_follow_rule`, hops).
            flow.metadata["egress_proxy_vouched"] = vouch
        if vouch is not None and not allowed:
            # The exact URL a follow grant's source redirected to: a read, as a path grant's.
            allowed = True
            flow.metadata["egress_proxy_followed"] = vouch[1]  # the log's `followed from`
            flow.metadata["egress_proxy_path_read"] = True  # `requestheaders` drops any body
            client_id = _client_id(flow)
            if client_id is not None and host:
                self._path_dials.add((client_id, host))
                self._vouch_conns.setdefault((client_id, host), set()).add(vouch[0])
            self._owe_nothing(flow)  # a CONNECT answered before the vouch owes no refusal row
        if not allowed and build:
            allowed = self._build_granted(host, port, default)
            client = getattr(flow, "client_conn", None)
            if allowed and client is not None:
                self._build_requesters.add(client.id)  # so `server_connect` lets it dial
        if not allowed:
            key = host if port == default else f"{host}:{port}"
            if self.default_deny:
                flow.response = http.Response.make(403, self._refusal_body(flow.request, build))
                flow.metadata["egress_proxy_blocked"] = True  # so `response` doesn't re-log a 403
                self._log_blocked(key, flow.request, build=build, client_id=_client_id(flow))
                self._owe_nothing(flow)
                return
            if flow.request.scheme != "https":
                # Observing, cleartext: record it (HTTPS was already recorded at its CONNECT).
                self._log_would_block(key, flow.request, _client_id(flow))
        if _is_build_marker(flow.request.headers.get("Proxy-Authorization")):
            del flow.request.headers["Proxy-Authorization"]  # ours, not the upstream's
        rule = self._rule_for(flow)
        if rule is None:
            return  # capture-only, or not a target host/path → log on the way back, rewrite nothing
        value = await rule.atoken()
        # The mint can take seconds, and the settings may have changed meanwhile. Nothing has left
        # yet, so a request whose rule is gone (its switch turned off) is judged again under the
        # posture it will actually leave under, rather than carry a credential that is now off.
        self.refresh()
        if self._rule_for(flow) is not rule:
            del flow.metadata["egress_proxy_judged"]
            await self._on_request(flow)
            return
        if isinstance(value, _MintFailure):
            self._answer_mint_failure(flow, rule, value)
            return
        # What the box sent where the credential now goes: `_names` still reads the request as
        # sent, so the 401 re-issue and the log route it to this same rule.
        sent = flow.metadata.setdefault("egress_proxy_sent", {})
        if rule.place() not in sent:
            sent[rule.place()] = (
                flow.request.query.get(rule.query_param)
                if rule.query_param
                else flow.request.headers.get(rule.header)
            )
        rule.apply(flow.request, value)
        flow.metadata["egress_proxy_injected"] = True
        if rule.query_param:  # redact what WAS written, whatever the rules are at log time
            flow.metadata["egress_proxy_redact"] = rule.query_param

    @staticmethod
    def _no_body(flow: http.HTTPFlow, host: str | None):
        """A request-body stream filter for a path-granted read: every chunk dropped, and the
        first one noted, so the host gets the read and never what was sent with it."""

        def drop(chunk: bytes) -> bytes:
            if chunk and not flow.metadata.get("egress_proxy_body_dropped"):
                flow.metadata["egress_proxy_body_dropped"] = True
                ctx.log.info(
                    f"egress_proxy: dropped the body of a read a path grant let through to {host}"
                )
            return b""

        return drop

    def _reset_answered_stream(self, flow: http.HTTPFlow) -> None:
        """Reset a request the proxy answered whose body mitmproxy has already chosen to stream —
        the fallback for a mitmproxy :func:`_answer_streamed_requests` couldn't patch.

        ``stream_large_bodies`` marks a request whose declared length is past the threshold for
        streaming BEFORE ``requestheaders`` runs, and that mitmproxy can't stream a request that
        has an answer: it raised, left the stream waiting for headers, and crashed again on every
        DATA frame after it. Buffering the body instead fails the same way once it passes the
        threshold. So the answer can't reach the client: the request is reset (mitmproxy then
        silently drops the rest of its body; over HTTP/1.1 in a tunnel it leaves the connection
        open and unread), and the egress log keeps the row the answer would have left.

        A body of unknown length the proxy answers is buffered, and can still cross the threshold
        mid-body, where no hook sees it: there, the supervisor log's line cap is what bounds it."""
        flow.request.stream = False
        if not (
            flow.metadata.get("egress_proxy_blocked") or flow.metadata.get("egress_proxy_held")
        ):
            self._log_flow(flow)  # `response`, which logs the rest, never fires for a reset
        ctx.log.info(
            f"egress_proxy: reset a {flow.request.method} to {_destination(flow.request)} the "
            f"proxy answered ({flow.response.status_code}): its body is too large to buffer, and "
            "mitmproxy can't stream a request it doesn't send. The egress log has its row."
        )
        flow.kill()

    def _owe_nothing(self, flow: http.HTTPFlow) -> None:
        """A request refused inside a tunnel the proxy answered has logged its own row, which
        says more than the CONNECT row its connection owed: that one is no longer written."""
        client = getattr(flow, "client_conn", None)
        if client is not None and client.id in self._answered:
            self._answered[client.id] = None

    def _answer_mint_failure(
        self, flow: http.HTTPFlow, rule: _Rule, failure: _MintFailure, *, refused: bool = False
    ) -> None:
        """Answer in the proxy rather than let the box's dummy go upstream — or, on a 401 re-issue
        (``refused``), replace the upstream's 401 — with a 502 that names the minter's reason. A
        response set in a request hook is what mitmproxy hands back INSTEAD of dialling the
        upstream; ``response`` still fires for it and logs the row (not a 401, so nothing is
        re-issued)."""
        body = _mint_failed_body(rule.host, failure.reason, refused=refused)
        flow.response = http.Response.make(502, body, {"content-type": "application/json"})
        flow.metadata["egress_proxy_mint_failed"] = True

    async def response(self, flow: http.HTTPFlow) -> None:
        # Re-issue once on an upstream 401 BEFORE logging, so the log + the client both see the
        # final (retried) response. The response hook fires before the client is written to, so
        # overwriting flow.response here hands the retry straight back to the waiting caller. The
        # MATCHING rule decides (its own retry_401 + minter), so distinct injectors don't interfere.
        rule = self._rule_for(flow)
        if (
            rule is not None
            and rule.retry_401
            and flow.response is not None
            and flow.response.status_code == 401
            and not flow.metadata.get("egress_proxy_retried")  # at most once — loop guard
        ):
            await self._reissue_401(flow, rule)
            if flow.metadata.get("egress_proxy_retried"):
                # The re-issue's response replaced the 401 `responseheaders` judged (a 401 is no
                # redirect, so nothing was vouched for there): a redirect it brought back is
                # judged now, once.
                self._vouch_redirect(flow)
        self._mark_push_allowed(flow)
        if flow.metadata.get("egress_proxy_liveness"):
            return  # the supervisor's probe, every tick: nothing went anywhere
        if flow.metadata.get("egress_proxy_blocked") or flow.metadata.get("egress_proxy_held"):
            return  # our own answer, already logged — nothing went upstream
        self._log_flow(flow)

    async def _reissue_401(self, flow: http.HTTPFlow, rule: _Rule) -> None:
        """Re-mint THIS rule's token, re-issue the request ourselves with it, and replace
        flow.response with the result. We can't `replay.client` a *live* flow on modern mitmproxy
        (it rejects it with "Can't replay live flow"), and a replayed copy is detached from the
        original client — so the retry has to be a direct request whose response we hand back."""
        if flow.request.raw_content is None:
            # The request body was STREAMED upstream (past stream_large_bodies), so there is no
            # copy left to re-send. Hand the 401 back as-is; the client's own retry re-mints.
            # …but the token it was refused with must not serve the next request for the rest of
            # its TTL: drop it, so the next one re-mints.
            rule.invalidate()
            ctx.log.warn(f"egress_proxy: 401 from {rule.host} on a streamed upload — not re-issued")
            return
        value = await rule.atoken(force=True)
        self.refresh()
        if self._rule_for(flow) is not rule:
            return  # its switch went off during the mint: hand the 401 back, send nothing more
        if isinstance(value, _MintFailure):
            # The upstream refused the cached token and no fresh one can be had. Its 401 would
            # send the box hunting for a credential it never held; the minter's reason is the
            # fault, and the operator's to fix — a 502 like a first mint failing gets, worded for
            # a request that DID go out. The refused token is dropped too, so the next request
            # re-mints rather than reusing it.
            rule.invalidate()
            self._answer_mint_failure(flow, rule, value, refused=True)
            return
        flow.metadata["egress_proxy_retried"] = True
        ctx.log.info(f"egress_proxy: 401 from {rule.host} — re-minted + re-issuing the request")
        headers = dict(flow.request.headers)
        url = flow.request.url
        value = (
            rule.value_prefix + value
        )  # same scheme prefix the live request got (e.g. "Bearer ")
        if rule.query_param:
            url = _with_query_param(url, rule.query_param, value)  # fresh token into the URL
        else:
            headers[rule.header] = value
        # Dial the upstream DIRECTLY, exactly like the mitmproxy flow being replayed —
        # trust_env=False keeps requests from honouring an ambient HTTPS_PROXY, which would
        # re-route the re-issue through ANOTHER proxy the upstream may not be reachable from
        # (a dev box's Phase A′ env routes ALL egress at the host proxy: the re-issue then dials
        # a box-network upstream via the host and read-times-out — the in-box e2e failure mode).
        try:
            # A core dependency (the box's install strips it, which runs no proxy). Imported here,
            # inside the try: a proxy that can't re-issue still hands the 401 back and logs it.
            import requests

            session = requests.Session()
            session.trust_env = False
            with session:
                r = await asyncio.to_thread(
                    session.request,
                    flow.request.method,
                    url,
                    headers=headers,
                    data=flow.request.raw_content,
                    verify=rule.verify,
                    allow_redirects=False,
                    timeout=30,
                )
        except Exception as e:
            ctx.log.error(f"egress_proxy: 401 re-issue failed: {e}")
            return
        # Drop content-encoding/length: requests already decoded the body, and Response.make
        # recomputes Content-Length — passing the upstream's stale values corrupts the client read.
        skip = {"content-encoding", "content-length", "transfer-encoding", "connection"}
        out_headers = {k: v for k, v in r.headers.items() if k.lower() not in skip}
        flow.response = http.Response.make(r.status_code, r.content, out_headers)
        flow.metadata["egress_proxy_injected"] = True  # the response logged is the fresh token's


addons = [Injector()]
