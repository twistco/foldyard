"""The widenings inventory (`fy config widenings`) — what a config asks the HOST to allow.

Two jobs, and the tests split along them: report the standing decisions accurately (which hosts
escape capture, where each credential is delivered, who steers the agent), and WARN about config
that reads as a control but is no longer honoured. The second is the one that earns the doctor row:
a `[proxy] allow` list looks locked down and does nothing.
"""

from __future__ import annotations

import pytest

from foldyard import config, configpin, exposure

BASE = '[project]\nname = "acme"\n\n[proxy]\n'


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A checkout + isolated host state; returns `write(toml, local=…) -> Config`."""
    repo, state = tmp_path / "repo", tmp_path / "state"
    repo.mkdir()
    monkeypatch.setenv("FOLDYARD_STATE_DIR", str(state))
    monkeypatch.setattr(config, "in_box", lambda: False)

    def write(toml: str, local: str = "") -> config.Config:
        (repo / "foldyard.toml").write_text(toml)
        if local:
            (repo / "foldyard.local.toml").write_text(local)
        return config.resolve(worktree="", repo=repo)

    return write


def collect(cfg, mode=None):
    with config.using(cfg):
        return exposure.collect(cfg, mode or {})


def rendered(cfg, mode=None) -> str:
    with config.using(cfg):
        return "\n".join(exposure.render(exposure.collect(cfg, mode or {})))


# ── capture exemptions ────────────────────────────────────────────────────────────────


def test_a_bundle_ref_is_counted_not_just_echoed(checkout):
    """The whole point: `@all` is one token that means ~200 hosts, and nothing else prints that."""
    exp = collect(checkout(BASE + 'passthrough = ["@all"]\n'))

    assert exp.hosts > 100 and exp.wildcards > 0
    assert exp.bundle_refs == ["@all"] and exp.literals == []
    assert f"{exp.hosts} hosts" in rendered(checkout(BASE + 'passthrough = ["@all"]\n'))


def test_an_undeclared_passthrough_reports_the_default_it_falls_back_to(checkout):
    body = rendered(checkout(BASE + "enforce = true\n"))
    assert "not declared → defaults to @jvm @linux" in body
    assert "hosts ·" in body  # the count, whatever the bundles currently hold


def test_an_empty_passthrough_says_everything_is_decrypted(checkout):
    exp = collect(checkout(BASE + "passthrough = []\n"))
    assert exp.hosts == 0
    assert "nothing exempt: every host is decrypted" in rendered(
        checkout(BASE + "passthrough = []\n")
    )


def test_literal_hosts_are_named_because_they_are_the_repo_controlled_ones(checkout):
    cfg = checkout(BASE + 'passthrough = ["@python", "exfil.example", "*.corp.example"]\n')
    exp = collect(cfg)

    assert exp.literals == ["exfil.example", "*.corp.example"]
    assert "Declared literally here: exfil.example, *.corp.example" in rendered(cfg)


def test_a_git_host_tunnelled_blind_says_its_pushes_cannot_be_refused(checkout):
    # The proxy refuses a git push by its URL, which it can't see inside a blind tunnel. `@vcs`
    # tunnels github.com, gitlab.com and bitbucket.org: name them, so the gap is a known decision.
    cfg = checkout(BASE + 'passthrough = ["@vcs"]\n')
    exp = collect(cfg)
    assert exp.blind_git_hosts == ["github.com", "gist.github.com", "gitlab.com", "bitbucket.org"]
    body = rendered(cfg)
    assert (
        "⚠ git pushes to github.com, gist.github.com, gitlab.com, bitbucket.org can't be refused"
        in body
    )
    # A posture choice the report names, not a misconfiguration: no doctor WARN for it.
    assert exp.concerns == []


def test_a_wildcard_covers_a_git_host_as_the_proxy_matches_it(checkout):
    # `*.github.com` is subdomains only (the proxy's semantics): gist, not github.com itself.
    assert collect(checkout(BASE + 'passthrough = ["*.github.com"]\n')).blind_git_hosts == [
        "gist.github.com"
    ]


def test_every_tunnelled_host_says_a_push_through_it_is_not_refused(checkout):
    # A self-hosted git server is a literal like any other: the general line covers it.
    cfg = checkout(BASE + 'passthrough = ["git.corp.example"]\n')
    assert collect(cfg).blind_git_hosts == []
    body = rendered(cfg)
    assert "Nor is a git push through one refused" in body
    assert "⚠ git pushes" not in body


def test_nothing_tunnelled_says_nothing_about_pushes(checkout):
    assert "git push" not in rendered(checkout(BASE + "passthrough = []\n"))


def test_an_unknown_bundle_ref_is_a_concern_because_it_silently_expands_to_nothing(checkout):
    cfg = checkout(BASE + 'passthrough = ["@pyton"]\n')
    exp = collect(cfg)

    assert exp.unknown_refs == ["pyton"] and exp.hosts == 0
    assert exp.concerns == ["unknown passthrough bundle @pyton"]
    assert exposure.doctor_row(exp)[0] is None  # WARN


# ── injection targets ─────────────────────────────────────────────────────────────────

INJECT = """
[[inject]]
switch = "penpot"
host = "penpot.example"
query_param = "userToken"
path_prefix = "/mcp"
"""


def test_a_declared_but_off_injector_is_still_reported(checkout):
    """A latent target is exactly what an operator needs to see BEFORE arming the axis."""
    cfg = checkout(BASE + "passthrough = []\n" + INJECT)
    target = next(t for t in collect(cfg).targets if "penpot" in t.source)

    assert target.host == "penpot.example/mcp"  # the path prefix bounds it — show it
    assert target.active is False
    assert target.from_config is True  # ← the bit that says "adopting a change re-points this"
    assert "$FY_INJECT_PENPOT" in target.source  # the DERIVED var, not any declared one

    armed = next(t for t in collect(cfg, {"penpot": "on"}).targets if "penpot" in t.source)
    assert armed.active is True


GITHUB = """
[[inject]]
switch = "github"
kind = "github-app"
app_id = "1"
installation_id = "2"

