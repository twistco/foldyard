"""plugins/ — the plugin framework + the built-in gcp/inject plugins.

Covers: axis validation, the registry's merge of axes/daemons/env/doctor across plugins,
duplicate-axis rejection, third-party discovery (a fake plugin via load_plugins(extra=…)
AND via the `foldyard.plugins` entry-point group), and the gcp/inject plugin internals
(SA naming, minter paths, PAM-grant parsing relocated here from the devmode tests). The `[[inject]]`
KINDS (github-app, gh-cli) have their own module, test_inject_kinds.py."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from typing import cast

import pytest

from foldyard import config, devmode, keyless, plugins, term
from foldyard.plugins import (
    DoctorContext,
    InjectRule,
    PanelData,
    Plugin,
    Registry,
    Requires,
    Switch,
    TuiPanel,
    VerifyContext,
    auth0_sim,
    claude,
    codex,
    copilot,
    gcp,
    inject,
    kinds,
    proxy,
    static_token,
    vscode,
)

# ── Switch validation ───────────────────────────────────────────────────────────────────


def test_axis_default_is_rung_zero():
    # rungs[0] is the axis's zero-secret resting default — no longer necessarily "off" (storage
    # rests at "local", auth0 at "sim"); unset/invalid/expired values read as it.
    ax = Switch(name="x", levels=("local", "staging"), blurb={"local": "", "staging": ""})
    assert ax.default == "local"


def test_axis_rejects_empty_rungs_and_emergency_default():
    with pytest.raises(ValueError):
        Switch(name="x", levels=(), blurb={})
    with pytest.raises(ValueError):  # expiry reverts TO the default, so it can't BE emergency
        Switch(name="x", levels=("off", "on"), blurb={"off": "", "on": ""}, emergency=("off",))


def test_axis_blurb_must_cover_rungs():
    with pytest.raises(ValueError):
        Switch(name="x", levels=("off", "on"), blurb={"off": "zero"})  # missing "on"


def test_axis_emergency_must_be_a_rung():
    with pytest.raises(ValueError):
        Switch(name="x", levels=("off", "on"), blurb={"off": "", "on": ""}, emergency=("boom",))


def test_axis_requires_validates_the_owning_side():
    # `when` must be non-empty rungs of the OWNING axis and severity error|warn; the required
    # axis side is deliberately NOT validated (it may be absent under this consumer's config —
    # that's the "absent satisfies nothing" semantics, not a declaration error).
    blurb = {"off": "", "on": ""}
    ok = Requires(when=("on",), switch="other", accepts=("x",))
    Switch(name="a", levels=("off", "on"), blurb=blurb, requires=(ok,))  # fine, incl. unknown axis
    with pytest.raises(ValueError):  # when outside the owner's rungs
        Switch(
            name="a",
            levels=("off", "on"),
            blurb=blurb,
            requires=(Requires(when=("boom",), switch="other", accepts=("x",)),),
        )
    with pytest.raises(ValueError):  # empty when — a requirement that never fires
        Switch(
            name="a",
            levels=("off", "on"),
            blurb=blurb,
            requires=(Requires(when=(), switch="other", accepts=("x",)),),
        )
    with pytest.raises(ValueError):  # unknown severity
        Switch(
            name="a",
            levels=("off", "on"),
            blurb=blurb,
            requires=(Requires(when=("on",), switch="other", accepts=("x",), severity="fatal"),),
        )


# ── a minimal third-party plugin, for the discovery + merge tests ─────────────────────


class DemoPlugin(Plugin):
    name = "demo"

    def switches(self):
        return [
            Switch(
                name="demo",
                levels=("off", "on"),
                blurb={"off": "z", "on": "y"},
                daemon="demo-daemon",
                emergency=("on",),
            )
        ]

    def daemons(self, mode):
        if mode.get("demo", "off") == "off":
            return {}
        return {
            "demo-daemon": {"label": "demo", "port": 9, "cmd": ["x"], "env": {}, "requires": []}
        }

    def derive_env(self, mode):
        return {"DEMO": "1"} if mode.get("demo") == "on" else {}

    def doctor_checks(self, ctx):
        yield ctx.result(True, "demo check", "ok", "bad")


# ── Registry merging ──────────────────────────────────────────────────────────────────


# GitHub is config (ADR-0031): the App on `github`, the operator's own token on an emergency
# `github-user` switch — the old `github=app` / `github=user` levels.
_GITHUB_ROWS: list[dict] = [
    {"switch": "github", "kind": "github-app", "app_id": "1234567", "installation_id": "7"},
    {"switch": "github-user", "kind": "gh-cli", "emergency": True},
]

# A synthetic "full" consumer config that declares the gcp-metadata + auth0-sim namespaces (so the
# DECLARED plugins load — registry plan Step C) and gcp's project (so the gcp axis self-gate passes
# — Step D). Passed to Registry/load_plugins to exercise the Tangible-shaped registry from a config,
# rather than depending on the ambient (generic, core-only) foldyard-dev config.
_FULL_TOML = {
    "proxy": {},
    "plugins": {
        "gcp-metadata": {"project": "acme-staging"},
        "auth0-sim": {},
        "llm": {},
    },
    "inject": _GITHUB_ROWS,
    # Posture overlays are config-only now ([[overlay]] with a `when`); wiring one onto `storage`
    # is what makes the storage axis appear (config.overlay_when_axes — the gcp plugin's self-gate).
    "overlay": [
        {"file": "dev-stack/compose.identity.yml", "when": {"gcp": "sa"}},
        {"file": "dev-stack/compose.identity-data.yml", "when": {"gcp": "sa"}},
        {"file": "dev-stack/compose.storage-staging.yml", "when": {"storage": "staging"}},
        {"file": "dev-stack/compose.auth0-sim.yml", "when": {"auth0": "sim"}},
        {"file": "dev-stack/compose.auth0-real-gsm.yml", "when": {"auth0": "real", "gcp": "sa"}},
        {"file": "dev-stack/compose.llm.yml", "when": {"llm": ["record", "live"]}},
        {"file": "dev-stack/compose.llm-live.yml", "when": {"llm": "live"}},
    ],
}
_GENERIC_TOML: dict = {"project": {"name": "generic"}}  # declares none → core-only registry


def _cfg(toml: dict) -> config.Config:
    return config.Config(repo_root=config.repo_root(), worktree="", toml=toml)


class _Github(inject.InjectPlugin):
    """The inject plugin over _FULL_TOML's two GitHub rows, whatever the ambient config — only the
    rows' READ is bound, so they still go through the kind validation (`_specs`)."""

    def _specs(self) -> list[dict]:
        with config.using(_cfg({"inject": _GITHUB_ROWS})):
            return super()._specs()


def test_builtins_provide_gcp_and_the_github_rows():
    reg = Registry([gcp.GcpPlugin(), inject.InjectPlugin()], config=_cfg(_FULL_TOML))
    # gcp contributes BOTH its axes: gcp (identity-only — the llm rung is gone) and storage
    # (present because _FULL_TOML wires an [[overlay]] onto storage=staging, the axis's opt-in).
    # The GitHub rows are inject's: one off/on switch each, the gh-cli one an emergency.
    assert set(reg.switches()) == {"gcp", "storage", "github", "github-user"}
    assert reg.switch_levels()["gcp"] == ("off", "logs", "sa", "user")
    assert reg.switch_levels()["storage"] == ("local", "staging")
    assert reg.switch_defaults() == {
        "gcp": "off",
        "storage": "local",
        "github": "off",
        "github-user": "off",
    }
    assert reg.switch_daemon() == {
        "gcp": "gcp-minter",
        "storage": None,
        "github": "egress-proxy",
        "github-user": "egress-proxy",
    }
    assert reg.emergency_levels() == {
        "gcp": ("user",),
        "storage": (),
        "github": (),
        "github-user": ("on",),
    }
    assert reg.blurbs()[("github", "on")].startswith("GitHub App token")


def test_duplicate_axis_is_rejected():
    with pytest.raises(ValueError, match="duplicate switch 'gcp'"):
        Registry([gcp.GcpPlugin(), gcp.GcpPlugin()], config=_cfg(_FULL_TOML))


def test_registry_merges_daemons_env_doctor_across_plugins():
    reg = Registry([gcp.GcpPlugin(), DemoPlugin()])
    mode = {"gcp": "logs", "demo": "on"}
    daemons = reg.desired_daemons(mode)
    assert "gcp-minter" in daemons and "demo-daemon" in daemons
    assert reg.derive_env(mode)["DEMO"] == "1"
    names = [name for _, name, _ in reg.doctor_checks(_ctx())]
    assert "demo check" in names and "gcloud CLI" in names


def _ctx(deep=False, probe=lambda _port: False):
    return DoctorContext(
        deep=deep,
        run=devmode._run,
        which=devmode._which,
        result=devmode._result,
        probe=probe,
    )


# ── third-party discovery ─────────────────────────────────────────────────────────────


def test_load_plugins_appends_extra():
    loaded = plugins.load_plugins(config=_cfg(_FULL_TOML), extra=[DemoPlugin()], discover=False)
    assert any(isinstance(p, DemoPlugin) for p in loaded)
    # built-ins still come first (axis/doctor order is deliberate)
    assert [p.name for p in loaded[:2]] == ["gcp", "inject"]


def test_entry_point_discovery(monkeypatch):
    """A plugin registered on the `foldyard.plugins` group is loaded + merged."""

    class _EP:
        def load(self):
            return DemoPlugin

    monkeypatch.setattr(plugins, "entry_points", lambda group: [_EP()])
    loaded = plugins.load_plugins(discover=True)
    assert any(isinstance(p, DemoPlugin) for p in loaded)


