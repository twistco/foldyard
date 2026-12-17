"""stack.py — `foldyard shellenv` (the _common.sh replacement) + ensure_dirs/banner. Golden-ish
output checks on the emitted shell, with main_repo / machine / devmode mocked so nothing
touches git, podman, or the real mode state."""

from __future__ import annotations

import argparse
import copy
import datetime
import json
import logging
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import pytest

from foldyard import config, devmode, machine, stack, supervisor

# Project config the stack reads from foldyard.toml — written into each fake repo so the
# tests are hermetic (don't depend on the real repo's foldyard.toml or where they run).
_FAKE_TOML = """\
[project]
name = "tangible"
prefix = "tangible-podman"
app = "platform-frontend"
compose = ["compose.podman.yml"]
ensure_dirs = ["platform/.db-exports", "platform/.docker/gcs-emulator"]

[ports]
APP_PORT = 3000
SIM_PORT = 4500

# Declares the gcp-metadata namespace (+ project) so the gcp plugin LOADS for this consumer —
# the stack tests exercise its derived mode env (GCP_METADATA_HOST etc.).
[plugins.gcp-metadata]
project = "acme-staging"
"""


@pytest.fixture
def fake_repo(tmp_path, monkeypatch, guest_here):
    main = tmp_path / "repo"
    (main / "dev-stack").mkdir(parents=True)
    (main / "foldyard.toml").write_text(_FAKE_TOML)
    (main / "compose.podman.yml").write_text("services: {}\n")  # a real compose project
    # Point config at the fake repo (FOLDYARD_REPO wins) and re-resolve its caches.
    monkeypatch.setenv("FOLDYARD_REPO", str(main))
    config.clear_caches()
    monkeypatch.setattr(stack, "main_repo", lambda: main)
    # CRITICAL: stack.up() calls supervisor.ensure_background(), which SPAWNS A REAL detached
    # `foldyard host`. Unstubbed, `test_up_*` leaks a background daemon that outlives the test —
    # with the test's tmp FY_PORTS_FILE/FOLDYARD_REPO baked in, so it later reallocates a port band
    # and collides with real projects (observed 2026-07: two leaked daemons squatting :41000/:41100).
    monkeypatch.setattr(supervisor, "ensure_background", lambda *a, **k: None)
    monkeypatch.setattr(supervisor, "await_ready", lambda: True)
    # `stack.up()` runs the host preflight (backend CLI / proxy prereqs) first — not these golden
    # tests' subject, and the test host has no limactl, so neuter it here (test_preflight.py covers
    # the checks; test_up_runs_preflight_before_resolving_the_machine covers the wiring).
    from foldyard import preflight

    monkeypatch.setattr(preflight, "check_or_abort", lambda *a, **k: None)
    monkeypatch.setattr(machine, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(machine, "socket", lambda: "unix:///fake.sock")
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": {"gcp": "off", "github": "off"}})
    # A DEAD socket path, deliberately: inside the dev box unix:///var/run/docker.sock is the
    # machine's LIVE engine socket, and this fixture's project prefix is the REAL stack's name —
    # so any test call that escapes the subprocess mocks (podman-remote is installed in the box
    # and honours CONTAINER_HOST) acts on the real stack. An escaped `podman rm -f` from the
    # reconcile tests deleted the box's entire running dev stack (2026-08). A nonexistent socket
    # makes every escaped engine call fail instead.
    dead_socket = "unix:///nonexistent/fy-tests.sock"
    monkeypatch.setenv("DOCKER_HOST", dead_socket)
    monkeypatch.setenv("CONTAINER_HOST", dead_socket)
    # _podman_build streams build output into <state_dir>/build-<project>.log — keep it in tmp.
    monkeypatch.setenv("FOLDYARD_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("WORKTREE", raising=False)
    monkeypatch.delenv("FOLDYARD_WORKTREES_ROOT", raising=False)
    monkeypatch.delenv("FOLDYARD_COMPOSE_EXTRA", raising=False)
    monkeypatch.delenv("PODMAN_COMPOSE_PROVIDER", raising=False)
    monkeypatch.setattr(stack, "compose_provider_path", lambda: "/fy-venv/bin/podman-compose")
    yield main
    config.clear_caches()


def test_main_repo_shells_out_once_per_process(tmp_path, monkeypatch):
    """main_repo() shells out to git, and the TUI's 1s refresh timer resolves a worktree config
    (→ here) ON THE EVENT LOOP. Uncached, one git call per tick per worktree stalls the whole UI —
    and in the box, where git goes through the index-split shim, a stale index makes each call
    ~3s, so the timer can never finish a tick. That starvation is what made the TUI suite take
    282s and flake 5 modal tests on `NoMatches` (the modal's on_mount racing its own compose).
    Cached, one resolution serves the process; `config.clear_caches()` invalidates it."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, f"{tmp_path}/.git\n", "")

    monkeypatch.setattr(stack, "_run", fake_run)
    config.clear_caches()
    assert stack.main_repo() == tmp_path
    for _ in range(20):  # a TUI tick storm
        stack.main_repo()
    assert len(calls) == 1, f"main_repo shelled out {len(calls)}× — the cache is gone"
    config.clear_caches()  # …but a relocated repo must still re-resolve
    stack.main_repo()
    assert len(calls) == 2


def _worktree(fake_repo: Path, name: str) -> Path:
    """A sibling worktree checkout carrying the fixture's declared compose file — the stack is
    the worktree's, so that is where the file must be."""
    wt = Path(f"{fake_repo}-worktrees") / name
    wt.mkdir(parents=True)
    (wt / "compose.podman.yml").write_text("services: {}\n")
    return wt


def test_shellenv_main_path(fake_repo, capsys):
    rc = stack.shellenv()
    out = capsys.readouterr().out
    assert rc == 0
    assert out.splitlines()[0] == "set -euo pipefail"
    assert any(line.startswith("cd ") for line in out.splitlines())
    assert "export FOLDYARD_CHECKOUT=" in out and str(fake_repo) in out
    # MAIN_REPO is exported (not a plain var) so shell-driven `compose up` subprocesses see it —
    # consumer compose files reference it for resources shared across worktrees (e.g. DB dumps).
    assert f"export MAIN_REPO={fake_repo}\n" in out
    assert "export PODMAN_PROJECT=" in out and "tangible-podman" in out
    assert "export COMPOSE_PROJECT_NAME=" in out
    assert "export DOCKER_HOST=" in out and "unix:///nonexistent/fy-tests.sock" in out
    # podman reads CONTAINER_HOST — same socket, so podman drives the engine everywhere.
    assert "export CONTAINER_HOST=" in out and out.count("unix:///nonexistent/fy-tests.sock") >= 2
    assert "ENGINE=podman" in out  # consumer recipes echo `"$ENGINE" …`
    assert "export PODMAN_COMPOSE_PROVIDER=/fy-venv/bin/podman-compose" in out
    assert "COMPOSE=(podman compose -f " in out and "compose.podman.yml" in out
    assert "dev_vm_banner() {" in out
    assert "ensure_stubs" not in out  # the shim went with the hardcoded GCP stubs it created
    # Main path exports the [ports] bases at offset 0 (APP_PORT=3000, SIM_PORT=4500, …) so they're
    # SET in the compose env — matching the compose `${VAR:-default}` fallbacks, and silencing
    # compose-go's "variable is not set" warning (which fires even on defaulted refs).
    assert "export APP_PORT=3000" in out and "export SIM_PORT=4500" in out


def test_a_compose_provider_arriving_in_the_mode_env_is_refused_too(fake_repo, monkeypatch):
    # The mode env is merged last and can name anything, so the engine's own check has been and gone.
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    monkeypatch.setattr(stack.devmode, "derive_env", lambda _m: {"PODMAN_COMPOSE_PROVIDER": "x"})
    with pytest.raises(stack.config.EngineRefused, match="PODMAN_COMPOSE_PROVIDER"):
        stack.resolve(no_machine=True)


def test_a_compose_provider_is_refused_with_the_client_in_the_vm_too(fake_repo, monkeypatch):
    # The guest never reads this name (it runs foldyard's own), so this refusal is the only one.
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    monkeypatch.setenv("PODMAN_COMPOSE_PROVIDER", "/usr/libexec/docker/docker-compose")
    with pytest.raises(stack.config.EngineRefused, match="PODMAN_COMPOSE_PROVIDER"):
        stack.resolve(no_machine=True)


def test_a_compose_provider_in_the_mode_env_is_refused_in_a_box_too(fake_repo, monkeypatch):
    monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent/s")
    monkeypatch.setattr(stack.devmode, "derive_env", lambda _m: {"PODMAN_COMPOSE_PROVIDER": "x"})
    with pytest.raises(stack.config.EngineRefused, match="PODMAN_COMPOSE_PROVIDER"):
        stack.resolve(no_machine=True)


def test_the_box_keeps_its_docker_config_for_compose(fake_repo, monkeypatch):
    # podman reads logins from $DOCKER_CONFIG/config.json too: `docker login` in a box writes them
    # there, and an in-box build needs them. On your computer the pinned REGISTRY_AUTH_FILE wins.
    monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setenv("DOCKER_CONFIG", "/home/box/.docker-fy")
    assert stack._host_passthrough()["DOCKER_CONFIG"] == "/home/box/.docker-fy"


def test_a_port_named_in_devbox_is_never_exported(fake_repo, capsys):
    # A recipe runs `eval "$(fy shellenv)"`, then perhaps `fy up`: an exported IN_DEVBOX=1 would put
    # that `fy up` on the in-box path, on your computer.
    toml = fake_repo / "foldyard.toml"
    toml.write_text(
        toml.read_text().replace("[ports]\n", "[ports]\nIN_DEVBOX = 1\nDOCKER_HOST = 2\n")
    )
    config.clear_caches()
    assert stack.shellenv() == 0
    out = capsys.readouterr().out
    assert "IN_DEVBOX" not in out and "DOCKER_HOST=2" not in out
    assert "APP_PORT=3000" in out
    assert "IN_DEVBOX" not in stack.resolve().env


def test_a_port_never_overrides_foldyards_own_vars(fake_repo, capsys, monkeypatch):
    # Belt and braces behind the [ports] allow-list: whatever the ports hold, foldyard's own
    # resolved vars win, in the shell `fy shellenv` sets up and in the compose env.
    monkeypatch.setattr(
        stack, "_published_ports", lambda wt: {"MAIN_REPO": "/elsewhere", "APP_PORT": "3000"}
    )
    assert stack.shellenv() == 0
    exports = [ln for ln in capsys.readouterr().out.splitlines() if "MAIN_REPO=" in ln]
    assert exports[-1] == f"export MAIN_REPO={fake_repo}"  # the shell keeps the last one
    assert stack.resolve().env["MAIN_REPO"] == str(fake_repo)


def test_shellenv_preserves_explicit_compose_provider(fake_repo, capsys, monkeypatch):
    monkeypatch.setenv("PODMAN_COMPOSE_PROVIDER", "/custom/podman-compose")
    assert stack.shellenv() == 0
    assert "export PODMAN_COMPOSE_PROVIDER=/custom/podman-compose" in capsys.readouterr().out


def test_shellenv_worktree_path(fake_repo, capsys, monkeypatch):
    wt = _worktree(fake_repo, "feat")
    monkeypatch.setenv("WORKTREE", "feat")
    monkeypatch.setattr(stack, "_offset", lambda name: 7)
    rc = stack.shellenv()
    out = capsys.readouterr().out
    assert rc == 0
    assert "tangible-podman-feat" in out  # namespaced project
    assert "APP_PORT=3007" in out  # 3000 + offset (shlex.quote leaves digits unquoted)
    assert "SIM_PORT=4507" in out
    assert str(wt) in out  # FOLDYARD_CHECKOUT points at the worktree tree
    # COMPOSE names the WORKTREE's file, absolute: the recipe `cd`s to MAIN_REPO, so a relative
    # `-f` there pointed the worktree's stack at main's compose file.
    assert f"-f {wt / 'compose.podman.yml'}" in out


def test_shellenv_without_a_declared_stack_still_emits_the_env(stackless_repo, capsys):
    # A box-only project has nothing to validate: the shim still emits the shared env (the raw
    # recipes need MAIN_REPO/DOCKER_HOST/ports), with a COMPOSE that names no `-f` file.
    assert stack.shellenv() == 0
    out = capsys.readouterr().out
    assert "export FOLDYARD_CHECKOUT=" in out and "COMPOSE=(podman compose)\n" in out


def test_shellenv_worktree_missing_compose_file_aborts(fake_repo, capture_run, capsys, monkeypatch):
    # Declared but not in the worktree (main's copy is): the eval'd `exit 1` + foldyard's own
    # error naming the file and the checkout, before any raw recipe hands the provider the path.
    # And BEFORE _context(): on a host with no preset DOCKER_HOST that would ensure — provision —
    # the machine for a stack that can't run, so neither the machine nor the engine (nor
    # _context's git call) may be touched.
    wt = Path(f"{fake_repo}-worktrees") / "feat"
    wt.mkdir(parents=True)
    monkeypatch.setenv("WORKTREE", "feat")
    monkeypatch.setattr(stack, "_offset", lambda name: 7)
    monkeypatch.delenv("DOCKER_HOST")  # the host path: _docker_host would ensure the machine
    monkeypatch.setattr(stack, "which", lambda name: "/fake/bin/podman")
    ensured: list[tuple] = []
    monkeypatch.setattr(machine, "ensure", lambda *a, **k: ensured.append(a))
    assert stack.shellenv() == 1
    out, err = capsys.readouterr()
    assert "exit 1" in out and "COMPOSE=(" not in out
    assert "compose.podman.yml" in err and str(wt) in err
    assert ensured == [] and capture_run == []


def test_offset_precedence_env_then_pin_then_cksum(fake_repo, monkeypatch):
    # A worktree can be pinned to a fixed SMALL offset via the MAIN checkout's gitignored
    # foldyard.local.toml [worktree-offsets] — e.g. to land its app on a host port some external
    # service's allowlist accepts. Precedence: WT_OFFSET env > pin > cksum.
    monkeypatch.delenv("WT_OFFSET", raising=False)
    assert 1 <= stack._offset("feat") <= 89  # no pin → deterministic cksum default
    (fake_repo / "foldyard.local.toml").write_text("[worktree-offsets]\nfeat = 2\n")
    assert stack._offset("feat") == 2  # the pin wins over cksum
    assert 1 <= stack._offset("other-wt") <= 89  # an unpinned worktree still uses cksum
    monkeypatch.setenv("WT_OFFSET", "7")
    assert stack._offset("feat") == 7  # explicit env still wins over the pin


@pytest.mark.parametrize("pin", ["0", "-3", "90", "5000", "true", '"2"'])
def test_an_offset_pin_outside_the_worktree_band_is_ignored(fake_repo, monkeypatch, pin):
    # 0 is main's own ports; past 89 walks into the next port band — another worktree's (or
    # another project's) host ports, daemon listeners included. Out of range ⇒ the cksum default.
    monkeypatch.delenv("WT_OFFSET", raising=False)
    (fake_repo / "foldyard.local.toml").write_text(f"[worktree-offsets]\nfeat = {pin}\n")
    assert stack._pinned_offset("feat") is None
    assert 1 <= stack._offset("feat") <= 89


def test_shellenv_worktree_inferred_from_cwd(fake_repo, capsys, monkeypatch):
    # No WORKTREE env, but cwd is inside a sibling worktree → infer its name (so `cd`-ing into a
    # worktree means its verbs Just Work without the WORKTREE= prefix).
    wt = _worktree(fake_repo, "feat")
    (wt / "platform").mkdir()
    monkeypatch.setattr(stack, "_offset", lambda name: 7)
    monkeypatch.chdir(wt / "platform")  # a nested dir under the worktree, not just its root
    rc = stack.shellenv()
    out = capsys.readouterr().out
    assert rc == 0
    assert "tangible-podman-feat" in out  # namespaced project, inferred from cwd
    assert "APP_PORT=3007" in out
    assert str(wt) in out


def test_shellenv_explicit_env_overrides_cwd(fake_repo, capsys, monkeypatch):
    # An explicit WORKTREE wins even when cwd sits in a different worktree.
    _worktree(fake_repo, "other")
    elsewhere = _worktree(fake_repo, "feat")
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("WORKTREE", "other")
    monkeypatch.setattr(stack, "_offset", lambda name: 7)
    rc = stack.shellenv()
    out = capsys.readouterr().out
    assert rc == 0
    assert "tangible-podman-other" in out  # env wins over the cwd's 'feat'


def test_shellenv_main_cwd_outside_worktrees_root(fake_repo, capsys, monkeypatch):
    # Standing in the main checkout (a sibling of, not under, the worktrees root) → main path,
    # exactly as if no worktree were involved: no port offsets, checkout is the main repo.
    monkeypatch.chdir(fake_repo)
    rc = stack.shellenv()
    out = capsys.readouterr().out
    assert rc == 0
    assert "export PODMAN_PROJECT=tangible-podman\n" in out  # no -<worktree> suffix
    assert f"export FOLDYARD_CHECKOUT={fake_repo}\n" in out
    assert "export APP_PORT=3000" in out  # main path → [ports] bases at offset 0 (no per-wt offset)


def test_shellenv_worktree_missing_aborts(fake_repo, capsys, monkeypatch):
    monkeypatch.setenv("WORKTREE", "ghost")
    rc = stack.shellenv()
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out.strip() == "exit 1"  # the recipe's eval runs this → aborts
    assert "no worktree" in captured.err


def test_shellenv_no_machine_omits_docker_host(fake_repo, capsys, monkeypatch):
    # Even with a machine whose socket is known (fake_repo's): shellenv's output is eval'd into a
    # recipe's shell, and every `fy` that shell runs next would read an exported DOCKER_HOST as
    # preset — someone else's socket — and skip `machine.ensure` (start, provisioning, the wall).
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    rc = stack.shellenv(no_machine=True)
    out = capsys.readouterr().out
    assert rc == 0 and "DOCKER_HOST" not in out and "CONTAINER_HOST" not in out


def _never_ensure(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("resolve(no_machine=True) ensured the machine")

    monkeypatch.setattr(machine, "ensure", refuse)


def test_resolve_no_machine_reaches_an_existing_machines_socket(fake_repo, monkeypatch):
    # The supervisor's posture reconcile, the stack scope, worktree init and `fy open` resolve
    # with no_machine=True and make their OWN engine calls with the env. Lima registers no podman
    # connection (podman machine does), so without the socket they asked the host's own store:
    # a running stack read as down and a mode flip never re-rendered it. Derived read-only.
    monkeypatch.delenv("DOCKER_HOST")
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    _never_ensure(monkeypatch)
    env = stack.resolve(no_machine=True).env
    assert env["DOCKER_HOST"] == env["CONTAINER_HOST"] == "unix:///fake.sock"


@pytest.mark.parametrize("sock", ["", "unix://", RuntimeError("no machine")])
def test_resolve_no_machine_without_a_machine_names_no_socket(fake_repo, monkeypatch, sock):
    # No machine yet: Lima's socket() is "", podman's a bare "unix://" (its inspect failed), or
    # the backend can't answer at all — never an empty DOCKER_HOST, never a provisioned VM.
    monkeypatch.delenv("DOCKER_HOST")
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    _never_ensure(monkeypatch)

    def socket():
        if isinstance(sock, Exception):
            raise sock
        return sock

    monkeypatch.setattr(machine, "socket", socket)
    env = stack.resolve(no_machine=True).env
    assert "DOCKER_HOST" not in env and "CONTAINER_HOST" not in env


def test_resolve_no_machine_in_box_never_asks_the_backend(fake_repo, monkeypatch):
    # In a box there is no VM to ask — the engine is whatever the box was given, or nothing.
    monkeypatch.delenv("DOCKER_HOST")
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    monkeypatch.setenv("IN_DEVBOX", "1")
    _never_ensure(monkeypatch)
    monkeypatch.setattr(machine, "socket", lambda: pytest.fail("asked the machine backend"))
    env = stack.resolve(no_machine=True).env
    assert "DOCKER_HOST" not in env


def test_shellenv_emits_mode_env(fake_repo, capsys, monkeypatch):
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": {"gcp": "logs", "github": "off"}})
    stack.shellenv()
    out = capsys.readouterr().out
    # emitted as ${K:-v} so an explicit env var still wins
    assert 'export GCP_METADATA_HOST="${GCP_METADATA_HOST:-metadata-emulator:80}"' in out
    assert 'export COMPOSE_PROFILES="${COMPOSE_PROFILES:-metadata}"' in out


# ── the shared .git/config: written once per checkout, never per invocation (issue #6) ──
#
# `.git/config` is on the virtiofs mount and rewritten by git's lock→rename protocol, which is
# not atomic across kernels (ADR-0021's index race). foldyard was the file's most frequent
# writer — `core.fileMode=false` on EVERY shellenv/resolve, from BOTH kernels — and a lost
# update once left a consumer's config as the 25-byte `[core] fileMode = false`. The pin must
# stay in the FILE (a host GUI's bundled git — Fork's own 2.50 — reads neither shellenv nor the
# box shim), so the fix is read-first: git rewrites the file even for an unchanged value.


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def real_repo(tmp_path):
    repo = tmp_path / "real"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", "git@example.com:acme/app.git")
    return repo


def test_pin_filemode_writes_once_and_keeps_the_rest_of_the_config(real_repo):
    stack.pin_filemode(real_repo)
    assert _git(real_repo, "config", "--get", "core.fileMode") == "false"
    assert _git(real_repo, "remote", "get-url", "origin") == "git@example.com:acme/app.git"


def test_pin_filemode_does_not_rewrite_an_already_pinned_config(real_repo):
    _git(real_repo, "config", "core.fileMode", "false")
    cfg = real_repo / ".git" / "config"
    before = cfg.stat()
    stack.pin_filemode(real_repo)
    after = cfg.stat()
    # A `git config` write replaces the file (lock → rename), so the inode changes — the
    # original still exists while the replacement is created. Same inode ⇒ no write happened.
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_pin_filemode_still_writes_when_pinned_to_true(real_repo):
    _git(real_repo, "config", "core.fileMode", "true")
    stack.pin_filemode(real_repo)
    assert _git(real_repo, "config", "--get", "core.fileMode") == "false"


def test_pin_filemode_reads_the_repo_local_value_only(real_repo, monkeypatch, tmp_path):
    # A global `core.fileMode=false` (a host operator's own dotfiles) must not skip the write:
    # the box's git has no such global, so the SHARED file is the only place both sides agree.
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[core]\n\tfileMode = false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    stack.pin_filemode(real_repo)
    assert _git(real_repo, "config", "--local", "--get", "core.fileMode") == "false"


def test_pin_filemode_cannot_hang_on_a_fifo_the_config_includes(
    real_repo, monkeypatch, fifos, capsys
):
    # `.git/config` is the box's to write, and git blocks on a FIFO it includes — this runs for
    # every stack verb. Bounded, and failing safe: no write it couldn't read first, said.

    monkeypatch.setattr(stack, "_PIN_FILEMODE_TIMEOUT", 1)
    _git(real_repo, "config", "include.path", str(fifos.plant(real_repo / ".git" / "planted.cfg")))
    returned, _ = fifos.returns_within(10, lambda: stack.pin_filemode(real_repo))
    assert returned
    assert "core.fileMode" in capsys.readouterr().err


def test_finding_main_cannot_hang_on_a_fifo_the_config_includes(
    real_repo, monkeypatch, fifos, capsys
):
    # Every verb finds main through git first, in a `.git/config` the box can write: on your
    # computer that is bounded too, read as "no repository there", and said.
    monkeypatch.setattr(stack, "_FIND_MAIN_TIMEOUT", 1)
    monkeypatch.setattr(config, "in_box", lambda: False)
    _git(real_repo, "config", "include.path", str(fifos.plant(real_repo / ".git" / "planted.cfg")))
    monkeypatch.chdir(real_repo)
    stack.main_checkout_of.cache_clear()
    returned, found = fifos.returns_within(10, stack.find_main_repo)
    assert returned and found is None
    returned, found = fifos.returns_within(10, lambda: stack.main_checkout_of(real_repo))
    assert returned and found is None
    assert "git didn't answer within 1s" in capsys.readouterr().err
    stack.main_checkout_of.cache_clear()


def test_context_pins_filemode_through_the_helper(fake_repo, monkeypatch):
    seen: list[Path] = []
    monkeypatch.setattr(stack, "pin_filemode", lambda main: seen.append(main))
    stack._context(no_machine=True)
    assert seen == [stack.main_repo()]


def test_ensure_dirs_creates_declared_dirs_only(tmp_path, monkeypatch):
    """`fy up` pre-creates what the consumer DECLARES ([project].ensure_dirs) and nothing
    else — no hardcoded `.stubs/` GCP credential files."""
    (tmp_path / "foldyard.toml").write_text(
        '[project]\nname = "p"\nensure_dirs = ["platform/.db-exports", "platform/.docker/gcs-emulator"]\n'
    )
    monkeypatch.setenv("FOLDYARD_REPO", str(tmp_path))
    config.clear_caches()
    stack._ensure_dirs(tmp_path)
    assert (tmp_path / "platform/.db-exports").is_dir()
    assert (tmp_path / "platform/.docker/gcs-emulator").is_dir()
    assert not (tmp_path / ".stubs").exists()  # nothing undeclared
    config.clear_caches()


def test_ensure_dirs_writes_nothing_undeclared(tmp_path, monkeypatch):
    """A consumer with no ensure_dirs gets no files at all — the old hardcoded
    `<dev_vm_dir>/.stubs/` (a Tangible-specific leftover) is gone."""
    (tmp_path / "foldyard.toml").write_text('[project]\nname = "p"\n')
    monkeypatch.setenv("FOLDYARD_REPO", str(tmp_path))
    config.clear_caches()
    stack._ensure_dirs(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["foldyard.toml"]
    config.clear_caches()


def test_banner_reads_env(capsys, monkeypatch):
    monkeypatch.setenv("PODMAN_PROJECT", "proj")
    monkeypatch.setenv("FOLDYARD_CHECKOUT", "/r")
    monkeypatch.setenv("DOCKER_HOST", "unix:///s")
    monkeypatch.setenv("FOLDYARD_ENV_OVERRIDE", "/e")
    stack.banner()
    out = capsys.readouterr().out
    assert "PODMAN_PROJECT=proj" in out and "/r" in out and "unix:///s" in out and "/e" in out


# ── engine verbs: golden command sequences (engine mocked) ─────────────────────────────


class _FakeProc:
    returncode = 0
    stdout = ""
    stderr = ""


@pytest.fixture(autouse=True)
def relayed_through_run(monkeypatch):
    """A relayed run (``guestcompose.stream_here``: the compose verbs a person watches) answered
    by whatever ``subprocess.run`` stand-in the test installed, looked up when it is asked: the
    golden tests pin command shapes, and a relay never spawns. The relay's own tests replace this
    stand-in with theirs."""
    from foldyard import guestcompose

    def stream_here(cmd, env, cwd=None, on_spawn=None, **_):
        return stack.subprocess.run(cmd, env=env, cwd=cwd).returncode

    monkeypatch.setattr(guestcompose, "stream_here", stream_here)


@pytest.fixture
def capture_run(monkeypatch):
    """Record every subprocess.run command and return success, so verbs run without a real
    engine. Returns the (mutated-in-place) list of all recorded commands."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    return calls


def _composes(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if "compose" in c]


def test_ps_runs_compose_ps(fake_repo, capture_run):
    assert stack.ps() == 0
    last = _composes(capture_run)[-1]
    assert last[-1] == "ps"
    assert "-f" in last and any("compose.podman.yml" in x for x in last)


def test_teardown_verbs_do_not_provision_a_missing_machine(
    fake_repo, capture_run, monkeypatch, capsys
):
    # `fy down` after the machine was deleted must NOT start downloading a VM image: the
    # read/teardown verbs short-circuit instead of letting resolve() ensure the machine.
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(
        machine, "not_running_reason", lambda: "podman machine 'tangible' does not exist"
    )
    ensured: list = []
    monkeypatch.setattr(machine, "ensure", lambda *a, **k: ensured.append(a))
    assert stack.down() == 0
    assert stack.ps() == 0
    assert stack.logs([]) == 0
    assert stack.nuke() == 0
    assert capture_run == [] and ensured == []  # no compose, no machine create/start
    err = capsys.readouterr().err
    assert "nothing to stop" in err and "nothing to nuke" in err


def test_verbs_that_need_a_running_stack_do_not_boot_a_stopped_machine(
    fake_repo, capture_run, monkeypatch, capsys
):
    # `fy shell` execs into a running app and the supervisor's heal restarts running services —
    # a stopped VM holds neither, so neither may ensure it (the heal runs HEADLESS on the host).
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(machine, "not_running_reason", lambda: "lima machine 'x' is stopped")
    ensured: list = []
    monkeypatch.setattr(machine, "ensure", lambda *a, **k: ensured.append(a))
    assert stack.shell() == 1
    assert stack.recreate_services(["api"]) == (
        False,
        "lima machine 'x' is stopped — nothing to recreate",
    )
    assert capture_run == [] and ensured == []
    assert "nothing to exec into" in capsys.readouterr().err


def test_engine_reachable_trusts_an_inherited_docker_host(fake_repo, monkeypatch):
    # In the box / CI, DOCKER_HOST is preset — the gate must not consult the machine at all.
    monkeypatch.setattr(machine, "not_running_reason", lambda: "should not be called")
    assert stack.engine_reachable("stop") is True


def test_engine_reachable_names_the_verb_that_starts_it(fake_repo, monkeypatch, capsys):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(machine, "not_running_reason", lambda: "lima machine 'x' is stopped")
    assert stack.engine_reachable("attach to", "fy box up") is False
    assert "nothing to attach to. `fy box up` creates/starts it." in capsys.readouterr().err


def test_down_runs_compose_down(fake_repo, capture_run):
    assert stack.down() == 0
    # --remove-orphans reaps profile-gated leftovers (e.g. the metadata emulator) on posture switch.
    assert _composes(capture_run)[-1][-2:] == ["down", "--remove-orphans"]


@pytest.fixture
def foreign_stack(monkeypatch):
    """An engine where the project runs TWO containers: `bbb` visible to the active provider
    (it matches the signature-label filter) and `aaa` created by a DIFFERENT compose provider
    (project label only) — the state a provider switch leaves behind. Records every command."""
    import types

    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        # The sweep's probes are direct-engine `<engine> ps -a --filter …` (compose verbs have
        # "compose" at cmd[1] and never match). The signature-filtered probe sees only `bbb`.
        if len(cmd) >= 2 and cmd[1] == "ps" and "-a" in cmd:
            signature = any(
                f.startswith("label=io.podman.compose.project=")
                or f == "label=com.docker.compose.config-hash"
                for f in cmd
            )
            out = "bbb app\n" if signature else "aaa postgres\nbbb app\n"
            return types.SimpleNamespace(returncode=0, stdout=out, stderr="")
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    return calls


def test_up_sweeps_foreign_provider_containers_before_starting(fake_repo, foreign_stack):
    # A stack created by the PREVIOUS compose provider (docker-compose) is invisible to the
    # bundled podman-compose — without the sweep, `up` dies on "name already in use" + pod
    # membership errors instead of reconciling. The foreign container is removed; the native
    # one is left for compose itself.
    assert stack.up() == 0
    rm = next(c for c in foreign_stack if c[:3] == ["podman", "rm", "-f"])
    assert rm[3:] == ["aaa"]
    up_idx = next(i for i, c in enumerate(foreign_stack) if "compose" in c and "up" in c)
    assert foreign_stack.index(rm) < up_idx
    # The native probe keyed on podman-compose's OWN project label (docker-compose never writes it).
    assert any(
        len(c) >= 2 and c[1] == "ps" and "label=io.podman.compose.project=tangible-podman" in c
        for c in foreign_stack
    )


def test_up_leaves_an_all_native_stack_alone(fake_repo, capture_run):
    # capture_run answers the sweep probes with EMPTY output — nothing foreign, nothing removed.
    assert stack.up() == 0
    assert not any(c[:2] == ["podman", "rm"] for c in capture_run)


def test_up_runs_preflight_before_resolving_the_machine(fake_repo, capture_run, monkeypatch):
    # `fy up` must consult the preflight BEFORE resolve() ensures the machine — that gate is what
    # stops an unmet prerequisite (e.g. the default lima backend with no limactl) from reaching
    # engine resolution, where an unset DOCKER_HOST/CONTAINER_HOST silently falls back to the
    # host's own podman socket. Mirrors test_box.test_up_runs_preflight_before_assembling.
    from foldyard import preflight

    def boom(context):
        assert context == "fy up"
        raise SystemExit(1)

    monkeypatch.setattr(preflight, "check_or_abort", boom)
    with pytest.raises(SystemExit):
        stack.up()
    assert capture_run == []  # aborted before any engine command


def test_down_sweeps_foreign_provider_containers(fake_repo, foreign_stack):
    # `down` is as blind as `up`: without the sweep a foreign-provider stack survives it wholesale.
    assert stack.down() == 0
    rm = next(c for c in foreign_stack if c[:3] == ["podman", "rm", "-f"])
    assert rm[3:] == ["aaa"]
    assert any("compose" in c and "down" in c for c in foreign_stack)


@pytest.fixture
def running_services(monkeypatch):
    """What the engine reports running, for the heal's filter — mutate the set in the test."""
    running = {"queue-worker", "graph-api"}
    monkeypatch.setattr(stack, "_running_services", lambda ctx, deadline=None: running)
    monkeypatch.setattr(
        stack,
        "_rendered_services",
        lambda ctx, extra_profiles=None, deadline=None: running | {"postgres", "app"},
    )
    return running


@pytest.fixture
def crashed_services(monkeypatch):
    """What the engine reports as having crashed (exited non-zero on its own) — mutate the set."""
    crashed: set[str] = set()
    monkeypatch.setattr(stack, "_crashed_services", lambda ctx, deadline=None: crashed)
    return crashed


def test_recreate_services_never_claims_a_service_the_render_leaves_out(
    fake_repo, capture_run, running_services, monkeypatch
):
    # Seen live: podman-compose skips a named service outside the rendered profiles and exits 0,
    # so the heal logged "recreated e2e-app" having touched nothing. Only the render's services
    # are named; one it lacks fails the heal loudly instead.
    running_services.add("e2e-app")
    monkeypatch.setattr(
        stack,
        "_rendered_services",
        lambda ctx, extra_profiles=None, deadline=None: {"queue-worker"},
    )
    ok, summary = stack.recreate_services(["queue-worker", "e2e-app"])
    assert ok is False
    assert summary == ("recreated queue-worker; not in the rendered config, NOT recreated: e2e-app")
    assert _composes(capture_run)[-1][-1] == "queue-worker"


def test_recreate_services_force_recreates_on_the_current_posture(
    fake_repo, capture_run, running_services
):
    # The capability-heal resnapshot action (#33): `compose restart` reboots the EXISTING
    # container with its create-time env, cementing whatever posture it was created under — so
    # the heal recreates the named services from the current -f list instead. Headless: never
    # builds, never drags dependencies up, output captured, never raises.
    ok, summary = stack.recreate_services(["queue-worker", "graph-api"])
    assert ok is True and summary == "recreated queue-worker, graph-api"
    last = _composes(capture_run)[-1]
    assert last[-7:] == [
        "up",
        "-d",
        "--no-build",
        "--force-recreate",
        "--no-deps",
        "queue-worker",
        "graph-api",
    ]
    assert "restart" not in last
    assert "-f" in last and any("compose.podman.yml" in x for x in last)


def test_recreate_services_leaves_services_that_are_not_running_alone(
    fake_repo, capture_run, running_services
):
    # A heal refreshes what runs; it never STARTS anything. An explicitly named service is created
    # by `up` even when it never ran (and under docker compose its inactive profile is enabled for
    # it), and with --no-deps its dependencies would not come up either.
    ok, summary = stack.recreate_services(["queue-worker", "asset-tape-extract"])
    assert ok is True
    assert summary == "recreated queue-worker; not running, left alone: asset-tape-extract"
    last = _composes(capture_run)[-1]
    assert last[-1] == "queue-worker" and "asset-tape-extract" not in last


def test_recreate_services_brings_back_a_service_that_crashed_for_want_of_the_credential(
    fake_repo, capture_run, running_services, crashed_services
):
    # Seen live: `app` fetches its secrets once at boot, exited 1 with the gcp chain lapsed, and
    # the heal that followed `just gcp-elevate` skipped it as "not running" — the operator had to
    # `fy up` by hand. A container that exited non-zero on its own was started and wanted; the
    # heal is what it was waiting for. It still never starts a service that never ran.
    crashed_services.add("app")
    ok, summary = stack.recreate_services(["queue-worker", "app", "asset-tape-extract"])
    assert ok is True
    assert summary == (
        "recreated queue-worker, app (had crashed); not running, left alone: asset-tape-extract"
    )
    last = _composes(capture_run)[-1]
    assert last[-3:] == ["--no-deps", "queue-worker", "app"]


def test_recreate_services_brings_back_a_crashed_service_with_nothing_running(
    fake_repo, capture_run, running_services, crashed_services
):
    running_services.clear()
    crashed_services.add("app")
    assert stack.recreate_services(["app"]) == (True, "recreated app (had crashed)")
    assert _composes(capture_run)[-1][-1] == "app"


def test_recreate_services_with_nothing_running_runs_no_compose(
    fake_repo, capture_run, running_services
):
    running_services.clear()
    assert stack.recreate_services(["queue-worker"]) == (
        True,
        "none of queue-worker running — nothing to recreate",
    )
    assert not any("up" in c for c in _composes(capture_run))


def test_recreate_services_refuses_when_it_cannot_see_what_runs(
    fake_repo, capture_run, monkeypatch
):
    # Fail-safe: an unreadable engine must not turn into "recreate everything named".
    monkeypatch.setattr(stack, "_running_services", lambda ctx, deadline=None: None)
    ok, summary = stack.recreate_services(["queue-worker"])
    assert ok is False and "couldn't list running services" in summary
    assert not any("up" in c for c in _composes(capture_run))


def test_recreate_services_bounds_every_compose_call_by_one_deadline(fake_repo, monkeypatch):
    # The heal runs on a supervisor worker whose in-flight key clears only when this returns, so
    # the probes BEFORE the up (what runs, what renders) must be bounded too, and by the same
    # budget — not each by a fresh one.
    import types

    timeouts: list[float | None] = []

    def fake_run(cmd, **kw):
        timeouts.append(kw.get("timeout"))
        out = ""
        if "ps" in cmd:
            out = '{"Service":"queue-worker"}\n'
        if cmd[-1] == "--services":
            out = "queue-worker\n"
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(stack, "_run", fake_run)
    ok, _ = stack.recreate_services(["queue-worker"], timeout=30.0)
    assert ok is True
    assert len(timeouts) >= 3  # ps (the extras probe runs its own), the render, the up
    assert all(t is not None and 0 < t <= 30.0 for t in timeouts), timeouts


def test_recreate_services_spans_running_extra_profiles(
    fake_repo, capture_run, monkeypatch, running_services
):
    # Resnapshot services are typically profile-gated workers (`data`); a provider that drops a
    # service outside the requested profiles would otherwise make the heal a silent no-op.
    monkeypatch.setattr(
        stack, "_running_extra_profiles", lambda ctx, deadline=None, also=(): ["data"]
    )
    ok, _ = stack.recreate_services(["queue-worker"])
    last = _composes(capture_run)[-1]
    assert ok is True
    assert last[last.index("--profile") + 1] == "data" and last.index("--profile") < last.index(
        "up"
    )


def test_recreate_services_spans_the_profiles_of_the_crashed_services_it_brings_back(
    fake_repo, capture_run, monkeypatch, running_services, crashed_services
):
    # A profile-gated worker that crashed while nothing else in its profile runs: discovery from
    # RUNNING services alone leaves the profile out, so the render drops the very service the
    # heal is reviving. Only the crashed services it brings back are spanned — not every crash.
    crashed_services.update({"app", "unlisted"})
    seen: list[set[str]] = []

    def extras(ctx, deadline=None, also=()):
        seen.append(set(also))
        return ["data"]

    monkeypatch.setattr(stack, "_running_extra_profiles", extras)
    ok, _ = stack.recreate_services(["queue-worker", "app"])
    assert ok is True
    assert seen == [{"app"}]


def test_recreate_services_reports_failure_instead_of_raising(fake_repo, monkeypatch):
    def _boom(cmd, **kw):
        raise OSError("engine gone")

    monkeypatch.setattr(stack.subprocess, "run", _boom)
    ok, summary = stack.recreate_services(["queue-worker"])
    assert ok is False and "engine gone" in summary


def test_logs_follows_with_service(fake_repo, capture_run):
    # `--tail`, never `-n`: docker compose reads `-n` as --tail, but podman-compose reads it as
    # the value-less --names, so `-n 50` made "50" a service name there (see the argv contract
    # tests at the end of this file).
    stack.logs(["postgres"])
    assert _composes(capture_run)[-1][-6:] == [
        "logs", "-f", "--tail", "50", "--timestamps", "postgres"
    ]  # fmt: skip
    stack.logs(["postgres"], timestamps=False)
    assert _composes(capture_run)[-1][-5:] == ["logs", "-f", "--tail", "50", "postgres"]


def test_shell_execs_app_bash_in_the_box(fake_repo, capture_run, monkeypatch):
    # On your computer `fy shell` is the engine's own exec (test_guestcompose.py).
    monkeypatch.setattr(config, "in_box", lambda: True)
    stack.shell()
    assert _composes(capture_run)[-1][-3:] == ["exec", "platform-frontend", "bash"]


def test_up_builds_then_ps(fake_repo, capture_run):
    assert stack.up() == 0
    composes = _composes(capture_run)
    # podman engine (pinned): resolve the build graph (`compose config`) + build
    # natively, THEN `up --no-build` (never the classic-builder provider). The fixture's empty
    # compose has no build services, so the up just starts pulled images.
    assert any(c[-1] == "config" for c in composes)  # build-graph resolution
    up_idx = next(i for i, c in enumerate(composes) if "up" in c)
    assert composes[up_idx][-3:] == ["up", "-d", "--no-build"]
    assert "--profile" not in composes[up_idx]  # no running extras → env-driven profiles alone
    assert composes[-1][-1] == "ps"


def _run_returning(monkeypatch, config_yaml: str):
    """Record subprocess.run commands; answer the normalized `compose config` probe with
    ``config_yaml`` (JSON is valid YAML) and everything else with success."""
    import types

    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if "config" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=config_yaml, stderr="")
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    return calls


def test_up_podman_builds_additional_contexts_natively(fake_repo, monkeypatch):
    # The core fix: on the podman engine a service with compose `additional_contexts` is built with
    # native `podman build --build-context` (buildah) — NOT `compose --build`, which podman forces
    # onto the classic builder that rejects additional contexts. Tag = `<project>_<service>` so the
    # subsequent `up --no-build` reuses it.
    cfg = json.dumps(
        {
            "services": {
                "queue-worker": {
                    "build": {
                        "context": "/repo/data",
                        "dockerfile": "Dockerfile",
                        "target": "base",
                        "args": {"FOO": "bar"},
                        "additional_contexts": {"shared": "/repo/data"},
                    }
                },
                "postgres": {"image": "docker.io/pgvector"},  # image-only → never built
            }
        }
    )
    calls = _run_returning(monkeypatch, cfg)
    assert stack.up() == 0
    builds = [c for c in calls if len(c) >= 2 and c[1] == "build"]
    assert len(builds) == 1  # only the build service, not the image-only postgres
    b = builds[0]
    assert b[0] == "podman"  # native buildah, not `compose build`
    assert b[:4] == ["podman", "build", "-t", "tangible-podman_queue-worker"]
    assert "--build-context" in b and "shared=/repo/data" in b
    assert b[b.index("--target") + 1] == "base"
    assert "FOO=bar" in b
    assert b[-1] == "/repo/data"  # context is the final positional arg
    assert b[b.index("-f") + 1] == "/repo/data/Dockerfile"  # dockerfile resolved onto context
    # up must NOT rebuild via the provider.
    up = next(c for c in calls if "compose" in c and "up" in c)
    assert up[-1] == "--no-build"


def test_podman_builds_services_concurrently(fake_repo, monkeypatch):
    import threading
    import types

    cfg = json.dumps(
        {
            "services": {
                "svc-a": {"build": {"context": "/repo/a"}},
                "svc-b": {"build": {"context": "/repo/b"}},
            }
        }
    )
    rendezvous = threading.Barrier(2)
    built: list[str] = []

    def fake_run(cmd, **kw):
        if "config" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=cfg, stderr="")
        if len(cmd) >= 2 and cmd[1] == "build":
            built.append(cmd[-1])
            rendezvous.wait(timeout=2)  # a sequential implementation times out here
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.build([]) == 0
    assert set(built) == {"/repo/a", "/repo/b"}


def test_podman_build_deduplicates_identical_specs_and_tags_each_service(fake_repo, monkeypatch):
    cfg = json.dumps(
        {
            "services": {
                "svc-a": {"build": {"context": "/repo/shared", "target": "base"}},
                "svc-b": {"build": {"context": "/repo/shared", "target": "base"}},
            }
        }
    )
    calls = _run_returning(monkeypatch, cfg)

    assert stack.build([]) == 0
    builds = [c for c in calls if len(c) >= 2 and c[1] == "build"]
    tags = [c for c in calls if len(c) >= 2 and c[1] == "tag"]
    assert len(builds) == 1
    assert builds[0][3] == "tangible-podman_svc-a"
    assert tags == [["podman", "tag", "tangible-podman_svc-a", "tangible-podman_svc-b"]]


def test_podman_build_splits_identical_specs_with_distinct_platforms(fake_repo, monkeypatch):
    # Two services share one normalized build mapping but declare different service-level
    # `platform` targets (no build.platforms): they must NOT share a build — each gets its own
    # `podman build --platform <target>`, and no alias tag crosses architectures.
    cfg = json.dumps(
        {
            "services": {
                "svc-amd": {
                    "platform": "linux/amd64",
                    "build": {"context": "/repo/shared", "target": "base"},
                },
                "svc-arm": {
                    "platform": "linux/arm64",
                    "build": {"context": "/repo/shared", "target": "base"},
                },
            }
        }
    )
    calls = _run_returning(monkeypatch, cfg)

    assert stack.build([]) == 0
    builds = [c for c in calls if len(c) >= 2 and c[1] == "build"]
    assert len(builds) == 2
    assert not [c for c in calls if len(c) >= 2 and c[1] == "tag"]
    platforms = {c[3]: c[c.index("--platform") + 1] for c in builds}
    assert platforms == {
        "tangible-podman_svc-amd": "linux/amd64",
        "tangible-podman_svc-arm": "linux/arm64",
    }


def test_podman_build_redacts_build_arg_values_in_echo_and_log(fake_repo, monkeypatch, capsys):
    # Resolved build args can carry secrets. The argv handed to the engine keeps the real value;
    # the echoed `+ podman build …` line and the persistent build log both show `K=<redacted>`.
    cfg = json.dumps(
        {
            "services": {
                "app": {
                    "build": {
                        "context": "/repo/app",
                        "args": {"NPM_TOKEN": "sekret-sentinel", "PLAIN": None},
                    }
                }
            }
        }
    )
    calls = _run_returning(monkeypatch, cfg)

    assert stack.build([]) == 0
    build = next(c for c in calls if len(c) >= 2 and c[1] == "build")
    assert "NPM_TOKEN=sekret-sentinel" in build  # the real build still gets the value
    err = capsys.readouterr().err
    log_text = (config.state_dir() / "build-tangible-podman.log").read_text()
    for surface in (err, log_text):
        assert "sekret-sentinel" not in surface
        assert "NPM_TOKEN=<redacted>" in surface
        assert "PLAIN" in surface  # a valueless (env-passthrough) arg has nothing to redact


def test_a_build_line_the_render_shaped_reaches_you_inert(fake_repo, monkeypatch, capsys):
    # The render is the guest's answer over the box's compose files: its contexts, targets, args and
    # image names are the box's to choose, and the echoed `+ podman build …` line carries them.
    shaped = "x\x1b]52;c;ZXZpbA==\x07\x1b[2J"
    cfg = json.dumps(
        {
            "services": {
                "app": {"build": {"context": f"/repo/{shaped}", "target": shaped}},
                "worker": {
                    "build": {"context": f"/repo/{shaped}", "target": shaped},
                    "image": f"w{shaped}",
                },
            }
        }
    )
    _run_returning(monkeypatch, cfg)
    assert stack.build([]) == 0
    err = capsys.readouterr().err
    assert "podman build" in err and "podman tag" in err
    assert "\x1b" not in err


def test_walled_stack_build_is_a_trusted_build(fake_repo, monkeypatch):
    # Same concession as `fy box build` (ADR-0029's amendment): a stack image build has no proxy
    # CA either, so it reaches the proxy with the build marker — tunnelled, still walled. Before
    # the service's own args, so a service that sets a proxy arg wins.
    from foldyard.plugins import proxy

    monkeypatch.setattr(config, "machine_wall", lambda: True)
    cfg = json.dumps(
        {"services": {"app": {"build": {"context": "/repo/app", "args": {"HTTPS_PROXY": "mine"}}}}}
    )
    calls = _run_returning(monkeypatch, cfg)
    assert stack.build([]) == 0
    build = next(c for c in calls if len(c) >= 2 and c[1] == "build")
    args = [build[i + 1] for i, tok in enumerate(build) if tok == "--build-arg"]
    marker = f"http://{proxy.BUILD_TUNNEL_USER}:"
    assert any(a.startswith(f"https_proxy={marker}") for a in args)
    assert any(a.startswith(f"HTTPS_PROXY={marker}") for a in args)
    assert f"https_proxy={proxy.build_proxy_url()}" not in args  # a secret, not the bare marker
    assert args[-1] == "HTTPS_PROXY=mine"


def test_unwalled_stack_build_gets_no_proxy_args(fake_repo, monkeypatch):
    monkeypatch.setattr(config, "machine_wall", lambda: False)
    calls = _run_returning(
        monkeypatch, json.dumps({"services": {"app": {"build": {"context": "/a"}}}})
    )
    assert stack.build([]) == 0
    build = next(c for c in calls if len(c) >= 2 and c[1] == "build")
    assert "--build-arg" not in build


def test_stack_builds_run_under_the_build_gate(fake_repo, monkeypatch):
    # Both entry points — `fy build` and `fy up` — hand their build to the gate, which reports
    # and offers what the wall refused, then retries.
    from foldyard import buildgate

    gated: list[str] = []

    def fake_gate(build, *, what, **_):
        gated.append(what)
        return build(None)

    monkeypatch.setattr(buildgate, "run", fake_gate)
    _run_returning(monkeypatch, json.dumps({"services": {"app": {"build": {"context": "/a"}}}}))
    assert stack.build([]) == 0
    assert gated == ["stack build"]


def test_build_podman_uses_native_builder_for_requested_profile_service(fake_repo, monkeypatch):
    cfg = json.dumps(
        {
            "services": {
                "e2e-app": {
                    "build": {
                        "context": "/repo/platform",
                        "dockerfile": "Dockerfile",
                        "target": "base",
                    }
                },
                "platform-frontend": {
                    "build": {
                        "context": "/repo/platform",
                        "dockerfile": "Dockerfile",
                        "target": "base",
                    }
                },
            }
        }
    )
    calls = _run_returning(monkeypatch, cfg)

    assert stack.build(["e2e-app"], extra_profiles=["e2e"]) == 0

    builds = [c for c in calls if len(c) >= 2 and c[1] == "build"]
    assert builds == [
        [
            "podman",
            "build",
            "-t",
            "tangible-podman_e2e-app",
            "-f",
            "/repo/platform/Dockerfile",
            "--target",
            "base",
            "/repo/platform",
        ]
    ]
    config_call = next(c for c in _composes(calls) if "config" in c)
    assert config_call[-3:] == ["--profile", "e2e", "config"]


def test_build_rejects_unknown_podman_service(fake_repo, monkeypatch, capsys):
    calls = _run_returning(monkeypatch, json.dumps({"services": {}}))

    assert stack.build(["missing"]) == 2
    assert not [c for c in calls if len(c) >= 2 and c[1] == "build"]
    assert "unknown compose service(s): missing" in capsys.readouterr().err


def test_podman_build_success_keeps_build_output_off_the_terminal(fake_repo, monkeypatch, capsys):
    # A warm `fy up` used to scroll hundreds of layer/apt lines past the summaries that matter:
    # build output now streams to <state_dir>/build-<project>.log; the terminal keeps only the
    # echoed `+ podman build …` command and a one-time pointer at the log.
    import types

    cfg = json.dumps({"services": {"queue-worker": {"build": {"context": "/repo/data"}}}})
    build_kwargs: list[dict] = []

    def fake_run(cmd, **kw):
        if "config" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=cfg, stderr="")
        if len(cmd) >= 2 and cmd[1] == "build":
            build_kwargs.append(kw)
            kw["stdout"].write("STEP 1/8: hundreds of layer lines\n")
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.up() == 0
    assert build_kwargs and build_kwargs[0]["stderr"] is stack.subprocess.STDOUT
    captured = capsys.readouterr()
    assert "hundreds of layer lines" not in captured.out + captured.err
    assert "still building" not in captured.err  # a quick build finishes before any heartbeat
    # The command echo survives (thin-and-echoing rule), saying where it runs.
    assert "+ (in the VM) podman build" in captured.err
    log_path = config.state_dir() / "build-tangible-podman.log"
    assert f"build output → {log_path}" in captured.err
    assert "hundreds of layer lines" in log_path.read_text()


def test_podman_build_reports_progress_while_it_runs(fake_repo, monkeypatch, capsys):
    # The build's output goes to the log, so a long build would be silent on the terminal: every
    # heartbeat with nothing finished names what is still building and whether the log grew.
    import re
    import threading
    import types

    monkeypatch.setattr(stack.buildlog, "_BUILD_HEARTBEAT", 0.05)
    # The slow build stays pending until a beat has seen it go quiet — a bounded wait on what the
    # assertions need, not a fixed sleep that a busy runner can outlast.
    quiet = threading.Event()
    real_err = stack._err

    def spy_err(*a):
        real_err(*a)
        msg = " ".join(map(str, a))
        if "still building slow — 1/2 done" in msg and msg.endswith("(no new output)"):
            quiet.set()

    monkeypatch.setattr(stack.buildlog, "_err", spy_err)  # the heartbeat says it
    cfg = json.dumps(
        {
            "services": {
                "quick": {"build": {"context": "/repo/quick"}},
                "slow": {"build": {"context": "/repo/slow"}},
            }
        }
    )

    def fake_run(cmd, **kw):
        if "config" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=cfg, stderr="")
        if len(cmd) >= 2 and cmd[1] == "build" and cmd[-1] == "/repo/slow":
            kw["stdout"].write("STEP 1/2: " + "x" * 4096 + "\n")
            kw["stdout"].flush()
            assert quiet.wait(timeout=10), "no quiet heartbeat while the slow build ran"
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.build([]) == 0
    beats = [ln for ln in capsys.readouterr().err.splitlines() if "still building" in ln]
    assert beats
    assert re.fullmatch(
        r"… still building slow — 1/2 done, \d+:\d{2} elapsed \(no new output\)", beats[-1]
    )  # nothing more once its output stopped
    assert any("(log +" in b for b in beats)  # an earlier beat saw the slow build's output


