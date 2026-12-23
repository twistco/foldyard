"""The egress-proxy machinery, end-to-end APART FROM mitmproxy's transport and a real token.

``egress_proxy.py`` (the mitmdump addon foldyard's ``proxy`` plugin runs) is the heart of the
injection: mint a header value HOST-side, OVERWRITE it on the target host, log every proxied
response, and re-mint + re-issue the request once on an upstream 401. This drives that REAL addon
with a fake minter (prints a dummy ``{value, ttl}``) against a STUBBED mitmproxy transport + a
stubbed ``requests`` (so it runs anywhere, no mitmproxy/network needed) and asserts the rewrite,
the network log, the 401 re-issue, and token caching. The real mitmdump WIRE path (TLS MITM + the
box trusting the CA) is the opt-in ``test_proxy_e2e.py``. Skips if the (still consumer-side) addon
isn't in the checkout.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

# The canonical addon the proxy plugin runs (consumer-side until the framework extracts to core).
ADDON = Path(__file__).resolve().parents[1] / "src/foldyard/assets/proxy/egress_proxy.py"
pytestmark = pytest.mark.skipif(not ADDON.exists(), reason=f"proxy addon not found at {ADDON}")


class _Req:
    def __init__(
        self,
        host: str,
        method: str = "GET",
        path: str = "/x",
        port: int = 443,
        scheme: str = "https",
        claimed: str | None = None,
    ) -> None:
        # `host` is where the request is SENT (the CONNECT target / dialled address); `pretty_host`
        # is what it CLAIMS (Host header / :authority) — equal unless a test spoofs the claim.
        self.host = host
        self.pretty_host = claimed or host
        self.port = port
        self.scheme = scheme
        self.method = method
        self.path = path
        self.url = f"https://{host}{path}"  # the addon re-issues against this on a 401
        self.raw_content: bytes | None = b""
        # mitmproxy's request-body streaming: off, on, or on through a filter.
        self.stream: Callable[[bytes], bytes] | bool | None = None
        self.headers: dict[str, str] = {}
        self.trailers: dict[str, str] | None = None
        # mitmproxy's request.query is a settable MultiDictView reflected into the URL; the addon
        # only ever does `query[name] = value`, so a plain dict is a faithful enough stand-in.
        self.query: dict[str, str] = {}


class _Resp:
    def __init__(self, status: int, content: bytes = b"") -> None:
        self.status_code = status
        self.content = content  # the addon reads this for the 4xx/5xx error-body snippet
        self.headers: dict[str, str] = {}
        self.stream = False  # mitmproxy's default: buffer the body whole before relaying it


class _Flow:
    """A stand-in for mitmproxy's HTTPFlow — just the surface egress_proxy.py touches."""

    def __init__(
        self,
        host: str,
        status: int = 200,
        method: str = "GET",
        path: str = "/x",
        content: bytes = b"",
        port: int = 443,
        scheme: str = "https",
        claimed: str | None = None,
        sni: str | None = None,
    ) -> None:
        self.request = _Req(host, method, path, port, scheme, claimed)
        self.response: _Resp | None = _Resp(status, content)
        self.metadata: dict = {}
        self.client_conn = types.SimpleNamespace(id="client-1", sni=sni)
        self.killed = False

    def kill(self) -> None:
        # mitmproxy resets the request (its `check_killed`, right after the hook) and silently
        # consumes whatever of its body is still to come.
        self.killed = True


@pytest.fixture
def gh(monkeypatch):
    """Load the REAL egress_proxy.py against a stubbed `mitmproxy` + a stubbed `requests`; expose the
    module plus the list of upstream re-issue requests the addon made (so the 401 retry is
    observable without a real network)."""
    # Build the fake `mitmproxy` as SimpleNamespaces (kwargs, no attribute assignment → no type
    # checker grumbles) and drop them into sys.modules so `from mitmproxy import ctx, http` binds
    # them. Only the surface egress_proxy.py touches: ctx.log.{warn,info,error}, http.HTTPFlow (a bare
    # annotation), and http.Response.make (used to rebuild the response from the 401 re-issue).
    # Record (level, message) rather than discarding: the LEVEL a mint failure is reported at is
    # load-bearing, not cosmetic — mitmproxy's ErrorCheck addon exits the process when anything
    # logs at ERROR during startup (see test_warm_up_mint_failure_stays_below_error).
    logged: list[tuple[str, str]] = []

    def _record(level: str):
        return lambda msg="", *a, **k: logged.append((level, str(msg)))

    ctx = types.SimpleNamespace(
        log=types.SimpleNamespace(
            warn=_record("warn"), info=_record("info"), error=_record("error")
        ),
        master=types.SimpleNamespace(),
    )

    class _MadeResp:
        def __init__(self, status, content, headers) -> None:
            self.status_code = status
            self.content = content
            self.headers = headers

    http = types.SimpleNamespace(
        HTTPFlow=object,
        Response=types.SimpleNamespace(
            make=lambda status, content=b"", headers=None: _MadeResp(status, content, headers or {})
        ),
    )
    # tls: only ClientHelloData is referenced (a bare annotation on tls_clienthello). A bare object
    # type satisfies the annotation; tests pass their own _ClientHello double at call time.
    tls = types.SimpleNamespace(ClientHelloData=object)

    mitm = types.SimpleNamespace(ctx=ctx, http=http, tls=tls)
    monkeypatch.setitem(sys.modules, "mitmproxy", mitm)
    monkeypatch.setitem(sys.modules, "mitmproxy.ctx", ctx)
    monkeypatch.setitem(sys.modules, "mitmproxy.http", http)
    monkeypatch.setitem(sys.modules, "mitmproxy.tls", tls)

    # The addon imports `requests` lazily to re-issue a 401. Stub it: record every call and return
    # a 200 echoing the Authorization it was handed, so a test can prove the FRESH token rode along.
    requests_made: list = []

    def _fake_request(method, url, *, headers=None, data=None, verify=None, **_):
        headers = dict(headers or {})
        requests_made.append({"method": method, "url": url, "headers": headers, "verify": verify})
        return types.SimpleNamespace(
            status_code=200,
            content=headers.get("Authorization", "").encode(),
            headers={"Content-Type": "text/plain"},
        )

    class _FakeSession:
        # The addon re-issues via a Session with trust_env=False (never the ambient proxy env);
        # mirror that surface, delegating to the recording _fake_request.
        trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def request(self, method, url, **kw):
            assert self.trust_env is False  # the re-issue must never honour ambient proxy env
            return _fake_request(method, url, **kw)

    monkeypatch.setitem(
        sys.modules,
        "requests",
        types.SimpleNamespace(request=_fake_request, Session=_FakeSession),
    )

    spec = importlib.util.spec_from_file_location("egress_proxy_under_test", ADDON)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Expose just what the tests need (the Injector class + the recorded re-issue requests + the
    # module itself, for rotation tests poking its size/backup globals) so we don't bolt an
    # attribute onto the ModuleType (which the type checkers rightly dislike).
    return types.SimpleNamespace(
        Injector=module.Injector, requests=requests_made, module=module, logs=logged
    )


@pytest.fixture
def fake_minter(tmp_path):
    """A host minter that prints `{value, ttl}` and counts its invocations (to prove caching).
    Stands in for gh-app-token — same contract, no GitHub App / real token needed."""
    calls = tmp_path / "minter.calls"
    script = tmp_path / "minter.py"
    script.write_text(
        "import json, pathlib\n"
        f"p = pathlib.Path({str(calls)!r})\n"
        "p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1))\n"
        "print(json.dumps({'value': 'token FAKE', 'ttl': 3600}))\n"
    )
    return types.SimpleNamespace(command=f"{sys.executable} {script}", calls=calls)


@pytest.fixture
def injector(gh, monkeypatch, fake_minter, tmp_path):
    """A configured Injector + its egress log path (target host = api.github.com, fake minter)."""
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    monkeypatch.setenv("INJECT_COMMAND", fake_minter.command)
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    return gh.Injector(), log


def _last_log(log: Path) -> dict:
    return json.loads(log.read_text().splitlines()[-1])


def _write_allow(path: Path, allow: list[str], default_deny: bool = True) -> None:
    path.write_text(json.dumps({"default_deny": default_deny, "allow": allow}) + "\n")


def _dial(inj, host: str, port: int = 443, client_id: str = "client-1") -> str | None:
    """Ask ``server_connect`` about a dial, as mitmproxy does before opening one: the error it
    set (the dial cancelled), or None (let through)."""
    data = types.SimpleNamespace(
        server=types.SimpleNamespace(address=(host, port), error=None),
        client=types.SimpleNamespace(id=client_id),
    )
    inj.server_connect(data)
    return data.server.error


def _answered(inj, flow) -> bool:
    """The proxy answered this CONNECT itself — a 200 with no Content-Length, which mitmproxy
    takes as "established" and so dials nothing eagerly — and no grant lets its target be dialled.
    (The check writes the refusal row the connection owed, as a refused dial does.)"""
    response = flow.response
    return (
        response is not None
        and response.status_code == 200
        and "content-length" not in response.headers
        and flow.client_conn.id in inj._answered
        and _dial(inj, flow.request.host, flow.request.port, flow.client_conn.id) is not None
    )


def _walled(inj, flow) -> bool:
    """The wall holds this CONNECT: refused outright (403), or answered with nothing dialled."""
    response = flow.response
    return response is not None and (response.status_code == 403 or _answered(inj, flow))


@pytest.fixture
def walled(gh, monkeypatch, tmp_path):
    """A capture-only Injector with the default-deny wall ON, reading a writable ALLOW_FILE.
    Returns (Injector, allow_path, log_path) so a test can flip the allowlist live."""
    log = tmp_path / "egress.jsonl"
    allow = tmp_path / "allow-effective.json"
    _write_allow(allow, [])
    monkeypatch.setenv("INJECT_HOST", "")
    monkeypatch.setenv("INJECT_COMMAND", "")
    monkeypatch.setenv("DEFAULT_DENY", "1")
    monkeypatch.setenv("ALLOW_FILE", str(allow))
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    return gh.Injector(), allow, log


def test_drop_connect_chatter_filters_probe_noise_but_keeps_errors(gh):
    """The liveness probe (a bare TCP open/close) makes mitmproxy log connect+disconnect pairs on
    both ends; ``_DropConnectChatter`` swallows them so they don't drown real egress in the host
    log — but genuine connection FAILURES (distinct message prefixes) must survive."""
    import logging

    filt = gh.module._DropConnectChatter()

    def keeps(msg: str) -> bool:
        rec = logging.LogRecord("mitmproxy.proxy.server", logging.INFO, __file__, 0, msg, (), None)
        return filt.filter(rec)

    # Dropped: bare client lines (exact match) AND server lines carrying the upstream address.
    assert not keeps("client connect")
    assert not keeps("client disconnect")
    assert not keeps("server connect example.com:443")
    assert not keeps("server disconnect example.com:443")
    # Kept: real failures use other prefixes, and unrelated traffic is untouched.
    assert keeps("error establishing server connection: timed out")
    assert keeps("server connection to example.com:443 killed before connect: boom")
    assert keeps("GET https://api.github.com/x -> 200")


def test_drop_websocket_ping_pong_but_keeps_real_traffic(gh):
    """A live WebSocket heartbeats ping/pong frames every few seconds; mitmproxy logs each at INFO
    on the same ``mitmproxy.proxy.server`` logger. ``_DropWebsocketPingPong`` swallows those keep-
    alive lines so they don't livestream into the host log — real egress is untouched."""
    import logging

    filt = gh.module._DropWebsocketPingPong()

    def keeps(msg: str) -> bool:
        rec = logging.LogRecord("mitmproxy.proxy.server", logging.INFO, __file__, 0, msg, (), None)
        return filt.filter(rec)

    assert not keeps("Received WebSocket ping from server (payload: b'_\\xfaf\\xde')")
    assert not keeps("Received WebSocket pong from client (payload: b'_\\xfaf\\xde')")
    # Kept: a WebSocket handshake/close and unrelated egress are not keep-alive noise.
    assert keeps("WebSocket connection closed by client")
    assert keeps("GET https://api.github.com/x -> 200")


async def test_injects_minted_header_on_the_target_host(injector):
    inj, log = injector
    flow = _Flow("api.github.com")
    flow.request.headers["Authorization"] = "Bearer DUMMY"  # the box only ever sends a dummy
    await inj.request(flow)
    assert flow.request.headers["Authorization"] == "token FAKE"  # overwritten host-side
    await inj.response(flow)
    entry = _last_log(log)
    assert (
        entry["injected"] is True and entry["host"] == "api.github.com" and entry["status"] == 200
    )
    assert "mint_failed" not in entry


async def test_value_prefix_is_prepended_to_the_minted_value(
    gh, monkeypatch, fake_minter, tmp_path
):
    # INJECT_VALUE_PREFIX (the OAuth `authorization: Bearer <token>` case): the minter returns the
    # BARE token; the addon prepends the scheme in flight, so the upstream sees "Bearer token FAKE"
    # while the box only ever carried a dummy. Covers the live request AND the 401 re-issue.
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "api.anthropic.com")
    monkeypatch.setenv("INJECT_COMMAND", fake_minter.command)
    monkeypatch.setenv("INJECT_HEADER", "authorization")
    monkeypatch.setenv("INJECT_VALUE_PREFIX", "Bearer ")
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    inj = gh.Injector()

    flow = _Flow("api.anthropic.com")
    flow.request.headers["authorization"] = "Bearer sk-ant-oat-dummy"  # the box's dummy
    await inj.request(flow)
    assert flow.request.headers["authorization"] == "Bearer token FAKE"  # bare token + scheme

    # The 401 re-issue must carry the SAME prefixed value (not a bare or double-prefixed token).
    flap = _Flow("api.anthropic.com", status=401)
    flap.request.headers["authorization"] = "Bearer sk-ant-oat-dummy"
    await inj.response(flap)
    assert gh.requests[-1]["headers"]["authorization"] == "Bearer token FAKE"


async def test_inject_rules_multi_injector_each_host_uses_its_own_minter(gh, monkeypatch, tmp_path):
    # The multi-injector rule set (INJECT_RULES JSON): two hosts, two distinct minters — each
    # request is rewritten with ITS host's token, proving independent per-rule caches/commands. This
    # is what the lifted single-minter contract buys (github + claude + … live at once).
    import json
    import sys

    def minter(token: str) -> str:
        s = tmp_path / f"m_{token}.py"
        s.write_text(f"import json; print(json.dumps({{'value': {token!r}, 'ttl': 3600}}))\n")
        return f"{sys.executable} {s}"

    rules = [
        {"host": "api.github.com", "command": minter("GH"), "header": "Authorization"},
        {
            "host": "api.anthropic.com",
            "command": minter("ANT"),
            "header": "authorization",
            "value_prefix": "Bearer ",
            "retry_401": True,
        },
    ]
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_RULES", json.dumps(rules))
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    inj = gh.Injector()
    assert inj.injecting and inj.inject_hosts == {"api.github.com", "api.anthropic.com"}

    gh_flow = _Flow("api.github.com")
    gh_flow.request.headers["Authorization"] = "dummy"
    await inj.request(gh_flow)
    assert gh_flow.request.headers["Authorization"] == "GH"  # github's minter, no prefix

    ant_flow = _Flow("api.anthropic.com")
    ant_flow.request.headers["authorization"] = "Bearer dummy"
    await inj.request(ant_flow)
    assert ant_flow.request.headers["authorization"] == "Bearer ANT"  # anthropic's minter + Bearer

    # A host in NEITHER rule is left untouched (capture-only for it).
    other = _Flow("example.com")
    other.request.headers["Authorization"] = "keep"
    await inj.request(other)
    assert other.request.headers["Authorization"] == "keep"


def test_inject_rules_wins_over_legacy_single_env(gh, monkeypatch, tmp_path):
    # When INJECT_RULES is set it WINS over the legacy single INJECT_* vars (which the proxy plugin
    # leaves empty in the multi-rule case, but a stray value must not leak a phantom extra rule).
    import json

    monkeypatch.setenv("INJECT_HOST", "legacy.example.com")
    monkeypatch.setenv("INJECT_COMMAND", "should-be-ignored")
    monkeypatch.setenv("INJECT_RULES", json.dumps([{"host": "api.x.test", "command": "true"}]))
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "e.jsonl"))
    inj = gh.Injector()
    assert inj.inject_hosts == {"api.x.test"}  # the legacy single env is ignored entirely


def test_inject_rules_malformed_json_injects_nothing(gh, monkeypatch, tmp_path):
    # A corrupt INJECT_RULES fails safe: no rules (never falls back to legacy, never half-injects).
    monkeypatch.setenv("INJECT_RULES", "{ not json")
    monkeypatch.setenv("INJECT_HOST", "legacy.example.com")
    monkeypatch.setenv("INJECT_COMMAND", "x")
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "e.jsonl"))
    inj = gh.Injector()
    assert inj.injecting is False and inj.inject_hosts == set()


@pytest.fixture
def qp_injector(gh, monkeypatch, fake_minter, tmp_path):
    """An Injector configured for QUERY-PARAM injection scoped to a path prefix — the penpot shape
    (rewrite ?userToken= on truenas, but only under /mcp). Returns (Injector, log)."""
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "truenas.example.ts.net")
    monkeypatch.setenv("INJECT_COMMAND", fake_minter.command)
    monkeypatch.setenv("INJECT_QUERY_PARAM", "userToken")
    monkeypatch.setenv("INJECT_HEADER", "")  # the proxy clears the header for query-param mode
    monkeypatch.setenv("INJECT_PATH_PREFIX", "/mcp")
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    return gh.Injector(), log


async def test_injects_query_param_on_the_target_path(qp_injector):
    inj, log = qp_injector
    flow = _Flow("truenas.example.ts.net", path="/mcp/stream")
    await inj.request(flow)
    # The token lands in the query string, NOT a header (the box's MCP config carries no secret).
    assert flow.request.query["userToken"] == "token FAKE"
    assert "Authorization" not in flow.request.headers
    await inj.response(flow)
    assert _last_log(log)["injected"] is True


async def test_query_param_not_injected_outside_path_prefix(qp_injector):
    inj, log = qp_injector
    flow = _Flow("truenas.example.ts.net", path="/app/index.html")  # same host, non-/mcp path
    await inj.request(flow)
    assert "userToken" not in flow.request.query  # the app traffic on the same host is untouched
    await inj.response(flow)
    # `injected` is what THIS request carried, not whether its host has an injector: a 401 here
    # read "your credential was refused" while the box's own dummy was what went upstream.
    assert _last_log(log)["injected"] is False


# ── a failed mint is answered by the proxy, with the minter's reason ────────────────────
# Forwarding the box's dummy after a failed mint got the upstream's own 401 ("Bad credentials"),
# which names neither the cause nor where it is fixed: a box agent spent an hour blaming the GitHub
# App installation while the minter's diagnosis sat in the host log.

_MINT_REASON = "github_app_token: $GH_APP_PERMISSIONS may only NARROW the default"


@pytest.fixture
def failing_minter(tmp_path):
    """A minter that prints a token-shaped decoy on stdout, then fails with a diagnosis on stderr
    — but only while ``broken`` exists, so a test can break it after a good mint."""
    broken = tmp_path / "minter.broken"
    broken.touch()
    calls = tmp_path / "failing_minter.calls"
    script = tmp_path / "failing_minter.py"
    script.write_text(
        "import json, pathlib, sys\n"
        f"p = pathlib.Path({str(calls)!r})\n"
        "p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1))\n"
        f"if pathlib.Path({str(broken)!r}).exists():\n"
        "    print('SECRET-TOKEN-VALUE')\n"
        f"    print({_MINT_REASON!r}, file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'value': 'token FAKE', 'ttl': 3600}))\n"
    )
    return types.SimpleNamespace(
        command=f"{sys.executable} {script}", script=script, broken=broken, calls=calls
    )


@pytest.fixture
def mint_failing(gh, monkeypatch, tmp_path, failing_minter):
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    monkeypatch.setenv("INJECT_COMMAND", failing_minter.command)
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    return types.SimpleNamespace(inj=gh.Injector(), log=log, minter=failing_minter)


def _unsent_flow(host: str = "api.github.com") -> _Flow:
    flow = _Flow(host)
    flow.response = None  # nothing upstream has answered: a response set now is the proxy's own
    flow.request.headers["Authorization"] = "token x"  # the box's dummy
    return flow


async def test_a_failed_mint_is_answered_by_the_proxy_not_forwarded(mint_failing, gh):
    flow = _unsent_flow()
    await mint_failing.inj.requestheaders(flow)

    # A response set in the request hook is what mitmproxy hands back INSTEAD of dialling upstream.
    assert flow.response is not None and flow.response.status_code == 502
    assert flow.response.headers["content-type"] == "application/json"
    # The whole sentence, pinned: the host it failed for, that nothing went upstream, the minter's
    # own diagnosis (the point of the answer), and the operator's next step (the host-side log).
    assert json.loads(flow.response.content)["message"] == (
        "foldyard could not mint a credential for api.github.com, so this request was not sent: "
        f"exit 1: {_MINT_REASON} (on your computer, `fy host logs` has the details)"
    )
    assert flow.request.headers["Authorization"] == "token x"  # nothing was injected

    await mint_failing.inj.response(flow)
    assert gh.requests == []  # a 502 is not a 401: no re-issue
    rows = mint_failing.log.read_text().splitlines()
    assert len(rows) == 1
    row = json.loads(rows[0])
    assert row["status"] == 502 and row["mint_failed"] is True and row["injected"] is False
    assert _MINT_REASON in row["error_body"]