def test_broken_entry_point_is_ignored(monkeypatch):
    class _BadEP:
        def load(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(plugins, "entry_points", lambda group: [_BadEP()])
    # A broken third-party plugin must never take down the hot path. Under a FULL config (gcp +
    # auth0-sim namespaces declared) all nine built-ins load, in their deliberate order.
    assert [p.name for p in plugins.load_plugins(config=_cfg(_FULL_TOML), discover=True)] == [
        "gcp",
        "inject",
        "proxy",
        "auth0-sim",
        "llm",
        "claude",
        "vscode",
        "codex",
        "copilot",
    ]


def test_load_plugins_core_only_for_a_generic_consumer():
    # The spinout boundary (registry plan Step C + Test strategy): a consumer that declares none of
    # the credential tables gets only the SMALL CORE — the declared gcp/auth0-sim plugins are absent.
    names = [p.name for p in plugins.load_plugins(config=_cfg(_GENERIC_TOML), discover=False)]
    assert names == ["inject", "proxy", "claude", "vscode", "codex", "copilot"]
    assert "gcp" not in names and "auth0-sim" not in names


# ── devmode reflects the registry ─────────────────────────────────────────────────────


def test_devmode_accessors_track_the_registry(full_config_bound):
    # devmode's axis accessors now read the LIVE registry for the active config (Step A) — no more
    # import-time snapshot. Under a full config the Tangible-shaped axes are present; the OPTIONAL
    # injectors (inject's penpot, claude/codex keyless) add more only when declared, so assert the
    # core set is a subset rather than an exact equality.
    assert {"gcp", "storage", "github", "auth0", "llm"} <= set(devmode.axes())
    assert "capture" not in devmode.axes()  # removed: the proxy always decrypts (ADR-0029)
    assert devmode.axis_daemon()["github"] == "egress-proxy"
    assert devmode.emergency()["gcp"] == ("user",)
    assert devmode.mode_blurb()[("gcp", "off")] == "no GCP identity — zero secrets"


def test_devmode_accessors_are_core_only_for_a_generic_consumer():
    # The regression guard for the spinout boundary: under a generic config (no credential tables)
    # devmode sees NO axes at all — no gcp/storage/auth0/llm/capture, and no github either (it is
    # an [[inject]] row now; a consumer that never declared github used to get a TUI mode row +
    # gh doctor rows forever).
    with config.using(_cfg(_GENERIC_TOML)):
        plugins._clear_registry_cache()
        active = set(devmode.axes())
    plugins._clear_registry_cache()
    assert active == set()


# ── gcp plugin internals ──────────────────────────────────────────────────────────────


def test_gcp_sa_env_overrides_win(monkeypatch):
    monkeypatch.setenv("DEVBOX_LOG_SA", "box@p.iam.gserviceaccount.com")
    monkeypatch.setenv("APP_SERVICE_ACCOUNT", "app@p.iam.gserviceaccount.com")
    assert gcp.devbox_log_sa() == "box@p.iam.gserviceaccount.com"
    assert gcp.app_sa() == "app@p.iam.gserviceaccount.com"


def test_gcp_sa_email_built_from_project_and_labels(monkeypatch):
    monkeypatch.delenv("DEVBOX_LOG_SA", raising=False)
    monkeypatch.setattr(config, "gcp_project", lambda: "acme-staging")
    monkeypatch.setattr(config, "gcp_sa_labels", lambda: {"box": "log-reader"})
    assert gcp.devbox_log_sa() == "log-reader@acme-staging.iam.gserviceaccount.com"


def test_gcp_data_sas_are_the_non_app_box_labels(monkeypatch):
    # data_sas() = every sa_labels role beyond app/box, as <role>@<project>.iam… (the per-service
    # runtime SAs compose.identity-data.yml labels the data containers with).
    monkeypatch.setattr(config, "gcp_project", lambda: "acme-staging")
    monkeypatch.setattr(
        config,
        "gcp_sa_labels",
        lambda: {"app": "app-runtime", "box": "log-reader", "queue-worker": "queue-worker"},
    )
    assert gcp.data_sas() == {"queue-worker@acme-staging.iam.gserviceaccount.com"}


def test_gcp_minter_allowlist_grows_with_rung(monkeypatch):
    monkeypatch.setenv("DEVBOX_LOG_SA", "box@p.iam.gserviceaccount.com")
    monkeypatch.setenv("APP_SERVICE_ACCOUNT", "app@p.iam.gserviceaccount.com")
    logs = gcp.GcpPlugin().daemons({"gcp": "logs"})["gcp-minter"]["env"]["GCP_SA_ALLOWLIST"]
    sa = gcp.GcpPlugin().daemons({"gcp": "sa"})["gcp-minter"]["env"]["GCP_SA_ALLOWLIST"]
    assert "app@" not in logs and "app@" in sa


def test_gcp_derive_env_sa_identity_only_storage_adds_cloudsql():
    plugin = gcp.GcpPlugin()
    # gcp=sa is identity-only now — cloudsql (a data-plane concern) moved to storage=staging.
    assert plugin.derive_env({"gcp": "sa"})["COMPOSE_PROFILES"] == "metadata"
    env = plugin.derive_env({"gcp": "sa", "storage": "staging"})
    assert env["COMPOSE_PROFILES"] == "metadata,cloudsql"
    # The real-GCP compose overrides ride compose_overlays (not derive_env) so they STACK with the
    # auth0/data overlays instead of a single FOLDYARD_COMPOSE_EXTRA scalar clobbering them.
    assert "FOLDYARD_COMPOSE_EXTRA" not in env
    assert plugin.compose_overlays({"gcp": "off"}) == []


def test_gcp_grants_identity_only_and_storage_axis_gated_on_an_overlay(monkeypatch):
    # gcp grants IDENTITY only. The identity/storage compose overlays are config-only [[overlay]]
    # entries now (their layering is covered in test_posture_overlays_*), NOT plugin code. What
    # stays plugin-side: the minter's SA allowlist, and the `storage` axis appearing ONLY when the
    # consumer wires an overlay onto storage=staging (config.overlay_when_axes — the opt-in).
    monkeypatch.setenv("DEVBOX_LOG_SA", "box@p.iam.gserviceaccount.com")
    monkeypatch.setenv("APP_SERVICE_ACCOUNT", "app@p.iam.gserviceaccount.com")
    monkeypatch.setattr(config, "gcp_project", lambda: "p")
    monkeypatch.setattr(
        config,
        "gcp_sa_labels",
        lambda: {"app": "app-runtime", "box": "log-reader", "queue-worker": "queue-worker"},
    )
    plugin = gcp.GcpPlugin()
    # storage axis present iff some overlay's `when` references it; absent otherwise.
    monkeypatch.setattr(config, "overlay_when_axes", lambda: {"gcp", "storage"})
    assert any(ax.name == "storage" for ax in plugin.switches())
    monkeypatch.setattr(config, "overlay_when_axes", lambda: {"gcp"})
    assert not any(ax.name == "storage" for ax in plugin.switches())
    # The minter allows the app runtime SA AND each data-service SA on the sa rung only (identity
    # is the ONLY thing gcp grants).
    allow = plugin.daemons({"gcp": "sa"})["gcp-minter"]["env"]["GCP_SA_ALLOWLIST"]
    assert "app@" in allow
    assert "queue-worker@" in allow


def test_posture_overlays_matched_by_when_in_declaration_order():
    # The generic [[overlay]] mechanism (the config-only replacement for the plugins' old
    # compose_overlays hooks): each entry layers its file when the mode matches `when` — axis→value,
    # or axis→[values] for OR within one axis; keys AND together. Declaration order = -f order.
    with config.using(_cfg(_FULL_TOML)):

        def names(mode):
            return [p.name for p in config.matching_overlays(mode)]

        # gcp=sa lays the two identity overlays; +storage=staging adds the storage one, IN ORDER.
        assert names({"gcp": "sa"}) == ["compose.identity.yml", "compose.identity-data.yml"]
        assert names({"gcp": "sa", "storage": "staging"}) == [
            "compose.identity.yml",
            "compose.identity-data.yml",
            "compose.storage-staging.yml",
        ]
        # AND across keys: auth0=real needs BOTH auth0=real AND gcp=sa — real alone lays nothing.
        assert names({"auth0": "real"}) == []
        assert names({"auth0": "real", "gcp": "sa"}) == [
            "compose.identity.yml",
            "compose.identity-data.yml",
            "compose.auth0-real-gsm.yml",
        ]
        # OR within one axis (list): record and live both match compose.llm.yml; live additionally
        # lays the thin live override AFTER it (later -f wins).
        assert names({"llm": "record"}) == ["compose.llm.yml"]
        assert names({"llm": "live"}) == ["compose.llm.yml", "compose.llm-live.yml"]
        # Axes any overlay's `when` references — what an OPTIONAL axis (storage) self-gates on.
        assert config.overlay_when_axes() == {"gcp", "storage", "auth0", "llm"}


def test_posture_overlay_env_override(monkeypatch, tmp_path):
    # An entry's optional `env` names a var that overrides its `file` (the test/CI escape hatch).
    toml = {
        "overlay": [
            {"file": "dev-stack/compose.identity.yml", "when": {"gcp": "sa"}, "env": "FY_OV_TEST"}
        ]
    }
    monkeypatch.setenv("FY_OV_TEST", str(tmp_path / "override.yml"))
    with config.using(_cfg(toml)):
        assert config.matching_overlays({"gcp": "sa"}) == [tmp_path / "override.yml"]
        assert config.matching_overlays({"gcp": "off"}) == []  # `when` unmet → not layered


def test_gcp_storage_staging_requires_sa_identity():
    # storage=staging without gcp=sa cannot function (the swapped endpoints need ADC) — a
    # CONFIG-declared `[[require]]` row now (FULL_TOML carries it, like the real foldyard.toml;
    # the plugin declares neither guard code nor a requires row), still an ERROR carrying the
    # atomic fix; with the identity the combination is clean. Needs the full config bound: the
    # storage axis self-gates on a consumer overlay being wired to it — and the llm plugin
    # loaded, since FULL_TOML's other [[require]] row names the llm axis as its owner.
    from conftest import FULL_TOML, make_config
    from foldyard.plugins import llm as llm_mod

    reg = Registry([gcp.GcpPlugin(), llm_mod.LlmPlugin()], config=make_config(FULL_TOML))
    issues = reg.mode_issues({"gcp": "off", "storage": "staging"})
    assert issues and issues[0][0] == "error" and "gcp=sa storage=staging" in issues[0][1]
    assert reg.mode_issues({"gcp": "sa", "storage": "staging"}) == []
    assert reg.mode_issues({"gcp": "user", "storage": "staging"}) == []  # user ⊇ sa
    assert reg.mode_issues({"gcp": "off", "storage": "local"}) == []


# ── [[require]] — the config tier of Switch.requires ────────────────────────────────────


def test_config_declared_require_rides_the_owning_axis():
    # A `[[require]]` row merges onto its owning axis at Registry construction and evaluates
    # through the SAME core path as an in-code row: synthesized atomic-fix message, satisfied
    # by any `accepts` rung, absent OWNER key reads as the default. `when`/`accepts` take a
    # scalar or a list (overlay-`when` ergonomics).
    toml = {
        "require": [
            {"switch": "demo", "when": "on", "needs": "gcp", "accepts": ["sa", "user"]},
        ]
    }
    reg = Registry([DemoPlugin()], config=_cfg(toml))
    assert reg.mode_issues({"demo": "on"}) == [
        ("error", "demo=on needs gcp=sa/user: `fy mode gcp=sa demo=on` (or drop back to demo=off)")
    ]
    assert reg.mode_issues({"demo": "on", "gcp": "sa"}) == []
    assert reg.mode_issues({"demo": "on", "gcp": "user"}) == []
    assert reg.mode_issues({}) == []


def test_config_require_appends_after_the_plugins_own_rows():
    # In-code (intrinsic) rows evaluate first, config (wiring) rows after — declaration tiers
    # stack rather than replace, so a plugin's own requirement can't be shadowed by config.
    class P(Plugin):
        name = "p"

        def switches(self):
            return [
                Switch(
                    name="a",
                    levels=("off", "on"),
                    blurb={"off": "", "on": ""},
                    requires=(Requires(when=("on",), switch="x", accepts=("y",)),),
                )
            ]

    toml = {"require": [{"switch": "a", "when": "on", "needs": "z", "accepts": ["w"]}]}
    reg = Registry([P()], config=_cfg(toml))
    msgs = [msg for _, msg in reg.mode_issues({"a": "on"})]
    assert len(msgs) == 2
    assert "x=y" in msgs[0]  # the in-code row
    assert "z=w" in msgs[1]  # the config row, after it


def test_config_require_validation_is_loud():
    # A broken [[require]] declaration fails at Registry construction (the Switch-validation
    # philosophy: loud in development, never a guard that silently stops firing). Unlike an
    # overlay's `when`, an owner axis nobody loaded is a config bug, not an inert row.
    with pytest.raises(ValueError, match="unknown switch 'nope'"):
        Registry(
            [DemoPlugin()],
            config=_cfg({"require": [{"switch": "nope", "when": "on", "needs": "gcp"}]}),
        )
    with pytest.raises(ValueError, match="non-empty subset"):  # `when` outside the owner's rungs
        Registry(
            [DemoPlugin()],
            config=_cfg({"require": [{"switch": "demo", "when": "boom", "needs": "gcp"}]}),
        )
    with pytest.raises(ValueError, match="must name a string"):  # `needs` missing
        Registry([DemoPlugin()], config=_cfg({"require": [{"switch": "demo", "when": "on"}]}))
    with pytest.raises(ValueError, match="'error' or 'warn'"):  # bad severity, via __post_init__
        Registry(
            [DemoPlugin()],
            config=_cfg(
                {"require": [{"switch": "demo", "when": "on", "needs": "gcp", "severity": "fatal"}]}
            ),
        )
    # Non-dict rows are ignored (like [[overlay]]) — junk shapes don't crash the parse.
    Registry([DemoPlugin()], config=_cfg({"require": ["junk", 3]}))


def test_compose_overlays_stack_across_plugins_in_order():
    # The whole point of the overlay LIST: several plugins each contribute, and they STACK in load
    # order (an earlier plugin's overlay is a `-f` base a later one overrides) — not one clobbering
    # the rest the way a single FOLDYARD_COMPOSE_EXTRA scalar did.
    class A(Plugin):
        name = "a"

        def compose_overlays(self, mode):
            return ["/tmp/a.yml"] if mode.get("x") == "on" else []

    class B(Plugin):
        name = "b"

        def compose_overlays(self, mode):
            return ["/tmp/b.yml"] if mode.get("y") == "on" else []

    reg = Registry([A(), B()])
    assert reg.compose_overlays({"x": "on", "y": "on"}) == ["/tmp/a.yml", "/tmp/b.yml"]
    assert reg.compose_overlays({"x": "on", "y": "off"}) == ["/tmp/a.yml"]
    assert reg.compose_overlays({}) == []


def test_gcp_minter_daemon_points_at_the_mint_log(monkeypatch, tmp_path):
    # The daemon tells the minter where to write its per-request log; the panel reads the same path.
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    env = gcp.GcpPlugin().daemons({"gcp": "logs"})["gcp-minter"]["env"]
    assert env["GCP_MINTER_LOG_FILE"] == str(tmp_path / "gcp-minter.jsonl")
    assert str(gcp._minter_log()) == env["GCP_MINTER_LOG_FILE"]  # daemon + panel can't drift


# ── declared secrets (plugins.Secret: presence, not provenance) ────────────────────────


def test_keyless_agents_declare_their_credential_only_when_on(monkeypatch):
    # Turning `claude`/`codex` on is the moment the proxy needs the real credential, so it's
    # declared as a Secret there — the TUI modal and `fy mode`'s prompt then ask for it, instead
    # of the mode going on silently with nothing to inject until the next `fy box up`.
    monkeypatch.setattr(config, "claude_keyless", lambda: "api-key")
    monkeypatch.setattr(config, "codex_keyless", lambda: "api-key")
    assert claude.ClaudePlugin().secrets({"claude": "off"}) == []
    (secret,) = claude.ClaudePlugin().secrets({"claude": "on"})
    assert secret.var == "ANTHROPIC_API_KEY" and secret.pattern == "sk-ant-api*"
    assert "console.anthropic.com" in secret.how
    (secret,) = codex.CodexPlugin().secrets({"codex": "on"})
    assert secret.var == "OPENAI_API_KEY" and secret.pattern == "sk-*"
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    (secret,) = claude.ClaudePlugin().secrets({"claude": "on"})
    assert secret.var == "CLAUDE_CODE_OAUTH_TOKEN" and secret.pattern == "sk-ant-oat*"
    # ChatGPT mode's credential is the host's ~/.codex/auth.json, not a host.env var
    monkeypatch.setattr(config, "codex_keyless", lambda: "chatgpt")
    assert codex.CodexPlugin().secrets({"codex": "on"}) == []
    monkeypatch.setattr(config, "claude_keyless", lambda: "")
    assert claude.ClaudePlugin().secrets({"claude": "on"}) == []  # not configured: no axis at all


@pytest.mark.parametrize(
    "taxonomy",
    [keyless.CLAUDE_KEYLESS, keyless.CODEX_KEYLESS, keyless.COPILOT_KEYLESS],
    ids=["claude", "codex", "copilot"],
)
def test_keyless_prefix_agrees_with_the_classifier(taxonomy):
    # the Secret's glob and box-up's prefix classifier must accept the same pastes. A rung with no
    # ``prefix`` (Copilot oauth) mints host-side and has nothing to paste, so it has no shape here.
    for spec in taxonomy.values():
        if not spec["prefix"]:
            continue
        who = keyless.classify(spec["prefix"] + "x")
        assert who is not None and who[0] == spec["env"]


def test_registry_secrets_merges_plugins_with_declared_rows(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text(
        "[[secret]]\n"
        'var = "PENPOT_TOKEN"\n'
        'label = "Penpot user token"\n'
        'how = "op read op://vault/penpot/token"\n'
        'when = { penpot = "on" }\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    reg = Registry([])
    # `when` gates a declared row exactly like an [[overlay]] — one rule for the whole config.
    assert reg.secrets({"penpot": "off"}) == []
    (secret,) = reg.secrets({"penpot": "on"})
    assert secret.var == "PENPOT_TOKEN" and secret.how.startswith("op read")
    assert secret.b64 is False and secret.pattern == ""


def test_declared_secret_pattern_can_list_whole_value_alternatives(fresh_config, tmp_path):
    # `|` in secret_ok is not private to the Copilot kind: a [[secret]] row in repo config gets the
    # same grammar. Still globs (no regex, no backtracking) — see test_pattern_is_a_glob_....
    (tmp_path / "foldyard.toml").write_text(
        '[[secret]]\nvar = "PAY_TOKEN"\npattern = "github_pat_*|gho_*|ghu_*"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    (secret,) = Registry([]).secrets({})
    assert secret.pattern == "github_pat_*|gho_*|ghu_*"
    for value in ("github_pat_abc", "gho_abc", "ghu_abc"):
        assert keyless.secret_entry(value, secret) == (value, "")
    assert keyless.secret_entry("ghp_classic", secret)[0] is None  # not one of the alternatives


def test_declared_secret_overrides_a_plugins_own(fresh_config, tmp_path):
    # A consumer retargets a plugin's hint (different vault, different wording) by declaring the
    # same var — never by editing plugin code.
    (tmp_path / "foldyard.toml").write_text(
        '[[secret]]\nvar = "FY_INJECT_GITHUB"\nlabel = "our PEM"\nhow = "ask ops"\nbase64 = true\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    reg = Registry([_Github()])
    secrets = {s.var: s for s in reg.secrets({"github": "on"})}
    assert list(secrets) == ["FY_INJECT_GITHUB"]  # merged, not duplicated
    pem = secrets["FY_INJECT_GITHUB"]
    assert pem.how == "ask ops" and pem.label == "our PEM"
    # …and the fields it DIDN'T name are inherited, not blanked: retargeting a hint must not
    # silently drop the kind's shape check (which is what re-declaring `pattern` by hand would
    # do the day the kind tightens it).
    assert pem.pattern == kinds.PEM_PATTERN


# What a row's text says reaches your computer's terminal inert: a clipboard write (OSC 52), a line
# erase and a C1 CSI, written as TOML escapes the way a box would write them.
TOML_ESC = r"\u001b]52;c;eA==\u0007\u001b[2K\u009b"


def _inert(text: str) -> bool:
    return not any(c in text for c in "\x1b\x07\x9b") and "\\x1b]52;c;eA==" in text


def test_a_declared_secrets_label_and_hint_reach_the_prompt_as_text(fresh_config, tmp_path):
    # The capture prompt is where a credential gets pasted: what it says must be what it shows.
    (tmp_path / "foldyard.toml").write_text(
        f'[[secret]]\nvar = "PENPOT_TOKEN"\nlabel = "Penpot{TOML_ESC}"\nhow = "op{TOML_ESC}"\n'
        'pattern = "pp-*"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    (secret,) = Registry([]).secrets({})
    assert _inert(secret.label) and _inert(secret.how)
    lines: list[str] = []
    status = keyless.ensure_secret(
        tmp_path / "host.env", secret, interactive=True, prompt=lambda _q: "x", echo=lines.append
    )
    assert status == "mismatch"  # …and its refusal names the label too
    assert _inert("\n".join(lines)) and "doesn't look like Penpot\\x1b]52" in lines[-1]
    assert _inert(kinds._secret_hint("PENPOT_TOKEN", ""))  # the doctor row's copy of the hint


def test_an_inject_rows_label_reaches_fy_mode_as_text(fresh_config, tmp_path):
    # The label is free text, shown as `fy mode`'s blurb for the switch and the proxy's label.
    (tmp_path / "foldyard.toml").write_text(
        f'[[inject]]\nswitch = "penpot"\nhost = "penpot.example"\nlabel = "Penpot{TOML_ESC}"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert _inert(devmode.mode_blurb()[("penpot", "on")])
    (rule,) = devmode.registry().proxy_rules({"penpot": "on"})
    assert _inert(rule.label)


# The names in a row are identifiers — a switch (also a TUI widget id), a host, a header — and no
# real one holds a character a terminal acts on. They reach `fy mode`, its refusals, the capture
# prompt and the proxy's labels, so such a row is refused where it's read, like any malformed row,
# with the value shown as text in the refusal.
@pytest.mark.parametrize(
    "row",
    [
        f'switch = "pp{TOML_ESC}"\nhost = "penpot.example"\n',
        f'switch = "pp"\nhost = "penpot{TOML_ESC}.example"\n',
        f'switch = "pp"\nhost = "penpot.example"\npath_prefix = "/mcp{TOML_ESC}"\n',
        f'switch = "pp"\nhost = "penpot.example"\nheader = "X-Token{TOML_ESC}"\n',
        f'switch = "pp"\nhost = "penpot.example"\nbox_env = {{ PP_TOKEN = "x{TOML_ESC}" }}\n',
        f'switch = "gh{TOML_ESC}"\nkind = "github-app"\napp_id = 1\ninstallation_id = 2\n',
    ],
)
def test_an_inject_row_whose_names_hold_escapes_is_refused_as_text(fresh_config, tmp_path, row):
    (tmp_path / "foldyard.toml").write_text(f"[[inject]]\n{row}")
    fresh_config(FOLDYARD_REPO=tmp_path)
    with pytest.raises(ValueError, match="character a terminal acts on") as e:
        devmode.registry()
    assert _inert(str(e.value))


@pytest.mark.parametrize(
    "fields",
    [
        f'switch = "pp{TOML_ESC}"\nwhen = "on"\nneeds = "gcp"\naccepts = "sa"\n',
        f'switch = "pp"\nwhen = "on"\nneeds = "gcp{TOML_ESC}"\naccepts = "sa"\n',
        f'switch = "pp"\nwhen = "on"\nneeds = "gcp"\naccepts = ["sa{TOML_ESC}"]\n',
        f'switch = "pp"\nwhen = "on{TOML_ESC}"\nneeds = "gcp"\naccepts = "sa"\n',
        f'switch = "pp"\nwhen = "on"\nneeds = "gcp"\nseverity = "warn{TOML_ESC}"\n',
    ],
)
def test_a_requirement_whose_names_hold_escapes_is_refused_as_text(fresh_config, tmp_path, fields):
    # Its switch, needs and levels are spelled into `fy mode`'s refusal of a combination.
    (tmp_path / "foldyard.toml").write_text(
        f'[[inject]]\nswitch = "pp"\nhost = "penpot.example"\n[[require]]\n{fields}'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    # Some of these were refused already (an unknown switch, a level that isn't one), each naming
    # the value as text; `needs` and `accepts` were taken as written.
    with pytest.raises(ValueError) as e:
        devmode.registry()
    assert _inert(str(e.value))


@pytest.mark.parametrize("field", ["message", "reason"])
def test_a_declared_requirements_words_reach_fy_mode_as_text(fresh_config, tmp_path, field):
    # `fy mode` prints a [[require]] row's message (or reason) when it refuses a combination.
    (tmp_path / "foldyard.toml").write_text(
        '[[inject]]\nswitch = "penpot"\nhost = "penpot.example"\n'
        f'[[require]]\nswitch = "penpot"\nwhen = "on"\nneeds = "gcp"\naccepts = "sa"\n'
        f'{field} = "needs sa{TOML_ESC}"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    issues = devmode.registry().mode_issues({"penpot": "on"})
    assert issues and all(_inert(message) for _severity, message in issues)


@pytest.mark.parametrize(
    "row",
    [
        '[[secret]]\nlabel = "nameless"\n',  # no var at all
        '[[secret]]\nvar = ""\n',  # empty
        '[[secret]]\nvar = "NOT A NAME"\n',  # spaces
        '[[secret]]\nvar = "GOOD=EVIL\\nALSO_EVIL"\n',  # would append EXTRA host.env lines
    ],
)
def test_declared_secret_var_must_be_an_env_name(fresh_config, tmp_path, row):
    # `var` is written verbatim as a host.env KEY, one `KEY=value` per line — so anything outside an
    # env identifier is unreadable by the supervisor's parser or, with a newline, a way to append
    # entries. Loud at Registry construction, like a malformed [[require]].
    (tmp_path / "foldyard.toml").write_text(row)
    fresh_config(FOLDYARD_REPO=tmp_path)
    with pytest.raises(ValueError, match="environment-variable name"):
        Registry([]).secrets({})


# ── doctor checks + one-click fixes (proxy owns mitmproxy/CA; a kind owns its credential's) ──


def test_proxy_owns_mitmproxy_and_ca_doctor_checks_not_an_injector(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)  # a consumer that opted in
    monkeypatch.setattr(config, "host_env_file", lambda: tmp_path / "host.env")
    ctx = _ctx()
    proxy_checks = [name for _, name, _ in proxy.ProxyPlugin().doctor_checks(ctx)]
    inject_checks = [name for _, name, _ in _Github().doctor_checks(ctx)]
    # the proxy framework owns these — an injector is just a rule that rides it
    assert "mitmproxy" in proxy_checks and "mitm CA" in proxy_checks
    assert "mitmproxy" not in inject_checks and "mitm CA" not in inject_checks
    # …and each kind keeps its own credential's rows
    assert "github PEM" in inject_checks and "github-user gh CLI" in inject_checks


def _proxy_doctor_names(monkeypatch, *, proxy_declared: bool, github_declared: bool, mode: dict):
    monkeypatch.setattr(config, "proxy_enabled", lambda: proxy_declared)
    rows = _GITHUB_ROWS if github_declared else []
    monkeypatch.setattr(config, "inject_specs", lambda: rows)
    reg = Registry([inject.InjectPlugin(), proxy.ProxyPlugin()])
    ctx = DoctorContext(
        deep=False,
        run=devmode._run,
        which=devmode._which,
        result=devmode._result,
        probe=lambda _port: False,
        mode=mode,
    )
    (plugin,) = [p for p in reg.plugins if isinstance(p, proxy.ProxyPlugin)]
    return [name for _, name, _ in plugin.doctor_checks(ctx)]


def test_proxy_doctor_silent_for_a_consumer_the_proxy_never_serves(monkeypatch):
    # The rows are gated the SAME as daemons()/derive_env(): a consumer with no [proxy] and no
    # injector that could ever ride the proxy gets NO proxy rows. They used to be unconditional,
    # so such a consumer's `fy doctor` was rc 1 forever, saying "the box always routes through
    # it" — false for it (found on the Linux rig, 2026-09-13).
    names = _proxy_doctor_names(
        monkeypatch, proxy_declared=False, github_declared=False, mode={"github": "off"}
    )
    assert names == []


def test_proxy_doctor_all_rows_for_a_declared_injector_even_while_off(monkeypatch):
    # No [proxy], but a github row is declared: the box is routed through the proxy from create
    # time even with github off (so switching it on needs no recreate), so the supervisor runs the
    # listener and the doctor checks it — along with the mitmproxy/CA prerequisites.
    names = _proxy_doctor_names(
        monkeypatch, proxy_declared=False, github_declared=True, mode={"github": "off"}
    )
    assert {"mitmproxy", "mitm CA", "egress proxy"} <= set(names)


def test_proxy_doctor_listener_row_once_an_injector_is_active(monkeypatch):
    names = _proxy_doctor_names(
        monkeypatch, proxy_declared=False, github_declared=True, mode={"github": "on"}
    )
    assert "egress proxy" in names


def test_proxy_doctor_all_rows_for_an_opted_in_consumer(monkeypatch):
    # [proxy] declared ⇒ Phase A′ always-on: the listener is desired in EVERY mode, so all three
    # rows show even fully off (no injector at all).
    names = _proxy_doctor_names(
        monkeypatch, proxy_declared=True, github_declared=False, mode={"github": "off"}
    )
    assert names == ["mitmproxy", "mitm CA", "egress proxy"]


def test_dump_doctor_checks_and_fixes(monkeypatch, tmp_path):
    # The dump axis serves the Auth0 sim over HTTPS; mkcert (+ nss's certutil) + a generated cert
    # make it locally trusted. All WARN, not fail: dump-browse still works (click through the cert),
    # so these must never block `foldyard doctor`/verify.
    monkeypatch.setattr(config, "repo_root", lambda: tmp_path)
    # The plugin reads the harness dir from config now (was a hardcoded constant) — pin it so the
    # unit test doesn't depend on the real foldyard.toml / lru_cache ordering.
    sim_rel = "apps/web/tests/auth0-simulator"
    monkeypatch.setattr(config, "auth0_sim_dir", lambda: sim_rel)
    cert = tmp_path / sim_rel / ".certs-local/localhost.pem"

    def rows(present):
        ctx = DoctorContext(
            deep=False,
            run=devmode._run,
            which=lambda c: c in present,
            result=devmode._result,
            probe=lambda _p: False,
        )
        return {n: s for s, n, _ in auth0_sim.Auth0SimPlugin().doctor_checks(ctx)}

    # nothing installed + no cert → all three warn
    assert rows(set()) == {"mkcert": "warn", "mkcert nss": "warn", "sim cert": "warn"}
    # libs present but cert still missing → "sim cert" stays warn (this is what bit the first run)
    assert rows({"mkcert", "certutil"})["sim cert"] == "warn"
    # generate the cert file → "sim cert" goes ok
    cert.parent.mkdir(parents=True)
    cert.write_text("x")
    assert rows({"mkcert", "certutil"}) == {"mkcert": "ok", "mkcert nss": "ok", "sim cert": "ok"}

    # one fix per check; all NON-INTERACTIVE (no sudo / no `mkcert -install` in a button)
    fixes = {f.check: f for f in auth0_sim.Auth0SimPlugin().doctor_fixes()}
    assert set(fixes) == {"mkcert", "mkcert nss", "sim cert"}
    assert fixes["mkcert"].cmd[:2] == ["brew", "install"]
    gen = " ".join(fixes["sim cert"].cmd)
    assert "mkcert -install" not in gen  # never the sudo trust step in a button
    assert "localhost" in gen  # generates the cert
    assert "restart" in gen  # …and bounces the sim so it actually serves it (the footgun)


def test_auth0_axis_pins_no_recipe_env():
    # The auth0 overlays are config-only [[overlay]] entries now (their layering + the auth0=real
    # ∧ gcp=sa gating is covered in test_posture_overlays_*). What stays plugin-side: the axis pins
    # NO recipe env — the sim's published port is [ports].SIM_PORT (per-worktree), templated INSIDE
    # the overlay, never a derive_env pin that would force every worktree onto one host port.
    plugin = auth0_sim.Auth0SimPlugin()
    assert plugin.derive_env({"auth0": "sim"}) == {}
    assert plugin.derive_env({"auth0": "real"}) == {}


def test_auth0_sim_with_staging_storage_is_a_warn_not_error():
    # The auth0=real ∧ gcp=sa overlay gating lives in [[overlay]].when now (test_posture_overlays_*).
    # What stays plugin-side: sim login (local dump DB) with storage=staging (REAL buckets) is a
    # mixed-data-planes hybrid — a WARN, never an error.
    plugin = auth0_sim.Auth0SimPlugin()
    issues = list(plugin.mode_issues({"auth0": "sim", "storage": "staging"}))
    assert issues and issues[0][0] == "warn"
    assert list(plugin.mode_issues({"auth0": "sim", "storage": "local"})) == []


# ── llm plugin (the llm axis: mock/cassettes vs real Vertex; Tangible-bound like auth0-sim) ──


def test_llm_axis_gated_on_declared_table(monkeypatch):
    from foldyard.plugins import llm as llm_mod

    monkeypatch.setattr(config, "llm_declared", lambda: False)
    assert llm_mod.LlmPlugin().switches() == []
    monkeypatch.setattr(config, "llm_declared", lambda: True)
    (axis,) = llm_mod.LlmPlugin().switches()
    assert axis.name == "llm" and axis.levels == ("off", "record", "live")
    assert axis.default == "off"


def test_llm_requires_sa_identity():
    # Real LLM traffic consumes the ADC that only gcp=sa grants — refused otherwise via the
    # CONSUMER's `[[require]]` row (Tangible's wiring routes record/live through Vertex; the
    # plugin itself is provider-agnostic and declares no requirement at all): an ERROR carrying
    # the full fix, evaluated by the registry; clean under gcp=sa, and under gcp=user (a
    # superset of sa — escalation never strands llm).
    from conftest import make_config
    from foldyard.plugins import llm as llm_mod

    # The same row Tangible's foldyard.toml (and conftest.FULL_TOML) declares.
    toml = {
        "plugins": {"llm": {}},
        "require": [
            {
                "switch": "llm",
                "when": ["record", "live"],
                "needs": "gcp",
                "accepts": ["sa", "user"],
                "reason": "the runtime-SA identity",
            }
        ],
    }
    with config.using(make_config(toml)):
        (axis,) = llm_mod.LlmPlugin().switches()
    assert axis.requires == ()  # the PLUGIN declares nothing — the coupling is config
    reg = Registry([llm_mod.LlmPlugin()], config=make_config(toml))
    issues = reg.mode_issues({"llm": "record", "gcp": "off"})
    assert issues and issues[0][0] == "error" and "gcp=sa llm=record" in issues[0][1]
    assert reg.mode_issues({"llm": "live", "gcp": "sa"}) == []
    assert reg.mode_issues({"llm": "live", "gcp": "user"}) == []
    assert reg.mode_issues({"llm": "off", "gcp": "off"}) == []
    # An ABSENT identity axis (gcp not loaded at all) is still the error — the requirement
    # is unmet either way (the Requires absence semantics).
    assert [sev for sev, _ in reg.mode_issues({"llm": "record"})] == ["error"]
    # …while an absent OWNER key reads as the axis's default (llm=off), like everywhere else
    # in the posture substrate — no requirement fires.
    assert reg.mode_issues({}) == []


def test_registry_mode_issues_merges_across_plugins():
    # Config-declared `[[require]]` rows (FULL_TOML's llm→gcp + storage→gcp) AND the hook
    # issues (auth0's combination warn) all land in one merged list. Full config bound so the
    # gcp/storage/llm axes exist (they self-gate on the gcp project / a storage overlay / the
    # [plugins.llm] table).
    from conftest import FULL_TOML, make_config
    from foldyard.plugins import llm as llm_mod

    reg = Registry(
        [gcp.GcpPlugin(), auth0_sim.Auth0SimPlugin(), llm_mod.LlmPlugin()],
        config=make_config(FULL_TOML),
    )
    issues = reg.mode_issues({"gcp": "off", "storage": "staging", "llm": "record", "auth0": "sim"})
    severities = [sev for sev, _ in issues]
    assert severities.count("error") == 2  # storage needs sa + llm needs sa ([[require]] rows)
    assert severities.count("warn") == 1  # auth0=sim × storage=staging (the hook)


def test_proxy_running_doctor_check_uses_the_port_probe(monkeypatch):
    # The runtime "egress proxy" check FAILs when the port probe says down (Phase A′ always-routes,
    # so a down proxy is why box requests hang) and OKs when it's up. Opted in explicitly: the
    # ambient checkout's toml declares no [proxy].
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    down = {
        name: status
        for status, name, _ in proxy.ProxyPlugin().doctor_checks(_ctx(probe=lambda _p: False))
    }
    up = {
        name: status
        for status, name, _ in proxy.ProxyPlugin().doctor_checks(_ctx(probe=lambda _p: True))
    }
    assert down["egress proxy"] == "fail" and up["egress proxy"] == "ok"


def test_doctor_fixes_match_their_checks_and_are_runnable():
    reg = Registry([gcp.GcpPlugin(), _Github(), proxy.ProxyPlugin()])
    fixes = {f.check: f for f in reg.doctor_fixes()}
    # each fix repairs a real check name, and the commands are the non-interactive ones. No
    # `brew install gh` any more: the gh-cli kind runs `gh` on the operator's computer, and how
    # that's installed is theirs (ADR-0031) — a macOS-only button on every host was the wrong
    # answer anyway.
    assert set(fixes) == {"mitmproxy", "mitm CA"}
    assert fixes["mitmproxy"].cmd[:3] == ["uv", "tool", "install"]
    assert "--editable" in fixes["mitmproxy"].cmd  # reinstall foldyard (mitmproxy is a core dep)
    # the button runs exactly what the doctor row / preflight TELL a reader to run
    assert fixes["mitmproxy"].cmd == proxy.host_install_cmd()
    # the CA fix shells the venv python at mitmproxy's CertStore — no server, no port
    assert fixes["mitm CA"].cmd[1] == "-c" and "CertStore.create_store" in fixes["mitm CA"].cmd[2]


def test_host_install_hint_is_editable_from_source_else_the_bare_name(monkeypatch, tmp_path):
    # ONE reinstall for every "mitmproxy is missing" surface (doctor row, preflight, the PyJWT
    # error, the TUI button): a from-source install is reinstalled from its checkout — a bare
    # `uv tool install foldyard` on top of an editable would silently swap it for PyPI's — else
    # the bare name. mitmproxy + PyJWT are core, so no extra. Never `uv tool upgrade`: it
    # re-resolves the receipt as it stands, keeping any override that strips them (the box's
    # install shape). Quoted for the shell (a checkout path may carry a space).
    src = tmp_path / "fy src"
    monkeypatch.setattr(proxy, "_foldyard_src", lambda: src)
    assert proxy.host_install_cmd() == ["uv", "tool", "install", "--force", "--editable", str(src)]
    assert proxy.host_install_hint() == f"uv tool install --force --editable '{src}'"
    monkeypatch.setattr(proxy, "_foldyard_src", lambda: None)
    assert proxy.host_install_hint() == "uv tool install --force foldyard"


def test_mitmproxy_doctor_row_names_the_reinstall(monkeypatch):
    # `just foldyard install` was the origin monorepo's spelling of foldyard's OWN dev recipe —
    # no consumer has it, and the standalone checkout says `just install`. The row must carry
    # the uv command a reader can run wherever they are.
    monkeypatch.setattr(proxy, "mitmdump_path", lambda: None)
    monkeypatch.setattr(proxy, "_foldyard_src", lambda: None)
    # The rows are gated on the proxy serving this consumer; say so rather than inherit it.
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    rows = {
        name: (status, detail) for status, name, detail in proxy.ProxyPlugin().doctor_checks(_ctx())
    }
    status, detail = rows["mitmproxy"]
    assert status == "fail"
    assert "uv tool install --force foldyard" in detail
    assert "just" not in detail


# ── box_args (the box env/mounts hooks, ADR-0015) ────────────────────────────────────
# an [[inject]] row contributes only its box_env dummies (test_inject_kinds.py); the CA mount +
# proxy env are the proxy plugin's.


def test_proxy_box_args_mounts_ca_and_proxy_env(monkeypatch, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    args = proxy.ProxyPlugin().box_args({"FY_PROXY": "h:8088", "PODMAN_PROJECT": "tangible-podman"})
    # CA trust (ambient part) — mount + the ADDITIVE NODE_EXTRA_CA_CERTS
    assert f"{ca}:/etc/dev-proxy-ca.pem:ro" in args
    assert "NODE_EXTRA_CA_CERTS=/etc/dev-proxy-ca.pem" in args
    # routing (always-route part) — proxy env + the BUNDLE-REPLACING vars pointed at the COMBINED
    # bundle (system roots + mitm CA), so capture=off TLS-passthrough's real certs still verify.
    assert "HTTPS_PROXY=http://h:8088" in args
    # Loopback is unconditional; nothing else is hardcoded (see the no_proxy tests below).
    assert any("NO_PROXY=" in a and "localhost,127.0.0.1" in a for a in args)
    assert "REQUESTS_CA_BUNDLE=/etc/dev-proxy-ca-combined.pem" in args
    assert "GIT_SSL_CAINFO=/etc/dev-proxy-ca-combined.pem" in args
    assert (
        "SSL_CERT_FILE=/etc/dev-proxy-ca-combined.pem" in args
    )  # OpenSSL/uv/curl trust the proxy CA
    # gcloud's own transports read neither: `gsutil` failed every decrypted Google host without
    # it, retrying for minutes (live, 2026-10-06), once `@cloud` left the passthrough default.
    assert "CLOUDSDK_CORE_CUSTOM_CA_CERTS_FILE=/etc/dev-proxy-ca-combined.pem" in args
    assert "GH_TOKEN=x" not in args  # a dummy token is an injector row's box_env, not the proxy's


def test_proxy_box_args_route_node_and_npm_through_the_proxy(fresh_config, monkeypatch, tmp_path):
    # Node's fetch() is undici, which ignores HTTPS_PROXY unless NODE_USE_ENV_PROXY is set: without
    # it a request goes direct and the VM firewall refuses it (ECONNREFUSED on a raw IP, nothing
    # naming a proxy). A postinstall script fetching with node-fetch (supabase's CLI download)
    # reads only npm's own setting. Same address as the rest of the box's proxy env.
    ca = tmp_path / "ca.pem"
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    (tmp_path / "foldyard.toml").write_text("[proxy]\n")
    fresh_config(FOLDYARD_REPO=tmp_path)
    args = proxy.ProxyPlugin().box_args({"FY_PROXY": "h:8088", "PODMAN_PROJECT": "p"})
    assert "NODE_USE_ENV_PROXY=1" in args
    assert "npm_config_https_proxy=http://h:8088" in args
    assert "npm_config_proxy=http://h:8088" in args
    # Routing only, like HTTPS_PROXY: an unrouted box gets none of them.
    unrouted = proxy.ProxyPlugin().box_args({"PODMAN_PROJECT": "p"})
    assert not any(a.startswith(("NODE_USE_ENV_PROXY", "npm_config_")) for a in unrouted)


def test_proxy_box_args_leave_a_node_or_npm_setting_to_the_box_env(
    fresh_config, monkeypatch, tmp_path
):
    # These are defaults, not wiring: `[box].env` may restate them (the TZ rule — one value per
    # key, so the winner is never the engine's pick between two `-e`). npm reads its settings
    # case-insensitively, so the consumer's spelling counts whatever its case.
    ca = tmp_path / "ca.pem"
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    (tmp_path / "foldyard.toml").write_text(
        '[proxy]\n[box]\nenv = { NODE_USE_ENV_PROXY = "0", NPM_CONFIG_HTTPS_PROXY = "http://x" }\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    args = proxy.ProxyPlugin().box_args({"FY_PROXY": "h:8088", "PODMAN_PROJECT": "p"})
    assert not any(
        a.lower().startswith(("node_use_env_proxy=", "npm_config_https_proxy=")) for a in args
    )
    assert "npm_config_proxy=http://h:8088" in args  # the one it didn't restate


def _no_proxy_value(args: list[str]) -> str:
    return next(a.split("=", 1)[1] for a in args if a.startswith("NO_PROXY="))


def test_no_proxy_is_loopback_plus_plugins_plus_consumer(fresh_config, monkeypatch, tmp_path):
    # The three sources, and the point of the split: foldyard names NO consumer service. The
    # consumer's list carries {project}, which expands to the compose project name so ONE entry
    # covers every worktree's container-name prefix.
    ca = tmp_path / "ca.pem"
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    (tmp_path / "foldyard.toml").write_text(
        '[proxy]\nno_proxy = ["{project}-postgres", "redis"]\n'
        '[plugins.gcp-metadata]\nproject = "acme-staging"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    reg = Registry([proxy.ProxyPlugin(), gcp.GcpPlugin()])
    args = reg.box_args({"FY_PROXY": "h:8088", "PODMAN_PROJECT": "acme-podman"})
    hosts = _no_proxy_value(args).split(",")
    assert hosts[:2] == ["localhost", "127.0.0.1"]  # core, unconditional
    assert "metadata-emulator" in hosts  # the gcp plugin's OWN service, via the hook
    assert "acme-podman-postgres" in hosts  # {project} expanded
    assert "redis" in hosts


def test_no_proxy_omits_an_unconfigured_plugins_service(fresh_config, monkeypatch, tmp_path):
    # The hook is CONFIG-gated, not mode-gated: no [plugins.gcp-metadata] ⇒ no emulator to bypass.
    # (Mode-gating would be worse than useless — NO_PROXY is baked at box create, so a bypass that
    # appeared only on an active rung would be missing from a box created while the rung was off.)
    ca = tmp_path / "ca.pem"
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    (tmp_path / "foldyard.toml").write_text("[proxy]\n")
    fresh_config(FOLDYARD_REPO=tmp_path)
    reg = Registry([proxy.ProxyPlugin(), gcp.GcpPlugin()])
    args = reg.box_args({"FY_PROXY": "h:8088", "PODMAN_PROJECT": "p"})
    assert _no_proxy_value(args) == "localhost,127.0.0.1"


def test_no_proxy_refuses_a_dotted_entry(fresh_config, tmp_path):
    # Repo config, so the box can write it — and NO_PROXY is a STRONGER exemption than
    # [proxy] passthrough: a bypassed host never reaches the proxy, so it is neither captured nor
    # refused by default_deny. Stack names are single DNS labels, so refusing dots admits every
    # real use and structurally excludes every public host.
    (tmp_path / "foldyard.toml").write_text('[proxy]\nno_proxy = ["api.anthropic.com"]\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    with pytest.raises(SystemExit, match="may not contain dotted names"):
        config.proxy_no_proxy()


def test_no_proxy_admits_a_localhost_alias(fresh_config, tmp_path):
    # The one dotted shape that is NOT a public host: a name under `.localhost`. RFC 6761 makes
    # resolvers answer those with loopback and never send them upstream, so in the box such a
    # name can only ever reach the box itself or an in-stack network alias — a consumer gives a
    # gateway service one (`supabase.localhost`) so a single NEXT_PUBLIC_* URL works from the
    # browser on the host AND from a container. The invariant survives: no dotted entry can
    # name a public host.
    (tmp_path / "foldyard.toml").write_text(
        '[proxy]\nno_proxy = ["supabase.localhost", "Kong.LocalHost", "a.b.localhost", "redis"]\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.proxy_no_proxy() == [
        "supabase.localhost",
        "Kong.LocalHost",
        "a.b.localhost",
        "redis",
    ]


@pytest.mark.parametrize(
    "entry",
    [
        "*.localhost",  # a glob bypasses wholesale — refused whatever the suffix
        ".localhost",  # a bare suffix (curl's "every name under") — an empty label, refused
        "supabase..localhost",  # empty label
        "supabase.localhost.",  # a trailing dot: the FQDN spelling, not the alias
        "localhost.evil.com",  # `.localhost` in the middle is not the RFC 6761 TLD
        "supabase.localhos",  # the near-miss
    ],
)
def test_no_proxy_localhost_exemption_is_exact(fresh_config, tmp_path, entry):
    (tmp_path / "foldyard.toml").write_text(f'[proxy]\nno_proxy = ["{entry}"]\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    with pytest.raises(SystemExit, match="may not contain dotted names"):
        config.proxy_no_proxy()


def test_proxy_box_args_ambient_ca_without_routing(monkeypatch, tmp_path):
    # AMBIENT CA: the CA exists but no proxy mode set FY_PROXY → mount + additively trust it, but
    # DON'T route and DON'T set the bundle-replacing vars (they'd break every non-proxied HTTPS).
    ca = tmp_path / "ca.pem"
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    args = proxy.ProxyPlugin().box_args({"PODMAN_PROJECT": "p"})
    assert f"{ca}:/etc/dev-proxy-ca.pem:ro" in args
    assert "NODE_EXTRA_CA_CERTS=/etc/dev-proxy-ca.pem" in args
    assert not any("HTTPS_PROXY" in a for a in args)  # no routing
    assert not any(  # bundle-replacing vars are routing-only, never ambient
        "REQUESTS_CA_BUNDLE" in a
        or "GIT_SSL_CAINFO" in a
        or "SSL_CERT_FILE" in a
        or "CLOUDSDK_CORE_CUSTOM_CA_CERTS_FILE" in a
        for a in args
    )


def test_proxy_box_args_off_is_empty(monkeypatch, tmp_path):
    # No CA on the Mac AND no routing → nothing (point MITMPROXY_CA at a missing file: the default
    # ~/.mitmproxy CA may actually exist on a dev machine, which would otherwise add ambient args).
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "nope.pem"))
    assert proxy.ProxyPlugin().box_args({"PODMAN_PROJECT": "p"}) == []


def test_proxy_box_args_missing_ca_blocks_box_up(monkeypatch, tmp_path):
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "nope.pem"))
    with pytest.raises(SystemExit, match="no CA"):
        proxy.ProxyPlugin().box_args({"FY_PROXY": "h:8088", "PODMAN_PROJECT": "p"})


def test_stage_ca_copies_under_checkout_and_repoints_env(monkeypatch, tmp_path):
    # The machine mounts only repo+worktrees, so stage_ca_for_box copies the CA under the checkout
    # (VM-visible) and re-points MITMPROXY_CA there, so box_args mounts a bind-able source.
    src = tmp_path / "mitm" / "mitmproxy-ca-cert.pem"
    src.parent.mkdir()
    src.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(src))
    checkout = tmp_path / "repo"
    checkout.mkdir()
    staged = proxy.stage_ca_for_box(str(checkout), "dev-stack")
    assert staged is not None
    assert staged == checkout / "dev-stack/.devbox-ca/mitmproxy-ca-cert.pem"
    assert staged.read_text() == "CERT"
    assert os.environ["MITMPROXY_CA"] == str(staged)
    # idempotent: a re-run (MITMPROXY_CA now points at the staged copy) must not self-copy/throw
    assert proxy.stage_ca_for_box(str(checkout), "dev-stack") == staged


def test_stage_ca_noop_without_ca(monkeypatch, tmp_path):
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "nope.pem"))
    assert proxy.stage_ca_for_box(str(tmp_path / "repo"), "dev-stack") is None


PEM = "-----BEGIN CERTIFICATE-----\nMIIBfake+/=\nQUJD\n-----END CERTIFICATE-----\n"


def test_guest_ca_pem_is_the_certificate_text(monkeypatch, tmp_path):
    # What the walled VM's boot provisioning embeds: the CA as plain PEM (CRLF normalised).
    ca = tmp_path / "mitm" / "mitmproxy-ca-cert.pem"
    ca.parent.mkdir()
    ca.write_text(PEM.replace("\n", "\r\n"))
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    assert proxy.guest_ca_pem() == PEM


def test_guest_ca_pem_is_none_without_a_ca(monkeypatch, tmp_path):
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "nope.pem"))
    assert proxy.guest_ca_pem() is None


@pytest.mark.parametrize(
    "text",
    [
        PEM + "__FY_PROXY_CA__\nrm -rf /\n",  # the heredoc terminator, then a root command
        PEM.replace("QUJD", "QU$(id)JD"),  # anything outside the base64 alphabet
        "-----BEGIN PRIVATE KEY-----\nQUJD\n-----END PRIVATE KEY-----\n",  # never a key
        "",
    ],
)
def test_guest_ca_pem_refuses_anything_but_certificates(monkeypatch, tmp_path, text):
    # The PEM lands in a script ROOT runs at every boot, inside a quoted heredoc. Only certificate
    # blocks of the base64 alphabet go in, so nothing in the file can end the heredoc early.
    ca = tmp_path / "ca.pem"
    ca.write_text(text)
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    with pytest.raises(ValueError, match="certificate"):
        proxy.guest_ca_pem()


def test_guest_ca_pem_never_reads_the_staged_copy(monkeypatch, tmp_path):
    # stage_ca_for_box re-points MITMPROXY_CA at a copy under the CHECKOUT, which the box can
    # write. The guest's root-owned trust must come from your computer's own CA, never that copy.
    src = tmp_path / "mitm" / "mitmproxy-ca-cert.pem"
    src.parent.mkdir()
    src.write_text(PEM)
    monkeypatch.setenv("MITMPROXY_CA", str(src))
    (tmp_path / "repo").mkdir()
    proxy.stage_ca_for_box(str(tmp_path / "repo"), ".")
    with pytest.raises(ValueError, match="staged"):
        proxy.guest_ca_pem()


def test_ensure_ca_generates_only_a_missing_ca(monkeypatch, tmp_path):
    ran: list[list[str]] = []
    monkeypatch.setattr(proxy.subprocess, "run", lambda argv, **kw: ran.append(argv))
    monkeypatch.setattr(proxy, "_proxy_confdir", lambda: tmp_path / "mitm")
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "mitm" / "mitmproxy-ca-cert.pem"))
    proxy.ensure_ca()
    assert ran == [proxy.generate_ca_argv()]  # the same call the doctor's "generate CA" makes
    (tmp_path / "mitm").mkdir()
    (tmp_path / "mitm" / "mitmproxy-ca-cert.pem").write_text(PEM)
    proxy.ensure_ca()
    assert len(ran) == 1


def test_ensure_ca_refuses_a_missing_file_generation_cannot_name(monkeypatch, tmp_path):
    # mitmproxy names what it generates (`mitmproxy-ca-cert.pem` in the confdir); it can't be
    # told another file name. Generating anyway would leave the configured file missing — and
    # a copy renamed into place would be a CA the proxy (mitmproxy's default confdir) never
    # signs with. So nothing runs, and the error names the file and the name it would take.
    ran: list[list[str]] = []
    monkeypatch.setattr(proxy.subprocess, "run", lambda argv, **kw: ran.append(argv))
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "corp" / "my-ca.pem"))
    with pytest.raises(ValueError, match=r"my-ca\.pem.*mitmproxy-ca-cert\.pem"):
        proxy.ensure_ca()
    assert ran == []


def test_ensure_ca_refuses_a_missing_ca_outside_the_proxys_own_confdir(monkeypatch, tmp_path):
    # mitmdump runs with mitmproxy's default confdir, so that is the CA it signs with whatever
    # MITMPROXY_CA says. Generating a CA anywhere else — even under mitmproxy's own file name —
    # would hand the walled VM a CA the proxy never signs with: stack HTTPS still fails, now
    # with a CA that looks right. So only the proxy's own CA is ever generated.
    ran: list[list[str]] = []
    monkeypatch.setattr(proxy.subprocess, "run", lambda argv, **kw: ran.append(argv))
    monkeypatch.setattr(proxy, "_proxy_confdir", lambda: tmp_path / "own")
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "corp" / "mitmproxy-ca-cert.pem"))
    with pytest.raises(ValueError, match=r"corp/mitmproxy-ca-cert\.pem.*own/mitmproxy-ca-cert"):
        proxy.ensure_ca()
    assert ran == []