[[inject]]
switch = "github-user"
kind = "gh-cli"
emergency = true
"""


def test_a_kinds_pinned_host_is_reported_and_two_rows_on_one_host_both_show(checkout):
    """A `github-app` row names no host (the kind pins api.github.com) — it's still a target, and
    the emergency `gh-cli` row on the same host is a second, different credential, not a duplicate."""
    targets = collect(checkout(BASE + "passthrough = []\n" + GITHUB)).targets
    app, user = (
        next(t for t in targets if f"[[inject]] {s} " in t.source)
        for s in ("github", "github-user")
    )

    assert app.host == user.host == "api.github.com"
    assert app.from_config and user.from_config
    assert "github-app" in app.source and "$FY_INJECT_GITHUB" in app.source
    assert "gh-cli" in user.source and "your own gh token" in user.source


def test_two_switches_overlapping_are_listed_but_marked_held_back(checkout):
    """Both on, both on api.github.com: the proxy is handed neither (`Registry.injecting_rules`),
    so `[ON]` alone would contradict `fy mode`'s error row. Each row stays listed — the declaration
    is still a widening the moment one switch goes off — and says why it isn't injected now."""
    cfg = checkout(BASE + "passthrough = []\n" + GITHUB)
    targets = collect(cfg, {"github": "on", "github-user": "on"}).targets
    app, user = (
        next(t for t in targets if f"[[inject]] {s} " in t.source)
        for s in ("github", "github-user")
    )

    hint = "Turn one off first: `fy mode github-user=off` or `fy mode github=off`"
    assert app.active and user.active
    assert app.held_back == (
        f"⚠ HELD BACK: overlaps `github-user` on api.github.com, so the proxy injects neither "
        f"credential there. {hint}",
    )
    assert user.held_back == (
        f"⚠ HELD BACK: overlaps `github` on api.github.com, so the proxy injects neither "
        f"credential there. {hint}",
    )
    body = rendered(cfg, {"github": "on", "github-user": "on"})
    assert body.count("[ON · HELD BACK]") == 2 and "[ON]" not in body
    # One switch on: nothing overlaps, nothing is held back.
    alone = collect(cfg, {"github": "on"}).targets
    assert all(t.held_back == () for t in alone)


def test_a_combined_overlap_is_held_back_with_the_command_that_ends_it():
    # A rule only several switches produce together belongs to none of them, so the line names the
    # combination and the way out, as `fy mode`'s error row does — never a guessed "other switch".
    from foldyard.plugins import InjectOverlap, InjectRule

    x = InjectRule(host="api.x.test", header="Authorization", minter="1")
    y = InjectRule(host="api.x.test", header="Authorization", minter="2", path_prefix="/v1")
    overlap = InjectOverlap(
        ("b", "c"), ("on", "on"), ("off", "off"), (x, y), combined=True, fix="together"
    )
    held = exposure._held_back([overlap])
    assert (
        held[x]
        == held[y]
        == (
            "⚠ HELD BACK: api.x.test/v1 would get more than one credential with b=on, c=on, so the "
            "proxy injects none of them there. No one of them ends it alone; turn them off together: "
            "`fy mode b=off c=off`",
        )
    )


def test_a_packaged_rule_overlapping_an_inject_row_is_listed_too(checkout):
    # An [[inject]] row and keyless Claude both on api.anthropic.com: the proxy holds back BOTH, so
    # both must be listed. Location-based de-duplication (which keeps a row's own rule from showing
    # twice) dropped Claude's — a second credential, not the row's — and the doctor counted one.
    cfg = checkout(
        BASE
        + "passthrough = []\n"
        + '[claude]\nkeyless = "api-key"\n\n'
        + '[[inject]]\nswitch = "anth"\nhost = "api.anthropic.com"\nheader = "x-api-key"\n'
    )
    mode = {"anth": "on", "claude": "on"}
    on_host = [t for t in collect(cfg, mode).targets if t.host == "api.anthropic.com" and t.active]
    assert len(on_host) == 2
    assert all(t.held_back for t in on_host)
    _ok, _name, detail = exposure.doctor_row(collect(cfg, mode))
    assert "2 held back by an overlap" in detail
    # One credential alone is still listed once: a row's own rule never shows twice.
    alone = [t for t in collect(cfg, {"anth": "on"}).targets if t.host == "api.anthropic.com"]
    assert len([t for t in alone if t.active]) == 1