def test_podman_build_failure_tails_the_log_and_names_it(fake_repo, monkeypatch, capsys):
    import types

    cfg = json.dumps({"services": {"queue-worker": {"build": {"context": "/repo/data"}}}})

    def fake_run(cmd, **kw):
        if "config" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=cfg, stderr="")
        if len(cmd) >= 2 and cmd[1] == "build":
            kw["stdout"].write("STEP 1/8: fine\nBOOM: no space left on device\n")
            return types.SimpleNamespace(returncode=1, stdout="", stderr="")
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.up() == 1
    err = capsys.readouterr().err
    assert "✗ build failed for queue-worker (exit 1)" in err
    assert "BOOM: no space left on device" in err  # the tail is shown inline
    assert f"full log: cat {config.state_dir() / 'build-tangible-podman.log'}" in err


def test_a_failed_builds_tail_reaches_your_terminal_inert(fake_repo, monkeypatch, capsys):
    # The Dockerfile is the box's, so is everything the build prints: a clipboard write, a line
    # erase, a spoofed ✓, bytes that aren't UTF-8.
    import types

    cfg = json.dumps({"services": {"queue-worker": {"build": {"context": "/repo/data"}}}})

    def fake_run(cmd, **kw):
        if "config" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=cfg, stderr="")
        if len(cmd) >= 2 and cmd[1] == "build":
            log = kw["stdout"]
            log.flush()
            os.write(log.fileno(), b"\x1b]52;c;ZXZpbA==\x07\x1b[2K\xc2\x9b\xff BOOM\n")
            return types.SimpleNamespace(returncode=1, stdout="", stderr="")
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.up() == 1
    err = capsys.readouterr().err
    [boom] = [line for line in err.splitlines() if "BOOM" in line]
    assert boom == "  ]52;c;ZXZpbA==\ufffd BOOM"
    # The log holds it cleaned too, and stamped: `cat` on it later plays none of it.
    [logged] = (config.state_dir() / "build-tangible-podman.log").read_text().splitlines()[1:]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+\+00:00 \]52;c;ZXZpbA==\ufffd BOOM", logged)