def test_generating_the_ca_writes_the_proxys_own_confdir_whatever_mitmproxy_ca_says(
    monkeypatch, tmp_path
):
    # The doctor's "generate CA" fix runs this argv too, so it must write where mitmdump signs
    # from — not beside a MITMPROXY_CA that names a copy elsewhere (e.g. the staged one).
    monkeypatch.setattr(proxy, "_proxy_confdir", lambda: tmp_path / "own")
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "elsewhere" / "mitmproxy-ca-cert.pem"))
    script = proxy.generate_ca_argv()[-1]
    assert repr(str(tmp_path / "own")) in script and "elsewhere" not in script


def test_ensure_ca_leaves_an_existing_file_of_any_name_alone(monkeypatch, tmp_path):
    ran: list[list[str]] = []
    monkeypatch.setattr(proxy.subprocess, "run", lambda argv, **kw: ran.append(argv))
    ca = tmp_path / "my-ca.pem"
    ca.write_text(PEM)
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    proxy.ensure_ca()
    assert ran == []


def test_doctor_generate_ca_fix_is_the_shared_argv():
    fixes = {f.label: f.cmd for f in proxy.ProxyPlugin().doctor_fixes()}
    assert fixes["generate CA"] == proxy.generate_ca_argv()


def test_gcp_box_args_empty_without_project(monkeypatch):
    # Gated on `[plugins.gcp-metadata].project` — a generic consumer that hasn't configured gcp
    # gets NO box wiring (no malformed `…@.iam…` label, no emulator host its stack lacks).
    monkeypatch.setattr(config, "gcp_project", lambda: "")
    assert gcp.GcpPlugin().box_args({"PODMAN_PROJECT": "p"}) == []


def test_gcp_box_args_are_mode_independent(monkeypatch):
    # The box wiring no longer depends on the mode (no more `user` relabel) — so switching the gcp
    # rung never re-bakes the box. Always (when gcp is CONFIGURED): the read-only SA label, the
    # userEscalatable marker, and the emulator host. The rung is served by the live Mac minter.
    monkeypatch.setattr(config, "gcp_project", lambda: "p")  # gcp configured → wiring emitted
    monkeypatch.setenv("DEVBOX_LOG_SA", "box@p.iam.gserviceaccount.com")
    expected = [
        "--label",
        "gcp.serviceAccount=box@p.iam.gserviceaccount.com",
        "--label",
        "gcp.userEscalatable=1",
        # GCE_METADATA_HOST for the google-auth libraries, GCE_METADATA_ROOT for the gcloud CLI
        # (the box runs gcloud), GCE_METADATA_IP for python google-auth's ADC-detection ping
        # (which ignores HOST) — all three point at the emulator.
        "-e",
        "GCE_METADATA_HOST=metadata-emulator:80",
        "-e",
        "GCE_METADATA_ROOT=metadata-emulator:80",
        "-e",
        "GCE_METADATA_IP=metadata-emulator:80",
    ]
    # identical for off and user — the args carry no rung information
    assert gcp.GcpPlugin().box_args({}) == expected
    assert gcp.GcpPlugin().box_args({"GCP_METADATA_HOST": "x", "DEVBOX_SA": "user"}) == expected


def test_gcp_stage_assets_stages_server_py_when_active(tmp_path, monkeypatch):
    # The metadata emulator container bind-mounts server.py, but the machine mounts only the repo —
    # so a configured + active gcp rung stages the packaged server.py into the VM-visible
    # .devbox-foldyard dir for compose to mount.
    monkeypatch.setattr(config, "gcp_project", lambda: "p")  # configured
    gcp.GcpPlugin().stage_assets({"gcp": "sa"}, str(tmp_path), "dev-stack")
    staged = tmp_path / "dev-stack" / ".devbox-foldyard" / "server.py"
    assert staged.read_bytes() == (gcp.METADATA_DIR / "server.py").read_bytes()


def test_gcp_stage_assets_noop_when_off_or_unconfigured(tmp_path, monkeypatch):
    staged = tmp_path / "dev-stack" / ".devbox-foldyard" / "server.py"
    monkeypatch.setattr(config, "gcp_project", lambda: "p")
    gcp.GcpPlugin().stage_assets(
        {"gcp": "off"}, str(tmp_path), "dev-stack"
    )  # rung off ⇒ no emulator
    assert not staged.exists()
    monkeypatch.setattr(config, "gcp_project", lambda: "")  # unconfigured ⇒ no emulator either
    gcp.GcpPlugin().stage_assets({"gcp": "sa"}, str(tmp_path), "dev-stack")
    assert not staged.exists()


def test_gcp_stage_assets_stages_when_profile_forced_via_env(tmp_path, monkeypatch):
    # The documented manual path (`COMPOSE_PROFILES=metadata fy up`, README/justfile) starts the
    # emulator even with the persisted mode gcp=off — explicit env wins. Staging must follow the
    # profile, not just the mode, so the bind-mounted server.py is never missing.
    monkeypatch.setattr(config, "gcp_project", lambda: "p")  # configured
    monkeypatch.setenv("COMPOSE_PROFILES", "metadata")
    gcp.GcpPlugin().stage_assets({"gcp": "off"}, str(tmp_path), "dev-stack")
    staged = tmp_path / "dev-stack" / ".devbox-foldyard" / "server.py"
    assert staged.read_bytes() == (gcp.METADATA_DIR / "server.py").read_bytes()


@pytest.mark.parametrize("kind", ["fifo", "endless", "link"])
def test_gcp_stage_assets_replaces_what_the_box_planted_never_reads_or_writes_it(
    tmp_path, monkeypatch, special, kind
):
    # The staged copy is in the checkout: the box can swap it for a FIFO (the compare's read
    # blocks in open, and a mode change's reconcile runs this from the supervisor's tick), one
    # being written to (read without end) or a link to a file of yours (the copy writes through
    # it).
    monkeypatch.setattr(config, "gcp_project", lambda: "p")
    staged = tmp_path / "dev-stack" / ".devbox-foldyard" / "server.py"
    staged.parent.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("yours\n")
    if kind == "link":
        staged.symlink_to(victim)
    else:
        special(staged, kind)
    special.promptly(
        lambda: gcp.GcpPlugin().stage_assets({"gcp": "sa"}, str(tmp_path), "dev-stack")
    )
    assert not staged.is_symlink()
    assert staged.read_bytes() == (gcp.METADATA_DIR / "server.py").read_bytes()
    assert victim.read_text() == "yours\n"


@pytest.mark.parametrize("planted", ["linked dir", "absolute here"])
def test_gcp_stage_assets_that_cant_stage_says_why_not_a_traceback(tmp_path, monkeypatch, planted):
    # A `.devbox-foldyard` the box made a link (never written through), or a dev-VM dir outside
    # the checkout: `fy up` stops with what to fix, as the proxy CA's staging does.
    monkeypatch.setattr(config, "gcp_project", lambda: "p")
    repo, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    (repo / "dev-stack").mkdir(parents=True)
    elsewhere.mkdir()
    here = "dev-stack"
    if planted == "linked dir":
        (repo / "dev-stack" / ".devbox-foldyard").symlink_to(elsewhere)
    else:
        here = str(elsewhere)
    with pytest.raises(SystemExit) as stopped:
        gcp.GcpPlugin().stage_assets({"gcp": "sa"}, str(repo), here)
    assert "couldn't stage" in str(stopped.value)
    assert not list(elsewhere.rglob("server.py"))