HARNESS = (
    '[claude]\nkeyless = "oauth"\n\n'
    '[[inject]]\nswitch = "haiku"\nhost = "api.anthropic.com"\nheader = "x-api-key"\n'
    'box_env = { HAIKU_API_KEY = "x" }\n'
)


def test_header_disjoint_credentials_on_one_host_both_show_and_neither_is_held_back(checkout):
    # Keyless Claude on its OAuth token (authorization) and a harness row on an API key
    # (x-api-key, with its dummy): the proxy routes each request by the dummy it carries, so both
    # are injected — two live credentials on one host, each its own line.
    cfg = checkout(BASE + "passthrough = []\n" + HARNESS)
    mode = {"haiku": "on", "claude": "on"}
    on_host = [t for t in collect(cfg, mode).targets if t.host == "api.anthropic.com"]
    assert len(on_host) == 2 and all(t.active and not t.held_back for t in on_host)
    _ok, _name, detail = exposure.doctor_row(collect(cfg, mode))
    assert "2 injector targets live" in detail and "held back" not in detail
    # The row alone on: Claude's credential can join it there, so it is listed as latent rather
    # than folded into the row's line — it is a second credential, not the row's.
    targets = [t for t in collect(cfg, {"haiku": "on"}).targets if t.host == "api.anthropic.com"]
    assert [t.active for t in targets] == [True, False]
    assert targets[1].source.startswith("Claude keyless proxy")
    assert "fy mode claude=on" in targets[1].source


def test_a_resting_row_is_listed_once_not_again_as_its_own_latent_rung(checkout):
    # The latent pass asks what each resting switch's next rung would arm, and a row's own `on`
    # rung arms the row's rule: listed again, that is a second line for the same credential.
    cfg = checkout(BASE + "passthrough = []\n" + GITHUB)
    on_host = [t for t in collect(cfg, {}).targets if t.host == "api.github.com"]
    assert on_host and all(t.from_config for t in on_host)  # the rows' own lines, nothing latent
    assert not [t for t in on_host if "arms with" in t.source]


def test_a_latent_rung_never_lists_a_rows_rule_under_its_own_switch(checkout):
    # The harness row on, scoped to a path, and Claude at rest: Claude's latent rung re-derives
    # every rule, the row's too. Only Claude's is Claude's to arm.
    scoped = HARNESS.replace(
        'header = "x-api-key"', 'path_prefix = "/v1/messages"\nheader = "x-api-key"'
    )
    targets = collect(checkout(BASE + "passthrough = []\n" + scoped), {"haiku": "on"}).targets
    armed_by_claude = [t for t in targets if "fy mode claude=on" in t.source]
    assert [t.host for t in armed_by_claude] == ["api.anthropic.com"]
    assert armed_by_claude[0].source.startswith("Claude keyless proxy")


def test_the_doctor_row_does_not_count_a_held_back_target_as_live(checkout):
    cfg = checkout(BASE + "passthrough = []\n" + GITHUB)
    ok, _name, detail = exposure.doctor_row(collect(cfg, {"github": "on", "github-user": "on"}))
    # Not a WARN of its own: the `credential overlap` row already fails, with the fix.
    assert ok is True
    assert "0 injector targets live" in detail
    assert "2 held back by an overlap" in detail


def _record_scope(identity: str, permissions: dict, reach: str = "selected repositories"):
    from foldyard import credscope
    from foldyard.plugins import CredentialScope

    credscope.observe(
        "github", CredentialScope(identity, permissions, reach), "2026-10-05T12:03:00+00:00"
    )


@pytest.fixture(autouse=True)
def two_hours_after_the_probe(monkeypatch):
    """The report's clock, two hours after `_record_scope`'s reading, so ages are deterministic."""
    from datetime import UTC, datetime

    from foldyard import devmode

    monkeypatch.setattr(devmode, "now", lambda: datetime(2026, 10, 5, 14, 3, tzinfo=UTC))


def test_a_github_app_row_reports_the_last_probed_scope_and_flags_write(checkout, monkeypatch):
    """ADR-0031: the App installation's permissions ARE the box's scope, so the inventory shows
    them — from the supervisor's record, offline (a report never calls GitHub)."""
    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("network"))
    _record_scope("App 1, installation 2", {"issues": "write", "actions": "read"})
    cfg = checkout(BASE + "passthrough = []\n" + GITHUB)
    app = next(t for t in collect(cfg).targets if "[[inject]] github " in t.source)
    assert app.scope == (
        "scope (probed 2026-10-05T12:03:00+00:00, 2h ago): actions:read, issues:WRITE — selected "
        "repositories",
        "⚠ write or admin: issues — what the box can change through this credential",
    )
    body = rendered(cfg)
    assert "issues:WRITE" in body and "⚠ write or admin: issues" in body
    # A kind that reads no scope reports none.
    user = next(t for t in collect(cfg).targets if "github-user" in t.source)
    assert user.scope == ()


def test_a_level_foldyard_does_not_know_is_flagged_on_its_own_line(checkout):
    # Unknown must not read as safe: it is named, as it reads, as possibly elevated.
    _record_scope("App 1, installation 2", {"issues": "write", "workflows": "maintain"})
    cfg = checkout(BASE + "passthrough = []\n" + GITHUB)
    app = next(t for t in collect(cfg).targets if "[[inject]] github " in t.source)
    assert app.scope[1:] == (
        "⚠ write or admin: issues — what the box can change through this credential",
        "⚠ a level foldyard doesn't recognise, treated as write or admin: workflows:maintain",
    )