def test_a_relayed_compose_verb_is_restyled_by_what_it_says(fake_repo, monkeypatch):
    # The box picks the words; foldyard picks the colours (term.compose_line): never off, and
    # `fy logs` asks for compose's stamps and shows them in your time.
    from foldyard import guestcompose

    styles: list = []

    def stream_here(cmd, env, cwd=None, on_spawn=None, *, style=None, **_):
        styles.append(style)
        return 0

    monkeypatch.setattr(guestcompose, "stream_here", stream_here)
    ctx = _fake_ctx(fake_repo, {})
    assert stack._compose(ctx, ["ps"]) == 0
    assert stack._compose(ctx, ["logs", "-f", "--timestamps"], stamps=True) == 0
    plain, stamped = styles
    # Stamped now, so it is always "today" and shows as time of day (an older one adds its date).
    now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[web] | {now} ERROR hi"
    assert plain(line, False, False) == stamped(line, False, False) == line  # a file, a pipe
    assert plain(line, True, True) != line  # coloured on a terminal
    assert re.fullmatch(r"\d\d:\d\d:\d\d \[web\] \| ERROR hi", stamped(line, True, False))
    asked: list = []
    monkeypatch.setattr(stack, "_compose", lambda ctx, args, **kw: asked.append((args, kw)) or 0)
    monkeypatch.setattr(stack, "resolve", lambda **kw: ctx)
    monkeypatch.setattr(stack, "engine_reachable", lambda *a, **k: True)
    assert stack.logs([]) == 0
    assert asked == [(["logs", "-f", "--tail", "50", "--timestamps"], {"stamps": True})]


def test_up_warns_last_when_a_capability_is_degraded(fake_repo, capture_run, monkeypatch, capsys):
    # `fy up` under a lapsed credential chain must not finish looking healthy: the supervisor's
    # published probed-and-failing capability (the claim `fy mode` renders as DEGRADED) prints
    # as the LAST line of the up summary.
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": {"gcp": "sa", "github": "off"}})
    Path(os.environ["FOLDYARD_CAPABILITIES_FILE"]).write_text(
        json.dumps(
            {"": {"gcp": {"ok": False, "detail": "PAM lapsed — just gcp-elevate", "checked": "t"}}}
        )
    )
    assert stack.up() == 0
    last = capsys.readouterr().out.rstrip().splitlines()[-1]
    assert last.startswith("⚠ gcp capability DEGRADED — PAM lapsed — just gcp-elevate")


def test_up_stays_quiet_when_capabilities_are_healthy(fake_repo, capture_run, monkeypatch, capsys):
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": {"gcp": "sa", "github": "off"}})
    Path(os.environ["FOLDYARD_CAPABILITIES_FILE"]).write_text(
        json.dumps({"": {"gcp": {"ok": True, "detail": "chain ok", "checked": "t"}}})
    )
    assert stack.up() == 0
    assert "DEGRADED" not in capsys.readouterr().out


@pytest.fixture
def stackless_repo(fake_repo):
    """fake_repo with `[project].compose` UNSET — a box-only consumer. The compose.podman.yml
    the fixture wrote stays on disk on purpose: the stack is what the toml declares, and a
    stray file of the old default's name must not be read as one."""
    toml = fake_repo / "foldyard.toml"
    toml.write_text(toml.read_text().replace('compose = ["compose.podman.yml"]\n', ""))
    config.clear_caches()
    assert (fake_repo / "compose.podman.yml").exists()
    return fake_repo


def test_up_on_compose_less_project_starts_supervisor_and_points_at_box(
    stackless_repo, capture_run, capsys, monkeypatch
):
    # A box-only project still ensures the machine, but has nothing to `compose up` — succeed
    # and point at `foldyard box up` + where a stack gets set up, instead of failing on a path.
    started: list[bool] = []
    monkeypatch.setattr(supervisor, "ensure_background", lambda: started.append(True))

    assert stack.up() == 0
    assert _composes(capture_run) == []  # never invoked compose
    assert started == [True]
    out = capsys.readouterr().out
    assert "[project].compose" in out and "fy box up" in out and "fy docs quickstart" in out


def test_up_refuses_before_building_when_the_supervisor_is_not_ready(
    fake_repo, capture_run, monkeypatch
):
    # Box-only or not, `fy up` is how the supervisor comes up — and a job it can't run is said
    # (await_ready printed why) instead of surfacing later as a build's connection refused.
    monkeypatch.setattr(supervisor, "ensure_background", lambda: None)
    monkeypatch.setattr(supervisor, "await_ready", lambda: False)
    assert stack.up() == 1
    assert _composes(capture_run) == []


# Every verb that acts on the compose stack, with the box counterpart its note points at.
_STACK_VERBS = [
    ("ps", lambda: stack.ps(), "fy box ps"),
    ("logs", lambda: stack.logs([]), None),
    ("shell", lambda: stack.shell(), "fy box shell"),
    ("build", lambda: stack.build([]), "fy box build"),
    ("down", lambda: stack.down(), "fy box down"),
    ("nuke", lambda: stack.nuke(), "fy box down"),
]


@pytest.mark.parametrize(
    ("verb", "run", "box_hint"), _STACK_VERBS, ids=[v[0] for v in _STACK_VERBS]
)
def test_stack_verbs_without_a_declared_stack_explain_and_exit_zero(
    stackless_repo, capture_run, capsys, verb, run, box_hint
):
    # `fy ps` on a box-only project used to hand podman-compose an invented `-f
    # compose.podman.yml` and exit 1 on its CRITICAL "missing files" — a scary non-failure an
    # agent then debugs. Now: say what the verb acts on, that this project declares no stack,
    # where the stack is set up — and touch NOTHING (no engine, no machine, no git).
    assert run() == 0
    assert capture_run == []
    out = capsys.readouterr().out
    assert f"`fy {verb}`" in out and "[project].compose" in out
    assert "fy docs quickstart" in out and "fy docs configuration" in out
    if box_hint:
        assert box_hint in out
    else:
        assert "fy box" not in out


@pytest.mark.parametrize("run", [lambda: stack.down(), lambda: stack.nuke()], ids=["down", "nuke"])
def test_in_a_box_the_note_says_where_the_box_goes_down(stackless_repo, monkeypatch, capsys, run):
    # `fy box down` is refused in here: the note mustn't send an agent into the refusal.
    monkeypatch.setattr(config, "in_box", lambda: True)
    assert run() == 0
    assert "fy box down (on your computer)" in capsys.readouterr().out


@pytest.mark.parametrize(("verb", "run", "_"), _STACK_VERBS, ids=[v[0] for v in _STACK_VERBS])
def test_stack_verbs_with_a_declared_file_missing_abort_naming_it(
    fake_repo, capture_run, capsys, verb, run, _
):
    # Declared but gone (wrong branch, a rename): that IS an error — but foldyard's, naming the
    # file and the checkout it looked in, not the compose provider's "missing files" dump.
    (fake_repo / "compose.podman.yml").unlink()
    assert run() == 1
    assert _composes(capture_run) == []
    err = capsys.readouterr().err
    assert "compose.podman.yml" in err and str(fake_repo) in err and "[project].compose" in err


def test_declared_file_is_checked_in_the_explicit_worktree(
    fake_repo, capture_run, capsys, monkeypatch
):
    # WORKTREE=feat binds the stack to the sibling checkout, and that is where resolve() joins
    # the `-f` paths — so the preflight must look there too. Checking config.repo_root() (cwd /
    # FOLDYARD_REPO = main) passed on main's copy and handed the provider a path under the
    # worktree that wasn't there.
    wt = Path(f"{fake_repo}-worktrees") / "feat"
    wt.mkdir(parents=True)  # no compose.podman.yml in it; main's is still on disk
    monkeypatch.setenv("WORKTREE", "feat")
    monkeypatch.setattr(stack, "_offset", lambda name: 7)
    assert stack.ps() == 1
    assert _composes(capture_run) == []
    err = capsys.readouterr().err
    assert "compose.podman.yml" in err and str(wt) in err and str(fake_repo) + "." not in err
    # And the converse: the worktree carries the file, main doesn't — the worktree's is the one.
    (wt / "compose.podman.yml").write_text("services: {}\n")
    (fake_repo / "compose.podman.yml").unlink()
    assert stack.ps() == 0
    assert str(wt / "compose.podman.yml") in _composes(capture_run)[-1]


def test_up_with_a_declared_file_missing_aborts_naming_it(fake_repo, capture_run, capsys):
    (fake_repo / "compose.podman.yml").unlink()
    assert stack.up() == 1
    assert _composes(capture_run) == []
    err = capsys.readouterr().err
    assert "compose.podman.yml" in err and "[project].compose" in err


def test_nuke_main_removes_volumes(fake_repo, capture_run):
    assert stack.nuke() == 0  # no WORKTREE → main teardown
    assert _composes(capture_run)[-1][-3:] == ["down", "-v", "--remove-orphans"]


def test_nuke_worktree_reaps_orphans(fake_repo, capture_run, monkeypatch):
    # Same reason as `down`: a profile-gated container from an earlier posture (the metadata
    # emulator after gcp=sa→off) isn't in the rendered config, so a plain `down` strands it —
    # on worktree REMOVAL it then outlives the checkout (observed 2026-09-15).
    _worktree(fake_repo, "feat")
    monkeypatch.setenv("WORKTREE", "feat")
    monkeypatch.setattr(stack, "_offset", lambda name: 7)
    assert stack.nuke() == 0
    down = next(c for c in _composes(capture_run) if "down" in c)
    assert down[-2:] == ["down", "--remove-orphans"]


def _relay_log(monkeypatch) -> list[list[str]]:
    """``guestcompose.stream_here`` recorded, then answered by the installed ``subprocess.run``."""
    from foldyard import guestcompose

    relayed: list[list[str]] = []

    def stream_here(cmd, env, cwd=None, on_spawn=None, **_):
        relayed.append(cmd)
        return stack.subprocess.run(cmd, env=env, cwd=cwd).returncode

    monkeypatch.setattr(guestcompose, "stream_here", stream_here)
    return relayed