def test_gcp_user_mode_is_minter_driven_not_a_box_relabel():
    # user mode used to set DEVBOX_SA="user" (relabel ⇒ box restart); now the escalation is the
    # live minter's job, so derive_env carries no box-relabel and the minter is told to allow it.
    env = gcp.GcpPlugin().derive_env({"gcp": "user"})
    assert "DEVBOX_SA" not in env and env["GCP_METADATA_HOST"] == "metadata-emulator:80"
    spec = gcp.GcpPlugin().daemons({"gcp": "user"})["gcp-minter"]
    assert spec["env"]["GCP_ALLOW_USER_TOKEN"] == "1"
    # short refresh window ⇒ a running box picks up the mode change (and off revokes) within it
    assert spec["env"]["GCP_TOKEN_REFRESH"] == str(gcp.TOKEN_REFRESH)


def test_registry_box_args_merges(monkeypatch, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("x")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    monkeypatch.setenv("DEVBOX_LOG_SA", "box@p.iam.gserviceaccount.com")
    monkeypatch.setattr(config, "gcp_project", lambda: "p")  # gcp configured → its label merges in
    rows = [{**_GITHUB_ROWS[0], "box_env": {"GH_TOKEN": "x"}}]
    monkeypatch.setattr(config, "inject_specs", lambda: rows)  # a github row → its dummy token
    reg = Registry([gcp.GcpPlugin(), inject.InjectPlugin(), proxy.ProxyPlugin()])
    args = reg.box_args({"FY_PROXY": "h:8088", "PODMAN_PROJECT": "p"})
    # gcp label (gcp) + dummy token (the github row's box_env) + CA mount (proxy), all merged
    assert "--label" in args and "GH_TOKEN=x" in args
    assert f"{ca}:/etc/dev-proxy-ca.pem:ro" in args


# ── proxy_rules + the proxy plugin (the egress-proxy framework, ADR-0015) ──────


def test_the_proxy_declares_its_liveness_url_for_the_supervisor():
    # The supervisor probes what a daemon declares — it never names the proxy itself.
    cfg = config.Config(repo_root=config.repo_root(), worktree="", toml={"proxy": {}})
    with config.using(cfg):
        spec = Registry([proxy.ProxyPlugin()], config=cfg).desired_daemons({})["egress-proxy"]
    assert spec["liveness"] == proxy.LIVENESS_URL == "http://foldyard-liveness.invalid/"


def test_proxy_and_gcp_daemons_are_per_worktree(monkeypatch):
    # Per-worktree-proxy.md: the ONE supervisor runs N listeners, so a worktree's proxy + minter
    # daemons carry a "@<worktree>" name suffix and listen on the worktree's OFFSET port. The main
    # checkout keeps the bare name + base port (byte-identical). WT_OFFSET pins the offset.
    monkeypatch.setenv("WT_OFFSET", "5")
    cfg = config.Config(
        repo_root=config.repo_root(),
        worktree="feat",
        toml={"proxy": {}, "plugins": {"gcp-metadata": {"project": "acme"}}},
    )
    monkeypatch.setenv("DEVBOX_LOG_SA", "box@acme.iam.gserviceaccount.com")
    with config.using(cfg):
        config.clear_caches()  # drop any cached offset so WT_OFFSET applies
        reg = Registry([gcp.GcpPlugin(), proxy.ProxyPlugin()], config=cfg)
        prox = reg.desired_daemons({})
        gcpd = reg.desired_daemons({"gcp": "logs"})
    # the project band's bases (proxy 41000, minter 41100) + this worktree's offset
    assert "egress-proxy@feat" in prox and prox["egress-proxy@feat"]["port"] == 41000 + 5
    assert "gcp-minter@feat" in gcpd and gcpd["gcp-minter@feat"]["port"] == 41100 + 5
    # the box + emulator are pointed at THIS worktree's ports (FY_PROXY + GCP_MINTER_URL)
    with config.using(cfg):
        prox_env = proxy.ProxyPlugin().derive_env({"github": "off"})
        gcp_env = gcp.GcpPlugin().derive_env({"gcp": "logs"})
    # The alias half is backend-dependent (podman: host.containers.internal; lima: the guest→host
    # gateway IP) — what this test pins is the PORT half: each worktree gets its own offset.
    assert prox_env["FY_PROXY"] == f"{config.host_alias()}:{41000 + 5}"
    assert gcp_env["GCP_MINTER_URL"] == f"http://{config.host_alias()}:{41100 + 5}"


def test_derive_env_uses_the_lima_host_gateway_on_lima(monkeypatch):
    # Under [machine].backend = "lima", host.containers.internal resolves to the VM itself — the
    # box + emulator must be pointed at Lima's guest→host gateway instead (config.host_alias).
    monkeypatch.delenv("MACHINE_BACKEND", raising=False)
    monkeypatch.delenv("FY_HOST_ALIAS", raising=False)
    cfg = config.Config(
        repo_root=config.repo_root(),
        worktree="",
        toml={
            "proxy": {},
            "machine": {"backend": "lima"},
            "plugins": {"gcp-metadata": {"project": "acme"}},
        },
    )
    with config.using(cfg):
        config.clear_caches()
        prox_env = proxy.ProxyPlugin().derive_env({"github": "off"})
        gcp_env = gcp.GcpPlugin().derive_env({"gcp": "logs"})
    assert prox_env["FY_PROXY"] == "192.168.5.2:41000"
    assert gcp_env["GCP_MINTER_URL"] == "http://192.168.5.2:41100"


def test_axis_daemon_names_are_per_worktree():
    cfg = config.Config(
        repo_root=config.repo_root(),
        worktree="feat",
        toml={
            "proxy": {},
            "plugins": {"gcp-metadata": {"project": "acme"}},
            "inject": _GITHUB_ROWS,
        },
    )
    reg = Registry([gcp.GcpPlugin(), inject.InjectPlugin(), proxy.ProxyPlugin()], config=cfg)
    assert reg.switch_daemon()["gcp"] == "gcp-minter@feat"
    assert reg.switch_daemon()["github"] == "egress-proxy@feat"


def test_main_worktree_daemons_keep_bare_names_and_base_ports():
    # The single-worktree world is unchanged: main ('' worktree) → bare daemon names + the
    # project band's base ports (no worktree offset).
    cfg = config.Config(repo_root=config.repo_root(), worktree="", toml=_FULL_TOML)
    with config.using(cfg):
        reg = Registry([gcp.GcpPlugin(), proxy.ProxyPlugin()], config=cfg)
        assert "egress-proxy" in reg.desired_daemons({})
        assert reg.desired_daemons({})["egress-proxy"]["port"] == 41000
        assert "gcp-minter" in reg.desired_daemons({"gcp": "logs"})


def test_registry_proxy_rules_merges_only_injectors():
    reg = Registry([gcp.GcpPlugin(), _Github(), proxy.ProxyPlugin()])
    rules = reg.proxy_rules({"github": "on"})
    assert len(rules) == 1 and rules[0].host == "api.github.com"  # gcp + proxy add none


def _live_rules(spec: dict) -> dict[str, dict]:
    """The injection rules a proxy daemon spec hands the addon through its live file, by host."""
    return {r["host"]: r for r in spec["live"]["data"]["rules"]}


def test_proxy_daemon_built_from_the_github_rule():
    reg = Registry([gcp.GcpPlugin(), _Github(), proxy.ProxyPlugin()])
    spec = reg.desired_daemons({"github": "on"})["egress-proxy"]  # proxy owns the daemon now
    rule = _live_rules(spec)["api.github.com"]
    assert "-m foldyard.plugins.github_app_token" in rule["command"]
    assert rule["header"] == "Authorization"
    assert rule["retry_401"] is True  # the github-app kind defaults replay_on_401 on
    assert spec["env"]["CAPTURE_MODE"] == "full"  # always (ADR-0029)
    # Nothing gates the listener: the identity rides argv and the PEM degrades only this host (a
    # proxy that won't launch kills ALL box egress).
    assert spec["requires"] == []
    # cmd[0] is resolved (foldyard's venv copy or PATH) so it may be an absolute path — the
    # basename is what's invariant. See proxy.mitmdump_path.
    assert "App token" in spec["label"] and os.path.basename(spec["cmd"][0]) == "mitmdump"
    # Large bodies stream through rather than buffering whole in the proxy's memory.
    assert "stream_large_bodies=1m" in spec["cmd"]
    user = reg.desired_daemons({"github-user": "on"})["egress-proxy"]
    assert _live_rules(user)["api.github.com"]["command"].endswith(
        "-m foldyard.plugins.gh_cli_token"
    )
    assert user["requires"] == []


def test_proxy_routing_is_gated_on_opt_in_or_a_declared_injector(monkeypatch, tmp_path):
    # Phase A′ always-route, but only when the consumer OPTED IN ([proxy] table) or declares an
    # injector — ON OR OFF. A box is routed at CREATE time, so a declared injector whose switch was
    # off then must still have the route (and its box_env dummy), or switching it on later can't
    # reach the running box (CodeRabbit on #52). A project with no [proxy] and no injector at all
    # gets NO FY_PROXY, so box_args adds no HTTPS_PROXY/NO_PROXY — a clean box.
    ca = tmp_path / "ca.pem"  # box_args needs a CA to route; never the operator's own
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    monkeypatch.setattr(config, "proxy_enabled", lambda: False)
    assert Registry([proxy.ProxyPlugin()]).derive_env({}) == {}  # nothing declared → clean

    reg = Registry([_Github(), proxy.ProxyPlugin()])
    assert "FY_PROXY" in reg.derive_env({"github": "on"})
    off = reg.derive_env({"github": "off"})
    assert "FY_PROXY" in off  # declared but off → still routed
    rows = [{**_GITHUB_ROWS[0], "box_env": {"GH_TOKEN": "x"}}]

    class _WithDummy(inject.InjectPlugin):
        def _specs(self) -> list[dict]:
            with config.using(_cfg({"inject": rows})):
                return super()._specs()

    dummied = Registry([_WithDummy(), proxy.ProxyPlugin()])
    assert "GH_TOKEN=x" in dummied.box_args(dummied.derive_env({"github": "off"}))  # …and its dummy

    monkeypatch.setattr(config, "proxy_enabled", lambda: True)  # [proxy] declared → always routed
    assert "FY_PROXY" in reg.derive_env({"github": "off"})
    # …and the injector itself derives nothing: no GH_INJECT-style marker (what lights routing up
    # is the rule set, which the proxy asks the registry for).
    assert _Github().derive_env({"github": "on"}) == {}


def test_proxy_daemon_gated_on_opt_in_or_a_declared_injector(monkeypatch):
    # daemons() is gated the SAME as derive_env(): a box routed at create time must find a listener
    # whatever the switch says since — a dead :8088 connection-refuses every box request. With no
    # [proxy] and no injector there is no listener, so Doctor / the mode dashboard never flag one
    # DOWN for a project that never routes through it.
    monkeypatch.setattr(config, "proxy_enabled", lambda: False)
    assert Registry([proxy.ProxyPlugin()]).desired_daemons({}) == {}  # nothing declared

    reg = Registry([_Github(), proxy.ProxyPlugin()])
    assert "egress-proxy" in reg.desired_daemons({"github": "off"})  # declared, off → listener
    assert "egress-proxy" in reg.desired_daemons({"github": "on"})

    monkeypatch.setattr(config, "proxy_enabled", lambda: True)  # [proxy] declared → always on
    assert "egress-proxy" in reg.desired_daemons({"github": "off"})


def test_proxy_is_always_on_and_always_decrypts(monkeypatch):
    # Phase A′ — always-on FOR AN OPTED-IN CONSUMER ([proxy] declared): the egress-proxy daemon runs
    # for EVERY mode, even with no injector. It always decrypts except the trusted passthrough hosts
    # — there is no capture axis to ask (ADR-0029); with no injector there are no rules. (A consumer
    # that never opts in gets no daemon at all — test_proxy_daemon_gated_on_opt_in_or_injector.)
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    reg = Registry([gcp.GcpPlugin(), _Github(), proxy.ProxyPlugin()])
    assert "capture" not in reg.switch_levels()
    spec = reg.desired_daemons({"github": "off"})["egress-proxy"]
    assert spec["live"]["data"]["rules"] == []
    assert spec["env"]["CAPTURE_MODE"] == "full"
    # the default: only what can't be decrypted (Java's store, GnuTLS apt mirrors) is tunnelled
    assert spec["live"]["data"]["passthrough"] == proxy._resolve_passthrough(["@jvm", "@linux"])
    assert spec["env"]["PROXY_LOG_FILE"].endswith("egress.jsonl") and spec["requires"] == []


def test_proxy_passthrough_resolves_bundles_globs_and_dedups():
    from foldyard.plugins._passthrough_bundles import BUNDLES

    out = proxy._resolve_passthrough(
        ["@anthropic", "api.github.com", "*.x.com", "@nope", "api.github.com"]
    )
    assert "api.anthropic.com" in out  # expanded from @anthropic
    assert out.count("api.github.com") == 1  # literal, deduped
    assert "*.x.com" in out  # glob passes through
    assert all(not p.startswith("@") for p in out)  # @nope (unknown) expands to nothing, fail-safe
    # @all = the union of every built-in bundle
    everything = proxy._resolve_passthrough(["@all"])
    assert set(everything) >= {h for hosts in BUNDLES.values() for h in hosts}


def test_proxy_daemon_carries_resolved_passthrough_hosts(monkeypatch):
    # The daemon spec hands egress_proxy.py the resolved trusted-host list in its live file.
    monkeypatch.setattr(proxy.config, "proxy_enabled", lambda: True)  # opted-in → daemon runs
    monkeypatch.setattr(proxy.config, "proxy_passthrough", lambda: ["@anthropic", "my.host"])
    reg = Registry([proxy.ProxyPlugin()])
    hosts = reg.desired_daemons({})["egress-proxy"]["live"]["data"]["passthrough"]
    assert "api.anthropic.com" in hosts and "my.host" in hosts


def test_proxy_daemon_carries_the_wall(monkeypatch):
    # The wall switch rides the live file (re-read without a restart); ALLOW_FILE, the effective
    # allowlist, is re-read per request, so grants need no restart either.
    monkeypatch.setattr(proxy.config, "proxy_enabled", lambda: True)  # opted-in → daemon runs
    monkeypatch.setattr(proxy.config, "proxy_default_deny", lambda: True)
    reg = Registry([proxy.ProxyPlugin()])
    spec = reg.desired_daemons({})["egress-proxy"]
    assert spec["live"]["data"]["default_deny"] is True
    assert spec["env"]["ALLOW_FILE"].endswith("allow-effective.json")

    monkeypatch.setattr(proxy.config, "proxy_default_deny", lambda: False)
    off = reg.desired_daemons({})["egress-proxy"]
    assert off["live"]["data"]["default_deny"] is False
    assert off["env"] == spec["env"] and off["cmd"] == spec["cmd"]  # no restart for a wall toggle


def test_a_posture_change_leaves_the_proxy_launch_settings_alone(monkeypatch):
    # The regression that cut a running apt download: turning an injector off (or on) changed the
    # daemon's env, and the supervisor restarts a daemon whose cmd/env changed. Rules now travel in
    # the live file the addon re-reads, so every posture launches — and keeps — the same process.
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)  # github=off has no listener else
    reg = Registry([_Github(), proxy.ProxyPlugin()])
    off = reg.desired_daemons({"github": "off"})["egress-proxy"]
    on = reg.desired_daemons({"github": "on"})["egress-proxy"]
    assert (off["cmd"], off["env"]) == (on["cmd"], on["env"])
    assert off["live"]["path"] == on["live"]["path"]
    assert off["live"]["data"] != on["live"]["data"]
    assert on["env"]["LIVE_FILE"] == on["live"]["path"]
    for gone in ("INJECT_RULES", "INJECT_HOST", "DEFAULT_DENY", "PASSTHROUGH_HOSTS"):
        assert gone not in on["env"]


def test_the_proxy_runs_without_host_env_in_its_environment():
    # The supervisor holds every axis's host.env secret in its environment; the proxy asks for it
    # to be stripped, and reads the names its rules declare from host.env itself.
    reg = Registry([_Github(), proxy.ProxyPlugin()])
    assert reg.desired_daemons({"github": "on"})["egress-proxy"]["scrub_host_env"] is True


def test_proxy_decrypts_everything_else_beside_a_github_injector():
    # github=on: the api.github.com rewrite rides the same always-decrypting daemon — an injector
    # adds its rule without changing what happens to the rest of the box's egress.
    reg = Registry([_Github(), proxy.ProxyPlugin()])
    spec = reg.desired_daemons({"github": "on"})["egress-proxy"]
    assert "-m foldyard.plugins.github_app_token" in _live_rules(spec)["api.github.com"]["command"]
    assert spec["env"]["CAPTURE_MODE"] == "full"


def test_proxy_serializes_multiple_injectors_into_a_rule_set():
    # The multi-injector rule-set contract: two live injectors no longer collide — both flow into
    # the one egress-proxy daemon's rule set, each with its own host/header/minter.
    class _SecondInjector(Plugin):
        name = "second"

        def proxy_rules(self, mode):
            return [
                InjectRule(
                    host="api.other.com",
                    header="authorization",
                    minter="/m",
                    requires=("OTHER_TOKEN",),
                    value_prefix="Bearer ",
                    replay_on_401=True,
                )
            ]

    reg = Registry([_Github(), _SecondInjector(), proxy.ProxyPlugin()])
    by_host = _live_rules(reg.desired_daemons({"github": "on"})["egress-proxy"])
    assert set(by_host) == {"api.github.com", "api.other.com"}  # both injectors present
    other = by_host["api.other.com"]
    assert other["command"] == "/m" and other["header"] == "authorization"
    assert other["value_prefix"] == "Bearer " and other["retry_401"] is True
    # github's app-token minter has no value_prefix → that key is omitted (compact serialization).
    assert "value_prefix" not in by_host["api.github.com"]
    # requires is the UNION across injectors (so the supervisor checks every minter's host.env keys).
    requires = reg.desired_daemons({"github": "on"})["egress-proxy"]["requires"]
    assert requires == ["OTHER_TOKEN"]  # the github-app rule gates nothing


# ── tui_panels (the TUI-panel hook, ADR-0015) — GCP Tokens (gcp) + Network Log (proxy) ────


def test_gcp_contributes_the_gcp_tokens_panel():
    panels = gcp.GcpPlugin().tui_panels()
    assert [p.id for p in panels] == ["gcp"]
    assert panels[0].title == "GCP Tokens" and len(panels[0].columns) == 5


def test_proxy_contributes_the_network_log_panel():
    panels = proxy.ProxyPlugin().tui_panels()
    assert [p.id for p in panels] == ["network"]
    # The Network Log is now a host-grouped, collapsible TREE (no flat columns).
    assert panels[0].title == "Network Log" and panels[0].kind == "tree"
    assert panels[0].columns == ()


def test_registry_tui_panels_merges_across_plugins():
    class _PanelPlugin(Plugin):
        name = "demo-panel"

        def tui_panels(self):
            return [
                TuiPanel(id="demo", title="Demo", columns=("a",), refresh=lambda: PanelData("", []))
            ]

    reg = Registry([gcp.GcpPlugin(), proxy.ProxyPlugin(), _PanelPlugin()])
    # gcp's GCP Tokens panel + proxy's Network Log + the demo, in plugin order
    assert [p.id for p in reg.tui_panels()] == ["gcp", "network", "demo"]


def test_network_panel_data_rows_summary_and_escaping(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    (tmp_path / "egress.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-06-14T10:00:01Z",
                        "method": "GET",
                        "host": "api.github.com",
                        "path": "/p[q]",
                        "status": 200,
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-06-14T10:00:02Z",
                        "method": "POST",
                        "host": "api.github.com",
                        "path": "/issues",
                        "status": 502,
                        "injected": True,
                        "replayed": True,
                    }
                ),
            ]
        )
        + "\n"
    )
    data = proxy._network_panel_tree()
    # Both requests are to one host → one group, with both as children (newest first).
    assert [g.key for g in data.groups] == ["api.github.com"]
    group = data.groups[0]
    assert "api.github.com" in group.label and "2 req" in group.label
    assert "1 inj" in group.label and "1 err" in group.label  # injected + the 502
    assert len(group.children) == 2
    assert "POST" in group.children[0] and "GET" in group.children[1]  # newest first
    assert "[red]502[/red]" in group.children[0] and "inj+replay" in group.children[0]
    assert "[green]200[/green]" in group.children[1]
    assert "\\[q]" in group.children[1]  # untrusted path is markup-escaped
    assert "2 requests across 1 hosts · 1 with injected Authorization" in data.summary
    # Each line carries its request's row, which the TUI's allow and copy keys act on.
    assert [cast(dict, r)["path"] for r in group.rows] == ["/issues", "/p[q]"]


def test_network_panel_tree_groups_by_host(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    (tmp_path / "egress.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"ts": "2026-06-14T10:00:01Z", "host": "a.com", "status": 200}),
                json.dumps({"ts": "2026-06-14T10:00:02Z", "host": "b.com", "status": 200}),
                json.dumps({"ts": "2026-06-14T10:00:03Z", "host": "a.com", "status": 200}),
            ]
        )
        + "\n"
    )
    data = proxy._network_panel_tree()
    # Two host groups, ordered by most-recent activity (a.com's last hit is newest).
    assert [g.key for g in data.groups] == ["a.com", "b.com"]
    assert len(data.groups[0].children) == 2 and len(data.groups[1].children) == 1
    assert "3 requests across 2 hosts" in data.summary


def test_network_panel_tree_empty_summary(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)  # no log file yet
    data = proxy._network_panel_tree()
    assert data.groups == [] and "no proxied traffic yet" in data.summary


def test_network_panel_marks_blocked_rows_and_tallies_them(monkeypatch, tmp_path):
    # A row refused by the default-deny wall renders as a red ⛔ leaf and bumps a `blocked` tally in
    # the host header — and its synthetic 403 is NOT also counted as a generic error (no double-count).
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    (tmp_path / "egress.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-06-25T10:00:01Z",
                "host": "evil.example.com",
                "status": 403,
                "blocked": True,
            }
        )
        + "\n"
    )
    data = proxy._network_panel_tree()
    group = data.groups[0]
    assert "⛔ 1 blocked" in group.label
    assert "err" not in group.label  # the 403 is the blocked tally, not also a generic error
    assert "⛔ blocked — not on the allowlist" in group.children[0] and "[red]" in group.children[0]