def test_a_scope_the_probe_can_no_longer_read_is_shown_as_possibly_stale(checkout):
    from foldyard import credscope

    _record_scope("App 1, installation 2", {"actions": "read"})
    credscope.mark_unread("github", "App 1, installation 2", "2026-10-05T13:03:00+00:00")
    cfg = checkout(BASE + "passthrough = []\n" + GITHUB)
    app = next(t for t in collect(cfg).targets if "[[inject]] github " in t.source)
    assert app.scope == (
        "scope (probed 2026-10-05T12:03:00+00:00, 2h ago): actions:read — selected repositories",
        "⚠ may be stale: the probe couldn't read the scope at 2026-10-05T13:03:00+00:00 (1h ago) "
        "and hasn't since; this is the last reading",
    )


def test_an_unprobed_github_app_says_so_and_how_it_gets_probed(checkout):
    # Including when the only record is ANOTHER installation's: an adopted `installation_id`
    # change must not show the previous App's permissions as this one's.
    _record_scope("App 1, installation 999", {"contents": "write"})
    cfg = checkout(BASE + "passthrough = []\n" + GITHUB)
    app = next(t for t in collect(cfg).targets if "[[inject]] github " in t.source)
    (line,) = app.scope
    assert "not yet probed" in line and "`fy mode github=on`" in line
    assert "contents" not in rendered(cfg)


def test_in_the_box_the_scope_points_at_the_computer_that_holds_it(checkout, monkeypatch):
    # The record is host state the box can't read: "not yet probed" there would be a false claim.
    cfg = checkout(BASE + "passthrough = []\n" + GITHUB)
    monkeypatch.setattr(config, "in_box", lambda: True)
    app = next(t for t in collect(cfg).targets if "[[inject]] github " in t.source)
    assert app.scope == ("scope: recorded on your computer, where `fy config widenings` shows it",)


def test_a_read_only_scope_raises_no_flag(checkout):
    _record_scope("App 1, installation 2", {"actions": "read"}, reach="all repositories")
    cfg = checkout(BASE + "passthrough = []\n" + GITHUB)
    app = next(t for t in collect(cfg).targets if "[[inject]] github " in t.source)
    assert app.scope == (
        "scope (probed 2026-10-05T12:03:00+00:00, 2h ago): actions:read — all repositories",
    )


def test_packaged_targets_come_from_the_registry_not_from_guessed_constants(checkout):
    """Codex's ChatGPT rung injects on chatgpt.com/backend-api/codex, not the API host. A report
    that hardcoded hosts would name the wrong destination — so it asks the plugins."""
    cfg = checkout(BASE + 'passthrough = []\n\n[codex]\nkeyless = "chatgpt"\n')
    hosts = {t.host: t for t in collect(cfg).targets}

    target = hosts["chatgpt.com/backend-api/codex"]
    assert target.from_config is False  # fixed in package code
    assert "fy mode codex=on" in target.source  # …and how to arm it


def test_targets_name_the_file_that_declares_them(checkout):
    """ "Does this apply to my colleagues?" — foldyard.local.toml is gitignored and wins the merge."""
    cfg = checkout(BASE + "passthrough = []\n", local='[claude]\nkeyless = "oauth"\n')
    target = next(t for t in collect(cfg).targets if t.host == "api.anthropic.com")

    assert target.origin == exposure.LOCAL
    assert "yours only" in rendered(cfg)


def test_a_vscode_table_is_reported_as_the_attach_that_forwards_host_credentials(checkout):
    # The editor attach is the one declared surface that carries a push path INTO the box (the
    # host's SSH agent + git credentials, forwarded by Dev Containers with no setting to stop it).
    # It belongs in the inventory as a known, neutralised widening — not as a surprise `fy verify`
    # row the first time someone opens a terminal in the attach.
    cfg = checkout(BASE + "passthrough = []\n\n[vscode]\n")
    assert collect(cfg).vscode_origin == exposure.SHARED
    out = rendered(cfg)
    assert "editor attach   [vscode]" in out and "EMPTY agent" in out and "fences CONNECT" in out

    cfg = checkout(BASE + "passthrough = []\n")
    assert collect(cfg).vscode_origin is None
    assert "editor attach" not in rendered(cfg)


def test_compose_env_names_are_reported_as_host_env_the_box_can_read(checkout):
    # The compose client runs on the operator's computer over box-writable compose files, so a
    # name in `[project] compose_env` is a host variable any `${NAME}` there hands to a container.
    cfg = checkout('[project]\nname = "acme"\ncompose_env = ["NPM_TOKEN"]\n\n[proxy]\n')
    assert collect(cfg).compose_env == (["NPM_TOKEN"], exposure.SHARED)
    out = rendered(cfg)
    assert "[project] compose_env" in out and "NPM_TOKEN" in out
    assert "readable from the box" in out

    cfg = checkout(BASE + "passthrough = []\n")
    assert collect(cfg).compose_env is None
    assert "compose_env" not in rendered(cfg)