async def test_a_mint_failure_answer_carries_neither_the_command_nor_stdout(mint_failing):
    # The command is a host path, and stdout is where a minter returns the token; the box gets
    # the diagnosis only. (The host log keeps the command — it's the operator's own machine.)
    flow = _unsent_flow()
    await mint_failing.inj.requestheaders(flow)
    assert flow.response is not None
    body = flow.response.content.decode()
    assert str(mint_failing.minter.script) not in body
    assert "SECRET-TOKEN-VALUE" not in body


async def test_a_mint_failure_answer_redacts_token_shaped_stderr(gh, monkeypatch, tmp_path):
    boom = tmp_path / "boom.py"
    boom.write_text(
        "import sys\n"
        "print('mint blew up handling ghs_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789', file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    monkeypatch.setenv("INJECT_COMMAND", f"{sys.executable} {boom}")
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    flow = _unsent_flow()
    await gh.Injector().requestheaders(flow)
    assert flow.response is not None
    body = flow.response.content.decode()
    assert "ghs_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789" not in body
    assert "mint blew up handling" in body


def test_a_mint_failure_detail_never_names_the_missing_minters_path(gh):
    # subprocess.run raises FileNotFoundError naming argv[0] — a host path. (Exercised directly:
    # the hermetic suite refuses to spawn a missing absolute path at all.)
    detail = gh.module._mint_failure_detail(
        FileNotFoundError(2, "No such file or directory", "/opt/host-only/fy-minter")
    )
    assert "/opt/host-only" not in detail and "No such file or directory" in detail


def test_a_mint_failure_detail_redacts_an_arbitrary_exceptions_text(gh):
    # The catch-all branch stringifies whatever was raised — e.g. int() of a malformed ttl quotes
    # the minter's stdout, which is where the token rides.
    detail = gh.module._mint_failure_detail(
        ValueError("invalid literal for int() with base 10: 'ghs_AbCdEfGhIjKlMnOpQrStUvWxYz01'")
    )
    assert "ghs_AbCdEfGhIjKlMnOpQrStUvWxYz01" not in detail and "ValueError" in detail


async def test_a_401_whose_re_mint_fails_is_answered_with_the_reason(mint_failing, gh):
    # The cached token was refused upstream and no fresh one can be had: the upstream's 401 would
    # send the box hunting for a credential it never held, so it gets the minter's reason instead.
    mint_failing.minter.broken.unlink()
    inj = mint_failing.inj
    sent = _Flow("api.github.com", status=401)
    await inj.requestheaders(sent)
    assert sent.request.headers["Authorization"] == "token FAKE"  # a good mint went out
    mint_failing.minter.broken.touch()

    await inj.response(sent)
    assert gh.requests == []  # nothing to re-issue with
    assert sent.response is not None and sent.response.status_code == 502
    # Unlike a first mint failing, this request WAS sent — with the cached token, which the
    # upstream refused — so the answer must not claim otherwise.
    assert json.loads(sent.response.content)["message"] == (
        "foldyard could not mint a credential for api.github.com after it refused the one this "
        f"request carried (401): exit 1: {_MINT_REASON}"
        " (on your computer, `fy host logs` has the details)"
    )
    row = _last_log(mint_failing.log)
    assert row["status"] == 502 and row["mint_failed"] is True

    # …and the refused token is not served to the next request for the rest of its TTL: that one
    # is answered with the failure too (remembered, not re-run) rather than going out with the
    # reject.
    nxt = _unsent_flow()
    await inj.requestheaders(nxt)
    assert nxt.response is not None and nxt.response.status_code == 502
    assert nxt.request.headers["Authorization"] == "token x"


# ── a slow or failing mint holds up only its own rule ──────────────────────────────────────
# The request path used to mint on mitmproxy's event loop, holding it for the minter's whole run
# (up to its 30 s timeout) — and clients retry a 502, so a hung minter froze ALL of the box's
# proxied traffic, its agent's own API calls included, once per retry.


def _hold(rule, monkeypatch, value: str = "token HELD"):
    """Make ``rule``'s minter block until the returned Event is set; its runs are counted."""
    release = threading.Event()
    runs: list[int] = []

    def mint() -> str:
        runs.append(1)
        assert release.wait(10), "the held mint was never released"
        rule._value, rule._expires_at = value, time.monotonic() + 3600
        return value

    monkeypatch.setattr(rule, "_mint", mint)
    return release, runs


@pytest.fixture
def two_rules(gh, monkeypatch, tmp_path, fake_minter):
    """An Injector with two rules: api.github.com (to be held) and api.anthropic.com."""
    rules = [
        {"host": "api.github.com", "command": "never-run"},
        {"host": "api.anthropic.com", "command": fake_minter.command},
    ]
    monkeypatch.setenv("INJECT_RULES", json.dumps(rules))
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    return gh.Injector()


async def test_a_hung_mint_holds_up_only_its_own_rule(two_rules, monkeypatch):
    inj = two_rules
    # A small worker pool, so requests waiting on the hung mint one THREAD each would fill it and
    # starve the other rule's mint: they must share the one mint instead.
    pool = ThreadPoolExecutor(max_workers=2)
    asyncio.get_running_loop().set_default_executor(pool)
    release, runs = _hold(inj.rules[0], monkeypatch)
    waiting = [_Flow("api.github.com") for _ in range(3)]
    pending = [asyncio.ensure_future(inj.requestheaders(f)) for f in waiting]
    await asyncio.sleep(0.05)

    # Another rule's request (which has to mint too), and a request no rule touches, go through.
    other, plain = _Flow("api.anthropic.com"), _Flow("example.org")
    try:
        await asyncio.wait_for(inj.requestheaders(other), 5)
        await asyncio.wait_for(inj.requestheaders(plain), 5)
        assert other.request.headers["Authorization"] == "token FAKE"
        assert not any(p.done() for p in pending)
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(*pending), 5)
    assert [f.request.headers["Authorization"] for f in waiting] == ["token HELD"] * 3
    assert runs == [1]  # every request waited on ONE mint


async def test_a_forced_mint_never_joins_a_lookup_that_may_return_the_refused_token(gh):
    # While the warm-up holds a rule's lock, the non-blocking cache check reads "nothing", so a
    # plain request starts a shared call — which, once it gets the lock, may simply return the
    # still-cached token without minting. A 401 re-issue (force) that joined it would get back the
    # very token the upstream just refused. It must mint afresh instead (CodeRabbit on #58).
    rule = gh.module._Rule({"host": "api.github.com", "command": "never-run"})
    rule._value, rule._expires_at = "token OLD", time.monotonic() + 3600
    minted: list[str] = []

    def mint() -> str:
        minted.append("NEW")
        rule._value, rule._expires_at = "token NEW", time.monotonic() + 3600
        return "token NEW"

    rule._mint = mint
    rule._lock.acquire()  # the warm-up's mint, in progress
    try:
        plain = asyncio.ensure_future(rule.atoken())
        await asyncio.sleep(0.05)
        forced = asyncio.ensure_future(rule.atoken(force=True))
        await asyncio.sleep(0.05)
    finally:
        rule._lock.release()
    assert await asyncio.wait_for(plain, 5) == "token OLD"  # a plain lookup may reuse the cache
    assert await asyncio.wait_for(forced, 5) == "token NEW"  # a forced one never does
    assert minted == ["NEW"]


async def test_a_rule_turned_off_during_its_mint_injects_nothing(live, tmp_path, monkeypatch):
    # The request was judged before the switch went off, but nothing has left yet: the credential
    # must not go out under a posture that no longer allows it.
    minter = _counting_minter(tmp_path, "gh")
    _write_live(live.live, rules=[{"host": "api.github.com", "command": minter.command}])
    inj = live.Injector()
    release, _runs = _hold(inj.rules[0], monkeypatch)
    flow = _Flow("api.github.com")
    flow.request.headers["Authorization"] = "token x"
    pending = asyncio.ensure_future(inj.requestheaders(flow))
    await asyncio.sleep(0.05)

    _write_live(live.live, rules=[])
    release.set()
    await asyncio.wait_for(pending, 5)
    assert flow.request.headers["Authorization"] == "token x"
    assert not flow.metadata.get("egress_proxy_injected")


# ── a failed mint is remembered for a moment ────────────────────────────────────────────


def _mint_runs(minter) -> int:
    return int(minter.calls.read_text()) if minter.calls.exists() else 0


async def test_a_failed_mint_is_remembered_not_re_run_per_request(mint_failing, gh):
    inj = mint_failing.inj
    first, again = _unsent_flow(), _unsent_flow()
    await inj.requestheaders(first)
    assert first.response is not None
    assert _mint_runs(mint_failing.minter) == 1
    gh.logs.clear()

    await inj.requestheaders(again)
    # The same answer, from memory: the minter is not run again and nothing more is logged — a
    # client retrying its 502 would otherwise re-run (and re-log) a broken minter every time.
    assert again.response is not None and again.response.status_code == 502
    assert again.response.content == first.response.content
    assert _mint_runs(mint_failing.minter) == 1
    assert not [msg for _lvl, msg in gh.logs if "mint failed" in msg]


async def test_after_the_window_the_mint_is_tried_again(mint_failing, gh, monkeypatch):
    inj = mint_failing.inj
    await inj.requestheaders(_unsent_flow())
    mint_failing.minter.broken.unlink()
    monkeypatch.setattr(gh.module, "_MINT_FAILURE_MEMORY", 0.0)

    flow = _unsent_flow()
    await inj.requestheaders(flow)
    assert flow.response is None and flow.request.headers["Authorization"] == "token FAKE"
    assert _mint_runs(mint_failing.minter) == 2


async def test_a_successful_mint_clears_the_memory(mint_failing, gh, monkeypatch):
    inj = mint_failing.inj
    await inj.requestheaders(_unsent_flow())
    mint_failing.minter.broken.unlink()
    monkeypatch.setattr(gh.module, "_MINT_FAILURE_MEMORY", 0.0)
    await inj.requestheaders(_unsent_flow())  # mints, succeeds
    monkeypatch.setattr(gh.module, "_MINT_FAILURE_MEMORY", 3600.0)
    inj.rules[0].invalidate()  # the next request has to mint again…

    flow = _unsent_flow()
    await inj.requestheaders(flow)
    # …and isn't answered with the failure that came before the success.
    assert flow.response is None and flow.request.headers["Authorization"] == "token FAKE"
    assert _mint_runs(mint_failing.minter) == 3


async def test_dropping_a_refused_token_keeps_the_failure_remembered(mint_failing):
    # `invalidate` is what the 401 paths call to drop a token the upstream refused. It forgets the
    # VALUE; a failure is the minter's own recent answer, and forgetting it would bring back a
    # minter run per retried request.
    inj = mint_failing.inj
    await inj.requestheaders(_unsent_flow())
    inj.rules[0].invalidate()
    flow = _unsent_flow()
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 502
    assert _mint_runs(mint_failing.minter) == 1


async def test_a_401_re_mint_is_answered_from_a_remembered_failure(mint_failing, gh):
    # A token went out, then the minter broke and a later request recorded the failure. The first
    # request's 401 then needs a fresh token: the minter answered seconds ago, so it isn't re-run —
    # a revoked token draws one 401 per request still in flight with it, which would otherwise be
    # one minter run each.
    inj = mint_failing.inj
    mint_failing.minter.broken.unlink()
    sent = _Flow("api.github.com", status=401)
    await inj.requestheaders(sent)
    mint_failing.minter.broken.touch()
    inj.rules[0].invalidate()
    await inj.requestheaders(_unsent_flow())  # fails: remembered
    assert _mint_runs(mint_failing.minter) == 2

    await inj.response(sent)
    assert gh.requests == []
    assert sent.response is not None and sent.response.status_code == 502
    assert "after it refused the one this request carried" in sent.response.content.decode()
    assert _mint_runs(mint_failing.minter) == 2


async def test_capture_only_logs_everything_and_injects_nothing(gh, monkeypatch, tmp_path):
    # Empty INJECT_HOST/COMMAND (the `capture` axis with no injector): the addon rewrites nothing
    # but still logs every proxied request, so all egress is observable with no credential.
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "")
    monkeypatch.setenv("INJECT_COMMAND", "")
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    inj = gh.Injector()
    assert inj.injecting is False
    flow = _Flow("api.github.com")
    flow.request.headers["Authorization"] = "Bearer DUMMY"
    await inj.request(flow)
    assert flow.request.headers["Authorization"] == "Bearer DUMMY"  # untouched — no minting
    await inj.response(flow)
    entry = _last_log(log)
    assert entry["host"] == "api.github.com" and entry["status"] == 200
    assert entry["injected"] is False  # logged, never injected


async def test_error_response_captures_a_body_snippet(gh, monkeypatch, tmp_path):
    # On a 4xx the addon captures a truncated, single-lined body snippet so the Network Log shows
    # WHY it failed (e.g. an auth-token parse error), not just the code. 2xx bodies aren't captured.
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "")
    monkeypatch.setenv("INJECT_COMMAND", "")
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    inj = gh.Injector()
    body = b'{\n  "error": { "message": "Could not parse your authentication token." }\n}'
    await inj.response(_Flow("chatgpt.com", status=401, content=body))
    entry = _last_log(log)
    assert entry["status"] == 401
    assert "Could not parse your authentication token" in entry["error_body"]
    assert "\n" not in entry["error_body"]  # collapsed to one tidy line

    await inj.response(_Flow("chatgpt.com", status=200, content=b"hello"))
    assert "error_body" not in _last_log(log)  # success path carries no body snippet


def test_error_snippet_collapses_and_never_raises(gh):
    snip = gh.module._error_snippet
    assert snip(types.SimpleNamespace(content=b"  a\n  b  ")) == "a b"
    assert snip(types.SimpleNamespace(content=b"")) == ""  # empty body → no snippet

    class _Boom:  # a body that explodes when read must never break logging
        @property
        def content(self):
            raise RuntimeError("nope")

    assert snip(_Boom()) == ""


class _ClientHello:
    """A stand-in for mitmproxy's tls.ClientHelloData — the surface tls_clienthello touches:
    `.client_hello.sni` (the SNI) and the writable `.ignore_connection` (passthrough decision)."""

    def __init__(self, sni: str | None, client_id: str = "client-1") -> None:
        self.client_hello = types.SimpleNamespace(sni=sni)
        self.context = types.SimpleNamespace(client=types.SimpleNamespace(id=client_id))
        self.ignore_connection = False


def test_an_sni_that_disagrees_with_the_target_is_decrypted_not_tunnelled(
    gh, monkeypatch, tmp_path
):
    # A passthrough host's SNI on a connection to somewhere else: tunnelling it blind would take the
    # request hooks (and their destination checks) out of the loop, so it is decrypted instead.
    monkeypatch.setenv("INJECT_HOST", "")
    monkeypatch.setenv("INJECT_COMMAND", "")
    monkeypatch.setenv("CAPTURE_MODE", "full")
    monkeypatch.setenv("PASSTHROUGH_HOSTS", "trusted.example")
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()
    data = _ClientHello("trusted.example")
    data.context.server = types.SimpleNamespace(address=("elsewhere.example", 443))
    inj.tls_clienthello(data)
    assert data.ignore_connection is False
    agree = _ClientHello("trusted.example")
    agree.context.server = types.SimpleNamespace(address=("trusted.example", 443))
    inj.tls_clienthello(agree)
    assert agree.ignore_connection is True


def test_passthrough_blind_tunnels_and_logs_an_sni_row(gh, monkeypatch, tmp_path):
    # CAPTURE_MODE=passthrough, no injector: a TLS ClientHello for any host is NOT decrypted
    # (ignore_connection=True) and logged as an SNI-only `passthrough` row (no method/path/status).
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "")
    monkeypatch.setenv("INJECT_COMMAND", "")
    monkeypatch.setenv("CAPTURE_MODE", "passthrough")
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    inj = gh.Injector()
    data = _ClientHello("example.com")
    inj.tls_clienthello(data)
    assert data.ignore_connection is True  # blind-tunnel: real certs end-to-end, no decrypt
    entry = _last_log(log)
    assert entry["host"] == "example.com" and entry["passthrough"] is True
    assert entry["method"] == "" and entry["status"] == 0  # TLS hides method/path/status


def test_full_capture_decrypts_every_host(gh, monkeypatch, tmp_path):
    # CAPTURE_MODE=full: tls_clienthello does NOT ignore — mitmproxy terminates TLS so the
    # request/response hooks can log the decrypted request. Nothing logged at ClientHello time.
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "")
    monkeypatch.setenv("INJECT_COMMAND", "")
    monkeypatch.setenv("CAPTURE_MODE", "full")
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    inj = gh.Injector()
    data = _ClientHello("example.com")
    inj.tls_clienthello(data)
    assert data.ignore_connection is False  # decrypt it
    assert not log.exists()  # full-capture logs at response time, not at ClientHello


def test_injector_host_is_always_decrypted_even_in_passthrough(injector):
    # The injector host MUST be decrypted (we rewrite its Authorization), so it's never tunnelled —
    # even under passthrough. INJECT_HOST=api.github.com from the `injector` fixture.
    inj, _log = injector
    inj.capture_mode = "passthrough"
    data = _ClientHello("api.github.com")
    inj.tls_clienthello(data)
    assert data.ignore_connection is False  # decrypted so the header rewrite can happen


def test_injector_host_beats_an_explicit_passthrough_listing(injector):
    # Even when a consumer LISTS the keyless host under `[proxy] passthrough` (e.g. via a broad
    # @bundle), injection must win: no decrypt = no header rewrite = keyless silently broken.
    # The inject-host check runs BEFORE any passthrough match, whatever [proxy] says.
    inj, _log = injector
    inj.capture_mode = "full"
    inj.passthrough_hosts = ["api.github.com"]
    data = _ClientHello("api.github.com")
    inj.tls_clienthello(data)
    assert data.ignore_connection is False


def test_host_matches_wildcard_semantics(gh):
    m = gh.module._host_matches
    assert m("registry.npmjs.org", ["registry.npmjs.org"])  # exact
    assert m("a.foo.com", ["*.foo.com"])  # subdomain
    assert m("a.b.foo.com", ["*.foo.com"])  # nested subdomain
    assert not m(
        "foo.com", ["*.foo.com"]
    )  # bare domain NOT matched by *.foo.com (CC Web semantics)
    assert not m("evil.com", ["*.foo.com", "bar.com"])  # no match
    assert not m(None, ["*.foo.com"])  # no SNI/target → no match


def test_full_capture_passes_through_trusted_but_decrypts_the_rest(gh, monkeypatch, tmp_path):
    # capture=on (full): TRUSTED hosts (PASSTHROUGH_HOSTS) are blind-tunnelled + SNI-logged (fast,
    # not decrypted); everything else is decrypted (ignore_connection stays False → mitmproxy
    # terminates TLS and the request hooks log it). This is the "watch the unknowns" posture.
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "")
    monkeypatch.setenv("INJECT_COMMAND", "")
    monkeypatch.setenv("CAPTURE_MODE", "full")
    monkeypatch.setenv("PASSTHROUGH_HOSTS", "registry.npmjs.org,*.googleapis.com")
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    inj = gh.Injector()

    trusted_exact = _ClientHello("registry.npmjs.org")
    trusted_glob = _ClientHello("storage.googleapis.com")
    unknown = _ClientHello("evil.example.com")
    for d in (trusted_exact, trusted_glob, unknown):
        inj.tls_clienthello(d)

    assert trusted_exact.ignore_connection is True  # trusted exact → passthrough
    assert trusted_glob.ignore_connection is True  # trusted *.googleapis.com → passthrough
    assert unknown.ignore_connection is False  # untrusted under full → decrypt (scrutinise)
    # Only the two trusted hosts produced SNI passthrough rows; the unknown is logged later (on
    # response), not here, so it's absent from the clienthello-time rows.
    logged = {json.loads(line)["host"] for line in log.read_text().splitlines()}
    assert logged == {"registry.npmjs.org", "storage.googleapis.com"}


def test_rotation_uses_dated_backups_and_prunes_to_newest(gh, monkeypatch, tmp_path):
    # Rotation renames the live log to a DATED backup (<stem>.<UTC-stamp>.jsonl, not a single .1)
    # and prunes to the newest _LOG_BACKUPS — readable, timestamped, bounded history.
    log = tmp_path / "egress.jsonl"
    log.write_text("live\n")
    for ts in ("20200101T000000Z", "20210101T000000Z", "20220101T000000Z"):
        (tmp_path / f"egress.{ts}.jsonl").write_text("old\n")  # backups share the live log's stem
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    monkeypatch.setattr(gh.module, "_LOG_BACKUPS", 2)
    inj = gh.Injector()
    inj._rotate()  # rename live → fresh dated backup (stamped "now"), prune to newest 2
    backups = sorted(p.name for p in tmp_path.glob("egress.*.jsonl"))
    assert len(backups) == 2  # bounded to _LOG_BACKUPS
    assert "egress.20200101T000000Z.jsonl" not in backups  # oldest pruned
    assert "egress.20220101T000000Z.jsonl" in backups  # 2nd-newest kept
    assert not log.exists()  # the live file was rotated away (a fresh one is created on next write)


async def test_leaves_other_hosts_untouched(injector):
    inj, log = injector
    flow = _Flow("example.com")
    flow.request.headers["Authorization"] = "keep me"
    await inj.request(flow)
    assert flow.request.headers["Authorization"] == "keep me"  # not the target → no rewrite
    await inj.response(flow)
    assert _last_log(log)["injected"] is False


async def test_caches_the_token_within_ttl(injector, fake_minter):
    inj, _ = injector
    await inj.request(_Flow("api.github.com"))
    await inj.request(_Flow("api.github.com"))
    assert fake_minter.calls.read_text() == "1"  # minted once, reused (ttl=3600)