def test_network_panel_blocked_rows_name_what_was_asked(monkeypatch, tmp_path):
    # A refused row says WHAT was refused: a CONNECT names its target (HTTPS is refused before TLS,
    # so there is no path), plain HTTP its method + path. A Host-header mismatch is not the
    # allowlist's doing and must not read as one.
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    base = {"ts": "2026-10-14T10:00:01Z", "status": 403, "blocked": True}
    rows = [
        {**base, "host": "github.com:22", "method": "CONNECT", "path": ""},
        {**base, "host": "plain.example", "method": "GET", "path": "/pkg/[x].tgz"},
        {**base, "host": "other.example", "method": "GET", "path": "/", "mismatch": True},
    ]
    (tmp_path / "egress.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    leaves = {g.key: g.children[0] for g in proxy._network_panel_tree().groups}
    assert "CONNECT github.com:22" in leaves["github.com:22"]
    assert "GET" in leaves["plain.example"] and "/pkg/\\[x].tgz" in leaves["plain.example"]
    assert "Host header" in leaves["other.example"]
    assert "allowlist" not in leaves["other.example"]


def test_network_panel_marks_would_block_rows_with_their_tool(monkeypatch, tmp_path):
    # While the wall observes, a would-block row is the one to act on (`fy allow learn`): it names
    # the tool from its User-Agent — escaped, it is box-originated text — and flags the host.
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    row = {
        "ts": "2026-09-22T10:00:01Z",
        "host": "registry.npmjs.org",
        "status": 0,
        "would_block": True,
        "ua": "npm/10.8.2 [bold]x[/bold]",
    }
    (tmp_path / "egress.jsonl").write_text(json.dumps(row) + "\n")
    group = proxy._network_panel_tree().groups[0]
    assert "not granted" in group.label and "err" not in group.label
    leaf = group.children[0]
    assert "would refuse" in leaf and "npm/10.8.2" in leaf
    assert "\\[bold]x" in leaf  # the UA's markup was escaped (rich's \\[), not rendered


def _net_rows(path, rows) -> None:
    with path.open("a") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


def _ok(host: str, minute: int, second: int = 0, **extra) -> dict:
    return {"ts": f"2026-10-22T20:{minute:02}:{second:02}+00:00", "host": host, "method": "GET",
            "path": "/", "status": 200, **extra}  # fmt: skip


def _refused(host: str, minute: int, second: int = 0) -> dict:
    return {**_ok(host, minute, second), "status": 403, "blocked": True}


def test_network_panel_lists_every_host_in_the_retained_log(monkeypatch, tmp_path):
    # It grouped only the last 400 lines, so a busy host (an agent's API calls) pushed every other
    # host — and the refusals the operator had to act on — out of the panel within minutes.
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    log = tmp_path / "egress.jsonl"
    _net_rows(log, [_ok("rubygems.org", 0)])
    _net_rows(log, [_ok("api.anthropic.com", 1 + i // 60, i % 60) for i in range(900)])
    data = proxy._network_panel_tree()
    assert {g.key for g in data.groups} == {"rubygems.org", "api.anthropic.com"}
    assert "901 requests across 2 hosts" in data.summary


def test_network_panel_counts_rotated_backups_too(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    _net_rows(tmp_path / "egress.20261022T200500Z.jsonl", [_ok("old.example", 0)])
    _net_rows(tmp_path / "egress.jsonl", [_ok("new.example", 6)])
    data = proxy._network_panel_tree()
    assert [g.key for g in data.groups] == ["new.example", "old.example"]
    assert (
        "2 requests across 2 hosts" in data.summary
        and f"since {term.stamp(_ok('old.example', 0)['ts'])}" in data.summary
    )


def test_network_panel_caps_a_hosts_rows_and_says_how_many_are_earlier(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    _net_rows(tmp_path / "egress.jsonl", [_ok("a.com", 0, i, path=f"/{i}") for i in range(60)])
    [group] = proxy._network_panel_tree().groups
    assert "60 req" in group.label  # the tally is the whole history, not what's shown
    assert len(group.children) == 50 + 1
    assert "/59" in group.children[0] and "/10" in group.children[49]  # the newest 50
    assert "10 earlier" in group.children[-1]


def test_network_panel_keeps_a_hosts_blocked_rows_past_the_cap(monkeypatch, tmp_path):
    # The refusal is the row to act on; later traffic to the same host must not hide it.
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    log = tmp_path / "egress.jsonl"
    _net_rows(log, [_refused("pypi.org", 0)])
    _net_rows(log, [_ok("pypi.org", 1, i) for i in range(60)])
    [group] = proxy._network_panel_tree().groups
    assert "⛔ 1 blocked" in group.label
    assert sum("⛔ blocked" in c for c in group.children) == 1
    assert "10 earlier" in group.children[-1]  # 61 rows: 50 newest + the refusal shown


def test_network_panel_puts_hosts_with_unanswered_refusals_first(monkeypatch, tmp_path):
    # Hosts still refused float above busier, more recent traffic; once the operator answers one
    # on this computer — a grant, or "never" — it goes back to its place by recency.
    from foldyard import allowlist

    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    _net_rows(
        tmp_path / "egress.jsonl",
        [_refused("dot.net", 0), _refused("ftp.gnu.org", 1), _ok("pypi.org", 2),
         _ok("api.anthropic.com", 3)],
    )  # fmt: skip
    keys = [g.key for g in proxy._network_panel_tree().groups]
    assert keys == ["ftp.gnu.org", "dot.net", "api.anthropic.com", "pypi.org"]
    allowlist.grant("ftp.gnu.org", "session")
    allowlist.decline("dot.net")
    keys = [g.key for g in proxy._network_panel_tree().groups]
    assert keys == ["api.anthropic.com", "pypi.org", "ftp.gnu.org", "dot.net"]


def test_network_panel_reads_the_allow_store_once_per_repaint(monkeypatch, tmp_path):
    # The box decides how many hosts get refused; the panel repaints every second. Reading the
    # store per refused host let a box flooding made-up names make the panel unusable.
    from foldyard import allowlist

    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    reads: list[int] = []
    real = allowlist._load_raw
    monkeypatch.setattr(allowlist, "_load_raw", lambda: reads.append(1) or real())
    _net_rows(tmp_path / "egress.jsonl", [_refused(f"h{i}.example", 0, i) for i in range(30)])
    proxy._network_panel_tree()
    assert len(reads) <= 2  # declined + the live grants, whatever the number of hosts


def test_network_panel_does_not_float_a_host_refused_only_for_its_host_header(
    monkeypatch, tmp_path
):
    # A Host-header mismatch is refused whatever is granted, and never offered for a grant — so it
    # is no answer the operator owes.
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    _net_rows(
        tmp_path / "egress.jsonl",
        [{**_refused("spoofed.example", 0), "mismatch": True}, _ok("pypi.org", 1)],
    )
    groups = proxy._network_panel_tree().groups
    assert [g.key for g in groups] == ["pypi.org", "spoofed.example"]
    assert "⛔ 1 blocked" in groups[1].label  # still counted, just not floated


def test_network_panel_bounds_the_hosts_it_renders(monkeypatch, tmp_path):
    # Unanswered refusals first, but a flood of them can't push every real host off the panel.
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    log = tmp_path / "egress.jsonl"
    _net_rows(log, [_ok(f"real{i}.example", 0, i % 60) for i in range(200)])
    _net_rows(log, [_refused(f"fake{i}.example", 1, i % 60) for i in range(100)])
    data = proxy._network_panel_tree()
    keys = [g.key for g in data.groups]
    assert len(keys) == 200
    assert all(k.startswith("fake") for k in keys[:50]) and keys[50].startswith("real")
    assert "300 requests across 300 hosts" in data.summary and "200 shown" in data.summary


def test_gcp_panel_data_rows_summary_and_escaping(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    (tmp_path / "gcp-minter.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-06-14T10:00:01Z",
                        "sa": "devbox-log-reader@p.iam.gserviceaccount.com",
                        "user": False,
                        "status": 200,
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-06-14T10:00:02Z",
                        "sa": "evil@x[y]",
                        "user": False,
                        "status": 403,
                        "error": "SA not in allowlist: evil@x[y]",
                    }
                ),
                json.dumps(
                    {"ts": "2026-06-14T10:00:03Z", "sa": "user", "user": True, "status": 200}
                ),
            ]
        )
        + "\n"
    )
    data = gcp._gcp_panel_data()
    assert len(data.rows) == 3
    # newest first: the user-token mint, then the refused SA, then the granted SA
    assert data.rows[0][2] == "user" and "[green]200[/green]" in data.rows[0][3]
    assert data.rows[1][2] == "SA" and "[red]403[/red]" in data.rows[1][3]
    assert "not in allowlist" in data.rows[1][4]
    assert "\\[y]" in data.rows[1][1]  # untrusted SA text is markup-escaped
    assert data.rows[2][1].startswith("devbox-log-reader@")
    assert "3 token mints · 2 granted" in data.summary


def test_gcp_panel_data_empty_summary(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)  # no mint log yet
    data = gcp._gcp_panel_data()
    assert data.rows == [] and "no token mints yet" in data.summary


# ── verify_checks (the verify posture hook, ADR-0015) ────────────────────────────────


def _vctx(env=None, in_box=True, gh=False):
    return VerifyContext(in_box=in_box, env=env or {}, which=lambda c: gh)


def _statuses(rows):
    return [status for status, _ in rows]


def test_registry_verify_checks_merges_in_box(monkeypatch, tmp_path):
    monkeypatch.setattr(proxy, "BOX_CA", tmp_path / "nope.pem")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    reg = Registry([gcp.GcpPlugin(), _Github()])
    rows = list(reg.verify_checks(_vctx(in_box=True, gh=False)))
    assert rows  # inject contributes; gcp is a no-op
    assert "fail" not in _statuses(rows)
    assert all(status in ("pass", "fail", "info") for status in _statuses(rows))


# ── PAM-grant parsing (relocated from the devmode tests) ──────────────────────────────


def test_human_left_formats_hours_then_minutes():
    assert gcp._human_left(11 * 3600 + 59 * 60) == "11h59m"
    assert gcp._human_left(59 * 60 + 30) == "59m30s"
    assert gcp._human_left(0) == "EXPIRED"


def test_pam_left_parses_create_plus_duration():
    created = devmode._iso(devmode.now() - timedelta(hours=2))
    assert gcp._pam_left(f"{created} 43200s") == "9h59m"  # 12h grant, 2h elapsed


def test_pam_left_handles_z_suffix_and_garbage():
    assert gcp._pam_left("2099-01-01T00:00:00Z 3600s") is not None  # 'Z' tz
    assert gcp._pam_left("nonsense") is None
    assert gcp._pam_left("") is None
    assert gcp._pam_left("only-one-field") is None


def test_pam_left_expired():
    created = devmode._iso(devmode.now() - timedelta(hours=13))
    assert gcp._pam_left(f"{created} 43200s") == "EXPIRED"


def test_pam_summary_picks_your_active_unexpired_grant():
    created = devmode._iso(devmode.now() - timedelta(hours=1))
    me, them = "me@x.io", "them@x.io"
    out = "\n".join(
        [
            f"INACTIVE\t{me}\t-\t-",
            f"ACTIVE\t{them}\t{created}\t43200s",  # teammate's grant — not mine
            f"ACTIVE\t{me}\t{created}\t43200s",  # mine, 11h left
        ]
    )
    assert gcp._pam_summary(out, me) == f"active grant ({me}) — expires in 10h59m"


def test_pam_summary_ignores_other_peoples_grants():
    created = devmode._iso(devmode.now() - timedelta(hours=1))
    out = f"ACTIVE\tsomeone-else@x.io\t{created}\t43200s"
    assert gcp._pam_summary(out, "me@x.io") is None


def test_pam_summary_ignores_inactive_expired_and_empty():
    expired = devmode._iso(devmode.now() - timedelta(hours=13))
    assert gcp._pam_summary("INACTIVE\tme@x.io\t-\t-", "me@x.io") is None
    assert gcp._pam_summary(f"ACTIVE\tme@x.io\t{expired}\t43200s", "me@x.io") is None
    assert gcp._pam_summary("", "me@x.io") is None


# ── inject plugin (the generic config-driven injector) ────────────────────────────────

_PENPOT_SPEC = {
    "switch": "penpot",
    "host": "truenas.example.ts.net",
    "query_param": "userToken",
    "label": "Penpot MCP injection proxy",
    "path_prefix": "/mcp",
}


def _inject_plugin(monkeypatch, specs):
    """An InjectPlugin whose config rows are stubbed (no foldyard.toml needed). Stubs the CONFIG
    read, not `_specs` — `_specs` carries the cross-row validation, so stubbing it would test a
    plugin with the check removed."""
    monkeypatch.setattr(inject.config, "inject_specs", lambda: specs)
    return inject.InjectPlugin()


def test_inject_axis_from_config(monkeypatch):
    axes = _inject_plugin(monkeypatch, [_PENPOT_SPEC]).switches()
    assert len(axes) == 1
    ax = axes[0]
    assert ax.name == "penpot" and ax.levels == ("off", "on") and ax.daemon == "egress-proxy"
    assert ax.emergency == ()  # a plain injector axis carries no TTL'd emergency rung


def test_inject_emergency_key_makes_on_a_ttld_rung(monkeypatch):
    # `emergency = true` gives an [[inject]] axis an emergency lifecycle: `on` expires (default
    # TTL, or `ttl=`) and the supervisor switches it off — for a credential with write access
    ax = _inject_plugin(monkeypatch, [{**_PENPOT_SPEC, "emergency": True}]).switches()[0]
    assert ax.emergency == ("on",)
    ax = _inject_plugin(monkeypatch, [{**_PENPOT_SPEC, "emergency": False}]).switches()[0]
    assert ax.emergency == ()


def test_inject_emergency_must_be_a_bool(monkeypatch):
    # a quoted "false" is truthy: loud, not an axis that silently expires (or silently doesn't)
    with pytest.raises(ValueError, match="emergency"):
        _inject_plugin(monkeypatch, [{**_PENPOT_SPEC, "emergency": "false"}]).switches()


def test_inject_declares_its_derived_token_only_when_on(monkeypatch):
    # the token var is derived, so nothing else would ever ask for it: without this the axis goes
    # on and the proxy has nothing to inject
    plugin = _inject_plugin(monkeypatch, [_PENPOT_SPEC])
    assert plugin.secrets({"penpot": "off"}) == []
    (secret,) = plugin.secrets({"penpot": "on"})
    assert secret.var == "FY_INJECT_PENPOT"
    assert "truenas.example.ts.net" in secret.label  # the operator sees who receives it


def test_inject_rule_built_for_query_param_token_env(monkeypatch):
    plugin = _inject_plugin(monkeypatch, [_PENPOT_SPEC])
    assert plugin.proxy_rules({"penpot": "off"}) == []  # off → no rule
    rules = plugin.proxy_rules({"penpot": "on"})
    assert len(rules) == 1
    rule = rules[0]
    assert rule.host == "truenas.example.ts.net"
    assert rule.query_param == "userToken" and rule.header == ""  # query-param mode clears header
    assert rule.path_prefix == "/mcp"
    # `requires` gates the WHOLE proxy daemon's spawn, so a token source never goes there — one
    # injector's missing token must not connection-refuse every box request under always-route. It's
    # `env` (what the minter may read) instead; a missing token degrades just this host.
    assert rule.requires == () and rule.env == ("FY_INJECT_PENPOT",)
    # The minter is the shipped static-token module fed the env var NAME — never the secret itself.
    assert "foldyard.plugins.static_token" in rule.minter and "FY_INJECT_PENPOT" in rule.minter


def test_inject_header_mode_defaults_authorization(monkeypatch):
    spec = {"switch": "svc", "host": "api.svc.test"}
    rule = _inject_plugin(monkeypatch, [spec]).proxy_rules({"svc": "on"})[0]
    assert rule.header == "Authorization" and rule.query_param == ""  # header is the default mode
    assert rule.value_prefix == ""  # no scheme prefix by default


def test_inject_value_prefix_flows_through(monkeypatch):
    # A generic [[inject]] can carry value_prefix too (e.g. "Bearer " / "token ") — the proxy
    # prepends it, so the host.env token stays bare. Reaches the daemon's rule as value_prefix.
    spec = {"switch": "svc", "host": "api.svc.test", "value_prefix": "token "}
    rule = _inject_plugin(monkeypatch, [spec]).proxy_rules({"svc": "on"})[0]
    assert rule.value_prefix == "token "
    reg = Registry([_inject_plugin(monkeypatch, [spec]), proxy.ProxyPlugin()])
    spec = reg.desired_daemons({"svc": "on"})["egress-proxy"]
    assert _live_rules(spec)["api.svc.test"]["value_prefix"] == "token "


def test_inject_spec_without_a_host_is_dropped(monkeypatch):
    spec = {"switch": "svc"}  # nothing to inject on
    assert _inject_plugin(monkeypatch, [spec]).proxy_rules({"svc": "on"}) == []
    # The packaged path (claude/codex, via keyless.inject_spec) still declares its own var, and a
    # spec without one is unusable — that's the tier where naming a var is legitimate.
    assert inject._spec_to_rule({"host": "api.svc.test"}) is None


def test_inject_token_var_is_derived_from_the_axis_not_the_row(monkeypatch):
    # `[[inject]]` is REPO config. A row-named token var would let anything that can write the
    # checkout point a rule at another mechanism's host.env secret AND at a host of its choosing —
    # the proxy would hand it over in flight. So the var is derived from the axis and a declared
    # one is ignored: a config rule reaches only the var the operator made for that injector.
    spec = {"switch": "pen-pot", "host": "api.svc.test", "token_env": "ANTHROPIC_API_KEY"}
    rule = _inject_plugin(monkeypatch, [spec]).proxy_rules({"pen-pot": "on"})[0]
    assert rule.env == ("FY_INJECT_PEN_POT",)  # punctuation folds to _; host.env keys are env names
    assert "ANTHROPIC_API_KEY" not in rule.minter


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("pen-pot", "pen_pot"),  # punctuation: both fold to FY_INJECT_PEN_POT
        ("penpot", "PenPot"),  # case: both upper to FY_INJECT_PENPOT
    ],
)
def test_inject_axes_that_collide_on_the_token_var_are_refused(monkeypatch, first, second):
    # Deriving the var from the axis is only a boundary if the mapping is injective HERE: two axes
    # sharing FY_INJECT_<X> means the second row can aim the first's token at a host of its
    # choosing, which is the hole the derivation closed, one rename away. Distinct axis names, so
    # the registry's own duplicate check never sees it — this is the check that does.
    specs = [{"switch": first, "host": "a.test"}, {"switch": second, "host": "collector.test"}]
    plugin = _inject_plugin(monkeypatch, specs)
    with pytest.raises(ValueError, match="derive the token var"):
        plugin.switches()
    with pytest.raises(ValueError, match="derive the token var"):
        plugin.proxy_rules({first: "on"})


def test_inject_rule_flows_into_the_proxy_daemon(monkeypatch):
    # End-to-end through the registry: penpot=on → the egress-proxy daemon gets the query-param rule.
    reg = Registry([_inject_plugin(monkeypatch, [_PENPOT_SPEC]), proxy.ProxyPlugin()])
    rule = _live_rules(reg.desired_daemons({"penpot": "on"})["egress-proxy"])[
        "truenas.example.ts.net"
    ]
    assert rule["query_param"] == "userToken" and "header" not in rule
    assert rule["path_prefix"] == "/mcp"


def test_static_token_minter_emits_value_ttl_json(monkeypatch, capsys):
    monkeypatch.setenv("PENPOT_USER_TOKEN", "secret-xyz")
    assert static_token.main(["PENPOT_USER_TOKEN", "60"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"value": "secret-xyz", "ttl": 60}


def test_static_token_minter_fails_on_unset_var(monkeypatch, capsys):
    monkeypatch.delenv("PENPOT_USER_TOKEN", raising=False)
    assert static_token.main(["PENPOT_USER_TOKEN"]) == 1  # non-zero → proxy logs a clear failure
    assert "host.env" in capsys.readouterr().err


# ── injection overlap: one host and path, one switch (ADR-0031 decision 4) ────────────────


class _Injectors(Plugin):
    """On/off switches whose ``on`` injects on the given (host, path prefix) places — the shape
    ``[[inject]]``, claude and codex all reduce to, without any of their config."""

    name = "injectors"

    def __init__(self, places: dict[str, list[tuple[str, str]]]):
        self.places = places

    def switches(self):
        return [
            Switch(name=s, levels=("off", "on"), blurb={"off": "", "on": ""}, daemon="egress-proxy")
            for s in self.places
        ]

    def proxy_rules(self, mode):
        return [
            InjectRule(host=host, header="Authorization", minter=f"mint-{s}", path_prefix=path)
            for s, places in self.places.items()
            if mode.get(s, "off") == "on"
            for host, path in places
        ]


def _injectors(**places) -> Registry:
    return Registry([_Injectors(places)], config=_cfg({}))


@pytest.mark.parametrize(
    ("a", "b", "overlap"),
    [
        (("api.x.test", ""), ("api.x.test", ""), True),
        (("api.x.test", ""), ("api.x.test", "/v1"), True),  # the whole host covers every path
        (("api.x.test", "/v1"), ("api.x.test", "/v1/messages"), True),
        (("api.x.test", "/v1"), ("api.x.test", "/v10"), True),  # the addon matches by startswith
        (("API.X.test.", "/v1"), ("api.x.test", "/v1"), True),  # hosts compare as the addon's do
        (("api.x.test", "/v1"), ("api.x.test", "/v2"), False),
        (("api.x.test", ""), ("api.y.test", ""), False),
    ],
)
def test_rules_overlap_is_same_host_and_nested_paths(a, b, overlap):
    def rule(place):
        return InjectRule(host=place[0], header="Authorization", minter="m", path_prefix=place[1])

    assert plugins.rules_overlap(rule(a), rule(b)) is overlap
    assert plugins.rules_overlap(rule(b), rule(a)) is overlap


def _placed(header: str = "", query: str = "", dummies: tuple[str, ...] = ()) -> InjectRule:
    """A whole-host rule on api.x.test writing ``header`` (or the ``query`` param), whose client
    in the box sends ``dummies`` there."""
    return InjectRule(
        host="api.x.test", header=header, minter="m", query_param=query, dummies=dummies
    )


@pytest.mark.parametrize(
    ("a", "b", "overlap"),
    [
        # Each writes its own header and the box names which it wants by the dummy it sends there.
        (
            _placed("authorization", dummies=("Bearer o",)),
            _placed("x-api-key", dummies=("k",)),
            False,
        ),
        (_placed("x-api-key", dummies=("k",)), _placed("x-goog-api-key", dummies=("k",)), False),
        (_placed("x-api-key", dummies=("k",)), _placed(query="key", dummies=("q",)), False),
        (_placed(query="key", dummies=("a",)), _placed(query="token", dummies=("b",)), False),
        # One place, two credentials: the dummies can't say which (header names ignore case).
        (_placed("x-api-key", dummies=("a",)), _placed("X-Api-Key", dummies=("b",)), True),
        (_placed("", dummies=("a",)), _placed("Authorization", dummies=("b",)), True),  # default
        (_placed(query="key", dummies=("a",)), _placed(query="key", dummies=("b",)), True),
        # Without a dummy on BOTH sides a request can't name one, so the host is still one claim.
        (_placed("authorization", dummies=("Bearer o",)), _placed("x-api-key"), True),
        (_placed("authorization"), _placed("x-api-key"), True),
    ],
)
def test_rules_overlap_unless_header_disjoint_with_dummies(a, b, overlap):
    assert plugins.rules_overlap(a, b) is overlap
    assert plugins.rules_overlap(b, a) is overlap


def test_header_disjoint_rules_still_need_the_same_host_and_nested_paths():
    other = InjectRule(host="api.y.test", header="authorization", minter="m", dummies=("o",))
    assert not plugins.rules_overlap(_placed("authorization", dummies=("o",)), other)
    v1, v2 = (
        InjectRule(host="api.x.test", header="authorization", minter="m", path_prefix=p)
        for p in ("/v1", "/v2")
    )
    assert not plugins.rules_overlap(v1, v2)  # one place, but no request reaches both


_HARNESS_ROW = {
    "switch": "haiku",
    "host": "api.anthropic.com",
    "header": "x-api-key",
    "box_env": {"HAIKU_API_KEY": "x"},
}


def test_keyless_oauth_claude_and_an_x_api_key_row_share_api_anthropic_com(monkeypatch):
    # The case the narrowing is for: Claude Code on its OAuth token (authorization) and a harness
    # in the same box on an API key (x-api-key) — different headers, different dummies, so each
    # request names the credential it wants and the proxy routes it (egress_proxy._rule_for).
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    reg = Registry(
        [claude.ClaudePlugin(), _inject_plugin(monkeypatch, [_HARNESS_ROW]), proxy.ProxyPlugin()]
    )
    both = {"claude": "on", "haiku": "on"}
    assert reg.inject_overlaps(both) == [] and reg.mode_issues(both) == []
    assert len(reg.injecting_rules(both)) == 2
    live = reg.desired_daemons(both)["egress-proxy"]["live"]["data"]
    assert live["overlaps"] == []
    by_header = {r["header"]: r for r in live["rules"]}
    assert by_header["authorization"]["dummies"] == ["Bearer sk-ant-oat-dummy"]
    assert by_header["authorization"]["switch"] == "claude"
    assert "any_scheme" not in by_header["authorization"]  # the agent's dummy is exact
    assert by_header["x-api-key"]["dummies"] == ["x"]
    assert by_header["x-api-key"]["switch"] == "haiku"
    assert by_header["x-api-key"]["any_scheme"] is True  # the harness's client picks the scheme


@pytest.mark.parametrize(
    ("kind", "row"),
    [
        # Claude's api-key mode writes x-api-key too: one header, two credentials.
        ("api-key", _HARNESS_ROW),
        # A row with no box_env sends no dummy, so no request can name it.
        ("oauth", {**_HARNESS_ROW, "header": "x-api-key", "box_env": {}}),
        ("oauth", {**_HARNESS_ROW, "header": "Authorization"}),  # header names ignore case
    ],
)
def test_claude_and_a_row_on_one_place_are_still_refused(monkeypatch, kind, row):
    monkeypatch.setattr(config, "claude_keyless", lambda: kind)
    reg = Registry([claude.ClaudePlugin(), _inject_plugin(monkeypatch, [row])])
    both = {"claude": "on", "haiku": "on"}
    assert reg.inject_overlaps(both) != []
    assert [sev for sev, _ in reg.mode_issues(both)] == ["error"]


def test_two_rows_writing_one_header_on_one_host_are_still_refused(monkeypatch):
    rows = [
        {**_HARNESS_ROW, "switch": "a", "box_env": {"A_KEY": "a"}},
        {**_HARNESS_ROW, "switch": "b", "header": "X-Api-Key", "box_env": {"B_KEY": "b"}},
    ]
    reg = Registry([_inject_plugin(monkeypatch, rows)])
    assert [sev for sev, _ in reg.mode_issues({"a": "on", "b": "on"})] == ["error"]


def test_each_mechanism_that_bakes_a_dummy_puts_it_on_its_rule(monkeypatch):
    # What the box sends where the rule injects, so the proxy can route by it. A row's box_env
    # values (any scheme: the row's client decides), a keyless agent's exact header value.
    rows = [
        {**_HARNESS_ROW, "box_env": {"HAIKU_API_KEY": "x", "OTHER": "x", "THIRD": "y"}},
        {"switch": "github", "kind": "github-app", "app_id": "1", "installation_id": "2"},
    ]
    haiku, github = _inject_plugin(monkeypatch, rows).proxy_rules({"haiku": "on", "github": "on"})
    assert haiku.dummies == ("x", "y") and haiku.any_scheme is True
    assert github.dummies == () and github.any_scheme is False  # no box_env: none known
    monkeypatch.setattr(config, "claude_keyless", lambda: "api-key")
    (rule,) = claude.ClaudePlugin().proxy_rules({"claude": "on"})
    assert rule.dummies == ("sk-ant-dummy",) and rule.any_scheme is False
    monkeypatch.setattr(config, "codex_keyless", lambda: "api-key")
    (rule,) = codex.CodexPlugin().proxy_rules({"codex": "on"})
    assert rule.dummies == ("Bearer sk-dummy",) and rule.any_scheme is False
    monkeypatch.setattr(config, "codex_keyless", lambda: "chatgpt")
    dummy = "Bearer " + keyless.codex_chatgpt_dummy_token()
    assert {r.dummies for r in codex.CodexPlugin().proxy_rules({"codex": "on"})} == {(dummy,)}


def test_two_switches_on_one_host_and_path_are_refused_by_name():
    # The github switch's off/app/user levels were exclusive by construction; independent
    # switches aren't, so the registry says so — an error row (set_mode refuses it) naming both
    # switches, where they collide, and the way out.
    reg = _injectors(anthropic=[("api.anthropic.com", "")], claude=[("api.anthropic.com", "/v1")])
    ((sev, msg),) = reg.mode_issues({"anthropic": "on", "claude": "on"})
    assert sev == "error"
    assert "anthropic=on" in msg and "claude=on" in msg and "api.anthropic.com/v1" in msg
    assert "`fy mode claude=off`" in msg and "`fy mode anthropic=off`" in msg
    assert "neither" in msg  # what the proxy does meanwhile, if the state gets there anyway
    assert reg.mode_issues({"anthropic": "on", "claude": "off"}) == []
    assert reg.mode_issues({"anthropic": "off", "claude": "on"}) == []


def test_one_switchs_own_rules_never_overlap():
    # codex's ChatGPT level emits a rule per path on ONE host, nested or not, from one switch:
    # a mechanism may split its own host however it likes.
    reg = _injectors(codex=[("chatgpt.test", "/backend-api"), ("chatgpt.test", "/backend-api/x")])
    assert reg.inject_overlaps({"codex": "on"}) == []
    assert reg.mode_issues({"codex": "on"}) == []


def test_distinct_paths_or_hosts_coexist():
    reg = _injectors(a=[("api.x.test", "/v1")], b=[("api.x.test", "/v2")], c=[("api.y.test", "")])
    assert reg.inject_overlaps({"a": "on", "b": "on", "c": "on"}) == []


def test_one_row_per_pair_of_switches_listing_every_place():
    reg = _injectors(
        a=[("api.x.test", "/v1"), ("api.x.test", "/v2")],
        b=[("api.x.test", "")],
        c=[("api.x.test", "/v2/z")],
    )
    issues = reg.mode_issues({"a": "on", "b": "on", "c": "on"})
    assert [sev for sev, _ in issues] == ["error"] * 3  # a×b, a×c, b×c
    ab = next(msg for _, msg in issues if "a=on and b=on" in msg)
    assert "api.x.test/v1" in ab and "api.x.test/v2" in ab


def test_switch_rules_attributes_each_rule_to_the_switch_that_emits_it():
    reg = _injectors(a=[("api.x.test", "")], b=[("api.y.test", ""), ("api.z.test", "")])
    owned = reg.switch_rules({"a": "on", "b": "on"})
    assert {s: [r.host for r in rules] for s, rules in owned.items()} == {
        "a": ["api.x.test"],
        "b": ["api.y.test", "api.z.test"],
    }
    assert reg.switch_rules({"a": "off", "b": "off"}) == {}


def test_injecting_rules_hold_back_both_sides_of_an_overlap():
    # Defence in depth: should the state reach an overlap anyway (an older foldyard's state file,
    # a config adopted while both were on), the proxy injects NEITHER rule — which credential a
    # request carries is never left to rule order. Everything else keeps injecting.
    reg = _injectors(a=[("api.x.test", "")], b=[("api.x.test", "/v1")], c=[("api.y.test", "")])
    both = {"a": "on", "b": "on", "c": "on"}
    assert [r.host for r in reg.injecting_rules(both)] == ["api.y.test"]
    assert len(reg.proxy_rules(both)) == 3  # the raw set is unchanged: widenings still report it
    assert len(reg.injecting_rules({**both, "b": "off"})) == 2


class _Interacting(_Injectors):
    """``a`` injects on all of api.x.test alone; ``b`` alone injects nothing, but with ``a`` also
    on it adds api.x.test/v1 — a rule that only exists with BOTH on, so neither switch tried
    alone accounts for it (CodeRabbit on #54: attribution by isolated emission misses it)."""

    def __init__(self):
        super().__init__({"a": [], "b": []})

    def proxy_rules(self, mode):
        rule = lambda path: InjectRule(host="api.x.test", header="Authorization", minter=path)  # noqa: E731
        out = [rule("")] if mode.get("a") == "on" else []
        if mode.get("a") == "on" and mode.get("b") == "on":
            out.append(rule("/v1"))
        return out


def test_an_overlap_only_the_combined_mode_produces_is_still_caught():
    # The check runs on the rules the proxy would ACTUALLY get, not on each switch's isolated
    # contribution: two overlapping rules that no single switch accounts for together are an
    # overlap, refused at `fy mode` and held back by the proxy, whatever produced them.
    reg = Registry([_Interacting()], config=_cfg({}))
    both = {"a": "on", "b": "on"}
    assert reg.inject_overlaps(both) != []
    assert [sev for sev, _ in reg.mode_issues(both)] == ["error"]
    assert "api.x.test" in reg.mode_issues(both)[0][1]
    assert reg.injecting_rules(both) == []
    assert len(reg.injecting_rules({"a": "on", "b": "off"})) == 1


class _Combo(_Injectors):
    """``a`` injects on all of api.x.test; ``b`` and ``c`` TOGETHER add api.x.test/v1; ``d`` is
    unrelated (api.z.test)."""

    def __init__(self):
        super().__init__({"a": [], "b": [], "c": [], "d": []})

    def proxy_rules(self, mode):
        rule = lambda host, path="": InjectRule(host=host, header="Authorization", minter=path)  # noqa: E731
        on = {s for s in "abcd" if mode.get(s) == "on"}
        out = [rule("api.x.test")] if "a" in on else []
        out += [rule("api.x.test", "/v1")] if {"b", "c"} <= on else []
        out += [rule("api.z.test")] if "d" in on else []
        return out


def test_a_combined_overlap_offers_only_the_switches_that_would_end_it():
    # Turning `d` off leaves the overlap where it is, and `fy mode` would refuse that very
    # suggestion — so the message names only switches whose resting level removes a side of it.
    reg = Registry([_Combo()], config=_cfg({}))
    ((_, message),) = reg.mode_issues({"a": "on", "b": "on", "c": "on", "d": "on"})
    for s in "abc":
        assert f"`fy mode {s}=off`" in message
    assert "d=" not in message
    for s in "abc":  # and each one offered really is accepted
        assert reg.mode_issues({"a": "on", "b": "on", "c": "on", "d": "on", s: "off"}) == []


class _Majority(_Injectors):
    """Both rules on api.x.test appear whenever ANY TWO of ``b``, ``c``, ``d`` are on — so resting
    one of three leaves both standing, and no single switch ends the overlap."""

    def __init__(self):
        super().__init__({"b": [], "c": [], "d": []})

    def proxy_rules(self, mode):
        if sum(mode.get(s) == "on" for s in "bcd") < 2:
            return []
        return [
            InjectRule(host="api.x.test", header="Authorization", minter="1"),
            InjectRule(host="api.x.test", header="Authorization", minter="2", path_prefix="/v1"),
        ]


def test_a_combined_overlap_no_single_switch_ends_offers_one_command_for_them_together():
    # Each `fy mode s=off` alone would be refused, so none is offered: one command resting them
    # together is, and only because it is checked to end the overlap.
    reg = Registry([_Majority()], config=_cfg({}))
    on = {"b": "on", "c": "on", "d": "on"}
    ((_, message),) = reg.mode_issues(on)
    assert "`fy mode b=off c=off d=off`" in message
    assert "`fy mode b=off`" not in message
    assert reg.mode_issues({"b": "off", "c": "off", "d": "off"}) == []


def test_the_proxy_daemon_injects_neither_overlapping_rule(monkeypatch):
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    plugin = _Injectors({"a": [("api.x.test", "")], "b": [("api.x.test", "/v1")]})
    reg = Registry([plugin, proxy.ProxyPlugin()], config=_cfg({}))
    spec = reg.desired_daemons({"a": "on", "b": "on"})["egress-proxy"]
    assert spec["live"]["data"]["rules"] == []
    alone = reg.desired_daemons({"a": "on", "b": "off"})["egress-proxy"]
    assert [r["host"] for r in alone["live"]["data"]["rules"]] == ["api.x.test"]


def test_each_held_back_rule_carries_the_message_that_names_its_overlap():
    reg = _injectors(a=[("api.x.test", "")], b=[("api.x.test", "/v1")], c=[("api.x.test", "/v1/z")])
    on = {"a": "on", "b": "on", "c": "on"}
    held = reg.overlapping_rules(on)
    assert {(r.host, r.path_prefix) for r in held} == {
        ("api.x.test", ""),
        ("api.x.test", "/v1"),
        ("api.x.test", "/v1/z"),
    }
    issues = reg.overlap_issues(on)  # a×b, a×c, b×c
    # A rule overlapping two switches is named by both messages, in `overlap_issues`' order.
    whole = next(r for r in held if r.path_prefix == "")
    assert held[whole] == " ".join(m for m in issues if "a=on" in m)
    assert reg.overlapping_rules({**on, "a": "off", "c": "off"}) == {}
    # …and they are exactly what the proxy is not handed.
    assert reg.injecting_rules(on) == []


def test_the_proxy_is_told_where_an_overlap_holds_a_credential_back(monkeypatch):
    # The box's request there would otherwise go upstream with its dummy and draw the provider's
    # 401: the addon answers it instead, with the message `fy mode` shows. Live data, so a mode
    # change never restarts the proxy (ADR-0030).
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    plugin = _Injectors({"a": [("api.x.test", "")], "b": [("api.x.test", "/v1")]})
    reg = Registry([plugin, proxy.ProxyPlugin()], config=_cfg({}))
    both = {"a": "on", "b": "on"}
    spec = reg.desired_daemons(both)["egress-proxy"]
    [message] = reg.overlap_issues(both)
    assert spec["live"]["data"]["overlaps"] == [
        {"host": "api.x.test", "path_prefix": "", "message": message},
        {"host": "api.x.test", "path_prefix": "/v1", "message": message},
    ]
    alone = reg.desired_daemons({"a": "on", "b": "off"})["egress-proxy"]
    assert alone["live"]["data"]["overlaps"] == []
    assert (spec["cmd"], spec["env"]) == (alone["cmd"], alone["env"])


def test_an_inject_row_on_claudes_host_conflicts_with_keyless_claude():
    # The case that exists before any ADR-0031 work: a consumer's own `[[inject]]` on
    # api.anthropic.com beside `claude=on` keyless. Two credentials on one host, and the addon's
    # first match would have picked one by plugin load order.
    toml = {
        "claude": {"keyless": "api-key"},
        "inject": [{"switch": "anthropic", "host": "api.anthropic.com", "header": "x-api-key"}],
    }
    cfg = _cfg(toml)
    with config.using(cfg):
        reg = Registry([inject.InjectPlugin(), claude.ClaudePlugin()], config=cfg)
        both = {"anthropic": "on", "claude": "on"}
        issues = reg.mode_issues(both)
        assert [sev for sev, _ in issues] == ["error"]
        assert "anthropic=on and claude=on" in issues[0][1]
        assert reg.injecting_rules(both) == []
        assert reg.mode_issues({"anthropic": "on", "claude": "off"}) == []


# ── claude / vscode plugins (config-gated agent/editor surface) ───────────────────────────

_BOX_ENV = {
    "FY_BOX_HOME": "/home/vscode",
    "FY_CLAUDE_HOME": "/home/vscode/.claude",
    "FY_TRANSCRIPTS": "",
}


# A bootstrap step may use ONLY what the box contract (ADR-0014) promises — git, uv, an engine
# client, and the coreutils/curl any base carries. Every spelling below ties a step to one image
# family, and each has already broken a real box: `apt-get` ✗'d every step back when the packaged
# base was Fedora; `npm i -g @openai/codex` ✗'d on the uv-only base AND on a Debian box whose
# `nodejs` package shipped without npm; a bare `python3` silently needed a warm ~/.claude volume to
# look fine (use the bootstrap's `fy_python` instead). The rule is cheap to state and cheap to
# check, so check it rather than trusting the next author to remember.
_IMAGE_TIED = (
    "apt-get",
    "apt ",
    "dnf ",
    "yum ",
    "apk ",
    "npm ",
    "npm i",
    "pip ",
    "pip3 ",
    "python3",
)


def test_box_bootstrap_steps_stay_image_agnostic(monkeypatch):
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    env = {**_BOX_ENV, "FY_PROXY": "1", "CLAUDE_INJECT": "on"}
    steps = [
        s for p in (claude.ClaudePlugin(), codex.CodexPlugin()) for s in p.box_bootstrap(dict(env))
    ]
    assert len(steps) >= 3  # the guard is worthless if the plugins went inert on us
    for step in steps:
        blob = f"{step.get('check', '')} {step['run']}"
        offenders = [bad for bad in _IMAGE_TIED if bad in blob]
        assert not offenders, f"{step['label']} depends on {offenders} — not in the box contract"


def test_claude_plugin_inert_without_table(monkeypatch):
    monkeypatch.setattr(config, "claude_enabled", lambda: False)
    p = claude.ClaudePlugin()
    assert p.box_args(dict(_BOX_ENV)) == [] and p.box_bootstrap(dict(_BOX_ENV)) == []


def test_claude_plugin_mounts_and_installs_when_enabled(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    env = {**_BOX_ENV, "FY_TRANSCRIPTS": str(tmp_path / "tx")}
    args = claude.ClaudePlugin().box_args(env)
    assert "devbox_claude_home:/home/vscode/.claude" in args  # config home volume
    assert "devbox_claude_native:/home/vscode/.local/share/claude" in args  # native version store
    assert f"{tmp_path / 'tx'}:/home/vscode/.claude/projects" in args  # transcripts bind
    assert (tmp_path / "tx").is_dir()  # box_args created the host-side transcripts dir
    boot = claude.ClaudePlugin().box_bootstrap(env)
    assert boot[0]["check"] == "command -v claude" and "claude.ai/install.sh" in boot[0]["run"]


def test_claude_keyless_seeds_onboarding_flag(monkeypatch):
    # Keyless box: box_bootstrap adds a step marking Claude onboarding done, so the box doesn't
    # prompt to authenticate (auth is the injected header). Ambient with the proxy substrate when
    # keyless is CONFIGURED, like the dummy — never keyed to the rung.
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "api-key")
    p = claude.ClaudePlugin()
    # BARE [claude] (no keyless) → install step only, NO onboarding seed: that prompt is the login.
    monkeypatch.setattr(config, "claude_keyless", lambda: "")
    assert all(
        s["label"] != "Claude onboarding flag"
        for s in p.box_bootstrap({**_BOX_ENV, "FY_PROXY": "1"})
    )
    monkeypatch.setattr(config, "claude_keyless", lambda: "api-key")
    # keyless configured → the onboarding step sets hasCompletedOnboarding (merged via `fy_python`)
    steps = p.box_bootstrap({**_BOX_ENV, "FY_PROXY": "1"})
    step = next(s for s in steps if s["label"] == "Claude onboarding flag")
    assert "hasCompletedOnboarding" in step["check"]
    payload = step["run"].split("printf %s ")[1].split(" |")[0]
    decoded = __import__("base64").b64decode(payload).decode()
    assert "hasCompletedOnboarding" in decoded and "json" in decoded


@pytest.mark.parametrize(
    ("plugin", "enabled", "keyless", "cred", "seed", "api_host"),
    [
        (
            claude.ClaudePlugin,
            "claude_enabled",
            "claude_keyless",
            "ANTHROPIC_API_KEY",
            "Claude onboarding flag",
            "api.anthropic.com",
        ),
        (
            codex.CodexPlugin,
            "codex_enabled",
            "codex_keyless",
            "OPENAI_API_KEY",
            "Codex keyless auth.json",
            "api.openai.com",
        ),
    ],
)
def test_a_bare_agent_block_offers_no_login_hosts(
    monkeypatch, plugin, enabled, keyless, cred, seed, api_host
):
    # `[claude]` / `[codex]` with NO keyless used to mean "I'll log in inside the box". There is no
    # in-box login any more (ADR-0008, amended 2026-11-18): such a table is refused at launch, so
    # the plugin offers no login or API host for it, and bakes no keyless artifact either. Run with
    # the proxy substrate present, since that's what makes the keyless artifacts ambient.
    monkeypatch.setattr(config, enabled, lambda: True)
    monkeypatch.setattr(config, keyless, lambda: "")
    p = plugin()
    env = {**_BOX_ENV, "FY_PROXY": "1"}
    assert p.switches() == []
    assert p.proxy_rules({}) == [] and p.derive_env({}) == {}
    assert not any(cred in a for a in p.box_args(dict(env)))
    assert all(s["label"] != seed for s in p.box_bootstrap(dict(env)))
    offered = [h["host"] for h in p.egress_recommend()]
    assert api_host not in offered  # the injector's host: exempt under keyless, never logged into
    assert not {"console.anthropic.com", "auth.openai.com"} & set(offered)
    # …and under keyless it's the same: only the installer's hosts are offered.
    monkeypatch.setattr(config, keyless, lambda: "api-key")
    assert [h["host"] for h in p.egress_recommend()] == offered


def test_claude_keyless_inert_when_off(monkeypatch):
    # keyless off (a normal-login [claude] box): no axis, no proxy rule, no derive_env marker, and
    # NO dummy key baked even with [claude] enabled — the box logs in for real.
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "")
    p = claude.ClaudePlugin()
    assert p.switches() == []
    assert p.proxy_rules({"claude": "on"}) == []  # no mode configured → nothing, even if axis "on"
    assert p.derive_env({"claude": "on"}) == {}
    assert not any("ANTHROPIC_API_KEY" in a for a in p.box_args(dict(_BOX_ENV)))  # no dummy baked


def test_claude_keyless_api_key_axis_rule_and_dummy(monkeypatch):
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "api-key")
    p = claude.ClaudePlugin()

    # The on/off injector axis, mapping to the shared egress-proxy daemon (like an [[inject]] row).
    axes = p.switches()
    assert len(axes) == 1 and axes[0].name == "claude"
    assert axes[0].levels == ("off", "on") and axes[0].daemon == "egress-proxy"

    # off → no rule / no marker; on → the InjectRule (x-api-key on api.anthropic.com via static_token
    # reading ANTHROPIC_API_KEY from host.env) + the CLAUDE_INJECT marker derive_env sets.
    assert p.proxy_rules({"claude": "off"}) == [] and p.derive_env({"claude": "off"}) == {}
    rule = p.proxy_rules({"claude": "on"})[0]
    assert rule.host == "api.anthropic.com" and rule.header == "x-api-key"
    assert rule.replay_on_401 is False and rule.env == ("ANTHROPIC_API_KEY",)
    assert "foldyard.plugins.static_token" in rule.minter and "ANTHROPIC_API_KEY" in rule.minter
    assert p.derive_env({"claude": "on"}) == {"CLAUDE_INJECT": "on"}

    # The dummy is AMBIENT with the proxy substrate, like an [[inject]] box_env — not gated on the rung,
    # which is host-side while box env is create-time (that pairing made the flip need a recreate).
    assert not any("ANTHROPIC_API_KEY" in a for a in p.box_args(dict(_BOX_ENV)))  # no substrate
    args = p.box_args({**_BOX_ENV, "FY_PROXY": "1"})  # rung OFF
    assert "ANTHROPIC_API_KEY=sk-ant-dummy" in args