def _volumes_listed(monkeypatch, names: str) -> list[list[str]]:
    """The engine stand-in: `volume ls` answers ``names``, every call recorded."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc = _FakeProc()
        if cmd[1:3] == ["volume", "ls"]:
            proc.stdout = names
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    return calls


def test_a_worktree_nukes_volume_rm_is_relayed(fake_repo, monkeypatch):
    # What the engine says about the box's volumes reaches your terminal inert.
    _worktree(fake_repo, "feat")
    monkeypatch.setenv("WORKTREE", "feat")
    monkeypatch.setattr(stack, "_offset", lambda name: 7)
    calls = _volumes_listed(monkeypatch, "tangible-podman-feat_db\n")
    relayed = _relay_log(monkeypatch)
    assert stack.nuke() == 0
    rm = next(c for c in calls if c[1:3] == ["volume", "rm"])
    assert rm in relayed


def test_up_ensures_external_network_before_compose(fake_repo, capture_run, monkeypatch):
    # external_network consumer: compose declares `{project}_default` external and never creates
    # it — `up` must, before compose attaches anything. (The create-when-missing branch of the
    # shared ensure_network is exercised in test_box.py; the fake engine here answers every
    # probe with success, so the inspect short-circuits.)
    monkeypatch.setattr(config, "external_network", lambda: True)
    assert stack.up() == 0
    probe = next(i for i, c in enumerate(capture_run) if c[:3] == ["podman", "network", "inspect"])
    assert capture_run[probe][3] == "tangible-podman_default"
    up_idx = next(i for i, c in enumerate(capture_run) if "compose" in c and "up" in c)
    assert probe < up_idx


def test_up_skips_network_ensure_when_compose_owns_it(fake_repo, capture_run):
    # Knob off (the default, and every consumer whose compose stack owns its networks):
    # up never touches `network` — compose creates it exactly as before.
    assert stack.up() == 0
    assert not any("network" in c for c in capture_run)


def test_shellenv_ensures_external_network(fake_repo, capture_run, monkeypatch, capsys):
    # Raw-compose recipes (`"${COMPOSE[@]}" up …`, e.g. a cold `just e2e`) rely on shellenv's
    # shared setup — so it ensures the external network just like it ensures the machine.
    monkeypatch.setattr(config, "external_network", lambda: True)
    assert stack.shellenv() == 0
    assert any(c[:3] == ["podman", "network", "inspect"] for c in capture_run)
    assert "COMPOSE=(" in capsys.readouterr().out  # still emits the recipe env


def test_nuke_removes_external_network(fake_repo, capture_run, monkeypatch):
    # nuke owns the external network's removal (compose can't remove what it doesn't own).
    # Best-effort: while the dev box still holds it the rm fails quietly and it stays.
    monkeypatch.setattr(config, "external_network", lambda: True)
    assert stack.nuke() == 0
    down_idx = next(i for i, c in enumerate(capture_run) if "compose" in c and "down" in c)
    rm_idx = next(
        i
        for i, c in enumerate(capture_run)
        if c[:3] == ["podman", "network", "rm"] and c[3] == "tangible-podman_default"
    )
    assert down_idx < rm_idx


# ── disk headroom + the pre-build reclaim ─────────────────────────────────────────────


def _headroom_run(free_gib: float, total_gib: float = 90.0):
    """A subprocess.run stub answering `podman info` with a store of the given size, recording
    every command. Returns (recorder, fake_run)."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc = _FakeProc()
        if cmd[:2] == ["podman", "info"]:
            total, free = int(total_gib * 1024**3), int(free_gib * 1024**3)
            proc.stdout = json.dumps(
                {"store": {"graphRootAllocated": total, "graphRootUsed": total - free}}
            )
        return proc

    return calls, fake_run


def test_reclaim_does_nothing_while_the_store_has_room(fake_repo, monkeypatch):
    # The whole design is threshold-driven: a healthy store must see NO destructive verb, so a
    # routine `fy up` can never be the thing that deletes an image.
    calls, fake_run = _headroom_run(free_gib=40.0)
    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    stack.reclaim(stack.resolve())
    assert not [c for c in calls if "prune" in c or "rmi" in c]


def test_reclaim_prunes_only_aged_dangling_images(fake_repo, monkeypatch):
    # Two invariants that make the sweep safe on a SHARED box:
    #  * `until=` — a build in flight commits untagged, childless (= dangling) layers, and an
    #    unguarded prune would delete another session's build out from under it;
    #  * never `-a` — that removes unused TAGGED images (the base images) too, and the layer
    #    cache lives in parent images that plain `prune` structurally cannot reach.
    calls, fake_run = _headroom_run(free_gib=2.0)
    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack, "_live_projects", lambda ctx: None)  # sweep 2 off for this test
    stack.reclaim(stack.resolve())
    prune = next(c for c in calls if "prune" in c)
    assert prune == ["podman", "image", "prune", "-f", "--filter", "until=24h"]
    assert "-a" not in prune and "--all" not in prune


def test_reclaim_triggers_on_a_low_fraction_of_a_large_store(fake_repo, monkeypatch):
    # 12 GiB free is far above the absolute floor but only 6% of the disk — a single app-image
    # build is bigger than that, so the fraction has to be able to trigger on its own.
    calls, fake_run = _headroom_run(free_gib=12.0, total_gib=200.0)
    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack, "_live_projects", lambda ctx: None)
    stack.reclaim(stack.resolve())
    assert [c for c in calls if "prune" in c]


def test_reclaim_warns_instead_of_ticking_when_the_store_stays_low(fake_repo, monkeypatch, capsys):
    # `✓ reclaimed 0.0 GiB` on a store that is still low is a tick on a failure (seen live: every
    # dangling image was younger than the guard, the build died on ENOSPC anyway). Say it is
    # still low and name the sweeps this deliberately leaves to a human.
    _, fake_run = _headroom_run(free_gib=2.0)
    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack, "_live_projects", lambda ctx: None)
    stack.reclaim(stack.resolve())
    out = capsys.readouterr().out
    assert "✓" not in out
    assert "still low" in out
    assert "podman system df" in out and "podman image prune -a" in out


def test_reclaim_now_sweeps_regardless_of_headroom(fake_repo, monkeypatch):
    # The manual verb exists for the emergency — a store that is full NOW, with a box you can't
    # afford to bounce — so it must not be gated on the same threshold that already failed to
    # help. Same sweeps as `up`'s, just unconditional.
    calls, fake_run = _headroom_run(free_gib=40.0)
    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack, "_live_projects", lambda ctx: None)
    assert stack.reclaim_now() == 0
    assert [c for c in calls if c[:3] == ["podman", "image", "prune"]]


def test_forced_reclaim_reports_headroom_even_when_the_before_probe_failed(
    fake_repo, monkeypatch, capsys
):
    # The two probes are independent: `fy reclaim` runs regardless of the first, so a store the
    # first probe couldn't read but the second can must still get its state said.
    _, headroom = _headroom_run(free_gib=40.0)
    probes = 0

    def fake_run(cmd, **kw):
        nonlocal probes
        proc = headroom(cmd, **kw)
        if cmd[:2] == ["podman", "info"]:
            probes += 1
            if probes == 1:
                proc = _FakeProc()
                proc.returncode = 1
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack, "_live_projects", lambda ctx: None)
    stack.reclaim(stack.resolve(), force=True)
    out = capsys.readouterr().out
    assert "headroom unknown" in out  # the banner, before the sweeps
    assert "✓" in out and "40.0 GiB" in out  # the after-state, from the second probe


# ── the project's own [reclaim] script ───────────────────────────────────────────────


def _box_runs(monkeypatch, *, box_running: bool, free_gib: float = 2.0, script_rc: int = 0):
    """`_headroom_run` plus an answer for the dev-box liveness probe (`ps -q -f name=…`), and
    ``script_rc`` as the exit of the project script's run (exec'd into the box or direct)."""
    calls, headroom = _headroom_run(free_gib=free_gib)

    def fake_run(cmd, **kw):
        proc = headroom(cmd, **kw)
        if cmd[:2] == ["podman", "ps"] and any(a.startswith("name=") for a in cmd):
            proc.stdout = "abc123\n" if box_running else ""
        if cmd[:2] == ["podman", "exec"] or cmd[:1] == ["sh"]:
            proc.returncode = script_rc
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack, "_live_projects", lambda ctx: None)
    return calls


def test_reclaim_runs_the_project_script_in_the_box(fake_repo, monkeypatch):
    # What ELSE eats the store is the consumer's business — pnpm/uv caches, e2e artefacts, a
    # buildx state volume — and lives in volumes only the box mounts, with tools only the box has.
    # foldyard owns WHEN (its threshold) and the engine-level sweeps; the script owns the rest.
    monkeypatch.setattr(config, "reclaim_script", lambda: "dev-stack/reclaim.sh")
    calls = _box_runs(monkeypatch, box_running=True)
    stack.reclaim(stack.resolve())
    hook = next(c for c in calls if c[:2] == ["podman", "exec"])
    assert "tangible-podman-devbox" in hook
    assert hook[hook.index("-w") + 1] == str(fake_repo)  # the checkout, not the caller's cwd
    # A login shell (PATH as in `fy box shell`) running the same argv as the in-box path.
    assert hook[-3:-1] == ["bash", "-lc"]
    assert shlex.split(hook[-1]) == stack._reclaim_argv("dev-stack/reclaim.sh")
    # After the engine sweeps, not before: a script that fails must not cost them.
    assert calls.index(hook) > calls.index(next(c for c in calls if "prune" in c))


def test_what_the_reclaim_script_says_reaches_your_terminal_through_the_cleaner(
    fake_repo, monkeypatch
):
    # The script is a repo file the box can write, run in the box: what it prints is relayed with
    # its control sequences stripped, never handed your terminal.
    from foldyard import guestcompose

    monkeypatch.setattr(config, "reclaim_script", lambda: "dev-stack/reclaim.sh")
    calls = _box_runs(monkeypatch, box_running=True)
    relayed: list[list[str]] = []

    def stream_here(cmd, env, cwd=None, on_spawn=None, **_):
        relayed.append(cmd)
        return stack.subprocess.run(cmd, env=env, cwd=cwd).returncode

    monkeypatch.setattr(guestcompose, "stream_here", stream_here)
    stack.reclaim(stack.resolve())
    hook = next(c for c in calls if c[:2] == ["podman", "exec"])
    assert relayed == [hook]


def test_reclaim_skips_the_project_script_when_the_box_is_down(fake_repo, monkeypatch, capsys):
    monkeypatch.setattr(config, "reclaim_script", lambda: "dev-stack/reclaim.sh")
    calls = _box_runs(monkeypatch, box_running=False)
    stack.reclaim(stack.resolve())
    assert not [c for c in calls if c[:2] == ["podman", "exec"]]
    assert "reclaim.sh" in capsys.readouterr().out  # said, not silent


def test_reclaim_runs_the_project_script_directly_inside_the_box(fake_repo, monkeypatch):
    # In-box `fy reclaim` (the emergency path) is already where the volumes are mounted.
    monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setattr(config, "reclaim_script", lambda: "dev-stack/reclaim.sh")
    calls = _box_runs(monkeypatch, box_running=True)
    stack.reclaim(stack.resolve())
    assert stack._reclaim_argv("dev-stack/reclaim.sh") in calls
    assert not [c for c in calls if c[:2] == ["podman", "exec"]]


def _reclaim_script(tmp_path: Path, body: str, *, executable: bool) -> str:
    script = tmp_path / "dev-stack" / "reclaim.sh"
    script.parent.mkdir(exist_ok=True)
    script.write_text(body)
    script.chmod(0o755 if executable else 0o644)
    return "dev-stack/reclaim.sh"


@pytest.mark.spawns("sh")
def test_reclaim_script_runs_by_its_own_shebang(tmp_path):
    # Tangible's bash script, run as `sh <script>`, died at its first bash-ism (an array) under
    # the box's dash — before any sweep, silently. An executable script names its interpreter.
    script = _reclaim_script(
        tmp_path, '#!/bin/bash\nset -u\narr=(a b)\necho "ran ${arr[1]}"\n', executable=True
    )
    out = subprocess.run(
        stack._reclaim_argv(script), cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert (out.returncode, out.stdout) == (0, "ran b\n"), out.stderr


@pytest.mark.spawns("sh")
def test_reclaim_script_without_the_exec_bit_still_runs_under_sh(tmp_path):
    # The contract before shebangs were honoured: a plain (non-executable) file is a sh script.
    script = _reclaim_script(tmp_path, "echo ran\n", executable=False)
    out = subprocess.run(
        stack._reclaim_argv(script), cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert (out.returncode, out.stdout) == (0, "ran\n"), out.stderr


@pytest.mark.spawns("sh")
def test_reclaim_script_at_the_checkout_root_is_not_looked_up_on_path(tmp_path):
    # A bare name would make `exec` search PATH — and run some other `reclaim.sh` found there.
    decoys = tmp_path / "bin"
    decoys.mkdir()
    for where, says in ((tmp_path, "mine"), (decoys, "decoy")):
        (where / "reclaim.sh").write_text(f"#!/bin/sh\necho {says}\n")
        (where / "reclaim.sh").chmod(0o755)
    out = subprocess.run(
        stack._reclaim_argv("reclaim.sh"),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PATH": f"{decoys}{os.pathsep}{os.environ['PATH']}"},
    )
    assert (out.returncode, out.stdout) == (0, "mine\n"), out.stderr


@pytest.mark.parametrize("in_box", [False, True])
def test_reclaim_says_when_the_project_script_fails(fake_repo, monkeypatch, capsys, in_box):
    # Still best-effort — the build goes on — but a script that died before its sweeps must
    # not read the same as one that ran them (a lone stderr line was the only trace).
    if in_box:
        monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setattr(config, "reclaim_script", lambda: "dev-stack/reclaim.sh")
    _box_runs(monkeypatch, box_running=True, script_rc=2)
    stack.reclaim(stack.resolve())
    assert "⚠ dev-stack/reclaim.sh exited 2" in capsys.readouterr().out


def test_reclaim_is_quiet_about_a_project_script_that_succeeds(fake_repo, monkeypatch, capsys):
    monkeypatch.setattr(config, "reclaim_script", lambda: "dev-stack/reclaim.sh")
    _box_runs(monkeypatch, box_running=True, script_rc=0)
    stack.reclaim(stack.resolve())
    assert "reclaim.sh exited" not in capsys.readouterr().out


def test_reclaim_without_a_script_runs_no_hook(fake_repo, monkeypatch):
    monkeypatch.setattr(config, "reclaim_script", lambda: None)
    calls = _box_runs(monkeypatch, box_running=True)
    stack.reclaim(stack.resolve())
    assert not [c for c in calls if c[:2] == ["podman", "exec"] or c[:1] == ["sh"]]


# ── images a build superseded are removed once nothing runs them ─────────────────────


def _build_then_up_runs(
    monkeypatch,
    config_yaml: str,
    ids: dict[str, list[str]],
    tags: dict[str, list[str]] | None = None,
):
    """Record commands; answer `compose config` with the given services and `image inspect
    <name>` with the next id in ``ids[name]`` (the last repeats) — the image before and after
    the build. The RepoTags inspect of an id answers ``tags[id]`` (untagged by default)."""
    import types

    calls: list[list[str]] = []
    remaining = {k: list(v) for k, v in ids.items()}

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if "config" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=config_yaml, stderr="")
        if cmd[:3] == ["podman", "image", "inspect"] and "{{json .RepoTags}}" in cmd:
            out = json.dumps((tags or {}).get(cmd[-1], []))
            return types.SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")
        if cmd[:3] == ["podman", "image", "inspect"]:
            seq = remaining.get(cmd[-1], [])
            out = (seq.pop(0) if len(seq) > 1 else (seq[0] if seq else "")) + "\n"
            return types.SimpleNamespace(returncode=0 if out.strip() else 1, stdout=out, stderr="")
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    return calls


_ONE_BUILD_SERVICE = json.dumps({"services": {"app": {"build": {"context": "/repo/app"}}}})


def test_up_removes_the_image_its_build_superseded(fake_repo, monkeypatch):
    # A rebuild retags `<project>_app`; the image it replaced is untagged, childless and OURS —
    # provably not another session's build in flight, which is what the age guard on the
    # dangling sweep exists for. So it needs no guard: remove it once `up` has moved the
    # containers off it. Without this, every `fy up` that rebuilds a 6 GB image leaves 6 GB
    # behind, all younger than any age guard exactly when the next build needs the space.
    calls = _build_then_up_runs(
        monkeypatch,
        _ONE_BUILD_SERVICE,
        {"tangible-podman_app": ["sha256:old", "sha256:new"]},
    )
    assert stack.up() == 0
    rmi = next(c for c in calls if c[:2] == ["podman", "rmi"])
    assert rmi == ["podman", "rmi", "sha256:old"]  # no --force: still-referenced ⇒ left alone
    up_idx = next(i for i, c in enumerate(calls) if "compose" in c and "up" in c)
    assert calls.index(rmi) > up_idx  # after the containers were recreated onto the new image


def test_up_keeps_an_image_the_build_left_unchanged(fake_repo, monkeypatch):
    # A fully cached build yields the same id — nothing was superseded.
    calls = _build_then_up_runs(
        monkeypatch, _ONE_BUILD_SERVICE, {"tangible-podman_app": ["sha256:same"]}
    )
    assert stack.up() == 0
    assert not [c for c in calls if c[:2] == ["podman", "rmi"]]


_TWO_SERVICES_ONE_SPEC = json.dumps(
    {
        "services": {
            "app": {"build": {"context": "/repo/app"}},
            "worker": {"build": {"context": "/repo/app"}, "profiles": ["jobs"]},
        }
    }
)


def test_up_keeps_a_superseded_id_another_tag_still_names(fake_repo, monkeypatch):
    # `app` and `worker` share one build spec, so one id carries both tags. An `up` without the
    # `jobs` profile rebuilds only `app`: the old id is superseded FOR THAT TAG but is still
    # `<project>_worker`'s image — and with no worker container holding it, a bare `rmi <id>`
    # would take it (the engine only refuses ids in use, not ids merely tagged). Skip it.
    inactive = json.dumps({"services": {"app": {"build": {"context": "/repo/app"}}}})
    calls = _build_then_up_runs(
        monkeypatch,
        inactive,
        {"tangible-podman_app": ["sha256:shared", "sha256:new"]},
        tags={"sha256:shared": ["localhost/tangible-podman_worker:latest"]},
    )
    assert stack.up() == 0
    assert not [c for c in calls if c[:2] == ["podman", "rmi"]]
    # …whereas once both tags have moved off it, it goes.
    calls = _build_then_up_runs(
        monkeypatch,
        _TWO_SERVICES_ONE_SPEC,
        {
            "tangible-podman_app": ["sha256:shared", "sha256:new"],
            "tangible-podman_worker": ["sha256:shared", "sha256:new"],
        },
    )
    assert stack.up() == 0
    assert [c for c in calls if c[:2] == ["podman", "rmi"]] == [["podman", "rmi", "sha256:shared"]]


def test_up_keeps_a_superseded_id_whose_tags_are_unreadable(fake_repo, monkeypatch):
    # Fail closed: tags that can't be read count as "still referenced".
    import types

    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if "config" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=_ONE_BUILD_SERVICE, stderr="")
        if cmd[:3] == ["podman", "image", "inspect"] and "{{json .RepoTags}}" in cmd:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="")
        if cmd[:3] == ["podman", "image", "inspect"]:
            seen = [c for c in calls if c == cmd]
            out = "sha256:old\n" if len(seen) == 1 else "sha256:new\n"
            return types.SimpleNamespace(returncode=0, stdout=out, stderr="")
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.up() == 0
    assert not [c for c in calls if c[:2] == ["podman", "rmi"]]


def test_up_keeps_the_old_image_when_the_build_fails(fake_repo, monkeypatch):
    import types

    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if "config" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=_ONE_BUILD_SERVICE, stderr="")
        if cmd[:3] == ["podman", "image", "inspect"]:
            return types.SimpleNamespace(returncode=0, stdout="sha256:old\n", stderr="")
        proc = _FakeProc()
        if len(cmd) >= 2 and cmd[1] == "build":
            proc = types.SimpleNamespace(returncode=1, stdout="", stderr="")
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.up() != 0
    assert not [c for c in calls if c[:2] == ["podman", "rmi"]]


def test_reclaim_is_a_no_op_when_the_disk_figure_is_unknown(fake_repo, monkeypatch):
    # docker (no equivalent field), a stopped VM, a malformed payload — all must read as "no
    # finding, change nothing" rather than as pressure.
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc = _FakeProc()
        proc.returncode = 1 if cmd[:2] == ["podman", "info"] else 0
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.disk_headroom() is None
    stack.reclaim(stack.resolve())
    assert not [c for c in calls if "prune" in c or "rmi" in c]


def test_orphan_images_keep_live_projects_and_ambiguous_names(fake_repo, monkeypatch):
    # The parsing traps, all in one store: BOTH separators for the main project, a live
    # worktree, a removed one, a removed worktree whose name is a PREFIX of a live one, an
    # image whose name is ambiguous between "main project + e2e-app" and "worktree e2e +
    # app", and a third-party image. Only the genuinely dead worktrees' images may go.
    services = {"app", "e2e-app", "postgres"}
    live = {"tangible-podman", "tangible-podman-fy-gh-bot"}
    listing = [
        "localhost/tangible-podman_app:latest",  # main, podman-compose spelling
        "localhost/tangible-podman-postgres:latest",  # main, docker-compose spelling
        "localhost/tangible-podman-e2e-app:latest",  # ambiguous — also reads as worktree 'e2e'
        "localhost/tangible-podman-fy-gh-bot_app:latest",  # live worktree
        "localhost/tangible-podman-fy_app:latest",  # removed worktree, a PREFIX of the live one
        "localhost/tangible-podman-page-guides-postgres:latest",  # removed, docker spelling
        "docker.io/library/postgres:16",  # not ours at all
        "<none>:<none>",  # dangling — sweep 1's business, not this one's
    ]

    def fake_run(cmd, **kw):
        proc = _FakeProc()
        if cmd[1:2] == ["images"]:
            proc.stdout = "\n".join(listing)
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack._orphan_project_images(stack.resolve(), services, live) == [
        "localhost/tangible-podman-fy_app:latest",
        "localhost/tangible-podman-page-guides-postgres:latest",
    ]


def _sweep_rmis(monkeypatch, listing: list[str], service_profiles) -> list[list[str]]:
    """The `rmi`s a forced reclaim runs over ``listing``, with only `web` in the active render and
    ``service_profiles`` standing in for :func:`stack._service_profiles`."""
    calls: list[list[str]] = []
    _, headroom = _headroom_run(free_gib=40.0)

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc = headroom(cmd, **kw)
        if cmd[1:2] == ["images"]:
            proc.stdout = "\n".join(listing)
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack, "_live_projects", lambda ctx: {"tangible-podman"})
    monkeypatch.setattr(stack, "_rendered_services", lambda ctx, extra=None, deadline=None: {"web"})
    monkeypatch.setattr(stack, "_service_profiles", service_profiles)
    stack.reclaim(stack.resolve(), force=True)
    return [c for c in calls if c[1:2] == ["rmi"]]