async def test_running_pre_mints_off_the_request_path(injector, fake_minter):
    # The `running` hook warms every rule's token in background threads, so a slow first mint
    # (e.g. `uv run --script` resolving a PEP 723 env cold) never stalls the event loop — and
    # the first real request reuses the warmed token instead of minting again.
    inj, _ = injector
    inj.running()
    for t in inj._warm_threads:
        t.join(timeout=10)
    assert fake_minter.calls.read_text() == "1"  # warmed at startup
    await inj.request(_Flow("api.github.com"))
    assert fake_minter.calls.read_text() == "1"  # request path reused the warm token


async def test_warm_up_mint_failure_stays_below_error(gh, monkeypatch, tmp_path, fake_minter):
    """A minter that fails during the startup warm-up must NOT log at ERROR — and must not take
    the healthy rules down with it.

    mitmproxy's ErrorCheck addon exits the process ("Error logged during startup, exiting...")
    when anything logs at ERROR while starting. So an inject rule whose credential is missing
    from host.env used to kill the WHOLE proxy — which the supervisor then respawns, forever —
    taking down egress for every host whose credential was perfectly fine, in every box on that
    checkout. Same invariant `requires` protects (a proxy that won't launch connection-refuses
    every box request): a missing credential degrades ONE host, never all egress. Two rules here,
    one broken and one working, so that "ONE host" half is asserted and not just implied.
    """
    boom = tmp_path / "boom.py"
    boom.write_text("import sys; sys.exit(1)\n")
    rules = [
        {"host": "api.github.com", "command": f"{sys.executable} {boom}"},
        {"host": "api.anthropic.com", "command": fake_minter.command},
    ]
    monkeypatch.setenv("INJECT_RULES", json.dumps(rules))
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()

    inj.running()
    for t in inj._warm_threads:
        t.join(timeout=10)

    warm = [(level, msg) for level, msg in gh.logs if "mint failed" in msg]
    assert warm, "the warm-up failure must still be REPORTED, just not at ERROR"
    assert {level for level, _ in warm} == {"warn"}, f"ERROR during startup exits mitmproxy: {warm}"

    # The healthy rule warmed straight through the broken one: its token is cached, so the first
    # real request is served from that cache instead of waiting for a mint.
    assert fake_minter.calls.read_text() == "1"
    ok = _Flow("api.anthropic.com")
    await inj.request(ok)
    assert ok.request.headers["Authorization"] == "token FAKE"
    assert fake_minter.calls.read_text() == "1"

    # The warm-up's failure is remembered: the first requests are answered with it, the minter
    # isn't re-run for them, and nothing more is logged — at ERROR or otherwise.
    gh.logs.clear()
    early = _Flow("api.github.com")
    early.response = None
    await inj.request(early)
    assert early.response is not None and early.response.status_code == 502
    assert not [msg for _lvl, msg in gh.logs if "mint failed" in msg]

    # The request path is not the startup window, so a failure there, once the memory has run
    # out, stays a loud ERROR.
    monkeypatch.setattr(gh.module, "_MINT_FAILURE_MEMORY", 0.0)
    await inj.request(_Flow("api.github.com"))
    assert {level for level, msg in gh.logs if "mint failed" in msg} == {"error"}


async def test_mint_failure_log_carries_the_minters_own_reason(tmp_path, monkeypatch, gh):
    """
    A mint failure must name the host and quote the minter's stderr.

    `CalledProcessError` stringifies to "returned non-zero exit status 1" and nothing else, so
    the log used to show only the exit status and a python -m command line — while the minter
    had written the actual diagnosis to the stderr `subprocess.run` captured and dropped. The
    box-side symptom is `gh` getting 401s with a healthy-looking `fy mode`, and this log line
    is the only witness.
    """
    boom = tmp_path / "boom.py"
    boom.write_text(
        "import sys\n"
        "print('SECRET-TOKEN-VALUE')\n"  # stdout is where a real minter returns the token
        "print('github_app_token: GitHub returned 404 — app not installed', file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    monkeypatch.setenv(
        "INJECT_RULES",
        json.dumps([{"host": "api.github.com", "command": f"{sys.executable} {boom}"}]),
    )
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()

    await inj.request(_Flow("api.github.com"))

    failures = [msg for level, msg in gh.logs if "mint failed" in msg]
    assert len(failures) == 1
    message = failures[0]
    assert "api.github.com" in message, "the log has to name the axis that broke"
    assert "app not installed" in message, "the minter's stderr is the diagnosis — don't drop it"
    assert "exit 1" in message
    # stdout is where the token comes back; it must never reach the log.
    assert "SECRET-TOKEN-VALUE" not in message


async def test_mint_failure_log_redacts_token_shaped_stderr(tmp_path, monkeypatch, gh):
    """
    stderr is diagnostic by contract, but a CRASHING minter doesn't honour contracts: a
    traceback can echo argv/env — or the half-minted credential itself — into stderr. The
    log keeps the prose of the diagnosis and the exit status, never an opaque token run.
    """
    boom = tmp_path / "boom.py"
    boom.write_text(
        "import sys\n"
        "print('mint blew up handling token ghs_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789', "
        "file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    monkeypatch.setenv(
        "INJECT_RULES",
        json.dumps([{"host": "api.github.com", "command": f"{sys.executable} {boom}"}]),
    )
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()

    await inj.request(_Flow("api.github.com"))

    failures = [msg for level, msg in gh.logs if "mint failed" in msg]
    assert len(failures) == 1
    message = failures[0]
    assert "ghs_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789" not in message
    assert "mint blew up handling token" in message, "the diagnosis prose must survive"
    assert "exit 1" in message, "exit-status context must survive redaction"


async def test_mint_failure_never_logs_minter_stdout(tmp_path, monkeypatch, gh):
    """Malformed minter output is reported by SHAPE — its stdout may be a half-written token."""
    leaky = tmp_path / "leaky.py"
    leaky.write_text("print('ghs_averyrealtokenvalue')\n")  # exit 0, but not the {value,ttl} JSON
    monkeypatch.setenv(
        "INJECT_RULES",
        json.dumps([{"host": "api.github.com", "command": f"{sys.executable} {leaky}"}]),
    )
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()

    await inj.request(_Flow("api.github.com"))

    failures = [msg for level, msg in gh.logs if "mint failed" in msg]
    assert len(failures) == 1
    assert "ghs_averyrealtokenvalue" not in failures[0]
    assert "not the expected JSON" in failures[0]


async def test_re_mints_and_re_issues_once_on_401(injector, gh):
    inj, log = injector
    flow = _Flow("api.github.com", status=401)
    flow.request.headers["Authorization"] = "Bearer DUMMY"
    await inj.response(flow)

    assert flow.metadata.get("egress_proxy_retried") is True
    # The 401 was re-issued upstream exactly once, carrying the FRESHLY minted token (not the dummy).
    assert len(gh.requests) == 1
    assert gh.requests[0]["headers"]["Authorization"] == "token FAKE"
    assert gh.requests[0]["verify"] is True  # TLS verification stays on (system trust by default)
    # The retried response (200) replaced the 401 and is what the client now receives.
    assert flow.response is not None and flow.response.status_code == 200
    # ...and the egress log records it as a replayed 200.
    entry = _last_log(log)
    assert entry["status"] == 200 and entry["replayed"] is True
    assert entry["injected"] is True  # by the re-issue alone: the first attempt carried the dummy

    # A flow already carrying the retry flag must NOT re-issue again (the loop guard).
    gh.requests.clear()
    retried = _Flow("api.github.com", status=401)
    retried.metadata["egress_proxy_retried"] = True
    await inj.response(retried)
    assert gh.requests == []


async def test_a_re_issue_that_cannot_run_hands_the_401_back_and_logs_it(injector, gh, monkeypatch):
    # An install without `requests`: the import raised out of the hook, so the request was missing
    # from the network log too.
    inj, log = injector
    monkeypatch.setitem(sys.modules, "requests", None)  # `import requests` raises ImportError
    flow = _Flow("api.github.com", status=401)
    await inj.response(flow)
    assert flow.response is not None and flow.response.status_code == 401
    assert _last_log(log)["status"] == 401
    assert any(lvl == "error" and "401 re-issue failed" in msg for lvl, msg in gh.logs)


async def test_a_401_on_a_streamed_upload_is_handed_back_not_re_issued(injector, gh):
    # Under stream_large_bodies a request body past the threshold goes upstream as it arrives and
    # mitmproxy keeps no copy (raw_content is None). Re-issuing would send an EMPTY body with a
    # fresh token — a silently truncated upload — so the 401 goes back to the client untouched.
    inj, log = injector
    flow = _Flow("api.github.com", status=401)
    flow.request.raw_content = None
    await inj.response(flow)

    assert gh.requests == []
    assert not flow.metadata.get("egress_proxy_retried")
    assert flow.response is not None and flow.response.status_code == 401
    assert _last_log(log)["status"] == 401


# ── a request the proxy answers, whose body mitmproxy has already chosen to stream ──────────
# `stream_large_bodies` marks a request with a declared length past the threshold for streaming
# BEFORE `requestheaders`, and mitmproxy refuses to stream a request the addon answered: it
# raised, left the stream waiting for headers, and crashed again on every DATA frame after it,
# each traceback carrying the frame's bytes (52k crashes, 10 GB of supervisor log, 2026-12-14).
# The addon patches that one mitmproxy method to send the answer and drop the body
# (`_answer_streamed_requests`, below against a fake of its shape; on the wire in
# test_proxy_wall_e2e.py). Where it can't — the stub here is such a mitmproxy — the request is
# reset instead, and its row says why.


def _upload(host: str, size: int = 64 << 20) -> _Flow:
    flow = _Flow(host, method="PUT", path="/v1/xorbs/default/abc")
    flow.response = None
    flow.request.headers["content-length"] = str(size)
    flow.request.stream = True  # mitmproxy's `stream_large_bodies`, decided before the hook
    return flow


async def test_a_refused_upload_mitmproxy_streams_is_reset_not_answered(walled, gh):
    inj, _, log = walled
    flow = _upload("evil.example.com")
    await inj.requestheaders(flow)

    assert flow.killed
    assert not flow.request.stream
    entry = _last_log(log)
    assert entry["host"] == "evil.example.com" and entry["blocked"] is True
    assert (entry["method"], entry["status"]) == ("PUT", 403)
    assert (
        "info",
        "egress_proxy: reset a PUT to evil.example.com the proxy answered (403): its body is too "
        "large to buffer, and mitmproxy can't stream a request it doesn't send. The egress log has "
        "its row.",
    ) in gh.logs


async def test_a_refused_request_with_a_body_mitmproxy_buffers_is_still_answered(walled):
    # Below the threshold (or with no body) mitmproxy buffers: the readable 403 goes back.
    inj, _, _ = walled
    flow = _upload("evil.example.com", size=1024)
    flow.request.stream = None
    await inj.requestheaders(flow)

    assert not flow.killed
    assert flow.response is not None and flow.response.status_code == 403


async def test_an_answer_the_response_hook_would_log_is_logged_when_its_upload_is_reset(
    mint_failing,
):
    # A failed mint's 502 is logged by `response`, which a reset request never reaches: the row
    # is written at the reset instead, so the egress log still shows the request and why.
    flow = _upload("api.github.com")
    flow.request.headers["Authorization"] = "token x"
    await mint_failing.inj.requestheaders(flow)

    assert flow.killed
    entry = _last_log(mint_failing.log)
    assert entry["host"] == "api.github.com" and entry["status"] == 502
    assert entry["mint_failed"] is True


async def test_an_upload_that_leaves_is_streamed_untouched(injector):
    # The common case: the proxy didn't answer, so mitmproxy streams it upstream as it chose.
    inj, _ = injector
    flow = _upload("api.github.com")
    await inj.requestheaders(flow)

    assert not flow.killed
    assert flow.response is None and flow.request.stream is True


async def test_with_mitmproxy_patched_the_answer_is_left_for_it_to_send(walled, gh, monkeypatch):
    monkeypatch.setattr(gh.module, "_STREAMED_ANSWER_MISSING", None)
    inj, _, log = walled
    flow = _upload("evil.example.com")
    await inj.requestheaders(flow)

    assert not flow.killed
    assert flow.response is not None and flow.response.status_code == 403
    assert _last_log(log)["blocked"] is True


def test_a_mitmproxy_the_patch_cant_apply_to_is_reported_at_start(walled, gh):
    # The stub mitmproxy has no HTTP layer: the fallback is in force, and the proxy says so.
    assert gh.module._STREAMED_ANSWER_MISSING
    inj, _, _ = walled
    inj.running()
    assert any(lvl == "warn" and "reset rather than answered" in msg for lvl, msg in gh.logs), (
        gh.logs
    )


class _End:
    """The end of a request's body, as an event the stream might still be handed."""


def _http_layer():
    """A fake of mitmproxy's HTTP layer, as much of it as the patch touches: an ``HttpStream``
    whose ``start_request_stream`` raises on an answered request, as mitmproxy 12's does."""

    class HttpStream:
        def __init__(self, response) -> None:
            self.flow = types.SimpleNamespace(
                response=response, request=types.SimpleNamespace(stream=True)
            )
            self.request_body_buf = bytearray(b"first chunk")
            self.client_state = self.server_state = None
            self.calls: list[str] = []

        def start_request_stream(self):
            if self.flow.response:
                raise NotImplementedError(
                    "Can't set a response and enable streaming at the same time."
                )
            yield "dial upstream"

        def send_response(self):
            self.calls.append("send_response")
            yield "response sent"

        def check_killed(self, emit_error_hook):
            return False
            yield  # a generator, like mitmproxy's

        def flow_done(self):
            self.calls.append("flow_done")
            yield from ()

        def state_done(self, event):
            yield from ()

    layers = types.SimpleNamespace(
        HttpStream=HttpStream, HttpResponseHeadersHook=lambda flow: ("responseheaders", flow)
    )
    return layers


def test_the_patch_sends_the_answer_and_drops_the_body(gh):
    layers = _http_layer()
    assert gh.module._answer_streamed_requests(layers) is None
    stream = layers.HttpStream(types.SimpleNamespace(status_code=403))

    out = list(stream.start_request_stream())
    assert out == [("responseheaders", stream.flow), "response sent"]
    assert stream.flow.request.stream is False and not stream.request_body_buf
    # The flow is done at once, so the response ends (END_STREAM over HTTP/2) without waiting for
    # the upload: a client that waits for the answer before sending the rest gets it.
    assert stream.calls == ["send_response", "flow_done"]

    # Whatever of the body still reaches the stream (mitmproxy hands it the buffer it had when it
    # chose to stream mid-body) is dropped, and finishes nothing twice.
    assert list(stream.client_state(object())) == []
    assert list(stream.client_state(_End())) == []
    assert stream.calls == ["send_response", "flow_done"]


def test_the_patch_leaves_a_request_with_no_answer_to_mitmproxy(gh):
    layers = _http_layer()
    gh.module._answer_streamed_requests(layers)
    stream = layers.HttpStream(None)
    assert list(stream.start_request_stream()) == ["dial upstream"]


def test_the_patch_applies_once(gh):
    layers = _http_layer()
    gh.module._answer_streamed_requests(layers)
    patched = layers.HttpStream.start_request_stream
    assert gh.module._answer_streamed_requests(layers) is None
    assert layers.HttpStream.start_request_stream is patched


def test_a_mitmproxy_whose_method_changed_is_left_alone(gh):
    layers = _http_layer()

    def start_request_stream(self):  # a release that answers it itself, or raises otherwise
        yield "something new"

    layers.HttpStream.start_request_stream = start_request_stream
    assert "changed" in gh.module._answer_streamed_requests(layers)
    assert layers.HttpStream.start_request_stream is start_request_stream


def test_a_mitmproxy_missing_a_method_the_patch_calls_is_left_alone(gh):
    layers = _http_layer()
    original = layers.HttpStream.start_request_stream
    del layers.HttpStream.flow_done
    assert "isn't the one this addon patches" in gh.module._answer_streamed_requests(layers)
    assert layers.HttpStream.start_request_stream is original


# ── responses are relayed as they arrive, except the ones the addon reads ─────────────────
# mitmproxy buffers a response body whole unless `flow.response.stream` is set by the time its
# headers are judged, and `stream_large_bodies` only flips that once 1 MiB has piled up — so a
# streamed model reply (`text/event-stream`, length unknown) reached the box all at once at its end.
# The addon reads a response body for two things only, both on an error: the 401 re-issue (which
# REPLACES the response, so its headers must not have gone yet) and the log's error snippet.


@pytest.mark.parametrize("status", [200, 204, 206, 301, 304])
@pytest.mark.parametrize("host", ["api.github.com", "example.com"])  # injected, merely decrypted
def test_a_response_the_addon_never_reads_is_relayed_as_it_arrives(injector, host, status):
    inj, _ = injector
    flow = _Flow(host, status=status)
    inj.responseheaders(flow)
    assert flow.response is not None and flow.response.stream is True


@pytest.mark.parametrize("status", [101, 401, 403, 429, 500, 502])
@pytest.mark.parametrize("host", ["api.github.com", "example.com"])
def test_a_response_the_addon_reads_stays_buffered(injector, host, status):
    # A 401 on an injected host is re-issued and replaced before the client sees a byte, and any
    # error's body feeds the log's snippet; a 1xx carries no body to stream.
    inj, _ = injector
    flow = _Flow(host, status=status)
    inj.responseheaders(flow)
    assert flow.response is not None and flow.response.stream is False


async def test_a_401_judged_at_its_headers_is_still_re_issued(injector, gh):
    # The whole path in order: headers judged, then the body, then the response hook's re-issue.
    inj, log = injector
    flow = _Flow("api.github.com", status=401)
    inj.responseheaders(flow)
    await inj.response(flow)
    assert len(gh.requests) == 1
    assert flow.response is not None and flow.response.status_code == 200
    assert _last_log(log)["replayed"] is True


async def test_an_error_body_still_reaches_the_log(injector):
    # A >= 400 stays buffered, so the snippet the log carries is still there to read.
    inj, log = injector
    flow = _Flow("example.com", status=429, content=b'{"error": "rate limited"}')
    inj.responseheaders(flow)
    await inj.response(flow)
    assert _last_log(log)["error_body"] == '{"error": "rate limited"}'


def test_drop_streaming_notice_but_keeps_the_rest(gh):
    """mitmproxy logs ``Streaming response from {host}.`` at INFO for every streamed response —
    now every success, so one line per request into the host log, which egress.jsonl already
    records. ``_DropStreamingNotice`` swallows that line and nothing else."""
    import logging

    filt = gh.module._DropStreamingNotice()

    def keeps(msg: str) -> bool:
        rec = logging.LogRecord("mitmproxy.proxy.server", logging.INFO, __file__, 0, msg, (), None)
        return filt.filter(rec)

    assert not keeps("Streaming response from api.anthropic.com.")
    assert keeps("Streaming request to api.anthropic.com.")  # still rare: an upload past 1 MiB
    assert keeps("error establishing server connection: timed out")


# ── the default-deny egress wall (DEFAULT_DENY + ALLOW_FILE) ──────────────────────────────


async def test_default_deny_answers_a_refused_https_connect_and_refuses_the_request(walled):
    # A host not in ALLOW_FILE: the proxy answers its CONNECT itself (no upstream dialled),
    # decrypts the tunnel without waiting on an upstream handshake, and refuses the request
    # inside — so the row names what was asked, not only `CONNECT host`.
    inj, allow, log = walled
    _write_allow(allow, ["good.example.com", "*.trusted.dev"])

    blocked = _Flow("evil.example.com", method="CONNECT", path="")
    blocked.response = None
    inj.http_connect(blocked)
    assert blocked.response is not None and blocked.response.status_code == 200
    assert "content-length" not in blocked.response.headers
    assert not log.exists()  # owed, not written: the request inside says more

    hello = _ClientHello("evil.example.com")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is False  # decrypted, never blind
    # Its ClientHello asks for the upstream (mitmproxy's eager strategy): refused, no row yet.
    assert _dial(inj, "evil.example.com") is not None
    assert not log.exists()

    request = _Flow("evil.example.com", method="POST", path="/v1/upload")
    request.request.headers["user-agent"] = "curl/8.5"
    request.response = None
    await inj.requestheaders(request)
    assert request.response is not None and request.response.status_code == 403
    assert b"fy allow add" in request.response.content  # the readable refusal, inside the tunnel
    entry = _last_log(log)
    assert entry["host"] == "evil.example.com" and entry["blocked"] is True
    assert entry["status"] == 403 and "mismatch" not in entry
    assert (entry["method"], entry["path"], entry["ua"]) == ("POST", "/v1/upload", "curl/8.5")

    inj.client_disconnected(blocked.client_conn)
    assert len(_rows(log)) == 1  # the CONNECT row was replaced, not added to
    assert _dial(inj, "evil.example.com") is not None  # and nothing can dial it

    for ok in ("good.example.com", "api.trusted.dev"):
        f = _Flow(ok)
        f.response = None  # an allowed host must NOT be short-circuited
        inj.http_connect(f)
        assert f.response is None  # tunnel proceeds (exact + glob both allowed), dialled eagerly
        assert _dial(inj, ok) is None


def test_a_refused_tunnel_with_no_request_logs_its_connect(walled):
    # A client that doesn't trust our CA fails the handshake; one that speaks raw TCP reaches the
    # dial, which is refused (quietly — every ClientHello asks for one too). Either way no
    # request was seen: the CONNECT row is written when the connection ends, once.
    inj, _allow, log = walled
    for client_id, ends in (("no-ca", "disconnect"), ("raw-tcp", "dial")):
        f = _Flow("evil.example.com", method="CONNECT", path="")
        f.client_conn = types.SimpleNamespace(id=client_id)
        f.request.headers["user-agent"] = "git/2.43"
        f.response = None
        inj.http_connect(f)
        if ends == "dial":
            assert _dial(inj, "evil.example.com", client_id=client_id) is not None
        inj.client_disconnected(f.client_conn)
        rows = [r for r in _rows(log) if r.get("ua") == "git/2.43"]
        assert len(rows) == (2 if ends == "dial" else 1), ends  # one per connection
        row = rows[-1]
        assert row["blocked"] is True and row["host"] == "evil.example.com"
        assert (row["method"], row["path"]) == ("CONNECT", "")