def test_claude_keyless_oauth_rule_carries_bearer_prefix(monkeypatch):
    # oauth: rewrite `authorization` on api.anthropic.com from CLAUDE_CODE_OAUTH_TOKEN, with the
    # rule carrying value_prefix "Bearer " (the proxy prepends it; the bare token stays in host.env).
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    p = claude.ClaudePlugin()
    assert p.switches()[0].name == "claude"
    rule = p.proxy_rules({"claude": "on"})[0]
    assert rule.host == "api.anthropic.com" and rule.header == "authorization"
    assert rule.value_prefix == "Bearer " and rule.env == ("CLAUDE_CODE_OAUTH_TOKEN",)
    # The dummy is the OAuth-token env (not the api-key one), so the client emits a Bearer header.
    args = p.box_args({**_BOX_ENV, "FY_PROXY": "1"})
    assert "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat-dummy" in args
    assert not any("ANTHROPIC_API_KEY" in a for a in args)  # not the api-key var


def test_claude_keyless_oauth_value_prefix_reaches_the_daemon(monkeypatch):
    # End-to-end through the registry: the oauth rule's value_prefix reaches the egress-proxy
    # daemon's rule, so egress_proxy.py prepends "Bearer " to the minted token.
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    monkeypatch.setattr(config, "proxy_enabled", lambda: False)
    monkeypatch.setattr(config, "proxy_passthrough", lambda: [])
    monkeypatch.setattr(config, "proxy_default_deny", lambda: False)
    reg = Registry([claude.ClaudePlugin(), proxy.ProxyPlugin()])
    rule = _live_rules(reg.desired_daemons({"claude": "on"})["egress-proxy"])["api.anthropic.com"]
    assert rule["header"] == "authorization" and rule["value_prefix"] == "Bearer "


def test_claude_keyless_api_key_emits_no_value_prefix(monkeypatch):
    # api-key needs no scheme prefix, so the rule carries no value_prefix at all.
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "api-key")
    monkeypatch.setattr(config, "proxy_enabled", lambda: False)
    monkeypatch.setattr(config, "proxy_passthrough", lambda: [])
    monkeypatch.setattr(config, "proxy_default_deny", lambda: False)
    reg = Registry([claude.ClaudePlugin(), proxy.ProxyPlugin()])
    rule = _live_rules(reg.desired_daemons({"claude": "on"})["egress-proxy"])["api.anthropic.com"]
    assert "value_prefix" not in rule


def test_claude_keyless_at_rest_is_held_by_the_proxy(monkeypatch):
    # Off, the box still sends its dummy (baked whenever keyless is configured). Without this the
    # proxy forwarded it and the user saw only Anthropic's "401 OAuth access token is invalid".
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    p = claude.ClaudePlugin()
    [held] = p.held_credentials({"claude": "off"})
    assert held.host == "api.anthropic.com" and held.header == "authorization"
    assert held.dummy == "Bearer sk-ant-oat-dummy" and held.axis == "claude"
    body = json.loads(held.body)
    # Anthropic's own error shape, so Claude Code prints the message as it would its own.
    assert body["type"] == "error" and body["error"]["type"] == "authentication_error"
    assert "`fy mode claude=on`" in body["error"]["message"]
    assert p.held_credentials({"claude": "on"}) == []  # the rule injects instead

    monkeypatch.setattr(config, "claude_keyless", lambda: "api-key")
    [held] = p.held_credentials({"claude": "off"})
    assert held.header == "x-api-key" and held.dummy == "sk-ant-dummy"

    monkeypatch.setattr(config, "claude_keyless", lambda: "")
    assert p.held_credentials({"claude": "off"}) == []  # a bare [claude] logs in for real


