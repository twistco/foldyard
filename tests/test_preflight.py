"""preflight.py — the hard-prerequisite gate for `fy up` / `fy box up`.

Pure-ish: it reads config + host PATH + posture and returns a list of blocking problems. Tests drive
it by monkeypatching those inputs, so no real machine/proxy is touched.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from foldyard import configpin, preflight


@pytest.fixture(autouse=True)
def adoption_settled(monkeypatch):
    """``check_or_abort`` runs the config-adoption gate first; these tests are about the
    prerequisite checks after it, so the gate answers "clean". Its own behaviour, and that it runs
    first, are tested in test_config_pin.py / test_ambient_adopted.py."""
    monkeypatch.setattr(configpin, "gate", lambda _verb: "clean")


class _FakeBackend:
    name = "lima"
    cli = "limactl"
    install_hint = "brew install lima"

    def __init__(self, available: bool):
        self._available = available

    def available(self) -> bool:
        return self._available


def _wire(
    monkeypatch,
    *,
    backend_available=True,
    retired="",
    proxy_enabled=False,
    claude_keyless="",
    codex_keyless="",
    copilot_keyless="",
    github="off",
    mitmdump: str | None = "/venv/bin/mitmdump",
    tables=None,
    in_box=False,
    wall=False,
    host_wall=False,
    engine_on_path=True,
    github_table: dict | None = None,
):
    """Set every input preflight reads to a known value. `tables` maps a table name to its dict
    (for the raw `keyless` typo check); defaults to empty tables. `engine_on_path` is the
    engine-CLI check's `which` — pinned, because the suite runs on a scrubbed PATH (conftest's
    ``hermetic_path``) and these tests used to pass only where podman happened to be installed."""
    tables = tables or {}
    monkeypatch.setattr(
        preflight, "which", lambda name: f"/shim/{name}" if engine_on_path else None
    )
    monkeypatch.setattr(preflight.config, "retired_backend", lambda: retired)
    monkeypatch.setattr(preflight.config, "machine_wall", lambda: wall)
    # Pinned, not inherited: `MACHINE_HOST_FIREWALL` in the ambient env (or the repo's own toml)
    # would otherwise bolt the host-wall checks onto every test here.
    monkeypatch.setattr(preflight.config, "machine_host_wall", lambda: host_wall)
    monkeypatch.setattr(
        preflight.machine_backend, "LimaBackend", lambda: _FakeBackend(backend_available)
    )
    monkeypatch.setattr(preflight.config, "proxy_enabled", lambda: proxy_enabled)
    monkeypatch.setattr(preflight.config, "claude_keyless", lambda: claude_keyless)
    monkeypatch.setattr(preflight.config, "codex_keyless", lambda: codex_keyless)
    monkeypatch.setattr(preflight.config, "copilot_keyless", lambda: copilot_keyless)
    # Undeclared unless a test says so: the ambient (repo) config declares all three agents.
    monkeypatch.setattr(preflight.config, "claude_enabled", lambda: False)
    monkeypatch.setattr(preflight.config, "codex_enabled", lambda: False)
    monkeypatch.setattr(preflight.config, "copilot_enabled", lambda: False)
    monkeypatch.setattr(preflight.config, "_table", lambda name: tables.get(name, {}))
    monkeypatch.setattr(preflight.config, "in_box", lambda: in_box)
    monkeypatch.setattr(preflight.devmode, "read", lambda: {"mode": {"github": github}})
    monkeypatch.setattr(preflight.config, "retired_github_table", lambda: github_table)
    # Default the nested-project check to a marker-less root so it short-circuits — the AMBIENT
    # root is itself nested (foldyard/foldyard.toml inside the monorepo checkout). The nested
    # tests below patch repo_root to their own tmp sandboxes.
    monkeypatch.setattr(preflight.config, "repo_root", lambda: Path("/fy-no-such-dir"))
    # Default to the main checkout (offset 0, check skipped); the offset tests override these.
    monkeypatch.setattr(preflight.config, "active_worktree", lambda: "")
    monkeypatch.setattr(preflight.config, "worktree_offset", lambda name: 0)
    # mitmdump_path is imported lazily from the proxy plugin inside issues(); patch the source.
    from foldyard.plugins import proxy

    monkeypatch.setattr(proxy, "mitmdump_path", lambda: mitmdump)


def test_all_present_no_proxy_needed_is_clean(monkeypatch):
    _wire(monkeypatch)
    assert preflight.issues() == []


def test_missing_limactl_blocks(monkeypatch):
    # Letting it through leaves DOCKER_HOST/CONTAINER_HOST unset and drops the whole stack onto
    # the host's own podman socket: no VM boundary, and nobody chose that (ADR-0027).
    _wire(monkeypatch, backend_available=False)
    problems = preflight.issues()
    assert any("limactl" in p and "brew install lima" in p for p in problems)


@pytest.mark.parametrize("retired", ["podman", "native"])
def test_a_retired_backend_blocks(monkeypatch, retired):
    _wire(monkeypatch, retired=retired)
    problems = preflight.issues()
    assert any(f'backend = "{retired}"' in p and "fy config adopt" in p for p in problems)


def test_proxy_required_but_mitmproxy_missing_blocks(monkeypatch):
    # A [proxy] table (or keyless) means the box routes through the proxy — mitmproxy must exist.
    _wire(monkeypatch, proxy_enabled=True, mitmdump=None)
    assert any("mitmproxy" in p and "Reinstall foldyard" in p for p in preflight.issues())


def test_mitmproxy_not_checked_when_no_proxy_needed(monkeypatch):
    # No injector/keyless/[proxy] ⇒ clean box, direct egress ⇒ mitmproxy is irrelevant.
    _wire(monkeypatch, mitmdump=None)
    assert preflight.issues() == []


def test_copilot_keyless_alone_requires_the_proxy(monkeypatch):
    # The third keyless agent routes too: without mitmproxy its dummy token reaches no injector.
    _wire(monkeypatch, copilot_keyless="api-key", mitmdump=None)
    assert any("mitmproxy" in p and "Reinstall foldyard" in p for p in preflight.issues())
    _wire(monkeypatch, copilot_keyless="", mitmdump=None)  # bare [copilot] needs none
    assert preflight.issues() == []


def test_lima_with_keyless_is_clean(monkeypatch):
    # Keyless on lima is ROUTED now (config.host_alias emits the Lima host gateway, so the box
    # reaches the Mac proxy) — the old hard-block must be gone.
    _wire(monkeypatch, claude_keyless="oauth")
    assert preflight.issues() == []


def test_lima_without_proxy_is_fine(monkeypatch):
    # Plain lima box (no injector) routes egress DIRECT — no proxy, so no routing problem.
    _wire(monkeypatch)
    assert preflight.issues() == []


def test_monitor_on_lima_is_clean(monkeypatch):
    _wire(monkeypatch, proxy_enabled=True)
    monkeypatch.setattr(preflight.config, "machine_monitor", lambda: "observe")
    assert not any("monitor" in p for p in preflight.issues())


def test_wall_without_proxy_routing_blocks(monkeypatch):
    # wall=true + nothing routing through the proxy = an airgapped box (default-deny, no way out).
    _wire(monkeypatch, wall=True)
    problems = preflight.issues()
    assert any("[machine] firewall" in p and "NO way out" in p for p in problems)


def test_wall_with_lima_and_keyless_is_clean(monkeypatch):
    # The intended locked-down posture: lima + wall + keyless (proxy routed + enforced in-VM).
    _wire(monkeypatch, claude_keyless="oauth", wall=True)
    assert preflight.issues() == []


def test_unrecognised_keyless_value_blocks(monkeypatch):
    # `keyless = "oath"` normalises to "" (silently off) — flag it loudly.
    _wire(monkeypatch, claude_keyless="", tables={"claude": {"keyless": "oath"}})
    assert any("[claude].keyless" in p and "oath" in p for p in preflight.issues())


def test_recognised_keyless_value_does_not_block(monkeypatch):
    # A valid value that normalises fine raises no typo complaint.
    _wire(monkeypatch, claude_keyless="oauth", tables={"claude": {"keyless": "oauth"}})
    assert not any("isn't recognised" in p for p in preflight.issues())


def test_unrecognised_copilot_keyless_value_blocks(monkeypatch):
    # A typo normalises to "" (silently off) — say so, and name both supported rungs.
    _wire(monkeypatch, copilot_keyless="", tables={"copilot": {"keyless": "oath"}})
    problems = preflight.issues()
    assert any(
        "[copilot].keyless" in p and "oath" in p and "api-key | oauth | true" in p for p in problems
    )
    _wire(monkeypatch, copilot_keyless="oauth", tables={"copilot": {"keyless": "oauth"}})
    assert not any("isn't recognised" in p for p in preflight.issues())


def test_invalid_copilot_oauth_user_blocks(monkeypatch):
    _wire(monkeypatch, copilot_keyless="oauth", tables={"copilot": {"oauth_user": "-evil"}})
    problems = preflight.issues()
    assert any("[copilot].oauth_user" in p and "GitHub login" in p for p in problems)
    _wire(
        monkeypatch, copilot_keyless="oauth", tables={"copilot": {"oauth_user": "my-github-login"}}
    )
    assert not any("[copilot].oauth_user" in p for p in preflight.issues())


def test_copilot_oauth_user_outside_the_oauth_rung_blocks(monkeypatch):
    # The selector would be silently ignored on the PAT rung — say so instead.
    _wire(
        monkeypatch,
        copilot_keyless="api-key",
        tables={"copilot": {"oauth_user": "my-github-login"}},
    )
    problems = preflight.issues()
    assert any("[copilot].oauth_user" in p and 'keyless = "oauth"' in p for p in problems)


def test_nested_project_inside_another_git_repo_blocks(monkeypatch, tmp_path):
    # A foldyard.toml INSIDE a bigger repo (running an example in-place from the foldyard
    # checkout) would bind the ENCLOSING repo as the checkout — abort with the copy-out recipe.
    outer = tmp_path / "outer"
    inner = outer / "sub"
    inner.mkdir(parents=True)
    (inner / "foldyard.toml").write_text('[project]\nname = "sub"\n')
    (outer / ".git").mkdir()
    _wire(monkeypatch)
    monkeypatch.setattr(preflight.config, "repo_root", lambda: inner)
    problems = preflight.issues()
    assert any("INSIDE another git repo" in p and "cp -r" in p for p in problems)


def test_project_at_its_own_git_root_is_clean(monkeypatch, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "foldyard.toml").write_text('[project]\nname = "proj"\n')
    (root / ".git").mkdir()
    _wire(monkeypatch)
    monkeypatch.setattr(preflight.config, "repo_root", lambda: root)
    assert preflight.issues() == []


def test_project_as_a_linked_worktree_is_clean(monkeypatch, tmp_path):
    # A linked git worktree has a .git FILE, not a dir — still the project's own checkout.
    root = tmp_path / "wt"
    root.mkdir()
    (root / "foldyard.toml").write_text('[project]\nname = "proj"\n')
    (root / ".git").write_text("gitdir: /somewhere/.git/worktrees/wt\n")
    (tmp_path / ".git").mkdir()  # an enclosing repo above — must NOT trip the check
    _wire(monkeypatch)
    monkeypatch.setattr(preflight.config, "repo_root", lambda: root)
    assert preflight.issues() == []


def test_project_outside_any_git_repo_passes_preflight(monkeypatch, tmp_path):
    # Not-a-repo is stack.main_repo's own (later, louder) failure — the nested trap stays quiet.
    root = tmp_path / "proj"
    root.mkdir()
    (root / "foldyard.toml").write_text('[project]\nname = "proj"\n')
    _wire(monkeypatch)
    monkeypatch.setattr(preflight.config, "repo_root", lambda: root)
    assert preflight.issues() == []


def test_proxy_required_includes_generic_inject_axes(monkeypatch):
    # An [[inject]]-only project (no [proxy], no keyless, no github) still routes through the
    # proxy — its derive_env sets FY_PROXY off any non-empty proxy_rules. Preflight must mirror
    # that, or it skips the mitmproxy-missing check (cryptic PyPI-refuse at bootstrap).
    _wire(monkeypatch, mitmdump=None)
    from foldyard import plugins

    class _Reg:
        def proxy_rules(self, mode):
            return [object()]  # one active injection rule

    monkeypatch.setattr(plugins, "registry", lambda: _Reg())
    assert any("mitmproxy" in p and "Reinstall foldyard" in p for p in preflight.issues())


def test_mitmproxy_missing_names_a_command_a_consumer_has(monkeypatch):
    # `just foldyard install` is foldyard's own dev recipe in its origin monorepo's spelling —
    # a consumer's justfile has no such recipe ("justfile does not contain recipe `foldyard`",
    # 2026-09-18). The hint is the uv reinstall itself, shaped to this install
    # (proxy.host_install_hint).
    _wire(monkeypatch, proxy_enabled=True, mitmdump=None)
    from foldyard.plugins import proxy

    monkeypatch.setattr(proxy, "_foldyard_src", lambda: None)
    (issue,) = [p for p in preflight.issues() if "mitmproxy" in p]
    assert "uv tool install --force foldyard" in issue
    assert "just" not in issue


def test_inject_only_with_wall_is_not_wrongly_aborted(monkeypatch):
    # The mirror's other half: inject-only + wall must NOT trip 'nothing routes through the
    # proxy' (the old hand-rolled _proxy_required missed [[inject]] and aborted a valid config).
    _wire(monkeypatch, wall=True)
    from foldyard import plugins

    class _Reg:
        def proxy_rules(self, mode):
            return [object()]

    monkeypatch.setattr(plugins, "registry", lambda: _Reg())
    assert not any("NO way out" in p for p in preflight.issues())


def test_worktree_offset_over_89_blocks(monkeypatch):
    _wire(monkeypatch)
    monkeypatch.setattr(preflight.config, "active_worktree", lambda: "feat")
    monkeypatch.setattr(preflight.config, "worktree_offset", lambda name: 95)
    assert any("outside the required 0..89" in p for p in preflight.issues())


def test_worktree_offset_in_range_is_clean(monkeypatch):
    _wire(monkeypatch)
    monkeypatch.setattr(preflight.config, "active_worktree", lambda: "feat")
    monkeypatch.setattr(preflight.config, "worktree_offset", lambda name: 42)
    assert not any("0..89" in p for p in preflight.issues())


def test_check_or_abort_is_a_noop_in_the_box(monkeypatch):
    # In the box these host concerns don't apply — never abort, even with a "problem" configured.
    _wire(monkeypatch, backend_available=False, in_box=True)
    preflight.check_or_abort("fy up")  # must not raise


def test_check_or_abort_raises_on_a_problem(monkeypatch, capsys):
    _wire(monkeypatch, backend_available=False)
    with pytest.raises(SystemExit):
        preflight.check_or_abort("fy up")
    assert "prerequisites not met" in capsys.readouterr().err


@pytest.mark.parametrize("verb", ["fy up", "fy box up"])
def test_missing_limactl_aborts_both_launch_verbs(monkeypatch, capsys, verb):
    # The regression: BOTH launch verbs gate here before machine/engine resolution, so neither can
    # proceed to an unset DOCKER_HOST/CONTAINER_HOST and the host's podman socket. (`fy up` wires
    # this in stack.up, `fy box up` in box.main — each pinned by its own module's test.)
    _wire(monkeypatch, backend_available=False)
    with pytest.raises(SystemExit):
        preflight.check_or_abort(verb)
    err = capsys.readouterr().err
    assert verb in err and "limactl" in err


# ── [machine] host_firewall — the host-side cgroup wall (Linux; nft + cgroup v2) ──────────────


def test_host_wall_without_the_guest_wall_blocks(monkeypatch):
    # The host wall is the tier ABOVE the guest wall (it opens the same band the guest wall
    # expects and nothing else); alone it is a wall with no in-VM counterpart to back-stop.
    _wire(monkeypatch, proxy_enabled=True, wall=False, host_wall=True)
    monkeypatch.setattr(preflight.hostwall, "available", lambda: True)
    assert any(
        "[machine] host_firewall" in p and "firewall = true" in p for p in preflight.issues()
    )


def test_host_wall_on_a_host_that_cannot_enforce_it_blocks(monkeypatch):
    # Asked for and undeliverable is a hard stop, never a silent downgrade (macOS, or a Linux
    # host without nftables / cgroup v2).
    _wire(monkeypatch, proxy_enabled=True, wall=True, host_wall=True)
    monkeypatch.setattr(preflight.hostwall, "available", lambda: False)
    assert any("[machine] host_firewall" in p and "nft" in p for p in preflight.issues())


def test_host_wall_on_a_kernel_without_nft_socket_blocks(monkeypatch):
    # nft + cgroup v2 present, but the kernel was built without nftables' `socket` expression
    # (the stock WSL2 kernel): the `socket cgroupv2` match can never load, so refuse HERE —
    # before `fy up` re-provisions the VM walled and the load fails closed on the far side.
    _wire(monkeypatch, proxy_enabled=True, wall=True, host_wall=True)
    monkeypatch.setattr(preflight.hostwall, "available", lambda: True)
    monkeypatch.setattr(preflight.hostwall, "nft_socket_in_kernel", lambda: False)
    hits = [p for p in preflight.issues() if "[machine] host_firewall" in p]
    assert hits and "CONFIG_NFT_SOCKET" in hits[0] and "VM firewall" in hits[0]


def test_host_wall_with_an_unknown_kernel_config_is_not_refused(monkeypatch):
    # No readable kernel config (None): not a reason to refuse — the load-time error, explained,
    # covers that host; refusing on ignorance would block every Linux host without /proc/config.gz.
    _wire(monkeypatch, proxy_enabled=True, wall=True, host_wall=True)
    monkeypatch.setattr(preflight.hostwall, "available", lambda: True)
    monkeypatch.setattr(preflight.hostwall, "nft_socket_in_kernel", lambda: None)
    assert not any("host_wall" in p for p in preflight.issues())


def test_host_wall_with_wall_lima_proxy_and_nft_is_clean(monkeypatch):
    _wire(monkeypatch, proxy_enabled=True, wall=True, host_wall=True)
    monkeypatch.setattr(preflight.hostwall, "available", lambda: True)
    monkeypatch.setattr(preflight.hostwall, "nft_socket_in_kernel", lambda: True)
    assert not any("host_wall" in p for p in preflight.issues())


# ── [plugins.github] was removed (ADR-0031): a clean break, refused with its replacement ─────


def test_a_retired_github_table_refuses_the_launch_and_prints_its_replacement(monkeypatch):
    # The table no longer does anything — nothing loads it — so letting `fy up` through would
    # leave a consumer's GitHub access silently gone. The refusal carries the rows to paste,
    # computed from the table it found, and the two things that moved with it.
    table = {"app_id": "4008762", "installation_id": "139125083", "repo": "Tangible"}
    _wire(monkeypatch, github_table=table)
    (problem,) = preflight.issues()
    assert "[plugins.github]" in problem and "ADR-0031" in problem
    assert 'kind = "github-app"' in problem and 'app_id = "4008762"' in problem
    assert 'repositories = ["Tangible"]' in problem and 'kind = "gh-cli"' in problem
    assert "GH_PEM_B64" in problem and "FY_INJECT_GITHUB" in problem  # the key's new name
    assert "permissions" in problem  # …and why there's no map to carry over
    assert "fy mode github=on" in problem


def test_no_github_table_no_refusal(monkeypatch):
    _wire(monkeypatch, github_table=None)
    assert preflight.issues() == []


# ── an agent table without keyless: no in-box login (ADR-0008, amended 2026-11-18) ───────────


@pytest.mark.parametrize("table", ["claude", "codex", "copilot"])
def test_an_agent_table_without_keyless_is_refused(monkeypatch, table):
    _wire(monkeypatch)
    monkeypatch.setattr(preflight.config, f"{table}_enabled", lambda: True)
    [block] = preflight.agent_issues()
    assert f"[{table}] has no `keyless`" in block and "foldyard.local.toml" in block


def test_the_refusal_in_a_worktree_names_it(monkeypatch, tmp_path):
    _wire(monkeypatch)
    monkeypatch.setattr(preflight.config, "claude_enabled", lambda: True)
    monkeypatch.setattr(preflight.config, "active_worktree", lambda: "feat")
    monkeypatch.setattr(preflight.config, "repo_root", lambda: tmp_path)  # no local toml there
    [block] = preflight.agent_issues()
    assert "fy worktree init feat" in block


def test_the_refusal_in_a_worktree_with_its_own_local_toml_never_offers_init(monkeypatch, tmp_path):
    _wire(monkeypatch)
    monkeypatch.setattr(preflight.config, "claude_enabled", lambda: True)
    monkeypatch.setattr(preflight.config, "active_worktree", lambda: "feat")
    monkeypatch.setattr(preflight.config, "repo_root", lambda: tmp_path)
    (tmp_path / "foldyard.local.toml").write_text("# mine, no keyless\n")
    [block] = preflight.agent_issues()
    assert "fy worktree init" not in block


@pytest.mark.parametrize(
    ("table", "kind"), [("claude", "oauth"), ("codex", "chatgpt"), ("copilot", "api-key")]
)
def test_an_agent_table_with_keyless_or_absent_is_fine(monkeypatch, table, kind):
    _wire(monkeypatch, **{f"{table}_keyless": kind})
    monkeypatch.setattr(preflight.config, f"{table}_enabled", lambda: True)
    assert preflight.agent_issues() == []
    monkeypatch.setattr(preflight.config, f"{table}_keyless", lambda: "")
    monkeypatch.setattr(preflight.config, f"{table}_enabled", lambda: False)  # undeclared/disabled
    assert preflight.agent_issues() == []


@pytest.mark.parametrize("raw", [1, 0, ""])
def test_a_keyless_value_that_normalises_to_nothing_is_refused(monkeypatch, raw):
    # `keyless = 1` used to slip past both checks: `1 == True` passed the typo check, and it
    # normalises to "" (off). Whatever the raw value, an empty normalised one is a box someone
    # would log into. (String typos also stop earlier, in `issues()`, which runs first.)
    _wire(monkeypatch, tables={"claude": {"keyless": raw}})
    monkeypatch.setattr(preflight.config, "claude_enabled", lambda: True)
    assert len(preflight.agent_issues()) == 1


@pytest.mark.parametrize("raw", [1, 0, 2.0])
def test_a_number_for_keyless_is_an_unrecognised_value(monkeypatch, raw):
    _wire(monkeypatch, tables={"claude": {"keyless": raw}})
    assert any("[claude].keyless" in p and "isn't recognised" in p for p in preflight.issues())