def test_a_dial_no_grant_covers_is_refused_whoever_asks(walled):
    # The backstop: `server_connect` sees every upstream connection mitmproxy opens. A host
    # granted on :443 dials on :443 only; a bare grant also covers cleartext :80; a port grant
    # that port. Anything else is cancelled and logged, even with no CONNECT behind it.
    inj, allow, log = walled
    _write_allow(allow, ["good.example.com", "db.example.com:5432"])
    assert _dial(inj, "good.example.com", 443) is None
    assert _dial(inj, "good.example.com", 80) is None
    assert _dial(inj, "db.example.com", 5432) is None
    for host, port in (
        ("good.example.com", 22),
        ("evil.example.com", 443),
        ("db.example.com", 443),
    ):
        assert _dial(inj, host, port, client_id=f"{host}:{port}") is not None, (host, port)
    assert _last_log(log)["host"] == "db.example.com" and _last_log(log)["blocked"] is True


def test_with_the_wall_observing_every_dial_goes_out(observing):
    inj, _allow, _log = observing
    assert _dial(inj, "anywhere.example.com", 22) is None


def test_a_host_grant_covers_443_only_and_the_blocked_row_names_the_port(walled):
    # CONNECT is a raw tunnel: mitmproxy relays whatever the client speaks through it, TLS or
    # not — so a bare `github.com` grant used to let `github.com:22` out, and with an SSH agent
    # forwarded into the box by an editor attach that is a push path. A host grant now means
    # :443; any other port is refused, logged WITH the port so the TUI can offer that grant.
    inj, allow, log = walled
    _write_allow(allow, ["github.com"])

    ssh = _Flow("github.com", port=22)
    inj.http_connect(ssh)
    assert ssh.response is not None and ssh.response.status_code == 403
    entry = _last_log(log)
    assert entry["host"] == "github.com:22" and entry["blocked"] is True

    https = _Flow("github.com", port=443)
    https.response = None
    inj.http_connect(https)
    assert https.response is None


def test_a_host_port_grant_opens_exactly_that_port(walled):
    # `fy allow add github.com:22` grants the tunnel on :22 and NOTHING else: not :443 for that
    # host (a port grant is not a host grant), and not :22 for another host. Globs carry a port
    # the same way (`*.internal.example:8443`).
    inj, allow, _log = walled
    _write_allow(allow, ["github.com:22", "*.internal.example:8443"])

    for host, port in (("github.com", 22), ("db.internal.example", 8443)):
        f = _Flow(host, port=port)
        f.response = None
        inj.http_connect(f)
        assert f.response is None, (host, port)

    github = _Flow("github.com", port=443)
    inj.http_connect(github)
    assert _answered(inj, github)  # :443 — answered, its requests refused inside
    for host, port in (("gitlab.com", 22), ("internal.example", 8443)):
        f = _Flow(host, port=port)
        inj.http_connect(f)
        assert f.response is not None and f.response.status_code == 403, (host, port)


def test_the_injector_host_exemption_is_443_only(gh, monkeypatch, tmp_path):
    # The injector host is exempt because the proxy must reach it to mint — over HTTPS. The
    # exemption must not double as a tunnel to any port on that host.
    allow = tmp_path / "allow-effective.json"
    _write_allow(allow, [])
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    monkeypatch.setenv("INJECT_COMMAND", "true")
    monkeypatch.setenv("DEFAULT_DENY", "1")
    monkeypatch.setenv("ALLOW_FILE", str(allow))
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()
    f = _Flow("api.github.com", port=22)
    inj.http_connect(f)
    assert f.response is not None and f.response.status_code == 403


async def test_plain_http_enforces_the_port_policy_too(walled):
    # `GET http://host:8080/` through the proxy is as much a tunnel past a host grant as a CONNECT
    # to :22 — so the request hook applies the same policy: a bare grant covers :80 (apt,
    # redirects) and :443 (a decrypted request), any other port needs `host:port`.
    inj, allow, log = walled
    _write_allow(allow, ["deb.debian.org", "internal.example:8080"])

    for host, port, scheme in (
        ("deb.debian.org", 80, "http"),
        ("deb.debian.org", 443, "https"),
        ("internal.example", 8080, "http"),
    ):
        f = _Flow(host, port=port, scheme=scheme)
        f.response = None
        await inj.request(f)
        assert f.response is None, (host, port)
    clear443 = _Flow("deb.debian.org", port=443, scheme="http")  # cleartext on :443 is not :443
    await inj.request(clear443)
    assert clear443.response is not None and clear443.response.status_code == 403
    assert _last_log(log)["host"] == "deb.debian.org:443"

    odd = _Flow("deb.debian.org", port=8080, scheme="http")
    await inj.request(odd)
    assert odd.response is not None and odd.response.status_code == 403
    assert _last_log(log)["host"] == "deb.debian.org:8080"
    default = _Flow("internal.example", port=80, scheme="http")  # a port grant is not a host grant
    await inj.request(default)
    assert default.response is not None and default.response.status_code == 403
    assert _last_log(log)["host"] == "internal.example"


async def test_the_injector_exemption_never_covers_cleartext(
    gh, monkeypatch, tmp_path, fake_minter
):
    # The injector host is exempt so the proxy can reach it to MINT — over HTTPS. A cleartext
    # request to it would carry the minted credential in the clear, so :80 is not exempt — and
    # neither is `http://host:443/`: the exemption is by SCHEME, not port.
    allow = tmp_path / "allow-effective.json"
    _write_allow(allow, [])
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    # A minter that works: a failed mint is answered by the proxy too (502), not let through.
    monkeypatch.setenv("INJECT_COMMAND", fake_minter.command)
    monkeypatch.setenv("DEFAULT_DENY", "1")
    monkeypatch.setenv("ALLOW_FILE", str(allow))
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()
    for port in (80, 443):
        plain = _Flow("api.github.com", port=port, scheme="http")
        await inj.request(plain)
        assert plain.response is not None and plain.response.status_code == 403, port
    tls = _Flow("api.github.com", port=443)
    tls.response = None
    await inj.request(tls)
    assert tls.response is None


async def test_no_credential_is_injected_or_reissued_on_cleartext(gh, monkeypatch, tmp_path):
    # With the host GRANTED for cleartext (so the wall lets it through) a cleartext request to
    # the target host must still get no token — not on the way out, not on a 401 re-issue — even
    # on :443 (which, in the clear, needs its own `host:443` grant to pass the wall at all).
    allow = tmp_path / "allow-effective.json"
    _write_allow(allow, ["api.github.com", "api.github.com:443"])
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    monkeypatch.setenv("INJECT_COMMAND", "printf tok")
    monkeypatch.setenv("DEFAULT_DENY", "1")
    monkeypatch.setenv("ALLOW_FILE", str(allow))
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()
    for port in (80, 443):
        f = _Flow("api.github.com", port=port, scheme="http")
        f.response = None
        await inj.request(f)
        assert f.response is None, port  # granted → not blocked…
        assert inj._rule_for(f) is None  # …but no rule applies: nothing injected
    tls = _Flow("api.github.com")
    assert inj._rule_for(tls) is not None


async def test_a_lone_rule_overwrites_a_box_held_credential(gh, monkeypatch, fake_minter, tmp_path):
    # A Copilot rule names the dummy but injects on every matching request: the proxy decides the
    # identity reaching the host. A stray in-box login (or an exchanged token a future CLI may
    # send) is overwritten with our token, not forwarded. A request carrying the dummy in any
    # scheme — or no credential at all — injects, and our own 401 re-issue still finds the rule.
    monkeypatch.setenv(
        "INJECT_RULES",
        json.dumps(
            [
                {
                    "host": "api.githubcopilot.com",
                    "command": fake_minter.command,
                    "header": "Authorization",
                    "value_prefix": "Bearer ",
                    "dummies": ["gho_foldyarddummy"],
                    "any_scheme": True,
                }
            ]
        ),
    )
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()
    assert len(inj.rules) == 1

    box_token = "Bearer tid=abc;exp=123;sku=bus"  # what a login/exchange in the box would send
    f = _Flow("api.githubcopilot.com", path="/v1/chat/completions")
    f.request.headers["Authorization"] = box_token
    assert inj._rule_for(f) is inj.rules[0]
    await inj.request(f)
    assert f.request.headers["Authorization"] == "Bearer token FAKE"
    assert f.metadata.get("egress_proxy_injected") is True

    for sent in ("gho_foldyarddummy", "Bearer gho_foldyarddummy", "token gho_foldyarddummy"):
        f = _Flow("api.githubcopilot.com", path="/v1/chat/completions")
        f.request.headers["Authorization"] = sent
        assert inj._rule_for(f) is inj.rules[0]
        await inj.request(f)
        assert f.request.headers["Authorization"] == "Bearer token FAKE"
        assert f.metadata.get("egress_proxy_injected") is True

    f = _Flow("api.githubcopilot.com", path="/v1/chat/completions")  # no credential at all
    assert inj._rule_for(f) is inj.rules[0]
    await inj.request(f)
    assert f.request.headers["Authorization"] == "Bearer token FAKE"

    f = _Flow("api.githubcopilot.com", path="/v1/chat/completions")  # a 401 re-issue
    f.request.headers["Authorization"] = "Bearer token FAKE"  # what apply() wrote
    f.metadata["egress_proxy_sent"] = {"h:authorization": "Bearer gho_foldyarddummy"}
    assert inj._rule_for(f) is inj.rules[0]  # the original dummy is still ours, not foreign


def test_default_deny_off_never_blocks(gh, monkeypatch, tmp_path):
    # No DEFAULT_DENY: http_connect is a no-op — back-compat for the pre-allowlist behaviour.
    monkeypatch.setenv("INJECT_HOST", "")
    monkeypatch.setenv("INJECT_COMMAND", "")
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()
    assert inj.default_deny is False
    f = _Flow("anything.example.com")
    f.response = None
    inj.http_connect(f)
    assert f.response is None


@pytest.fixture
def observing(gh, monkeypatch, tmp_path):
    """An Injector with the wall OBSERVING (no DEFAULT_DENY — `fy allow enforce off` or a learn
    window) but an ALLOW_FILE present, as the plugin always emits it. (Injector, allow, log)."""
    log = tmp_path / "egress.jsonl"
    allow = tmp_path / "allow-effective.json"
    _write_allow(allow, ["granted.example.com"], default_deny=False)
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    monkeypatch.setenv("INJECT_COMMAND", "true")
    monkeypatch.setenv("ALLOW_FILE", str(allow))
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    return gh.Injector(), allow, log