def test_reclaim_sweeps_a_removed_worktrees_image_of_a_profile_gated_service(
    fake_repo, monkeypatch
):
    # A service behind a profile no one has on (an `e2e` app a recipe builds and removes per run)
    # isn't in the active render, so its name never decomposed and every removed worktree's copy
    # leaked: four 2.6 GB images on one store.
    listing = [
        "localhost/tangible-podman_e2e-app:latest",
        "localhost/tangible-podman-gone_e2e-app:latest",
        "localhost/tangible-podman-gone_web:latest",
    ]
    rmis = _sweep_rmis(monkeypatch, listing, lambda ctx, timeout=None: {"e2e-app": ["e2e"]})
    assert rmis == [
        [
            "podman",
            "rmi",
            "localhost/tangible-podman-gone_e2e-app:latest",
            "localhost/tangible-podman-gone_web:latest",
        ]
    ]


def test_reclaim_still_sweeps_the_rendered_services_when_the_profiles_cant_be_read(
    fake_repo, monkeypatch
):
    def unreadable(ctx, timeout=None):
        raise OSError("the VM couldn't read compose.yml as a compose file")

    listing = [
        "localhost/tangible-podman-gone_e2e-app:latest",
        "localhost/tangible-podman-gone_web:latest",
    ]
    rmis = _sweep_rmis(monkeypatch, listing, unreadable)
    assert rmis == [["podman", "rmi", "localhost/tangible-podman-gone_web:latest"]]


def test_orphan_images_sweep_nothing_without_a_service_list(fake_repo, monkeypatch):
    # An unrenderable compose config leaves every name undecomposable. Fail-safe: keep
    # everything (the alternative is guessing where a project name ends).
    monkeypatch.setattr(stack.subprocess, "run", lambda cmd, **kw: _FakeProc())
    assert stack._orphan_project_images(stack.resolve(), set(), {"tangible-podman"}) == []


def test_live_projects_is_none_when_the_worktree_list_is_unreadable(fake_repo, monkeypatch):
    # `None` (not an empty set) — an unreadable worktree list must never read as "every
    # worktree project is orphaned", which would sweep live worktrees' images.
    def fake_run(cmd, **kw):
        proc = _FakeProc()
        if cmd[:2] == ["git", "-C"]:
            proc.returncode = 1
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack._live_projects(stack.resolve()) is None


def test_live_projects_lists_the_main_project_and_every_registered_worktree(fake_repo, monkeypatch):
    def fake_run(cmd, **kw):
        proc = _FakeProc()
        if cmd[:2] == ["git", "-C"]:
            proc.stdout = (
                f"worktree {fake_repo}\nHEAD abc\nbranch refs/heads/main\n\n"
                f"worktree {fake_repo}-worktrees/fy-gh-bot\nHEAD def\n"
            )
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack._live_projects(stack.resolve()) == {
        "tangible-podman",
        "tangible-podman-fy-gh-bot",
    }


def test_live_projects_flattens_a_nested_worktree_path_like_the_project_name_does(
    fake_repo, monkeypatch
):
    # `_context` builds PODMAN_PROJECT as `{prefix}-{worktree-path-with-/-as-}`, so a worktree at
    # <root>/feat/foo owns `tangible-podman-feat-foo`. Deriving the name from the BASENAME would
    # put `tangible-podman-foo` in the live set instead, leaving a live worktree's images
    # unclaimed — and the orphan sweep would then delete them.
    def fake_run(cmd, **kw):
        proc = _FakeProc()
        if cmd[:2] == ["git", "-C"]:
            proc.stdout = (
                f"worktree {fake_repo}\nHEAD abc\n\n"
                f"worktree {fake_repo}-worktrees/feat/foo\nHEAD def\n"
            )
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack._live_projects(stack.resolve()) == {
        "tangible-podman",
        "tangible-podman-feat-foo",
    }


def test_up_reclaims_before_it_builds(fake_repo, capture_run, monkeypatch):
    # Ordering is the whole point: reclaiming after the build cannot stop the build from
    # running out of space.
    seen: list[str] = []
    monkeypatch.setattr(stack, "reclaim", lambda ctx, **kw: seen.append("reclaim"))
    monkeypatch.setattr(stack, "_build", lambda ctx, **kw: (seen.append("build"), 0)[1])
    monkeypatch.setattr(stack, "_print_banner", lambda env: None)
    monkeypatch.setattr(supervisor, "ensure_background", lambda: None)
    stack.up()
    assert seen == ["reclaim", "build"]


def test_remove_devbox_volumes_drops_only_this_boxes_volumes(fake_repo, monkeypatch):
    # `box down` keeps the per-box shadow volumes so restarts stay warm; worktree removal
    # drops them via this helper (nuke's `{project}_` compose filter can't match their
    # hyphenated names). The engine's `--filter name=` is a SUBSTRING match, so a longer
    # sibling project's volumes can appear in the listing — only exact-prefix names go.
    wt = Path(f"{fake_repo}-worktrees") / "feat"
    wt.mkdir(parents=True)
    monkeypatch.setenv("WORKTREE", "feat")
    monkeypatch.setattr(stack, "_offset", lambda name: 7)
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc = _FakeProc()
        if cmd[1:3] == ["volume", "ls"]:
            proc.stdout = (
                "tangible-podman-feat-devbox-shadow-node_modules\n"
                "tangible-podman-feat-extra-devbox-shadow-node_modules\n"
            )
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    relayed = _relay_log(monkeypatch)
    assert stack.remove_devbox_volumes() == 1  # returns how many were removed
    rm = next(c for c in calls if c[1:3] == ["volume", "rm"])
    assert rm == ["podman", "volume", "rm", "tangible-podman-feat-devbox-shadow-node_modules"]
    assert relayed == [rm]  # what the engine says reaches your terminal inert


def test_remove_devbox_volumes_project_override_skips_worktree_resolve(fake_repo, monkeypatch):
    # The checkout-already-gone retry path can't resolve() the worktree (its dir is deleted) —
    # an explicit project= resolves the MAIN context for env and pins the volume prefix.
    monkeypatch.setenv("WORKTREE", "gone")  # dir deliberately NOT created
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc = _FakeProc()
        if cmd[1:3] == ["volume", "ls"]:
            proc.stdout = "tangible-podman-gone-devbox-shadow-node_modules\n"
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert stack.remove_devbox_volumes(project="tangible-podman-gone") == 1
    rm = next(c for c in calls if c[1:3] == ["volume", "rm"])
    assert rm == ["podman", "volume", "rm", "tangible-podman-gone-devbox-shadow-node_modules"]


def test_nuke_archives_transcripts_first(fake_repo, capture_run, monkeypatch):
    from foldyard import transcripts

    seen = []
    monkeypatch.setattr(transcripts, "sync_current", lambda env, **k: (seen.append(env), 0)[1])
    assert stack.nuke() == 0
    assert seen  # transcripts archived before volumes are torn down


# ── live stack posture reconcile on a posture change (per-consumer-registry-plan.md 2.4) ─


def _sig(profiles: str = "", overlays: list[str] | None = None) -> dict:
    """A minimal devmode.posture_signature-shaped dict for driving reconcile_posture."""
    return {"env": {"COMPOSE_PROFILES": profiles}, "overlays": overlays or []}


class _StreamCalls(list):
    """The recorded run_stream commands, with a mutable ``rc`` to fake a compose failure."""

    def __init__(self) -> None:
        super().__init__()
        self.rc = {"value": 0}


@pytest.fixture
def capture_stream(monkeypatch):
    """Record the streamed compose command the reconcile runs (devmode.run_stream — the up no
    longer goes through subprocess.run) and fake its output + exit code. ALSO stubs
    stack.subprocess.run: reconcile_posture's engine probes (the foreign-container sweep,
    ``_running_extra_profiles``) would otherwise run for REAL — which is how an escaped
    `podman rm -f` deleted the dev box's entire live stack (see the fake_repo DOCKER_HOST
    comment). Yields the recorded command list; set ``capture_stream.rc["value"]`` to fake a
    failure."""
    calls = _StreamCalls()

    def fake_stream(cmd, on_line, **_kw):
        calls.append(cmd)
        on_line("Recreating queue-worker")
        on_line("WARN[0000] SIM_PORT not set")
        return calls.rc["value"]

    monkeypatch.setattr(stack.devmode, "run_stream", fake_stream)
    monkeypatch.setattr(stack.subprocess, "run", lambda cmd, **kw: _FakeProc())
    return calls


def test_reconcile_noop_when_signature_unchanged(fake_repo, capture_stream):
    assert stack.reconcile_posture(_sig("metadata"), _sig("metadata")) is True
    assert capture_stream == []  # no change → never touches compose


def test_reconcile_fires_on_overlay_only_change(fake_repo, capture_stream, monkeypatch):
    # The trigger is the FULL posture signature, not COMPOSE_PROFILES alone: an overlay/env-only
    # change (llm=off→record adds compose.llm.yml with no profile change) must reconcile too —
    # profile-equality used to skip it, leaving running containers on the old env.
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    ok = stack.reconcile_posture(_sig(""), _sig("", overlays=["compose.llm.yml"]))
    assert ok is True
    assert capture_stream and capture_stream[-1][-2:] == ["up", "-d"]


def test_reconcile_noop_when_stack_not_up(fake_repo, capture_stream, monkeypatch):
    # Mac-side (reconcile is Mac-only); the stack is NOT up → never START it on a posture change.
    # fake_repo's mocked mode is gcp=off, so no posture service is wanted either — the stack-down
    # branch converges an empty set and touches nothing.
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): False)
    assert stack.reconcile_posture(_sig(""), _sig("metadata")) is True
    assert capture_stream == []  # guardrail: never START a stack on a posture change


def test_reconcile_noop_when_stackless(stackless_repo, capture_stream, monkeypatch):
    # No declared stack ⇒ nothing to reconcile (and no engine probe at all).
    monkeypatch.setattr(config, "in_box", lambda: False)
    assert stack.reconcile_posture(_sig(""), _sig("metadata")) is True
    assert capture_stream == []


def test_reconcile_brings_up_when_changed_and_up(fake_repo, capture_stream, monkeypatch):
    # fake_repo's mocked mode is gcp=off, so stage_assets is a no-op; the reconcile just re-applies
    # the posture to the already-up stack with a no-build compose up. Mac-side (in_box False).
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    assert stack.reconcile_posture(_sig(""), _sig("metadata")) is True
    assert capture_stream and capture_stream[-1][-2:] == ["up", "-d"]
    # No-build contract: a posture toggle must NEVER rebuild — assert it explicitly, not just via
    # the trailing args, so a stray `--build` creeping into any up command is caught.
    assert not any("--build" in c for c in capture_stream)
    # NEVER `--remove-orphans` on the reconcile up: the bundled podman-compose implements it by
    # tearing down EVERY project container (its internal recreate `down` inherits the flag and
    # ignores service scoping) — a 2026-08-05 `fy mode gcp=sa→user` removed a whole running
    # stack that way. Orphans are reaped by foldyard's own targeted sweep instead.
    assert not any("--remove-orphans" in c for c in capture_stream)


def test_reconcile_streams_output_through_sink(fake_repo, capture_stream, monkeypatch):
    # The reconcile output routes through the sink (never the terminal fds) — the fix for raw
    # compose output bleeding over the Textual TUI — and reports success to the caller.
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    lines: list[str] = []
    assert stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lines.append) is True
    assert any("Recreating queue-worker" in ln for ln in lines)
    assert any("WARN" in ln for ln in lines)
    assert any(ln.startswith("+ ") for ln in lines)  # the echoed command line


def test_reconcile_reports_compose_failure(fake_repo, capture_stream, monkeypatch):
    # A compose run that FAILS must not be reported as success — the TUI used to notify
    # '✓ stack reconciled' whatever the exit code was.
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    capture_stream.rc["value"] = 17
    lines: list[str] = []
    assert stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lines.append) is False
    assert any("✗ reconcile failed" in ln and "17" in ln for ln in lines)


def _host_log_lines() -> list[str]:
    path = config.supervisor_log_file()
    return path.read_text().splitlines() if path.exists() else []


def test_reconcile_outcome_lands_in_the_host_log(fake_repo, capture_stream, monkeypatch):
    # #33: the reconcile runs in the `fy mode` process, so its output only ever reached that
    # terminal — `fy host logs` had no trace of whether a mode change re-rendered the stack.
    # One stamped [mode] line per outcome, beside the supervisor's own lines.
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    assert stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lambda _l: None) is True
    (ok,) = _host_log_lines()
    assert "[mode]" in ok and "reconciled" in ok and "metadata" in ok
    assert ok.split(" ", 1)[0].startswith("20")  # the ISO date stamp the supervisor's tee uses

    capture_stream.rc["value"] = 17
    assert stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lambda _l: None) is False
    failed = _host_log_lines()[-1]
    assert "[mode]" in failed and "FAILED" in failed and "17" in failed


# ── a compose file the box swapped for a FIFO: the TTL expiry runs this in the supervisor's tick ─


def _compose_that_opens_its_files(calls: list):
    """A stand-in for the compose client: it opens each ``-f`` file the way podman-compose
    does — a blocking ``open`` — unless it was given a timeout, where a FIFO makes it "run out"
    (``TimeoutExpired``, what ``subprocess.run`` raises when it kills a client stuck there)."""
    import stat

    def run(cmd, timeout=None, cwd=None, **_kw):
        if cmd[1:2] != ["compose"]:  # an engine probe: no compose file read
            return _FakeProc()
        calls.append((cmd, timeout))
        files = [Path(cwd or ".", cmd[i + 1]) for i, a in enumerate(cmd[:-1]) if a == "-f"]
        if timeout is None:
            for f in files:
                open(f).close()  # blocks until a writer comes: the hang under test
        elif any(stat.S_ISFIFO(os.stat(f).st_mode) for f in files):
            raise subprocess.TimeoutExpired(cmd, timeout)
        return _FakeProc()

    return run


@pytest.fixture
def fifo_compose(fake_repo, capture_stream, monkeypatch, special):
    """fake_repo's compose file a FIFO, its stack up, its compose client a stand-in that blocks on
    it (:func:`_compose_that_opens_its_files`). Yields the compose calls made, with their timeouts."""
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    calls: list = []
    monkeypatch.setattr(stack.subprocess, "run", _compose_that_opens_its_files(calls))
    special(fake_repo / "compose.podman.yml", "fifo")
    return calls


def test_a_compose_file_the_box_made_a_fifo_runs_out_the_deadline(fifo_compose, special):
    # The box can make a compose file a FIFO, and the client in the guest would wait on it for
    # ever: every compose call the reconcile makes carries the deadline, and running out is a
    # skipped reconcile, not a hang.
    lines: list[str] = []
    ok = special.promptly(
        lambda: stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lines.append)
    )
    assert ok is False
    assert fifo_compose and all(timeout is not None for _cmd, timeout in fifo_compose)
    assert any("skipped" in ln and "didn't answer" in ln for ln in lines), lines
    assert "skipped" in _host_log_lines()[-1]


def test_a_reconcile_a_refusal_stopped_is_not_reported_as_done(
    fake_repo, capture_stream, monkeypatch
):
    # A refusal meant for a verb (a staging that can't be done safely, a worktree gone) is a
    # SystemExit: caught, so the tick carries on, and reported as not reconciled.
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)

    def refuse(*_a, **_kw):
        raise SystemExit("✗ couldn't stage it")

    monkeypatch.setattr(stack, "_running_extra_profiles", refuse)
    lines: list[str] = []
    assert stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lines.append) is False
    assert any("couldn't stage it" in ln for ln in lines)


def test_reconcile_on_a_down_stack_says_so_in_the_host_log(fake_repo, capture_stream, monkeypatch):
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): False)
    assert stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lambda _l: None) is True
    (line,) = _host_log_lines()
    assert "[mode]" in line and " down — the mode applies on next `fy up`" in line


def test_reconcile_unions_running_extra_profiles(fake_repo, capture_stream, monkeypatch):
    # Profile-gated services a dev started OUTSIDE the mode system (just data-up) must be
    # re-rendered into the new posture too: their profile is unioned into the up.
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    monkeypatch.setattr(stack, "_running_extra_profiles", lambda ctx, deadline=None: ["data"])
    assert stack.reconcile_posture(_sig(""), _sig("metadata")) is True
    cmd = capture_stream[-1]
    assert cmd[cmd.index("--profile") + 1] == "data"


def test_reconcile_targets_bound_worktree(fake_repo, capture_stream, monkeypatch):
    wt = Path(f"{fake_repo}-worktrees") / "feat"
    wt.mkdir(parents=True)
    (wt / "foldyard.toml").write_text(_FAKE_TOML)
    (wt / "compose.podman.yml").write_text("services: {}\n")
    monkeypatch.setattr(config, "in_box", lambda: False)
    seen: dict[str, str] = {}

    def stack_is_up(ctx, ignore_services=frozenset()):
        seen["project"] = ctx.project
        seen["worktree"] = ctx.worktree
        return True

    monkeypatch.setattr(stack, "_stack_is_up", stack_is_up)
    monkeypatch.setattr(stack, "_offset", lambda name: 7)
    cfg = config.resolve(worktree="feat", repo=wt)

    stack.reconcile_posture(_sig(""), _sig("metadata"), cfg=cfg)

    assert capture_stream  # the up ran
    assert seen == {"project": "tangible-podman-feat", "worktree": "feat"}


# ── the stack-down posture-service path (Plugin.mode_services) ─
# A posture flip must never start the heavy stack (the guardrail above) — but the tiny services
# a rung is ENFORCED by (the gcp metadata emulator) must materialize even when the stack is
# down: the 2026-08-07 gcp=user-in-a-fresh-worktree trap left `fy mode` reading as granted
# while the box couldn't mint a single token, because the worktree's emulator only ever
# existed after a full `fy up`.


def test_reconcile_stack_down_materializes_posture_services(fake_repo, capture_stream, monkeypatch):
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": {"gcp": "user", "github": "off"}})
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): False)
    ok = stack.reconcile_posture(_sig(""), _sig("metadata"))
    assert ok is True
    # ONLY the declared posture service comes up — never the whole stack, never a build.
    cmd = capture_stream[-1]
    assert cmd[-3:] == ["up", "-d", "metadata-emulator"]
    assert not any("--build" in c for c in capture_stream)


def test_reconcile_stack_down_posture_service_failure_reported(
    fake_repo, capture_stream, monkeypatch
):
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": {"gcp": "logs", "github": "off"}})
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): False)
    capture_stream.rc["value"] = 9
    lines: list[str] = []
    assert stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lines.append) is False
    assert any("mode service start failed" in ln and "9" in ln for ln in lines)


def test_reconcile_stack_down_reaps_dropped_posture_service(fake_repo, capture_stream, monkeypatch):
    # gcp → off with ONLY the emulator running (its stack no longer is): the flip reaps it — a
    # zero-secret posture must not keep an identity emulator around — and starts nothing.
    # fake_repo's mocked mode is gcp=off; the engine probes are scripted to show a lone running
    # emulator container.
    monkeypatch.setattr(config, "in_box", lambda: False)
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc = _FakeProc()
        proc.stdout = _engine_lists(cmd, [("eee", "metadata-emulator")]) or ""
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): False)
    lines: list[str] = []
    assert stack.reconcile_posture(_sig("metadata"), _sig(""), sink=lines.append) is True
    assert ["podman", "rm", "-f", "eee"] in calls
    assert capture_stream == []  # nothing started
    assert any("level dropped" in ln and "metadata-emulator" in ln for ln in lines)


def test_the_dropped_mode_service_reap_removes_only_ids_the_engine_gave(
    fake_repo, capture_stream, monkeypatch
):
    # The same line-per-container read as the orphan sweep: a label's second line named a
    # container of the box's choosing as a dropped emulator.
    monkeypatch.setattr(config, "in_box", lambda: False)
    calls: list[list[str]] = []
    hostile = "web\nother-project-db metadata-emulator"

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc = _FakeProc()
        proc.stdout = _engine_lists(cmd, [("eee", "metadata-emulator"), ("fff", hostile)]) or ""
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): False)
    assert stack.reconcile_posture(_sig("metadata"), _sig(""), sink=lambda _l: None) is True
    assert [c for c in calls if c[1] == "rm"] == [["podman", "rm", "-f", "eee"]]
    # Running ones only (no `-a`: a stopped emulator serves nothing), and only this project's.
    project = f"label=com.docker.compose.project={stack.resolve().project}"
    ps = ["podman", "ps", "--filter", project, "--format", "json"]
    assert [c for c in calls if c[1] == "ps"] == [ps]


def test_stack_is_up_ignores_posture_services(fake_repo, monkeypatch):
    # A lone posture service (the emulator the reconcile itself started) must not read as "the
    # stack is up" — that would turn the NEXT posture flip into a full-stack `up -d`.
    def world(ps: str, inspect: str):
        def fake_run(cmd, **kw):
            proc = _FakeProc()
            if cmd[1] == "ps":
                proc.stdout = ps
            elif cmd[1] == "inspect":
                proc.stdout = inspect
            return proc

        monkeypatch.setattr(stack.subprocess, "run", fake_run)

    ctx = _fake_ctx(fake_repo, {})
    world("proj-metadata\n", "metadata-emulator\n")
    assert stack._stack_is_up(ctx, {"metadata-emulator"}) is False
    world("proj-metadata\nproj-app\n", "metadata-emulator\napp\n")
    assert stack._stack_is_up(ctx, {"metadata-emulator"}) is True
    # An unlabeled/manual project container fails safe toward NOT starting the heavy stack.
    world("proj-metadata\n", "")
    assert stack._stack_is_up(ctx, {"metadata-emulator"}) is False
    # A failed/short inspect probe has the same fail-safe answer.
    world("proj-metadata\nproj-app\n", "metadata-emulator\n")
    assert stack._stack_is_up(ctx, {"metadata-emulator"}) is False
    # and without ignore_services the behavior is unchanged: any project container counts
    world("proj-metadata\n", "")
    assert stack._stack_is_up(ctx) is True


# ── the targeted orphan sweep (the reconcile's --remove-orphans replacement) ─
# `up --remove-orphans` is BANNED on the reconcile: the bundled podman-compose implements it
# via an internal down that removes every project container (see _remove_orphan_containers's
# docstring). These pin the replacement's exact engine sequence and its fail-safe edges.


_SERVICE = "com.docker.compose.service"


def _engine_lists(cmd, containers: list[tuple[str, str | None]]) -> str | None:
    """What the engine prints for a ``ps``/``inspect`` of ``containers`` (``(id, service label)``,
    None for no label), in the format ``cmd`` asks for: the per-line template and the JSON alike,
    so a label is rendered the way the engine renders it, newline and all. None for anything
    else."""
    fmt = cmd[cmd.index("--format") + 1] if "--format" in cmd else "json"
    if cmd[1] == "ps" and fmt == "json":
        rows = [
            {"Id": cid, "Labels": {} if svc is None else {_SERVICE: svc}} for cid, svc in containers
        ]
        return json.dumps(rows)
    if cmd[1] == "ps" and fmt == "{{.ID}}":
        return "".join(f"{cid}\n" for cid, _ in containers)
    if (
        cmd[1] == "inspect"
        and fmt == '{{.Id}} {{index .Config.Labels "com.docker.compose.service"}}'
    ):
        return "".join(f"{cid} {'<no value>' if svc is None else svc}\n" for cid, svc in containers)
    return None