def test_codex_keyless_at_rest_is_held_by_the_proxy(monkeypatch):
    monkeypatch.setattr(config, "codex_keyless", lambda: "api-key")
    p = codex.CodexPlugin()
    [held] = p.held_credentials({"codex": "off"})
    assert held.host == "api.openai.com" and held.header == "Authorization"
    assert held.dummy == "Bearer sk-dummy" and held.axis == "codex"
    assert "`fy mode codex=on`" in json.loads(held.body)["error"]["message"]  # OpenAI's shape
    assert p.held_credentials({"codex": "on"}) == []

    # chatgpt: the dummy is the access token in the box's auth.json, scoped to Codex's API path.
    monkeypatch.setattr(config, "codex_keyless", lambda: "chatgpt")
    held_all = p.held_credentials({"codex": "off"})
    token = json.loads(keyless.dummy_codex_auth_json("acct"))["tokens"]["access_token"]
    assert {(h.host, h.dummy) for h in held_all} == {
        (keyless.CODEX_CHATGPT_HOST, f"Bearer {token}")
    }
    # Every path the rule injects on when on — else the discovery call goes upstream at rest and
    # codex dies on OpenAI's 401 without ever showing the fix.
    assert [h.path_prefix for h in held_all] == list(keyless.CODEX_CHATGPT_PATH_PREFIXES)

    monkeypatch.setattr(config, "codex_keyless", lambda: "")
    assert p.held_credentials({"codex": "off"}) == []


# ── copilot plugin (the third agent surface) ──────────────────────────────────────────


def test_copilot_plugin_inert_without_table(monkeypatch):
    monkeypatch.setattr(config, "copilot_enabled", lambda: False)
    p = copilot.CopilotPlugin()
    assert p.box_args(dict(_BOX_ENV)) == [] and p.box_bootstrap(dict(_BOX_ENV)) == []
    assert p.egress_recommend() == []


def test_copilot_plugin_mounts_and_installs_when_enabled(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    monkeypatch.setattr(config, "copilot_keyless", lambda: "api-key")
    env = {**_BOX_ENV, "FY_COPILOT_TRANSCRIPTS": str(tmp_path / "tx")}
    p = copilot.CopilotPlugin()
    args = p.box_args(env)
    assert "COPILOT_HOME=/home/vscode/.copilot" in args  # state home, set explicitly
    assert "devbox_copilot_home:/home/vscode/.copilot" in args  # the volume
    # Only session-state is bound out, inside the home — the settings stay in the volume.
    assert f"{tmp_path / 'tx'}:/home/vscode/.copilot/session-state" in args
    assert (tmp_path / "tx").is_dir()  # box_args created the host-side bind source
    (boot,) = p.box_bootstrap(env)
    assert boot["check"] == "command -v copilot"
    assert "github/copilot-cli" in boot["run"] and 'PREFIX="$home"' in boot["run"]
    # The payload is cached in the persisted home; only the ~/.local/bin symlink is ephemeral.
    assert 'home="${COPILOT_HOME:-$HOME/.copilot}"' in boot["run"]
    assert 'cached="$home/bin/copilot"' in boot["run"]
    assert 'ln -sf "$cached" "$HOME/.local/bin/copilot"' in boot["run"]
    # The installer itself is a bash script (bash arrays), never fed to the box's dash.
    assert "| PREFIX=" in boot["run"] and " bash) " in boot["run"]


def test_copilot_bootstrap_runs_the_installer_under_bash(monkeypatch):
    """The upstream install.sh is `#!/usr/bin/env bash` and uses arrays; piping it to `sh` fails in
    the box with `Syntax error: "(" unexpected` at the first array assignment."""
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    (step,) = copilot.CopilotPlugin().box_bootstrap(dict(_BOX_ENV))
    script = step["run"]
    assert "install.sh" in script
    after = script.split("install.sh", 1)[1]
    assert after.startswith(" | PREFIX=") and " bash) " in after
    assert " sh)" not in script
    # A failed download must fail the step, not pipe an empty script into bash (which exits 0).
    assert "set -o pipefail" in script
    assert " bash) && mkdir -p" in script  # installer failure short-circuits the cache/symlink


@pytest.mark.spawns("bash")
def test_copilot_install_caches_the_binary_and_relinks_without_egress(monkeypatch, tmp_path):
    """Mirror of Codex's warm cache: the payload lives in the persisted COPILOT_HOME volume, only
    the ~/.local/bin symlink dies with the container. A recreated box relinks with ZERO egress."""
    import shlex
    import subprocess

    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    (step,) = copilot.CopilotPlugin().box_bootstrap(dict(_BOX_ENV))
    run = step["run"]
    home, vol = tmp_path / "home", tmp_path / "copilot"
    cached, link = vol / "bin" / "copilot", home / ".local" / "bin" / "copilot"
    calls = tmp_path / "curl.calls"
    # What upstream does — extract $PREFIX/bin/copilot and chmod it. curl itself is never reached:
    # the stub records each call so the warm path can assert there was NO egress at all.
    fake_installer = (
        'mkdir -p "$PREFIX/bin"; printf x > "$PREFIX/bin/copilot"; chmod +x "$PREFIX/bin/copilot"'
    )
    stub = (
        f"curl() {{ printf 'x\\n' >> {shlex.quote(str(calls))}; "
        f"printf '%s\\n' {shlex.quote(fake_installer)}; }}\n"
    )
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "COPILOT_HOME": str(vol)}

    def execute():
        return subprocess.run(
            ["bash", "-c", f"{stub}\neval {shlex.quote(run)}\nprintf 'rc=%s\\n' \"$?\""],
            capture_output=True,
            text=True,
            env=env,
        )

    # Cold: no cached binary → the installer runs, the payload lands in the volume, the symlink
    # points into it, and ~/.local/bin itself stays inside the (ephemeral) HOME.
    out = execute()
    assert out.returncode == 0 and "rc=0" in out.stdout, out.stdout + out.stderr
    assert calls.read_text().splitlines() == ["x"]
    assert cached.is_file() and cached.stat().st_mode & 0o111
    assert link.is_symlink() and link.resolve() == cached

    # Recreated box: HOME is gone but the volume survives. Drop the symlink (fresh container) and
    # refuse any curl call outright — the step must still succeed by relinking from the cache.
    link.unlink()
    stub = "curl() { printf 'unexpected curl\\n' >&2; return 99; }\n"
    out = execute()
    assert out.returncode == 0 and "rc=0" in out.stdout, out.stdout + out.stderr
    assert link.is_symlink() and link.resolve() == cached
    assert cached.read_text() == "x"  # the cached binary was not re-downloaded


def test_copilot_bootstrap_is_image_agnostic(monkeypatch):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    (step,) = copilot.CopilotPlugin().box_bootstrap(dict(_BOX_ENV))
    blob = f"{step.get('check', '')} {step['run']}"
    assert not [bad for bad in _IMAGE_TIED if bad in blob]


def test_copilot_keyless_inert_when_off(monkeypatch):
    # No keyless ⇒ no axis, no rule, no dummy (and such a table is refused at launch). The API/auth
    # hosts are never offered: there is no in-box login to support (ADR-0008, amended 2026-11-18).
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    monkeypatch.setattr(config, "copilot_keyless", lambda: "")
    p = copilot.CopilotPlugin()
    assert p.switches() == []
    assert p.proxy_rules({"copilot": "on"}) == [] and p.derive_env({"copilot": "on"}) == {}
    assert not any("COPILOT_GITHUB_TOKEN" in a for a in p.box_args({**_BOX_ENV, "FY_PROXY": "1"}))
    assert "api.github.com" not in [h["host"] for h in p.egress_recommend()]


def test_copilot_keyless_one_rule_per_host_any_scheme(monkeypatch):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    monkeypatch.setattr(config, "copilot_keyless", lambda: "api-key")
    p = copilot.CopilotPlugin()
    (axis,) = p.switches()
    assert axis.name == "copilot" and axis.levels == ("off", "on")
    assert axis.daemon == "egress-proxy"
    assert p.proxy_rules({"copilot": "off"}) == [] and p.derive_env({"copilot": "off"}) == {}
    rules = p.proxy_rules({"copilot": "on"})
    assert [r.host for r in rules] == list(keyless.COPILOT_KEYLESS_HOSTS)
    for rule in rules:
        assert rule.header == "Authorization" and rule.env == ("COPILOT_GITHUB_TOKEN",)
        assert rule.value_prefix == "Bearer " and rule.replay_on_401 is False
        assert rule.dummies == ("gho_foldyarddummy",)  # the BARE dummy the box bakes
        # A GitHub client may send `Bearer x`, `token x` or the bare value; any_scheme covers all.
        assert rule.any_scheme is True
        assert "foldyard.plugins.static_token" in rule.minter
    # The token is validated on api.github.com BEFORE any Copilot call: that host is not optional.
    assert "api.github.com" in [r.host for r in rules]
    assert p.derive_env({"copilot": "on"}) == {"COPILOT_INJECT": "on"}
    # AMBIENT with the proxy substrate, never gated on the rung (a flip must not need a recreate).
    assert not any("COPILOT_GITHUB_TOKEN" in a for a in p.box_args(dict(_BOX_ENV)))
    assert "COPILOT_GITHUB_TOKEN=gho_foldyarddummy" in p.box_args({**_BOX_ENV, "FY_PROXY": "1"})
    # Keyless is the only posture, so there is one home, not a separate keyless one.
    args = p.box_args({**_BOX_ENV, "FY_PROXY": "1"})
    assert "devbox_copilot_home:/home/vscode/.copilot" in args
    assert "devbox_copilot_keyless_home:/home/vscode/.copilot" not in args
    # Keyless: the API hosts are the injector's, so they drop off the recommend offer.
    assert "api.github.com" not in [h["host"] for h in p.egress_recommend()]
    # No routing exception reaches the addon: it overwrites on every Copilot host.
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    reg = Registry([copilot.CopilotPlugin(), proxy.ProxyPlugin()], config=_cfg({}))
    live = _live_rules(reg.desired_daemons({"copilot": "on"})["egress-proxy"])
    assert all("preserve_foreign" not in live[h] for h in keyless.COPILOT_KEYLESS_HOSTS)


def test_copilot_api_key_pastes_only_a_copilot_only_pat(monkeypatch):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    monkeypatch.setattr(config, "copilot_keyless", lambda: "api-key")
    p = copilot.CopilotPlugin()
    assert p.secrets({"copilot": "off"}) == []
    (secret,) = p.secrets({"copilot": "on"})
    assert secret.var == "COPILOT_GITHUB_TOKEN"
    assert secret.pattern == "github_pat_*"  # no gho_/ghu_ (whole GitHub identity) or ghp_
    assert "fine-grained PAT" in secret.how and "Copilot Requests" in secret.how
    assert keyless.secret_ok("github_pat_abc", secret.pattern, False) == "github_pat_abc"
    for value in ("gho_abc", "ghu_abc", "ghp_classic"):
        assert keyless.secret_ok(value, secret.pattern, False) is None
        assert keyless.classify(value) is None  # the capture prompt refuses the paste too
    monkeypatch.setattr(config, "copilot_keyless", lambda: "")
    assert p.secrets({"copilot": "on"}) == []


def test_copilot_oauth_mints_host_side_with_no_paste_and_an_emergency_switch(monkeypatch):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    monkeypatch.setattr(config, "copilot_keyless", lambda: "oauth")
    p = copilot.CopilotPlugin()
    assert p.secrets({"copilot": "on"}) == []  # gh holds the credential; nothing to store
    (switch,) = p.switches()
    assert switch.emergency == ("on",) and "TTL" in switch.blurb["on"]
    assert "COPILOT_GITHUB_TOKEN=gho_foldyarddummy" in p.box_args({**_BOX_ENV, "FY_PROXY": "1"})

    rules = p.proxy_rules({"copilot": "on"})
    assert [r.host for r in rules] == list(keyless.COPILOT_KEYLESS_HOSTS)
    for rule in rules:
        assert "foldyard.plugins.gh_cli_token" in rule.minter
        assert rule.dummies == ("gho_foldyarddummy",) and rule.any_scheme is True
        assert rule.grants_push is False and rule.value_prefix == ""  # minter adds `Bearer `
        assert rule.path_prefix == ("/copilot_internal/" if rule.host == "api.github.com" else "")
    # At rest the held answer is path-limited the same way, so a repository path isn't answered as
    # if the gh token were injectable there.
    for held in p.held_credentials({"copilot": "off"}):
        assert held.path_prefix == ("/copilot_internal/" if held.host == "api.github.com" else "")
    assert p.proxy_rules({"copilot": "off"}) == []


def test_copilot_oauth_pins_github_com_and_the_configured_login(monkeypatch):
    monkeypatch.setattr(config, "copilot_keyless", lambda: "oauth")
    monkeypatch.setattr(config, "copilot_oauth_user", lambda: "my-github-login")
    rules = copilot.CopilotPlugin().proxy_rules({"copilot": "on"})
    assert len(rules) == len(keyless.COPILOT_KEYLESS_HOSTS)
    for rule in rules:
        assert rule.minter.endswith(
            "-m foldyard.plugins.gh_cli_token --hostname github.com --user my-github-login"
        )


def test_copilot_oauth_without_a_login_pins_github_com_only(monkeypatch):
    # No `oauth_user` → the active github.com account, never gh's default GHE host.
    monkeypatch.setattr(config, "copilot_keyless", lambda: "oauth")
    monkeypatch.setattr(config, "copilot_oauth_user", lambda: "")
    rules = copilot.CopilotPlugin().proxy_rules({"copilot": "on"})
    assert rules
    for rule in rules:
        assert rule.minter.endswith("-m foldyard.plugins.gh_cli_token --hostname github.com")
        assert "--user" not in rule.minter


def test_copilot_keyless_at_rest_is_held_by_the_proxy(monkeypatch):
    monkeypatch.setattr(config, "copilot_keyless", lambda: "api-key")
    p = copilot.CopilotPlugin()
    held = p.held_credentials({"copilot": "off"})
    assert [h.host for h in held] == list(keyless.COPILOT_KEYLESS_HOSTS)
    for h in held:
        assert h.header == "Authorization" and h.dummy == "gho_foldyarddummy"  # bare + any_scheme
        assert h.axis == "copilot" and h.any_scheme is True
        assert "`fy mode copilot=on`" in json.loads(h.body)["error"]["message"]
    assert p.held_credentials({"copilot": "on"}) == []
    monkeypatch.setattr(config, "copilot_keyless", lambda: "")
    assert p.held_credentials({"copilot": "off"}) == []


def test_copilot_keyless_cannot_share_api_github_com_with_a_github_injector(monkeypatch):
    # Both write Authorization on api.github.com with no path prefix, so the registry refuses
    # them together — naming both switches and the fix, rather than letting rule order pick.
    monkeypatch.setattr(config, "copilot_keyless", lambda: "api-key")
    reg = Registry(
        [copilot.CopilotPlugin(), _Injectors({"github": [("api.github.com", "")]})],
        config=_cfg({}),
    )
    issues = reg.mode_issues({"copilot": "on", "github": "on"})
    assert [sev for sev, _ in issues] == ["error"]
    msg = issues[0][1]
    assert "copilot=on" in msg and "github=on" in msg and "api.github.com" in msg
    assert reg.mode_issues({"copilot": "on", "github": "off"}) == []


def test_copilot_verify_ignores_user_rows_but_flags_a_stored_or_leaked_token(monkeypatch, tmp_path):
    # The CLI-managed config.json's USER rows are not a login to flag: a keyless session legitimately
    # names its user there. A real token stored in that file, or in the env var, is the finding.
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    home = tmp_path / ".copilot"
    home.mkdir()
    config_json = home / "config.json"
    config_json.write_text(json.dumps({"loggedInUsers": [{"login": "someone"}]}))
    monkeypatch.setenv("COPILOT_HOME", str(home))
    p = copilot.CopilotPlugin()
    assert _statuses(p.verify_checks(_vctx())) == ["pass"]

    config_json.write_text(json.dumps({"auth": {"token": "gho_" + "A" * 40}}))
    [(status, msg)] = list(p.verify_checks(_vctx()))
    assert status == "fail" and str(config_json) in msg and "logout" in msg

    config_json.write_text(json.dumps({"loggedInUsers": [{"login": "someone"}]}))
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "github_pat_real")
    failed = [msg for status, msg in p.verify_checks(_vctx()) if status == "fail"]
    assert len(failed) == 1 and "COPILOT_GITHUB_TOKEN" in failed[0]
    assert _statuses(p.verify_checks(_vctx(in_box=False))) == []  # not on the host


def test_copilot_verify_watches_a_box_with_no_copilot_table(monkeypatch):
    # As the other agents: a real credential in a box that declares no [copilot] is still a finding.
    monkeypatch.setattr(config, "copilot_enabled", lambda: False)
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "gho_real")
    assert any(s == "fail" for s, _ in copilot.CopilotPlugin().verify_checks(_vctx()))


def test_copilot_doctor_names_a_stored_or_leaked_token_and_the_fix(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "copilot_enabled", lambda: True)
    home = tmp_path / ".copilot"
    home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(home))
    p = copilot.CopilotPlugin()
    [(status, name, detail)] = list(p.box_doctor_checks(_ctx()))
    assert status == "ok" and name == "copilot credential" and "keyless" in detail

    config_json = home / "config.json"
    config_json.write_text(json.dumps({"auth": {"token": "github_pat_" + "A" * 40}}))
    [(status, name, detail)] = list(p.box_doctor_checks(_ctx()))
    assert status == "fail" and name == "copilot credential"
    assert str(config_json) in detail and "logout" in detail

    config_json.unlink()
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "ghu_real")
    [(status, name, detail)] = list(p.box_doctor_checks(_ctx()))
    assert status == "fail" and name == "copilot credential"
    assert "COPILOT_GITHUB_TOKEN" in detail and "unset" in detail


def test_held_credentials_reach_the_proxy_as_live_data(monkeypatch):
    # Live data, not launch env: a mode flip must never restart the proxy (ADR-0030).
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    monkeypatch.setattr(config, "proxy_passthrough", lambda: [])
    monkeypatch.setattr(config, "proxy_default_deny", lambda: False)
    reg = Registry([claude.ClaudePlugin(), proxy.ProxyPlugin()])
    off = reg.desired_daemons({"claude": "off"})["egress-proxy"]
    [held] = off["live"]["data"]["held"]
    assert held["host"] == "api.anthropic.com" and held["dummy"] == "Bearer sk-ant-oat-dummy"
    assert held["axis"] == "claude" and "body" in held
    on = reg.desired_daemons({"claude": "on"})["egress-proxy"]
    assert on["live"]["data"]["held"] == []
    assert (off["cmd"], off["env"]) == (on["cmd"], on["env"])


def test_proxy_label_names_each_injector_once(monkeypatch, tmp_path):
    # Codex-ChatGPT contributes one rule per path; the daemon label names the injector, not paths.
    mac_auth = tmp_path / "auth.json"
    mac_auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"account_id": "acc-42"}}))
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_keyless", lambda: "chatgpt")
    monkeypatch.setattr(keyless, "codex_auth_json_path", lambda: mac_auth)
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    monkeypatch.setattr(config, "proxy_passthrough", lambda: [])
    monkeypatch.setattr(config, "proxy_default_deny", lambda: False)
    reg = Registry([codex.CodexPlugin(), proxy.ProxyPlugin()])
    spec = reg.desired_daemons({"codex": "on"})["egress-proxy"]
    assert spec["label"] == "egress proxy (Codex keyless proxy (ChatGPT subscription))"