def _rows(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_observing_records_what_enforcing_would_refuse_and_refuses_nothing(observing):
    # The learn-mode signal: while the wall only observes, a CONNECT enforcement would refuse
    # goes through AND leaves a would_block row carrying the client's User-Agent — the same
    # policy check, so the learned set is exactly what enforcing needs (ports included).
    inj, _, log = observing
    f = _Flow("registry.npmjs.org")
    f.request.headers["user-agent"] = "npm/10.8.2 node/v22.4.0 linux arm64"
    f.response = None
    inj.http_connect(f)
    assert f.response is None  # nothing refused
    (row,) = _rows(log)
    assert row["host"] == "registry.npmjs.org" and row["would_block"] is True
    assert row["ua"].startswith("npm/10.8.2") and "blocked" not in row

    ssh = _Flow("github.com", port=22)  # another port is its own grant → keyed with the port
    ssh.response = None
    inj.http_connect(ssh)
    assert ssh.response is None and _rows(log)[-1]["host"] == "github.com:22"


def test_observing_skips_granted_and_injector_hosts(observing):
    # A granted host or the injector host would pass under enforcement — no would_block row.
    inj, _, log = observing
    for host in ("granted.example.com", "api.github.com"):
        f = _Flow(host)
        f.response = None
        inj.http_connect(f)
    assert _rows(log) == []


def test_would_block_rows_are_rate_limited_per_host(observing):
    # An install opens hundreds of connections to one registry; one row per host per window is
    # all the review needs, and anything more rotates the log away.
    inj, _, log = observing
    for _ in range(5):
        f = _Flow("pypi.org")
        f.response = None
        inj.http_connect(f)
    other = _Flow("files.pythonhosted.org")
    other.response = None
    inj.http_connect(other)
    assert [r["host"] for r in _rows(log)] == ["pypi.org", "files.pythonhosted.org"]


async def test_observing_records_cleartext_but_not_decrypted_https_twice(observing):
    # Cleartext never CONNECTs, so request() records it; a decrypted HTTPS request was already
    # recorded at its CONNECT and must not be recorded again per request.
    inj, _, log = observing
    await inj.request(_Flow("deb.debian.org", port=80, scheme="http"))
    await inj.request(_Flow("example.org"))  # https, not granted — CONNECT's job
    assert [r["host"] for r in _rows(log)] == ["deb.debian.org"]


def test_decrypted_rows_carry_the_user_agent(injector):
    inj, log = injector
    flow = _Flow("example.org", status=200)
    flow.request.headers["user-agent"] = "uv/0.8.0 " + "x" * 500
    inj._log_flow(flow)
    row = _last_log(log)
    assert row["ua"].startswith("uv/0.8.0") and len(row["ua"]) == 120  # capped, untrusted text


def test_default_deny_exempts_the_injector_host(gh, monkeypatch, tmp_path):
    # The injector host is ALWAYS reachable even with an empty allowlist — we must reach it to mint.
    allow = tmp_path / "allow-effective.json"
    _write_allow(allow, [])
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    monkeypatch.setenv("INJECT_COMMAND", "true")
    monkeypatch.setenv("DEFAULT_DENY", "1")
    monkeypatch.setenv("ALLOW_FILE", str(allow))
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()
    f = _Flow("api.github.com")
    f.response = None
    inj.http_connect(f)
    assert f.response is None  # exempt despite the empty allowlist


# ── decisions follow the destination, never the client's claim ───────────────────────────
# mitmproxy's `pretty_host` prefers the Host header / :authority, which the client writes freely;
# the connection goes to the CONNECT target. Judged on the claim, a request could pass the wall and
# carry an injected credential to a host that is neither. Mutations that must turn these red:
# `_destination` returning `pretty_host`; dropping the `_claim_mismatch` refusals; dropping the SNI
# check in `_rule_for`.


def test_a_connect_is_judged_on_its_target_not_its_host_header(gh, monkeypatch, tmp_path):
    allow = tmp_path / "allow-effective.json"
    _write_allow(allow, [])
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    monkeypatch.setenv("INJECT_COMMAND", "true")
    monkeypatch.setenv("DEFAULT_DENY", "1")
    monkeypatch.setenv("ALLOW_FILE", str(allow))
    monkeypatch.setenv("PROXY_LOG_FILE", str(log))
    inj = gh.Injector()
    f = _Flow("elsewhere.example", claimed="api.github.com")
    f.response = None
    inj.http_connect(f)
    assert f.response is not None and f.response.status_code == 403
    entry = _last_log(log)
    assert entry["host"] == "elsewhere.example" and entry["blocked"] is True
    assert entry["mismatch"] is True  # not the allowlist: the TUI must not offer a grant for it


# ── the liveness answer ───────────────────────────────────────────────────────────────────────
# The supervisor's probe asks the proxy for a reserved `.invalid` URL and needs an answer from the
# event loop itself: a bare TCP connect is completed by the kernel while the loop is stalled.
# Mutations that must turn these red: dropping the early return in `_on_request` (the wall refuses
# it, and logs a blocked row); dropping the `response` guard (a row per probe, every tick).


async def test_the_liveness_url_is_answered_by_the_proxy_and_never_logged(walled):
    inj, _allow, log = walled
    flow = _Flow("foldyard-liveness.invalid", path="/", port=80, scheme="http")
    flow.response = None
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 204
    await inj.request(flow)
    await inj.response(flow)
    assert not log.exists() or log.read_text() == ""  # nothing went anywhere, nothing to log


async def test_only_a_plain_get_is_the_liveness_answer(walled):
    # Any other shape of request to the name is an ordinary one: refused by the wall, and logged.
    inj, _allow, log = walled
    flow = _Flow("foldyard-liveness.invalid", method="POST", path="/", port=80, scheme="http")
    flow.response = None
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 403
    assert _last_log(log)["blocked"] is True


def test_the_addon_and_the_plugin_name_the_same_liveness_url(gh):
    # The addon can't import foldyard, so the name is written twice.
    from foldyard.plugins import proxy

    assert proxy.LIVENESS_URL == f"http://{gh.module._LIVENESS_HOST}/"


async def test_a_request_naming_another_host_is_refused_and_gets_no_credential(injector):
    # The wall is off here (observe-everything): the mismatch is refused regardless.
    inj, log = injector
    flow = _Flow("elsewhere.example", claimed="api.github.com")
    flow.request.headers["Authorization"] = "Bearer DUMMY"
    flow.response = None
    await inj.request(flow)
    assert flow.response is not None and flow.response.status_code == 403
    assert flow.request.headers["Authorization"] == "Bearer DUMMY"  # nothing minted onto it
    assert _last_log(log)["host"] == "elsewhere.example"


async def test_an_sni_naming_another_host_gets_no_credential(injector):
    inj, _log = injector
    flow = _Flow("api.github.com", sni="elsewhere.example")
    flow.request.headers["Authorization"] = "Bearer DUMMY"
    await inj.request(flow)
    assert flow.request.headers["Authorization"] == "Bearer DUMMY"


async def test_host_comparison_ignores_case_and_the_root_dot(injector):
    inj, _log = injector
    flow = _Flow("api.github.com", claimed="API.GitHub.com.", sni="api.github.com")
    flow.request.headers["Authorization"] = "Bearer DUMMY"
    flow.response = None
    await inj.request(flow)
    assert flow.response is None
    assert flow.request.headers["Authorization"] == "token FAKE"


async def test_default_deny_blocks_plain_http_in_the_request_hook(walled):
    # Cleartext HTTP never CONNECTs, so http_connect can't catch it — the wall also guards `request`.
    inj, _allow, log = walled
    f = _Flow("plain.example.com", method="POST", path="/upload?id=7", port=80, scheme="http")
    await inj.request(f)
    assert f.response is not None and f.response.status_code == 403
    assert f.metadata.get("egress_proxy_blocked") is True  # so `response` won't re-log it as a 403
    entry = _last_log(log)
    assert entry["host"] == "plain.example.com" and entry["blocked"] is True
    assert entry["method"] == "POST" and entry["path"] == "/upload?id=7"  # cleartext: all of it


async def test_a_refused_plain_http_request_is_logged_once(walled):
    # mitmproxy still runs `response` for the proxy's OWN 403: logging it there too would add a
    # second row that reads as the upstream refusing a request that never left the box
    inj, _allow, log = walled
    f = _Flow("plain.example.com")
    await inj.request(f)
    await inj.response(f)
    assert [r["host"] for r in _rows(log)] == ["plain.example.com"]
    assert _last_log(log)["blocked"] is True


def test_allow_grant_takes_effect_live_without_a_restart(walled):
    # The whole point of re-reading ALLOW_FILE per request (mtime-cached): a host-side `allow`
    # lands with NO daemon restart. Same Injector instance, blocked → granted → allowed.
    import os

    inj, allow, _log = walled
    first = _Flow("later.example.com")
    first.response = None
    inj.http_connect(first)
    assert first.response is not None  # blocked at first (empty allowlist)

    _write_allow(allow, ["later.example.com"])
    os.utime(allow, (inj._allow_mtime + 10, inj._allow_mtime + 10))  # force a fresh mtime

    second = _Flow("later.example.com")
    second.response = None
    inj.http_connect(second)
    assert second.response is None  # now allowed, without rebuilding the addon


def test_malformed_allow_file_fails_closed(gh, monkeypatch, tmp_path):
    # Fail toward MORE blocking: a corrupt ALLOW_FILE allows nothing extra (parse error ≠ open egress).
    allow = tmp_path / "allow-effective.json"
    allow.write_text("{ not valid json")
    monkeypatch.setenv("INJECT_HOST", "")
    monkeypatch.setenv("INJECT_COMMAND", "")
    monkeypatch.setenv("DEFAULT_DENY", "1")
    monkeypatch.setenv("ALLOW_FILE", str(allow))
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    inj = gh.Injector()
    f = _Flow("anything.example.com")
    f.response = None
    inj.http_connect(f)
    assert _walled(inj, f)  # corrupt file → still blocks


# ── the minter's environment is an ALLOWLIST, not an inheritance ───────────────────────


def test_minter_env_is_the_base_plus_declared_names_only(gh, monkeypatch):
    # mitmdump is a child of the supervisor, which merges ALL of host.env into its environment —
    # every axis's secret. A minter that inherited that got the whole credential set for the price
    # of one mint; the github minter has no business reading the Anthropic key.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-real")
    monkeypatch.setenv("GH_PEM_B64", "cGVt")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", "/Users/dev")
    env = gh.module._minter_env(("GH_PEM_B64",))
    assert env["GH_PEM_B64"] == "cGVt"
    assert env["PATH"] == "/usr/bin" and env["HOME"] == "/Users/dev"  # base: run + find configs
    assert "ANTHROPIC_API_KEY" not in env


def test_minter_env_passes_proxy_vars_through(gh, monkeypatch):
    # A minter on a Mac behind a mandatory egress proxy has no other way out, so the proxy vars are
    # part of the base (the github kind then decides which of them is OUR listener).
    monkeypatch.setenv("HTTPS_PROXY", "http://corp.example:3128")
    monkeypatch.setenv("no_proxy", "localhost")
    env = gh.module._minter_env(())
    assert env["HTTPS_PROXY"] == "http://corp.example:3128" and env["no_proxy"] == "localhost"


def test_mint_subprocess_really_cannot_see_undeclared_secrets(gh, monkeypatch, tmp_path):
    # End to end through the real _mint(): a minter that reports the GH_*/ANTHROPIC_* names it can
    # actually see. Proves the allowlist reaches the subprocess, not just the helper.
    script = tmp_path / "reporter.py"
    script.write_text(
        "import json, os\n"
        "seen = sorted(k for k in os.environ if k.startswith(('GH_', 'ANTHROPIC_')))\n"
        "print(json.dumps({'value': ','.join(seen), 'ttl': 60}))\n"
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-real")
    monkeypatch.setenv("GH_PEM_B64", "cGVt")
    monkeypatch.setenv("GH_APP_ID", "1234567")
    rule = gh.module._Rule(
        {
            "host": "api.github.com",
            "command": f"{sys.executable} {script}",
            "env": ["GH_APP_ID"],  # deliberately NOT GH_PEM_B64, to prove the allowlist bites
        }
    )
    assert rule.token() == "GH_APP_ID"


# ── trusted builds: a build the host started blind-tunnels, still walled ──────────────


def _marked(flow: _Flow, user: str = "fy-build", password: str | None = None) -> _Flow:
    """Mark a flow the way a build's proxy URL (`http://fy-build:<secret>@gw:port`) does: clients
    turn the URL's userinfo into a Basic Proxy-Authorization header on the CONNECT. No password:
    the bare marker (`fy-build:fy-build`)."""
    import base64

    token = base64.b64encode(f"{user}:{password or user}".encode()).decode()
    flow.request.headers["Proxy-Authorization"] = f"Basic {token}"
    return flow


_SECRET = "s3cret"  # a build's live secret, as the gate records it (hashed) for that one build


def _build(flow: _Flow) -> _Flow:
    """Mark a flow as a build the host started: the marker user with that build's live secret."""
    return _marked(flow, password=_SECRET)


@pytest.fixture
def building(walled, monkeypatch, tmp_path):
    """``walled`` while the host runs a build: its secret is live in BUILD_TOKENS_FILE. A fresh
    Injector, since the token file's path is read at construction."""
    inj, allow, log = walled
    tokens = tmp_path / "build-tokens.json"
    _write_tokens(tokens, _SECRET)
    monkeypatch.setenv("BUILD_TOKENS_FILE", str(tokens))
    return type(inj)(), allow, log


def test_build_marker_matches_the_plugins(gh):
    # The addon runs standalone under mitmdump (it can't import foldyard), so the marker is
    # duplicated — pinned equal here so the two can't drift apart.
    from foldyard.plugins import proxy

    assert gh.module._BUILD_TUNNEL_USER == proxy.BUILD_TUNNEL_USER


def test_a_builds_connect_is_blind_tunnelled_and_logged_as_a_build(building):
    # An image build has no proxy CA, so a decrypted host fails its TLS verify. Its CONNECT
    # carries the marker and its secret; the addon then tunnels that connection, not decrypts it.
    inj, allow, log = building
    _write_allow(allow, ["cdn.playwright.dev"])
    connect = _build(_Flow("cdn.playwright.dev"))
    connect.response = None
    inj.http_connect(connect)
    assert connect.response is None  # allowed

    hello = _ClientHello("cdn.playwright.dev")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is True  # real cert end to end: the build can verify it
    row = _last_log(log)
    assert row["passthrough"] is True and row["build"] is True


def test_a_build_never_opens_the_runtime_wall(building):
    # Being a build decides DECRYPTION (and build grants) only: an ungranted host is refused —
    # answered in the proxy and decrypted like the box's (build steps trust the CA), never dialled.
    inj, _allow, log = building
    connect = _build(_Flow("evil.example.com"))
    connect.request.headers["user-agent"] = "node"
    connect.response = None
    inj.http_connect(connect)
    assert _answered(inj, connect)
    hello = _ClientHello("evil.example.com")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is False  # decrypted, so a refused request names its path
    inj.client_disconnected(connect.client_conn)  # nothing inside was refused: the CONNECT's row
    row = _last_log(log)
    # Attributed to the build, with the tool: what `fy box build` reads back to offer the host.
    assert row["blocked"] is True and row["build"] is True and row["ua"] == "node"


def test_an_unmarked_refusal_is_not_attributed_to_a_build(walled):
    inj, _allow, log = walled
    connect = _Flow("evil.example.com")
    connect.response = None
    inj.http_connect(connect)
    inj.client_disconnected(connect.client_conn)
    assert _last_log(log)["blocked"] is True and "build" not in _last_log(log)


def test_the_bare_marker_is_decrypted_like_any_box_request(building):
    # The marker user is public: the box can put it in its own proxy URL, with any password.
    # Without a build's live secret it used to turn a decrypted, path-logged request into a
    # hostname-only tunnel row (seen live, 2026-10-04); now it is just another box request.
    inj, allow, log = building
    _write_allow(allow, ["example.com"])
    for i, password in enumerate((None, "guessed", "")):
        connect = _marked(_Flow("example.com"), password=password)
        connect.client_conn = types.SimpleNamespace(id=f"c{i}", sni=None)
        connect.response = None
        inj.http_connect(connect)
        assert connect.response is None  # allowed, as for any box request
        hello = _ClientHello("example.com", client_id=f"c{i}")
        inj.tls_clienthello(hello)
        assert hello.ignore_connection is False, password
    rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    assert not any(r.get("passthrough") for r in rows)


async def test_the_bare_marker_does_not_attribute_a_refusal_to_a_build(building):
    # The gate offers the operator what a BUILD was refused. A row the box could flag as a build
    # would put its own hosts in front of the operator, mid-build, as "allow … for builds?".
    inj, _allow, log = building
    connect = _marked(_Flow("evil.example.com"))
    connect.response = None
    inj.http_connect(connect)
    assert _walled(inj, connect)
    inj.client_disconnected(connect.client_conn)  # the CONNECT's row, owed until it ends
    assert "build" not in _last_log(log)
    plain = _marked(_Flow("deb.example.org", port=80, scheme="http"))
    plain.response = None
    await inj.request(plain)
    assert plain.response is not None and "build" not in _last_log(log)


def test_an_unmarked_connection_is_still_decrypted(walled):
    inj, allow, _log = walled
    _write_allow(allow, ["cdn.playwright.dev"])
    connect = _Flow("cdn.playwright.dev")
    connect.response = None
    inj.http_connect(connect)
    hello = _ClientHello("cdn.playwright.dev")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is False


def test_the_marker_is_per_connection(building):
    # Another client's connection to the same host is not tunnelled because a build's was.
    inj, allow, _log = building
    _write_allow(allow, ["cdn.playwright.dev"])
    connect = _build(_Flow("cdn.playwright.dev"))
    connect.response = None
    inj.http_connect(connect)
    other = _ClientHello("cdn.playwright.dev", client_id="client-2")
    inj.tls_clienthello(other)
    assert other.ignore_connection is False


def test_another_user_in_the_proxy_url_is_no_marker(building):
    inj, allow, _log = building
    _write_allow(allow, ["cdn.playwright.dev"])
    connect = _marked(_Flow("cdn.playwright.dev"), user="someone", password=_SECRET)
    connect.response = None
    inj.http_connect(connect)
    hello = _ClientHello("cdn.playwright.dev")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is False


def test_a_marked_connect_to_an_injector_host_is_still_decrypted(gh, monkeypatch, tmp_path):
    # The injector host is decrypted whatever else says otherwise (unchanged: ADR-0007).
    monkeypatch.setenv("INJECT_HOST", "api.github.com")
    monkeypatch.setenv("INJECT_COMMAND", "true")
    monkeypatch.setenv("PROXY_LOG_FILE", str(tmp_path / "egress.jsonl"))
    _write_tokens(tmp_path / "build-tokens.json", _SECRET)
    monkeypatch.setenv("BUILD_TOKENS_FILE", str(tmp_path / "build-tokens.json"))
    inj = gh.Injector()
    connect = _build(_Flow("api.github.com"))
    connect.response = None
    inj.http_connect(connect)
    hello = _ClientHello("api.github.com")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is False


def test_a_disconnected_builds_mark_is_forgotten(building):
    inj, allow, _log = building
    _write_allow(allow, ["cdn.playwright.dev"])
    connect = _build(_Flow("cdn.playwright.dev"))
    connect.response = None
    inj.http_connect(connect)
    inj.client_disconnected(connect.client_conn)
    hello = _ClientHello("cdn.playwright.dev")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is False


async def test_the_marker_header_is_not_forwarded_on_cleartext(building):
    # A cleartext request carries the Proxy-Authorization to the proxy, which would otherwise
    # pass it upstream: a build's secret, or a bare marker that isn't the upstream's business.
    inj, allow, _log = building
    _write_allow(allow, ["deb.debian.org"])
    for flow in (
        _build(_Flow("deb.debian.org", port=80, scheme="http")),
        _marked(_Flow("deb.debian.org", port=80, scheme="http")),
    ):
        flow.response = None
        await inj.request(flow)
        assert flow.response is None  # granted, not refused
        assert "Proxy-Authorization" not in flow.request.headers


async def test_a_refused_cleartext_build_request_is_attributed_too(building):
    # apt fetches over plain HTTP: its refusal must reach the build gate like a CONNECT's.
    inj, _allow, log = building
    flow = _build(_Flow("deb.example.org", port=80, scheme="http"))
    flow.response = None
    await inj.request(flow)
    assert flow.response is not None and flow.response.status_code == 403
    assert _last_log(log)["build"] is True


# ── the live settings file: posture changes without a restart ─────────────────────────


def _write_live(
    path: Path,
    rules=(),
    default_deny=False,
    passthrough=(),
    held=(),
    overlaps=(),
    push_hosts=None,
) -> None:
    """Write the live file the way the supervisor does: whole, then renamed into place."""
    tmp = path.with_suffix(".tmp")
    data = {"rules": list(rules), "default_deny": default_deny, "passthrough": list(passthrough)}
    if held:
        data["held"] = list(held)
    if overlaps:
        data["overlaps"] = list(overlaps)
    if push_hosts is not None:
        data["push_hosts"] = push_hosts
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


@pytest.fixture
def live(gh, monkeypatch, tmp_path):
    """An Injector configured by LIVE_FILE (+ HOST_ENV_FILE for secrets). Returns a namespace with
    the Injector factory, the live/host-env/allow/log paths."""
    paths = types.SimpleNamespace(
        live=tmp_path / "proxy-live.json",
        host_env=tmp_path / "host.env",
        allow=tmp_path / "allow-effective.json",
        log=tmp_path / "egress.jsonl",
    )
    _write_live(paths.live)
    paths.host_env.write_text("")
    _write_allow(paths.allow, [])
    # A stray legacy env must not leak into a live-configured proxy.
    monkeypatch.setenv("INJECT_HOST", "legacy.example.com")
    monkeypatch.setenv("INJECT_COMMAND", "should-be-ignored")
    monkeypatch.setenv("DEFAULT_DENY", "")
    monkeypatch.setenv("LIVE_FILE", str(paths.live))
    monkeypatch.setenv("HOST_ENV_FILE", str(paths.host_env))
    monkeypatch.setenv("ALLOW_FILE", str(paths.allow))
    monkeypatch.setenv("PROXY_LOG_FILE", str(paths.log))
    paths.Injector = gh.Injector
    paths.logs = gh.logs
    return paths


def _counting_minter(tmp_path: Path, name: str, value: str = "token FAKE", env_key: str = ""):
    """A minter that counts its runs and prints `value` (or, with env_key, that var's value)."""
    calls = tmp_path / f"{name}.calls"
    script = tmp_path / f"{name}.py"
    emit = f"os.environ.get({env_key!r}, 'MISSING')" if env_key else repr(value)
    script.write_text(
        "import json, os, pathlib\n"
        f"p = pathlib.Path({str(calls)!r})\n"
        "p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1))\n"
        f"print(json.dumps({{'value': {emit}, 'ttl': 3600}}))\n"
    )
    return types.SimpleNamespace(command=f"{sys.executable} {script}", calls=calls)


async def test_the_live_file_configures_the_rules_over_the_legacy_env(live, tmp_path):
    minter = _counting_minter(tmp_path, "gh")
    _write_live(live.live, rules=[{"host": "api.github.com", "command": minter.command}])
    inj = live.Injector()
    flow = _Flow("api.github.com")
    await inj.request(flow)
    assert flow.request.headers["Authorization"] == "token FAKE"
    assert inj.inject_hosts == {"api.github.com"}  # legacy.example.com never appears


async def test_a_rule_added_live_injects_without_a_new_process(live, tmp_path):
    gh_minter = _counting_minter(tmp_path, "gh")
    sanity = _counting_minter(tmp_path, "sanity", value="Bearer S")
    gh_rule = {"host": "api.github.com", "command": gh_minter.command}
    _write_live(live.live, rules=[gh_rule])
    inj = live.Injector()
    await inj.request(_Flow("api.github.com"))

    _write_live(live.live, rules=[gh_rule, {"host": "api.sanity.io", "command": sanity.command}])
    added = _Flow("api.sanity.io")
    await inj.request(added)
    assert added.request.headers["Authorization"] == "Bearer S"
    await inj.request(_Flow("api.github.com"))
    # The unchanged rule kept its cached token across the reload: the whole point is that a
    # posture change costs the rules that DIDN'T change nothing.
    assert gh_minter.calls.read_text() == "1"


async def test_a_rule_removed_live_stops_injecting_at_once(live, tmp_path):
    minter = _counting_minter(tmp_path, "gh")
    _write_live(live.live, rules=[{"host": "api.github.com", "command": minter.command}])
    inj = live.Injector()
    await inj.request(_Flow("api.github.com"))
    _write_live(live.live, rules=[])
    flow = _Flow("api.github.com")
    flow.request.headers["Authorization"] = "token DUMMY"
    await inj.request(flow)
    assert flow.request.headers["Authorization"] == "token DUMMY"  # revoked on the next request


def test_the_wall_switches_live(live):
    inj = live.Injector()
    open_ = _Flow("anywhere.example.com")
    open_.response = None
    inj.http_connect(open_)
    assert open_.response is None  # observing
    _write_live(live.live, default_deny=True)
    walled = _Flow("anywhere.example.com")
    walled.response = None
    inj.http_connect(walled)
    assert _walled(inj, walled)


def test_passthrough_changes_live(live):
    inj = live.Injector()
    hello = _ClientHello("files.example.com")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is False  # decrypted
    _write_live(live.live, passthrough=["*.example.com"])
    hello = _ClientHello("files.example.com", client_id="client-2")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is True  # tunnelled now


def test_a_missing_or_malformed_live_file_fails_closed(live):
    live.live.write_text("{ not json")
    inj = live.Injector()
    f = _Flow("anywhere.example.com")
    f.response = None
    inj.http_connect(f)
    assert _walled(inj, f)  # the wall, not open egress
    assert inj.injecting is False
    live.live.unlink()
    g = _Flow("anywhere.example.com", method="POST")
    g.client_conn = types.SimpleNamespace(id="client-2")
    g.response = None
    inj.http_connect(g)
    assert _walled(inj, g)


async def test_a_rules_secret_is_read_from_host_env_by_name(live, tmp_path, monkeypatch):
    # The proxy's own environment no longer carries host.env (the supervisor strips it), so the
    # addon reads the names its rules declare, and only those, from the file.
    monkeypatch.delenv("SANITY_TOKEN", raising=False)
    live.host_env.write_text("SANITY_TOKEN='from-host-env'\nOTHER=nope\n")
    minter = _counting_minter(tmp_path, "sanity", env_key="SANITY_TOKEN")
    rule = {"host": "api.sanity.io", "command": minter.command, "env": ["SANITY_TOKEN"]}
    _write_live(live.live, rules=[rule])
    inj = live.Injector()
    flow = _Flow("api.sanity.io")
    await inj.request(flow)
    assert flow.request.headers["Authorization"] == "from-host-env"


async def test_an_operator_exported_secret_wins_over_host_env(live, tmp_path, monkeypatch):
    monkeypatch.setenv("SANITY_TOKEN", "exported")
    live.host_env.write_text("SANITY_TOKEN=from-host-env\n")
    minter = _counting_minter(tmp_path, "sanity", env_key="SANITY_TOKEN")
    _write_live(
        live.live,
        rules=[{"host": "api.sanity.io", "command": minter.command, "env": ["SANITY_TOKEN"]}],
    )
    flow = _Flow("api.sanity.io")
    await live.Injector().request(flow)
    assert flow.request.headers["Authorization"] == "exported"


async def test_a_rotated_secret_drops_the_cached_token(live, tmp_path, monkeypatch):
    # Before: a rotation changed the daemon's env stamp and the restart dropped every cache. Now
    # the reload notices the value changed and rebuilds just that rule.
    monkeypatch.delenv("SANITY_TOKEN", raising=False)
    live.host_env.write_text("SANITY_TOKEN=one\n")
    minter = _counting_minter(tmp_path, "sanity", env_key="SANITY_TOKEN")
    _write_live(
        live.live,
        rules=[{"host": "api.sanity.io", "command": minter.command, "env": ["SANITY_TOKEN"]}],
    )
    inj = live.Injector()
    await inj.request(_Flow("api.sanity.io"))
    tmp = live.host_env.with_suffix(".tmp")
    tmp.write_text("SANITY_TOKEN=two\n")
    tmp.replace(live.host_env)
    flow = _Flow("api.sanity.io")
    await inj.request(flow)
    assert flow.request.headers["Authorization"] == "two"
    assert minter.calls.read_text() == "2"


def test_a_rule_added_live_is_warmed_below_error(live, tmp_path):
    # A reload is not the startup window, but a new rule's warm-up is still off the request path,
    # and a missing credential there is one host's problem: WARN, like the startup warm-up.
    inj = live.Injector()
    inj.running()
    boom = tmp_path / "boom.py"
    boom.write_text("import sys; sys.exit(1)\n")
    _write_live(
        live.live, rules=[{"host": "api.github.com", "command": f"{sys.executable} {boom}"}]
    )
    assert inj.refresh() is True
    for t in inj._warm_threads:
        t.join(timeout=10)
    assert {lvl for lvl, msg in live.logs if "mint failed" in msg} == {"warn"}
    assert any("reloaded" in msg for _lvl, msg in live.logs)  # the change is reported


def test_reloads_do_not_pile_up_warm_up_threads(live, tmp_path):
    # Every reload that brings a new or changed rule warms it on a thread of its own. The proxy
    # lives as long as the VM, through every posture change: a finished warm-up must not be kept
    # for the rest of its life, or each mode switch adds one that is never freed.
    minter = _counting_minter(tmp_path, "gh")
    inj = live.Injector()
    inj.running()
    for i in range(20):
        rule = {"host": "api.github.com", "command": minter.command, "path_prefix": f"/v{i}"}
        _write_live(live.live, rules=[rule])
        assert inj.refresh() is True
        for t in list(inj._warm_threads):
            t.join(timeout=10)
    assert len(inj._warm_threads) <= 1  # the last reload's, finished; none of the 19 before it


# ── narrowing closes what the new policy wouldn't allow ───────────────────────────────


class _Closer:
    """Stands in for mitmproxy's proxyserver addon: `connections[client.id]` → a handler whose
    `close_connection(handler.client)` records the close (the internal the addon relies on)."""

    def __init__(self) -> None:
        self.closed: list[str] = []
        self.connections: dict[str, object] = {}

    def track(self, client_id: str) -> None:
        closer = self
        client = types.SimpleNamespace(id=client_id)

        class _Handler:
            def __init__(self) -> None:
                self.client = client

            def close_connection(self, conn) -> None:
                closer.closed.append(conn.id)

        self.connections[client_id] = _Handler()


@pytest.fixture
def closer(gh, monkeypatch):
    c = _Closer()
    addons = types.SimpleNamespace(get=lambda name: c if name == "proxyserver" else None)
    monkeypatch.setattr(gh.module.ctx, "master", types.SimpleNamespace(addons=addons))
    return c


def _open(inj, closer: _Closer, host: str, client_id: str, *, marked: bool = False) -> bool:
    """CONNECT + ClientHello on one client connection, as mitmproxy delivers them; returns whether
    the connection was blind-tunnelled."""
    closer.track(client_id)
    connect = _Flow(host)
    connect.client_conn = types.SimpleNamespace(id=client_id)
    if marked:
        _build(connect)
    connect.response = None
    inj.http_connect(connect)
    assert connect.response is None, f"{host} refused at CONNECT"
    hello = _ClientHello(host, client_id=client_id)
    inj.tls_clienthello(hello)
    return hello.ignore_connection


def test_a_tunnel_whose_host_leaves_passthrough_is_closed(live, closer):
    _write_live(live.live, passthrough=["files.example.com", "keep.example.com"])
    inj = live.Injector()
    assert _open(inj, closer, "files.example.com", "c1") is True
    assert _open(inj, closer, "keep.example.com", "c2") is True
    _write_live(live.live, passthrough=["keep.example.com"])
    inj.refresh()
    # The first must reconnect to be decrypted; the second is untouched.
    assert closer.closed == ["c1"]


def test_the_wall_going_up_closes_what_it_would_refuse(live, closer):
    _write_allow(live.allow, ["granted.example.com"])
    _write_live(live.live, passthrough=["blind.example.com"])
    inj = live.Injector()
    _open(inj, closer, "blind.example.com", "blind")  # tunnelled, not granted
    _open(inj, closer, "seen.example.com", "seen")  # decrypted, not granted
    _open(inj, closer, "granted.example.com", "ok")
    _write_live(live.live, default_deny=True, passthrough=["blind.example.com"])
    inj.refresh()
    assert sorted(closer.closed) == ["blind", "seen"]


def test_a_revoked_grant_closes_its_open_tunnels(walled, closer):
    # Before, this was a gap: `fy allow remove` never restarted the proxy, so a revoked host kept
    # any tunnel it already had.
    inj, allow, _log = walled  # a legacy, env-configured Injector: allow changes still sweep
    _write_allow(allow, ["gone.example.com", "stays.example.com"])
    _open(inj, closer, "gone.example.com", "c1")
    _open(inj, closer, "stays.example.com", "c2")
    import os

    _write_allow(allow, ["stays.example.com"])
    os.utime(allow, (inj._allow_mtime + 10, inj._allow_mtime + 10))
    inj.refresh()
    assert closer.closed == ["c1"]


def test_a_new_injector_host_closes_its_blind_tunnel(live, closer, tmp_path):
    # An injector has to decrypt its host to rewrite the header; a tunnel opened before the rule
    # existed would carry the box's dummy credential upstream untouched.
    _write_live(live.live, passthrough=["api.sanity.io"])
    inj = live.Injector()
    assert _open(inj, closer, "api.sanity.io", "c1") is True
    minter = _counting_minter(tmp_path, "sanity")
    _write_live(
        live.live,
        rules=[{"host": "api.sanity.io", "command": minter.command}],
        passthrough=["api.sanity.io"],
    )
    inj.refresh()
    assert closer.closed == ["c1"]


def test_widening_closes_nothing(live, closer):
    inj = live.Injector()
    _open(inj, closer, "files.example.com", "c1")  # decrypted
    _write_live(live.live, passthrough=["files.example.com"])  # more trust, not less
    inj.refresh()
    _write_live(live.live, passthrough=["files.example.com"], default_deny=False)
    inj.refresh()
    assert closer.closed == []


def test_a_build_tunnel_survives_a_passthrough_change_while_still_allowed(
    live, closer, monkeypatch, tmp_path
):
    _write_tokens(tmp_path / "build-tokens.json", _SECRET)
    monkeypatch.setenv("BUILD_TOKENS_FILE", str(tmp_path / "build-tokens.json"))
    inj = live.Injector()
    assert _open(inj, closer, "cdn.example.com", "b1", marked=True) is True
    _write_live(live.live, passthrough=["other.example.com"])
    inj.refresh()
    assert closer.closed == []


def test_a_disconnected_connection_is_not_closed_again(live, closer):
    _write_live(live.live, passthrough=["files.example.com"])
    inj = live.Injector()
    _open(inj, closer, "files.example.com", "c1")
    inj.client_disconnected(types.SimpleNamespace(id="c1"))
    _write_live(live.live, passthrough=[])
    inj.refresh()
    assert closer.closed == []


def test_what_is_kept_per_connection_goes_with_the_connection(live, closer, monkeypatch, tmp_path):
    # One proxy carries every box's egress for as long as the VM runs: what it keeps per
    # connection (the sweep's table, a build's tunnel mark) must leave when the connection does,
    # or it grows with every connection ever made.
    _write_tokens(tmp_path / "build-tokens.json", _SECRET)
    monkeypatch.setenv("BUILD_TOKENS_FILE", str(tmp_path / "build-tokens.json"))
    _write_live(live.live, passthrough=["files.example.com"])
    inj = live.Injector()
    for i in range(50):
        _open(inj, closer, "files.example.com", f"c{i}", marked=i % 2 == 0)
    assert (len(inj._conns), len(inj._build_clients)) == (50, 25)
    for i in range(50):
        inj.client_disconnected(types.SimpleNamespace(id=f"c{i}"))
    assert (inj._conns, inj._build_clients) == ({}, set())


def test_a_close_that_fails_is_reported_not_raised(live, closer):
    _write_live(live.live, passthrough=["files.example.com"])
    inj = live.Injector()
    _open(inj, closer, "files.example.com", "c1")
    closer.connections.clear()  # mitmproxy no longer knows it (or its internals moved)
    _write_live(live.live, passthrough=[])
    assert inj.refresh() is True
    assert any("couldn't close" in msg for _lvl, msg in live.logs)


# ── injection happens on the HEADERS, before a streamed body goes upstream ─────────────


async def test_injection_happens_at_requestheaders(injector):
    # With stream_large_bodies set, mitmproxy forwards a big request's headers + body as they
    # arrive and fires `request` only after the body has gone — too late to rewrite a header.
    # A long Claude conversation (>1 MiB) reached Anthropic with the box's dummy token: 401
    # "OAuth access token is invalid". `requestheaders` fires first, for every request.
    inj, _ = injector
    flow = _Flow("api.github.com")
    flow.request.headers["Authorization"] = "token DUMMY"
    await inj.requestheaders(flow)
    assert flow.request.headers["Authorization"] == "token FAKE"


async def test_the_request_hook_after_requestheaders_does_nothing_twice(walled):
    # Both hooks fire for a buffered request; the work (and its log row) happens once.
    inj, _allow, log = walled
    flow = _Flow("plain.example.com", port=80, scheme="http")
    flow.response = None
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 403
    await inj.request(flow)
    assert sum(1 for line in log.read_text().splitlines() if '"blocked": true' in line) == 1


# ── CodeRabbit on #31: would-block state, streamed 401s, tokens in logged paths ─────────


async def test_a_streamed_401_still_drops_the_rejected_token(injector, fake_minter):
    # The body is gone so the request can't be re-issued, but the token the upstream just refused
    # must not be served to the next request for the rest of its TTL.
    inj, _ = injector
    await inj.request(_Flow("api.github.com"))
    assert fake_minter.calls.read_text() == "1"
    flow = _Flow("api.github.com", status=401)
    flow.request.raw_content = None
    await inj.response(flow)
    await inj.request(_Flow("api.github.com"))
    assert fake_minter.calls.read_text() == "2"  # re-minted, not the cached reject


async def test_a_query_param_credential_never_reaches_the_log(qp_injector):
    # The injector writes the minted value into the URL; the log keeps the path (ADR-0029) but
    # not the credential in it. Other parameters stay readable.
    inj, log = qp_injector
    flow = _Flow("truenas.example.ts.net", path="/mcp/stream?userToken=sk-live-secret&x=1")
    await inj.response(flow)
    logged = _last_log(log)["path"]
    assert "sk-live-secret" not in logged
    assert "userToken=‹redacted›" in logged and "x=1" in logged


def test_the_would_block_map_is_bounded(observing, gh, monkeypatch):
    # One entry per distinct refused host, never expired: generated hostnames grew it for ever.
    inj, _allow, _log = observing
    monkeypatch.setattr(gh.module, "_WOULD_BLOCK_MAX", 3)
    for i in range(10):
        f = _Flow(f"h{i}.example.com")
        f.response = None
        inj.http_connect(f)
    assert len(inj._would_block_seen) <= 3


def test_a_new_learn_window_resets_the_would_block_limit(live):
    # A host recorded just before a new window, and seen again inside it, must get a row IN the
    # window, or the window's review never shows it.
    inj = live.Injector()
    first = _Flow("new.example.com")
    first.response = None
    inj.http_connect(first)
    _write_live(live.live)  # same settings, re-written: no reset
    again = _Flow("new.example.com")
    again.response = None
    inj.http_connect(again)
    rows = [
        r
        for r in (json.loads(x) for x in live.log.read_text().splitlines())
        if r.get("would_block")
    ]
    assert len(rows) == 1
    tmp = live.live.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            {
                "rules": [],
                "default_deny": False,
                "passthrough": [],
                "observing_since": "2026-09-23T18:00:00+00:00",
            }
        )
    )
    tmp.replace(live.live)
    third = _Flow("new.example.com")
    third.response = None
    inj.http_connect(third)
    rows = [
        r
        for r in (json.loads(x) for x in live.log.read_text().splitlines())
        if r.get("would_block")
    ]
    assert len(rows) == 2