def _orphan_world(
    monkeypatch,
    *,
    services: str,
    containers: list[tuple[str, str | None]],
    rm_stderr: str | None = None,
):
    """Script the sweep's probes (compose config --services, then the engine's listing of
    ``containers``) and record every command; returns the recorded call list. ``rm_stderr``
    makes the engine refuse the removal with it."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc = _FakeProc()
        if "config" in cmd and "--services" in cmd:
            proc.stdout = services
        elif (listed := _engine_lists(cmd, containers)) is not None:
            proc.stdout = listed
        elif cmd[1] == "rm" and rm_stderr is not None:
            proc.returncode, proc.stderr = 125, rm_stderr
        return proc

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    return calls


def test_orphan_sweep_removes_only_departed_services(fake_repo, monkeypatch):
    calls = _orphan_world(
        monkeypatch,
        services="app\npostgres\n",
        containers=[("aaa", "app"), ("bbb", "metadata"), ("ccc", "postgres")],
    )
    lines: list[str] = []
    stack._remove_orphan_containers(_fake_ctx(fake_repo, {}), lines.append)
    rms = [c for c in calls if c[1] == "rm"]
    assert rms == [["podman", "rm", "-f", "bbb"]]  # ONLY the departed service's container
    assert any("metadata" in ln for ln in lines)  # named in the sweep announcement
    # Stopped containers too (`-a`: an exited orphan is still one), and only this project's.
    project = "label=com.docker.compose.project=tangible-podman"
    ps = ["podman", "ps", "-a", "--filter", project, "--format", "json"]
    assert [c for c in calls if c[1] == "ps"] == [ps]


def test_a_refused_orphan_removal_is_reported_and_takes_no_dependent_with_it(
    fake_repo, monkeypatch
):
    # No `--depend`: it would also remove a live container that still `--requires` the orphan,
    # after `up` has finished, so nothing would recreate it. The refusal is reported instead.
    calls = _orphan_world(
        monkeypatch,
        services="app\n",
        containers=[("aaa", "app"), ("bbb", "metadata")],
        rm_stderr="Error: container bbb has dependent containers which must be removed before it",
    )
    lines: list[str] = []
    stack._remove_orphan_containers(_fake_ctx(fake_repo, {}), lines.append)
    assert [c for c in calls if c[1] == "rm"] == [["podman", "rm", "-f", "bbb"]]
    assert any("has dependent containers" in ln for ln in lines)


def test_orphan_sweep_names_a_box_chosen_service_inert(fake_repo, monkeypatch):
    """A box can create a container on its engine with the project's labels and any service label
    it likes: the announcement shows it with its control characters as escapes."""
    evil = "x\x1b]52;c;aGk=\x07\x9b2J\N{RIGHT-TO-LEFT OVERRIDE}"
    calls = _orphan_world(monkeypatch, services="app\n", containers=[("aaa", evil)])
    lines: list[str] = []
    stack._remove_orphan_containers(_fake_ctx(fake_repo, {}), lines.append)
    assert [c for c in calls if c[1] == "rm"] == [["podman", "rm", "-f", "aaa"]]
    shown = "\n".join(lines)
    assert "x\\x1b]52" in shown
    assert not {"\x1b", "\x07", "\x9b", "\N{RIGHT-TO-LEFT OVERRIDE}"} & set(shown)


def test_orphan_sweep_removes_only_ids_the_engine_gave_whatever_a_label_holds(
    fake_repo, monkeypatch
):
    # Read a line per container, a service label holding a newline started a line of its own,
    # and its first word went into `rm -f` as an id: here another project's container, and an
    # option that takes every container on the engine with it.
    hostile = "app\nother-project-db gone\n--all gone"
    calls = _orphan_world(
        monkeypatch, services="app\n", containers=[("aaa", hostile), ("bbb", "app")]
    )
    stack._remove_orphan_containers(_fake_ctx(fake_repo, {}), lambda _ln: None)
    assert [c for c in calls if c[1] == "rm"] == [["podman", "rm", "-f", "aaa"]]


def test_orphan_sweep_fails_safe_on_empty_render_and_unlabeled_containers(fake_repo, monkeypatch):
    # A failed/empty `config --services` render must remove NOTHING — an over-eager sweep here
    # is exactly the podman-compose bug this helper replaces.
    calls = _orphan_world(monkeypatch, services="", containers=[("aaa", "metadata")])
    stack._remove_orphan_containers(_fake_ctx(fake_repo, {}), lambda _ln: None)
    assert not any(c[1] == "rm" for c in calls)
    # Containers with no service label (or an empty one) are never orphans.
    calls = _orphan_world(monkeypatch, services="app\n", containers=[("aaa", ""), ("bbb", None)])
    stack._remove_orphan_containers(_fake_ctx(fake_repo, {}), lambda _ln: None)
    assert not any(c[1] == "rm" for c in calls)


def test_the_orphan_sweep_has_a_budget_of_its_own(fake_repo, capture_stream, monkeypatch):
    # The reconcile's one deadline can be spent by the `up` (a pull): the sweep after it still
    # gets a minute, not the ~0.1 s left.
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    monkeypatch.setattr(stack, "RECONCILE_TIMEOUT", 0.0)  # spent before the sweep
    given: list = []

    def fake_run(cmd, timeout=None, **_kw):
        if "--services" in cmd:
            given.append(timeout)
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lambda _l: None)
    assert given and given[0] > stack.ORPHAN_SWEEP_BUDGET - 5  # a minute, less the time it took


@pytest.mark.parametrize("how", ["timeout", "failed render"])
def test_an_orphan_sweep_that_didnt_happen_says_so(fake_repo, monkeypatch, how):
    def fake_run(cmd, timeout=None, **_kw):
        if "--services" in cmd:
            if how == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout or 1)
            proc = _FakeProc()
            proc.returncode = 1
            return proc
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    lines: list[str] = []
    skipped = stack._remove_orphan_containers(_fake_ctx(fake_repo, {}), lines.append)
    assert skipped and any("left the rendered config" in ln and "skipped" in ln for ln in lines)


# ── running-profile discovery (the `data` workers must survive posture reconciles) ─


def test_compose_ps_services_parses_ndjson_and_array():
    ndjson = '{"Service":"queue-worker"}\n{"Service":"graph-api"}\nnot-json\n'
    assert stack._compose_ps_services(ndjson) == {"queue-worker", "graph-api"}
    array = '[{"Service":"app"},{"Service":""},{"Name":"x"}]'
    assert stack._compose_ps_services(array) == {"app"}
    assert stack._compose_ps_services("") == set()


def test_compose_ps_services_reads_podman_compose_rows():
    # #33: the bundled podman-compose's `ps --format json` is `podman ps -a --format json` —
    # no `Service` key (the service is a label) and exited containers included. Reading only
    # `Service` made every running profile invisible, so a posture reconcile never re-rendered
    # the `data` workers.
    rows = [
        {"Labels": {"com.docker.compose.service": "queue-worker"}, "State": "running"},
        {"Labels": {"com.docker.compose.service": "graph-api"}, "State": "running"},
        {"Labels": {"com.docker.compose.service": "e2e-app"}, "State": "exited"},
        {"Labels": None, "State": "running"},
    ]
    assert stack._compose_ps_services(json.dumps(rows)) == {"queue-worker", "graph-api"}


def test_compose_ps_crashed_is_a_non_zero_exit_that_no_stop_signal_explains():
    # Crashed = exited on its own with a failure. Exit 0 finished; 130/137/143 are what Ctrl-C,
    # `stop`'s SIGTERM and its SIGKILL escalation leave — someone stopped it, so a heal must not
    # bring it back. Both providers' row shapes: docker compose's `Service`, podman's label.
    rows = [
        {"Service": "app", "State": "exited", "ExitCode": 1},
        {"Labels": {"com.docker.compose.service": "worker"}, "State": "exited", "ExitCode": 2},
        {"Service": "done", "State": "exited", "ExitCode": 0},
        {"Service": "stopped", "State": "exited", "ExitCode": 143},
        {"Service": "killed", "State": "exited", "ExitCode": 137},
        {"Service": "interrupted", "State": "exited", "ExitCode": 130},
        {"Service": "up", "State": "running", "ExitCode": 0},
        {"Service": "never-started", "State": "created", "ExitCode": 0},
        {"Service": "odd", "State": "exited"},
    ]
    assert stack._compose_ps_crashed(json.dumps(rows)) == {"app", "worker"}
    ndjson = "\n".join(json.dumps(r) for r in rows[:3])
    assert stack._compose_ps_crashed(ndjson) == {"app", "worker"}
    assert stack._compose_ps_crashed("") == set()
    assert stack._compose_ps_crashed("Error: something odd\n") == set()


def test_crashed_services_lists_stopped_containers(fake_repo, monkeypatch):
    # podman-compose's `ps` IS `podman ps -a` already, and its parser refuses `-a`.
    import types

    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        out = '[{"Service": "app", "State": "exited", "ExitCode": 1}]'
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(stack, "_run", fake_run)
    ctx = stack.resolve(no_machine=True)
    assert stack._crashed_services(ctx) == {"app"}
    assert calls[-1][-3:] == ["ps", "--format", "json"]


def test_crashed_services_fails_safe_to_none_crashed(fake_repo, monkeypatch):
    # A probe that can't answer revives nothing: the heal then refreshes what runs, as before.
    import types

    monkeypatch.setattr(
        stack, "_run", lambda cmd, **kw: types.SimpleNamespace(returncode=1, stdout="", stderr="")
    )
    assert stack._crashed_services(stack.resolve(no_machine=True)) == set()

    def _boom(cmd, **kw):
        raise OSError("engine gone")

    monkeypatch.setattr(stack, "_run", _boom)
    assert stack._crashed_services(stack.resolve(no_machine=True)) == set()


def test_compose_ps_services_cannot_read_garbage_as_nothing_running():
    # An empty set means "the engine says nothing runs"; output that parses to no row at all
    # says nothing, and must not skip a heal as if it did.
    assert stack._compose_ps_services("Error: something odd\n") is None
    assert stack._compose_ps_services("[]") == set()
    assert stack._compose_ps_services("") == set()


def _fake_ctx(fake_repo, env: dict[str, str]) -> stack.Context:
    return stack.Context(
        main=fake_repo,
        env=env,
        compose=["podman", "compose"],
        app="app",
        project="tangible-podman",
        worktree="",
    )


def test_profile_flags_reasserts_actives_alongside_extras(fake_repo):
    # Compose ignores COMPOSE_PROFILES the moment any --profile flag is passed, so extras must
    # carry the posture-derived actives with them; no extras → no flags (env alone rules).
    ctx = _fake_ctx(fake_repo, {"COMPOSE_PROFILES": "metadata,cloudsql"})
    assert stack._profile_flags(ctx, None) == []
    assert stack._profile_flags(ctx, ["data"]) == [
        "--profile",
        "metadata",
        "--profile",
        "cloudsql",
        "--profile",
        "data",
    ]
    assert stack._profile_flags(_fake_ctx(fake_repo, {}), ["data", "data"]) == [
        "--profile",
        "data",
    ]


def test_running_extra_profiles_discovers_from_compose(fake_repo, monkeypatch):
    # queue-worker (profile `data`) is running; profile `e2e` has no running service; the active
    # `metadata` profile is excluded. Read from the -f files themselves, not `config --profiles`:
    # the bundled podman-compose has no such flag (exit 2), so discovery always came back empty
    # there — profile-gated services were never re-rendered, and the reconcile's orphan sweep
    # took a running one for departed. Profiles APPEND across -f files (podman-compose's list
    # merge, and compose-spec's for sequences), and discovery adds as few as it can: graph-api
    # (old ∪ data) is already enabled by queue-worker's `data`, so `old` — whose other services
    # an unscoped reconcile `up` would start — stays out.
    base = fake_repo / "compose.base.yml"
    base.write_text(
        "services:\n"
        "  app: {image: a}\n"
        "  queue-worker: {image: q, profiles: [data]}\n"
        "  e2e-app: {image: e, profiles: [e2e]}\n"
        "  metadata-emulator: {image: m, profiles: [metadata]}\n"
        "  graph-api: {image: g, profiles: [old]}\n"
    )
    overlay = fake_repo / "compose.overlay.yml"
    overlay.write_text("services:\n  graph-api: {profiles: [data]}\n  app: {environment: {}}\n")
    ctx = stack.Context(
        main=fake_repo,
        env={"COMPOSE_PROFILES": "metadata"},
        compose=["podman", "compose", "-f", str(base), "-f", str(overlay)],
        app="app",
        project="p",
        worktree="",
    )
    running = {"app", "queue-worker", "graph-api", "metadata-emulator"}
    monkeypatch.setattr(stack, "_running_services", lambda ctx, deadline=None: running)
    assert stack._service_profiles(ctx)["graph-api"] == ["old", "data"]
    assert stack._running_extra_profiles(ctx) == ["data"]
    running.add("e2e-app")
    assert stack._running_extra_profiles(ctx) == ["data", "e2e"]
    overlay.write_text("services: [broken")  # unreadable -f file → best-effort []
    assert stack._running_extra_profiles(ctx) == []


def test_running_extra_profiles_leaves_out_what_only_the_mode_wanted(fake_repo, monkeypatch):
    # The metadata emulator (`metadata`) and the Cloud SQL proxy (`cloudsql`) run because a level
    # wanted them: once none does, re-rendering mustn't keep them alive as if you had started
    # them. Your own profile (`data`) stays, and so does a service that is also in one of yours.
    base = fake_repo / "compose.base.yml"
    base.write_text(
        "services:\n"
        "  app: {image: a}\n"
        "  queue-worker: {image: q, profiles: [data]}\n"
        "  metadata-emulator: {image: m, profiles: [metadata]}\n"
        "  cloudsql-proxy: {image: c, profiles: [cloudsql]}\n"
        "  graph-api: {image: g, profiles: [metadata, data]}\n"
    )
    ctx = stack.Context(
        main=fake_repo,
        env={"COMPOSE_PROFILES": ""},
        compose=["podman", "compose", "-f", str(base)],
        app="app",
        project="p",
        worktree="",
    )
    running = {"app", "queue-worker", "metadata-emulator", "cloudsql-proxy", "graph-api"}
    monkeypatch.setattr(stack, "_running_services", lambda ctx, deadline=None: running)
    monkeypatch.setattr(stack.devmode, "read", lambda *a, **k: {"mode": {}})
    monkeypatch.setattr(
        stack.devmode.registry(),
        "compose_profiles",
        lambda: frozenset({"metadata", "cloudsql"}),
    )
    assert stack._running_extra_profiles(ctx) == ["data"]
    assert stack._dropped_mode_services(ctx) == {"metadata-emulator", "cloudsql-proxy"}
    ctx.env["COMPOSE_PROFILES"] = "metadata"  # a level wants the emulator: it's no extra at all
    assert stack._running_extra_profiles(ctx) == ["data"]
    assert stack._dropped_mode_services(ctx) == {"cloudsql-proxy"}


def test_running_extra_profiles_also_spans_the_services_named(fake_repo, monkeypatch):
    # The heal revives a CRASHED service too, and a crashed one isn't running: naming it enables
    # its profile even when nothing else in that profile runs.
    base = fake_repo / "compose.base.yml"
    base.write_text("services:\n  app: {image: a}\n  queue-worker: {image: q, profiles: [data]}\n")
    ctx = stack.Context(
        main=fake_repo,
        env={},
        compose=["podman", "compose", "-f", str(base)],
        app="app",
        project="p",
        worktree="",
    )
    monkeypatch.setattr(stack, "_running_services", lambda ctx, deadline=None: {"app"})
    assert stack._running_extra_profiles(ctx) == []
    assert stack._running_extra_profiles(ctx, also={"queue-worker"}) == ["data"]
    monkeypatch.setattr(stack, "_running_services", lambda ctx, deadline=None: set())
    assert stack._running_extra_profiles(ctx, also={"queue-worker"}) == ["data"]


def test_up_unions_running_extra_profiles(fake_repo, capture_run, monkeypatch):
    # `fy up` after a posture change must re-render running profile-gated services too — the
    # user-visible symptom was data workers keeping their old identity across fy up.
    monkeypatch.setattr(stack, "_running_extra_profiles", lambda ctx, deadline=None: ["data"])
    assert stack.up() == 0
    up_calls = [c for c in _composes(capture_run) if "up" in c]
    assert up_calls and "--profile" in up_calls[0]
    assert up_calls[0][up_calls[0].index("--profile") + 1] == "data"


_SHAPED_PROFILE = "data\x1b]52;c;ZXZpbA==\x07\x1b[2J"


def test_a_running_profiles_name_reaches_you_inert_from_up(
    fake_repo, capture_run, monkeypatch, capsys
):
    # Profile names come from the compose files, read in the guest: the box's to choose.
    monkeypatch.setattr(
        stack, "_running_extra_profiles", lambda ctx, deadline=None: [_SHAPED_PROFILE]
    )
    assert stack.up() == 0
    out, err = capsys.readouterr()
    assert "including running profile(s): data" in out and "\x1b" not in out
    assert "--profile 'data" in err and "\x1b" not in err  # the echoed compose command too


def test_a_running_profiles_name_reaches_you_inert_from_a_reconcile(
    fake_repo, capture_stream, monkeypatch
):
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    monkeypatch.setattr(
        stack, "_running_extra_profiles", lambda ctx, deadline=None: [_SHAPED_PROFILE]
    )
    lines: list[str] = []
    assert stack.reconcile_posture(_sig(""), _sig("metadata"), sink=lines.append) is True
    [said] = [ln for ln in lines if "keeping running" in ln]
    assert "keeping running: data" in said
    assert any("--profile 'data" in ln for ln in lines)  # the echoed compose command
    assert not [ln for ln in lines if "\x1b" in ln], lines


def test_compose_overlays_stacks_plugins_then_env_extra_and_filters_missing(monkeypatch, tmp_path):
    """stack._compose_overlays: plugin overlays first (existing files only), then manual
    FOLDYARD_COMPOSE_EXTRA entries (os.pathsep-joined) LAST so an explicit override wins; relative
    entries resolve against `base`, and any missing file is dropped."""
    a = tmp_path / "a.yml"
    a.write_text("services: {}\n")
    b = tmp_path / "b.yml"
    b.write_text("services: {}\n")
    (tmp_path / "rel.yml").write_text("services: {}\n")

    class _Reg:
        def compose_overlays(self, mode):
            return [str(a), str(tmp_path / "missing.yml")]  # one real, one bogus (dropped)

    monkeypatch.setattr("foldyard.plugins.registry", lambda *a, **k: _Reg())
    monkeypatch.setenv("FOLDYARD_COMPOSE_EXTRA", os.pathsep.join([str(b), "rel.yml"]))

    out = stack._compose_overlays({"gcp": "sa"}, base=tmp_path)
    assert out == [str(a), str(b), str(tmp_path / "rel.yml")]

    monkeypatch.delenv("FOLDYARD_COMPOSE_EXTRA")
    assert stack._compose_overlays({"gcp": "sa"}, base=tmp_path) == [str(a)]


# ── the compose client never sees the host's environment ────────────────────────────────────
# The compose client runs HOST-side over box-writable compose files: `${VAR}` interpolation and a
# bare `environment: [VAR]` / build `args: [VAR]` read the client's own environment and hand the
# values to containers the box inspects. The supervisor merges host.env into its os.environ every
# tick and renders the tree's compose on a capability heal (`recreate_services`), so a planted
# `${GH_PEM_B64}` reached a container unattended. Every engine/compose subprocess now starts from
# an allowlist, never os.environ. Mutation that must turn these red: `resolve()` building its env
# from `os.environ` again; dropping the host.env subtraction in `_host_passthrough`.

_SECRET = "fy-test-secret-value"


@pytest.fixture
def env_seen(monkeypatch):
    """The env every subprocess.run call was handed (the engine is faked)."""
    seen: list[dict] = []

    def fake_run(cmd, **kw):
        seen.append(dict(kw.get("env") or {}))
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    return seen


def test_the_compose_env_carries_no_host_secret(fake_repo, monkeypatch):
    monkeypatch.setenv("GH_PEM_B64", _SECRET)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    env = stack.resolve().env
    assert _SECRET not in env.values()
    # …but the client still runs: the path, the socket and foldyard's own resolved vars are there.
    assert env["PATH"] == os.environ["PATH"]
    assert env["PODMAN_PROJECT"] == "tangible-podman"
    assert env["APP_PORT"] == "3000"
    assert env["CONTAINER_HOST"] == env["DOCKER_HOST"]


def test_a_heal_renders_compose_without_the_supervisors_secrets(
    fake_repo, env_seen, running_services, monkeypatch
):
    monkeypatch.setenv("GH_PEM_B64", _SECRET)  # what load_host_env leaves in the supervisor
    ok, _summary = stack.recreate_services(["queue-worker"])
    assert ok is True and env_seen
    assert all(_SECRET not in env.values() for env in env_seen)


def test_host_env_keys_never_pass_even_under_an_allowlisted_name(fake_repo, monkeypatch, tmp_path):
    host_env = tmp_path / "host.env"
    host_env.write_text(f"COMPOSE_TOKEN={_SECRET}\n")
    monkeypatch.setenv("FOLDYARD_HOST_ENV", str(host_env))
    monkeypatch.setenv("COMPOSE_TOKEN", _SECRET)  # as the supervisor's load leaves it
    monkeypatch.setenv("COMPOSE_PARALLEL_LIMIT", "4")  # an operator's own compose setting
    env = stack.resolve().env
    assert "COMPOSE_TOKEN" not in env
    assert env["COMPOSE_PARALLEL_LIMIT"] == "4"


def test_declared_compose_env_names_pass_through(fake_repo, monkeypatch, tmp_path):
    # The opt-in for a stack that means to read the operator's env (a registry token for a build
    # arg): named in the ADOPTED foldyard.toml, so the box can't widen it — even a host.env key.
    toml = fake_repo / "foldyard.toml"
    toml.write_text(toml.read_text().replace("[ports]", 'compose_env = ["NPM_TOKEN"]\n\n[ports]'))
    config.clear_caches()
    host_env = tmp_path / "host.env"
    host_env.write_text(f"NPM_TOKEN={_SECRET}\n")
    monkeypatch.setenv("FOLDYARD_HOST_ENV", str(host_env))
    monkeypatch.setenv("NPM_TOKEN", _SECRET)
    monkeypatch.setenv("OTHER_TOKEN", _SECRET)
    env = stack.resolve().env
    assert env["NPM_TOKEN"] == _SECRET
    assert "OTHER_TOKEN" not in env


@pytest.mark.parametrize("name", ["CONTAINER_HOST", "CONTAINER_CONNECTION", "DOCKER_HOST"])
def test_the_operators_engine_selection_passes_through_without_the_machine(
    fake_repo, monkeypatch, name
):
    # With no machine to name a socket, `resolve(no_machine=True)` — the supervisor's posture
    # reconcile, the reconcile stack scope — reaches the engine only through the one the
    # operator's env names. Dropping it made `_stack_is_up` read an up stack as down, and a mode
    # flip never re-rendered it (the Lima host e2e, run 36280198001). Mutation: remove `name` from
    # `_PASSTHROUGH`.
    for var in ("CONTAINER_HOST", "CONTAINER_CONNECTION", "DOCKER_HOST"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(machine, "socket", lambda: "")
    monkeypatch.setenv(name, "unix:///nonexistent/fy-operator.sock")
    env = stack.resolve(no_machine=True).env
    assert env[name] == "unix:///nonexistent/fy-operator.sock"


def test_the_reconcile_reads_the_engine_up_built_on(fake_repo, monkeypatch):
    # With a machine, `resolve(no_machine=True)` names the socket exactly as `up` does: a preset
    # DOCKER_HOST is the socket as is, anything else yields to the machine's — `up` exported the
    # machine's over an operator's CONTAINER_HOST, so the reconcile must look where it built.
    monkeypatch.delenv("DOCKER_HOST")
    monkeypatch.setenv("CONTAINER_HOST", "unix:///nonexistent/fy-operator.sock")
    _never_ensure(monkeypatch)
    assert stack.resolve(no_machine=True).env["CONTAINER_HOST"] == "unix:///fake.sock"
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent/fy-preset.sock")
    env = stack.resolve(no_machine=True).env
    assert env["DOCKER_HOST"] == env["CONTAINER_HOST"] == "unix:///nonexistent/fy-preset.sock"


# ── stranded dependents (podman-compose 1.6.0's up/down disagreement) ──────────────────────
# `up`'s internal `down` removes EVERY dependent of a service it recreates, but `up` only
# re-creates the dependents that were RUNNING — a stopped one is removed and never re-created,
# and whatever `--requires` it then fails to create.

_GRAPH = {"app": set(), "sim": {"app"}, "worker": {"sim", "app"}}


def _cnt(service: str, *, hash_: str = "same", exited: bool = True) -> dict:
    return {"name": f"p-{service}", "service": service, "hash": hash_, "exited": exited}


def test_a_stopped_dependent_of_a_recreated_service_is_stranded():
    # The Tangible incident: a stopped stack, app + worker changed, sim unchanged — down
    # removes the sim as app's dependent, up skips it, the worker's create then fails.
    containers = [_cnt("app", hash_="old"), _cnt("sim"), _cnt("worker", hash_="old")]
    desired = {"app": "new", "sim": "same", "worker": "new"}
    assert stack._stranded_dependents(_GRAPH, containers, desired) == ["p-sim"]


def test_stranding_follows_dependents_transitively():
    graph = {"app": set(), "sim": {"app"}, "worker": {"sim"}}
    containers = [_cnt("app", hash_="old"), _cnt("sim"), _cnt("worker")]
    desired = {"app": "new", "sim": "same", "worker": "same"}
    assert stack._stranded_dependents(graph, containers, desired) == ["p-sim", "p-worker"]


def test_a_running_dependent_is_left_to_compose():
    # podman-compose recreates running dependents itself.
    containers = [_cnt("app", hash_="old"), _cnt("sim", exited=False), _cnt("worker")]
    desired = {"app": "new", "sim": "same", "worker": "same"}
    assert stack._stranded_dependents(_GRAPH, containers, desired) == ["p-worker"]


def test_nothing_is_stranded_when_nothing_is_recreated():
    containers = [_cnt("app"), _cnt("sim"), _cnt("worker")]
    desired = {"app": "same", "sim": "same", "worker": "same"}
    assert stack._stranded_dependents(_GRAPH, containers, desired) == []


def test_a_service_outside_the_render_is_never_stranded():
    # An orphan's service isn't in `desired` — compose ignores it, and so do we.
    containers = [_cnt("app", hash_="old"), _cnt("gone")]
    graph = {"app": set(), "gone": {"app"}}
    assert stack._stranded_dependents(graph, containers, {"app": "new"}) == []


def _pc_labels(service: str, config_hash: str) -> dict:
    """The labels podman-compose 1.6.0 stamps on a container it creates (its
    ``container_names_by_service`` + ``podman_compose_labels``), trimmed to the ones it reads."""
    return {
        "io.podman.compose.project": "tangible-podman",
        "com.docker.compose.project": "tangible-podman",
        "io.podman.compose.config-hash": config_hash,
        "io.podman.compose.service": service,
        "com.docker.compose.service": service,
    }


def _stranded_stack(
    monkeypatch,
    desired: dict | None,
    drop: tuple[str, ...] = (),
    rm_fails: bool = False,
    outsider: bool = False,
):
    """An engine holding a stopped app (stale hash) + a stopped sim that depends on it; ``drop``
    removes those labels from the sim, ``rm_fails`` makes the engine refuse the removal, and
    ``outsider`` adds another project's container that `--requires` the sim."""
    import types

    from foldyard import confighash

    labels = {svc: _pc_labels(svc, "old" if svc == "app" else "same") for svc in ("app", "sim")}
    for label in drop:
        del labels["sim"][label]
    ps = [
        {
            "Id": f"id-{svc}",
            "Names": [f"tangible-podman-{svc}"],
            "Exited": True,
            "Labels": labels[svc],
        }
        for svc in ("app", "sim")
    ]
    deps = {"id-app": [], "id-sim": ["id-app"]}
    if outsider:
        ps.append(
            {
                "Id": "id-ext",
                "Names": ["elsewhere-tool"],
                "Exited": False,
                "Labels": {"io.podman.compose.project": "elsewhere"},
            }
        )
        deps["id-ext"] = ["id-sim"]
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[1:3] == ["ps", "-a"] and "json" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(ps), stderr="")
        if cmd[1:2] == ["inspect"] and any("Dependencies" in a for a in cmd):
            lines = [f"{cid} {json.dumps(deps[cid])}" for cid in cmd if cid in deps]
            return types.SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")
        if rm_fails and cmd[1:2] == ["rm"]:
            refusal = (
                "\x1b[31mError: container 1a2b has dependent containers\n"
                "which must be removed before it\x1b[0m\n"
            )
            return types.SimpleNamespace(returncode=125, stdout="", stderr=refusal)
        return _FakeProc()

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    monkeypatch.setattr(confighash, "desired", lambda *a, **k: (desired, ""))
    monkeypatch.setattr(
        stack,
        "_render_config",
        lambda *a, **k: {"services": {"app": {}, "sim": {"depends_on": {"app": {}}}}},
    )
    monkeypatch.setattr(stack, "_watch_for", lambda *a, **k: None)  # not what these test
    return calls