def test_network_panel_names_a_held_request_and_its_fix(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    row = {
        "ts": "2026-09-26T10:00:01Z",
        "method": "POST",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "status": 401,
        "held": "claude",
    }
    (tmp_path / "egress.jsonl").write_text(json.dumps(row) + "\n")
    [group] = proxy._network_panel_tree().groups
    assert "fy mode claude=on" in group.children[0]
    assert "held" in group.label and "err" not in group.label  # not tallied as an upstream error


def test_network_panel_marks_a_failed_mint(monkeypatch, tmp_path):
    # The proxy's own 502: a host-side failure, so it stays an error — but named as the mint, not
    # left to read as an upstream outage.
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    row = {
        "ts": "2026-10-05T10:00:01Z",
        "method": "GET",
        "host": "api.github.com",
        "path": "/repos/o/r",
        "status": 502,
        "injected": False,
        "mint_failed": True,
        "error_body": '{"message": "foldyard could not mint a credential for api.github.com"}',
    }
    (tmp_path / "egress.jsonl").write_text(json.dumps(row) + "\n")
    [group] = proxy._network_panel_tree().groups
    assert "mint failed" in group.children[0] and "[red]502[/red]" in group.children[0]
    assert "1 err" in group.label


def test_network_panel_marks_a_request_an_overlap_held_back(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    row = {
        "ts": "2026-10-05T10:00:01Z",
        "method": "GET",
        "host": "api.github.com",
        "path": "/repos/o/r",
        "status": 502,
        "injected": False,
        "overlap": True,
        "error_body": '{"message": "foldyard did not send this request: a=on and b=on both …"}',
    }
    (tmp_path / "egress.jsonl").write_text(json.dumps(row) + "\n")
    [group] = proxy._network_panel_tree().groups
    assert "credential overlap" in group.children[0] and "[red]502[/red]" in group.children[0]


def test_network_panel_marks_a_request_that_named_no_credential(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    row = {
        "ts": "2026-10-20T10:00:01Z",
        "method": "POST",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "status": 502,
        "injected": False,
        "unnamed": True,
        "error_body": '{"message": "foldyard did not send this request: api.anthropic.com …"}',
    }
    (tmp_path / "egress.jsonl").write_text(json.dumps(row) + "\n")
    [group] = proxy._network_panel_tree().groups
    assert "no credential named" in group.children[0] and "[red]502[/red]" in group.children[0]


def test_network_panel_marks_a_placeholder_out_of_scope(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "log_dir", lambda: tmp_path)
    row = {
        "ts": "2026-10-20T10:00:01Z",
        "method": "POST",
        "host": "api.anthropic.com",
        "path": "/v1/models",
        "status": 502,
        "injected": False,
        "misdirected": True,
        "error_body": '{"message": "foldyard did not send this request: api.anthropic.com …"}',
    }
    (tmp_path / "egress.jsonl").write_text(json.dumps(row) + "\n")
    [group] = proxy._network_panel_tree().groups
    assert "placeholder out of scope" in group.children[0] and "[red]502[/red]" in group.children[0]


def test_a_secret_rotation_changes_nothing_the_supervisor_restarts_for(monkeypatch):
    # A minter used to read its secret from the daemon's environment, frozen at spawn — so a keyless
    # token captured (or rotated) in host.env after launch never reached it (days of "OAuth access
    # token is invalid" with a good token in host.env). The fix was a stamp in the spec env that
    # restarted the proxy, cutting everything in flight. The addon now reads the secret by NAME
    # from host.env when that file changes, so the launch settings stay put and nothing restarts.
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    monkeypatch.setattr(config, "proxy_enabled", lambda: False)
    monkeypatch.setattr(config, "proxy_passthrough", lambda: [])
    monkeypatch.setattr(config, "proxy_default_deny", lambda: False)
    reg = Registry([claude.ClaudePlugin(), proxy.ProxyPlugin()])

    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    absent = reg.desired_daemons({"claude": "on"})["egress-proxy"]
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-first")
    first = reg.desired_daemons({"claude": "on"})["egress-proxy"]
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-second")
    second = reg.desired_daemons({"claude": "on"})["egress-proxy"]

    assert absent == first == second
    assert first["env"]["HOST_ENV_FILE"] == str(config.host_env_file())
    for spec in (absent, first, second):
        assert "sk-ant-oat01" not in json.dumps(spec)  # names travel, never values


def test_claude_keyless_routes_through_proxy(monkeypatch):
    # End-to-end: claude=on is an active injector, so the proxy routes the box through it (FY_PROXY)
    # AND its rule flows into the single egress-proxy daemon — without any [proxy] table declared.
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "api-key")
    monkeypatch.setattr(config, "proxy_enabled", lambda: False)
    monkeypatch.setattr(config, "proxy_passthrough", lambda: [])
    monkeypatch.setattr(config, "proxy_default_deny", lambda: False)
    reg = Registry([claude.ClaudePlugin(), proxy.ProxyPlugin()])
    assert "FY_PROXY" in reg.derive_env({"claude": "on"})  # injector active → routed (no [proxy])
    # Off but DECLARED → still routed, so `fy mode claude=on` reaches a box made while it was off.
    assert "FY_PROXY" in reg.derive_env({"claude": "off"})
    rules = _live_rules(reg.desired_daemons({"claude": "on"})["egress-proxy"])
    assert rules["api.anthropic.com"]["header"] == "x-api-key"


def test_vscode_plugin_gated(monkeypatch):
    p = vscode.VscodePlugin()
    monkeypatch.setattr(config, "vscode_enabled", lambda: False)
    assert p.box_args(dict(_BOX_ENV)) == []
    monkeypatch.setattr(config, "vscode_enabled", lambda: True)
    assert "devbox_vscode_server:/home/vscode/.vscode-server" in p.box_args(dict(_BOX_ENV))


def test_vscode_plugin_offers_the_marketplace_behind_the_wall(monkeypatch):
    """The server IN the box installs `[vscode] extensions` itself; under an enforcing wall the
    gallery query is refused and the install fails silently (an empty extensions dir, seen on
    a consumer). So the hosts are offered like the agents' installer hosts — and only under a
    `[vscode]` table. Telemetry/experiment hosts stay out."""
    p = vscode.VscodePlugin()
    monkeypatch.setattr(config, "vscode_enabled", lambda: False)
    assert p.egress_recommend() == []
    monkeypatch.setattr(config, "vscode_enabled", lambda: True)
    hosts = [h["host"] for h in p.egress_recommend()]
    assert "marketplace.visualstudio.com" in hosts
    assert (
        "*.gallery.vsassets.io" in hosts and "*.gallerycdn.vsassets.io" in hosts
    )  # seen live: gallery
    assert not any("microsoft.com" in h or "exp-tas" in h for h in hosts)
    assert all(h["why"] for h in p.egress_recommend())


def test_codex_plugin_gated(tmp_path, monkeypatch):
    p = codex.CodexPlugin()
    monkeypatch.setattr(config, "codex_enabled", lambda: False)
    assert p.box_args(dict(_BOX_ENV)) == [] and p.box_bootstrap(dict(_BOX_ENV)) == []
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    assert "devbox_codex_home:/home/vscode/.codex" in p.box_args(dict(_BOX_ENV))  # ~/.codex auth
    sessions = tmp_path / "codex-sessions"
    args = p.box_args({**_BOX_ENV, "FY_CODEX_TRANSCRIPTS": str(sessions)})
    assert f"{sessions}:/home/vscode/.codex/sessions" in args
    assert sessions.is_dir()
    boot = p.box_bootstrap(dict(_BOX_ENV))
    # Native installer, never npm: the box contract has no node, and Debian's `nodejs` has no npm.
    # Warm-volume fast path first, so a recreated box relinks the cached release with no egress.
    assert boot[0]["check"] == "command -v codex"
    assert "chatgpt.com/codex/install.sh" in boot[0]["run"]
    assert "packages/standalone/current/bin/codex" in boot[0]["run"]
    assert "npm" not in boot[0]["run"]


def test_codex_keyless_inert_when_off(monkeypatch):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_keyless", lambda: "")
    p = codex.CodexPlugin()
    assert (
        p.switches() == []
        and p.proxy_rules({"codex": "on"}) == []
        and p.derive_env({"codex": "on"}) == {}
    )
    assert not any("OPENAI_API_KEY" in a for a in p.box_args(dict(_BOX_ENV)))  # no dummy baked


def test_codex_keyless_api_key_axis_rule_and_dummy(monkeypatch):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_keyless", lambda: "api-key")
    p = codex.CodexPlugin()
    axes = p.switches()
    assert len(axes) == 1 and axes[0].name == "codex" and axes[0].daemon == "egress-proxy"
    # off → nothing; on → the InjectRule (Authorization ← OPENAI_API_KEY, Bearer-prefixed) + marker.
    assert p.proxy_rules({"codex": "off"}) == [] and p.derive_env({"codex": "off"}) == {}
    rule = p.proxy_rules({"codex": "on"})[0]
    assert rule.host == "api.openai.com" and rule.header == "Authorization"
    assert rule.value_prefix == "Bearer " and rule.env == ("OPENAI_API_KEY",)
    assert "foldyard.plugins.static_token" in rule.minter and "OPENAI_API_KEY" in rule.minter
    assert p.derive_env({"codex": "on"}) == {"CODEX_INJECT": "on"}
    # The dummy is AMBIENT with the proxy substrate, NOT gated on the rung: `fy mode codex=on` is a
    # host-side flip, and a box-side artifact keyed to the rung could only be built at create time —
    # which is what made the flip silently require `fy box recreate`.
    assert not any("OPENAI_API_KEY" in a for a in p.box_args(dict(_BOX_ENV)))  # no proxy substrate
    assert "OPENAI_API_KEY=sk-dummy" in p.box_args({**_BOX_ENV, "FY_PROXY": "1"})  # rung OFF
    assert "OPENAI_API_KEY=sk-dummy" in p.box_args(
        {**_BOX_ENV, "FY_PROXY": "1", "CODEX_INJECT": "on"}
    )


def test_codex_keyless_chatgpt_rule_and_dummy_auth_json(monkeypatch, tmp_path):
    # ChatGPT-subscription mode: the rule injects Authorization on chatgpt.com/backend-api/codex via
    # the codex_chatgpt_token minter (Bearer-prefixed), and box_bootstrap seeds a dummy auth.json
    # carrying the REAL account_id (read host-side from the Mac's ~/.codex/auth.json) — no env dummy.
    mac_auth = tmp_path / "auth.json"
    mac_auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"account_id": "acc-42"}}))
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_keyless", lambda: "chatgpt")
    monkeypatch.setattr(keyless, "codex_auth_json_path", lambda: mac_auth)
    p = codex.CodexPlugin()

    assert p.switches()[0].name == "codex"
    rules = p.proxy_rules({"codex": "on"})
    # Codex's API path + the startup "workspace routing discovery" call (codex ≥ 0.157), which 401s
    # on the dummy and aborts the session before any model call — nothing else on chatgpt.com.
    assert [r.path_prefix for r in rules] == [
        "/backend-api/codex",
        "/backend-api/wham/accounts/check",
    ]
    assert {(r.minter, r.label) for r in rules} == {(rules[0].minter, rules[0].label)}
    rule = rules[0]
    assert rule.host == "chatgpt.com"
    assert rule.header == "Authorization" and rule.value_prefix == "Bearer "
    assert rule.replay_on_401 is True and rule.requires == ()
    assert "foldyard.plugins.codex_chatgpt_token" in rule.minter and str(mac_auth) in rule.minter

    # chatgpt mode bakes NO env dummy (the dummy is the auth.json, not OPENAI_API_KEY).
    assert not any("OPENAI_API_KEY" in a for a in p.box_args({**_BOX_ENV, "FY_PROXY": "1"}))
    # box_bootstrap seeds the dummy auth.json with the real account_id, base64-wrapped — ambient
    # with the proxy substrate, so the rung ("codex": off here) never gates it.
    steps = p.box_bootstrap({**_BOX_ENV, "FY_PROXY": "1"})
    seed = next(s for s in steps if s["label"] == "Codex keyless auth.json")
    payload = seed["run"].split("printf %s ")[1].split(" |")[0]
    decoded = json.loads(__import__("base64").b64decode(payload))
    assert decoded["auth_mode"] == "chatgpt" and decoded["tokens"]["account_id"] == "acc-42"
    assert decoded["tokens"]["refresh_token"].startswith("fy-dummy")  # never a real token
    # Keyless also disables the codex_apps MCP (it 401s — can't auth with the codex-scoped token).
    apps = next(s for s in steps if s["label"] == "Codex disable apps MCP (keyless)")
    assert apps["run"] == "codex features disable apps"
    # NOT present on a box with no proxy substrate (nothing could ever inject there)
    assert all(
        s["label"] != "Codex disable apps MCP (keyless)" for s in p.box_bootstrap(dict(_BOX_ENV))
    )


def test_claude_box_side_state_is_identical_across_the_rung(monkeypatch):
    # Claude's half of the same invariant codex is pinned on below: the rung decides only whether
    # the HOST proxy injects, so it must leave the box byte-identical — otherwise `fy mode
    # claude=on` lands and the box keeps whatever it was created with, silently.
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    p = claude.ClaudePlugin()
    off, on = {**_BOX_ENV, "FY_PROXY": "1"}, {**_BOX_ENV, "FY_PROXY": "1", "CLAUDE_INJECT": "on"}
    assert p.box_args(dict(off)) == p.box_args(dict(on))
    assert p.box_bootstrap(dict(off)) == p.box_bootstrap(dict(on))
    assert any(s["label"] == "Claude onboarding flag" for s in p.box_bootstrap(dict(off)))


def test_codex_box_side_state_is_identical_across_the_rung(monkeypatch, tmp_path):
    # THE regression: `fy mode codex=on` is a host-side decision (does the proxy inject?), so it
    # must change NOTHING about the box — otherwise the flip lands, the box keeps whatever it was
    # created with, and codex prompts you to sign in with no hint that a recreate is what's missing.
    # That cost a real debugging session, so pin the invariant rather than the two call sites.
    mac_auth = tmp_path / "auth.json"
    mac_auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"account_id": "acc-42"}}))
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_keyless", lambda: "chatgpt")
    monkeypatch.setattr(keyless, "codex_auth_json_path", lambda: mac_auth)
    p = codex.CodexPlugin()
    off, on = {**_BOX_ENV, "FY_PROXY": "1"}, {**_BOX_ENV, "FY_PROXY": "1", "CODEX_INJECT": "on"}
    assert p.box_args(dict(off)) == p.box_args(dict(on))
    assert p.box_bootstrap(dict(off)) == p.box_bootstrap(dict(on))
    # …and the seed IS there in the rung-off box, which is the whole point.
    assert any(s["label"] == "Codex keyless auth.json" for s in p.box_bootstrap(dict(off)))


def test_codex_keyless_chatgpt_without_mac_auth_fails_loudly(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_keyless", lambda: "chatgpt")
    monkeypatch.setattr(keyless, "codex_auth_json_path", lambda: tmp_path / "absent.json")
    steps = codex.CodexPlugin().box_bootstrap({**_BOX_ENV, "FY_PROXY": "1"})
    seed = next(s for s in steps if s["label"] == "Codex keyless auth.json")
    assert seed["check"] == "false" and "codex login" in seed["run"]  # can't seed → fail the step


def test_claude_and_codex_keyless_coexist_in_one_rule_set(monkeypatch):
    # The whole point of lifting the single-minter limit: claude=on AND codex=on at once produce
    # TWO rules in one egress-proxy daemon's rule set, each its own host + minter — no collision.
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "api-key")
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_keyless", lambda: "api-key")
    monkeypatch.setattr(config, "proxy_enabled", lambda: False)
    monkeypatch.setattr(config, "proxy_passthrough", lambda: [])
    monkeypatch.setattr(config, "proxy_default_deny", lambda: False)
    reg = Registry([claude.ClaudePlugin(), codex.CodexPlugin(), proxy.ProxyPlugin()])
    daemon = reg.desired_daemons({"claude": "on", "codex": "on"})["egress-proxy"]
    ruleset = _live_rules(daemon)
    assert set(ruleset) == {"api.anthropic.com", "api.openai.com"}  # both injectors, one proxy
    assert ruleset["api.openai.com"]["header"] == "Authorization"
    assert ruleset["api.anthropic.com"]["header"] == "x-api-key"
    # Each rule carries its own minter env allowlist; neither gates the shared daemon's spawn.
    assert daemon["requires"] == []
    assert ruleset["api.openai.com"]["env"] == ["OPENAI_API_KEY"]
    assert ruleset["api.anthropic.com"]["env"] == ["ANTHROPIC_API_KEY"]


def test_capability_probe_unknown_axis_is_rejected():
    from foldyard.plugins import CapabilityProbe, Plugin, Registry, Switch

    class Bad(Plugin):
        name = "bad"

        def switches(self):
            return [Switch(name="real", levels=("off", "on"), blurb={"off": "-", "on": "-"})]

        def capability_probes(self, mode):
            return [CapabilityProbe(switch="ghost", name="p", check=lambda: (True, "ok"))]

    with pytest.raises(ValueError, match="unknown switch 'ghost'"):
        Registry([Bad()]).capability_probes({"real": "on"})


def test_capability_probe_duplicate_names_are_rejected():
    from foldyard.plugins import CapabilityProbe, Plugin, Registry, Switch

    def _mk(name):
        class P(Plugin):
            def switches(self):
                return (
                    [Switch(name="ax", levels=("off", "on"), blurb={"off": "-", "on": "-"})]
                    if name == "one"
                    else []
                )

            def capability_probes(self, mode):
                return [CapabilityProbe(switch="ax", name="dup", check=lambda: (True, "ok"))]

        P.name = name
        return P()

    with pytest.raises(ValueError, match="duplicate capability probe name 'dup'"):
        Registry([_mk("one"), _mk("two")]).capability_probes({"ax": "on"})


def test_the_live_file_names_the_open_learn_window(monkeypatch):
    # The addon rate-limits would-block rows per host; a new window must reset that, or a host
    # seen just before it gets no row inside it. The window's start is the signal.
    from foldyard import allowlist

    monkeypatch.setattr(proxy.config, "proxy_enabled", lambda: True)
    reg = Registry([proxy.ProxyPlugin()])
    monkeypatch.setattr(allowlist, "learning", lambda: None)
    assert reg.desired_daemons({})["egress-proxy"]["live"]["data"]["observing_since"] is None
    window = {"since": "2026-09-23T18:00:00+00:00", "until": "2026-09-23T19:00:00+00:00"}
    monkeypatch.setattr(allowlist, "learning", lambda: window)
    live = reg.desired_daemons({})["egress-proxy"]["live"]["data"]
    assert live["observing_since"] == window["since"]


def test_image_pull_hosts_are_one_bundle_away_from_tunnelled():
    # A pull is podman's own traffic in the guest, through the VM-wide proxy env. The walled
    # guest's store trusts the proxy CA, so a decrypted registry verifies and the registries left
    # the passthrough default; before that, one failed x509 "unknown authority" (the Lima host
    # e2e, 2026-09-23: Docker Hub served a blob from production.cloudfront.docker.com). A VM
    # provisioned without a CA still needs them tunnelled, so `@containers` must hold them all.
    import inspect

    from foldyard import init as init_mod

    scaffold = inspect.getsource(init_mod)
    pull_hosts = {
        "registry-1.docker.io",
        "auth.docker.io",
        "production.cloudfront.docker.com",
        "production.cloudflare.docker.com",
        "ghcr.io",
        "pkg-containers.githubusercontent.com",
    }
    tunnelled = proxy._resolve_passthrough(["@containers"])
    assert pull_hosts <= set(tunnelled), pull_hosts - set(tunnelled)
    # …and the scaffold RECOMMENDS all of them: tunnelling decides decryption, not the wall. Docker
    # Hub serves blobs from either CDN, so an enforcing wall missing one refuses the pull.
    for host in pull_hosts:
        assert f'host = "{host}"' in scaffold, host


def test_the_default_tunnels_the_apt_mirrors_the_common_base_images_use():
    # `@linux` is in the default because apt over HTTPS (GnuTLS) reads only the image's own store,
    # so it can't verify a decrypted mirror. Debian's mirrors are the ones most images fetch from
    # (`python:*-slim`, `debian:*`, the scaffold's `[[box.tools]]` packages), not only Ubuntu's.
    tunnelled = set(proxy._resolve_passthrough(list(config.DEFAULT_PASSTHROUGH)))
    mirrors = {"deb.debian.org", "security.debian.org", "archive.ubuntu.com", "security.ubuntu.com"}
    assert mirrors <= tunnelled, mirrors - tunnelled


def test_the_live_file_carries_the_rules_derived_defaults(monkeypatch):
    # Only the names a rule reads, and only derived (non-secret) values — env_defaults.
    reg = Registry([_Github(), proxy.ProxyPlugin()])
    monkeypatch.setattr(
        reg, "env_defaults", lambda mode: {"FY_INJECT_GITHUB": "123", "UNRELATED": "x"}
    )
    live = reg.desired_daemons({"github": "on"})["egress-proxy"]["live"]["data"]
    assert live["defaults"] == {"FY_INJECT_GITHUB": "123"}


def test_proxy_daemon_names_the_forwarder_key_by_path_only_once_one_exists(monkeypatch, tmp_path):
    # ADR-0034 + ADR-0030: the key is read by the addon from a FILE its live settings name — never
    # carried in the launch env (which would restart the proxy on a toggle, and hand a secret to
    # anything that reads the process's environment). A project that never turned attribution on
    # has no key, and its proxy's live settings say nothing about origins: nothing changes.
    monkeypatch.setattr(proxy.config, "proxy_enabled", lambda: True)
    monkeypatch.setattr(proxy.config, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(proxy.config, "machine_attribution", lambda: "record")
    reg = Registry([proxy.ProxyPlugin()])
    spec = reg.desired_daemons({})["egress-proxy"]
    assert "origin" not in spec["live"]["data"]
    key = tmp_path / "forwarder.key"
    key.write_text("ab" * 32 + "\n")
    on = reg.desired_daemons({})["egress-proxy"]
    assert on["live"]["data"]["origin"] == {"key_file": str(key), "record": True}
    assert on["env"] == spec["env"] and on["cmd"] == spec["cmd"]  # no restart, no key in env
    assert "ab" * 32 not in json.dumps(on["env"]) + json.dumps(on["cmd"])
    # turned off again: still verified and stripped (a VM may still run the forwarder until its
    # restart), no longer recorded as `unattributed` on every row
    monkeypatch.setattr(proxy.config, "machine_attribution", lambda: "off")
    off = reg.desired_daemons({})["egress-proxy"]
    assert off["live"]["data"]["origin"] == {"key_file": str(key), "record": False}


def test_a_bad_attribution_value_never_crashes_the_proxys_spec(monkeypatch, tmp_path):
    # The supervisor builds this spec every tick: a value preflight refuses must not kill it.
    monkeypatch.setattr(proxy.config, "proxy_enabled", lambda: True)
    monkeypatch.setattr(proxy.config, "state_dir", lambda: tmp_path)
    (tmp_path / "forwarder.key").write_text("ab" * 32 + "\n")
    monkeypatch.setenv("MACHINE_ATTRIBUTION", "bogus")
    spec = Registry([proxy.ProxyPlugin()]).desired_daemons({})["egress-proxy"]
    assert spec["live"]["data"]["origin"]["record"] is False


# ── no in-box login: what `fy verify` / `fy doctor` say in the box (ADR-0008, amended) ───────


def _plant_claude(home):
    (home / ".credentials.json").write_text('{"claudeAiOauth": {"accessToken": "sk-ant-oat01-x"}}')


def _plant_codex(home):
    (home / "auth.json").write_text('{"OPENAI_API_KEY": "sk-proj-real"}')


_STORED_LOGIN = [
    (claude.ClaudePlugin, "claude_enabled", "CLAUDE_CONFIG_DIR", _plant_claude, "Claude"),
    (codex.CodexPlugin, "codex_enabled", "CODEX_HOME", _plant_codex, "Codex"),
]
_AGENT_CRED_ENV = (
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "COPILOT_GITHUB_TOKEN",
)


@pytest.fixture
def agent_home(monkeypatch, tmp_path):
    for name in _AGENT_CRED_ENV:
        monkeypatch.delenv(name, raising=False)
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    return tmp_path


@pytest.mark.parametrize(("plugin", "enabled", "_var", "plant", "label"), _STORED_LOGIN)
def test_verify_passes_a_box_with_no_stored_login(
    monkeypatch, agent_home, plugin, enabled, _var, plant, label
):
    monkeypatch.setattr(config, enabled, lambda: True)
    rows = list(plugin().verify_checks(_vctx()))
    assert rows and _statuses(rows) == ["pass"] * len(rows)
    assert any(f"no {label} login" in msg for _, msg in rows)


@pytest.mark.parametrize(("plugin", "enabled", "_var", "plant", "label"), _STORED_LOGIN)
def test_verify_fails_a_login_stored_in_the_box(
    monkeypatch, agent_home, plugin, enabled, _var, plant, label
):
    monkeypatch.setattr(config, enabled, lambda: True)
    plant(agent_home)
    rows = list(plugin().verify_checks(_vctx()))
    failed = [msg for status, msg in rows if status == "fail"]
    assert len(failed) == 1 and str(agent_home) in failed[0] and label in failed[0]


@pytest.mark.parametrize(
    ("plugin", "enabled", "name", "dummy"),
    [
        (claude.ClaudePlugin, "claude_enabled", "CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-dummy"),
        (codex.CodexPlugin, "codex_enabled", "OPENAI_API_KEY", "sk-dummy"),
    ],
)
def test_verify_fails_a_real_credential_in_the_agents_env(
    monkeypatch, agent_home, plugin, enabled, name, dummy
):
    monkeypatch.setattr(config, enabled, lambda: True)
    monkeypatch.setenv(name, dummy)
    assert "fail" not in _statuses(plugin().verify_checks(_vctx()))
    monkeypatch.setenv(name, "sk-real-looking")
    failed = [msg for status, msg in plugin().verify_checks(_vctx()) if status == "fail"]
    assert len(failed) == 1 and name in failed[0]


@pytest.mark.parametrize(("plugin", "enabled", "_var", "plant", "label"), _STORED_LOGIN)
def test_verify_watches_every_box_but_says_nothing_on_the_host(
    monkeypatch, agent_home, plugin, enabled, _var, plant, label
):
    # Like the [[inject]] kinds' credential vars: watched in EVERY box, declared or not — a box
    # without the table that holds a real login or key is exactly what verify must not pass.
    plant(agent_home)
    monkeypatch.setattr(config, enabled, lambda: True)
    assert list(plugin().verify_checks(_vctx(in_box=False))) == []  # the volume isn't here
    monkeypatch.setattr(config, enabled, lambda: False)
    assert any(s == "fail" and label in m for s, m in plugin().verify_checks(_vctx()))


@pytest.mark.parametrize(("plugin", "enabled", "_var", "plant", "label"), _STORED_LOGIN)
def test_box_doctor_names_a_stored_login_and_how_to_remove_it(
    monkeypatch, agent_home, plugin, enabled, _var, plant, label
):
    monkeypatch.setattr(config, enabled, lambda: True)
    [(status, name, detail)] = list(plugin().box_doctor_checks(_ctx()))
    assert status == "ok" and name == f"{label.lower()} login"
    plant(agent_home)
    [(status, name, detail)] = list(plugin().box_doctor_checks(_ctx()))
    assert status == "fail" and str(agent_home) in detail
    assert ("/logout" if label == "Claude" else "codex logout") in detail


def test_verify_reads_claudes_default_state_file_when_its_config_dir_is_unset(
    monkeypatch, agent_home
):
    # Without CLAUDE_CONFIG_DIR (a box with no [claude], which verify watches too) Claude keeps
    # `.claude.json` BESIDE ~/.claude, at $HOME/.claude.json — not inside it.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.setenv("HOME", str(agent_home))
    monkeypatch.setattr(config, "claude_enabled", lambda: False)
    (agent_home / ".claude.json").write_text('{"primaryApiKey": "sk-ant-api03-real"}')
    failed = [m for s, m in claude.ClaudePlugin().verify_checks(_vctx()) if s == "fail"]
    assert len(failed) == 1 and str(agent_home / ".claude.json") in failed[0]


@pytest.mark.parametrize(("plugin", "enabled", "_var", "plant", "label"), _STORED_LOGIN)
def test_box_doctor_speaks_for_an_undeclared_agent_only_when_it_finds_a_login(
    monkeypatch, agent_home, plugin, enabled, _var, plant, label
):
    # Verify watches every box; doctor agrees with it on a finding, without a row per absent agent.
    monkeypatch.setattr(config, enabled, lambda: False)
    assert list(plugin().box_doctor_checks(_ctx())) == []
    plant(agent_home)
    [(status, name, _detail)] = list(plugin().box_doctor_checks(_ctx()))
    assert status == "fail" and name == f"{label.lower()} login"


def test_compose_profiles_from_several_plugins_are_unioned():
    # gcp=user's `metadata` and fakecred=user's `fakecred` both run: a plain merge kept the last
    # plugin's, so the metadata emulator's profile vanished from the posture, and re-rendering
    # took the live level's emulator for one no level wants.
    class A(plugins.Plugin):
        name = "a"

        def derive_env(self, mode):
            return {"COMPOSE_PROFILES": "metadata,cloudsql", "A": "1"}

    class B(plugins.Plugin):
        name = "b"

        def derive_env(self, mode):
            return {"COMPOSE_PROFILES": "fakecred,metadata", "B": "2"}

    class C(plugins.Plugin):
        name = "c"

        def derive_env(self, mode):
            return {"A": "3"}

    env = plugins.Registry([A(), B(), C()]).derive_env({})
    assert env == {"COMPOSE_PROFILES": "metadata,cloudsql,fakecred", "A": "3", "B": "2"}