def test_firewall_openings_are_reported_as_bypassing_the_proxy(checkout):
    # The widest thing config can ask for: traffic that skips the proxy, its log and the allowlist.
    machine = (
        '\n[machine]\nbackend = "lima"\nfirewall = true\nfirewall_allow = '
        '[{ to = "34.147.131.70", port = 3307, why = "Cloud SQL" }]\n'
    )
    cfg = checkout(BASE + "passthrough = []\n" + machine)
    exp = collect(cfg)
    assert exp.openings == [("34.147.131.70/32", 3307, "Cloud SQL")]
    assert exp.openings_origin == exposure.SHARED
    out = rendered(cfg)
    assert "[machine] firewall_allow" in out and "34.147.131.70/32 tcp/3307" in out
    assert "Cloud SQL" in out and "bypass" in out
    assert "1 direct opening" in out  # on the Context line too

    cfg = checkout(BASE + "passthrough = []\n")
    assert collect(cfg).openings == []
    assert "firewall_allow" not in rendered(cfg)


def test_an_invalid_opening_is_a_concern_not_an_exit(checkout):
    # `fy doctor` must finish: a bad entry (which the VM never applies) becomes a warn row.
    machine = (
        '\n[machine]\nbackend = "lima"\nfirewall = true\nfirewall_allow = '
        '[{ to = "10.0.0.1", port = 5432, why = "x" }]\n'
    )
    cfg = checkout(BASE + "passthrough = []\n" + machine)
    exp = collect(cfg)
    assert exp.openings == []
    assert any("firewall_allow" in c for c in exp.concerns)
    assert exposure.doctor_row(exp)[0] is not True
    assert "firewall_allow" in rendered(cfg)


def test_a_shared_agent_prompt_says_it_steers_everyone(checkout):
    cfg = checkout(BASE + 'passthrough = []\n\n[claude]\nsystem_prompt = "one\\ntwo\\n"\n')
    assert collect(cfg).prompts == [("[claude].system_prompt", 2, exposure.SHARED)]
    assert "prepended to every colleague's agent" in rendered(cfg)


def test_the_codex_prompt_is_inventoried_like_claudes(checkout):
    """Both agents take a repo-controlled prompt now (Codex's arrives as a developer instruction),
    and steering a privileged actor is the same exposure whichever CLI reads it."""
    cfg = checkout(
        BASE + 'passthrough = []\n\n[codex]\nsystem_prompt = "one\\ntwo\\n"\n',
        local='[codex]\nsystem_prompt = "mine\\n"\n',
    )
    assert collect(cfg).prompts == [("[codex].system_prompt", 1, exposure.LOCAL)]
    assert "prepended to your agent" in rendered(cfg)


def test_the_copilot_prompt_is_inventoried_like_the_others(checkout):
    """Copilot's prompt arrives as an instruction FILE rather than a flag, but it steers the same
    privileged actor — so it is the same exposure and belongs in the same section."""
    cfg = checkout(
        BASE + 'passthrough = []\n\n[copilot]\nsystem_prompt = "one\\ntwo\\n"\n',
        local='[copilot]\nsystem_prompt = "mine\\n"\n',
    )
    assert collect(cfg).prompts == [("[copilot].system_prompt", 1, exposure.LOCAL)]
    assert "prepended to your agent" in rendered(cfg)


def test_agent_cli_config_is_inventoried_beside_the_prompts(checkout):
    """`[claude.settings]` / `[codex.config]` reach the agent on the command line, and a `hooks` or
    `permissions` entry there steers it harder than any prompt — so they belong in the same
    section. Listed by KEY: Codex's as the flattened dotted paths the launcher really emits."""
    cfg = checkout(
        BASE + 'passthrough = []\n\n[claude.settings]\nmodel = "claude-opus-4-8"\n'
        "\n[codex.config.tui]\nraw_output_mode = false\n",
        local='[claude.settings]\nmodel = "mine"\n',
    )
    exp = collect(cfg)

    assert exp.agent_config == [
        ("[claude.settings]", ["model"], exposure.LOCAL),  # local wins the merge → yours only
        ("[codex.config]", ["tui.raw_output_mode"], exposure.SHARED),
    ]
    body = rendered(cfg)
    assert "1 setting passed to your agent on the command line: model." in body
    assert "tui.raw_output_mode" in body and "every colleague's agent" in body


# ── disabled blocks: the one statement whose effect is an absence ─────────────────────


def test_a_locally_disabled_block_is_reported_as_gone_and_as_yours_only(checkout):
    """A `disabled = true` deletes the block from the resolved config, so nothing downstream can
    show it — including the widening it used to declare. Unreported, "why is there no codex row?"
    would have no answer anywhere."""
    cfg = checkout(
        BASE + 'passthrough = []\n\n[codex]\nkeyless = "chatgpt"\n',
        local="[codex]\ndisabled = true\n",
    )
    exp = collect(cfg, {"codex": "on"})

    assert exp.disabled == [("[codex]", exposure.LOCAL)]
    assert not [t for t in exp.targets if "chatgpt.com" in t.host]  # the widening went with it
    body = rendered(cfg, {"codex": "on"})
    assert "removed from the resolved config, on this machine only" in body


def test_a_shared_disabled_block_says_it_is_off_for_everyone(checkout):
    cfg = checkout(BASE + 'passthrough = []\n\n[codex]\nkeyless = "chatgpt"\ndisabled = true\n')
    assert collect(cfg).disabled == [("[codex]", exposure.SHARED)]
    assert "for everyone" in rendered(cfg)