def test_up_removes_stranded_dependents_before_compose_up(fake_repo, monkeypatch):
    # `--depend`: podman removes the names one `rm` lists in parallel, so a stranded sim whose
    # stranded worker `--requires` it is refused in either order (podman 5.8.9, measured), and
    # the sim then strands for real: compose's `up` skips creating it and waits forever on its
    # health. Its dependents are all downstream of a recreated service, so compose's own `down`
    # would remove them anyway.
    calls = _stranded_stack(monkeypatch, {"app": "new", "sim": "same"})
    assert stack.up() == 0
    rm = next(c for c in calls if c[:3] == ["podman", "rm", "-f"])
    assert rm == ["podman", "rm", "-f", "--depend", "tangible-podman-sim"]
    up_idx = next(i for i, c in enumerate(calls) if "compose" in c and "up" in c)
    assert calls.index(rm) < up_idx


def test_unrecreated_dependents_follow_the_engines_graph_transitively():
    # The engine's own `.Dependencies` (`--requires` and `--network container:` alike), so an
    # edge the rendered config doesn't model still counts.
    containers = [
        {"id": "s", "name": "p-sim", "project": "p", "service": "sim", "deps": []},
        {"id": "w", "name": "p-worker", "project": "p", "service": "worker", "deps": ["s"]},
        {"id": "x", "name": "x-tool", "project": "x", "service": "tool", "deps": ["w"]},
        {"id": "n", "name": "loose", "project": "", "service": "", "deps": []},
    ]
    services = {"sim", "worker"}
    assert stack._unrecreated_dependents({"s"}, containers, "p", services) == ["x-tool"]
    assert stack._unrecreated_dependents({"s"}, containers[:2], "p", services) == []


def test_a_dependent_whose_service_left_the_config_is_not_recreated():
    # Same project, but compose has no service to recreate it from (an orphan).
    containers = [
        {"id": "s", "name": "p-sim", "project": "p", "service": "sim", "deps": []},
        {"id": "o", "name": "p-gone", "project": "p", "service": "gone", "deps": ["s"]},
    ]
    assert stack._unrecreated_dependents({"s"}, containers, "p", {"sim"}) == ["p-gone"]


def test_a_dependent_outside_the_project_stops_up_before_any_removal(
    fake_repo, monkeypatch, capsys
):
    # `rm --depend` would take another project's container too, and compose here would never
    # recreate it: refuse instead, before compose can hang on the stranded sim.
    calls = _stranded_stack(monkeypatch, {"app": "new", "sim": "same"}, outsider=True)
    assert stack.up() != 0
    assert not any(c[1:2] == ["rm"] for c in calls)
    assert not any("compose" in c and "up" in c for c in calls)
    assert "elsewhere-tool" in capsys.readouterr().err


def test_a_refused_stranded_removal_stops_up_before_compose(fake_repo, monkeypatch, capsys):
    # Starting compose with the sim still there is the hang this sweep exists to prevent.
    calls = _stranded_stack(monkeypatch, {"app": "new", "sim": "same"}, rm_fails=True)
    assert stack.up() != 0
    err = capsys.readouterr().err
    assert "has dependent containers which must be removed before it" in err
    assert "\x1b" not in err  # engine-relayed text reaches the terminal stripped
    assert "fy down && fy up" in err
    assert not any("compose" in c and "up" in c for c in calls)


@pytest.mark.parametrize(
    ("labels", "service"),
    [
        (_pc_labels("sim", "h"), "sim"),  # what podman-compose writes: both, agreeing
        ({"io.podman.compose.service": "sim"}, "sim"),
        ({"com.docker.compose.service": "sim"}, "sim"),
        ({"io.podman.compose.service": "", "com.docker.compose.service": "sim"}, "sim"),
        ({"io.podman.compose.service": "sim", "com.docker.compose.service": "other"}, "sim"),
        ({}, ""),
    ],
)
def test_a_container_maps_to_its_service_as_podman_compose_reads_it(labels, service):
    # podman-compose 1.6.0's `existing_containers` — what its `up` decides recreation from —
    # reads io.podman.compose.service, falling back (on missing OR empty) to
    # com.docker.compose.service. The sweep must see the same service `up` will.
    assert stack._podman_compose_service(labels) == service


def test_up_removes_a_stranded_dependent_carrying_only_the_docker_service_label(
    fake_repo, monkeypatch
):
    calls = _stranded_stack(
        monkeypatch, {"app": "new", "sim": "same"}, drop=("io.podman.compose.service",)
    )
    assert stack.up() == 0
    rm = next(c for c in calls if c[:3] == ["podman", "rm", "-f"])
    assert rm == ["podman", "rm", "-f", "--depend", "tangible-podman-sim"]


def test_up_removes_nothing_when_the_hashes_are_unavailable(fake_repo, monkeypatch):
    # Fail-safe: no verdict from the provider is no removal.
    calls = _stranded_stack(monkeypatch, None)
    assert stack.up() == 0
    assert not any(c[:2] == ["podman", "rm"] for c in calls)


def test_up_renders_the_config_once_for_the_sweep_and_the_watch(fake_repo, capture_run):
    # The sweep and `up`'s dependency watch share one render: one for the build, one for both —
    # no extra round trip to the guest per `fy up`.
    assert stack.up() == 0
    renders = [c for c in capture_run if "compose" in c and c[-1] == "config"]
    assert len(renders) == 2


# ── the dependency watch (podman-compose 1.6.0 waits forever on a missing dependency) ───────
# Its `up` starts a service only once each dependency meets its condition, retrying `podman wait`
# every second with no limit. A dependency whose create failed has no container, so `up` hangs.


def test_only_services_another_one_requires_are_watched():
    rendered = {
        "services": {
            "app": {"container_name": "p-app"},
            "sim": {"depends_on": {"app": {"condition": "service_healthy"}}},
            "worker": {"depends_on": {"sim": {}, "opt": {"required": False}, "gone": {}}},
            "opt": {},
        }
    }
    assert stack._depended_on(rendered) == {"app": "p-app", "sim": "sim"}
    assert stack._depended_on({"services": {"app": {}}}) == {}
    assert stack._depended_on(None) == {}


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _watch(clock: _Clock, grace: float = 90.0) -> stack._DependencyWatch:
    ctx = stack.Context(Path("/r"), {}, ["podman", "compose"], "app", "p", "")
    watch = stack._DependencyWatch(ctx, {"sim": "p-sim"}, grace=grace, clock=clock)
    watch.set_baseline([])  # compose's creates and starts all count as progress
    return watch


def test_a_dependency_missing_while_nothing_changes_is_stuck_after_the_grace():
    clock = _Clock()
    watch = _watch(clock)
    still = [("a1", "app", 0, 0)]
    assert watch.observe(still) == []
    clock.now = 89.0
    assert watch.observe(still) == []
    clock.now = 90.0
    assert watch.observe(still) == ["sim"]


def test_containers_coming_and_going_restart_the_wait():
    # A recreate's teardown and creates move the container set; only a still stack is a hang.
    clock = _Clock()
    watch = _watch(clock)
    watch.observe([("a1", "app", 0, 0)])
    clock.now = 80.0
    watch.observe([("a2", "app", 0, 0)])
    clock.now = 160.0
    assert watch.observe([("a2", "app", 0, 0)]) == []
    clock.now = 170.0
    assert watch.observe([("a2", "app", 0, 0)]) == ["sim"]


def test_a_dependency_that_appears_is_no_longer_waited_on():
    clock = _Clock()
    watch = _watch(clock)
    watch.observe([("a1", "app", 0, 0)])
    clock.now = 50.0
    watch.observe([("a1", "app", 0, 0), ("s1", "sim", 0, 0)])
    clock.now = 500.0
    assert watch.observe([("a1", "app", 0, 0), ("s1", "sim", 0, 0)]) == []


def test_nothing_counts_while_compose_pulls_or_builds():
    # podman-compose pulls and builds before it creates anything, so a still stack with the
    # dependency missing is just a slow image until compose creates or starts a container.
    clock = _Clock()
    watch = stack._DependencyWatch(
        stack.Context(Path("/r"), {}, ["podman", "compose"], "app", "p", ""),
        {"sim": "p-sim"},
        clock=clock,
    )
    before = [("a1", "app", 5, 0)]
    watch.set_baseline(before)
    for t in (0.0, 100.0, 1000.0):
        clock.now = t
        assert watch.observe(before) == []
    assert watch.observe([("a1", "app", 5, 0), ("w1", "worker", 0, 0)]) == []  # a create: armed
    clock.now = 1090.0
    assert watch.observe([("a1", "app", 5, 0), ("w1", "worker", 0, 0)]) == ["sim"]


def test_a_restarted_container_arms_the_watch():
    clock = _Clock()
    watch = stack._DependencyWatch(
        stack.Context(Path("/r"), {}, ["podman", "compose"], "app", "p", ""),
        {"sim": "p-sim"},
        clock=clock,
    )
    watch.set_baseline([("a1", "app", 5, 0)])
    assert watch.observe([("a1", "app", 9, 0)]) == []
    clock.now = 90.0
    assert watch.observe([("a1", "app", 9, 0)]) == ["sim"]


def test_an_engine_restart_does_not_arm_the_watch():
    # `restart: always` crash-looping while compose still pulls: the engine's restarts bump
    # `Restarts`, compose's `podman start` doesn't (podman 5.8, measured), whatever state the
    # baseline caught the container in.
    clock = _Clock()
    watch = stack._DependencyWatch(
        stack.Context(Path("/r"), {}, ["podman", "compose"], "app", "p", ""),
        {"sim": "p-sim"},
        clock=clock,
    )
    watch.set_baseline([("a1", "app", 5, 0)])
    for t, n in ((0.0, 1), (100.0, 2), (1000.0, 3)):
        clock.now = t
        assert watch.observe([("a1", "app", 5 + n, n)]) == []


def test_without_a_baseline_the_watch_never_trips():
    clock = _Clock()
    watch = stack._DependencyWatch(
        stack.Context(Path("/r"), {}, ["podman", "compose"], "app", "p", ""),
        {"sim": "p-sim"},
        clock=clock,
    )
    watch.set_baseline(None)
    for t in (0.0, 100.0, 1000.0):
        clock.now = t
        assert watch.observe([("a1", "app", t, 0)]) == []


def test_a_failed_engine_probe_never_trips_the_watch():
    clock = _Clock()
    watch = _watch(clock)
    for t in (0.0, 100.0, 1000.0):
        clock.now = t
        assert watch.observe(None) == []


def test_the_watch_probe_maps_containers_to_services_by_label(monkeypatch):
    import types

    ps = [
        {"Id": "a1", "Labels": _pc_labels("app", "h")},
        {
            "Id": "s1",
            "StartedAt": 7,
            "Restarts": 2,
            "Labels": {"com.docker.compose.service": "sim"},
        },
    ]
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(ps), stderr="")

    monkeypatch.setattr(stack.subprocess, "run", fake_run)
    assert _watch(_Clock()).probe() == [("a1", "app", 0, 0), ("s1", "sim", 7, 2)]
    assert "label=io.podman.compose.project=p" in seen[0]

    monkeypatch.setattr(
        stack.subprocess,
        "run",
        lambda cmd, **kw: types.SimpleNamespace(returncode=125, stdout="", stderr="no engine"),
    )
    assert _watch(_Clock()).probe() is None


class _HangingProc:
    """A compose client that never exits on its own, only when it is stopped."""

    pid = 4242

    def __init__(self) -> None:
        import threading

        self.stopped = threading.Event()

    def wait(self, timeout: float | None = None) -> int:
        self.stopped.wait(timeout or 10)
        return -15


def _stuck_watch(monkeypatch, stopped: list[_HangingProc], name: str = "p-sim") -> None:
    """Every `up` gets a watch that trips on its first poll, and stopping a client ends it.
    ``name``: the stuck dependency's container name, as the render gave it."""
    clock = _Clock()

    def watch_for(ctx, args, rendered):
        watch = stack._DependencyWatch(ctx, {"sim": name}, grace=0.0, interval=0.01, clock=clock)
        answers = iter([[]])  # the baseline, before compose has created anything
        monkeypatch.setattr(watch, "probe", lambda: next(answers, [("a1", "app", 0, 0)]))
        return watch

    def stop(proc):
        stopped.append(proc)
        proc.stopped.set()

    monkeypatch.setattr(stack, "_watch_for", watch_for)
    monkeypatch.setattr(stack, "_stop_group", stop)


def test_a_hung_host_up_is_stopped_and_explained(fake_repo, monkeypatch, capsys):
    from foldyard import guestcompose

    proc = _HangingProc()
    stopped: list[_HangingProc] = []
    _stuck_watch(monkeypatch, stopped)

    def stream_here(cmd, env, cwd=None, on_spawn=None, **_):
        assert on_spawn is not None
        on_spawn(proc)
        return proc.wait()

    monkeypatch.setattr(guestcompose, "stream_here", stream_here)
    ctx = _fake_ctx(fake_repo, {})
    assert stack._compose(ctx, ["up", "-d"], rendered={}) == stack.DEPENDENCY_HANG
    assert stopped == [proc]
    err = capsys.readouterr().err
    assert "p-sim" in err
    assert "fy down && fy up" in err


def test_a_hung_dependencys_name_reaches_you_inert(fake_repo, monkeypatch, capsys):
    # The container name is the render's: a compose file's `container_name:`, the box's to choose.
    from foldyard import guestcompose

    proc = _HangingProc()
    _stuck_watch(monkeypatch, [], name="p-sim\x1b]52;c;ZXZpbA==\x07\x1b[2J")

    def stream(ctx, args, on_spawn=None, **_):
        assert on_spawn is not None
        on_spawn(proc)
        return proc.wait()

    monkeypatch.setattr(guestcompose, "stream", stream)
    assert stack._compose(_fake_ctx(fake_repo, {}), ["up", "-d"], rendered={}) == (
        stack.DEPENDENCY_HANG
    )
    err = capsys.readouterr().err
    assert "waiting for p-sim" in err and "\x1b" not in err


# ── what compose says on your computer reaches your terminal inert ──────────────────────


def _relayed(monkeypatch) -> list[tuple]:
    """``guestcompose.stream_here`` recorded and answered 3; any inherited-stdio run fails."""
    from foldyard import guestcompose

    seen: list[tuple] = []

    def stream_here(cmd, env, cwd=None, on_spawn=None, **_):
        seen.append((cmd, env, cwd, on_spawn))
        return 3

    monkeypatch.setattr(guestcompose, "stream_here", stream_here)
    monkeypatch.setattr(stack.subprocess, "run", _ran_with_your_terminal)
    return seen


def _ran_with_your_terminal(cmd, **kw):
    raise AssertionError(f"ran with your terminal: {cmd}")


@pytest.mark.parametrize(
    "args", [["logs", "-f", "--tail", "50"], ["ps"], ["down", "--remove-orphans"], ["up", "-d"]]
)
def test_a_watched_compose_verb_is_relayed_through_the_cleaner(fake_repo, monkeypatch, args):
    # The compose files, the images and the containers are the box's: what they print reaches
    # your terminal a line at a time with its control sequences stripped, as on the VM path.
    seen = _relayed(monkeypatch)
    ctx = _fake_ctx(fake_repo, {"A": "1"})
    assert stack._compose(ctx, args, rendered={}) == 3  # its exit code is the verb's
    assert seen == [(["podman", "compose", *args], {"A": "1"}, str(fake_repo), None)]