# ── build-scoped grants: only a build the host started can use them ─────────────────────


def _write_tokens(path: Path, *secrets: str, expired: bool = False) -> None:
    import hashlib
    from datetime import UTC, datetime, timedelta

    when = datetime.now(UTC) + timedelta(hours=-1 if expired else 1)
    tokens = {hashlib.sha256(t.encode()).hexdigest(): when.isoformat() for t in secrets}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"tokens": tokens}))
    tmp.replace(path)


@pytest.fixture
def build_walled(walled, monkeypatch, tmp_path):
    """The walled Injector with a build-only grant for cdn.example.com and a live build secret."""
    _inj, allow, log = walled  # a fresh Injector per test reads the files below
    tokens = tmp_path / "build-tokens.json"
    _write_tokens(tokens, _SECRET)
    monkeypatch.setenv("BUILD_TOKENS_FILE", str(tokens))
    allow.write_text(
        json.dumps({"default_deny": True, "allow": [], "build_allow": ["cdn.example.com"]})
    )
    return types.SimpleNamespace(tokens=tokens, allow=allow, log=log)


def _connect(inj, host: str, **mark) -> _Flow:
    flow = _Flow(host)
    if mark:
        _marked(flow, **mark)
    flow.response = None
    inj.http_connect(flow)
    return flow


def _refused(inj, flow: _Flow) -> bool:
    """The wall holds it: refused at CONNECT, or answered in the proxy with nothing dialled."""
    return _walled(inj, flow)


def test_a_build_with_its_secret_reaches_a_build_only_host(gh, build_walled):
    inj = gh.Injector()
    assert _connect(inj, "cdn.example.com", password="s3cret").response is None
    hello = _ClientHello("cdn.example.com")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is True  # and it is tunnelled, as any build is


def test_a_build_only_grant_dials_for_that_build_alone(gh, build_walled):
    # The backstop knows a build by its connection: the tunnel its CONNECT opened, or the
    # cleartext request it was let through on. Another connection asking for the same host
    # (the box's) is refused the dial.
    inj = gh.Injector()
    tunnel = _connect(inj, "cdn.example.com", password=_SECRET)
    assert tunnel.response is None  # allowed, dialled eagerly
    assert _dial(inj, "cdn.example.com") is None
    assert _dial(inj, "cdn.example.com", client_id="the-box") is not None


async def test_a_builds_cleartext_request_dials_on_its_build_grant(gh, build_walled):
    inj = gh.Injector()
    flow = _marked(_Flow("cdn.example.com", port=80, scheme="http"), password=_SECRET)
    flow.client_conn = types.SimpleNamespace(id="apt")
    flow.response = None
    await inj.request(flow)
    assert flow.response is None  # let through on the build grant
    assert _dial(inj, "cdn.example.com", 80, client_id="apt") is None
    assert _dial(inj, "cdn.example.com", 80, client_id="the-box") is not None
    inj.client_disconnected(flow.client_conn)
    assert _dial(inj, "cdn.example.com", 80, client_id="apt") is not None  # forgotten


def test_the_box_cannot_reach_a_build_only_host(gh, build_walled):
    inj = gh.Injector()
    assert _answered(inj, _connect(inj, "cdn.example.com"))  # unmarked: answered, never dialled
    # The bare marker is public — anyone, the box included, can present it.
    assert _refused(inj, _connect(inj, "cdn.example.com", user="fy-build"))
    assert _refused(inj, _connect(inj, "cdn.example.com", password="guessed"))


def test_an_expired_or_revoked_secret_unlocks_nothing(gh, build_walled):
    _write_tokens(build_walled.tokens, "s3cret", expired=True)
    inj = gh.Injector()
    assert _refused(inj, _connect(inj, "cdn.example.com", password="s3cret"))
    _write_tokens(build_walled.tokens)  # revoked when the build ended
    assert _refused(inj, _connect(inj, "cdn.example.com", password="s3cret"))


async def test_a_cleartext_build_request_uses_build_grants_too(gh, build_walled):
    inj = gh.Injector()
    ok = _marked(_Flow("cdn.example.com", port=80, scheme="http"), password="s3cret")
    ok.response = None
    await inj.request(ok)
    assert ok.response is None and "Proxy-Authorization" not in ok.request.headers
    bare = _Flow("cdn.example.com", port=80, scheme="http")
    bare.response = None
    await inj.request(bare)
    assert bare.response is not None and bare.response.status_code == 403


def test_a_revoked_build_grant_closes_the_builds_tunnel(gh, build_walled, closer):
    import os

    inj = gh.Injector()
    closer.track("b1")
    flow = _Flow("cdn.example.com")
    flow.client_conn = types.SimpleNamespace(id="b1")
    _marked(flow, password="s3cret")
    flow.response = None
    inj.http_connect(flow)
    assert flow.response is None
    build_walled.allow.write_text(
        json.dumps({"default_deny": True, "allow": [], "build_allow": []})
    )
    os.utime(build_walled.allow, (inj._allow_mtime + 10, inj._allow_mtime + 10))
    inj.refresh()
    assert closer.closed == ["b1"]


def test_a_box_connection_is_closed_when_only_a_build_grant_still_covers_it(
    gh, build_walled, closer
):
    # The sweep re-judges a box connection on runtime grants alone: a build grant covering the
    # same host keeps only a build's tunnel open.
    import os

    build_walled.allow.write_text(
        json.dumps(
            {"default_deny": True, "allow": ["cdn.example.com"], "build_allow": ["cdn.example.com"]}
        )
    )
    inj = gh.Injector()
    closer.track("box1")
    flow = _Flow("cdn.example.com")
    flow.client_conn = types.SimpleNamespace(id="box1")
    _marked(flow)  # the bare marker: still the box
    flow.response = None
    inj.http_connect(flow)
    assert flow.response is None
    build_walled.allow.write_text(
        json.dumps({"default_deny": True, "allow": [], "build_allow": ["cdn.example.com"]})
    )
    os.utime(build_walled.allow, (inj._allow_mtime + 10, inj._allow_mtime + 10))
    inj.refresh()
    assert closer.closed == ["box1"]


# ── CodeRabbit, second pass: derived defaults, redaction by what was injected ────────────


async def test_a_rules_derived_default_reaches_the_running_proxy(live, tmp_path, monkeypatch):
    # A plugin may derive a rule's non-secret input from committed config (env_defaults — the old
    # github plugin's GH_APP_ID was one). The proxy used to get them by restarting on the mode
    # change; it no longer restarts, so the live file carries them.
    monkeypatch.delenv("GH_APP_ID", raising=False)
    minter = _counting_minter(tmp_path, "gh", env_key="GH_APP_ID")
    rule = {"host": "api.github.com", "command": minter.command, "env": ["GH_APP_ID"]}
    tmp = live.live.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            {
                "rules": [rule],
                "default_deny": False,
                "passthrough": [],
                "defaults": {"GH_APP_ID": "123"},
            }
        )
    )
    tmp.replace(live.live)
    flow = _Flow("api.github.com")
    await live.Injector().request(flow)
    assert flow.request.headers["Authorization"] == "123"


async def test_a_derived_default_never_beats_host_env_or_an_export(live, tmp_path, monkeypatch):
    monkeypatch.delenv("GH_APP_ID", raising=False)
    live.host_env.write_text("GH_APP_ID=from-host-env\n")
    minter = _counting_minter(tmp_path, "gh", env_key="GH_APP_ID")
    rule = {"host": "api.github.com", "command": minter.command, "env": ["GH_APP_ID"]}
    tmp = live.live.with_suffix(".tmp")
    tmp.write_text(json.dumps({"rules": [rule], "defaults": {"GH_APP_ID": "derived"}}))
    tmp.replace(live.live)
    flow = _Flow("api.github.com")
    await live.Injector().request(flow)
    assert flow.request.headers["Authorization"] == "from-host-env"


async def test_redaction_follows_what_was_injected_not_the_current_rules(live, tmp_path):
    # The rule set can change between the request and its response (the live file is re-read
    # per hook). The token already in the URL must still be redacted from the log.
    minter = _counting_minter(tmp_path, "svc", value="sk-live-secret")
    rule = {"host": "svc.example.com", "command": minter.command, "query_param": "userToken"}
    _write_live(live.live, rules=[rule])
    inj = live.Injector()
    flow = _Flow("svc.example.com", path="/mcp?x=1")
    await inj.request(flow)
    flow.request.path = "/mcp?x=1&userToken=sk-live-secret"  # what mitmproxy's query write does
    _write_live(live.live, rules=[])  # the rule goes away while the request is in flight
    inj.refresh()  # the addon's one-second poll lands before the response does
    await inj.response(flow)
    assert "sk-live-secret" not in _last_log(live.log)["path"]


def test_an_encoded_query_key_is_redacted_too(gh):
    # mitmproxy writes `auth[token]` as `auth%5Btoken%5D`; the comparison must see through that.
    redact = gh.module._redact_param
    assert (
        redact("/x?auth%5Btoken%5D=sk-secret&y=1", "auth[token]")
        == "/x?auth%5Btoken%5D=‹redacted›&y=1"
    )
    assert redact("/x?auth+token=sk-secret", "auth token") == "/x?auth+token=‹redacted›"


# ── a keyless credential at rest: the proxy answers for it ─────────────────────────────────
# With `claude=off` the box still carries its dummy token (baked whenever keyless is configured),
# and with no rule the proxy used to forward it — so the only word the user got was Anthropic's
# "401 OAuth access token is invalid", which names neither the mode nor the fix (2026-09-26). A
# `held` entry makes the proxy answer a request carrying the DUMMY itself: nothing goes upstream,
# and the message the agent shows is the one that says what to do.

_HELD_BODY = json.dumps(
    {
        "type": "error",
        "error": {"type": "authentication_error", "message": "run `fy mode claude=on`"},
    }
)
_HELD = {
    "host": "api.anthropic.com",
    "header": "authorization",
    "dummy": "Bearer sk-ant-oat-dummy",
    "axis": "claude",
    "body": _HELD_BODY,
}


def _dummy_flow(host: str = "api.anthropic.com", value: str = "Bearer sk-ant-oat-dummy", **kw):
    flow = _Flow(host, method="POST", path="/v1/messages", **kw)
    flow.response = None  # nothing upstream has answered yet
    flow.request.headers["authorization"] = value
    return flow


async def test_a_held_credentials_dummy_is_answered_by_the_proxy_not_forwarded(live):
    _write_live(live.live, held=[_HELD])
    inj = live.Injector()
    flow = _dummy_flow()
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 401
    assert json.loads(flow.response.content) == json.loads(_HELD_BODY)  # the provider's shape
    assert flow.response.headers["content-type"] == "application/json"
    row = _last_log(live.log)
    assert row["host"] == "api.anthropic.com" and row["status"] == 401
    assert row["held"] == "claude"
    assert not row.get("blocked")  # not an allowlist refusal: granting the host is not the fix


async def test_a_held_answer_is_judged_on_the_destination_not_the_host_header(live):
    # Merged with the destination fix (the held path came later, keyed on `pretty_host`): a request
    # SENT elsewhere that merely names the held host is the claim mismatch every other path refuses
    # (403), not a held answer. Mutation that must turn this red: `_held_for` matching on
    # `pretty_host`, with the held answer ahead of the mismatch refusal in `_on_request`.
    _write_live(live.live, held=[_HELD])
    inj = live.Injector()
    flow = _dummy_flow("elsewhere.example", claimed="api.anthropic.com")
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 403
    row = _last_log(live.log)
    assert row["host"] == "elsewhere.example" and row["blocked"] is True
    assert "held" not in row


async def test_a_held_answer_is_logged_once(live):
    # mitmproxy runs `response` for the proxy's own answer too; logging it there would add a
    # second row that looks like an upstream 401.
    _write_live(live.live, held=[_HELD])
    inj = live.Injector()
    flow = _dummy_flow()
    await inj.requestheaders(flow)
    await inj.response(flow)
    assert len(live.log.read_text().splitlines()) == 1


async def test_only_the_dummy_is_held(live):
    # Anything else the box sends to that host is none of this mechanism's business: a real
    # credential (a manual in-box login) goes on to the wall like any other request.
    _write_live(live.live, held=[_HELD])
    inj = live.Injector()
    flow = _dummy_flow(value="Bearer sk-ant-oat01-a-real-login")
    await inj.requestheaders(flow)
    assert flow.response is None  # observing: forwarded untouched


async def test_a_held_entry_scoped_to_a_path_only_answers_there(live):
    held = {**_HELD, "host": "chatgpt.com", "path_prefix": "/backend-api/codex"}
    _write_live(live.live, held=[held])
    inj = live.Injector()
    elsewhere = _dummy_flow(host="chatgpt.com")
    elsewhere.request.path = "/backend-api/other"
    await inj.requestheaders(elsewhere)
    assert elsewhere.response is None
    scoped = _dummy_flow(host="chatgpt.com")
    scoped.request.path = "/backend-api/codex/responses"
    await inj.requestheaders(scoped)
    assert scoped.response is not None and scoped.response.status_code == 401


async def test_a_held_host_is_never_answered_in_the_clear(live):
    _write_live(live.live, held=[_HELD])
    inj = live.Injector()
    flow = _dummy_flow(scheme="http", port=80)
    await inj.requestheaders(flow)
    assert not (flow.response is not None and flow.response.status_code == 401)


async def test_the_wall_lets_a_held_host_connect_so_the_proxy_can_answer(live):
    # Under enforcement an ungranted api.anthropic.com was refused at CONNECT — a 403 telling the
    # user to grant a host the injector exempts anyway, which is the wrong fix. The CONNECT goes
    # through and is decrypted, whatever passthrough says, so the dummy can be answered.
    _write_live(live.live, held=[_HELD], default_deny=True, passthrough=["*.anthropic.com"])
    inj = live.Injector()
    connect = _Flow("api.anthropic.com")
    connect.response = None
    inj.http_connect(connect)
    # Answered in the proxy: the host is not granted, so not even the CONNECT dials it.
    assert _answered(inj, connect)
    hello = _ClientHello("api.anthropic.com")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is False
    flow = _dummy_flow()
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 401
    inj.client_disconnected(connect.client_conn)
    assert not any(r.get("blocked") for r in _rows(live.log))  # held is no refusal


