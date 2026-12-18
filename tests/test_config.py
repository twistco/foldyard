"""config.py — repo/project/path resolution. Env vars always win, then foldyard.toml,
then defaults (docs/configuration.md). All lookups go through tmp dirs + the fresh_config fixture so
nothing reads the real repo or ~/.foldyard."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from foldyard import config


def test_repo_root_from_env(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.repo_root() == tmp_path.resolve()


def test_repo_root_walks_up_to_marker(fresh_config, tmp_path, monkeypatch):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n')
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    fresh_config(FOLDYARD_REPO=None)
    monkeypatch.chdir(sub)
    config.clear_caches()
    assert config.repo_root() == tmp_path.resolve()


def test_project_from_env_beats_toml(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "fromtoml"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_PROJECT="fromenv")
    assert config.project() == "fromenv"


def test_project_from_toml(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "myproj"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_PROJECT=None)
    assert config.project() == "myproj"


_UNSAFE_NAMES = ["../x", "/etc/x", "a/b", "..", ".", ".hidden", "-rf", "a\\b", "x y"]


@pytest.mark.parametrize("name", _UNSAFE_NAMES)
def test_project_name_that_could_escape_the_state_dir_is_refused(fresh_config, tmp_path, name):
    # `[project].name` is box-writable and becomes `~/.foldyard/<name>/` — where host.env (pasted
    # credentials), the supervisor lock and the allow-store are written. A separator, a dot-name
    # or an absolute path would move all of that to a box-chosen host path.
    (tmp_path / "foldyard.toml").write_text(f"[project]\nname = {name!r}\n".replace("'", '"'))
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_PROJECT=None, FOLDYARD_STATE_DIR=None)
    with pytest.raises(SystemExit, match=r"\[project\]\.name"):
        config.state_dir()


@pytest.mark.parametrize("name", _UNSAFE_NAMES)
def test_machine_name_that_could_escape_its_paths_is_refused(fresh_config, tmp_path, name):
    # `[machine].name` names the VM's own host paths (Lima's instance dir, the hostwall slice and
    # unit) and is passed as a CLI argument — a leading `-` would be read as a flag.
    (tmp_path / "foldyard.toml").write_text(
        f'[project]\nname = "p"\n[machine]\nname = {name!r}\n'.replace("'", '"')
    )
    fresh_config(FOLDYARD_REPO=tmp_path, PODMAN_MACHINE=None)
    with pytest.raises(SystemExit, match=r"\[machine\]\.name"):
        config.machine_name()


def test_project_name_from_env_is_held_to_the_same_rule(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_PROJECT="../escape")
    with pytest.raises(SystemExit, match="FOLDYARD_PROJECT"):
        config.project()


@pytest.mark.parametrize("name", ["tangible", "fyex", "My.Proj_2", "a-b"])
def test_ordinary_names_are_unchanged(fresh_config, tmp_path, name):
    (tmp_path / "foldyard.toml").write_text(
        f'[project]\nname = "{name}"\n[machine]\nname = "{name}-vm"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_PROJECT=None, PODMAN_MACHINE=None)
    fresh_config(FOLDYARD_STATE_DIR=None)
    assert config.project() == name
    assert config.machine_name() == f"{name}-vm"
    assert config.state_dir() == Path.home() / ".foldyard" / name


def test_repo_dir_name_fallback_is_checked_too(fresh_config, tmp_path):
    # No `[project].name`: the checkout's own directory name is the project. It's one path
    # component by construction, but a space still can't name a VM or a compose project.
    repo = tmp_path / "has space"
    repo.mkdir()
    (repo / "foldyard.toml").write_text("[project]\n")
    fresh_config(FOLDYARD_REPO=repo, FOLDYARD_PROJECT=None)
    with pytest.raises(SystemExit, match="directory name"):
        config.project()


def test_external_network_defaults_off_and_reads_toml(fresh_config, tmp_path):
    # Off unless the consumer opts in — projects whose compose stack owns its own network
    # (the example consumer, any third-party repo) must see no behaviour change.
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.external_network() is False
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\nexternal_network = true\n')
    config.clear_caches()
    assert config.external_network() is True


def test_local_toml_deep_merges_over_base(fresh_config, tmp_path):
    # foldyard.local.toml (gitignored, per-dev) deep-merges OVER foldyard.toml: nested tables merge
    # key-by-key (a local [claude].keyless lands beside the committed [claude].system_prompt), and a
    # whole new table ([codex]) is added — without touching the shared file.
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n[claude]\nsystem_prompt = "shared"\n'
    )
    (tmp_path / "foldyard.local.toml").write_text(
        '[claude]\nkeyless = "oauth"\n[codex]\nkeyless = "chatgpt"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.claude_keyless() == "oauth"  # added by local
    assert config._table("claude")["system_prompt"] == "shared"  # base key preserved (deep merge)
    assert config.codex_keyless() == "chatgpt"  # whole table contributed by local


def test_codex_takes_a_system_prompt_like_claude(fresh_config, tmp_path):
    # Same key, same job, different delivery (`-c developer_instructions=…`, box._codex_argv).
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n[codex]\nsystem_prompt = "be grounded"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.codex_system_prompt() == "be grounded"
    assert config.claude_system_prompt() == ""  # no [claude] table — the two are independent


def test_agent_cli_config_tables_deep_merge_per_key(fresh_config, tmp_path):
    # `[claude.settings]` / `[codex.config]` are what the shared file says about the project's
    # agent sessions; the local file overrides ONE knob (a personal model) without redeclaring the
    # table — the whole reason these are tables rather than a pre-rendered args list.
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n'
        '[claude.settings]\nmodel = "claude-sonnet-4-5"\nspinnerTipsEnabled = false\n'
        '[codex.config]\nmodel_reasoning_summary = "auto"\n'
        "[codex.config.tui]\nraw_output_mode = false\n"
    )
    (tmp_path / "foldyard.local.toml").write_text(
        '[claude.settings]\nmodel = "claude-opus-4-8"\n[codex.config]\nhide_agent_reasoning = false\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.claude_settings() == {
        "model": "claude-opus-4-8",  # local wins
        "spinnerTipsEnabled": False,  # …beside the shared key, not instead of it
    }
    assert config.codex_config() == {
        "model_reasoning_summary": "auto",
        "tui": {"raw_output_mode": False},  # nested tables survive; box._codex_overrides flattens
        "hide_agent_reasoning": False,
    }


def test_agent_cli_config_defaults_empty_and_ignores_a_non_table(fresh_config, tmp_path):
    # No table ⇒ no flag at all (box._claude_argv / _codex_argv), and a scalar written where a
    # table belongs contributes nothing rather than crashing the launcher.
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n[claude]\nsettings = "oops"\n[codex]\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.claude_settings() == {}
    assert config.codex_config() == {}


def test_local_toml_can_disable_a_shared_block(fresh_config, tmp_path):
    # The deep merge can only ADD, and [codex] is PRESENCE-gated — so without `disabled` a colleague
    # who doesn't have a Codex subscription still gets the CLI installed, the credential prompt and
    # the codex mode row from a table the team committed. `disabled = true` removes it outright,
    # while the tables around it are untouched.
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n[claude]\nsystem_prompt = "shared"\n[codex]\nkeyless = "chatgpt"\n'
    )
    (tmp_path / "foldyard.local.toml").write_text("[codex]\ndisabled = true\n")
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.codex_enabled() is False
    assert config.codex_keyless() == ""
    assert config.claude_enabled() is True  # only the named block goes


def test_disable_works_at_depth_and_the_marker_never_survives(fresh_config, tmp_path):
    # Nested tables ([plugins.<name>], the other presence-gated tier) disable the same way, and the
    # marker itself is stripped from blocks that STAY — nothing downstream should ever meet it.
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n'
        '[plugins.auth0-sim]\nharness = "x"\n'
        '[plugins.gcp-metadata]\nproject = "proj"\n'
    )
    (tmp_path / "foldyard.local.toml").write_text(
        "[plugins.auth0-sim]\ndisabled = true\n[plugins.gcp-metadata]\ndisabled = false\n"
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.auth0_sim_declared() is False
    assert config.gcp_metadata_declared() is True  # explicitly kept
    assert "disabled" not in config._toml()["plugins"]["gcp-metadata"]


def test_local_disabled_false_re_enables_a_block_the_shared_file_switched_off(
    fresh_config, tmp_path
):
    # Pruning happens AFTER the merge, which is what makes the override direction work both ways:
    # a project can park a block as disabled and a developer can opt INTO it.
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\n[codex]\ndisabled = true\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.codex_enabled() is False
    (tmp_path / "foldyard.local.toml").write_text("[codex]\ndisabled = false\n")
    config.clear_caches()
    assert config.codex_enabled() is True


def test_disabled_entries_drop_out_of_an_array_of_tables(fresh_config, tmp_path):
    # Same marker one tier down: an [[inject]] row can be parked without deleting it. (The array
    # itself is still replaced wholesale by a local one — the merge rule, unchanged.)
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n'
        '[[inject]]\nswitch = "keep"\nhost = "a.example.com"\n'
        '[[inject]]\nswitch = "parked"\nhost = "b.example.com"\ndisabled = true\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert [spec["switch"] for spec in config.inject_specs()] == ["keep"]


# ── renamed keys: the old spelling still works, and is reported ──────────────────────────────────


def test_renamed_keys_are_honoured_under_their_old_names(fresh_config, tmp_path):
    # An ignored `wall = true` would switch the VM firewall off without a word, and the host's
    # adopted snapshot keeps the spelling it was adopted with across an upgrade — so old names
    # are aliases, never dropped.
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n'
        '[machine]\nbackend = "lima"\nwall = true\nhost_wall = true\n'
        '[proxy]\ndefault_deny = "learn"\n'
        '[[inject]]\naxis = "tracker"\nhost = "a.example.com"\n'
        '[[require]]\naxis = "tracker"\nwhen = "on"\nneeds = "github"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_FIREWALL=None, MACHINE_HOST_FIREWALL=None)
    assert config.machine_wall() is True
    assert config.machine_host_wall() is True
    assert config.proxy_default_deny_seed() == "learn"
    assert [s["switch"] for s in config.inject_specs()] == ["tracker"]
    assert [r["switch"] for r in config.requires_declared()] == ["tracker"]
    assert "axis" not in config.inject_specs()[0]


def test_an_undeclared_passthrough_tunnels_only_what_cannot_be_decrypted(fresh_config, tmp_path):
    # Build steps, the guest's pulls and every container now trust the proxy CA, and decrypting a
    # toolchain install measured within noise of tunnelling it (2026-10-06). So the default keeps
    # only what still breaks under decryption: Java's own trust store, and GnuTLS `apt` mirrors.
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\n[proxy]\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.proxy_passthrough() == ["@jvm", "@linux"]
    config.proxy_passthrough().append("@all")  # a caller's copy, never the default itself
    assert config.proxy_passthrough() == ["@jvm", "@linux"]


def test_an_explicit_passthrough_is_kept_as_written(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[proxy]\npassthrough = ["@all"]\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.proxy_passthrough() == ["@all"]


def test_a_local_old_spelling_overrides_a_shared_new_one(fresh_config, tmp_path):
    # Renames apply per FILE, before the merge — so the override order is unchanged by spelling.
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\n[machine]\nfirewall = true\n')
    (tmp_path / "foldyard.local.toml").write_text("[machine]\nwall = false\n")
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_FIREWALL=None)
    assert config.machine_wall() is False


def test_the_new_spelling_wins_within_one_file():
    doc = config.merge_config({"machine": {"wall": False, "firewall": True}}, {})
    assert doc["machine"] == {"firewall": True}


def test_renamed_keys_names_each_old_spelling_and_its_file():
    shared = {"machine": {"wall": True}, "inject": [{"axis": "a"}, {"switch": "b"}]}
    local = {"proxy": {"default_deny": True}}
    assert config.renamed_keys(shared, local) == [
        ("[machine] wall", "[machine] firewall", False),
        ("[[inject]] axis", "[[inject]] switch", False),
        ("[proxy] default_deny", "[proxy] enforce", True),
    ]
    assert config.renamed_keys({"machine": {"firewall": True}}, {}) == []


def test_the_old_firewall_env_names_still_work(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_FIREWALL=None, MACHINE_WALL="on")
    assert config.machine_wall() is True
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_FIREWALL="0", MACHINE_WALL="on")
    assert config.machine_wall() is False  # the new name wins


def test_disabled_blocks_are_reportable_with_the_file_that_switched_them_off(tmp_path):
    # Subtraction leaves no trace in the resolved config, so the surfaces that explain a checkout
    # (`fy config widenings`) read it from the raw files — including WHICH file, since "nobody has
    # codex" and "I don't have codex" are different answers.
    shared = {"codex": {"keyless": "chatgpt"}, "plugins": {"github": {"app_id": "1"}}}
    local = {"codex": {"disabled": True}}
    assert config.disabled_blocks(shared, local) == [("codex", True)]
    assert config.disabled_blocks({"plugins": {"github": {"disabled": True}}}, {}) == [
        ("plugins.github", False)
    ]


def test_local_toml_absent_is_a_noop(fresh_config, tmp_path):
    # No local file → behaviour is exactly the base foldyard.toml (and no codex prompt/warning).
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n[claude]\nsystem_prompt = "x"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.claude_keyless() == "" and config.codex_keyless() == ""


def test_project_falls_back_to_dir_name_lowercased(fresh_config, tmp_path):
    repo = tmp_path / "CoolRepo"
    repo.mkdir()
    fresh_config(FOLDYARD_REPO=repo, FOLDYARD_PROJECT=None)
    assert config.project() == "coolrepo"


# tomllib recurses once per nesting level (about 2 frames each), so this raises RecursionError,
# not TOMLDecodeError: about 500 levels is its limit from a fresh stack
_TOO_DEEP = "x = " + "[" * 5000 + "]" * 5000 + "\n"


@pytest.mark.parametrize("text", ["[project\n", _TOO_DEEP], ids=["broken", "too-deep"])
def test_a_tree_config_that_doesnt_parse_reads_as_empty(fresh_config, tmp_path, text):
    # The box writes the tree's config: however it fails to parse, it contributes nothing, never
    # a traceback from every verb that reads it.
    repo = tmp_path / "CoolRepo"
    repo.mkdir()
    (repo / "foldyard.toml").write_text(text)
    fresh_config(FOLDYARD_REPO=repo, FOLDYARD_PROJECT=None)
    assert config.project() == "coolrepo"


def test_too_deep_toml_is_refused_as_a_decode_error():
    # One shape of failure for every reader that already handles TOMLDecodeError.
    with pytest.raises(tomllib.TOMLDecodeError, match="nested too deep to read"):
        config.loads_toml(_TOO_DEEP)
    assert config.loads_toml("a = [[1]]\n") == {"a": [[1]]}


def _from_depth(frames: int, fn):
    """``fn()`` called ``frames`` Python frames deeper than here."""
    return fn() if frames == 0 else _from_depth(frames - 1, fn)


def _verdict(text: str) -> str:
    try:
        config.loads_toml(text)
    except tomllib.TOMLDecodeError as e:
        return str(e)
    return "read"


@pytest.mark.parametrize("levels", range(100, 640, 20))
def test_how_deep_a_file_may_nest_is_a_property_of_its_bytes(levels):
    # tomllib's limit is the caller's stack plus the file's nesting: called directly, ~470 levels
    # read from a shallow caller and not from one 300 frames deeper. Adoption (the launch gate)
    # and the readers of the pin (the supervisor, the TUI) parse from different depths, so a file
    # adopted at one could be read as EMPTY at another, its narrowings dropped with it.
    text = "x = " + "[" * levels + "]" * levels + "\n"
    shallow = _verdict(text)
    assert [_from_depth(frames, lambda: _verdict(text)) for frames in (300, 600)] == [shallow] * 2


def test_a_config_nested_as_deep_as_a_real_one_reads():
    assert config.loads_toml("x = " + "[" * 100 + "]" * 100 + "\n")["x"]


def test_too_deep_can_be_copied_and_pickled():
    import copy
    import pickle

    with pytest.raises(config.TooDeep) as caught:
        config.loads_toml(_TOO_DEEP)
    for again in (copy.copy(caught.value), pickle.loads(pickle.dumps(caught.value))):
        assert isinstance(again, config.TooDeep) and str(again) == "nested too deep to read"


def test_dev_vm_dir_default_is_repo_root(fresh_config, tmp_path):
    # Project-agnostic default: a consumer that doesn't set dev_vm_dir keeps its
    # (transitional) assets at the repo root, not under any one project's layout.
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_DEV_VM_DIR=None)
    assert config.dev_vm_dir() == config.repo_root()


def test_dev_vm_dir_from_toml(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\ndev_vm_dir = "infra/x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_DEV_VM_DIR=None)
    assert config.dev_vm_dir() == config.repo_root() / "infra/x"


def test_dev_vm_dir_absolute_env_override(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_DEV_VM_DIR=tmp_path / "assets")
    assert config.dev_vm_dir() == tmp_path / "assets"


def test_state_paths_from_state_dir_env(fresh_config, tmp_path):
    fresh_config(
        FOLDYARD_STATE_DIR=tmp_path,
        FOLDYARD_MODE_FILE=None,
        FOLDYARD_HOST_ENV=None,
        FOLDYARD_LOG_DIR=None,
        WORKTREE=None,  # main checkout → posture under <state_dir>/main/
    )
    sd = tmp_path.resolve()
    assert config.state_dir() == sd
    # POSTURE (mode, logs) is per-worktree under <state_dir>/<worktree-or-'main'>/; host.env (shared
    # identity) stays at the state-dir root (ADR-0016 split).
    assert config.posture_dir() == sd / "main"
    assert config.mode_file() == sd / "main" / "dev-mode.json"
    assert config.log_dir() == sd / "main" / "logs"
    assert config.host_env_file() == sd / "host.env"


def test_posture_dir_is_per_worktree(fresh_config, tmp_path):
    # A worktree keys its posture under its own subdir, so two branches hold distinct postures
    # under the one shared state dir (and the one supervisor).
    fresh_config(FOLDYARD_STATE_DIR=tmp_path, FOLDYARD_MODE_FILE=None, WORKTREE="featbranch")
    # Worktrees nest under worktrees/ so one named "main" can't collide with the primary's main/.
    assert config.posture_dir() == tmp_path.resolve() / "worktrees" / "featbranch"
    assert config.mode_file() == tmp_path.resolve() / "worktrees" / "featbranch" / "dev-mode.json"


def test_posture_dir_main_and_worktree_named_main_dont_collide(fresh_config, tmp_path):
    # The bug the user hit: the primary checkout (key "") and a worktree literally NAMED "main" both
    # mapped to <state_dir>/main, so a mode change to one changed the other. They must be distinct.
    fresh_config(FOLDYARD_STATE_DIR=tmp_path, FOLDYARD_MODE_FILE=None, WORKTREE=None)
    primary = config.posture_dir()
    fresh_config(FOLDYARD_STATE_DIR=tmp_path, FOLDYARD_MODE_FILE=None, WORKTREE="main")
    worktree_named_main = config.posture_dir()
    assert primary != worktree_named_main
    assert primary == tmp_path.resolve() / "main"
    assert worktree_named_main == tmp_path.resolve() / "worktrees" / "main"


def test_worktree_offset_and_per_worktree_ports(fresh_config, monkeypatch):
    # Per-worktree daemon ports = base + the worktree's deterministic offset (0 for main). WT_OFFSET
    # pins the offset so the test doesn't depend on the cksum of a name.
    fresh_config(WORKTREE=None)
    assert config.worktree_offset("") == 0
    # main: the project's allocated band bases (first band in the test-isolated registry)
    assert config.proxy_port() == 41000 and config.gcp_minter_port() == 41100
    assert config.worktree_suffix() == ""

    monkeypatch.setenv("WT_OFFSET", "7")
    fresh_config(WORKTREE="feat")
    assert config.worktree_offset("feat") == 7
    assert config.proxy_port() == 41000 + 7 and config.gcp_minter_port() == 41100 + 7
    assert config.worktree_suffix() == "@feat"


def test_mode_file_legacy_fallback_for_main(fresh_config, tmp_path):
    # A pre-per-worktree install kept dev-mode.json at the state-dir root. Until the new
    # <state_dir>/main/dev-mode.json exists, the main checkout keeps reading the legacy file so an
    # upgrade doesn't reset posture to offline. Worktrees never fall back.
    fresh_config(FOLDYARD_STATE_DIR=tmp_path, FOLDYARD_MODE_FILE=None, WORKTREE=None)
    legacy = tmp_path.resolve() / "dev-mode.json"
    legacy.write_text("{}")
    assert config.mode_file() == legacy  # legacy honoured while the new file is absent
    new = tmp_path.resolve() / "main" / "dev-mode.json"
    new.parent.mkdir(parents=True)
    new.write_text("{}")
    assert config.mode_file() == new  # once migrated, the per-worktree file wins


def test_state_dir_defaults_to_per_project_home(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_PROJECT="acme", FOLDYARD_STATE_DIR=None)
    assert config.state_dir() == Path.home() / ".foldyard" / "acme"


def test_explicit_file_env_overrides_win(fresh_config, tmp_path):
    mode = tmp_path / "m.json"
    host = tmp_path / "h.env"
    logs = tmp_path / "lg"
    fresh_config(FOLDYARD_MODE_FILE=mode, FOLDYARD_HOST_ENV=host, FOLDYARD_LOG_DIR=logs)
    assert config.mode_file() == mode
    assert config.host_env_file() == host
    assert config.log_dir() == logs.resolve()


def test_mirror_file_under_dev_vm_dir(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_DEV_VM_DIR=tmp_path / "dv")
    assert config.mirror_file() == tmp_path / "dv" / ".dev-mode.json"


# ── retired_backend (Lima is the only backend; ADR-0036) ──────────────────────────────


@pytest.mark.parametrize("toml", ['[project]\nname = "p"\n', '[machine]\nbackend = "lima"\n'])
def test_retired_backend_is_empty_when_absent_or_lima(fresh_config, tmp_path, toml):
    (tmp_path / "foldyard.toml").write_text(toml)
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_BACKEND=None)
    assert config.retired_backend() == ""


@pytest.mark.parametrize("name", ["podman", "native"])
def test_retired_backend_names_what_the_toml_still_asks_for(fresh_config, tmp_path, name):
    (tmp_path / "foldyard.toml").write_text(f'[machine]\nbackend = "{name}"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_BACKEND=None)
    assert config.retired_backend() == name


def test_retired_backend_env_beats_toml_and_is_lowercased(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[machine]\nbackend = "lima"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_BACKEND="Podman")
    assert config.retired_backend() == "podman"


# ── host_alias (the box→Mac address) ──────────────────────────────────────────────────


def test_host_alias_is_the_lima_host_gateway(fresh_config, tmp_path):
    # Under lima, host.containers.internal resolves to the VM's own gateway — the alias must be
    # Lima's guest→host address instead, so box egress actually reaches the Mac proxy.
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_BACKEND=None, FY_HOST_ALIAS=None)
    assert config.host_alias() == config.LIMA_HOST_GATEWAY == "192.168.5.2"


def test_host_alias_env_escape_hatch_wins(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[machine]\nbackend = "lima"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_BACKEND=None, FY_HOST_ALIAS="10.9.8.7")
    assert config.host_alias() == "10.9.8.7"


def test_wall_proxy_url_is_the_gateway_and_the_projects_main_proxy_port(fresh_config, tmp_path):
    # What the walled VM's podman hands every container as HTTP(S)_PROXY: the wall script's
    # argument and the doctor's expected value, one function so the two can't disagree.
    fresh_config(FOLDYARD_REPO=tmp_path, FY_PROXY_PORT="41000")
    assert config.wall_proxy_url() == "http://192.168.5.2:41000"


# ── machine_wall ([machine] firewall — lima in-VM egress enforcement) ──────────────────────


def test_machine_wall_defaults_off(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[machine]\nbackend = "lima"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_FIREWALL=None)
    assert config.machine_wall() is False


def test_machine_wall_toml_opt_in(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[machine]\nbackend = "lima"\nwall = true\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_FIREWALL=None)
    assert config.machine_wall() is True


def test_machine_wall_env_overrides_toml_both_ways(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text("[machine]\nwall = true\n")
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_FIREWALL="0")
    assert config.machine_wall() is False
    fresh_config(MACHINE_FIREWALL="on")
    assert config.machine_wall() is True


# ── [machine].firewall_allow — narrow openings in the VM firewall ─────────────────────


def _allow(tmp_path, fresh_config, entries: str) -> None:
    (tmp_path / "foldyard.toml").write_text(f"[machine]\nfirewall_allow = {entries}\n")
    fresh_config(FOLDYARD_REPO=tmp_path)


def test_firewall_allow_defaults_to_no_openings(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text("[machine]\nfirewall = true\n")
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.machine_firewall_allow() == []


def test_firewall_allow_reads_addresses_as_networks(fresh_config, tmp_path):
    _allow(
        tmp_path,
        fresh_config,
        '[{ to = "34.147.131.70", port = 3307, why = "Cloud SQL" },'
        ' { to = "35.234.1.2", port = 5432, why = "a second database" },'
        ' { to = "2600:1900:4000::1", port = 3307, why = "Cloud SQL v6" },'
        ' { to = "34.147.131.70/32", port = 3307, why = "the same, again" }]',
    )
    assert config.machine_firewall_allow() == [
        config.FirewallOpening("34.147.131.70/32", 3307, "Cloud SQL"),
        config.FirewallOpening("35.234.1.2/32", 5432, "a second database"),
        config.FirewallOpening("2600:1900:4000::1/128", 3307, "Cloud SQL v6"),
    ]


@pytest.mark.parametrize(
    "to",
    [
        "db.example.com",  # a name: nothing resolves at boot
        "127.0.0.1",  # loopback
        "10.1.2.3",  # RFC 1918
        "172.16.0.9",
        "192.168.5.2",  # Lima's host gateway: your computer
        "100.64.0.1",  # CGNAT, i.e. a tailnet
        "169.254.169.254",  # link-local: a cloud's metadata service
        "224.0.0.1",  # multicast
        "0.0.0.0",
        "255.255.255.255",
        "::1",
        "fd00::1",  # unique-local
        "fe80::1",  # link-local
        "ff02::1",  # multicast
        "::ffff:10.0.0.1",  # a v4-mapped private address
        "2002:c0a8:502::/120",  # 6to4 wrapping 192.168.5.2: judged as the proxy judges it
        "64:ff9b:1::c0a8:502",  # RFC 8215 local-use NAT64
        "2001:0:4136:e378:8000:63bf:3f57:fdfd",  # Teredo: a client address wrapped in v6
        "203.0.113.0/24",  # documentation ranges aren't global either
        "2001:db8::/120",
        "34.0.0.0/8",  # far wider than one service
        "34.147.131.0/24",  # a range at all: name each address
        "34.147.131.70/31",
        "2600:1900:4000::/127",
        "8.8.0.0/16",
        "2600:1900::/32",
        "2600:1900:4000::/64",  # a whole v6 LAN segment, your computer's maybe
        "34.147.131.71/24",  # host bits set: say the network you mean
        "34.147.131.70/33",
    ],
)
def test_firewall_allow_refuses_what_the_wall_protects(fresh_config, tmp_path, to):
    _allow(tmp_path, fresh_config, f'[{{ to = "{to}", port = 3307, why = "x" }}]')
    with pytest.raises(SystemExit, match="firewall_allow"):
        config.machine_firewall_allow()


@pytest.mark.parametrize(
    "entries",
    [
        '{ to = "34.147.131.70", port = 3307, why = "x" }',  # a table, not a list
        '["34.147.131.70:3307"]',  # not a table
        '[{ to = "34.147.131.70", port = 0, why = "x" }]',
        '[{ to = "34.147.131.70", port = 70000, why = "x" }]',
        '[{ to = "34.147.131.70", port = "3307", why = "x" }]',
        '[{ to = "34.147.131.70", port = true, why = "x" }]',
        '[{ to = "34.147.131.70", port = 3307 }]',  # no why
        '[{ to = "34.147.131.70", port = 3307, why = "  " }]',
        '[{ to = "34.147.131.70", port = 3307, why = "x", proto = "udp" }]',  # unknown key
        '[{ port = 3307, why = "x" }]',
    ],
)
def test_firewall_allow_refuses_a_malformed_entry(fresh_config, tmp_path, entries):
    _allow(tmp_path, fresh_config, entries)
    with pytest.raises(SystemExit, match="firewall_allow"):
        config.machine_firewall_allow()


def test_firewall_allow_refuses_local_use_nat64_without_the_proxys_predicate(
    fresh_config, tmp_path, monkeypatch
):
    # Python before 3.11.10 calls 64:ff9b:1::/48 global, so local_key can't be relied on for it.
    from foldyard import allowlist

    monkeypatch.setattr(allowlist, "local_key", lambda _key: False)
    _allow(tmp_path, fresh_config, '[{ to = "64:ff9b:1::c0a8:502", port = 3307, why = "x" }]')
    with pytest.raises(SystemExit, match="firewall_allow"):
        config.machine_firewall_allow()


def test_firewall_allow_refuses_dns(fresh_config, tmp_path):
    # The wall lets :53 reach local resolvers only: a public-IP :53 stream is an exfil tunnel.
    _allow(tmp_path, fresh_config, '[{ to = "34.147.131.70", port = 53, why = "x" }]')
    with pytest.raises(SystemExit, match="53"):
        config.machine_firewall_allow()


# ── [machine].runtime — the gVisor posture ───────────────────────────────────────────


def test_machine_runtime_defaults_to_the_engines_own(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[machine]\nbackend = "lima"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_RUNTIME=None)
    assert config.machine_runtime() == ""


def test_machine_runtime_gvisor_from_toml_and_env_wins(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[machine]\nruntime = "gvisor"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_RUNTIME=None)
    assert config.machine_runtime() == "gvisor"
    fresh_config(MACHINE_RUNTIME="")
    assert config.machine_runtime() == ""
    (tmp_path / "foldyard.toml").write_text("[machine]\n")
    fresh_config(MACHINE_RUNTIME="gvisor")
    assert config.machine_runtime() == "gvisor"


def test_machine_runtime_rejects_anything_but_the_known_postures(fresh_config, tmp_path):
    # A NAME the engine resolves, never a path or a command (ADR-0023) — and only the postures
    # foldyard knows how to provision: the runtime binary is installed by `machine ensure`.
    (tmp_path / "foldyard.toml").write_text('[machine]\nruntime = "/usr/bin/runsc --debug"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_RUNTIME=None)
    with pytest.raises(SystemExit):
        config.machine_runtime()
    fresh_config(MACHINE_RUNTIME="kata")
    with pytest.raises(SystemExit):
        config.machine_runtime()


def test_machine_monitor_defaults_off_and_env_wins(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text("[machine]\n")
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_MONITOR=None)
    assert config.machine_monitor() == "off"
    (tmp_path / "foldyard.toml").write_text('[machine]\nmonitor = "Observe"\n')
    fresh_config(MACHINE_MONITOR=None)
    assert config.machine_monitor() == "observe"
    fresh_config(MACHINE_MONITOR="off")
    assert config.machine_monitor() == "off"
    fresh_config(MACHINE_MONITOR="observe-files")
    assert config.machine_monitor() == "observe-files"


def test_machine_monitor_rejects_anything_but_the_known_levels(fresh_config, tmp_path):
    # A level foldyard provisions — never a collector, a policy file or a command (ADR-0023).
    (tmp_path / "foldyard.toml").write_text('[machine]\nmonitor = "./my-policy.yaml"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_MONITOR=None)
    with pytest.raises(SystemExit):
        config.machine_monitor()
    fresh_config(MACHINE_MONITOR="enforce")  # not yet: enforcement is a later, separate decision
    with pytest.raises(SystemExit):
        config.machine_monitor()


# ── box_image (consumer dockerfile vs the packaged generic box; ADR-0014) ────────────


def test_box_image_consumer_dockerfile(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n[box]\nimage = { dockerfile = "box.Dockerfile" }\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    img = config.box_image()
    assert img["dockerfile"] == "box.Dockerfile"
    assert img["tag"] == "p-devbox:latest"  # tag defaulted from the prefix
    assert "context" not in img  # consumer dockerfile builds against the repo root


def test_box_image_falls_back_to_packaged_generic(fresh_config, tmp_path):
    # No [box].image declared → foldyard's packaged generic box, with the packaged dir as
    # the build context (so the generic box doesn't depend on repo contents).
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    img = config.box_image()
    dockerfile = Path(img["dockerfile"])
    assert dockerfile.name == "Dockerfile"
    assert dockerfile.is_file(), "the packaged generic Dockerfile must ship in the package"
    assert img["context"] == str(dockerfile.parent)
    assert img["tag"] == "p-devbox:latest"


# ── box_env ([box].env: the project's environment, never foldyard's wiring) ───────────


def _box_env_toml(tmp_path, fresh_config, entries: str) -> None:
    (tmp_path / "foldyard.toml").write_text(
        f'[project]\nname = "p"\n[box]\nenv = {{ {entries} }}\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)


def test_box_env_keeps_the_projects_own_environment(fresh_config, tmp_path):
    # Tool settings, the clock overrides #64 documents, and names foldyard reads nowhere: all the
    # project's. `~` is left for the box to expand.
    _box_env_toml(
        tmp_path,
        fresh_config,
        'UV_LINK_MODE = "copy", npm_config_store_dir = "~/.pnpm-store", TZ = "UTC", '
        'LC_TIME = "C.UTF-8", NODE_USE_ENV_PROXY = "1", NEXT_TELEMETRY_DISABLED = "1"',
    )
    assert config.box_env() == {
        "UV_LINK_MODE": "copy",
        "npm_config_store_dir": "~/.pnpm-store",
        "TZ": "UTC",
        "LC_TIME": "C.UTF-8",
        "NODE_USE_ENV_PROXY": "1",
        "NEXT_TELEMETRY_DISABLED": "1",
    }


@pytest.mark.parametrize(
    "name",
    [
        "HTTPS_PROXY",
        "https_proxy",  # curl reads the lower-case spelling too
        "NO_PROXY",
        "DOCKER_HOST",
        "CONTAINER_HOST",
        "DOCKER_CONFIG",
        "SSL_CERT_FILE",
        "CLOUDSDK_CORE_CUSTOM_CA_CERTS_FILE",
        "GCE_METADATA_HOST",
        "CLAUDE_CONFIG_DIR",
        "IN_DEVBOX",
        "PATH",
        "FY_GIT_SHIM_OFF",
        "FOLDYARD_CHECKOUT",
    ],
)
def test_box_env_refuses_a_name_foldyard_sets_in_the_box(fresh_config, tmp_path, name):
    # The box's `-e` order lets `[box].env` silently win over the plugins' wiring (proxy, CA,
    # engine socket) and silently lose to foldyard's identity block. Either way the table would
    # not mean what it says, so a name foldyard owns is refused, as `[[inject]].box_env` does.
    _box_env_toml(tmp_path, fresh_config, f'UV_LINK_MODE = "copy", {name} = "x"')
    with pytest.raises(SystemExit, match=rf"\b{name}\b"):
        config.box_env()


@pytest.mark.parametrize(
    "key",
    [
        r'"HTTPS_PROXY=ignored"',  # `-e HTTPS_PROXY=ignored=x`: the engine splits at the first `=`
        r'"UV_LINK_MODE\n"',  # `$` alone would let a trailing newline through
        r'"TWO WORDS"',
        '""',
    ],
)
def test_box_env_refuses_a_key_that_isnt_an_environment_name(fresh_config, tmp_path, key):
    # A quoted TOML key can hold anything, and `box.py` emits `-e {key}={value}` — so a key is
    # checked as a NAME before it's checked against foldyard's, or `=` smuggles one past.
    _box_env_toml(tmp_path, fresh_config, f'UV_LINK_MODE = "copy", {key} = "x"')
    with pytest.raises(SystemExit, match="isn't an environment-variable name"):
        config.box_env()


def test_box_env_names_every_refused_name_and_the_setting_to_use_instead(fresh_config, tmp_path):
    _box_env_toml(
        tmp_path,
        fresh_config,
        'DOCKER_CONFIG = "/x", UV_LINK_MODE = "copy", FY_GIT_SHIM_OFF = "1", HTTPS_PROXY = ""',
    )
    with pytest.raises(SystemExit) as exc:
        config.box_env()
    msg = str(exc.value)
    headline = msg.splitlines()[0]  # all of them up front, not one per run
    assert all(n in headline for n in ("DOCKER_CONFIG", "FY_GIT_SHIM_OFF", "HTTPS_PROXY"))
    assert "UV_LINK_MODE" not in msg  # only the refused names
    assert "clean_docker_config" in msg  # DOCKER_CONFIG's own switch
    assert "git_index_split" in msg  # FY_GIT_SHIM_OFF's
    assert "fy allow add" in msg  # what someone rerouting the proxy is usually after


# ── tail_jsonl (the bounded log tailer the TUI panels share) ──────────────────────────


import json  # noqa: E402 — grouped with the tail_jsonl tests, not the module's path tests


def _write_jsonl(path: Path, objs) -> None:
    path.write_text("".join(json.dumps(o) + "\n" for o in objs))


def test_tail_jsonl_returns_last_limit_oldest_to_newest(tmp_path):
    log = tmp_path / "x.jsonl"
    _write_jsonl(log, [{"i": i} for i in range(10)])
    assert config.tail_jsonl(log, 3) == [{"i": 7}, {"i": 8}, {"i": 9}]


def test_tail_jsonl_missing_file_is_empty(tmp_path):
    assert config.tail_jsonl(tmp_path / "nope.jsonl", 5) == []


def test_tail_jsonl_skips_malformed_lines(tmp_path):
    log = tmp_path / "x.jsonl"
    log.write_text('{"a":1}\nnot json\n{"a":2}\n')
    assert config.tail_jsonl(log, 10) == [{"a": 1}, {"a": 2}]


def test_tail_jsonl_only_reads_the_tail_of_a_big_log(tmp_path, monkeypatch):
    # A log far bigger than the tail budget: we must get the last `limit` records (not choke on
    # the whole file) and never mis-parse the partial first line the mid-file seek lands on.
    log = tmp_path / "big.jsonl"
    _write_jsonl(log, [{"i": i} for i in range(5000)])  # ~50 KB+
    monkeypatch.setattr(config, "LOG_TAIL_BYTES", 1024)  # force a tail much smaller than the file
    out = config.tail_jsonl(log, 5)
    assert out == [{"i": i} for i in range(4995, 5000)]  # exact last 5, correctly parsed


def test_tail_jsonl_falls_back_to_dated_backups_when_live_is_short(tmp_path):
    # Just-rotated: the live file holds only the newest lines; older lines live in DATED backups.
    # The tail must span backups (newest first) then live, oldest→newest, to fill `limit`.
    live = tmp_path / "x.jsonl"
    older = tmp_path / "x.20260101T000000Z.jsonl"  # chronological by name
    newer = tmp_path / "x.20260102T000000Z.jsonl"
    _write_jsonl(older, [{"i": 0}, {"i": 1}])
    _write_jsonl(newer, [{"i": 2}, {"i": 3}])
    _write_jsonl(live, [{"i": 4}])
    assert config.rotated_logs(live) == [older, newer]  # oldest→newest
    assert config.tail_jsonl(live, 4) == [{"i": 1}, {"i": 2}, {"i": 3}, {"i": 4}]


def test_rotated_logs_ignores_the_live_file(tmp_path):
    live = tmp_path / "x.jsonl"
    live.write_text("{}\n")
    (tmp_path / "x.20260101T000000Z.jsonl").write_text("{}\n")
    assert config.rotated_logs(live) == [tmp_path / "x.20260101T000000Z.jsonl"]  # live not matched


# ── environment detection ─────────────────────────────────────────────────────────────


def test_in_box_detection(monkeypatch):
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    assert config.in_box() is False
    monkeypatch.setenv("IN_DEVBOX", "1")
    assert config.in_box() is True
    monkeypatch.delenv("IN_DEVBOX")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")  # socket alone is not enough
    assert config.in_box() is False
    monkeypatch.setenv("DOCKER_HOST", "unix:///some/other.sock")  # a Mac-set podman socket
    assert config.in_box() is False


# ── engine selection ──────────────────────────────────────────────────────────────────


def test_podman_is_the_engine_named_or_not(fresh_config, tmp_path, monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/x/{cmd}")
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_ENGINE=None)
    assert config.engine() == "podman"
    assert config.engine_compose() == ["podman", "compose"]
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_ENGINE="podman")
    assert config.engine() == "podman"
    (tmp_path / "foldyard.toml").write_text('[engine]\ncli = "podman"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_ENGINE=None)
    assert config.engine() == "podman"


@pytest.mark.parametrize("in_box", [False, True], ids=["your computer", "a box"])
@pytest.mark.parametrize("named", ["docker", "/tmp/evil", None])
def test_nothing_but_podman_runs_anywhere(fresh_config, tmp_path, monkeypatch, named, in_box):
    # None: no podman on this PATH. There's no fallback left, in a box or in CI.
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_ENGINE=named)
    monkeypatch.setattr(config, "in_box", lambda: in_box)
    with pytest.raises(config.EngineRefused, match="podman"):
        config.engine()


@pytest.mark.parametrize("named", ["docker", "/tmp/evil", None])
def test_a_refused_engine_ends_a_verb_and_reads_as_unreachable_to_a_probe(
    fresh_config, tmp_path, monkeypatch, named
):
    # Both bases are load-bearing. SystemExit: a verb ends on the message, with no traceback.
    # Exception: every probe's `except Exception` takes it for an engine it can't reach. Only one
    # of them, and a refused engine either tracebacks every verb or ends a running supervisor,
    # which leaves its daemons running with nothing to expire them.
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_ENGINE=named)  # None: no podman on this PATH
    with pytest.raises(config.EngineRefused) as refused:
        config.engine()
    assert isinstance(refused.value, SystemExit) and isinstance(refused.value, Exception)
    assert isinstance(refused.value.code, str) and refused.value.code.startswith("✗")
    assert str(refused.value) == refused.value.code


@pytest.mark.parametrize(
    "provider",
    [
        "docker-compose",
        "/usr/libexec/docker/cli-plugins/docker-compose",
        "/tmp/other",
        "/tmp/podman-compose-docker",  # contains the name, and isn't it
    ],
)
def test_a_compose_provider_other_than_podman_compose_is_refused_here(
    fresh_config, tmp_path, monkeypatch, provider
):
    # podman runs whatever this names: docker-compose is a docker client, which sends the VM the
    # logins in ~/.docker/config.json and the keychain, whatever REGISTRY_AUTH_FILE says.
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_ENGINE="podman")
    monkeypatch.setenv("PODMAN_COMPOSE_PROVIDER", provider)
    with pytest.raises(config.EngineRefused, match="PODMAN_COMPOSE_PROVIDER"):
        config.engine()
    monkeypatch.setattr(config, "in_box", lambda: True)  # nowhere: it's the only provider tested
    with pytest.raises(config.EngineRefused, match="PODMAN_COMPOSE_PROVIDER"):
        config.engine()


def test_a_named_engine_still_has_to_be_installed(fresh_config, tmp_path, monkeypatch):
    # In a box preflight stands down, so this is the only thing between a pin and a raw
    # FileNotFoundError from the first engine call.
    import shutil

    monkeypatch.setattr(config, "_podman_on_path", lambda: shutil.which("podman") is not None)
    monkeypatch.setattr(shutil, "which", lambda cmd: None)  # the seam conftest answers for a pin
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_ENGINE="podman")
    with pytest.raises(config.EngineRefused, match="isn't installed"):
        config.engine()


def test_your_own_podman_compose_is_still_yours(fresh_config, tmp_path, monkeypatch):
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_ENGINE="podman")
    monkeypatch.setenv("PODMAN_COMPOSE_PROVIDER", "/custom/podman-compose")
    assert config.engine() == "podman"


def test_engine_override_must_name_a_known_engine(fresh_config, tmp_path, monkeypatch):
    # `[engine].cli` is REPO config and this value is exec'd host-side by every engine verb, so an
    # unconstrained string would let anything that can write the checkout pick a binary the Mac then
    # runs — the hole closed everywhere else (ADR-0023).
    monkeypatch.delenv("FOLDYARD_ENGINE", raising=False)
    (tmp_path / "foldyard.toml").write_text('[engine]\ncli = "/tmp/evil"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    with pytest.raises(SystemExit, match="only podman"):
        config.engine()


def test_engine_podman_even_with_docker_host(fresh_config, tmp_path, monkeypatch):
    # podman is the engine even in the dev box (pre-set DOCKER_HOST): foldyard exports
    # CONTAINER_HOST = the same socket so plain podman drives it. A docker-compat socket and a
    # docker CLI beside it change nothing.
    import shutil

    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_ENGINE=None)
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/x/{cmd}")  # both present
    assert config.engine() == "podman"


# ── stack naming / ports ──────────────────────────────────────────────────────────────


def test_project_prefix_defaults_to_project_name(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_PROJECT="acme", FOLDYARD_PROJECT_PREFIX=None)
    assert config.project_prefix() == "acme"


def test_project_prefix_from_toml(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "acme"\nprefix = "acme-podman"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_PROJECT=None, FOLDYARD_PROJECT_PREFIX=None)
    assert config.project_prefix() == "acme-podman"


def test_app_port_key_is_explicit_and_env_overridable(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\napp_port = "WEB_PORT"\n')
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_APP_PORT_KEY=None)
    assert config.app_port_key() == "WEB_PORT"
    fresh_config(FOLDYARD_APP_PORT_KEY="FRONTEND_PORT")
    assert config.app_port_key() == "FRONTEND_PORT"


def test_app_port_key_is_optional(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_APP_PORT_KEY=None)
    assert config.app_port_key() is None


def test_reclaim_script_from_toml_else_none(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.reclaim_script() is None
    (tmp_path / "foldyard.toml").write_text('[reclaim]\nscript = "dev-stack/reclaim.sh"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.reclaim_script() == "dev-stack/reclaim.sh"


@pytest.mark.parametrize("value", ["true", '["a.sh", "b.sh"]', "{ path = 'x.sh' }"])
def test_reclaim_script_rejects_a_non_string(fresh_config, tmp_path, value):
    # The value becomes `sh <script>` in the box: a bool/list/table is misconfiguration and
    # must read as "no script", never be str()'d into a shell argument.
    (tmp_path / "foldyard.toml").write_text(f"[reclaim]\nscript = {value}\n")
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.reclaim_script() is None


def test_port_bases_from_toml_else_empty(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text("[ports]\nAPP_PORT = 3000\nPG_PORT = 5533\n")
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.port_bases() == {"APP_PORT": 3000, "PG_PORT": 5533}


_RESERVED_PORTS = (
    "IN_DEVBOX = 1\nDOCKER_HOST = 2\nCONTAINER_HOST = 3\nREGISTRY_AUTH_FILE = 4\n"
    "FY_PROXY_PORT = 5\nFOLDYARD_REPO = 6\nMACHINE_RUNTIME = 7\nPODMAN_MACHINE = 8\n"
    'HTTPS_PROXY = 9\nPATH = 10\n"A=B" = 11\nGCP_MINTER_PORT = 12\nDOCKER_PORT = 13\n'
)


def test_a_port_named_like_what_foldyard_reads_is_never_a_port(fresh_config, tmp_path):
    # [ports] keys are exported (`fy shellenv`) and passed into the box: `IN_DEVBOX = 1` would make
    # the next `fy up` on your computer take the in-box path (a compose client here, no clamp, the
    # working tree's config). A name foldyard, the engine or its connection reads is ignored.
    (tmp_path / "foldyard.toml").write_text(
        '[ports]\nAPP_PORT = 3000\nPG_PORT = { base = 5533, worktrees = "5534-5536" }\n'
        + _RESERVED_PORTS
        + '[ports.WORKTREE]\nbase = 7000\nworktrees = "7001-7002"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.port_bases() == {"APP_PORT": 3000, "PG_PORT": 5533}
    assert set(config.port_pools()) == {"PG_PORT"}
    assert config.ignored_port_keys() == sorted(
        ["IN_DEVBOX", "DOCKER_HOST", "CONTAINER_HOST", "REGISTRY_AUTH_FILE", "FY_PROXY_PORT",
         "FOLDYARD_REPO", "MACHINE_RUNTIME", "PODMAN_MACHINE", "HTTPS_PROXY", "PATH", "A=B",
         "WORKTREE", "GCP_MINTER_PORT", "DOCKER_PORT"]
    )  # fmt: skip


@pytest.mark.parametrize(
    "name", ["APP_PORT", "PG_PORT", "SUPABASE_DB_PORT", "GCS_HTTPS_PORT", "PORT", "PORT_2"]
)
def test_a_ports_name_says_port(name):
    assert not config.ignored_port_key(name)


@pytest.mark.parametrize(
    "name",
    [
        # Each, exported to a recipe that then runs `fy up` or git, runs what the box wrote:
        "PYTHONPATH", "BASH_ENV", "GIT_CONFIG_GLOBAL", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES",
        "TMPDIR", "COMPOSE_PROFILES", "UV_PYTHON", "MAIN_REPO", "SSH_AUTH_SOCK", "LIMA_HOME",
        # …and the names that only look like one.
        "app_port", "SPORT", "PORTAL", "PORTS", "APP_PORTS", "_PORT", "PORT_", "APP__PORT",
    ],
)  # fmt: skip
def test_only_a_ports_name_can_be_a_port(name):
    # An allow-list, not a deny-list: every other environment name changes something.
    assert config.ignored_port_key(name)


def test_port_bases_empty_without_table(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.port_bases() == {}


def test_compose_files_empty_when_undeclared(fresh_config, tmp_path):
    # No `[project].compose` ⇒ no stack — foldyard never invents a compose path (the old
    # `<dev_vm_dir>/compose.podman.yml` default sent every stack verb of a box-only project into
    # podman-compose's "missing files"). A stray file of that name on disk is not a declaration.
    (tmp_path / "compose.podman.yml").write_text("services: {}\n")
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_DEV_VM_DIR=None)
    assert config.compose_files() == []
    assert config.has_compose_stack() is False


def test_has_compose_stack_is_the_declaration(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\ncompose = ["compose.yml"]\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.has_compose_stack() is True  # declared — whether or not the file is there yet
    assert config.missing_compose_files(tmp_path) == ["compose.yml"]
    (tmp_path / "compose.yml").mkdir()  # exists, but a directory is not a compose file
    assert config.missing_compose_files(tmp_path) == ["compose.yml"]
    (tmp_path / "compose.yml").rmdir()
    (tmp_path / "compose.yml").write_text("services: {}\n")
    assert config.missing_compose_files(tmp_path) == []


def test_compose_files_from_toml(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\ncompose = ["a.yml", "b.yml"]\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.compose_files() == ["a.yml", "b.yml"]


def test_machine_name_defaults_to_project(fresh_config, tmp_path):
    fresh_config(FOLDYARD_REPO=tmp_path, FOLDYARD_PROJECT="acme", PODMAN_MACHINE=None)
    assert config.machine_name() == "acme"


def test_inject_specs_parses_array_of_tables(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text(
        '[[inject]]\naxis = "penpot"\nhost = "truenas.example.ts.net"\n'
        'query_param = "userToken"\ntoken_env = "PENPOT_USER_TOKEN"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    specs = config.inject_specs()
    assert specs == [
        {
            "switch": "penpot",
            "host": "truenas.example.ts.net",
            "query_param": "userToken",
            "token_env": "PENPOT_USER_TOKEN",
        }
    ]


def test_secret_specs_parses_array_of_tables(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text(
        "[[secret]]\n"
        'var = "GH_PEM_B64"\n'
        'label = "GitHub App private key (PEM)"\n'
        'how = "gcloud secrets versions access X | base64"\n'
        "base64 = true\n"
        'when = { github = "app" }\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    (spec,) = config.secret_specs()
    assert spec["var"] == "GH_PEM_B64" and spec["base64"] is True
    # `how` is DATA foldyard prints at the capture prompt — never a command it runs (executing a
    # repo-declared string host-side is the hole the packaged minters closed).
    assert spec["how"].startswith("gcloud secrets")
    assert spec["when"] == {"github": "app"}


def test_secret_specs_absent_or_malformed_is_empty(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text("[project]\nname = 'acme'\n")
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.secret_specs() == []
    (tmp_path / "foldyard.toml").write_text('secret = "not-a-table-array"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.secret_specs() == []


# ── the retired [plugins.github] table (ADR-0031: a clean break, refused at launch) ─────────

_OLD_GITHUB = (
    '[plugins.github]\napp_id = "4008762"\ninstallation_id = "139125083"\nrepo = "Tangible"\n'
    'permissions = { pull_requests = "write", actions = "read" }\n'
)


def test_a_retired_github_table_is_found_in_the_resolved_config(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text(_OLD_GITHUB)
    fresh_config(FOLDYARD_REPO=tmp_path)
    table = config.retired_github_table()
    assert table is not None and table["app_id"] == "4008762"
    (tmp_path / "foldyard.toml").write_text('[plugins.gcp-metadata]\nproject = "p"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.retired_github_table() is None


def test_a_retired_github_table_only_in_the_tree_is_not_read_on_the_host(fresh_config, tmp_path):
    # The refusal reads the ADOPTED copy only. A tree read would let anything that can write the
    # checkout block the operator's `fy up` (a host consequence, however narrow — docs/dev/invariants.md's
    # "repo config is never live input to the host"), and it buys nothing: the adopt gate runs
    # first, so a table in the tree is shown in `fy config diff` and refused once adopted.
    (tmp_path / "foldyard.toml").write_text(_OLD_GITHUB)
    with config.using(config.Config(repo_root=tmp_path, worktree="", toml={})):
        assert config.retired_github_table() is None


def test_the_replacement_rows_are_computed_from_the_old_table():
    import tomllib

    table = {"app_id": "4008762", "installation_id": 139125083, "repo": "Tangible"}
    rows = config.github_table_replacement(table)
    parsed = tomllib.loads(rows)["inject"]
    # One live row — the App, its own off/on switch, with the dummy the box used to get ambiently —
    # and the old `user` level as a commented gh-cli row (an emergency switch, opted into).
    assert parsed == [
        {
            "switch": "github",
            "kind": "github-app",
            "app_id": "4008762",
            "installation_id": "139125083",
            "repositories": ["Tangible"],
            "box_env": {"GH_TOKEN": "x"},
        }
    ]
    lines = [line for line in rows.splitlines() if not line.startswith("# The old")]  # prose
    uncommented = "\n".join(line.removeprefix("# ") for line in lines)
    user = tomllib.loads(uncommented)["inject"][1]
    assert user == {
        "switch": "github-user",
        "kind": "gh-cli",
        "emergency": True,
        "box_env": {"GH_TOKEN": "x"},
    }
    assert "permissions" not in rows  # gone: the installation's permissions are the scope


def test_an_identity_less_table_gets_placeholder_rows_never_a_broken_live_one():
    # A bare `[plugins.github]` (a user-emergency-only consumer) has no App to name: the App row is
    # offered commented, with placeholders, so pasting the block never yields a row that fails.
    import tomllib

    rows = config.github_table_replacement({})
    assert tomllib.loads(rows) == {}
    assert "<the App's id>" in rows and 'kind = "gh-cli"' in rows


def test_inject_specs_absent_is_empty(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.inject_specs() == []


def test_resnapshot_on_capability_parses_and_drops_malformed(fresh_config, tmp_path):
    # axis → compose services restarted on that axis's capability heal. Malformed values
    # (non-list, empty list) are dropped, never raised — this is read on the supervisor tick.
    (tmp_path / "foldyard.toml").write_text(
        "[resnapshot_on_capability]\n"
        'gcp = ["queue-worker", "graph-api"]\n'
        'bad = "not-a-list"\n'
        "empty = []\n"
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.resnapshot_on_capability() == {"gcp": ["queue-worker", "graph-api"]}


def test_resnapshot_on_capability_absent_is_empty(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.resnapshot_on_capability() == {}


def test_host_notifications_default_on_and_toml_opt_out(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.host_notifications() is True  # push surface on by default
    (tmp_path / "foldyard.toml").write_text("[host]\nnotifications = false\n")
    config.clear_caches()
    assert config.host_notifications() is False


def test_claude_keyless_modes(fresh_config, tmp_path):
    # true is an alias for api-key (the shipped step-1 mode); api-key explicit; an unknown value or
    # the absent key ⇒ off (""). oauth is recognised by config but the plugin gates it off until the
    # proxy value-prefix lands (step 2) — config still reports it so the box-up capture can warn.
    cases = {
        "keyless = true": "api-key",
        'keyless = "api-key"': "api-key",
        'keyless = "oauth"': "oauth",
        'keyless = "nope"': "",
        "": "",
    }
    for line, expected in cases.items():
        (tmp_path / "foldyard.toml").write_text(f'[project]\nname = "x"\n[claude]\n{line}\n')
        fresh_config(FOLDYARD_REPO=tmp_path)
        assert config.claude_keyless() == expected, line


def test_transcript_sync_seconds(fresh_config, tmp_path):
    # An INTERVAL: absent/0/negative and every non-numeric shape read as off, so a config typo can
    # never turn the supervisor's per-tick sweep into a hot loop. `true` is a bool, not 1.
    cases = {
        "transcript_sync_seconds = 30": 30.0,
        "transcript_sync_seconds = 15.5": 15.5,
        "transcript_sync_seconds = 0": 0.0,
        "transcript_sync_seconds = -5": 0.0,
        'transcript_sync_seconds = "30"': 0.0,
        "transcript_sync_seconds = true": 0.0,
        "": 0.0,
    }
    for line, expected in cases.items():
        (tmp_path / "foldyard.toml").write_text(
            f'[project]\nname = "x"\n[claude]\n{line}\n[codex]\n{line}\n[copilot]\n{line}\n'
        )
        fresh_config(FOLDYARD_REPO=tmp_path)
        assert config.claude_transcript_sync_seconds() == expected, line
        assert config.codex_transcript_sync_seconds() == expected, line
        assert config.copilot_transcript_sync_seconds() == expected, line


def test_transcript_sync_seconds_absent_without_table(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.claude_transcript_sync_seconds() == 0.0
    assert config.codex_transcript_sync_seconds() == 0.0
    assert config.copilot_transcript_sync_seconds() == 0.0


def test_claude_keyless_absent_without_table(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.claude_keyless() == ""


def test_codex_keyless_modes(fresh_config, tmp_path):
    # true / "api-key" → api-key; "chatgpt" → chatgpt (subscription); unknown / absent → off.
    cases = {
        "keyless = true": "api-key",
        'keyless = "api-key"': "api-key",
        'keyless = "chatgpt"': "chatgpt",
        'keyless = "nope"': "",
        "": "",
    }
    for line, expected in cases.items():
        (tmp_path / "foldyard.toml").write_text(f'[project]\nname = "x"\n[codex]\n{line}\n')
        fresh_config(FOLDYARD_REPO=tmp_path)
        assert config.codex_keyless() == expected, line
    # No [codex] table at all → off.
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.codex_keyless() == ""


def test_copilot_keyless_modes(fresh_config, tmp_path):
    # `api-key` (the Copilot-only PAT, aliased by `true`) and `oauth` (host-minted gh token) are the
    # two modes; anything else is off, including [claude]'s `oauth` typo of a Copilot value.
    cases = {
        "keyless = true": "api-key",
        'keyless = "api-key"': "api-key",
        'keyless = "oauth"': "oauth",
        'keyless = "nope"': "",
        "": "",
    }
    for line, expected in cases.items():
        (tmp_path / "foldyard.toml").write_text(f'[project]\nname = "x"\n[copilot]\n{line}\n')
        fresh_config(FOLDYARD_REPO=tmp_path)
        assert config.copilot_keyless() == expected, line
    # No [copilot] table at all → off (and not enabled).
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.copilot_keyless() == "" and config.copilot_enabled() is False


def test_copilot_oauth_user_reads_one_github_login(fresh_config, tmp_path):
    # The optional rung selector: a real GitHub login, trimmed, or "" when absent/invalid.
    cases = {
        'oauth_user = "my-github-login"': "my-github-login",
        'oauth_user = "another-login"': "another-login",
        'oauth_user = "  my-github-login  "': "my-github-login",
        'oauth_user = ""': "",
        'oauth_user = "a b"': "",
        'oauth_user = "-evil"': "",
        f'oauth_user = "{"a" * 40}"': "",  # GitHub logins are at most 39 chars
        "": "",
    }
    for line, expected in cases.items():
        (tmp_path / "foldyard.toml").write_text(f'[project]\nname = "x"\n[copilot]\n{line}\n')
        fresh_config(FOLDYARD_REPO=tmp_path)
        assert config.copilot_oauth_user() == expected, line


def test_copilot_enabled_is_table_presence(fresh_config, tmp_path):
    # A BARE table (manual login) is still an opt-in: it installs the CLI and mounts its home.
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n[copilot]\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.copilot_enabled() is True
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.copilot_enabled() is False
    # A non-table value is not the documented opt-in (`[copilot]`), so it does not enable it.
    (tmp_path / "foldyard.toml").write_text('copilot = true\n[project]\nname = "x"\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.copilot_enabled() is False


def test_copilot_system_prompt_like_the_other_agents(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\n[copilot]\nsystem_prompt = "be grounded"\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.copilot_system_prompt() == "be grounded"
    assert config.claude_system_prompt() == ""  # the three are independent tables
    assert config.codex_system_prompt() == ""
    # A non-string is ignored, not stringified (same contract as Claude's/Codex's).
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\n[copilot]\nsystem_prompt = 3\n')
    config.clear_caches()
    assert config.copilot_system_prompt() == ""


def test_gcp_project_and_sa_labels_from_toml(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text(
        '[plugins.gcp-metadata]\nproject = "acme-staging"\n'
        'sa_labels = { app = "app-runtime", box = "log-reader" }\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path, GCP_PROJECT=None)
    assert config.gcp_project() == "acme-staging"
    assert config.gcp_sa_labels() == {"app": "app-runtime", "box": "log-reader"}


# ── machine_host_wall ([machine] host_firewall — the host-side cgroup wall, Linux) ─────────


def test_machine_host_wall_defaults_off(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text('[machine]\nbackend = "lima"\nwall = true\n')
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_HOST_FIREWALL=None)
    assert config.machine_host_wall() is False


def test_machine_host_wall_toml_opt_in_and_env_override(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text("[machine]\nwall = true\nhost_wall = true\n")
    fresh_config(FOLDYARD_REPO=tmp_path, MACHINE_HOST_FIREWALL=None)
    assert config.machine_host_wall() is True
    fresh_config(MACHINE_HOST_WALL="0")
    assert config.machine_host_wall() is False
    fresh_config(MACHINE_HOST_WALL="yes")
    assert config.machine_host_wall() is True


def test_vscode_extensions_read_toml_as_a_list_of_ids(fresh_config, tmp_path):
    # `[vscode] extensions` is the auto-install list `fy code` carries in the attached config. A
    # list of strings, or nothing: a malformed value (a string, a list with a non-string) yields []
    # rather than crashing `fy code` — and never a partial list, which would hide the typo.
    cases = {
        "": [],
        'extensions = ["anthropic.claude-code", "biomejs.biome"]': [
            "anthropic.claude-code",
            "biomejs.biome",
        ],
        'extensions = "anthropic.claude-code"': [],
        'extensions = ["anthropic.claude-code", 7]': [],
    }
    for line, expected in cases.items():
        (tmp_path / "foldyard.toml").write_text(f'[project]\nname = "x"\n[vscode]\n{line}\n')
        fresh_config(FOLDYARD_REPO=tmp_path)
        assert config.vscode_extensions() == expected, line


def test_vscode_settings_read_toml_as_a_table(fresh_config, tmp_path):
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "x"\n[vscode]\n'
        '[vscode.settings]\n"remote.autoForwardPorts" = false\n"github.gitAuthentication" = false\n'
    )
    fresh_config(FOLDYARD_REPO=tmp_path)
    assert config.vscode_settings() == {
        "remote.autoForwardPorts": False,
        "github.gitAuthentication": False,
    }
    # Absent, or not a table → {}.
    for line in ("", 'settings = "nope"'):
        (tmp_path / "foldyard.toml").write_text(f'[project]\nname = "x"\n[vscode]\n{line}\n')
        fresh_config(FOLDYARD_REPO=tmp_path)
        assert config.vscode_settings() == {}, line


@pytest.mark.parametrize(
    ("body", "where"),
    [
        ('"a.b" = 1979-05-27T07:32:00Z', "a.b"),
        ("d = 1979-05-27", "d"),
        ("t = 07:32:00", "t"),
        ("[vscode.settings.nested]\nwhen = 1979-05-27", "nested.when"),
        ("xs = [1, 2, 1979-05-27]", "xs[2]"),
        ("n = nan", "n"),  # TOML floats JSON has no spelling for
        ("i = -inf", "i"),
    ],
)
def test_vscode_settings_refuse_what_json_cannot_carry(fresh_config, tmp_path, body, where):
    # TOML has dates and times, JSON does not — and the settings land in a JSON document, so a
    # datetime used to reach `json.dumps` as a traceback out of `fy code`. Refused at the read,
    # naming the key, before anything is serialised.
    (tmp_path / "foldyard.toml").write_text(f'[project]\nname = "x"\n[vscode.settings]\n{body}\n')
    fresh_config(FOLDYARD_REPO=tmp_path)
    with pytest.raises(SystemExit, match=rf"\[vscode\.settings\] {re.escape(where)}:"):
        config.vscode_settings()


# ── a checkout's TOML swapped for a file that never ends ──────────────────────────────────


@pytest.mark.parametrize("kind", ["fifo", "endless", "device"])
@pytest.mark.parametrize("name", ["foldyard.toml", "foldyard.local.toml"])
def test_a_special_file_for_the_tree_config_reads_as_absent_promptly(tmp_path, special, kind, name):
    # The supervisor, the TUI's cards and every worktree_config read these: a FIFO would block
    # the open, one being written to (a link to /dev/zero, too) read without end. The device
    # link is safe to plant here: the read checks for a regular file before it reads a byte.
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "a"\n')
    special(tmp_path / name, kind)
    expected = {} if name == "foldyard.toml" else {"project": {"name": "a"}}
    assert special.promptly(lambda: config._tree_toml(tmp_path)) == expected


def test_a_tree_config_linked_to_a_regular_file_is_still_read(tmp_path):
    shared = tmp_path / "shared.toml"
    shared.write_text('[project]\nname = "a"\n')
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "foldyard.toml").symlink_to(shared)
    assert config._tree_toml(tmp_path / "repo") == {"project": {"name": "a"}}