def test_nothing_disabled_means_no_section_at_all(checkout):
    cfg = checkout(BASE + "passthrough = []\n")
    assert collect(cfg).disabled == []
    assert "disabled blocks" not in rendered(cfg)


# ── ignored keys: the reason the row warns ────────────────────────────────────────────


def test_a_stale_proxy_allow_list_is_named_with_the_verb_that_replaced_it(checkout):
    """The finding this was built for: grants moved host-side, so a committed allow list looks
    locked down and does nothing."""
    cfg = checkout(BASE + 'allow = ["github.com", "pypi.org"]\npassthrough = []\n')
    exp = collect(cfg)

    key, values, fix, origin = exp.ignored[0]
    assert key == "[proxy] allow" and values == ["github.com", "pypi.org"]
    assert "fy allow add" in fix and origin == exposure.SHARED
    assert exp.concerns == ["`[proxy] allow` is IGNORED (2 entries)"]

    body = rendered(cfg)
    assert "nothing consumes them" in body and "github.com, pypi.org" in body


def test_a_retired_github_table_is_named_as_ignored_with_where_github_went(checkout):
    """[plugins.github] was removed (ADR-0031). `fy up` refuses it, but `fy doctor` and `fy config
    widenings` are where an operator looks when GitHub access went quiet, so they name it too —
    with its `permissions` map, which reads as a control and is now the App installation's."""
    cfg = checkout(
        BASE + "passthrough = []\n\n[plugins.github]\n"
        'app_id = "1"\npermissions = { contents = "write" }\n'
    )
    exp = collect(cfg)

    key, values, fix, origin = exp.ignored[0]
    assert key == "[plugins.github]" and origin == exposure.SHARED
    assert values == ["app_id = 1", "permissions = {'contents': 'write'}"]
    assert "[[inject]]" in fix and "github-app" in fix and "installation" in fix
    assert exp.concerns == ["`[plugins.github]` is IGNORED (2 entries)"]
    assert exposure.doctor_row(exp)[0] is None  # WARN


def test_a_declared_inject_token_env_is_named_as_ignored(checkout):
    """Derived from the axis since the audit's fourth round — a config that still declares one is
    pointing at a host.env var nothing reads."""
    cfg = checkout(BASE + "passthrough = []\n" + INJECT + 'token_env = "PENPOT_USER_TOKEN"\n')
    exp = collect(cfg)

    assert exp.ignored[0][0] == "[[inject]] token_env"
    assert exp.ignored[0][1] == ["penpot = PENPOT_USER_TOKEN"]


def test_a_vscode_workspace_file_is_named_as_ignored(checkout):
    """The generator-era key: `fy code` attaches to the folder since ADR-0026, so a consumer
    still declaring this has a workspace nothing opens and a generator nothing runs — and, worse,
    the extensions that generator collected silently no longer install. Found on a consumer
    whose branch had migrated everything except this; foldyard said nothing."""
    cfg = checkout(BASE + 'passthrough = []\n\n[vscode]\nworkspace_file = "x.code-workspace"\n')
    exp = collect(cfg)

    assert exp.ignored[0][0] == "[vscode] workspace_file"
    assert exp.ignored[0][1] == ["x.code-workspace"]
    assert "`[vscode] workspace_file` is IGNORED" in exp.concerns[0]
    assert "[vscode] extensions" in rendered(cfg)


def test_a_compose_host_line_is_named_as_ignored(checkout):
    """`[machine] compose = "host"` was the default until 0.16.0: the client runs in the VM now,
    whatever the line says. Said, never refused: a config that has it keeps working."""
    cfg = checkout(BASE + 'passthrough = []\n\n[machine]\ncompose = "host"\n')
    exp = collect(cfg)

    [(key, values, fix, origin)] = exp.ignored
    assert key == "[machine] compose" and values == ["'host'"] and origin == exposure.SHARED
    assert "0.16.0" in fix and "always runs in the VM" in fix
    assert exposure.doctor_row(exp)[0] is None  # WARN


@pytest.mark.parametrize("value", ['"vm"', '" VM "'])
def test_a_compose_vm_line_says_what_happens_anyway(checkout, value):
    cfg = checkout(BASE + f"passthrough = []\n\n[machine]\ncompose = {value}\n")
    assert collect(cfg).ignored == []


def test_the_old_registry_login_opt_in_is_named_as_ignored(checkout):
    """`FY_REGISTRY_AUTH_FILE` in compose_env handed a login to the compose client on your
    computer. That client is gone, so the name widens nothing and fetches nothing."""
    cfg = checkout(
        '[project]\nname = "acme"\ncompose_env = ["NPM_TOKEN", "FY_REGISTRY_AUTH_FILE"]\n\n'
        "[proxy]\npassthrough = []\n"
    )
    exp = collect(cfg)

    [(key, values, fix, _origin)] = exp.ignored
    assert key == "FY_REGISTRY_AUTH_FILE in [project] compose_env"
    assert values == ["FY_REGISTRY_AUTH_FILE"]
    assert "run in the VM" in fix and "Private images" in fix
    assert "`FY_REGISTRY_AUTH_FILE in [project] compose_env` is IGNORED" in exp.concerns[0]