async def test_a_held_host_opens_nothing_but_the_answer(live):
    # The CONNECT exemption is not a grant: anything but the dummy is refused like any ungranted
    # host, and a port other than 443 is refused at CONNECT.
    _write_live(live.live, held=[_HELD], default_deny=True)
    inj = live.Injector()
    flow = _dummy_flow(value="Bearer something-else")
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 403
    other_port = _Flow("api.anthropic.com", port=8443)
    other_port.response = None
    inj.http_connect(other_port)
    assert other_port.response is not None and other_port.response.status_code == 403


def test_a_reload_keeps_an_open_held_connection(live):
    _write_live(live.live, held=[_HELD], default_deny=True)
    inj = live.Injector()
    connect = _Flow("api.anthropic.com")
    connect.response = None
    inj.http_connect(connect)
    _write_live(live.live, held=[_HELD], default_deny=True, passthrough=["x.example.com"])
    inj.refresh()
    assert "client-1" in inj._conns  # not swept


async def test_an_active_rule_wins_over_a_held_entry(live, tmp_path):
    # The two are never emitted together for one axis; if they were, injecting is the right answer.
    minter = _counting_minter(tmp_path, "claude", value="Bearer REAL")
    rule = {"host": "api.anthropic.com", "command": minter.command, "header": "authorization"}
    _write_live(live.live, rules=[rule], held=[_HELD])
    inj = live.Injector()
    flow = _dummy_flow()
    await inj.requestheaders(flow)
    assert flow.response is None
    assert flow.request.headers["authorization"] == "Bearer REAL"


async def test_malformed_held_entries_are_ignored(live):
    _write_live(live.live, held=[{"host": "api.anthropic.com"}, "nonsense", _HELD])
    inj = live.Injector()
    flow = _dummy_flow()
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 401


# ── an `[[inject]]` row at rest: the same answer, for whatever client the box runs ──────────
# A row's `box_env` dummy reaches the header through a client the row doesn't control: `gh` sends
# `Authorization: token x`, most others `Bearer x`, some the bare value. So an inject row's held
# entry is `any_scheme`: the dummy alone, or after ONE auth-scheme word — never inside a longer
# value, and never a request that carries no credential at all.

_GH_HELD = {
    "host": "api.github.com",
    "header": "Authorization",
    "dummy": "x",
    "axis": "github",
    "body": json.dumps({"message": "`github` is off: run `fy mode github=on` on your computer"}),
    "any_scheme": True,
}


def _gh_flow(value: str | None, path: str = "/repos/o/r/pulls"):
    flow = _Flow("api.github.com", path=path)
    flow.response = None
    if value is not None:
        flow.request.headers["Authorization"] = value
    return flow


@pytest.mark.parametrize("value", ["token x", "Bearer x", "bearer x", "x", "token  x "])
async def test_an_inject_rows_dummy_is_held_whatever_scheme_the_client_puts_before_it(live, value):
    _write_live(live.live, held=[_GH_HELD])
    inj = live.Injector()
    flow = _gh_flow(value)
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 401
    assert "fy mode github=on" in json.loads(flow.response.content)["message"]
    row = _last_log(live.log)
    assert row["held"] == "github" and row["status"] == 401  # the Network Log's ⏸ mark


@pytest.mark.parametrize(
    "value",
    [
        None,  # a public, unauthenticated call: none of this mechanism's business
        "token ghp_a-real-token",  # a credential the box got some other way meets the wall
        "Bearer xy",  # the dummy as a PREFIX is a different value
        "token x y",  # …and inside a longer one
        "Basic eA==",  # base64 of the dummy is still not the dummy
        "to ken x",  # two words before it: not a scheme
    ],
)
async def test_anything_but_the_dummy_goes_on_untouched(live, value):
    _write_live(live.live, held=[_GH_HELD])
    inj = live.Injector()
    flow = _gh_flow(value)
    await inj.requestheaders(flow)
    assert flow.response is None  # observing: forwarded upstream as before
    assert not live.log.exists() or "held" not in live.log.read_text()


async def test_an_exact_held_entry_still_needs_the_exact_value(live):
    # The agents' entries say exactly what their client sends and stay exact: no scheme is added
    # or stripped. (Mutation that turns this red: ignoring `any_scheme` in `_carries_dummy`.)
    api_key = {**_HELD, "header": "x-api-key", "dummy": "sk-ant-dummy"}
    _write_live(live.live, held=[api_key])
    inj = live.Injector()
    flow = _dummy_flow(value="Bearer sk-ant-dummy")
    flow.request.headers["x-api-key"] = "Bearer sk-ant-dummy"
    await inj.requestheaders(flow)
    assert flow.response is None


async def test_a_query_param_rows_dummy_is_held_from_the_query(live):
    held = {
        "host": "penpot.example",
        "header": "",
        "query_param": "userToken",
        "dummy": "x",
        "axis": "penpot",
        "body": json.dumps({"message": "`penpot` is off"}),
        "path_prefix": "/mcp",
    }
    _write_live(live.live, held=[held])
    inj = live.Injector()
    flow = _Flow("penpot.example", path="/mcp/stream?userToken=x")
    flow.response = None
    flow.request.query["userToken"] = "x"
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 401
    assert _last_log(live.log)["held"] == "penpot"
    other = _Flow("penpot.example", path="/mcp/stream?userToken=real")
    other.response = None
    other.request.query["userToken"] = "real"
    await inj.requestheaders(other)
    assert other.response is None
    app = _Flow("penpot.example", path="/view?userToken=x")  # outside the row's path
    app.response = None
    app.request.query["userToken"] = "x"
    await inj.requestheaders(app)
    assert app.response is None


async def test_a_held_entry_needs_a_header_or_a_query_param(live):
    nowhere = {**_GH_HELD, "header": ""}
    _write_live(live.live, held=[nowhere])
    inj = live.Injector()
    flow = _gh_flow("x")
    await inj.requestheaders(flow)
    assert flow.response is None and inj.held == []


# ── a host and path two switches both claim: answered, not sent with the dummy ─────────────
# Registry.injecting_rules holds both sides of an overlap back (fail safe), so the box's request
# there used to go upstream with its dummy and draw the provider's 401 "Bad credentials" — the
# misleading answer the mint-failure 502 exists to avoid. The proxy answers it instead.

_OVERLAP_MESSAGE = (
    "github=on and github-write=on both inject a credential on api.github.com, so the proxy "
    "injects neither while both are on. Turn one off first: `fy mode github-write=off` or "
    "`fy mode github=off`"
)
_OVERLAPS = [
    {"host": "api.github.com", "path_prefix": "", "message": _OVERLAP_MESSAGE},
    {"host": "API.example.test.", "path_prefix": "/mcp", "message": "x=on and y=on …"},
]


async def test_a_request_an_overlap_holds_back_is_answered_with_it(live):
    _write_live(live.live, overlaps=_OVERLAPS)
    inj = live.Injector()
    flow = _gh_flow("x")
    await inj.requestheaders(flow)

    assert flow.response is not None and flow.response.status_code == 502
    assert flow.response.headers["content-type"] == "application/json"
    assert json.loads(flow.response.content)["message"] == (
        f"foldyard did not send this request: {_OVERLAP_MESSAGE} (on your computer: the mode"
        " can't be changed from the box)"
    )
    assert flow.request.headers["Authorization"] == "x"  # nothing injected, nothing sent
    await inj.response(flow)
    [row] = [json.loads(line) for line in live.log.read_text().splitlines()]
    assert row["status"] == 502 and row["overlap"] is True and row["injected"] is False
    assert "github-write=on" in row["error_body"]


async def test_an_overlap_is_matched_like_the_rules_it_holds_back(live):
    # Host (compared as the destination is) and path prefix, decrypted HTTPS only — what the held
    # rules would have injected on. Whatever the box's credential: a rule overwrites it either way.
    _write_live(live.live, overlaps=_OVERLAPS)
    inj = live.Injector()
    under = _Flow("api.example.test", path="/mcp/stream")
    under.response = None
    await inj.requestheaders(under)
    assert under.response is not None and under.response.status_code == 502

    for flow in (
        _Flow("api.example.test", path="/app"),  # outside the prefix
        _Flow("api.github.com", port=80, scheme="http"),  # in the clear
        _Flow("api.github.com", sni="elsewhere.test"),  # a TLS name it isn't reaching
    ):
        flow.response = None
        await inj.requestheaders(flow)
        assert flow.response is None, flow.request.__dict__


async def test_an_overlap_host_connects_and_is_decrypted_so_it_can_be_answered(live):
    # Its rules are held back, so the host is no injector's: under enforcement its CONNECT would
    # be refused with "grant it", and on passthrough it would be tunnelled past the answer.
    _write_live(live.live, overlaps=_OVERLAPS, default_deny=True, passthrough=["api.github.com"])
    inj = live.Injector()
    connect = _Flow("api.github.com")
    connect.response = None
    inj.http_connect(connect)
    assert _answered(inj, connect)
    hello = _ClientHello("api.github.com")
    inj.tls_clienthello(hello)
    assert hello.ignore_connection is False
    flow = _gh_flow("x")
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 502

    # The exemption is not a grant: outside the overlap's path the wall still refuses.
    app = _Flow("api.example.test", path="/app")
    app.response = None
    await inj.requestheaders(app)
    assert app.response is not None and app.response.status_code == 403


async def test_an_overlap_ends_live(live, tmp_path):
    minter = _counting_minter(tmp_path, "gh")
    _write_live(live.live, overlaps=_OVERLAPS)
    inj = live.Injector()
    _write_live(live.live, rules=[{"host": "api.github.com", "command": minter.command}])
    flow = _gh_flow("x")
    await inj.requestheaders(flow)
    assert flow.response is None and flow.request.headers["Authorization"] == "token FAKE"


async def test_malformed_overlap_entries_are_ignored(live):
    _write_live(
        live.live,
        overlaps=[{"host": "api.github.com"}, {"message": "m"}, "api.github.com", {"host": 3}],
    )
    inj = live.Injector()
    flow = _gh_flow("x")
    await inj.requestheaders(flow)
    assert flow.response is None and inj.overlaps == []


# ── two credentials on one host, told apart by the dummy each client sends ─────────────────
# Claude Code on its OAuth token (authorization) and a harness on an API key (x-api-key), both on
# api.anthropic.com: the Registry lets header-disjoint rules with dummies share a host, and the
# addon must then route each request by the dummy it carries — never by rule order, which would
# write one client's credential onto the other's requests.

_SHARED = "api.anthropic.com"
_OAUTH_DUMMY = "Bearer sk-ant-oat-dummy"


@pytest.fixture
def shared(live, tmp_path):
    """Both rules live on one host, each with its own counting minter."""
    oauth = _counting_minter(tmp_path, "oauth", "sk-ant-oat-REAL")
    key = _counting_minter(tmp_path, "key", "sk-ant-api-REAL")
    _write_live(
        live.live,
        rules=[
            {
                "host": _SHARED,
                "command": oauth.command,
                "header": "authorization",
                "value_prefix": "Bearer ",
                "dummies": [_OAUTH_DUMMY],
                "switch": "claude",
                "retry_401": True,
            },
            {
                "host": _SHARED,
                "command": key.command,
                "header": "x-api-key",
                "dummies": ["x"],
                "any_scheme": True,
                "switch": "haiku",
                "retry_401": True,
            },
        ],
    )
    return types.SimpleNamespace(inj=live.Injector(), oauth=oauth, key=key, log=live.log)


def _shared_flow(**headers: str) -> _Flow:
    flow = _Flow(_SHARED, path="/v1/messages", method="POST")
    flow.response = None
    flow.request.headers.update({k.replace("_", "-"): v for k, v in headers.items()})
    return flow


async def test_the_oauth_dummy_gets_the_oauth_credential_only(shared):
    flow = _shared_flow(authorization=_OAUTH_DUMMY)
    await shared.inj.requestheaders(flow)
    assert flow.response is None
    assert flow.request.headers == {"authorization": "Bearer sk-ant-oat-REAL"}
    assert not shared.key.calls.exists()  # the other credential was never even minted


async def test_the_api_key_dummy_gets_the_api_key_only(shared):
    for sent in ("x", "Bearer x"):  # a row's dummy, whatever scheme its client puts first
        flow = _shared_flow(x_api_key=sent)
        await shared.inj.requestheaders(flow)
        assert flow.response is None
        assert flow.request.headers == {"x-api-key": "sk-ant-api-REAL"}
    assert not shared.oauth.calls.exists()


@pytest.mark.parametrize(
    ("headers", "carried"),
    [
        ({"authorization": _OAUTH_DUMMY, "x_api_key": "x"}, "more than one"),
        ({}, "none"),
        ({"authorization": "sk-ant-oat-dummy"}, "none"),  # an agent's dummy is matched exactly
        ({"x_api_key": "x-longer"}, "none"),  # never a substring
        ({"authorization": "Bearer sk-ant-oat-REALLY-MINE"}, "none"),
    ],
)
async def test_a_request_naming_neither_or_both_is_answered_not_sent(shared, headers, carried):
    flow = _shared_flow(**headers)
    sent = dict(flow.request.headers)
    await shared.inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 502
    assert flow.response.headers["content-type"] == "application/json"
    message = json.loads(flow.response.content)["message"]
    assert message.startswith("foldyard did not send this request: ")
    assert _SHARED in message and "`claude`" in message and "`haiku`" in message
    assert f"carried {carried} of their placeholders" in message
    assert flow.request.headers == sent  # nothing written
    assert not shared.oauth.calls.exists() and not shared.key.calls.exists()
    await shared.inj.response(flow)  # no 401 re-issue for the proxy's own answer, and one row
    [row] = [json.loads(line) for line in shared.log.read_text().splitlines()]
    assert row["status"] == 502 and row["unnamed"] is True and row["injected"] is False


async def test_a_lone_rule_still_injects_whatever_the_request_carries(live, tmp_path):
    # The dummy only chooses BETWEEN rules: a host with one rule injects as it always did — on a
    # request that carries no credential at all, and on one carrying something else (here an
    # x-api-key no switch claims: the rule writes its own header, as before this change).
    minter = _counting_minter(tmp_path, "oauth", "sk-ant-oat-REAL")
    _write_live(
        live.live,
        rules=[
            {
                "host": _SHARED,
                "command": minter.command,
                "header": "authorization",
                "value_prefix": "Bearer ",
                "dummies": [_OAUTH_DUMMY],
                "switch": "claude",
            }
        ],
    )
    inj = live.Injector()
    for headers in ({}, {"authorization": "something else"}, {"x_api_key": "x"}):
        flow = _shared_flow(**headers)
        await inj.requestheaders(flow)
        assert flow.response is None
        assert flow.request.headers["authorization"] == "Bearer sk-ant-oat-REAL"


async def test_a_row_scoped_by_path_leaves_the_rest_of_the_host_to_the_lone_rule(live, tmp_path):
    # The configuration docs' example: the harness row on /v1/messages only. There both rules
    # match and a request must name one; anywhere else on the host Claude's rule is alone, so a
    # request carrying no placeholder at all is injected as it was before the row existed.
    oauth = _counting_minter(tmp_path, "oauth", "sk-ant-oat-REAL")
    key = _counting_minter(tmp_path, "key", "sk-ant-api-REAL")
    claude = {
        "host": _SHARED,
        "command": oauth.command,
        "header": "authorization",
        "value_prefix": "Bearer ",
        "dummies": [_OAUTH_DUMMY],
        "switch": "claude",
    }
    harness = {
        "host": _SHARED,
        "command": key.command,
        "header": "x-api-key",
        "path_prefix": "/v1/messages",
        "dummies": ["x"],
        "any_scheme": True,
        "switch": "haiku",
    }
    _write_live(live.live, rules=[claude, harness])
    inj = live.Injector()
    elsewhere = _Flow(_SHARED, path="/api/oauth/profile", method="GET")
    elsewhere.response = None
    await inj.requestheaders(elsewhere)
    assert elsewhere.response is None
    assert elsewhere.request.headers == {"authorization": "Bearer sk-ant-oat-REAL"}
    unnamed = _shared_flow()  # /v1/messages: both match, and this request names neither
    await inj.requestheaders(unnamed)
    assert unnamed.response is not None and unnamed.response.status_code == 502
    assert not key.calls.exists()


@pytest.mark.parametrize("harness_on", [True, False])
async def test_another_credentials_placeholder_outside_its_path_is_answered_not_sent(
    live, tmp_path, harness_on
):
    # The harness row covers /v1/messages; the harness also calls /v1/models. There only Claude's
    # rule matches — and, sent on, the harness's request would go out on the OAuth token beside its
    # own placeholder, whether its switch is on or at rest. It names a credential, just not one
    # that covers this path: answered, never sent, with what to widen.
    oauth = _counting_minter(tmp_path, "oauth", "sk-ant-oat-REAL")
    key = _counting_minter(tmp_path, "key", "sk-ant-api-REAL")
    claude = {
        "host": _SHARED,
        "command": oauth.command,
        "header": "authorization",
        "value_prefix": "Bearer ",
        "dummies": [_OAUTH_DUMMY],
        "switch": "claude",
    }
    harness = {
        "host": _SHARED,
        "command": key.command,
        "header": "x-api-key",
        "path_prefix": "/v1/messages",
        "dummies": ["x"],
        "any_scheme": True,
        "switch": "haiku",
    }
    held = {**_HARNESS_HELD, "path_prefix": "/v1/messages"}
    if harness_on:
        _write_live(live.live, rules=[claude, harness])
    else:
        _write_live(live.live, rules=[claude], held=[held])
    inj = live.Injector()
    flow = _Flow(_SHARED, path="/v1/models", method="GET")
    flow.response = None
    flow.request.headers["x-api-key"] = "x"
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 502
    message = json.loads(flow.response.content)["message"]
    assert message.startswith("foldyard did not send this request: ")
    assert "`haiku`" in message and "/v1/messages" in message and "`claude`" in message
    assert flow.request.headers == {"x-api-key": "x"}  # nothing written
    assert not oauth.calls.exists() and not key.calls.exists()
    await inj.response(flow)
    [row] = [json.loads(line) for line in live.log.read_text().splitlines()]
    assert row["status"] == 502 and row["misdirected"] is True and row["injected"] is False
    # Claude's own request on that path is still Claude's.
    mine = _Flow(_SHARED, path="/v1/models", method="GET")
    mine.response = None
    mine.request.headers["authorization"] = _OAUTH_DUMMY
    await inj.requestheaders(mine)
    assert mine.response is None
    assert mine.request.headers == {"authorization": "Bearer sk-ant-oat-REAL"}


_HARNESS_HELD = {
    "host": _SHARED,
    "header": "x-api-key",
    "dummy": "x",
    "any_scheme": True,
    "axis": "haiku",
    "body": _HELD_BODY,
}


async def test_a_resting_switchs_dummy_is_held_not_given_the_lone_rules_credential(live, tmp_path):
    # Claude on, the harness row at rest: the harness's request names a credential that is off. A
    # lone rule writing its own header beside that dummy would send it out on the OAuth token —
    # billed to the subscription, with the held answer ("turn on `haiku`") never seen.
    minter = _counting_minter(tmp_path, "oauth", "sk-ant-oat-REAL")
    _write_live(
        live.live,
        rules=[
            {
                "host": _SHARED,
                "command": minter.command,
                "header": "authorization",
                "value_prefix": "Bearer ",
                "dummies": [_OAUTH_DUMMY],
                "switch": "claude",
            }
        ],
        held=[_HARNESS_HELD],
    )
    inj = live.Injector()
    flow = _shared_flow(x_api_key="x")
    await inj.requestheaders(flow)
    assert flow.response is not None and flow.response.status_code == 401
    assert flow.request.headers == {"x-api-key": "x"}  # nothing written
    assert not minter.calls.exists()
    assert _last_log(live.log)["held"] == "haiku"
    # Claude's own request, and one naming both, still go out on the live rule's credential: the
    # held answer is for a request that names ONLY a credential at rest.
    for headers in (
        {"authorization": _OAUTH_DUMMY},
        {"authorization": _OAUTH_DUMMY, "x_api_key": "x"},
    ):
        flow = _shared_flow(**headers)
        await inj.requestheaders(flow)
        assert flow.response is None
        assert flow.request.headers["authorization"] == "Bearer sk-ant-oat-REAL"


async def test_the_401_re_issue_uses_the_rule_the_request_named(shared, gh):
    # By the response the named place holds the minted credential, not the dummy: the routing
    # must still find the same rule (re-mint THAT credential, write only its header).
    flow = _shared_flow(x_api_key="x")
    await shared.inj.requestheaders(flow)
    assert flow.request.headers == {"x-api-key": "sk-ant-api-REAL"}
    flow.response = _Resp(401)
    await shared.inj.response(flow)
    assert flow.metadata.get("egress_proxy_retried") is True
    [reissued] = gh.requests
    assert reissued["headers"] == {"x-api-key": "sk-ant-api-REAL"}
    assert shared.key.calls.read_text() == "2"  # the request's mint, then the forced re-mint
    assert not shared.oauth.calls.exists()
    row = _last_log(shared.log)
    assert row["replayed"] is True and row["injected"] is True