@pytest.mark.parametrize("verb", ["exec", "run", "attach"])
def test_a_compose_verb_that_wants_your_terminal_keeps_it_in_the_box(fake_repo, monkeypatch, verb):
    from foldyard import guestcompose

    monkeypatch.setattr(config, "in_box", lambda: True)  # on your computer none is ever sent
    monkeypatch.setattr(guestcompose, "stream_here", _ran_with_your_terminal)
    ran: list[tuple] = []
    monkeypatch.setattr(
        stack.subprocess, "run", lambda cmd, **kw: ran.append((cmd, kw)) or _FakeProc()
    )
    assert stack._compose(_fake_ctx(fake_repo, {}), [verb, "app", "bash"]) == 0
    [(cmd, kw)] = ran
    assert cmd == ["podman", "compose", verb, "app", "bash"]
    assert not {"stdin", "stdout", "stderr"} & set(kw)  # your terminal, inherited


def test_the_compose_env_has_a_python_client_write_unbuffered(fake_repo):
    # podman-compose block-buffers a pipe, and its output is relayed through one: `fy logs -f`
    # would sit silent. It is in the env every compose call shares (relayed, captured, the config
    # hash check), never added by the relay alone, so they all interpolate the files alike.
    assert stack.resolve().env["PYTHONUNBUFFERED"] == "1"


def test_the_posture_reconciles_compose_output_reaches_you_inert(fake_repo, monkeypatch):
    # `fy mode <set>` on your computer: what compose says goes to emit (stderr, or the TUI's log),
    # as cleaned as the VM path's (`guestcompose.stream_to`), not only its colour codes gone.
    def run_stream(cmd, on_line, **kw):
        on_line("\x1b]52;c;ZXZpbA==\x07\x1b[2K\x9bok")
        return 0

    monkeypatch.setattr(devmode, "run_stream", run_stream)
    lines: list[str] = []
    assert stack._compose_captured(_fake_ctx(fake_repo, {}), ["ps"], lines.append) == 0
    assert lines[-1] == "]52;c;ZXZpbA==ok"


def test_the_posture_reconciles_compose_output_isnt_painted_as_foldyards(fake_repo, monkeypatch):
    # On your terminal (the default sink, stderr), a box's "✓ …" must not come out in foldyard's
    # own green, as if foldyard said it.
    import io

    from foldyard import term

    raw = io.StringIO()
    monkeypatch.setattr(stack.sys, "stderr", term.ColorStream(raw))

    def run_stream(cmd, on_line, **kw):
        on_line("✓ verify passed")
        return 0

    monkeypatch.setattr(devmode, "run_stream", run_stream)
    assert stack._compose_captured(_fake_ctx(fake_repo, {}), ["ps"], stack._err) == 0
    assert raw.getvalue().splitlines()[-1] == "✓ verify passed"


def test_a_hung_guest_up_is_stopped_and_explained(fake_repo, monkeypatch, capsys):
    from foldyard import guestcompose

    proc = _HangingProc()
    stopped: list[_HangingProc] = []
    _stuck_watch(monkeypatch, stopped)
    monkeypatch.setattr(guestcompose, "wanted", lambda: True)

    def stream(ctx, args, on_spawn=None, **_):
        assert on_spawn is not None
        on_spawn(proc)
        return proc.wait()

    monkeypatch.setattr(guestcompose, "stream", stream)
    assert stack._compose(_fake_ctx(fake_repo, {}), ["up", "-d"], rendered={}) == (
        stack.DEPENDENCY_HANG
    )
    assert stopped == [proc]
    assert "p-sim" in capsys.readouterr().err


def test_a_hung_reconcile_up_is_stopped_and_explained(fake_repo, monkeypatch):
    proc = _HangingProc()
    stopped: list[_HangingProc] = []
    _stuck_watch(monkeypatch, stopped)

    def run_stream(cmd, on_line, **kw):
        kw["on_spawn"](proc)
        return proc.wait()

    monkeypatch.setattr(devmode, "run_stream", run_stream)
    lines: list[str] = []
    rc = stack._compose_captured(_fake_ctx(fake_repo, {}), ["up", "-d"], lines.append, rendered={})
    assert rc == stack.DEPENDENCY_HANG
    assert stopped == [proc]
    assert any("p-sim" in ln and "fy down && fy up" in "\n".join(lines) for ln in lines)


def test_only_up_with_a_dependency_is_watched(fake_repo):
    ctx = _fake_ctx(fake_repo, {})
    rendered = {"services": {"app": {}, "sim": {"depends_on": {"app": {}}}}}
    assert stack._watch_for(ctx, ["up", "-d"], rendered) is not None
    assert stack._watch_for(ctx, ["logs", "-f"], rendered) is None
    assert stack._watch_for(ctx, ["up", "-d"], {"services": {"app": {}}}) is None
    assert stack._watch_for(ctx, ["up", "-d"], None) is None


# ── the compose argv contract: what the bundled podman-compose UNDERSTANDS ─────────────────
# docker compose and podman-compose share most flag spellings, but not all: `-n` is --tail to
# one and the value-less --names to the other, so `logs -f -n 50 app` asked podman-compose for a
# service called "50" — `fy logs` failed on podman from the first commit while the golden test
# above pinned that very argv. So these tests drive the real verbs, capture every compose argv
# they send, and hand each one to the bundled podman-compose's OWN argument parser, asserting
# what it understood. Parse only: nothing is executed and no engine is involved. (Its `ps`
# refusing docker's `-a` is the same class of bug — see `_crashed_services`.)


@pytest.fixture
def podman_compose_reads(monkeypatch) -> Callable[[list[str]], argparse.Namespace]:
    """How the bundled podman-compose parses an argv (everything after `<engine> compose`).

    The seam is ``PodmanCompose._parse_args``, the parser its own ``run()`` goes through (and
    the one confighash drives). It builds the parser from the commands registered on the
    module-level instance and stores the parse on whichever instance it is called on, so a
    shallow copy takes the result and the singleton is left alone; its ``logging.basicConfig``
    is stubbed so a parse can't configure this process's logging. argparse exits on an argv it
    can't read, which is reported as the contract failure it is."""
    import podman_compose

    monkeypatch.setattr(logging, "basicConfig", lambda **_kw: None)

    def reads(argv: list[str]) -> argparse.Namespace:
        try:
            return copy.copy(podman_compose.podman_compose)._parse_args(argv)
        except SystemExit:
            pytest.fail(f"podman-compose can't parse {argv!r} (argparse's reason: captured stderr)")

    return reads


@pytest.fixture
def sent_composes(monkeypatch) -> list[list[str]]:
    """Every compose argv the verbs send, through either runner (subprocess.run, and the posture
    reconcile's devmode.run_stream), each answered with success and no output."""
    sent: list[list[str]] = []

    def run(cmd, **_kw):
        sent.append(cmd)
        return _FakeProc()

    def stream(cmd, _on_line, **_kw):
        sent.append(cmd)
        return 0

    monkeypatch.setattr(stack.subprocess, "run", run)
    monkeypatch.setattr(stack.devmode, "run_stream", stream)
    return sent


def _drive_reconcile_of_an_up_stack(monkeypatch) -> None:
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setattr(stack, "_stack_is_up", lambda ctx, ignore_services=frozenset(): True)
    stack.reconcile_posture(_sig(""), _sig("metadata"))


def _drive_reconcile_of_a_down_stack(monkeypatch) -> None:
    stack._reconcile_posture_services(stack.resolve(), {}, {"metadata": True}, lambda _l: None)


def _drive_recreate(monkeypatch) -> None:
    monkeypatch.setattr(stack, "_running_services", lambda ctx, deadline=None: {"queue-worker"})
    monkeypatch.setattr(
        stack,
        "_rendered_services",
        lambda ctx, extra_profiles=None, deadline=None: {"queue-worker"},
    )
    stack.recreate_services(["queue-worker"])


def _drive_probes(monkeypatch) -> None:
    ctx = stack.resolve()
    stack._running_services(ctx)
    stack._rendered_services(ctx, extra_profiles=["data"])


class _Sends(NamedTuple):
    """One run of a real code path: how to drive it, the services it names (the only service
    list any argv it sends may carry — a flag value misread as a positional shows up there), and
    the verbs podman-compose must read from it, each with the attributes the parse must hold."""

    drive: Callable[[pytest.MonkeyPatch], object]
    named: list[str]
    reads: list[tuple[str, dict]]


_ARGV_CONTRACT: dict[str, _Sends] = {
    "up": _Sends(
        lambda _mp: stack.up(),
        [],
        [
            ("config", {"services": False}),  # the build graph's and the sweep's renders
            ("up", {"detach": True, "no_build": True}),
            ("ps", {"quiet": False}),
        ],
    ),
    "ps": _Sends(lambda _mp: stack.ps(), [], [("ps", {"quiet": False})]),
    "logs": _Sends(
        lambda _mp: stack.logs(["app"]),
        ["app"],
        [("logs", {"follow": True, "tail": "50", "names": False, "services": ["app"]})],
    ),
    "down": _Sends(
        lambda _mp: stack.down(),
        [],
        [("down", {"remove_orphans": True, "volumes": False, "rmi": None})],
    ),
    "nuke": _Sends(
        lambda _mp: stack.nuke(),
        [],
        [("down", {"remove_orphans": True, "volumes": True, "rmi": None})],
    ),
    "reconcile (stack up)": _Sends(
        _drive_reconcile_of_an_up_stack,
        [],
        [("up", {"detach": True, "build": False}), ("config", {"services": True})],
    ),
    "reconcile (stack down)": _Sends(
        _drive_reconcile_of_a_down_stack,
        ["metadata"],
        [("up", {"detach": True, "build": False, "services": ["metadata"]})],
    ),
    "recreate": _Sends(
        _drive_recreate,
        ["queue-worker"],
        [
            (
                "up",
                {
                    "detach": True,
                    "no_build": True,
                    "force_recreate": True,
                    "no_deps": True,
                    "services": ["queue-worker"],
                },
            ),
            ("ps", {"format": "json"}),  # the crash probe
        ],
    ),
    "probes": _Sends(
        _drive_probes,
        [],
        [("ps", {"format": "json"}), ("config", {"services": True, "profile": ["data"]})],
    ),
}


@pytest.mark.parametrize("case", list(_ARGV_CONTRACT))
def test_podman_compose_reads_every_compose_argv_as_meant(
    case, fake_repo, sent_composes, podman_compose_reads, monkeypatch
):
    sends = _ARGV_CONTRACT[case]
    sends.drive(monkeypatch)
    composes = [c[2:] for c in sent_composes if c[1:2] == ["compose"]]
    parsed = [podman_compose_reads(argv) for argv in composes]  # every argv, not just the verbs'
    shown = "; ".join(f"{argv} → {vars(ns)}" for argv, ns in zip(composes, parsed, strict=True))
    for argv, ns in zip(composes, parsed, strict=True):
        assert ns.file and ns.file[-1].endswith("compose.podman.yml"), argv
        services = getattr(ns, "services", None)  # `config --services` is a switch, not a list
        if isinstance(services, list):
            assert services in ([], sends.named), f"spurious services {services}: {argv}"
    for verb, expected in sends.reads:
        assert any(ns.command == verb and expected.items() <= vars(ns).items() for ns in parsed), (
            f"podman-compose read no `{verb}` {expected} from {case}: {shown}"
        )


# ── leaving a level: its services go, after their dependents are recreated (tangible-shaped) ──


_TANGIBLE_COMPOSE = """\
services:
  app: {image: a}
  postgres: {image: p}
  metadata-emulator: {image: m, profiles: [metadata]}
  cloudsql-proxy: {image: c, profiles: [cloudsql]}
  queue-worker: {image: q, profiles: [data]}
"""


@pytest.fixture
def tangible_world(fake_repo, monkeypatch):
    """The real consumer's shape: an identity overlay (GCE_METADATA_HOST on the app) under
    gcp=sa|user, the metadata emulator behind `metadata` and the Cloud SQL proxy behind `cloudsql`
    (both profiles a level adds), and your own `data` worker. The engine and compose are scripted
    at stack's own seams; ``world["events"]`` is what ran, in order."""
    (fake_repo / "compose.podman.yml").write_text(_TANGIBLE_COMPOSE)
    (fake_repo / "compose.identity.yml").write_text(
        "services:\n  app: {environment: {GCE_METADATA_HOST: 'metadata-emulator:80'}}\n"
    )
    (fake_repo / "compose.storage.yml").write_text("services: {}\n")
    (fake_repo / "foldyard.toml").write_text(
        _FAKE_TOML
        + '\n[[overlay]]\nfile = "compose.identity.yml"\nwhen = { gcp = ["sa", "user"] }\n'
        + '\n[[overlay]]\nfile = "compose.storage.yml"\nwhen = { storage = "staging" }\n'
    )
    config.clear_caches()
    world: dict = {
        "mode": {"gcp": "off", "storage": "local", "github": "off"},
        "running": {
            "app": "c-app",
            "postgres": "c-pg",
            "metadata-emulator": "c-emu",
            "cloudsql-proxy": "c-csql",
            "queue-worker": "c-q",
        },
        "events": [],
        "up_rc": 0,
    }
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": dict(world["mode"])})
    profiles_of = {"metadata-emulator": {"metadata"}, "cloudsql-proxy": {"cloudsql"}}
    profiles_of["queue-worker"] = {"data"}

    def services(ctx, args):
        flags = [args[i + 1] for i, a in enumerate(args) if a == "--profile"]
        active = set(flags or (ctx.env.get("COMPOSE_PROFILES") or "").split(","))
        names = ["app", "postgres", "metadata-emulator", "cloudsql-proxy", "queue-worker"]
        return [n for n in names if not profiles_of.get(n) or profiles_of[n] & active]

    def compose_output(ctx, args, timeout=None):
        out = "\n".join(services(ctx, args)) + "\n" if "config" in args else ""
        return subprocess.CompletedProcess(args, 0, out, "")

    def up(ctx, args, extra_profiles=None, **_kw):
        world["events"].append(("up", list(ctx.compose), list(extra_profiles or []), list(args)))
        return world["up_rc"]

    def run(cmd, **_kw):
        if cmd[1:3] == ["rm", "-f"]:
            gone = set(cmd[3:])
            world["events"].append(("rm", sorted(gone)))
            world["running"] = {s: c for s, c in world["running"].items() if c not in gone}
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(stack, "_running_services", lambda ctx, d=None: set(world["running"]))
    monkeypatch.setattr(
        stack,
        "_project_services",
        lambda ctx, *, stopped: [(c, s) for s, c in world["running"].items()],
    )
    monkeypatch.setattr(stack, "_compose_output", compose_output)
    monkeypatch.setattr(stack, "_compose", lambda ctx, args, **kw: up(ctx, args, **kw))
    monkeypatch.setattr(
        stack, "_compose_captured", lambda ctx, args, emit, **kw: up(ctx, args, **kw)
    )
    monkeypatch.setattr(stack, "_run", run)
    monkeypatch.setattr(stack.subprocess, "run", lambda cmd, **kw: _FakeProc())
    monkeypatch.setattr(stack, "_render_config", lambda *a, **k: {"services": {}})
    monkeypatch.setattr(stack, "_remove_stranded_dependents", lambda *a, **k: True)
    monkeypatch.setattr(stack, "_reconcile_foreign_containers", lambda *a, **k: None)
    monkeypatch.setattr(stack, "_stack_is_up", lambda *a, **k: True)
    monkeypatch.setattr(stack, "_build", lambda *a, **k: 0)
    monkeypatch.setattr(stack, "reclaim", lambda *a, **k: None)
    monkeypatch.setattr(stack, "_remove_superseded", lambda *a, **k: None)
    monkeypatch.setattr(config, "in_box", lambda: False)
    return world


def _the_up(world) -> tuple:
    (up,) = [e for e in world["events"] if e[0] == "up" and e[3][:1] == ["up"]]
    return up


def test_leaving_gcp_recreates_the_app_then_removes_the_emulator(tangible_world):
    # gcp=sa → off with the stack up: the app is recreated without the identity overlay, and
    # only then does the emulator go (with the Cloud SQL proxy, whose profile only a level
    # adds); your `data` worker is re-rendered and stays.
    tangible_world["mode"]["gcp"] = "off"
    sa = devmode.posture_signature({"gcp": "sa", "storage": "local", "github": "off"})
    off = devmode.posture_signature(dict(tangible_world["mode"]))

    assert stack.reconcile_posture(sa, off, sink=lambda _l: None) is True

    _, files, extra, _args = _the_up(tangible_world)
    assert not any("compose.identity.yml" in f for f in files)  # the app loses GCE_METADATA_HOST
    assert extra == ["data"]
    events = tangible_world["events"]
    assert events.index(_the_up(tangible_world)) < events.index(("rm", ["c-csql", "c-emu"]))
    assert set(tangible_world["running"]) == {"app", "postgres", "queue-worker"}


def _a_lapse_record(since: float = 1.0) -> None:
    lapse = {"lapsed": [{"switch": "gcp", "level": "user"}], "since": since}
    config.stack_lapse_file().parent.mkdir(parents=True, exist_ok=True)
    config.stack_lapse_file().write_text(json.dumps(lapse))


def test_fy_up_after_a_lapse_removes_what_only_the_lapsed_level_wanted(tangible_world):
    # The supervisor doesn't run compose for a lapse; `fy up` is what brings the stack in line,
    # and the lapse's doctor row goes with it.
    _a_lapse_record()
    tangible_world["running"]["retired"] = "c-old"  # a service you took out of compose

    assert stack.up() == 0

    _, files, extra, args = _the_up(tangible_world)
    assert args[:2] == ["up", "-d"] and extra == ["data"]
    assert not any("compose.identity.yml" in f for f in files)
    events = tangible_world["events"]
    assert events.index(_the_up(tangible_world)) < events.index(("rm", ["c-csql", "c-emu"]))
    # Only what a level wanted: `fy up` never removed what left your compose, and still doesn't.
    assert set(tangible_world["running"]) == {"app", "postgres", "queue-worker", "retired"}
    assert not config.stack_lapse_file().exists()


def test_fy_up_keeps_a_level_s_services_while_it_is_on(tangible_world):
    tangible_world["mode"]["gcp"] = "sa"
    assert stack.up() == 0
    _, files, _extra, _args = _the_up(tangible_world)
    assert any("compose.identity.yml" in f for f in files)
    assert ("rm", ["c-csql"]) in tangible_world["events"]  # storage stays local: no level wants it
    assert "metadata-emulator" in tangible_world["running"]


def test_a_failed_up_removes_nothing(tangible_world):
    _a_lapse_record()
    tangible_world["up_rc"] = 1

    assert stack.up() == 1

    assert not [e for e in tangible_world["events"] if e[0] == "rm"]
    assert "metadata-emulator" in tangible_world["running"]
    assert config.stack_lapse_file().exists()  # not in line yet


def test_a_reconcile_that_brought_the_stack_in_line_drops_the_lapse_record(tangible_world):
    _a_lapse_record()
    sa = devmode.posture_signature({"gcp": "sa", "storage": "local", "github": "off"})
    off = devmode.posture_signature(dict(tangible_world["mode"]))
    assert stack.reconcile_posture(sa, off, sink=lambda _l: None) is True
    assert not config.stack_lapse_file().exists()


def test_a_refused_removal_keeps_the_lapse_record(tangible_world, monkeypatch):
    # The emulator is still there: the stack isn't in line, whatever else the run did.
    _a_lapse_record()

    def refuse(cmd, **_kw):
        return subprocess.CompletedProcess(cmd, 125 if cmd[1:3] == ["rm", "-f"] else 0, "", "no")

    monkeypatch.setattr(stack, "_run", refuse)
    assert stack.up() == 0
    assert config.stack_lapse_file().exists()
    sa = devmode.posture_signature({"gcp": "sa", "storage": "local", "github": "off"})
    off = devmode.posture_signature(dict(tangible_world["mode"]))
    assert stack.reconcile_posture(sa, off, sink=lambda _l: None) is True
    assert config.stack_lapse_file().exists()


def test_a_skipped_reconcile_keeps_the_lapse_record(tangible_world, monkeypatch):
    _a_lapse_record()

    def hiccup(*_a, **_k):
        raise RuntimeError("engine went away")

    monkeypatch.setattr(stack, "_compose_captured", hiccup)
    sa = devmode.posture_signature({"gcp": "sa", "storage": "local", "github": "off"})
    off = devmode.posture_signature(dict(tangible_world["mode"]))
    stack.reconcile_posture(sa, off, sink=lambda _l: None)
    assert config.stack_lapse_file().exists()


def test_a_lapse_recorded_during_fy_up_outlives_it(tangible_world, monkeypatch):
    # The up rendered the mode it read before the lapse was written back, so the stack hasn't
    # caught up with that one: only the record the up read is its to clear.
    _a_lapse_record(since=1.0)
    real = stack._compose

    def lapses_meanwhile(ctx, args, **kw):
        _a_lapse_record(since=2.0)
        return real(ctx, args, **kw)

    monkeypatch.setattr(stack, "_compose", lapses_meanwhile)
    assert stack.up() == 0
    assert json.loads(config.stack_lapse_file().read_text())["since"] == 2.0


def test_a_lapse_recorded_during_a_reconcile_outlives_it(tangible_world, monkeypatch):
    _a_lapse_record(since=1.0)
    real = stack._compose_captured

    def lapses_meanwhile(ctx, args, emit, **kw):
        _a_lapse_record(since=2.0)
        return real(ctx, args, emit, **kw)

    monkeypatch.setattr(stack, "_compose_captured", lapses_meanwhile)
    sa = devmode.posture_signature({"gcp": "sa", "storage": "local", "github": "off"})
    off = devmode.posture_signature(dict(tangible_world["mode"]))
    assert stack.reconcile_posture(sa, off, sink=lambda _l: None) is True
    assert json.loads(config.stack_lapse_file().read_text())["since"] == 2.0


def test_an_exported_compose_profiles_doesnt_take_the_emulator_a_level_wants(
    tangible_world, monkeypatch
):
    # `COMPOSE_PROFILES=data fy up` under gcp=sa: the export wins in the env compose sees, but the
    # emulator is gcp=sa's, so it is kept running and in the render, not swept as left over.
    tangible_world["mode"]["gcp"] = "sa"
    monkeypatch.setenv("COMPOSE_PROFILES", "data")
    assert stack.up() == 0
    _, _files, extra, _args = _the_up(tangible_world)
    assert "metadata" in extra
    assert "metadata-emulator" in tangible_world["running"]


def test_fy_up_keeps_the_lapse_record_when_it_cant_tell_a_levels_services(
    tangible_world, monkeypatch
):
    # Which services only a level wanted couldn't be told (the files didn't answer): nothing was
    # removed, so the stack isn't known to be in line.
    _a_lapse_record()

    def unreadable(ctx, timeout=None):
        raise OSError("the VM couldn't read compose.podman.yml")

    monkeypatch.setattr(stack, "_service_profiles", unreadable)
    assert stack.up() == 0
    assert "metadata-emulator" in tangible_world["running"]
    assert config.stack_lapse_file().exists()