def test_a_port_named_like_what_foldyard_reads_is_named_as_ignored(checkout):
    """`[ports] IN_DEVBOX = 1` reads like a port and would have been exported to your recipes,
    putting the next `fy up` on your computer on the in-box path. It is ignored, and said."""
    cfg = checkout(BASE + "passthrough = []\n\n[ports]\nAPP_PORT = 3000\nIN_DEVBOX = 1\n")
    exp = collect(cfg)

    [(key, values, fix, origin)] = exp.ignored
    assert key == "[ports]" and values == ["IN_DEVBOX"] and origin == exposure.SHARED
    assert "never exported" in fix
    assert exposure.doctor_row(exp)[0] is None  # WARN
    assert "[ports] *_PORT numbers" in rendered(cfg)  # the footer vouches only for what's passed


def test_a_port_key_that_isnt_a_ports_name_is_named_as_ignored(checkout):
    cfg = checkout(BASE + "passthrough = []\n\n[ports]\nAPP_PORT = 3000\nPYTHONPATH = 3001\n")
    [(key, values, _fix, _origin)] = collect(cfg).ignored
    assert key == "[ports]" and values == ["PYTHONPATH"]


def test_an_old_key_spelling_is_honoured_but_named_with_its_new_name(checkout):
    """Renamed keys are aliases (config.RENAMED_KEYS), so this is a nudge, not a gap — but it has to
    be SAID, or nobody ever renames them and the alias can never be dropped."""
    cfg = checkout(
        BASE + "passthrough = []\n\n[machine]\nwall = true\n",
        local="[proxy]\ndefault_deny = true\n",
    )
    exp = collect(cfg)

    assert exp.renamed == [
        ("[machine] wall", "[machine] firewall", exposure.SHARED),
        ("[proxy] default_deny", "[proxy] enforce", exposure.LOCAL),
    ]
    assert "`[machine] wall` was renamed to `[machine] firewall`" in exp.concerns
    assert "[machine] wall → [machine] firewall" in rendered(cfg)
    assert exposure.doctor_row(exp)[0] is None


# ── the doctor row ────────────────────────────────────────────────────────────────────


def test_the_row_is_green_and_informative_when_nothing_is_stale(checkout):
    """A legitimate widening belongs in the report, not in a nag that never goes away."""
    cfg = checkout(BASE + 'passthrough = ["@all", "corp.example"]\n' + INJECT)
    ok, name, detail = exposure.doctor_row(collect(cfg, {"penpot": "on"}))

    assert ok is True and name == "config widenings"
    assert "hosts exempt from capture" in detail and "1 injector target live" in detail
    assert "fy config widenings" in detail


def test_the_row_warns_only_for_config_that_reads_as_a_control_and_is_not(checkout):
    cfg = checkout(BASE + 'allow = ["github.com"]\npassthrough = []\n')
    ok, _name, detail = exposure.doctor_row(collect(cfg))

    assert ok is None  # WARN, not fail: the posture is safe, the CONFIG is misleading
    assert "IGNORED" in detail


# ── which config it describes ─────────────────────────────────────────────────────────


def test_the_report_describes_the_adopted_config_not_the_working_tree(checkout):
    cfg = checkout(BASE + 'passthrough = ["@python"]\n')
    configpin.adopt(cfg)
    (cfg.repo_root / "foldyard.toml").write_text(BASE + 'passthrough = ["@all"]\n')

    adopted = configpin.effective(cfg)
    exp = collect(adopted)
    assert exp.bundle_refs == ["@python"]  # not @all — the checkout drifted, the host didn't
    assert exp.drifted is True
    assert "the checkout DIFFERS" in "\n".join(exposure.render(exp))


def test_in_the_box_it_reports_the_checkout_and_says_so(checkout, monkeypatch):
    cfg = checkout(BASE + 'passthrough = ["@python"]\n')
    configpin.adopt(cfg)
    monkeypatch.setattr(config, "in_box", lambda: True)

    body = rendered(config.resolve(worktree="", repo=cfg.repo_root))
    assert "box view: this checkout, not the copy the host adopted" in body


# ── recommended egress ([proxy] recommend — the repo asks, the host answers) ──────────


def test_recommended_hosts_report_their_answer_status(checkout):
    from foldyard import allowlist

    cfg = checkout(
        BASE + 'recommend = [{ host = "pypi.org", why = "box bootstrap" }, '
        '"unpkg.com", "never.example.com"]\n'
    )
    with config.using(cfg):
        allowlist.grant("pypi.org", "permanent")
        allowlist.decline("never.example.com")
    exp = collect(cfg)

    assert exp.recommended == [
        ("pypi.org", "box bootstrap", "granted"),
        ("unpkg.com", "", "pending"),
        ("never.example.com", "", "declined"),
    ]
    body = rendered(cfg)
    assert "recommended egress" in body and "fy allow sync" in body
    assert "box bootstrap" in body  # the why travels into the report


def test_a_pending_recommendation_rides_the_doctor_detail_not_a_warning(checkout):
    cfg = checkout(BASE + 'recommend = ["unpkg.com"]\n')
    ok, _name, detail = exposure.doctor_row(collect(cfg))
    assert ok is True  # an outstanding OFFER is not a misconfiguration
    assert "1 recommended host unanswered" in detail


def test_recommend_is_absent_from_the_report_when_not_declared(checkout):
    assert "recommended egress" not in rendered(checkout(BASE + "enforce = true\n"))