async def test_a_401_is_never_re_issued_with_a_rule_the_request_did_not_name(shared, live, gh):
    # The rule that wrote the request's credential goes away while it is in flight (its switch
    # turned off), leaving the other rule alone on the host. The 401 is the named rule's, not the
    # survivor's: re-issued with the survivor's credential, a request that asked for the API key
    # would go out a second time carrying the OAuth token.
    flow = _shared_flow(x_api_key="x")
    await shared.inj.requestheaders(flow)
    assert flow.request.headers == {"x-api-key": "sk-ant-api-REAL"}
    data = json.loads(live.live.read_text())
    _write_live(live.live, rules=[data["rules"][0]])  # only the OAuth rule left
    shared.inj.refresh()  # as the once-a-second watcher would, before the response arrives
    flow.response = _Resp(401)
    await shared.inj.response(flow)
    assert gh.requests == [] and not shared.oauth.calls.exists()
    assert flow.response.status_code == 401


# ── local addresses: refused in every mode, unless a grant names the address ─────────────────────
# The proxy runs on your computer, so a dial it makes to loopback, your network or link-local
# reaches a service that was never offered to the box (a dev server on localhost, a router, a
# cloud's metadata endpoint). Observing must not mean open: the learn window used to let a box
# reach every service on the operator's loopback through the proxy.

_LOCAL = (
    "127.0.0.1", "127.8.9.10", "10.0.0.5", "172.16.0.1", "192.168.1.1", "100.64.0.1",
    "169.254.169.254", "0.0.0.0", "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1",
    "2002:7f00:1::",  # 6to4, carrying 127.0.0.1
)  # fmt: skip
_PUBLIC = ("1.1.1.1", "8.8.8.8", "2606:4700:4700::1111", "::ffff:1.1.1.1")


@pytest.mark.parametrize("address", _LOCAL)
def test_a_local_address_is_refused_while_observing(observing, address):
    inj, _allow, log = observing
    error = _dial(inj, address, 8123)
    assert error is not None and "a local address" in error, (address, error)
    row = _rows(log)[-1]
    assert row["blocked"] is True and row["local"] is True


@pytest.mark.parametrize("address", _PUBLIC)
def test_a_public_address_still_goes_out_while_observing(observing, address):
    inj, _allow, _log = observing
    assert _dial(inj, address, 8123) is None


def test_the_refusal_names_the_one_grant_that_allows_it(observing):
    inj, allow, log = observing
    error = _dial(inj, "127.0.0.1", 8123)
    assert error is not None and "`fy allow add 127.0.0.1:8123`" in error
    assert _rows(log)[-1]["host"] == "127.0.0.1:8123"  # what the grant is keyed by
    _write_allow(allow, ["granted.example.com", "127.0.0.1:8123"], default_deny=False)
    assert _dial(inj, "127.0.0.1", 8123) is None
    assert _dial(inj, "127.0.0.1", 8124) is not None  # that port, and only it
    # An IPv6 address can't be spelt as a grant, so it is never let through — and says so.
    error = _dial(inj, "::1", 8123)
    assert error is not None and "only an IPv4 address can be granted" in error


def test_a_local_grant_follows_the_port_rule_of_every_grant(walled):
    # A bare address covers :443 and cleartext :80; address:port that port.
    inj, allow, _log = walled
    _write_allow(allow, ["10.0.0.5"])
    assert _dial(inj, "10.0.0.5", 443) is None
    assert _dial(inj, "10.0.0.5", 80) is None
    assert _dial(inj, "10.0.0.5", 22) is not None


def test_only_a_grant_naming_the_address_lets_a_local_dial_out(walled):
    # The wall's own match takes a wildcard; a local address doesn't: `*.0.0.1` is a pattern
    # nobody wrote meaning "my loopback". Nor does an injector's exemption count.
    inj, allow, log = walled
    _write_allow(allow, ["*.0.0.1", "*.example.com"])
    error = _dial(inj, "127.0.0.1", 443)
    assert error is not None and "a local address" in error
    assert _rows(log)[-1]["local"] is True


def test_a_build_scoped_local_grant_counts_for_a_build_only(walled):
    inj, allow, _log = walled
    allow.write_text(
        json.dumps({"default_deny": True, "allow": [], "build_allow": ["10.0.0.5:3128"]})
    )
    inj._build_clients.add("a-build")
    assert _dial(inj, "10.0.0.5", 3128, client_id="a-build") is None
    assert _dial(inj, "10.0.0.5", 3128, client_id="the-box") is not None


def test_mitmproxys_lines_for_a_local_refusal_are_dropped_like_the_walls(gh):
    module = gh.module
    msg = f"server connection to 127.0.0.1:8123 killed before connect: {module._LOCAL_REFUSED} — …"
    record = logging.LogRecord("mitmproxy.proxy.server", logging.INFO, __file__, 0, msg, (), None)
    assert module._DropRefusedDial().filter(record) is False


# The resolver guard: a NAME is judged by the answer mitmproxy connects to. These run a real event
# loop and a real `asyncio.open_connection` — mitmproxy's own dial — against a listener on
# loopback, with the loop's resolver standing in for DNS (a test can't make a real name rebind).


class _Listener:
    """A loopback listener that counts what it accepts."""

    def __init__(self) -> None:
        import socket

        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]

    def accepted(self) -> int:
        n = 0
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return n
            conn.close()
            n += 1


async def _resolving_to(inj, answers: list[str]):
    """Point the running loop's resolver at ``answers`` (the name's DNS), then let the injector
    guard it, as its first dial would. Returns the names looked up."""
    import socket

    loop = asyncio.get_running_loop()
    asked: list[str] = []

    async def fake_dns(host, port, *args, **kwargs):
        asked.append(host)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (answer, int(port))) for answer in answers
        ]

    setattr(loop, "getaddrinfo", fake_dns)  # noqa: B010 — assigning a method is a type error
    assert inj._guard_resolver() is True
    return asked


async def test_a_name_resolving_to_loopback_never_reaches_it(observing):
    inj, _allow, log = observing
    listener = _Listener()
    try:
        asked = await _resolving_to(inj, ["127.0.0.1"])
        with pytest.raises(OSError, match="a local address"):
            await asyncio.open_connection("127.0.0.1.nip.io", listener.port)
        assert asked == ["127.0.0.1.nip.io"]  # asyncio's dial resolved through the guard
        assert listener.accepted() == 0
        row = _rows(log)[-1]
        assert row["local"] is True and row["name"] == "127.0.0.1.nip.io"
        assert row["host"] == f"127.0.0.1:{listener.port}"
    finally:
        listener.sock.close()


async def test_a_local_answer_is_dropped_and_the_rest_dialled(observing):
    # The dial tries only what the resolver returns, so dropping the local answers is enough —
    # a name with a public one still works, and a granted 127.0.0.1 is reached by a name whose
    # ::1 answer can't be granted.
    inj, allow, _log = observing
    await _resolving_to(inj, ["127.0.0.1", "1.1.1.1", "10.0.0.5"])
    infos = await asyncio.get_running_loop().getaddrinfo("mixed.example.com", 443)
    assert [info[4][0] for info in infos] == ["1.1.1.1"]
    _write_allow(allow, ["127.0.0.1:8123"], default_deny=False)
    await _resolving_to(inj, ["::1", "127.0.0.1"])
    infos = await asyncio.get_running_loop().getaddrinfo("localhost", 8123)
    assert [info[4][0] for info in infos] == ["127.0.0.1"]


async def test_a_refused_name_names_its_grantable_answer(observing):
    # `localhost` often answers ::1 first, which no grant can spell: the refusal names the
    # 127.0.0.1 grant that would work instead. A name with only a v6 answer still says why not.
    inj, _allow, log = observing
    await _resolving_to(inj, ["::1", "127.0.0.1"])
    with pytest.raises(OSError, match=r"`fy allow add 127\.0\.0\.1:8123`"):
        await asyncio.get_running_loop().getaddrinfo("localhost", 8123)
    assert _rows(log)[-1]["host"] == "127.0.0.1:8123"
    await _resolving_to(inj, ["::1"])
    with pytest.raises(OSError, match="only an IPv4 address can be granted"):
        await asyncio.get_running_loop().getaddrinfo("ip6-localhost", 8123)
    assert _rows(log)[-1]["host"] == "::1:8123"


async def test_a_granted_local_address_is_reached_by_name_too(observing):
    inj, allow, _log = observing
    listener = _Listener()
    try:
        _write_allow(allow, [f"127.0.0.1:{listener.port}"], default_deny=False)
        await _resolving_to(inj, ["127.0.0.1"])
        _reader, writer = await asyncio.open_connection("dev.example.com", listener.port)
        writer.close()
        assert listener.accepted() == 1
    finally:
        listener.sock.close()


async def test_the_first_dial_installs_the_guard_once(observing):
    inj, _allow, _log = observing
    loop = asyncio.get_running_loop()
    assert _dial(inj, "granted.example.com") is None
    guarded = loop.getaddrinfo
    assert guarded is inj._guard
    assert _dial(inj, "other.example.com") is None
    assert loop.getaddrinfo is guarded  # not wrapped twice
    # Replaced underneath it, the guard is put back at the next dial rather than assumed.
    setattr(loop, "getaddrinfo", lambda *a, **k: None)  # noqa: B010 — assigning a method is a type error
    assert _dial(inj, "other.example.com") is None
    assert loop.getaddrinfo is inj._guard and loop.getaddrinfo is not guarded


async def test_a_loop_that_wont_take_the_guard_dials_no_name(observing, monkeypatch):
    # Fail closed: a name the proxy can't judge is not dialled at all.
    inj, _allow, _log = observing

    class _Sealed:
        __slots__ = ()

        def getaddrinfo(self, *a, **k):  # pragma: no cover — never resolved
            raise AssertionError

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _Sealed())
    error = _dial(inj, "granted.example.com")
    assert error is not None and "dials no name" in error
    assert _dial(inj, "1.1.1.1") is None  # an address needs no resolution


@pytest.mark.parametrize("address", (*_LOCAL, *_PUBLIC, "224.0.0.1", "203.0.113.9", "198.18.0.1"))
def test_the_host_and_the_proxy_agree_on_what_is_local(gh, address):
    # The proxy can't import foldyard (it runs standalone under mitmdump), so the host's
    # judgement — what it never offers as a grant — is a copy. This holds the two equal.
    from foldyard import allowlist

    ip = gh.module._address(address)
    assert ip is not None
    assert gh.module._is_local(ip) is allowlist.local_key(address), address


# ── a granted raw tunnel to a local address (SSH to a machine on your network) ─────────────────
# `fy allow add 192.168.1.50:22` is the one way a box reaches a service on your network, and an
# SSH session through it is a raw TCP tunnel: no TLS, no request, so no row was ever written and
# a revoke only closed it with the wall enforcing (the SSH spike, 2026-11-11).


def _server_event(
    host: str, port: int, client_id: str, peer: str | None, *, server_id: str = ""
) -> object:
    """mitmproxy's ``server_connected``/``server_disconnected`` data: one upstream connection,
    with an id of its own, as a client may hold several."""
    return types.SimpleNamespace(
        server=types.SimpleNamespace(
            id=server_id or f"{client_id}->{peer or host}:{port}",
            address=(host, port),
            peername=(peer or host, port),
            error=None,
        ),
        client=types.SimpleNamespace(id=client_id),
    )


def _tunnel(
    inj, closer: _Closer, host: str, port: int, client_id: str, *, peer: str | None = None
) -> None:
    """A CONNECT the policy lets through, then mitmproxy's eager dial of its target and the
    connection landing at ``peer`` (what a name resolved to; the address itself by default)."""
    closer.track(client_id)
    connect = _Flow(host, port=port)
    connect.client_conn = types.SimpleNamespace(id=client_id)
    connect.response = None
    inj.http_connect(connect)
    assert connect.response is None, f"{host}:{port} refused at CONNECT"
    assert _dial(inj, host, port, client_id) is None, f"{host}:{port} refused at the dial"
    inj.server_connected(_server_event(host, port, client_id, peer))


def test_a_revoke_closes_a_tunnel_opened_by_a_name_that_resolved_local(observing, closer):
    # `localhost` on a `127.0.0.1:2222` grant: the dial is vetted at resolution, so only where the
    # connection landed says it is local (CodeRabbit on #182).
    inj, allow, _log = observing
    _write_allow(allow, ["127.0.0.1:2222"], default_deny=False)
    inj.refresh()
    _tunnel(inj, closer, "localhost", 2222, "ssh", peer="127.0.0.1")
    _write_allow(allow, [], default_deny=False)
    inj.refresh()
    assert closer.closed == ["ssh"]


def test_a_revoke_closes_a_cleartext_connection_to_a_local_address(observing, closer):
    # `curl --proxy … http://127.0.0.1:8123/`: no CONNECT, so nothing but the dial knows of it.
    inj, allow, _log = observing
    _write_allow(allow, ["127.0.0.1:8123"], default_deny=False)
    inj.refresh()
    closer.track("plain")
    assert _dial(inj, "127.0.0.1", 8123, "plain") is None
    inj.server_connected(_server_event("127.0.0.1", 8123, "plain", None))
    _write_allow(allow, [], default_deny=False)
    inj.refresh()
    assert closer.closed == ["plain"]


@pytest.mark.parametrize("enforcing", [False, True])
def test_a_revoke_while_the_dial_is_in_flight_closes_the_connection(observing, closer, enforcing):
    # The dial was judged, the grant went before the connection landed, and the sweep ran with
    # nothing recorded yet: the landing judges it again (the Claude review on #182).
    inj, allow, _log = observing
    inj.default_deny = enforcing
    _write_allow(allow, ["127.0.0.1:2222"], default_deny=False)
    inj.refresh()
    closer.track("ssh")
    assert _dial(inj, "127.0.0.1", 2222, "ssh") is None
    _write_allow(allow, [], default_deny=False)
    inj.refresh()
    inj.server_connected(_server_event("127.0.0.1", 2222, "ssh", None))
    assert closer.closed == ["ssh"]


def test_a_connection_landing_on_a_kept_grant_stays_open(observing, closer):
    inj, allow, _log = observing
    _write_allow(allow, ["127.0.0.1:2222"], default_deny=False)
    inj.refresh()
    closer.track("ssh")
    assert _dial(inj, "127.0.0.1", 2222, "ssh") is None
    inj.server_connected(_server_event("127.0.0.1", 2222, "ssh", None))
    assert closer.closed == []


def test_a_local_connection_that_ended_is_forgotten(observing, closer):
    inj, allow, _log = observing
    _write_allow(allow, ["127.0.0.1:8123"], default_deny=False)
    inj.refresh()
    closer.track("plain")
    inj.server_connected(_server_event("127.0.0.1", 8123, "plain", None))
    inj.server_disconnected(_server_event("127.0.0.1", 8123, "plain", None))
    _write_allow(allow, [], default_deny=False)
    inj.refresh()
    assert closer.closed == []


def test_a_revoke_closes_the_connection_left_when_its_twin_ends(observing, closer):
    # One client, two upstream connections to the same address and port: mitmproxy opens a second
    # for concurrent HTTP/2 requests to an HTTP/1 upstream. One ending forgets only itself
    # (CodeRabbit on #182).
    inj, allow, _log = observing
    _write_allow(allow, ["127.0.0.1:8123"], default_deny=False)
    inj.refresh()
    closer.track("h2")
    first = _server_event("127.0.0.1", 8123, "h2", None, server_id="up-1")
    second = _server_event("127.0.0.1", 8123, "h2", None, server_id="up-2")
    inj.server_connected(first)
    inj.server_connected(second)
    inj.server_disconnected(first)
    _write_allow(allow, [], default_deny=False)
    inj.refresh()
    assert closer.closed == ["h2"]


def _tcp_start(inj, host: str, port: int, client_id: str, *, tls: bool = False) -> None:
    flow = types.SimpleNamespace(
        client_conn=types.SimpleNamespace(id=client_id, tls_established=tls),
        server_conn=types.SimpleNamespace(address=(host, port)),
        metadata={},
    )
    inj.tcp_start(flow)


@pytest.mark.parametrize("enforcing", [False, True])
def test_a_revoked_local_grant_closes_its_tunnel_in_every_mode(observing, closer, enforcing):
    inj, allow, _log = observing
    inj.default_deny = enforcing  # the live file's switch (`fy allow enforce`)
    _write_allow(allow, ["granted.example.com", "127.0.0.1:2222"], default_deny=False)
    inj.refresh()
    _tunnel(inj, closer, "127.0.0.1", 2222, "ssh")
    _tunnel(inj, closer, "granted.example.com", 443, "web")
    _write_allow(allow, ["granted.example.com"], default_deny=False)
    inj.refresh()
    assert closer.closed == ["ssh"]


def test_a_local_grant_kept_closes_nothing(observing, closer):
    inj, allow, _log = observing
    _write_allow(allow, ["granted.example.com", "127.0.0.1:2222", "10.0.0.5:22"], False)
    inj.refresh()
    _tunnel(inj, closer, "127.0.0.1", 2222, "ssh")
    _write_allow(allow, ["granted.example.com", "127.0.0.1:2222"], False)  # another one went
    inj.refresh()
    assert closer.closed == []


def test_a_raw_tunnel_gets_one_row_naming_where_it_went(observing, closer):
    inj, allow, log = observing
    inj.default_deny = True
    _write_allow(allow, ["127.0.0.1:2222"], default_deny=False)
    inj.refresh()
    _tunnel(inj, closer, "127.0.0.1", 2222, "ssh")
    before = len(_rows(log))
    _tcp_start(inj, "127.0.0.1", 2222, "ssh")
    rows = _rows(log)[before:]
    assert len(rows) == 1
    row = rows[0]
    assert (row["method"], row["host"], row["tunnel"], row["local"]) == (
        "TCP",
        "127.0.0.1:2222",
        True,
        True,
    )
    assert not row.get("blocked") and not row.get("would_block")


@pytest.mark.parametrize("enforcing", [False, True])
def test_a_grant_narrowed_to_paths_closes_a_raw_tunnel_and_keeps_a_decrypted_one(
    observing, closer, enforcing
):
    # A raw tunnel can't be judged request by request, so a path grant left on the address is
    # no grant for it; a decrypted connection's requests are each judged against it (CodeRabbit
    # on #182).
    inj, allow, _log = observing
    inj.default_deny = enforcing
    _write_allow(allow, ["127.0.0.1"], default_deny=False)
    inj.refresh()
    _tunnel(inj, closer, "127.0.0.1", 443, "ssh")
    _tcp_start(inj, "127.0.0.1", 443, "ssh")
    _tunnel(inj, closer, "127.0.0.1", 443, "web")
    _tcp_start(inj, "127.0.0.1", 443, "web", tls=True)
    _write_allow(allow, ["127.0.0.1/read/"], default_deny=False)
    inj.refresh()
    assert closer.closed == ["ssh"]


@pytest.mark.parametrize("enforcing", [False, True])
def test_a_public_host_narrowed_to_paths_closes_its_raw_tunnel_when_enforcing(
    observing, closer, enforcing
):
    # Not local, so observing leaves it be, as it leaves every public host.
    inj, allow, _log = observing
    inj.default_deny = enforcing
    _write_allow(allow, ["granted.example.com"], default_deny=False)
    inj.refresh()
    _tunnel(inj, closer, "granted.example.com", 443, "raw")
    _tcp_start(inj, "granted.example.com", 443, "raw")
    _write_allow(allow, ["granted.example.com/read/"], default_deny=False)
    inj.refresh()
    assert closer.closed == (["raw"] if enforcing else [])


def _raw(host: str, port: int, client_id: str, content: bytes) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        server_conn=types.SimpleNamespace(address=(host, port)),
        client_conn=types.SimpleNamespace(id=client_id),
        messages=[types.SimpleNamespace(content=content)],
        metadata={},
    )


def test_raw_bytes_to_a_local_address_granted_only_for_paths_are_refused_while_observing(
    observing, closer
):
    # A dial to a local address is judged in every mode, so the raw bytes a path grant can't
    # judge are refused in every mode too; observing relays them only to a host that isn't local.
    inj, allow, log = observing
    _write_allow(allow, ["127.0.0.1/read/", "storage.googleapis.com/bucket/"], False)
    inj.refresh()
    closer.track("ssh")
    local = _raw("127.0.0.1", 443, "ssh", b"SSH-2.0-OpenSSH_10.3\r\n")
    inj.tcp_message(local)
    assert local.messages[-1].content == b""
    assert closer.closed == ["ssh"]
    row = _rows(log)[-1]
    assert row["blocked"] and row["method"] == "TCP" and row["local"]

    public = _raw("storage.googleapis.com", 443, "web", b"raw")
    inj.tcp_message(public)
    assert public.messages[-1].content == b"raw"


def test_raw_bytes_inside_a_decrypted_tunnel_get_no_tunnel_row(observing, closer):
    # TLS the proxy decrypted, then not HTTP: that's `tcp_message`'s case, not a tunnel of its own.
    inj, _allow, log = observing
    _tunnel(inj, closer, "granted.example.com", 443, "web")
    before = len(_rows(log))
    _tcp_start(inj, "granted.example.com", 443, "web", tls=True)
    assert _rows(log)[before:] == []


def test_the_network_log_shows_a_raw_tunnel_as_one(tmp_path, monkeypatch):
    from foldyard import allowlist
    from foldyard.plugins import proxy

    monkeypatch.setattr(allowlist, "live_hosts", lambda: [])
    monkeypatch.setattr(allowlist, "declined", lambda: set())

    row = {"ts": "2026-11-11T20:00:00+00:00", "method": "TCP", "host": "192.168.1.50:22",
           "path": "", "status": 0, "tunnel": True, "local": True}  # fmt: skip
    assert "tcp tunnel" in proxy._net_leaf_body(row, lambda s: s)
    # Not offered by `fy allow learn`: it went through on a grant, and carries no path.
    assert allowlist.learned_hosts([row], {"since": row["ts"], "until": row["ts"]}) == []