def test_a_build_grant_answers_only_a_build_recommendation(checkout):
    # A build-scoped grant lets only a host-started build through; the box is still refused. So it
    # answers a `when = "build"` recommendation, never a runtime one.
    from foldyard import allowlist

    cfg = checkout(
        BASE + 'recommend = [{ host = "pypi.org", why = "deps" }, '
        '{ host = "cdn.example.com", why = "browsers", when = "build" }]\n'
    )
    with config.using(cfg):
        allowlist.grant("pypi.org", "permanent", build=True)
        allowlist.grant("cdn.example.com", "permanent", build=True)
    status = {host: s for host, _why, s in collect(cfg).recommended}
    assert status == {"pypi.org": "pending", "cdn.example.com": "granted"}


def test_a_path_recommendation_is_answered_by_its_path_or_its_whole_host(checkout):
    from foldyard import allowlist

    cft = "storage.googleapis.com/chrome-for-testing-public/"
    cfg = checkout(
        BASE + f'recommend = [{{ host = "{cft}", why = "browsers", when = "build" }}, '
        '"objects.example.com/pkg/"]\n'
    )
    with config.using(cfg):
        allowlist.grant(cft, "permanent", build=True)
        allowlist.grant("objects.example.com", "session")
    status = {host: s for host, _why, s in collect(cfg).recommended}
    assert status == {cft: "granted", "objects.example.com/pkg/": "granted"}


def test_an_ignored_recommendation_is_named_not_dropped_silently(checkout):
    cfg = checkout(BASE + 'recommend = ["pypi.org", "cdn.example.com/a/../b/", { why = "x" }]\n')
    exp = collect(cfg)
    assert [h for h, _w, _s in exp.recommended] == ["pypi.org"]
    assert exp.recommend_dropped == ["'cdn.example.com/a/../b/'", "{'why': 'x'}"]
    ok, _name, detail = exposure.doctor_row(exp)
    assert ok is None and "`proxy.recommend` ignores 2 entries" in detail
    body = rendered(cfg)
    assert "ignored recommendations" in body and "cdn.example.com/a/../b/" in body


def test_a_recommend_that_is_not_a_list_is_reported_too(checkout):
    exp = collect(checkout(BASE + 'recommend = "pypi.org"\n'))
    assert exp.recommended == [] and exp.recommend_dropped == ["'pypi.org'"]
    assert exposure.doctor_row(exp)[0] is None  # WARN: config that reads as an ask and isn't


# ── what the repo wrote is shown, never obeyed by the terminal ────────────────────────


# A clipboard write (OSC 52), a line erase that can hide the entry before it, and a C1 CSI.
TOML_ESC = r"\u001b]52;c;eA==\u0007\u001b[2K\u009b"


def _controls(text: str) -> bool:
    return any(c in text for c in "\x1b\x07\x9b")


def test_config_text_carrying_escapes_is_shown_as_text_in_the_report(checkout):
    # The report exists to show what the repo asks for: an entry made of escapes could erase the
    # line naming the widening before it. Every value stays what the proxy matches; only the
    # printed copy is escaped.
    cfg = checkout(
        BASE + f'passthrough = ["evil{TOML_ESC}.example", "@nope{TOML_ESC}"]\n'
        f'allow = ["old{TOML_ESC}.example"]\n'
        f'recommend = [{{ host = "pypi.org", why = "deps{TOML_ESC}" }}]\n'
        f'\n[machine]\nbackend = "lima"\nfirewall = true\nfirewall_allow = '
        f'[{{ to = "34.147.131.70", port = 3307, why = "SQL{TOML_ESC}" }}]\n'
        f'\n[claude.settings]\n"key{TOML_ESC}" = 1\n'
    )
    exp = collect(cfg)
    assert exp.literals == ["evil\x1b]52;c;eA==\x07\x1b[2K\x9b.example"]  # the data, as written
    # A why is only ever shown (here, and by `fy verify`'s firewall rows), so it's read as text.
    assert [why for _to, _port, why in exp.openings] == ["SQL\\x1b]52;c;eA==\\x07\\x1b[2K\\x9b"]
    body = rendered(cfg)
    assert not _controls(body)
    for shown in ("evil\\x1b]52", "@nope\\x1b]52", "old\\x1b]52", "deps\\x1b]52", "SQL\\x1b]52"):
        assert shown in body, shown
    assert "key\\x1b]52" in body
    ok, _name, detail = exposure.doctor_row(exp)
    assert ok is None and "@nope\\x1b]52" in detail and not _controls(detail)


# ── a file of the tree's that isn't read ─────────────────────────────────────────────────


def test_a_local_file_that_isnt_read_is_named_not_reported_as_absent(checkout, special):
    # Nothing adopted, so the widenings are the working tree's: an overlay the box made a FIFO
    # read as absent, and the report would describe a config without it as if that were all.
    cfg = checkout(BASE + 'passthrough = ["a.example"]\n')
    special(cfg.repo_root / "foldyard.local.toml", "fifo")
    exp = special.promptly(lambda: collect(cfg))
    assert any("foldyard.local.toml isn't read: not a regular file" in c for c in exp.concerns)
    assert "foldyard.local.toml isn't read: not a regular file" in rendered(cfg)
