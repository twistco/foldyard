"""box.py — `foldyard box build|up|shell|down|ps`. The engine is mocked (golden command
sequences): we assert the assembled `<engine> run`/`build`/`exec` shapes — incl. the
config-driven [box] bits + the plugin box env/mounts — without creating a real box."""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

import foldyard
from foldyard import (
    box,
    boximage,
    boxworktree,
    buildlog,
    config,
    crossinject,
    crossmask,
    stack,
    supervisor,
)


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def fake(tmp_path, monkeypatch, guest_here):
    """A resolved box context + [box] config, with subprocess.run recorded/dispatched."""
    main = tmp_path / "repo"
    main.mkdir()
    ctx = stack.Context(
        main=main,
        env={
            "FOLDYARD_CHECKOUT": str(main),
            "FOLDYARD_ENV_OVERRIDE": str(main / "sim.env"),
            "HERE": "dev-stack",
        },
        compose=[],
        app="app",
        project="tangible-podman",
        worktree="",
    )
    monkeypatch.setattr(box.stack, "resolve", lambda *a, **k: ctx)
    monkeypatch.setattr(box.stack, "main_repo", lambda: main)  # the worktree offsets' record
    # A worktree's hashed offset shells out to `cksum`, which would reach the fake engine below.
    monkeypatch.setattr(box.stack, "_hashed_offset", lambda name: sum(map(ord, name)) % 89 + 1)
    monkeypatch.setattr(
        config, "box_image", lambda: {"dockerfile": "dev-stack/box.Dockerfile", "tag": "img:tag"}
    )
    monkeypatch.setattr(box, "_box_image_fingerprint", lambda main: "expected-fingerprint")
    monkeypatch.setattr(
        config, "box_shadow_volumes", lambda: ["data/.venv", "platform/node_modules"]
    )
    monkeypatch.setattr(
        config,
        "box_caches",
        lambda: [
            {"volume": "tangible-podman-shared-pnpm", "path": ".local/share/pnpm/store"},
            {"volume": "cache", "path": ".cache"},
        ],
    )
    monkeypatch.setattr(
        config, "box_warmup", lambda: [{"dir": "platform", "run": "pnpm install --frozen-lockfile"}]
    )
    monkeypatch.setattr(
        config,
        "box_env",
        lambda: {"UV_LINK_MODE": "copy", "npm_config_store_dir": "~/.local/share/pnpm/store"},
    )
    monkeypatch.setattr(config, "box_sock_in_vm", lambda: "/run/docker.sock")
    monkeypatch.setattr(config, "box_packages", lambda: [])  # the [box].packages tests opt in
    # Stack-less by default (no compose file present) — the packaged generic-box path, where
    # box up must create `{project}_default` itself. The compose-project case opts in per test.
    monkeypatch.setattr(config, "compose_files", lambda: [])
    # Compose owns the network by default; the external_network consumer opts in per test.
    monkeypatch.setattr(config, "external_network", lambda: False)
    monkeypatch.setattr(config, "port_bases", lambda: {"APP_PORT": 3000, "PG_PORT": 5533})
    monkeypatch.setattr(config, "in_box", lambda: False)
    monkeypatch.setenv("DEVBOX_LOG_SA", "box@p.iam.gserviceaccount.com")  # avoid real toml
    # gcp configured → the gcp plugin LOADS (declared) and its SA label is baked in (project set).
    monkeypatch.setattr(config, "gcp_metadata_declared", lambda: True)
    monkeypatch.setattr(config, "gcp_project", lambda: "p")
    monkeypatch.setattr(config, "proxy_enabled", lambda: False)  # proxy off by default; opt in/test
    monkeypatch.setattr(config, "machine_wall", lambda: False)  # no in-VM wall; opt in per test
    # foldyard self-install resolution is exercised in its own tests; stub it here so the golden
    # sequences don't build a real wheel / probe the host's foldyard install.
    monkeypatch.setattr(
        box, "_foldyard_install_subst", lambda checkout, here: {"fy_wheel": "", "fy_version": ""}
    )
    monkeypatch.delenv("DEVBOX_SKIP_DEPS", raising=False)
    monkeypatch.delenv("DEVBOX_TRANSCRIPTS", raising=False)
    # No ambient proxy CA by default: point MITMPROXY_CA at a missing file so the golden-sequence
    # tests don't pick up the real ~/.mitmproxy CA a dev machine may have. Opt in per test.
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "no-such-ca.pem"))
    # Your computer's clock settings are stubbed absent (never the real /etc/localtime or the
    # operator's LANG); the timezone tests opt in.
    monkeypatch.setattr(box.hostclock, "zone", lambda: None)
    monkeypatch.setattr(box.hostclock, "time_locale", lambda: None)
    # …and so is your git identity (never a `git config` through the fake engine); the identity
    # tests opt in.
    monkeypatch.setattr(box.hostgit, "identity", lambda: {})
    monkeypatch.setattr(box.hostgit, "conditional_includes", lambda: False)
    # ADR-0033's two directories: the VM shares neither unless a test says (the podman shape).
    monkeypatch.setattr(box.machine, "from_box_mounted", lambda: False)
    monkeypatch.setattr(box.machine, "to_box_mounted", lambda: False)
    monkeypatch.setattr(config, "state_dir", lambda: tmp_path / "state")
    monkeypatch.delenv("DEVBOX_CODEX_TRANSCRIPTS", raising=False)

    # box up ensures the host supervisor (always-on egress proxy) is running; stub it so the golden
    # sequences don't probe/spawn the real Mac daemons, and record that box up asked for it.
    hosted: list[bool] = []
    monkeypatch.setattr(supervisor, "ensure_background", lambda: hosted.append(True) or None)
    # …and waits for its jobs before building (supervisor.await_ready); ready unless a test says.
    readiness: dict[str, Any] = {"ok": True, "asked": 0}

    def _await_ready() -> bool:
        readiness["asked"] += 1
        return bool(readiness["ok"])

    monkeypatch.setattr(supervisor, "await_ready", _await_ready)
    # `box.main("up")` runs the host preflight (backend CLI / proxy prereqs) before assembling the
    # run — these golden tests aren't its subject and the box test env has no real podman, so neuter
    # it here (test_preflight.py covers the checks; test_up_runs_preflight covers the wiring).
    from foldyard import preflight

    monkeypatch.setattr(preflight, "check_or_abort", lambda *a, **k: None)

    calls: list[list[str]] = []
    state: dict[str, Any] = {
        "running": False,
        "exists": False,
        "img": False,
        "image_fingerprint": None,
        "base_image_fingerprint": None,  # the base VM's box image (boximage.BASE_BOX_TAG), if any
        "box_fingerprint": "expected-fingerprint",
        "net_exists": True,
        "baked_proxy_port": None,  # set to a string to simulate a box's baked FY_PROXY_PORT
        "baked_env": {},  # extra frozen Config.Env entries for the running box (_baked_env)
        # What `foldyard --version` answers inside the running box (_installed_foldyard):
        # None → whatever the host runs (no drift); "" → nothing answers.
        "box_foldyard": None,
        "oci_runtime": "crun",  # what `inspect {{.OCIRuntime}}` reports after create
        "image_locales": [],  # what `locale -a` lists in the image (the create-time probe)
        "image_lc_all": "",  # the image's own LC_ALL, as the same probe reads it
        # The [box].packages layer: the base image's ID + USER, the layer's own fingerprint
        # label (None → no layer image), and the Dockerfile each build was handed.
        "image_id": "sha256:base",
        "image_user": "",
        "layer_fingerprint": None,
        "dockerfiles": [],
        # The env-drift check's reads of a running box (box.env_drift): its whole Config.Env
        # (None → the inspect fails, so the check stays silent), the image's own Config.Env, and
        # the box HOME the `devbox_shell` volume was mounted under at create.
        "box_config_env": None,
        "box_image_env": {"PATH": "/usr/bin"},
        "box_home_mount": "/home/vscode",
        # What `locale -a` lists INSIDE the running box — which can differ from the image's (a
        # tools step or an agent added one); the drift check must never ask it.
        "box_locales": [],
        "image_probe_rc": 0,  # the `run --rm <image>` probe's exit status
        # The image's own USER and WORKDIR, which the box overrides and says so (#240); None →
        # the inspect fails.
        "image_user_workdir": ["", ""],
    }

    envs: list[dict | None] = []
    timeouts: list[float | None] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        envs.append(kw.get("env"))
        timeouts.append(kw.get("timeout"))
        if cmd[1] == "inspect" and "{{.OCIRuntime}}" in cmd:
            return _Proc(0, state["oci_runtime"] + "\n")
        if cmd[1] == "ps" and ("-q" in cmd or "-aq" in cmd):
            # -q + status=running → the running probe; -aq → the exists probe.
            present = state["running"] if "status=running" in cmd else state["exists"]
            return _Proc(0, "deadbeef\n" if present else "")
        if cmd[1] == "inspect" and "{{json .Config.Env}}" in cmd[-1]:  # box.env_drift's read
            if state["box_config_env"] is None:
                return _Proc(1, "", "no such container")
            mounts = [
                {
                    "Type": "volume",
                    "Name": "devbox_shell",
                    "Destination": f"{state['box_home_mount']}/.devbox",
                }
            ]
            env_list = [f"{k}={v}" for k, v in state["box_config_env"].items()]
            return _Proc(0, f"{json.dumps(env_list)}\nsha256:boximg\n{json.dumps(mounts)}\n")
        if cmd[1:3] == ["image", "inspect"] and box._USER_WORKDIR in cmd:
            said = state["image_user_workdir"]
            return _Proc(1, "", "no such image") if said is None else _Proc(0, json.dumps(said))
        if cmd[1:3] == ["image", "inspect"] and "{{json .Config.Env}}" in cmd:
            return _Proc(0, json.dumps([f"{k}={v}" for k, v in state["box_image_env"].items()]))
        if cmd[1] == "exec" and "locale -a" in cmd[-1]:
            return _Proc(0, "".join(f"{name}\n" for name in state["box_locales"]))
        if cmd[1] == "inspect" and boximage.FINGERPRINT_LABEL in " ".join(cmd):
            value = state["box_fingerprint"]
            return _Proc(0, f"{value}\n" if value else "")
        if cmd[1] == "inspect":  # _baked_env reads the container's frozen Config.Env
            baked = dict(state["baked_env"])
            if state["baked_proxy_port"] is not None:
                baked["FY_PROXY_PORT"] = state["baked_proxy_port"]
            lines = "".join(f"{k}={v}\n" for k, v in baked.items())
            return _Proc(0, lines + "PATH=/usr/bin\n" if baked else "")
        if cmd[1] == "build":
            dockerfile = Path(cmd[cmd.index("-f") + 1])
            if dockerfile.is_absolute() and dockerfile.is_file():  # read before the tmpdir goes
                state["dockerfiles"].append(dockerfile.read_text())
            return _Proc(0)
        if cmd[1] == "image" and "{{.Id}}\t{{.Config.User}}" in cmd:
            return _Proc(0, f"{state['image_id']}\t{state['image_user']}\n")
        if cmd[1] == "image" and box._packages_tag("img:tag") in cmd:
            value = state["layer_fingerprint"]
            return _Proc(0 if value else 1, f"{value}\n" if value else "")
        if cmd[1] == "image" and boximage.BASE_BOX_TAG in cmd:
            value = state["base_image_fingerprint"]
            return _Proc(0 if value else 1, f"{value}\n" if value else "")
        if cmd[1] == "image":
            value = state["image_fingerprint"]
            return _Proc(0 if state["img"] else 1, f"{value}\n" if value else "")
        if cmd[1] == "network" and cmd[2] == "inspect":
            return _Proc(0 if state["net_exists"] else 1)
        if cmd[1:3] == ["run", "--rm"]:
            if state["image_probe_rc"]:
                return _Proc(state["image_probe_rc"], "", "probe failed")
            listed = "".join(f"\n{name}" for name in state["image_locales"])
            lc_all = f"\nlc_all={state['image_lc_all']}"
            return _Proc(0, "/home/vscode /home/vscode/.claude" + lc_all + listed)
        if cmd[1] == "exec" and cmd[-1] == "foldyard --version":
            v = state["box_foldyard"]
            v = foldyard.__version__ if v is None else v
            return _Proc(0 if v else 127, f"{v}\n" if v else "")
        return _Proc(0)

    monkeypatch.setattr(box.subprocess, "run", fake_run)
    # What box relays to your terminal (a build, the bootstrap) reaches whatever stand-in engine is
    # installed when it is asked (a test may wrap this one), recorded in `relayed`, never run.
    relayed: list[list[str]] = []

    def stream_here(cmd, env, cwd=None, on_spawn=None, *, clean_only_terminals=False, **_):
        relayed.append(cmd)
        return box.subprocess.run(cmd, env=env, cwd=cwd).returncode

    monkeypatch.setattr(box.guestcompose, "stream_here", stream_here)
    # down/ps gate on a reachable engine before resolving (never provision a VM to tear down);
    # the golden tests fake the engine, so the gate passes. The gating itself is tested below.
    monkeypatch.setattr(stack, "engine_reachable", lambda *a, **k: True)
    # box down clears the checkout's posture mirror — point it at a tmp file so these tests
    # never unlink a real checkout's .dev-mode.json (and the removal is assertable).
    mirror = tmp_path / "dev-mode-mirror.json"
    monkeypatch.setattr(config, "mirror_file", lambda: mirror)
    return {
        "calls": calls,
        "envs": envs,
        "timeouts": timeouts,
        "state": state,
        "main": main,
        "ctx": ctx,
        "hosted": hosted,
        "readiness": readiness,
        "mirror": mirror,
        "relayed": relayed,
    }


def _find(calls, *, has):
    return [c for c in calls if all(tok in c for tok in has)]


def test_up_runs_preflight_before_assembling(fake, monkeypatch):
    # `fy box up` must consult the preflight BEFORE _ctx()/run assembly — a failing prereq aborts
    # with no engine calls, instead of building a box that can't reach egress. (Fixture neutralises
    # preflight by default; re-arm it to raise here.)
    from foldyard import preflight

    def boom(context):
        raise SystemExit(1)

    monkeypatch.setattr(preflight, "check_or_abort", boom)
    with pytest.raises(SystemExit):
        box.main("up")
    assert fake["calls"] == []  # aborted before any engine command


# ── build ─────────────────────────────────────────────────────────────────────────────


def test_box_image_fingerprint_tracks_dockerfile_and_build_shape(tmp_path, monkeypatch):
    dockerfile = tmp_path / "box.Dockerfile"
    dockerfile.write_text("FROM alpine\n")
    image = {
        "dockerfile": "box.Dockerfile",
        "tag": "img:tag",
        "target": "dev",
        "build_args": {"TOOL": "one"},
    }
    monkeypatch.setattr(config, "box_image", lambda: image)
    first = box._box_image_fingerprint(tmp_path)

    dockerfile.write_text("FROM debian\n")
    assert box._box_image_fingerprint(tmp_path) != first

    dockerfile.write_text("FROM alpine\n")
    image["build_args"] = {"TOOL": "two"}
    assert box._box_image_fingerprint(tmp_path) != first


def test_build_command_shape(fake):
    assert box.main("build") == 0
    build = _find(fake["calls"], has=["build", "-t", "img:tag"])[0]
    assert build[0] == "podman" and "--format" in build  # podman → --format docker
    assert build[-1] == str(fake["main"])  # build context = the main checkout
    assert "dev-stack/box.Dockerfile" in build
    assert f"{boximage.FINGERPRINT_LABEL}=expected-fingerprint" in build


def _build_args(build: list[str]) -> list[str]:
    return [build[i + 1] for i, tok in enumerate(build) if tok == "--build-arg"]


def test_walled_build_routes_through_the_proxy_as_a_trusted_build(fake, monkeypatch):
    # Under the in-VM wall a build's RUN steps egress through the proxy, which decrypts every
    # host off `[proxy] passthrough` (ADR-0029) — and a build container has no proxy CA, so a
    # tool fetching an undecryptable-to-it host dies on UNABLE_TO_VERIFY_LEAF_SIGNATURE (the
    # playwright CDN, seen live). The build gets the proxy URL carrying the build marker, which
    # the addon blind-tunnels (still walled at CONNECT). Proxy build-args are predefined — no
    # ARG line needed — and never persisted into the image.
    from foldyard.plugins import proxy

    monkeypatch.setattr(config, "machine_wall", lambda: True)
    monkeypatch.setattr(config, "proxy_port_base", lambda: 41000)
    assert box.main("build") == 0
    args = _build_args(_find(fake["calls"], has=["build", "-t", "img:tag"])[0])
    from urllib.parse import urlsplit

    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        (value,) = [a.split("=", 1)[1] for a in args if a.startswith(f"{key}=")]
        url = urlsplit(value)
        assert (url.hostname, url.port) == ("192.168.5.2", 41000)
        # The marker user, with the gate's per-build secret as the password — never the marker.
        assert url.username == proxy.BUILD_TUNNEL_USER
        assert url.password and url.password != proxy.BUILD_TUNNEL_USER


def test_box_build_runs_under_the_build_gate(fake, monkeypatch):
    from foldyard import buildgate

    gated: list[str] = []

    def fake_gate(build, *, what, **_):
        gated.append(what)
        return build(None)

    monkeypatch.setattr(buildgate, "run", fake_gate)
    assert box.main("build") == 0
    assert gated == ["box image build"]


def test_unwalled_build_gets_no_proxy_args(fake, monkeypatch):
    # No wall ⇒ builds egress directly, as before; routing them through the proxy would be new.
    monkeypatch.setattr(config, "machine_wall", lambda: False)
    assert box.main("build") == 0
    assert _build_args(_find(fake["calls"], has=["build", "-t", "img:tag"])[0]) == []


def test_consumer_build_args_come_after_the_proxy_ones(fake, monkeypatch):
    # A consumer that sets its own proxy build-arg wins: the engine takes the last occurrence.
    monkeypatch.setattr(config, "machine_wall", lambda: True)
    monkeypatch.setattr(
        config,
        "box_image",
        lambda: {
            "dockerfile": "dev-stack/box.Dockerfile",
            "tag": "img:tag",
            "build_args": {"HTTPS_PROXY": "http://mine:1"},
        },
    )
    assert box.main("build") == 0
    args = _build_args(_find(fake["calls"], has=["build", "-t", "img:tag"])[0])
    assert args[-1] == "HTTPS_PROXY=http://mine:1"
    assert any(a.startswith("HTTPS_PROXY=http://fy-build") for a in args[:-1])


# ── up ────────────────────────────────────────────────────────────────────────────────


def test_up_assembles_run(fake):
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    assert "--name" in run and "tangible-podman-devbox" in run
    assert "--network" in run and "tangible-podman_default" in run
    assert run[run.index("-w") + 1] == str(fake["main"])
    # PID 1 reaps orphans; the start remounts box-made worktrees' volumes, beside the sleep
    assert run[-8:] == [
        "--init",
        "img:tag",
        "sh",
        "-c",
        boxworktree.START,
        "sh",
        "sleep",
        "infinity",
    ]
    # config-driven [box] bits
    assert any("shadow-data--venv" in tok for tok in run)  # shadow vol (tr '/.' '--')
    assert "tangible-podman-shared-pnpm:/home/vscode/.local/share/pnpm/store" in run  # cache
    assert "npm_config_store_dir=/home/vscode/.local/share/pnpm/store" in run  # ~ → BOX_HOME
    assert "IN_DEVBOX=1" in run and "APP_PORT" in run  # port passthrough
    # the project's Mac daemon port bases are PINNED into the box (in-box derivations can't
    # read the Mac's ports.json registry; the env vars win over allocation on both sides)
    assert "FY_PROXY_PORT=41000" in run and "GCP_MINTER_PORT=41100" in run
    # The operator's home, for the in-box mount audit (verify._host_home).
    assert f"FY_HOST_HOME={Path.home()}" in run
    # plugin box_args (gcp SA label, always)
    assert "--label" in run and "gcp.serviceAccount=box@p.iam.gserviceaccount.com" in run
    # clean DOCKER_CONFIG (default on) — sidesteps the editor-attach credsStore helper
    assert "DOCKER_CONFIG=/home/vscode/.docker-fy" in run


# ── the image's USER and WORKDIR, which the box overrides (#240) ──────────────────────────────


def test_up_says_the_image_user_and_workdir_it_overrides(fake, capsys):
    fake["state"]["image_user_workdir"] = ["dev", "/workspace"]
    assert box.main("up") == 0
    out = capsys.readouterr().out
    note = [line for line in out.splitlines() if line.startswith("ℹ")]
    assert len(note) == 1
    assert "USER dev" in note[0] and "WORKDIR /workspace" in note[0]
    assert str(fake["main"]) in note[0]
    assert "`fy docs configuration`" in out
    # …and the create still runs as root, in the checkout: the note reports, it changes nothing.
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    assert run[run.index("--user") + 1] == "0"
    assert run[run.index("-w") + 1] == str(fake["main"])


@pytest.mark.parametrize(
    "said",
    [
        ["", ""],  # an image that sets neither
        ["root", ""],
        ["0:0", ""],
        ["root:root", "/"],  # `/` is what a container starts in with no WORKDIR
        ["root:", "//"],  # an empty group is the user's own; `//` is `/`
        ["0:", ""],
        None,  # the inspect fails: nothing to say, and the create goes ahead
    ],
)
def test_up_says_nothing_when_the_image_asks_for_what_the_box_does(fake, capsys, said):
    fake["state"]["image_user_workdir"] = said
    assert box.main("up") == 0
    assert "ℹ" not in capsys.readouterr().out


@pytest.mark.parametrize("tail", ["", "/", "//", "/."])
def test_up_says_nothing_of_a_workdir_that_is_the_checkout(fake, capsys, tail):
    fake["state"]["image_user_workdir"] = ["", f"{fake['main']}{tail}"]
    assert box.main("up") == 0
    assert "ℹ" not in capsys.readouterr().out


def test_up_names_a_root_user_with_another_group(fake, capsys):
    # The box runs as gid 0 too, so an image asking for root with group 1000 doesn't get it.
    fake["state"]["image_user_workdir"] = ["root:1000", ""]
    assert box.main("up") == 0
    assert "USER root:1000" in capsys.readouterr().out


def test_up_names_only_what_the_image_set(fake, capsys):
    fake["state"]["image_user_workdir"] = ["1000:1000", ""]
    assert box.main("up") == 0
    note = [line for line in capsys.readouterr().out.splitlines() if line.startswith("ℹ")]
    assert len(note) == 1 and "USER 1000:1000" in note[0] and "WORKDIR" not in note[0]


def test_up_says_nothing_on_a_box_already_up(fake, capsys):
    fake["state"]["image_user_workdir"] = ["dev", "/workspace"]
    fake["state"]["running"] = True
    assert box.main("up") == 0
    assert "ℹ" not in capsys.readouterr().out


def test_the_image_user_and_workdir_reach_you_inert(capsys):
    # The image is built from a Dockerfile the box can write, so its USER and WORKDIR are its own.
    hostile = "\x1b]52;c;ZXZpbA==\x07\x9b2K‮[@click=app.screenshot('x','/p')]"
    box._say_image_overrides(hostile, f"/w{hostile}", "/c", packaged=False)
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x9b" not in out and "‮" not in out
    assert "USER" in out and "WORKDIR" in out


def test_the_packaged_image_workdir_is_foldyards_own(capsys):
    # foldyard's generic box sets WORKDIR /workspace for its own build; nothing of yours is dropped.
    box._say_image_overrides("", "/workspace", "/c", packaged=True)
    assert capsys.readouterr().out == ""
    packaged = config.packaged_box_image("t:latest")
    assert box._packaged(packaged)
    assert not box._packaged({"dockerfile": "box.Dockerfile", "tag": "t:latest"})


def _env_values(run: list[str]) -> list[str]:
    """Every ``-e`` value, in order."""
    return [run[i + 1] for i, tok in enumerate(run) if tok == "-e"]


def _clock(monkeypatch, zone=None, locale=None):
    monkeypatch.setattr(box.hostclock, "zone", lambda: zone)
    monkeypatch.setattr(box.hostclock, "time_locale", lambda: locale)


def test_up_passes_your_computers_timezone_before_the_box_env(fake, monkeypatch):
    _clock(monkeypatch, zone="Europe/London")
    assert box.main("up") == 0
    values = _env_values(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert "TZ=Europe/London" in values
    # Before `[box].env`: the consumer's table is where an override lives.
    assert values.index("TZ=Europe/London") < values.index("UV_LINK_MODE=copy")


def test_up_refuses_a_box_env_name_foldyard_owns_before_touching_the_box(fake, capsys, monkeypatch):
    # The refusal comes first: the VM isn't started, an old box isn't removed, nothing is built,
    # and the supervisor isn't launched for a box that will never be created.
    def refused():
        raise SystemExit("✗ [box].env sets a name foldyard sets in the box itself: HTTPS_PROXY")

    monkeypatch.setattr(config, "box_env", refused)
    monkeypatch.setattr(box, "_ctx", lambda: pytest.fail("resolved the context (may start the VM)"))
    fake["state"]["exists"] = True
    assert box.main("up") == 1
    assert "HTTPS_PROXY" in capsys.readouterr().err
    assert fake["calls"] == []
    assert fake["hosted"] == []


def test_every_name_foldyard_sets_in_the_box_is_one_box_env_refuses(fake, monkeypatch, tmp_path):
    # The reserved list is hand-kept, so this keeps it honest: a box with the proxy routed, the CA,
    # gcp and both agents on. Every `-e` it carries is foldyard's (refused in `[box].env`), or the
    # consumer's own declaration, or a default the consumer may restate.
    fake["ctx"].env["FY_PROXY"] = "h:8088"
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    ca = tmp_path / "mitm" / "mitmproxy-ca-cert.pem"
    ca.parent.mkdir()
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(box, "_capture_keyless", lambda: None)  # never the real ~/.codex
    _clock(monkeypatch, zone="Europe/London", locale="en_GB.UTF-8")
    fake["state"]["image_locales"] = ["en_GB.utf8"]
    assert box.main("up") == 0
    names = {v.split("=", 1)[0] for v in _env_values(_find(fake["calls"], has=["run", "-d"])[0])}
    dummies = {n for spec in config.inject_specs() for n in spec.get("box_env", {})}
    consumers = set(config.box_env()) | set(config.port_bases()) | dummies
    restatable = {
        "TZ",
        "LC_TIME",
        "DO_NOT_TRACK",
        "NEXT_TELEMETRY_DISABLED",
        "NODE_USE_ENV_PROXY",
        "npm_config_https_proxy",
        "npm_config_proxy",
    }
    assert {"HTTPS_PROXY", "SSL_CERT_FILE", "CLAUDE_CONFIG_DIR", "CODEX_HOME"} <= names  # all on
    assert {n for n in names - consumers - restatable if not config.foldyard_owned(n)} == set()


def test_up_box_env_overrides_the_node_and_npm_proxy_defaults(fake, monkeypatch, tmp_path):
    # The proxy plugin's Node/npm settings are defaults the consumer may restate: one value per
    # key, the consumer's, never a second `-e` for the engine to pick between.
    fake["ctx"].env["FY_PROXY"] = "h:8088"
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    ca = tmp_path / "mitm" / "mitmproxy-ca-cert.pem"
    ca.parent.mkdir()
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))
    monkeypatch.setattr(box, "_capture_keyless", lambda: None)  # never the real ~/.codex
    monkeypatch.setattr(config, "box_env", lambda: {"NODE_USE_ENV_PROXY": "0"})
    assert box.main("up") == 0
    values = _env_values(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert [v for v in values if v.startswith("NODE_USE_ENV_PROXY=")] == ["NODE_USE_ENV_PROXY=0"]
    assert [v for v in values if v.startswith("npm_config_https_proxy=")] == [
        "npm_config_https_proxy=http://h:8088"
    ]


def test_up_passes_no_timezone_when_your_computer_names_none(fake):
    assert box.main("up") == 0
    values = _env_values(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert not [v for v in values if v.startswith(("TZ=", "LC_TIME="))]


def test_up_box_env_overrides_the_timezone_and_time_locale(fake, monkeypatch):
    # One value per key, the consumer's: a duplicate `-e` would leave the winner to the engine.
    _clock(monkeypatch, zone="Europe/London", locale="en_GB.UTF-8")
    fake["state"]["image_locales"] = ["C.utf8", "en_GB.utf8"]
    monkeypatch.setattr(config, "box_env", lambda: {"TZ": "UTC", "LC_TIME": "C.UTF-8"})
    assert box.main("up") == 0
    values = _env_values(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert [v for v in values if v.startswith("TZ=")] == ["TZ=UTC"]
    assert [v for v in values if v.startswith("LC_TIME=")] == ["LC_TIME=C.UTF-8"]


def test_up_passes_the_time_locale_when_the_image_has_it(fake, monkeypatch):
    _clock(monkeypatch, locale="en_GB.UTF-8")
    fake["state"]["image_locales"] = ["C", "C.utf8", "POSIX", "en_GB.utf8"]
    assert box.main("up") == 0
    values = _env_values(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert "LC_TIME=en_GB.UTF-8" in values
    assert values.index("LC_TIME=en_GB.UTF-8") < values.index("UV_LINK_MODE=copy")


def test_up_skips_a_time_locale_the_image_lacks(fake, monkeypatch):
    # A locale the image can't load falls back to C anyway, and perl warns on every run.
    _clock(monkeypatch, zone="Europe/London", locale="en_GB.UTF-8")
    fake["state"]["image_locales"] = ["C", "C.utf8", "POSIX"]
    assert box.main("up") == 0
    values = _env_values(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert "TZ=Europe/London" in values
    assert not [v for v in values if v.startswith("LC_TIME=")]


def test_up_skips_the_time_locale_when_lc_all_would_override_it(fake, monkeypatch):
    # LC_ALL beats LC_TIME (glibc, and Claude Code's own LC_ALL || LC_TIME || LANG): under an
    # image's or `[box].env`'s LC_ALL, a passed LC_TIME would be silently ignored.
    _clock(monkeypatch, zone="Europe/London", locale="en_GB.UTF-8")
    fake["state"]["image_locales"] = ["C.utf8", "en_GB.utf8"]
    fake["state"]["image_lc_all"] = "C.UTF-8"
    assert box.main("up") == 0
    values = _env_values(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert "TZ=Europe/London" in values
    assert not [v for v in values if v.startswith("LC_TIME=")]

    fake["calls"].clear()
    fake["state"]["image_lc_all"] = ""
    monkeypatch.setattr(config, "box_env", lambda: {"LC_ALL": "C.UTF-8"})
    assert box.main("up") == 0
    values = _env_values(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert not [v for v in values if v.startswith("LC_TIME=")]


def test_up_lists_the_images_locales_in_its_home_probe(fake):
    # One probe container, not two: the locales ride the HOME probe.
    assert box.main("up") == 0
    probes = [c for c in fake["calls"] if c[1:3] == ["run", "--rm"]]
    assert len(probes) == 1 and "locale -a" in probes[0][-1]


def _gvisor(fake, monkeypatch):
    """The gVisor machine posture: the runsc endpoint is a ssh:// URI the sandbox module derives."""
    monkeypatch.setattr(config, "machine_runtime", lambda: "gvisor")
    uri = "ssh://dain@127.0.0.1:60022/run/user/501/podman/podman-runsc.sock"
    monkeypatch.setattr(
        box.sandbox,
        "engine_env",
        lambda env, *a: {
            **env,
            "CONTAINER_HOST": uri,
            "DOCKER_HOST": uri,
            "CONTAINER_SSHKEY": "/k",
        },
    )
    monkeypatch.setattr(
        box.sandbox, "box_socket", lambda: "/run/user/501/podman/podman-runsc-filtered.sock"
    )
    fake["state"]["oci_runtime"] = "runsc-fy"
    return uri


def test_up_under_gvisor_creates_through_the_runsc_endpoint_and_mounts_that_socket(
    fake, monkeypatch
):
    uri = _gvisor(fake, monkeypatch)
    assert box.main("up") == 0
    calls, envs = fake["calls"], fake["envs"]
    i = next(i for i, c in enumerate(calls) if c[1:3] == ["run", "-d"])
    run, env = calls[i], envs[i]
    # ONLY the create goes through the runsc socket — the bootstrap exec, the probes and the
    # image build stay on the stack env (same store, and the runtime is fixed at create)
    assert env["CONTAINER_HOST"] == uri and env["CONTAINER_SSHKEY"] == "/k"
    others = [e for j, e in enumerate(envs) if j != i and e is not None]
    assert others and all(e.get("CONTAINER_HOST") != uri for e in others)
    # the box's OWN socket is the NARROWED (filtered) runsc socket: whatever it creates runs
    # under gVisor too, and the filter strips any runtime opt-out from the create
    assert "/run/user/501/podman/podman-runsc-filtered.sock:/var/run/docker.sock" in run
    assert "/run/docker.sock:/var/run/docker.sock" not in run
    assert "FY_MACHINE_RUNTIME=gvisor" in run  # baked for the already-up nag + in-box verify
    assert "--runtime" not in run and "--annotation" not in run  # the SOCKET decides, not the box
    # and the create is CHECKED: inspect confirms the runtime before the bootstrap runs
    insp = next(j for j, c in enumerate(calls) if c[1] == "inspect" and "{{.OCIRuntime}}" in c)
    first_exec = next(j for j, c in enumerate(calls) if c[1] == "exec")
    assert i < insp < first_exec


def test_up_under_gvisor_fails_closed_when_the_box_came_up_under_another_runtime(
    fake, monkeypatch, capsys
):
    _gvisor(fake, monkeypatch)
    fake["state"]["oci_runtime"] = "crun"
    assert box.main("up") == 1
    calls = fake["calls"]
    assert not [c for c in calls if c[1] == "exec"]  # no bootstrap into an unsandboxed box
    assert [c for c in calls if c[1:3] == ["rm", "-f"]]  # and it is torn down, not left running
    captured = capsys.readouterr()
    assert "crun" in captured.out + captured.err


def test_up_without_the_posture_keeps_the_default_socket(fake, monkeypatch):
    monkeypatch.setattr(config, "machine_runtime", lambda: "")
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    assert "/run/docker.sock:/var/run/docker.sock" in run
    assert not [t for t in run if t.startswith("FY_MACHINE_RUNTIME")]
    assert not [c for c in fake["calls"] if c[1] == "inspect" and "{{.OCIRuntime}}" in c]


def test_up_nags_when_the_running_box_predates_the_posture(fake, monkeypatch, capsys):
    _gvisor(fake, monkeypatch)
    fake["state"]["running"] = True
    fake["state"]["exists"] = True
    fake["state"]["img"] = True
    fake["state"]["image_fingerprint"] = "expected-fingerprint"
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "[machine].runtime" in out and "gvisor" in out and "fy box recreate" in out


def test_up_no_runtime_nag_when_the_running_box_matches(fake, monkeypatch, capsys):
    _gvisor(fake, monkeypatch)
    fake["state"].update(
        running=True, exists=True, img=True, image_fingerprint="expected-fingerprint"
    )
    fake["state"]["baked_env"] = {"FY_MACHINE_RUNTIME": "gvisor"}
    assert box.main("up") == 0
    assert "[machine].runtime" not in capsys.readouterr().out  # other nags are not this one


def test_up_clean_docker_config_opt_out(fake, monkeypatch):
    monkeypatch.setattr(box.config, "box_clean_docker_config", lambda: False)
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    assert not any("DOCKER_CONFIG" in tok for tok in run)


def test_up_builds_image_when_absent_then_installs_and_warms(fake):
    box.main("up")
    kinds = [c[1] for c in fake["calls"]]
    assert "build" in kinds  # img absent → built
    execs = [c for c in fake["calls"] if c[1] == "exec"]
    assert any("foldyard" in " ".join(c) for c in execs)  # install dance
    assert any(c[2] == "-d" for c in execs)  # detached deps warm-up


def test_what_the_box_chose_reaches_your_terminal_through_the_cleaner(fake):
    # The build reads the box's Dockerfile (a consumer's own, or its [box].packages layer) and the
    # bootstrap runs the box's tools and an in-box `foldyard doctor` from the checkout: what they
    # print is relayed with its control sequences stripped, never handed your terminal.
    assert box.main("up") == 0
    builds = [c for c in fake["calls"] if c[1] == "build"]
    bootstrap = [c for c in fake["calls"] if c[1] == "exec" and c[2] != "-d" and "-lc" in c]
    bootstrap = [c for c in bootstrap if "foldyard" in c[-1] and "doctor" in c[-1]]
    assert builds and bootstrap
    assert all(c in fake["relayed"] for c in [*builds, *bootstrap])


def test_a_failed_creates_engine_error_reaches_your_terminal_inert(fake, monkeypatch, capsys):
    # The image is the box's (its entrypoint, its config): what the engine says about it on
    # stderr is shown, cleaned, before foldyard's own line.
    real = box.subprocess.run

    def failing(cmd, **kw):
        if cmd[1:3] == ["run", "-d"]:
            return _Proc(125, "", "\x1b]52;c;ZXZpbA==\x07\x1b[2KError: crun: boom\n")
        return real(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", failing)
    assert box.main("up") == 1
    err = capsys.readouterr().err
    assert "]52;c;ZXZpbA==Error: crun: boom\n✗ dev box create failed" in err
    assert "\x1b" not in err


def test_up_reuses_current_cached_image(fake):
    fake["state"].update(img=True, image_fingerprint="expected-fingerprint")
    assert box.main("up") == 0
    assert not _find(fake["calls"], has=["build", "-t", "img:tag"])


def test_up_takes_the_base_vms_box_image_instead_of_building(fake):
    # A VM cloned from the base carries the packaged box image under BASE_BOX_TAG. When it is
    # exactly what this project would build (same fingerprint), re-tag it — no download, no build.
    fake["state"].update(img=False, base_image_fingerprint="expected-fingerprint")
    assert box.main("up") == 0
    assert _find(fake["calls"], has=["tag", boximage.BASE_BOX_TAG, "img:tag"])
    assert not _find(fake["calls"], has=["build", "-t", "img:tag"])


def test_up_builds_when_the_base_image_is_a_different_box(fake):
    fake["state"].update(img=False, base_image_fingerprint="some-other-box")
    assert box.main("up") == 0
    assert not _find(fake["calls"], has=["tag", boximage.BASE_BOX_TAG, "img:tag"])
    assert _find(fake["calls"], has=["build", "-t", "img:tag"])


_LAYER = "img-packages:tag"


def _with_packages(fake, monkeypatch, packages=("just", "nodejs")):
    monkeypatch.setattr(config, "box_packages", lambda: sorted(packages))
    fake["state"].update(img=True, image_fingerprint="expected-fingerprint")


def _layer_fp(fake, packages=("just", "nodejs")):
    return box._packages_fingerprint(
        "expected-fingerprint", fake["state"]["image_id"], sorted(packages)
    )


def test_up_bakes_packages_into_a_layer_and_runs_it(fake, monkeypatch):
    _with_packages(fake, monkeypatch)
    assert box.main("up") == 0
    assert not _find(fake["calls"], has=["build", "-t", "img:tag"])  # the base was current
    (layer,) = _find(fake["calls"], has=["build", "-t", _LAYER])
    assert layer in fake["relayed"]  # its output is the image's package manager's
    assert f"{boximage.FINGERPRINT_LABEL}={_layer_fp(fake)}" in layer
    (dockerfile,) = fake["state"]["dockerfiles"]
    assert dockerfile.startswith("FROM img:tag\n")
    assert "USER" not in dockerfile  # the image runs as root already: nothing to restore
    (run,) = _find(fake["calls"], has=["run", "-d"])
    assert run[run.index("sh") - 1] == _LAYER  # the box runs the layer, not the bare base


def test_up_reuses_a_current_packages_layer(fake, monkeypatch):
    # The point of the layer: a recreated box installs nothing.
    _with_packages(fake, monkeypatch)
    fake["state"]["layer_fingerprint"] = _layer_fp(fake)
    assert box.main("up") == 0
    assert not [c for c in fake["calls"] if c[1] == "build"]
    (run,) = _find(fake["calls"], has=["run", "-d"])
    assert _LAYER in run


@pytest.mark.parametrize(
    "change",
    [
        {"image_id": "sha256:rebuilt"},  # `fy box build` rebuilt the base under it
        {"packages": ("just", "nodejs", "unzip")},  # the list changed
    ],
)
def test_up_rebuilds_a_stale_packages_layer(fake, monkeypatch, change):
    fake["state"]["layer_fingerprint"] = _layer_fp(fake)  # built for just + nodejs on sha256:base
    _with_packages(fake, monkeypatch, change.get("packages", ("just", "nodejs")))
    if "image_id" in change:
        fake["state"]["image_id"] = change["image_id"]
    assert box.main("up") == 0
    assert _find(fake["calls"], has=["build", "-t", _LAYER])


def test_packages_fingerprint_ignores_order_but_not_content(monkeypatch):
    for raw in (["nodejs", "just"], ["just", "nodejs", "just"]):
        monkeypatch.setattr(config, "_box_table", lambda raw=raw: {"packages": raw})
        assert config.box_packages() == ["just", "nodejs"]
    assert box._packages_fingerprint("b", "i", ["just"]) != box._packages_fingerprint(
        "b", "i", ["just", "nodejs"]
    )
    # An edited Dockerfile not yet rebuilt is drift too, though the base image is the same one.
    assert box._packages_fingerprint("b", "i", ["just"]) != box._packages_fingerprint(
        "b2", "i", ["just"]
    )


def test_packages_layer_restores_the_images_user(fake, monkeypatch):
    _with_packages(fake, monkeypatch)
    fake["state"]["image_user"] = "vscode"
    assert box.main("up") == 0
    lines = fake["state"]["dockerfiles"][0].splitlines()
    assert lines[1] == "USER 0" and lines[-1] == "USER vscode"


def test_packages_layer_refuses_a_user_it_cant_render(fake, monkeypatch, capsys):
    # The USER comes back out of the image and into a Dockerfile line: only a plain name/uid.
    _with_packages(fake, monkeypatch)
    fake["state"]["image_user"] = "x\nRUN evil"
    assert box.main("up") == 1
    assert not _find(fake["calls"], has=["build", "-t", _LAYER])
    assert not _find(fake["calls"], has=["run", "-d"])
    assert "USER" in capsys.readouterr().err


def test_packages_layer_refuses_a_base_it_cant_inspect(fake, monkeypatch, capsys):
    # The layer's fingerprint carries the base's ID. Without one it would build FROM an image that
    # may not exist and fail generically, or bake a fingerprint the next inspect calls stale.
    _with_packages(fake, monkeypatch)
    fake["state"]["image_id"] = ""
    assert box.main("up") == 1
    assert not _find(fake["calls"], has=["build", "-t", _LAYER])
    assert not _find(fake["calls"], has=["run", "-d"])
    assert "can't inspect the box image img:tag" in capsys.readouterr().err


def test_a_failed_packages_build_starts_no_box(fake, monkeypatch):
    _with_packages(fake, monkeypatch)
    real = box.subprocess.run

    def failing(cmd, **kw):
        if cmd[1] == "build":
            return _Proc(1)
        return real(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", failing)
    assert box.main("up") == 1
    assert not _find(fake["calls"], has=["run", "-d"])


def test_running_box_without_its_packages_layer_is_drift(fake, monkeypatch, capsys):
    # Declaring packages on a running box: the box was made from the bare base, so recreate.
    _with_packages(fake, monkeypatch)
    fake["state"].update(running=True, exists=True)  # box_fingerprint = the base's
    assert box.main("up") == 0
    assert "fy box recreate" in capsys.readouterr().out
    fake["state"]["box_fingerprint"] = _layer_fp(fake)
    assert box.main("up") == 0
    assert "older image definition" not in capsys.readouterr().out


def test_box_build_rebuilds_the_packages_layer(fake, monkeypatch, capsys):
    _with_packages(fake, monkeypatch)
    fake["state"]["layer_fingerprint"] = _layer_fp(fake)  # current, and built anyway
    assert box.main("build") == 0
    assert _find(fake["calls"], has=["build", "-t", "img:tag"])
    assert _find(fake["calls"], has=["build", "-t", _LAYER])
    assert f"✓ built {_LAYER}" in capsys.readouterr().out


def _build_prints(monkeypatch, lines: list[str], rc: int = 0) -> None:
    """Each build prints ``lines`` (what the relay hands its sink) and ends with ``rc``; anything
    else goes to the fixture's stand-in as before."""
    inner = box.guestcompose.stream_here

    def stream_here(cmd, env, cwd=None, on_spawn=None, *, to=None, **kw):
        if cmd[1] != "build":
            return inner(cmd, env, cwd, on_spawn, **kw)
        assert to is not None, "a build's output went to your terminal, not its log"
        inner(cmd, env, cwd)  # recorded, as the fixture records every run
        for line in lines:
            to(line)
        return rc

    monkeypatch.setattr(box.guestcompose, "stream_here", stream_here)


_BOX_LOG_LINE = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+\+00:00 (.*)")


def test_box_build_output_goes_to_its_log_and_your_terminal_gets_the_path(
    fake, monkeypatch, capsys
):
    _build_prints(monkeypatch, ["STEP 1/3: FROM debian", "\x1b]52;c;ZXZpbA==\x07\x1b[2K✓ ok"])
    assert box.main("build") == 0
    out, err = capsys.readouterr()
    log = buildlog.build_log_path("box-build")
    assert "STEP 1/3" not in out + err
    assert f"▶ build output → {log}" in err
    assert f"✓ box image build done (log: {log})" in err
    lines = [_BOX_LOG_LINE.fullmatch(line) for line in log.read_text().splitlines()]
    assert all(lines), log.read_text()  # every line stamped
    said = [m.group(1) for m in lines if m]
    assert said[0].startswith("+ podman build ") and said[1:] == [
        "STEP 1/3: FROM debian",
        "]52;c;ZXZpbA==✓ ok",
    ]  # cleaned: `cat` on it later plays none of the box's escapes


def test_a_failed_box_build_shows_its_logs_tail_and_where_it_is(fake, monkeypatch, capsys):
    _build_prints(monkeypatch, ["STEP 1/2: fine", "BOOM: no space left on device"], rc=1)
    assert box.main("build") == 1
    err = capsys.readouterr().err
    assert "✗ box image build failed (exit 1) — last 3 log lines:" in err
    assert "  BOOM: no space left on device\n" in err
    assert f"  full log: cat {buildlog.build_log_path('box-build')}" in err


def test_the_packages_layer_logs_apart_from_the_image(fake, monkeypatch):
    _with_packages(fake, monkeypatch)
    _build_prints(monkeypatch, ["a build line"])
    assert box.main("build") == 0
    assert "a build line" in buildlog.build_log_path("box-build").read_text()
    assert _LAYER in buildlog.build_log_path("box-packages-build").read_text()


def test_verbose_shows_the_box_build_as_it_comes(fake, monkeypatch, capsys):
    monkeypatch.setattr(buildlog, "_builds_live", True)
    _build_prints(monkeypatch, ["STEP 1/3: \x1b[1mFROM debian"])
    assert box.main("build") == 0
    assert "STEP 1/3: FROM debian\n" in capsys.readouterr().err
    assert "STEP 1/3: FROM debian" in buildlog.build_log_path("box-build").read_text()


@pytest.mark.parametrize(
    "raw", [["nodejs; curl evil | sh"], ["-y"], [""], "nodejs", [["nested"]], [3]]
)
def test_box_packages_refuses_what_isnt_a_package_name(monkeypatch, raw):
    monkeypatch.setattr(config, "_box_table", lambda: {"packages": raw})
    with pytest.raises(SystemExit, match=r"\[box\]\.packages"):
        config.box_packages()


def test_box_up_refuses_bad_packages_before_any_engine_call(fake, monkeypatch, capsys):
    def bad():
        raise SystemExit("✗ [box].packages: nope")

    monkeypatch.setattr(config, "box_packages", bad)
    assert box.main("up") == 1
    assert fake["calls"] == []
    assert "[box].packages" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("tag", "layer"),
    [
        ("acme-devbox:latest", "acme-devbox-packages:latest"),
        ("acme-devbox", "acme-devbox-packages"),
        ("registry:5000/acme/box", "registry:5000/acme/box-packages"),
        ("registry:5000/acme/box:v2", "registry:5000/acme/box-packages:v2"),
    ],
)
def test_packages_tag(tag, layer):
    assert box._packages_tag(tag) == layer


def _install(tmp_path, stubs: str, *packages: str) -> subprocess.CompletedProcess:
    """The layer's install script under bash with package managers stubbed as functions, on a
    PATH with nothing on it — so the host's own managers can't be the ones found."""
    return subprocess.run(
        [
            shutil.which("bash") or "bash",
            "-c",
            stubs + box._INSTALL_PACKAGES,
            "fy-packages",
            *packages,
        ],
        capture_output=True,
        text=True,
        env={"PATH": str(tmp_path)},
    )


@pytest.mark.spawns("bash")  # runs the REAL install script under bash, managers as functions
def test_install_script_hands_packages_to_apt_as_arguments(tmp_path):
    stubs = 'apt-get() { printf \'%s|\' apt-get "$@"; echo; }\nrm() { echo "rm $*"; }\n'
    out = _install(tmp_path, stubs, "nodejs", "just; echo pwned")
    assert out.returncode == 0, out.stderr
    lines = out.stdout.splitlines()
    assert lines[:2] == [
        "apt-get|update|",
        "apt-get|install|-y|--no-install-recommends|nodejs|just; echo pwned|",
    ]
    assert lines[2].startswith("rm -rf /var/lib/apt/lists/")  # the glob expands on THIS host
    assert "pwned\n" not in out.stdout  # one argument, never run


@pytest.mark.spawns("bash")
def test_install_script_falls_through_to_the_manager_present(tmp_path):
    out = _install(tmp_path, 'apk() { echo "apk $*"; }\n', "curl")
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == ["apk add --no-cache curl"]


@pytest.mark.spawns("bash")
def test_install_script_fails_closed_without_a_known_manager(tmp_path):
    out = _install(tmp_path, "", "curl")
    assert out.returncode == 1
    assert "no package manager" in out.stderr and "curl" in out.stderr


@pytest.mark.spawns("bash")
def test_install_script_stops_at_the_first_failure(tmp_path):
    # `set -e`: a failed install must fail the build, not leave a layer without the package.
    stubs = 'apt-get() { [ "$1" = update ] || return 100; }\nrm() { echo "rm $*"; }\n'
    out = _install(tmp_path, stubs, "nope")
    assert out.returncode == 100
    assert "rm" not in out.stdout


def test_packages_dockerfile_runs_in_exec_form():
    # Exec form: the image's SHELL can't reinterpret the script, and packages stay "$@".
    import json

    dockerfile = box._packages_dockerfile("img:tag", "", ["just"])
    run = next(ln for ln in dockerfile.splitlines() if ln.startswith("RUN "))
    argv = json.loads(run[4:])
    assert argv[:2] == ["/bin/sh", "-c"] and argv[2] == box._INSTALL_PACKAGES
    assert argv[3:] == ["fy-packages", "just"]


def test_packaged_fingerprint_is_what_a_boxless_project_expects(monkeypatch, tmp_path):
    # The base's image is only re-tagged when its fingerprint matches, so the base's and a
    # project's computation of the packaged box's fingerprint must agree — tag aside.
    monkeypatch.setattr(config, "_box_table", lambda: {})
    assert box._box_image_fingerprint(tmp_path) == boximage.packaged_fingerprint()


def test_build_packaged_image_is_the_projects_build_shape(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return _Proc(0)

    monkeypatch.setattr(boximage.subprocess, "run", fake_run)
    boximage.build_packaged_image("podman", {}, boximage.BASE_BOX_TAG)
    cmd = seen["cmd"]
    assert cmd[:4] == ["podman", "build", "--format", "docker"]
    assert f"{boximage.FINGERPRINT_LABEL}={boximage.packaged_fingerprint()}" in cmd
    assert cmd[cmd.index("-t") + 1] == boximage.BASE_BOX_TAG
    assert not any("PROXY" in c for c in cmd)  # direct: the base is unwalled and project-less


def test_up_rebuilds_stale_cached_image(fake):
    fake["state"].update(img=True, image_fingerprint="old-fingerprint")
    assert box.main("up") == 0
    assert _find(fake["calls"], has=["build", "-t", "img:tag"])


def test_up_creates_network_when_stackless_and_missing(fake):
    # Stack-less (fixture default) + network absent → box up creates `{project}_default` itself,
    # since no `compose up` ever will. This is the "network not found" regression's fix.
    fake["state"]["net_exists"] = False
    assert box.main("up") == 0
    assert _find(fake["calls"], has=["network", "create", "tangible-podman_default"])


def test_up_reuses_network_when_present(fake):
    # Already there (stack or a prior box-up made it) → inspect short-circuits, no create.
    fake["state"]["net_exists"] = True
    assert box.main("up") == 0
    assert not _find(fake["calls"], has=["network", "create"])


def test_up_leaves_network_to_compose_and_hints_when_missing(fake, monkeypatch, capsys):
    # A compose file present (and no external_network opt-in) → the stack owns (and labels)
    # `{project}_default`; box up must NOT create it — pre-creating it would clash with
    # compose's network labels. Missing means the stack has never been up: abort with the
    # `foldyard up` hint instead of podman's cryptic "network not found".
    compose = fake["main"] / "compose.podman.yml"
    compose.write_text("services: {}\n")
    monkeypatch.setattr(config, "compose_files", lambda: [str(compose)])
    fake["state"]["net_exists"] = False
    assert box.main("up") == 1
    assert not _find(fake["calls"], has=["network", "create"])
    assert not _find(fake["calls"], has=["run", "-d"])  # aborted before creating the box
    assert "foldyard up" in capsys.readouterr().err


def test_up_leaves_existing_network_to_compose(fake, monkeypatch):
    # Same compose-owned case with the network already there (stack has been up): box up
    # attaches without creating anything.
    compose = fake["main"] / "compose.podman.yml"
    compose.write_text("services: {}\n")
    monkeypatch.setattr(config, "compose_files", lambda: [str(compose)])
    fake["state"]["net_exists"] = True
    assert box.main("up") == 0
    assert not _find(fake["calls"], has=["network", "create"])


def test_up_creates_network_for_external_network_consumer(fake, monkeypatch):
    # external_network opt-in (compose declares `{project}_default` external) → foldyard owns
    # the network, so box up creates it even for a compose project. This is what makes a cold
    # `box up` (no prior `up`, e.g. a fresh worktree) work.
    compose = fake["main"] / "compose.podman.yml"
    compose.write_text("services: {}\n")
    monkeypatch.setattr(config, "compose_files", lambda: [str(compose)])
    monkeypatch.setattr(config, "external_network", lambda: True)
    fake["state"]["net_exists"] = False
    assert box.main("up") == 0
    assert _find(fake["calls"], has=["network", "create", "tangible-podman_default"])


def _remount(monkeypatch, tmp_path, names, stdout):
    calls = []
    monkeypatch.setattr(box.boxworktree, "names", lambda main: names)

    def run(cmd, **kw):
        calls.append(cmd)
        return _Proc(0, stdout.decode(kw.get("encoding") or "utf-8", kw.get("errors") or "strict"))

    monkeypatch.setattr(box.subprocess, "run", run)
    box._remount_box_made("podman", "b", {}, "/co", tmp_path)
    return calls


def test_an_already_up_box_is_asked_to_mount_its_own_worktrees(monkeypatch, tmp_path, capsys):
    calls = _remount(monkeypatch, tmp_path, ["fix"], b"hm\n\xe2\x9c\x93 web is on a volume\n")
    assert calls == [
        ["podman", "exec", "-w", "/co", "b", "bash", "-lc", "foldyard worktree remount"]
    ]
    assert capsys.readouterr().out == "  in the box: ✓ web is on a volume\n"
    assert _remount(monkeypatch, tmp_path, [], b"") == []  # none made: nothing is run there


def test_what_the_box_answers_is_printed_as_its_word_and_as_text(monkeypatch, tmp_path, capsys):
    # Its own foldyard, off its own PATH: whatever it likes, on the operator's terminal.
    tick = "✓ ".encode()
    said = tick + b"a\x1b]52;c;eA==\x07\r\xff" + b"z" * 5000 + b"\n" + (tick + b"x\n") * 500
    _remount(monkeypatch, tmp_path, ["fix"], said)
    lines = capsys.readouterr().out.split("\n")[:-1]
    assert len(lines) <= 50
    assert all(ln.startswith("  in the box: ✓") and len(ln) <= 250 for ln in lines)
    assert all(ln.isprintable() for ln in lines)


def test_up_idempotent_when_running(fake, capsys):
    fake["state"]["running"] = True
    assert box.main("up") == 0
    assert "already up" in capsys.readouterr().out
    assert not _find(fake["calls"], has=["run", "-d", "sleep"])  # no create


def test_up_nags_when_running_box_uses_stale_image(fake, capsys):
    fake["state"].update(running=True, box_fingerprint="old-fingerprint")
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "older image definition" in out and "fy box recreate" in out


def test_up_nags_when_running_box_has_a_stale_proxy_port(fake, capsys):
    # A box built before the project's port band moved has FY_PROXY_PORT baked at the old base
    # while the host now serves the new one — its egress silently connection-refuses. The reuse
    # path must warn to recreate (env can't change in a running box).
    fake["state"]["running"] = True
    fake["state"]["baked_proxy_port"] = "8088"  # host now serves the 41000 band (fixture default)
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "8088" in out and "recreate" in out


def test_up_no_nag_when_running_box_port_matches(fake, capsys):
    fake["state"]["running"] = True
    fake["state"]["baked_proxy_port"] = "41000"  # matches the allocated band base
    assert box.main("up") == 0
    assert "connection-refuse" not in capsys.readouterr().out  # the port nag, not the others


def test_up_nags_when_a_running_boxs_proxy_port_moved_with_its_offset(
    fake, monkeypatch, tmp_path, capsys
):
    # The band stayed put, but this worktree's offset moved (it had shared one with a sibling, and
    # the host's record gave it another): the box's proxy URL still names the old port.
    _routed(fake, monkeypatch, tmp_path)  # this worktree's proxy now serves h:41001
    fake["state"].update(
        running=True, baked_proxy_port="41000", baked_env={"HTTPS_PROXY": "http://h:41048"}
    )
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "41048" in out and ":41001" in out and "recreate" in out


def test_up_no_offset_nag_when_the_running_boxs_proxy_port_matches(
    fake, monkeypatch, tmp_path, capsys
):
    _routed(fake, monkeypatch, tmp_path)
    fake["state"].update(
        running=True, baked_proxy_port="41000", baked_env={"HTTPS_PROXY": "http://h:41001"}
    )
    assert box.main("up") == 0
    assert "built for proxy port" not in capsys.readouterr().out


def test_up_bakes_every_worktrees_offset_into_the_box(fake, monkeypatch, register_worktree):
    # The box can't read the host's record of offsets, and it runs `fy` for its siblings too (every
    # checkout is mounted): it gets them all, as the host has them at create. The real pair from
    # Tangible, whose names both hash to 48, gets two.
    monkeypatch.setattr(box.stack, "_hashed_offset", lambda name: 48)
    main = fake["main"]
    for name in ("sec-platform-fixes", "sec-supabase-url"):
        register_worktree(main, name, main.parent / "repo-worktrees" / name)
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    [baked] = [t.partition("=")[2] for t in run if t.startswith("FY_WORKTREE_OFFSETS=")]
    assert (
        json.loads(baked) == stack.worktree_offsets() and len(set(json.loads(baked).values())) == 2
    )


def test_up_bakes_the_projects_identity_into_the_box(fake):
    # As your computer names the project (main's adopted copy): the box names its stacks by it,
    # never by a working tree that may hold an edit nobody adopted.
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    [baked] = [t.partition("=")[2] for t in run if t.startswith("FY_MAIN_IDENTITY=")]
    assert json.loads(baked) == {"project": {"name": "repo"}}  # the fixture's main: `repo`, unnamed


def test_a_box_named_before_a_rename_is_drift(fake, monkeypatch, capsys):
    # Main's adopted `[project].name` changed after the box was made: it names its stacks the old
    # way, so it is asked to be recreated — not quietly left on the old name.
    _create_then_run(fake)
    monkeypatch.setattr(config, "worktree_identity", lambda main: {"project": {"name": "renamed"}})
    capsys.readouterr()
    assert box.main("up") == 0
    line = _drift_line(capsys.readouterr().out)
    assert "FY_MAIN_IDENTITY" in line and "fy box recreate" in line


def test_up_bakes_every_worktrees_pooled_ports_into_the_box(fake, monkeypatch, register_worktree):
    # In-box `fy up` for a sibling must publish on the port the host gave it, not guess its band.
    monkeypatch.setattr(box.config, "port_pools", lambda: {"APP_PORT": range(3001, 3006)})
    monkeypatch.setattr(box.stack, "worktree_ports", lambda: {"feat": {"APP_PORT": 3001}})
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    [baked] = [t.partition("=")[2] for t in run if t.startswith("FY_WORKTREE_PORTS=")]
    assert json.loads(baked) == {"feat": {"APP_PORT": 3001}}


def test_up_nags_when_a_worktree_the_box_knows_moved_to_a_pooled_port(fake, monkeypatch, capsys):
    # `fy worktree add old` again moved old onto the pool; main's box still has its offset port,
    # and in-box `WORKTREE=old fy up` would publish that one.
    monkeypatch.setattr(box.config, "port_pools", lambda: {"APP_PORT": range(3001, 3006)})
    monkeypatch.setattr(box.config, "port_bases", lambda: {"APP_PORT": 3000})
    monkeypatch.setattr(box.stack, "worktree_offsets", lambda: {"old": 50, "feat": 51})
    monkeypatch.setattr(
        box.stack, "worktree_ports", lambda: {"old": {"APP_PORT": 3001}, "feat": {"APP_PORT": 3002}}
    )
    fake["state"].update(
        running=True,
        baked_env={"FY_WORKTREE_PORTS": json.dumps({"old": {}, "feat": {"APP_PORT": 3002}})},
    )
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "old (APP_PORT 3050 → 3001)" in out and "fy box recreate" in out
    assert "feat (" not in out


def test_up_is_quiet_when_the_pooled_ports_the_box_knows_still_hold(fake, monkeypatch, capsys):
    monkeypatch.setattr(box.config, "port_pools", lambda: {"APP_PORT": range(3001, 3006)})
    monkeypatch.setattr(box.config, "port_bases", lambda: {"APP_PORT": 3000})
    monkeypatch.setattr(box.stack, "worktree_offsets", lambda: {"old": 50})
    monkeypatch.setattr(
        box.stack, "worktree_ports", lambda: {"old": {"APP_PORT": 3050}, "new": {"APP_PORT": 3001}}
    )
    fake["state"].update(running=True, baked_env={"FY_WORKTREE_PORTS": json.dumps({"old": {}})})
    assert box.main("up") == 0
    assert (
        "→" not in capsys.readouterr().out
    )  # old still on its offset port; new: the box refuses it


def test_up_is_quiet_where_the_branch_moved_a_pooled_keys_base(fake, monkeypatch, capsys):
    # `now` is what this checkout publishes on (its own base + offset), so `was` must be too: main's
    # base would name a band port as moved when nothing moved (PR #244's review).
    monkeypatch.setattr(box.config, "port_pools", lambda: {"APP_PORT": range(3001, 3006)})
    monkeypatch.setattr(box.config, "port_bases", lambda: {"APP_PORT": 3100})
    monkeypatch.setattr(box.config, "project_port_bases", lambda: {"APP_PORT": 3000})
    monkeypatch.setattr(box.stack, "worktree_offsets", lambda: {"old": 50})
    monkeypatch.setattr(box.stack, "worktree_ports", lambda: {"old": {"APP_PORT": 3150}})
    fake["state"].update(running=True, baked_env={"FY_WORKTREE_PORTS": json.dumps({"old": {}})})
    assert box.main("up") == 0
    assert "→" not in capsys.readouterr().out


def test_up_bakes_the_worktrees_it_knows_even_without_a_pool(fake, monkeypatch):
    # Present but empty is how the box tells "made before a pool" (refuse a worktree added since)
    # from "made by a foldyard without pools" (nothing baked: every worktree on its offset).
    monkeypatch.setattr(box.stack, "worktree_ports", lambda: {"feat": {}})
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    [baked] = [t.partition("=")[2] for t in run if t.startswith("FY_WORKTREE_PORTS=")]
    assert json.loads(baked) == {"feat": {}}


# The [claude]/[codex] drift rows above fire on the same "recreate" advice, so the foldyard
# rows below bake their keys to keep those quiet and leave only the row under test speaking.
_QUIET = {"CLAUDE_CONFIG_DIR": "/home/vscode/.claude", "CODEX_HOME": "/home/vscode/.codex"}


def test_up_nags_when_running_box_has_a_different_foldyard(fake, capsys, monkeypatch):
    # The box's foldyard is installed by the bootstrap, which runs ONLY on a freshly created
    # box — so after a host upgrade the two sides sit on different versions until a recreate,
    # and every `fy box up` in between prints "already up" while changing nothing. Without this
    # row the mismatch is silent: it surfaces only as an in-box version-window refusal, whose
    # own advice is the recreate this row is asking for.
    fake["state"]["running"] = True
    fake["state"]["baked_env"] = dict(_QUIET)
    fake["state"]["box_foldyard"] = "0.2.1"
    monkeypatch.setattr(foldyard, "__version__", "0.3.0", raising=False)
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "0.2.1" in out and "0.3.0" in out
    assert "fy box recreate" in out


def test_up_asks_the_box_which_foldyard_it_runs(fake, monkeypatch):
    # The truth is what the box's PATH resolves, asked over the same login-shell route as
    # `fy box exec` — NOT a create-time stamp: the bootstrap skips its install step when a
    # foldyard is already present (image-baked, or a tool dir retained across recreates), so a
    # stamp of the host's version would silence this row in exactly the retained case.
    fake["state"]["running"] = True
    fake["state"]["baked_env"] = dict(_QUIET)
    monkeypatch.setattr(foldyard, "__version__", "0.3.0", raising=False)
    assert box.main("up") == 0
    probe = _find(fake["calls"], has=["exec", "foldyard --version"])
    assert probe and probe[0][-3:-1] == ["bash", "-lc"]
    create = _find(fake["calls"], has=["run", "-d"])
    assert not create and not any("FY_VERSION" in tok for c in fake["calls"] for tok in c)


def test_up_nags_when_running_box_has_no_working_foldyard(fake, capsys, monkeypatch):
    # Nothing answers `--version` — no install, a broken one, or one too old to know the
    # flag: the long-lived box whose foldyard is furthest behind. Drift, same as an absent
    # CLAUDE_CONFIG_DIR/CODEX_HOME above; the recreate reinstalls it.
    fake["state"]["running"] = True
    fake["state"]["baked_env"] = dict(_QUIET)
    fake["state"]["box_foldyard"] = ""
    monkeypatch.setattr(foldyard, "__version__", "0.3.0", raising=False)
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "no working foldyard" in out and "fy box recreate" in out


def test_up_no_nag_when_running_box_foldyard_matches(fake, capsys, monkeypatch):
    fake["state"]["running"] = True
    fake["state"]["baked_env"] = dict(_QUIET)
    fake["state"]["box_foldyard"] = "0.3.0"
    monkeypatch.setattr(foldyard, "__version__", "0.3.0", raising=False)
    assert box.main("up") == 0
    assert "fy box recreate" not in capsys.readouterr().out


def test_bootstrap_reinstalls_a_retained_foldyard_that_is_not_the_hosts(monkeypatch):
    # The step's skip guard is "present AND the host's version", not "present": a foldyard
    # baked into the image or kept on a retained uv tool dir would otherwise survive the very
    # recreate the stale-foldyard row prescribes. A guard `command -v` would pass is the bug.
    monkeypatch.setattr(foldyard, "__version__", "0.3.0", raising=False)
    monkeypatch.setattr(
        box, "_foldyard_install_subst", lambda c, h: {"fy_wheel": "", "fy_version": ""}
    )
    monkeypatch.setattr(box.config, "box_tools", lambda: [])
    monkeypatch.setattr(box.config, "box_bootstrap", lambda: "")
    monkeypatch.setattr(box, "registry", lambda: _StubRegistry([]))
    script = box._bootstrap_script("/repo", "dev-stack", {})
    step = next(line for line in script.splitlines() if "'foldyard CLI'" in line)
    assert "foldyard --version" in step and "0.3.0" in step
    assert "command -v foldyard" not in step


def test_up_ensures_host_supervisor(fake):
    # The box always routes through the host supervisor's proxy, so box up must (idempotently) make
    # sure it's running — both on a fresh create and on an already-up box (the early-return case).
    assert box.main("up") == 0
    assert fake["hosted"] == [True]
    fake["hosted"].clear()
    fake["state"]["running"] = True
    assert box.main("up") == 0
    assert fake["hosted"] == [True]  # still ensured even when the box is already up


def test_up_refuses_before_building_when_the_supervisor_is_not_ready(fake):
    # The supervisor's jobs (the proxy every build and the box route through) must be running
    # before anything uses them; a blocked one has already printed its reason (await_ready).
    fake["readiness"]["ok"] = False
    assert box.main("up") == 1
    assert fake["readiness"]["asked"] == 1
    assert _find(fake["calls"], has=["build"]) == [] and _find(fake["calls"], has=["run"]) == []


def test_up_waits_after_the_capture_prompts(fake, monkeypatch):
    # A daemon may be blocked on exactly the secret `box up` is about to prompt for — the wait
    # must not refuse the launch that would have fixed it.
    order: list[str] = []
    monkeypatch.setattr(box, "_capture_secrets", lambda: order.append("secrets"))
    monkeypatch.setattr(box, "_capture_keyless", lambda: order.append("keyless"))
    monkeypatch.setattr(supervisor, "await_ready", lambda: order.append("ready") or True)
    assert box.main("up") == 0
    assert order == ["secrets", "keyless", "ready"]


def test_box_build_starts_and_waits_for_the_supervisor(fake):
    # A walled build reaches its egress through the supervisor's proxy — `fy box build` alone
    # (no `fy up` before it) never started one.
    assert box.main("build") == 0
    assert fake["hosted"] == [True] and fake["readiness"]["asked"] == 1
    fake["readiness"]["ok"] = False
    fake["calls"].clear()
    assert box.main("build") == 1
    assert _find(fake["calls"], has=["build"]) == []


def test_up_proxy_ca_missing_blocks(fake, monkeypatch, tmp_path):
    fake["ctx"].env["FY_PROXY"] = "h:8088"  # proxy routing on
    monkeypatch.setenv("MITMPROXY_CA", str(tmp_path / "nope.pem"))
    assert box.main("up") == 1  # CA hard-fail surfaces as a clean non-zero
    assert not _find(fake["calls"], has=["run", "-d", "sleep"])


def test_up_stages_and_mounts_ambient_ca(fake, monkeypatch, tmp_path):
    # CA exists but NO routing (no FY_PROXY): up() stages it under the checkout and box_args mounts
    # the staged (VM-visible) copy + additively trusts it — no HTTPS_PROXY (ambient, not routed).
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    src = tmp_path / "mitm" / "mitmproxy-ca-cert.pem"
    src.parent.mkdir()
    src.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(src))
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    staged = fake["main"] / "dev-stack/.devbox-ca/mitmproxy-ca-cert.pem"
    assert staged.read_text() == "CERT"  # staged onto a repo-mounted (VM-visible) path
    assert f"{staged}:/etc/dev-proxy-ca.pem:ro" in run
    assert "NODE_EXTRA_CA_CERTS=/etc/dev-proxy-ca.pem" in run
    assert not any("HTTPS_PROXY" in tok for tok in run)  # ambient trust, no routing


def test_up_stages_ambient_ca_even_with_proxy_off(fake, monkeypatch, tmp_path):
    # Regression: the box_args CA mount is AMBIENT (mounts whenever the CA exists), so staging must
    # be ambient too — even with NO [proxy] table and no injector. A host that happens to carry a
    # ~/.mitmproxy CA must still get the STAGED (VM-visible) path mounted, never the raw host path
    # (the machine mounts only the repo, so a ~/.mitmproxy mount source dies `statfs …: no such
    # file or directory` inside the VM — the homelab `fy box up` failure).
    monkeypatch.setattr(config, "proxy_enabled", lambda: False)
    src = tmp_path / "mitm" / "mitmproxy-ca-cert.pem"
    src.parent.mkdir()
    src.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(src))
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    staged = fake["main"] / "dev-stack/.devbox-ca/mitmproxy-ca-cert.pem"
    assert f"{staged}:/etc/dev-proxy-ca.pem:ro" in run  # VM-visible staged copy, not src
    assert not any(str(src) in tok for tok in run)  # the raw ~/.mitmproxy path never leaks in


# ── foldyard self-install resolution (Item 1: `fy` in any box, never assuming editable) ──


# These exercise the REAL box._foldyard_install_subst, so they deliberately do NOT use the `fake`
# fixture (which stubs that very function for the golden sequences).
def test_install_subst_prefers_vendored_repo(tmp_path, monkeypatch):
    # Repo vendors foldyard → empty subst (bootstrap installs editable from the mount: live
    # dogfood). stage_foldyard_for_box must NOT run (no wheel build for the vendored case).
    (tmp_path / "foldyard").mkdir()
    (tmp_path / "foldyard" / "pyproject.toml").write_text("[project]\n")
    monkeypatch.setattr(
        box, "stage_foldyard_for_box", lambda *a: pytest.fail("should not stage when vendored")
    )
    assert box._foldyard_install_subst(str(tmp_path), "dev-stack") == {
        "fy_wheel": "",
        "fy_version": "",
    }


def test_install_subst_stages_wheel_from_editable_host(tmp_path, monkeypatch):
    # Repo does NOT vendor foldyard, host is an editable dev install → build + stage a wheel
    # (the homelab case: a Mac dev checkout driving a repo without foldyard).
    from foldyard.plugins import proxy

    monkeypatch.setattr(proxy, "_foldyard_src", lambda: tmp_path / "src")
    monkeypatch.setattr(box, "stage_foldyard_for_box", lambda c, h, src: tmp_path / "fy.whl")
    out = box._foldyard_install_subst(str(tmp_path), "dev-stack")
    assert out == {"fy_wheel": str(tmp_path / "fy.whl"), "fy_version": ""}


def test_install_subst_pins_version_for_published_host(tmp_path, monkeypatch):
    # Repo doesn't vendor foldyard, host is a PUBLISHED (non-editable) install → pin the box to
    # the host version (no source to build from).
    from foldyard.plugins import proxy

    monkeypatch.setattr(proxy, "_foldyard_src", lambda: None)
    monkeypatch.setattr(box.metadata, "version", lambda name: "9.9.9")
    out = box._foldyard_install_subst(str(tmp_path), "dev-stack")
    assert out == {"fy_wheel": "", "fy_version": "9.9.9"}


def test_up_threads_staged_wheel_into_install(fake, monkeypatch):
    # End-to-end: a resolved wheel path lands in the box's bootstrap as `uv tool install --force`.
    wheel = str(fake["main"] / "dev-stack" / ".devbox-foldyard" / "foldyard-1.0-py3.whl")
    monkeypatch.setattr(
        box, "_foldyard_install_subst", lambda c, h: {"fy_wheel": wheel, "fy_version": ""}
    )
    assert box.main("up") == 0
    install = _find(fake["calls"], has=["exec", "bash", "-lc"])[0]
    script = install[-1]
    # shlex-quoted (no special chars → bare), and stripped of the host-only dependencies
    assert f'uv tool install --force --overrides "$_fy_ov" {wheel}' in script
    assert "run_step" in script  # delivered as a monitored step


def test_foldyard_run_forces_every_install_branch():
    # `_foldyard_check` fails the guard on a RETAINED stale foldyard, so every branch must
    # `--force` — a bare install of a spec matching the retained receipt is a no-op.
    script = box._foldyard_run("/w/acme", {"fy_wheel": "", "fy_version": "9.9.9"})
    assert 'uv tool install --force --overrides "$_fy_ov" "foldyard==9.9.9"' in script
    assert 'uv tool install --force --overrides "$_fy_ov" --editable /w/acme/foldyard' in script
    assert "uv tool install " not in script.replace("uv tool install --force", "")


def test_every_box_install_branch_strips_the_host_only_deps():
    # mitmproxy + PyJWT are CORE (a plain `uv tool install foldyard` is the complete host install);
    # the box routes through the proxy and never mints, so its install removes them. A branch
    # without the override would pull cryptography + mitmproxy's wheels through the proxy just to
    # put `fy` on PATH — no failure, only a slower, heavier bootstrap nobody would notice.
    script = box._foldyard_run("/w/acme", {"fy_wheel": "/w/fy.whl", "fy_version": "9.9.9"})
    installs = script.count("uv tool install")
    assert installs == 3
    assert script.count('--overrides "$_fy_ov"') == installs


def test_host_only_deps_are_core_dependencies():
    # The override removes packages BY NAME: rename or drop one in pyproject and it silently stops
    # removing anything (or, the other way, a new host-only dependency lands in every box). And the
    # `host` extra stays declared — empty — so `uv tool install "foldyard[host]"`, the line every
    # older doc and receipt carries, still installs without uv warning about an unknown extra.
    import re
    import tomllib

    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    core = {re.split(r"[\[<>=~!; ]", req, maxsplit=1)[0].lower() for req in project["dependencies"]}
    assert set(box.HOST_ONLY_DEPS) <= core
    assert project["optional-dependencies"]["host"] == []


@pytest.mark.spawns("bash")  # runs the REAL command under bash, `uv`/`mktemp`/`rm` as functions
@pytest.mark.parametrize("uv_rc", [0, 7])
def test_box_install_overrides_file_and_status(tmp_path, uv_rc):
    # What uv is handed (every host-only dep under a marker that never holds — the removal idiom),
    # that the install's status is the step's (run_step reports ✓/✗ off it), and that the temp file
    # is gone either way. Builtins only: the suite's PATH carries no mktemp/rm, so they're stubbed.
    import subprocess

    ov = tmp_path / "ov"
    stubs = f"""
mktemp() {{ printf '%s' {shlex.quote(str(ov))}; }}
rm() {{ printf 'rm %s\n' "$*"; }}
uv() {{ printf 'uv %s\n' "$*"; while IFS= read -r l; do printf 'ov %s\n' "$l"; done < "$5"; return {uv_rc}; }}
"""
    run = box._foldyard_run("/w/acme", {"fy_wheel": "", "fy_version": "9.9.9"})
    out = subprocess.run(
        ["bash", "-c", f'{stubs}\neval {shlex.quote(run)}\nprintf "rc=%s\\n" "$?"'],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert out.returncode == 0, out.stderr
    lines = out.stdout.splitlines()
    assert lines[0] == f"uv tool install --force --overrides {ov} foldyard==9.9.9"
    assert [ln for ln in lines if ln.startswith("ov ")] == [
        f'ov {name}; sys_platform == "never"' for name in box.HOST_ONLY_DEPS
    ]
    assert f"rm -f {ov}" in lines
    assert lines[-1] == ("rc=0" if uv_rc == 0 else "rc=1")


def test_stage_foldyard_builds_wheel(tmp_path, monkeypatch):
    # uv build succeeds (mocked to drop a .whl) → returns the staged wheel; failure → None.
    src = tmp_path / "src"
    src.mkdir()
    (tmp_path / "co").mkdir()  # the checkout exists; only what's under it is staged
    dest = tmp_path / "co" / "dev-stack" / ".devbox-foldyard"

    def fake_build(cmd, **kw):
        out = cmd[cmd.index("--out-dir") + 1]
        (Path(out) / "foldyard-1.0-py3-none-any.whl").write_text("WHEEL")
        return _Proc(0)

    monkeypatch.setattr(box.subprocess, "run", fake_build)
    wheel = box.stage_foldyard_for_box(str(tmp_path / "co"), "dev-stack", src)
    assert wheel and wheel.name == "foldyard-1.0-py3-none-any.whl" and wheel.parent == dest

    monkeypatch.setattr(box.subprocess, "run", lambda cmd, **kw: _Proc(1, ""))
    assert box.stage_foldyard_for_box(str(tmp_path / "co"), "dev-stack", src) is None


def test_stage_failure_prints_the_cause_and_names_any_proxy_env(tmp_path, monkeypatch, capsys):
    """The regression: uv's error pyramid was cut at 200 chars, which is exactly where the
    `╰─▶` root-cause line lives — and the one real failure seen so far (a shell exporting
    HTTPS_PROXY at foldyard's own egress proxy, which refuses pypi.org under default_deny)
    was undiagnosable without it."""
    src = tmp_path / "src"
    src.mkdir()
    err = (
        "Building wheel...\n"
        "  × Failed to build `/x/foldyard`\n"
        "  ├─▶ Failed to resolve requirements from `build-system.requires`\n"
        "  ├─▶ No solution found when resolving: `hatchling`\n"
        "  ╰─▶ tunnel error: unsuccessful"
    )
    monkeypatch.setattr(box.subprocess, "run", lambda cmd, **kw: _Proc(1, "", err))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:41000")
    assert box.stage_foldyard_for_box(str(tmp_path / "co"), "dev-stack", src) is None
    out = capsys.readouterr().err
    assert "tunnel error: unsuccessful" in out  # the root-cause tail line survives
    assert "HTTPS_PROXY" in out  # the likely culprit is named


def test_install_subst_flags_a_failed_stage(tmp_path, monkeypatch):
    """Editable host + failed wheel build must not read as "no source anywhere": the box-side
    chain fails closed either way, but its message has to point at the actual failure (the
    host-side build), not claim there was nothing to install from."""
    from foldyard.plugins import proxy

    monkeypatch.setattr(proxy, "_foldyard_src", lambda: tmp_path / "src")
    monkeypatch.setattr(box, "stage_foldyard_for_box", lambda c, h, src: None)
    out = box._foldyard_install_subst(str(tmp_path), "dev-stack")
    assert out["fy_wheel"] == "" and out["fy_version"] == ""
    assert out["fy_stage_failed"] == "1"


def test_bootstrap_fail_closed_message_names_the_failed_wheel_build(monkeypatch):
    monkeypatch.setattr(
        box,
        "_foldyard_install_subst",
        lambda c, h: {"fy_wheel": "", "fy_version": "", "fy_stage_failed": "1"},
    )
    monkeypatch.setattr(box.config, "box_tools", lambda: [])
    monkeypatch.setattr(box.config, "box_bootstrap", lambda: "")
    monkeypatch.setattr(box, "registry", lambda: _StubRegistry([]))
    script = box._bootstrap_script("/repo", "dev-stack", {})
    assert "wheel build FAILED" in script


# ── monitored, pluggable bootstrap (Item 3a/3b) ──────────────────────────────────────────


def test_bootstrap_includes_core_and_consumer_tools(monkeypatch):
    # Core step (foldyard) + consumer [[box.tools]] all become monitored run_step calls; a tool's
    # explicit check is honoured, else it defaults to `command -v <name>`. (Claude is NOT core —
    # it's the gated [claude] plugin, contributed via registry().box_bootstrap.)
    monkeypatch.setattr(
        box, "_foldyard_install_subst", lambda c, h: {"fy_wheel": "", "fy_version": ""}
    )
    monkeypatch.setattr(
        box.config, "box_tools", lambda: [{"name": "pulumi", "install": "curl x | sh"}]
    )
    monkeypatch.setattr(box.config, "box_bootstrap", lambda: "")
    monkeypatch.setattr(box, "registry", lambda: _StubRegistry([]))
    script = box._bootstrap_script("/repo", "dev-stack", {})
    assert "run_step" in script and "_FY_BOOTSTRAP_FAILS" in script  # monitored
    assert "foldyard --version" in script  # core step (guard: present AND the host's version)
    assert "pulumi" in script and "command -v pulumi" in script  # consumer tool + default check
    assert "curl x | sh" in script


def test_bootstrap_includes_plugin_steps_and_custom_shell(monkeypatch):
    monkeypatch.setattr(
        box, "_foldyard_install_subst", lambda c, h: {"fy_wheel": "", "fy_version": ""}
    )
    monkeypatch.setattr(box.config, "box_tools", lambda: [])
    monkeypatch.setattr(box.config, "box_bootstrap", lambda: "echo hi from consumer")
    plugin_step = {
        "label": "zed sshd",
        "check": "command -v sshd",
        "run": "dnf install -y openssh-server",
    }
    monkeypatch.setattr(box, "registry", lambda: _StubRegistry([plugin_step]))
    script = box._bootstrap_script("/repo", "dev-stack", {})
    assert "zed sshd" in script and "dnf install -y openssh-server" in script  # plugin step
    assert (
        "custom bootstrap" in script and "echo hi from consumer" in script
    )  # free-form escape hatch


def test_bootstrap_installs_git_index_shim_by_default(monkeypatch):
    # The index-split shim ships as a monitored step (default on): the packaged shim script is
    # heredoc'd to /usr/local/bin/git. `[box] git_index_split = false` drops the step entirely.
    monkeypatch.setattr(
        box, "_foldyard_install_subst", lambda c, h: {"fy_wheel": "", "fy_version": ""}
    )
    monkeypatch.setattr(box.config, "box_tools", lambda: [])
    monkeypatch.setattr(box.config, "box_bootstrap", lambda: "")
    monkeypatch.setattr(box, "registry", lambda: _StubRegistry([]))
    script = box._bootstrap_script("/repo", "dev-stack", {})
    assert "git index shim" in script and "/usr/local/bin/git" in script
    assert "index-box" in script  # the packaged shim body made it into the heredoc
    monkeypatch.setattr(box.config, "box_git_index_split", lambda: False)
    script = box._bootstrap_script("/repo", "dev-stack", {})
    assert "index-box" not in script and "git index shim" not in script


# ── your computer's git identity: the box's global layer, filled only where it's empty ──────


def _identity_bootstrap(monkeypatch, identity: dict[str, str]) -> str:
    monkeypatch.setattr(
        box, "_foldyard_install_subst", lambda c, h: {"fy_wheel": "", "fy_version": ""}
    )
    monkeypatch.setattr(box.config, "box_tools", lambda: [])
    monkeypatch.setattr(box.config, "box_bootstrap", lambda: "")
    monkeypatch.setattr(box, "registry", lambda: _StubRegistry([]))
    monkeypatch.setattr(box.hostgit, "identity", lambda: identity)
    monkeypatch.setattr(box.hostgit, "conditional_includes", lambda: False)
    return box._bootstrap_script("/repo", "dev-stack", {})


def test_bootstrap_gives_the_box_your_git_identity(monkeypatch):
    script = _identity_bootstrap(
        monkeypatch, {"user.name": "Dáire O'Brien", "user.email": "d@example.test"}
    )
    step = box._git_identity_step()
    assert step is not None
    assert box._step_line(*step) in script
    label, check, run = step
    assert "git identity" in label
    # Each key only where the box's GLOBAL layer lacks it: the env and a repo's own config still
    # win, as they do on your computer, and an image that bakes an identity keeps it.
    assert "git config --global --includes --get user.name" in check
    assert "git config --global --includes --get user.email" in check
    assert "git config --global user.name " + shlex.quote("Dáire O'Brien") in run


def test_bootstrap_has_no_identity_step_without_one(monkeypatch):
    script = _identity_bootstrap(monkeypatch, {})
    assert box._git_identity_step() is None
    assert "git identity" not in script


def test_identity_step_warns_only_when_your_config_has_includeif_rules(monkeypatch):
    # fy doesn't follow `includeIf` (it would mean running git against the box-writable
    # checkout), so someone with a per-directory work identity gets their default one: say so.
    monkeypatch.setattr(box.hostgit, "identity", lambda: {"user.name": "Ada"})
    monkeypatch.setattr(box.hostgit, "conditional_includes", lambda: False)
    step = box._git_identity_step()
    assert step is not None and "includeIf" not in step[2]
    monkeypatch.setattr(box.hostgit, "conditional_includes", lambda: True)
    step = box._git_identity_step()
    assert step is not None and "includeIf" in step[2]


def test_identity_step_still_warns_when_every_identity_is_behind_an_includeif(monkeypatch):
    # Nothing to fill, so commits fail as before, but the warning says why and what to do.
    monkeypatch.setattr(box.hostgit, "identity", lambda: {})
    monkeypatch.setattr(box.hostgit, "conditional_includes", lambda: True)
    step = box._git_identity_step()
    assert step is not None and "includeIf" in step[2]
    monkeypatch.setattr(box.hostgit, "conditional_includes", lambda: False)
    assert box._git_identity_step() is None


@pytest.mark.spawns("bash")  # the real step under bash and git: the warning, and when it holds off
def test_identity_warning_holds_off_when_the_repo_sets_its_own_email(tmp_path, monkeypatch):
    monkeypatch.setattr(box.hostgit, "identity", lambda: {"user.name": "Ada"})
    monkeypatch.setattr(box.hostgit, "conditional_includes", lambda: True)
    step = box._git_identity_step()
    assert step is not None
    _, _, run = step
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")}

    def bash(script: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", script], env=env, cwd=repo, capture_output=True, text=True
        )

    out = bash(run)
    assert out.returncode == 0, out.stderr
    assert "includeIf" in out.stdout and "git config user.email" in out.stdout
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "w@x"], check=True)
    assert "includeIf" not in bash(run).stdout


def test_identity_step_runs_before_the_install_steps(monkeypatch):
    # A consumer's own bootstrap (or a tool's install) that sets an identity runs after it, so it
    # sees the global layer already filled and its own `git config --global` still wins.
    script = _identity_bootstrap(monkeypatch, {"user.name": "Ada"})
    assert script.index("run_step 'git identity") < script.index("run_step 'foldyard CLI'")


@pytest.mark.spawns("bash")  # runs the REAL step under bash, against a real git and a tmp HOME
def test_identity_step_fills_only_what_the_box_lacks(tmp_path, monkeypatch):
    monkeypatch.setattr(
        box.hostgit, "identity", lambda: {"user.name": "Ada", "user.email": "ada@host.test"}
    )
    step = box._git_identity_step()
    assert step is not None
    _, check, run = step
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = Baked Into The Image\n")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(gitconfig)}

    def bash(script: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)

    assert bash(check).returncode != 0  # the email is missing, so the step runs
    out = bash(run)
    assert out.returncode == 0, out.stderr

    def get(key: str) -> str:
        return bash(f"git config --global --get {key}").stdout.strip()

    assert get("user.name") == "Baked Into The Image"
    assert get("user.email") == "ada@host.test"
    assert bash(check).returncode == 0  # a second bootstrap reports it present


@pytest.mark.spawns("bash")
def test_identity_step_keeps_an_identity_the_image_includes(tmp_path, monkeypatch):
    # An image may keep its identity in a file its global config includes: `--get` without
    # `--includes` doesn't see it, and the box would then write yours over it.
    monkeypatch.setattr(box.hostgit, "identity", lambda: {"user.name": "Ada"})
    step = box._git_identity_step()
    assert step is not None
    _, check, run = step
    (tmp_path / "identity").write_text("[user]\n\tname = Baked Into The Image\n")
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(f"[include]\n\tpath = {tmp_path / 'identity'}\n")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(gitconfig)}

    def bash(script: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)

    assert bash(check).returncode == 0  # present: the step is skipped…
    assert bash(run).returncode == 0  # …and run anyway, it writes nothing
    got = bash("git config --global --includes --get user.name").stdout.strip()
    assert got == "Baked Into The Image"


class _StubRegistry:
    def __init__(self, steps):
        self._steps = steps

    def box_bootstrap(self, env):
        return self._steps


# ── a new box reports its setup: the in-box `fy doctor`, once, last ─────────────────────────


def test_bootstrap_ends_with_the_in_box_doctor(monkeypatch):
    # Nobody runs doctor in a box without a reason to suspect something, and what the git shim
    # rows guard against (an image putting another git first on PATH) only changes when a box is
    # created — so a new box reports once, AFTER the steps and their failure summary (the rows
    # judge what the steps left behind), as the very last thing (its status is the script's).
    monkeypatch.setattr(
        box, "_foldyard_install_subst", lambda c, h: {"fy_wheel": "", "fy_version": ""}
    )
    monkeypatch.setattr(box.config, "box_tools", lambda: [])
    monkeypatch.setattr(box.config, "box_bootstrap", lambda: "echo custom")
    monkeypatch.setattr(box, "registry", lambda: _StubRegistry([]))
    script = box._bootstrap_script("/repo", "dev-stack", {})
    assert script.endswith(box._doctor_report("/repo"))
    assert script.rstrip().splitlines()[-1] == "fy_doctor_report || true"
    assert script.index("bootstrap: step(s) failed") < script.index("fy_doctor_report()")
    assert script.index("custom bootstrap") < script.index("fy_doctor_report()")
    res = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
    assert res.returncode == 0, res.stderr


def _run_doctor_report(
    tmp_path: Path,
    foldyard_body: str | None,
    timeout_body: str | None = None,
    before: str = "",
    after: str = "",
) -> tuple[subprocess.CompletedProcess, Path]:
    """Run the REAL `_doctor_report` snippet under bash with a PATH holding only fakes: a
    `foldyard` (and optionally a `timeout`) written as ``/bin/sh`` scripts over builtins, so
    nothing real is reached. The shell starts in `/`, as a bootstrap step that `cd`s away would
    leave it, and is offered a line on stdin that a prompt would swallow."""
    bindir, checkout = tmp_path / "bin", tmp_path / "checkout"
    bindir.mkdir()
    checkout.mkdir()
    for name, body in (("foldyard", foldyard_body), ("timeout", timeout_body)):
        if body is not None:
            (bindir / name).write_text("#!/bin/sh\n" + body)
            (bindir / name).chmod(0o755)
    script = "\n".join([before, "cd /", box._doctor_report(str(checkout)), after])
    bash = shutil.which("bash")  # resolved here: the child's PATH holds only the fakes
    assert bash
    out = subprocess.run(
        [bash, "-c", script],
        input="y\n",
        capture_output=True,
        text=True,
        env={"HOME": str(tmp_path), "PATH": str(bindir)},
    )
    return out, checkout


# A doctor with a fail row: prints where it ran, how, and whatever it could read from stdin.
_FAILING_DOCTOR = (
    'echo "args=$*"\n'
    'echo "pwd=$(pwd)"\n'
    'echo "unbuffered=$PYTHONUNBUFFERED"\n'
    'read -r line && echo "stdin=$line"\n'
    "echo '  ✗ git shim  /usr/bin/git is not foldyard'\"'\"'s shim'\n"
    "exit 1\n"
)


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash (fakes on PATH, builtins only)
def test_doctor_report_is_report_only(tmp_path):
    # Doctor exits 1 on any fail row. Report-only means that never becomes the bootstrap's
    # outcome — not even under a `set -e` a consumer's `[box].bootstrap` left switched on — and
    # the lines after it still run.
    out, checkout = _run_doctor_report(
        tmp_path, _FAILING_DOCTOR, before="set -e", after="echo after-doctor"
    )
    assert out.returncode == 0, out.stderr
    lines = out.stdout.splitlines()
    assert lines[0].startswith("▶ fy doctor (in the box")  # the lead line, before its rows
    assert "args=doctor" in lines
    assert f"pwd={checkout}" in lines  # the checkout, wherever a step left the shell
    assert "unbuffered=1" in lines  # rows stream as they come, not in one block at exit
    assert not any(ln.startswith("stdin=") for ln in lines)  # never reads (or prompts on) stdin
    assert "  ✗ git shim  /usr/bin/git is not foldyard's shim" in lines
    assert lines[-1] == "after-doctor"


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash (builtins only)
def test_doctor_report_is_silent_without_the_foldyard_cli(tmp_path):
    # The "foldyard CLI" step can fail, and the summary above already names it: no lead line
    # for a doctor that can't run, no "command not found".
    out, _ = _run_doctor_report(tmp_path, None, after="echo after-doctor")
    assert out.returncode == 0
    assert out.stdout == "after-doctor\n" and out.stderr == ""


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash (fakes on PATH, builtins only)
def test_doctor_report_is_bounded_by_timeout_when_it_works(tmp_path):
    # Every engine/network call in the in-box doctor has its own timeout; the whole-run bound is
    # for whatever a future row forgets. A usable `timeout` (it passes a one-second probe) wraps
    # the run with the budget.
    recorder = '[ "$1 $2" = "1 true" ] && exit 0\necho "timeout $*"\nshift\nexec "$@"\n'
    out, checkout = _run_doctor_report(tmp_path, _FAILING_DOCTOR, timeout_body=recorder)
    assert out.returncode == 0, out.stderr
    assert f"timeout {box._DOCTOR_BUDGET_S} foldyard doctor" in out.stdout
    assert f"pwd={checkout}" in out.stdout and "unbuffered=1" in out.stdout
    assert "stopped after" not in out.stdout


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash (fakes on PATH, builtins only)
def test_doctor_report_says_when_the_bound_cut_it_short(tmp_path):
    expired = '[ "$1 $2" = "1 true" ] && exit 0\necho "  ✓ first row"\nexit 124\n'
    out, _ = _run_doctor_report(tmp_path, _FAILING_DOCTOR, timeout_body=expired)
    assert out.returncode == 0, out.stderr
    assert f"stopped after {box._DOCTOR_BUDGET_S}s" in out.stdout
    assert "`fy doctor` in the box" in out.stdout  # how to see the rest


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash (fakes on PATH, builtins only)
def test_doctor_report_runs_unbounded_when_timeout_is_unusable(tmp_path):
    # The box contract is git + uv + an engine client: `timeout` may be missing, or an old
    # busybox one that wants `-t SECS` and refuses `timeout 1 true`. Either way doctor still runs
    # (the missing case is test_doctor_report_is_report_only: no `timeout` on its PATH at all).
    refuses = 'echo "usage: timeout -t SECS PROG" >&2\nexit 1\n'
    out, checkout = _run_doctor_report(tmp_path, _FAILING_DOCTOR, timeout_body=refuses)
    assert out.returncode == 0, out.stderr
    assert "args=doctor" in out.stdout and f"pwd={checkout}" in out.stdout
    assert "usage: timeout" not in out.stderr  # the probe's refusal is not the operator's business


# ── fy claude (Item 2: the agent launcher, replacing just claude-yolo) ────────────────────


def test_claude_argv_skips_permissions_and_appends_prompt():
    argv = box._claude_argv("be grounded", {}, ["--resume"])
    assert argv[:3] == ["claude", "--verbose", "--dangerously-skip-permissions"]
    assert "--append-system-prompt" in argv and "be grounded" in argv
    assert argv[-1] == "--resume"  # caller args passed through
    # empty prompt → no --append-system-prompt flag
    assert "--append-system-prompt" not in box._claude_argv("  ", {}, [])


def test_claude_refuses_outside_box(monkeypatch, capsys):
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    assert box.claude([]) == 1
    err = capsys.readouterr().err
    assert "INSIDE the dev box" in err
    # The one who typed it is at their computer, where a Claude of their own may be next: the box's
    # sessions are archived into that Claude's history, so it says not to resume one there.
    assert "--resume" in err and "--continue" in err and "box wrote" in err


def test_claude_errors_when_not_installed(monkeypatch, capsys):
    monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setattr(box.shutil, "which", lambda name: None)
    assert box.claude([]) == 1
    assert "[claude]" in capsys.readouterr().err  # points at the enabling config


def test_claude_execs_with_env_when_ready(monkeypatch, tmp_path):
    monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))  # in a dev box: the LIVE volume
    monkeypatch.setenv("IS_SANDBOX", "1")  # set at box-create; claude() passes the env through
    monkeypatch.delenv("CLAUDE_CODE_NO_FLICKER", raising=False)
    monkeypatch.setattr(box.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(box.config, "claude_system_prompt", lambda: "oriented")
    monkeypatch.setattr(box.config, "claude_settings", lambda: {})
    captured = {}

    def fake_exec(file, argv, env):
        captured["argv"], captured["env"] = argv, env
        raise SystemExit(0)  # stand in for the process replacement

    monkeypatch.setattr(box.os, "execvpe", fake_exec)
    with pytest.raises(SystemExit):
        box.claude(["-p", "hi"])
    assert captured["argv"][0] == "claude" and "oriented" in captured["argv"]
    # claude() forwards the ambient box env untouched — IS_SANDBOX carries through and it no
    # longer injects CLAUDE_CODE_NO_FLICKER (dropped in the per-kernel-index split).
    assert captured["env"]["IS_SANDBOX"] == "1"
    assert "CLAUDE_CODE_NO_FLICKER" not in captured["env"]


def test_codex_argv_bypasses_the_sandbox_and_carries_the_prompt():
    argv = box._codex_argv("be grounded", {}, ["resume"])
    assert argv[:2] == ["codex", "--dangerously-bypass-approvals-and-sandbox"]
    # Codex's shared background server off, FIRST: anything after it can turn it back on.
    assert argv[2:4] == ["-c", "features.daemon_auto_start=false"]
    # Codex has no --append-system-prompt; `-c developer_instructions=…` is its analogue (it ADDS
    # a developer-message item, unlike base_instructions, which would replace the base prompt).
    assert argv[4] == "-c" and argv[5] == 'developer_instructions="be grounded"'
    assert argv[-1] == "resume"  # caller args passed through
    # No prompt, no config → no override but the server's.
    assert box._codex_argv("  ", {}, [])[2:] == ["-c", "features.daemon_auto_start=false"]


def test_codex_prompt_is_emitted_as_a_quoted_toml_string():
    """`-c` parses its value AS TOML and only falls back to a literal when that fails, so a raw
    prompt is silently mangled whenever it happens to parse — verified against codex-cli 0.150.1:
    `Be terse. "Ship it"` came back missing its final quote, and a prompt of `true` was a hard
    error ("invalid type: boolean"). Quoting round-trips both."""
    import tomllib

    for prompt in ('Be terse. "Ship it"', "true", "line one\nline two\\end", "[not a table]"):
        override = box._codex_argv(prompt, {}, [])[5]
        key, _, value = override.partition("=")
        assert key == "developer_instructions"
        assert tomllib.loads(f"x = {value}")["x"] == prompt  # …reaches codex intact


def test_claude_settings_ride_along_as_one_json_blob():
    """`[claude.settings]` → `--settings <json>`: the flag takes a literal JSON string and Claude
    MERGES it into the settings hierarchy, so the table overrides per key."""
    argv = box._claude_argv("", {"model": "claude-opus-4-8", "env": {"FOO": "1"}}, ["-p", "hi"])
    assert argv[argv.index("--settings") + 1] == '{"model": "claude-opus-4-8", "env": {"FOO": "1"}}'
    assert argv[-2:] == ["-p", "hi"]  # …before the caller's args, so an explicit one still wins
    assert "--settings" not in box._claude_argv("p", {}, [])  # empty table → no flag


def test_codex_config_flattens_to_dotted_overrides_with_toml_values():
    """`[codex.config]` → one `-c` per LEAF. Nested tables flatten to Codex's dotted paths (a
    `-c tui={…}` would replace the whole `tui` table in ~/.codex/config.toml), and every value is
    emitted as TOML, which `-c` parses — a bool as `true`, not JSON-by-accident."""
    argv = box._codex_argv(
        "",
        {
            "hide_agent_reasoning": False,
            "model_reasoning_summary": "auto",
            "tui": {"raw_output_mode": False},
        },
        [],
    )
    assert argv[1:] == [
        "--dangerously-bypass-approvals-and-sandbox",
        "-c",
        "features.daemon_auto_start=false",
        "-c",
        "hide_agent_reasoning=false",
        "-c",
        'model_reasoning_summary="auto"',
        "-c",
        "tui.raw_output_mode=false",
    ]


def test_codex_config_values_round_trip_through_toml():
    """Every leaf reaches codex as the value it was written as. `-c` falls back to a raw literal
    STRING when the TOML parse fails, so a wrong rendering is silent, not an error."""
    import tomllib

    table = {
        "s": 'quote " and \\ back',
        "i": 7,
        "f": 1.5,
        "b": True,
        "arr": ["a", 2, False],
        "tbl": [{"k": "v"}],  # a dict inside an ARRAY can't flatten — inline table, `=` not `:`
        "dotted key": "quoted only when not a bare key",
    }
    rendered = {}
    for override in box._codex_overrides(table):
        key, _, value = override.partition("=")
        rendered[key] = value
    assert set(rendered) == {"s", "i", "f", "b", "arr", "tbl", '"dotted key"'}
    for key, value in rendered.items():
        assert tomllib.loads(f"x = {value}")["x"] == table[key.strip('"')]


def test_codex_refuses_outside_box_and_execs_inside(monkeypatch):
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    assert box.codex([]) == 1  # refused outside the box
    monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setattr(box.shutil, "which", lambda name: "/usr/bin/codex")
    monkeypatch.setattr(box.config, "codex_system_prompt", lambda: "oriented")
    monkeypatch.setattr(box.config, "codex_config", lambda: {})
    captured = {}

    def fake_exec(file, argv, env):
        captured["argv"] = argv
        raise SystemExit(0)

    monkeypatch.setattr(box.os, "execvpe", fake_exec)
    with pytest.raises(SystemExit):
        box.codex(["resume"])
    assert captured["argv"][:2] == ["codex", "--dangerously-bypass-approvals-and-sandbox"]
    assert 'developer_instructions="oriented"' in captured["argv"]
    assert captured["argv"][-1] == "resume"  # caller args passed through


@pytest.mark.parametrize(
    ("agent", "kind"), [("claude", "oauth"), ("codex", "chatgpt"), ("copilot", "api-key")]
)
def test_an_agent_without_keyless_is_refused_in_the_box(monkeypatch, capsys, agent, kind):
    # No in-box login (ADR-0008, amended 2026-11-18): `fy claude`/`fy codex` refuse a table with
    # no `keyless` before anything starts, naming the line that fixes it.
    monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setattr(box.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(box.config, f"{agent}_keyless", lambda: "")
    monkeypatch.setattr(box.os, "execvpe", lambda *a: pytest.fail("launched"))
    assert getattr(box, agent)([]) == 1
    err = capsys.readouterr().err
    assert f"[{agent}] has no `keyless`" in err and "foldyard.local.toml" in err and kind in err


def test_box_up_refuses_an_agent_without_keyless_before_anything_starts(monkeypatch, capsys):
    from foldyard import preflight

    monkeypatch.setattr(preflight, "check_or_abort", lambda *a, **k: None)
    monkeypatch.setattr(preflight, "agent_issues", lambda: ["✗ [claude] has no `keyless`: …"])
    monkeypatch.setattr(box, "_ctx", lambda *a, **k: pytest.fail("reached the machine"))
    assert box.main("up") == 1
    assert "[claude] has no `keyless`" in capsys.readouterr().err


# ── fy copilot: --allow-all, env, and the instruction file instead of an argv prompt ────


def test_copilot_argv_allows_all_and_passes_the_caller_args_through():
    # --allow-all covers tools, file paths and URLs. The prompt is NOT here: the CLI has no
    # prompt flag, so it arrives as an instruction file (see the seed tests).
    assert box._copilot_argv([]) == ["copilot", "--allow-all"]
    assert box._copilot_argv(["--resume"]) == ["copilot", "--allow-all", "--resume"]
    assert box._copilot_argv(["-p", "hi"]) == ["copilot", "--allow-all", "-p", "hi"]


def test_copilot_refuses_outside_box(monkeypatch, capsys):
    monkeypatch.delenv("IN_DEVBOX", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    assert box.copilot([]) == 1
    assert "INSIDE the dev box" in capsys.readouterr().err


def test_copilot_errors_when_not_installed(monkeypatch, capsys):
    monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setattr(box.shutil, "which", lambda name: None)
    assert box.copilot([]) == 1
    assert "[copilot]" in capsys.readouterr().err  # points at the enabling config


def test_copilot_execs_with_env_and_seeds_the_prompt(monkeypatch, tmp_path):
    monkeypatch.setenv("IN_DEVBOX", "1")
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot-home"))  # the LIVE volume
    monkeypatch.setattr(box.shutil, "which", lambda name: "/usr/bin/copilot")
    monkeypatch.setattr(box.config, "copilot_keyless", lambda: "api-key")
    monkeypatch.setattr(box.config, "copilot_system_prompt", lambda: "be grounded")
    captured = {}

    def fake_exec(file, argv, env):
        captured["argv"], captured["env"] = argv, env
        raise SystemExit(0)

    monkeypatch.setattr(box.os, "execvpe", fake_exec)
    with pytest.raises(SystemExit):
        box.copilot(["--resume"])
    assert captured["argv"] == ["copilot", "--allow-all", "--resume"]
    # --allow-all doesn't trust the WORKING DIRECTORY (skills, plugins, MCP, hooks); this does.
    assert captured["env"]["COPILOT_ALLOW_ALL"] == "true"
    # The box runs its bootstrap's build; an update would cache into a dir recreated with the box.
    assert captured["env"]["COPILOT_AUTO_UPDATE"] == "false"
    instructions = tmp_path / "copilot-home" / "instructions" / "foldyard.instructions.md"
    assert instructions.read_text() == "be grounded\n"


def _copilot_instructions(home: Path) -> Path:
    return home / "instructions" / "foldyard.instructions.md"


def test_copilot_seed_writes_a_personal_instruction_file(monkeypatch, tmp_path):
    # The CLI has no --append-system-prompt; $COPILOT_HOME/instructions/ is a personal source it
    # loads for every session, which is the closest equivalent.
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    box._seed_copilot_instructions("be grounded")
    assert _copilot_instructions(tmp_path).read_text() == "be grounded\n"


def test_copilot_seed_keeps_an_existing_trailing_newline(monkeypatch, tmp_path):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    box._seed_copilot_instructions("line one\nline two\n")
    assert _copilot_instructions(tmp_path).read_text() == "line one\nline two\n"


def test_copilot_seed_overwrites_a_previous_prompt(monkeypatch, tmp_path):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    _copilot_instructions(tmp_path).parent.mkdir(parents=True)
    _copilot_instructions(tmp_path).write_text("stale\n")
    box._seed_copilot_instructions("fresh")
    assert _copilot_instructions(tmp_path).read_text() == "fresh\n"


def test_copilot_seed_clears_the_file_on_an_empty_prompt(monkeypatch, tmp_path):
    # Clearing system_prompt in config stops the orientation — no stale text survives.
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    _copilot_instructions(tmp_path).parent.mkdir(parents=True)
    _copilot_instructions(tmp_path).write_text("old\n")
    box._seed_copilot_instructions("   ")
    assert not _copilot_instructions(tmp_path).exists()


def test_copilot_seed_clears_nothing_without_the_file(monkeypatch, tmp_path):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))  # no instructions/ dir at all
    box._seed_copilot_instructions("")
    assert not (tmp_path / "instructions").exists()


def test_copilot_seed_does_nothing_without_a_copilot_home(monkeypatch, tmp_path):
    # The minefield is foldyard's only through COPILOT_HOME (the volume it mounts); no var, no write.
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    box._seed_copilot_instructions("be grounded")
    assert not (tmp_path / "home").exists()


def test_copilot_seed_leaves_no_temp_file_when_the_write_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))

    def refuse(src, dst):
        raise OSError("read-only volume")

    monkeypatch.setattr(box.os, "replace", refuse)
    box._seed_copilot_instructions("be grounded")
    assert list((tmp_path / "instructions").iterdir()) == []
    assert not _copilot_instructions(tmp_path).exists()


# ── the launch gate: a keyless agent whose credential mode is off ─────────────────────


@pytest.fixture
def gate(monkeypatch, tmp_path):
    """An in-box launch of a keyless agent: the mirror present, exec captured, the mode + stdin
    scripted. Returns the namespace the tests steer (``modes`` is consumed one read at a time)."""
    import types

    monkeypatch.setenv("IN_DEVBOX", "1")
    mirror = tmp_path / ".dev-mode.json"
    mirror.write_text("{}")
    monkeypatch.setattr(box.config, "mirror_file", lambda: mirror)
    monkeypatch.setattr(box.shutil, "which", lambda name: f"/usr/bin/{name}")
    for agent, kind in (("claude", "oauth"), ("codex", "api-key"), ("copilot", "api-key")):
        monkeypatch.setattr(box.config, f"{agent}_keyless", lambda kind=kind: kind)
        monkeypatch.setattr(box.config, f"{agent}_system_prompt", lambda: "")
    monkeypatch.setattr(box.config, "claude_settings", lambda: {})
    monkeypatch.setattr(box.config, "codex_config", lambda: {})
    # `fy claude` writes into CLAUDE_CONFIG_DIR — in a dev box that's the LIVE volume.
    (tmp_path / "claude-home").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    # …and `fy copilot` into COPILOT_HOME, likewise.
    (tmp_path / "copilot-home").mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot-home"))
    monkeypatch.setattr(box.config, "repo_root", lambda: tmp_path / "checkout")
    ns = types.SimpleNamespace(
        modes=["off"],
        tty=False,
        enter=False,
        execed=None,
        polls=0,
        stamps=None,
        clock=[0.0],
        applied=None,  # None: a supervisor from before the handshake (no record in the mirror)
        applied_reads=0,
        generation=3,  # the generation the mirror shows with each level read
    )

    def posture(axis):
        return (ns.modes.pop(0) if len(ns.modes) > 1 else ns.modes[0]), ns.generation

    def fake_select(r, w, x, timeout):
        ns.polls += 1
        return (r if ns.enter else [], [], [])

    def fake_exec(file, argv, env):
        ns.execed = argv
        raise SystemExit(0)

    def mirror_written():
        # Default: every read is a fresh supervisor write (the tick is always advancing).
        if ns.stamps is None:
            return f"t{ns.polls}-{len(ns.modes)}-{id(object())}"
        return ns.stamps.pop(0) if len(ns.stamps) > 1 else ns.stamps[0]

    def applied():
        ns.applied_reads += 1
        if ns.applied is None:
            return None
        return ns.applied.pop(0) if len(ns.applied) > 1 else ns.applied[0]

    def monotonic():
        ns.clock[0] += 1.0
        return ns.clock[0]

    monkeypatch.setattr(box, "_posture", posture)
    monkeypatch.setattr(box, "_mirror_written", mirror_written)
    monkeypatch.setattr(box, "_applied", applied)
    monkeypatch.setattr(box.time, "monotonic", monotonic)
    monkeypatch.setattr(box.time, "sleep", lambda s: None)
    monkeypatch.setattr(box.select, "select", fake_select)
    monkeypatch.setattr(box.sys.stdin, "isatty", lambda: ns.tty, raising=False)
    monkeypatch.setattr(box.sys.stdin, "readline", lambda: "\n", raising=False)
    monkeypatch.setattr(box.os, "execvpe", fake_exec)
    return ns


# Every keyless KIND: the gate asks only whether keyless is set, never which — pinned here so an
# api-key yard (a placeholder key, not a token) is never quietly left out.
_AGENT_KINDS = [
    ("claude", "api-key"),
    ("claude", "oauth"),
    ("codex", "api-key"),
    ("codex", "chatgpt"),
    ("copilot", "api-key"),
]


def _launch(agent: str) -> int | None:
    try:
        return getattr(box, agent)([])
    except SystemExit:
        return None  # exec'd


@pytest.mark.parametrize(("agent", "kind"), _AGENT_KINDS)
def test_launch_is_silent_when_the_mode_is_on(gate, agent, kind, monkeypatch, capsys):
    monkeypatch.setattr(box.config, f"{agent}_keyless", lambda: kind)
    gate.modes = ["on"]
    _launch(agent)
    assert gate.execed and gate.execed[0] == agent
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(("agent", "kind"), _AGENT_KINDS)
def test_launch_off_without_a_terminal_warns_and_launches(gate, agent, kind, monkeypatch, capsys):
    # `fy codex exec …` from a script must never hang on a prompt nobody can answer.
    monkeypatch.setattr(box.config, f"{agent}_keyless", lambda: kind)
    _launch(agent)
    assert gate.execed and gate.polls == 0
    err = capsys.readouterr().err
    assert "credential mode is off" in err and f"`fy mode {agent}=on`" in err


@pytest.mark.parametrize(("agent", "kind"), _AGENT_KINDS)
def test_launch_off_at_a_terminal_waits_for_the_host_to_switch_it_on(
    gate, agent, kind, monkeypatch, capsys
):
    monkeypatch.setattr(box.config, f"{agent}_keyless", lambda: kind)
    gate.tty = True
    gate.modes = ["off", "off", "off", "on"]
    _launch(agent)
    assert gate.execed and gate.polls >= 2  # it waited, then launched by itself
    err = capsys.readouterr().err
    assert "Waiting" in err and f"{agent}=on" in err


def _record(level: str, generation: int) -> dict:
    return {"mode": {"claude": level}, "generation": {"claude": generation}}


def test_launch_after_the_flip_waits_until_the_supervisor_has_applied_it(gate):
    # `fy mode` writes the mirror at once, but the proxy learns on the supervisor's next tick. The
    # supervisor records what it has applied (its daemons up, the proxy's live settings written),
    # per switch and at the posture's generation, and the mirror carries it: the launch waits for
    # THAT, not for some number of writes.
    gate.tty = True
    gate.modes = ["off", "on"]
    gate.applied = [_record("off", 2), _record("off", 2), _record("on", 3)]
    gate.stamps = ["flip"]  # no supervisor write is counted: the record alone releases it
    _launch("claude")
    assert gate.execed and gate.applied == [_record("on", 3)]
    assert gate.clock[0] < box._CATCH_UP_S  # released by the record, not by the deadline


def test_a_record_from_before_the_flip_does_not_release_the_launch(gate):
    # Turned off, then on again within one tick: the tick that wrote the proxy's OFF settings
    # hasn't published yet, so the mirror `fy mode` writes still carries the earlier `on` record.
    # Its level matches; its generation (1) is older than the flip's (3), so it isn't this flip.
    gate.tty = True
    gate.modes = ["off", "on"]
    gate.applied = [_record("on", 1), _record("on", 1), _record("off", 2), _record("on", 3)]
    _launch("claude")
    assert gate.execed and gate.applied == [_record("on", 3)]  # released by the fresh record
    assert gate.clock[0] < box._CATCH_UP_S


def test_supervisor_writes_alone_no_longer_release_the_launch(gate):
    # Ticks that rewrite the mirror without applying the flip (a daemon still starting, a live
    # settings write that failed) are not "the proxy has it". Bounded all the same.
    gate.tty = True
    gate.modes = ["off", "on"]
    gate.applied = [_record("off", 2)]  # stamps: every read a fresh write (the fixture default)
    _launch("claude")
    assert gate.execed and gate.applied_reads > 3 and gate.clock[0] >= box._CATCH_UP_S


def test_launch_after_the_flip_counts_writes_from_an_older_supervisor(gate, capsys):
    # A supervisor running code from before the handshake publishes no record (`fy host` shows
    # its code moved): fall back to two writes past the flip. `fy mode` writes the mirror at once;
    # the proxy learns on the supervisor's next tick, so wait for a whole tick to have applied it.
    gate.tty = True
    gate.modes = ["off", "on"]
    gate.stamps = ["flip", "flip", "tick1", "tick1", "tick2"]
    _launch("claude")
    assert gate.execed and gate.stamps == ["tick2"]  # consumed through the second tick


def test_launch_after_the_flip_does_not_hang_on_a_stalled_supervisor(gate):
    gate.tty = True
    gate.modes = ["off", "on"]
    gate.stamps = ["flip"]  # the mirror never advances again
    _launch("codex")
    assert gate.execed  # bounded: it launches anyway


def test_ctrl_c_while_waiting_for_the_proxy_cancels(gate, monkeypatch):
    gate.tty = True
    gate.modes = ["off", "on"]

    def interrupted(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(box.time, "sleep", interrupted)
    gate.stamps = ["flip"]
    assert _launch("claude") == 130 and gate.execed is None


def test_launch_off_at_a_terminal_enter_launches_anyway(gate):
    gate.tty, gate.enter = True, True
    _launch("claude")
    assert gate.execed and gate.polls == 1


def test_launch_off_at_a_terminal_ctrl_c_cancels(gate, monkeypatch):
    gate.tty = True

    def interrupted(r, w, x, timeout):
        raise KeyboardInterrupt

    monkeypatch.setattr(box.select, "select", interrupted)
    assert _launch("claude") == 130 and gate.execed is None


@pytest.mark.parametrize("agent", ["claude", "codex", "copilot"])
def test_launch_gate_says_nothing_without_a_mirror(gate, agent, monkeypatch, capsys):
    # No mirror = the box knows nothing about the mode, so nothing to wait for. (A table with no
    # keyless is refused outright: test_an_agent_without_keyless_is_refused_in_the_box.)
    monkeypatch.setattr(box.config, f"{agent}_keyless", lambda: "oauth")
    box.config.mirror_file().unlink()
    _launch(agent)
    assert gate.execed and capsys.readouterr().err == ""


# ── fy claude pre-answers Claude Code's first-run prompts ────────────────────────────────


def _claude_home() -> Path:
    import os

    return Path(os.environ["CLAUDE_CONFIG_DIR"])


def test_claude_launch_pre_answers_the_first_run_prompts(gate, tmp_path):
    # A fresh box asked twice before the first prompt: trust this folder, accept bypass mode. The
    # box is the boundary for both, so `fy claude` answers them — and starts the theme on "auto".
    _launch("claude")
    assert gate.execed
    settings = json.loads((_claude_home() / "settings.json").read_text())
    assert settings == {"theme": "auto", "skipDangerousModePermissionPrompt": True}
    state = json.loads((_claude_home() / ".claude.json").read_text())
    assert state == {"projects": {str(tmp_path / "checkout"): {"hasTrustDialogAccepted": True}}}


def test_claude_launch_keeps_what_claude_or_you_already_wrote(gate, tmp_path):
    # Defaults only: a theme picked with /theme stays, and Claude's own state is merged, not replaced.
    home = _claude_home()
    (home / "settings.json").write_text(json.dumps({"theme": "light", "model": "opus"}))
    checkout = str(tmp_path / "checkout")
    before = {
        "hasCompletedOnboarding": True,
        "projects": {"/elsewhere": {"allowedTools": []}, checkout: {"lastCost": 1.5}},
    }
    (home / ".claude.json").write_text(json.dumps(before))
    _launch("claude")
    settings = json.loads((home / "settings.json").read_text())
    assert settings == {
        "theme": "light",
        "model": "opus",
        "skipDangerousModePermissionPrompt": True,
    }
    state = json.loads((home / ".claude.json").read_text())
    assert state["hasCompletedOnboarding"] is True
    assert state["projects"]["/elsewhere"] == {"allowedTools": []}
    assert state["projects"][checkout] == {"lastCost": 1.5, "hasTrustDialogAccepted": True}


def test_claude_launch_leaves_an_unreadable_config_alone(gate):
    # Claude's file, mid-write or corrupt: never ours to repair — the prompt shows, the launch goes on.
    (_claude_home() / ".claude.json").write_text("{not json")
    _launch("claude")
    assert gate.execed
    assert (_claude_home() / ".claude.json").read_text() == "{not json"


@pytest.mark.parametrize(
    "projects",
    [["not", "a", "table"], None, "", {"<root>": "not a table"}, {"<root>": None}, {"<root>": ""}],
)
def test_claude_launch_leaves_an_odd_shaped_config_alone(gate, tmp_path, projects):
    # Valid JSON Claude never writes: not ours to reshape, and never a reason to block the launch.
    if isinstance(projects, dict):
        projects = {str(tmp_path / "checkout"): projects["<root>"]}
    odd = json.dumps({"projects": projects})
    (_claude_home() / ".claude.json").write_text(odd)
    _launch("claude")
    assert gate.execed
    assert (_claude_home() / ".claude.json").read_text() == odd


def test_claude_launch_leaves_no_temp_file_when_the_write_fails(gate, monkeypatch):
    def refuse(src, dst):
        raise OSError("read-only volume")

    monkeypatch.setattr(box.os, "replace", refuse)
    _launch("claude")
    assert gate.execed
    assert sorted(p.name for p in _claude_home().iterdir()) == [".fy-seed.lock"]


def test_claude_launch_goes_on_when_the_seed_lock_is_held(gate, monkeypatch):
    # Something in the box holding the lock (a seed stuck on a hung volume) must not stall the
    # launch: wait briefly, then launch without seeding.
    import fcntl

    monkeypatch.setattr(box, "_SEED_LOCK_WAIT_S", 0.1)

    with open(_claude_home() / ".fy-seed.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _launch("claude")
    assert gate.execed
    assert not (_claude_home() / ".claude.json").exists()


def test_claude_launch_seeds_under_an_exclusive_lock(gate, monkeypatch):
    # Every box of a project shares the config volume, so two `fy claude`s from different worktrees
    # could each read, merge and replace — and one trust entry would be lost. They take turns.
    events: list[str] = []
    flock = box.fcntl.flock

    def recording_flock(fh, op):
        kind = (
            "unlock" if op == box.fcntl.LOCK_UN else "lock" if op & box.fcntl.LOCK_EX else "shared"
        )
        events.append(f"{Path(fh.name).name}:{kind}")
        flock(fh, op)

    replace = box.os.replace
    monkeypatch.setattr(box.fcntl, "flock", recording_flock)
    monkeypatch.setattr(
        box.os, "replace", lambda s, d: (events.append(f"write {Path(d).name}"), replace(s, d))
    )
    _launch("claude")
    assert events[0] == ".fy-seed.lock:lock"
    assert events[1:3] == ["write settings.json", "write .claude.json"]
    assert events[3:] in ([], [".fy-seed.lock:unlock"])  # closing the file releases it too


def test_claude_launch_writes_nothing_without_its_config_dir(gate, monkeypatch, tmp_path):
    # Only the dir foldyard mounted for Claude is foldyard's to write; no CLAUDE_CONFIG_DIR = hands off.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _launch("claude")
    assert gate.execed and not (tmp_path / "home").exists()


# ── shell / down / ps ────────────────────────────────────────────────────────────────


def test_shell_refuses_when_down(fake, capsys):
    assert box.main("shell") == 1
    assert "not running" in capsys.readouterr().err


def test_shell_execs_when_running(fake):
    fake["state"]["running"] = True
    box.main("shell")
    sh = _find(fake["calls"], has=["exec", "-it", "tangible-podman-devbox"])
    assert sh and "bash" in sh[0] and sh[0][-2] == "-lc"


def test_shell_forwards_the_terminal(fake, monkeypatch):
    # podman's `exec -t` sets TERM=xterm and nothing else, so a TUI in the box saw a 16-colour
    # terminal (Claude Code's highlight vanished on a light palette). Only what's set is passed.
    fake["state"]["running"] = True
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM_PROGRAM", "ghostty")
    monkeypatch.delenv("TERM_PROGRAM_VERSION", raising=False)
    monkeypatch.delenv("COLORFGBG", raising=False)
    box.main("shell")
    sh = _find(fake["calls"], has=["exec", "-it"])[0]
    passed = [sh[i + 1] for i, a in enumerate(sh) if a == "-e"]
    assert passed == ["TERM=xterm-256color", "COLORTERM=truecolor", "TERM_PROGRAM=ghostty"]
    assert sh.index("-e") < sh.index("tangible-podman-devbox")
    assert "fy_term_known" in sh[-1]


def _run_term_fallback(
    term: str, known: tuple[str, ...] | None, home: Path | None = None, dirs: str = ""
) -> str:
    """Run the REAL `_TERM_FALLBACK_SNIPPET` under bash with ``infocmp`` stubbed as a shell
    function that knows only ``known`` (``None`` = no infocmp at all, so the snippet reads the
    terminfo files — ``home``'s ``.terminfo`` and ``dirs`` as ``TERMINFO_DIRS`` among them);
    return the TERM it leaves."""
    import subprocess

    if known is None:
        lines = ["PATH=/nonexistent", f"HOME={shlex.quote(str(home))}"]
        lines.append(f"TERMINFO_DIRS={shlex.quote(dirs)}")
    else:
        lines = [f'infocmp() {{ case "$1" in {"|".join(known)}) return 0;; esac; return 1; }}']
    lines += [f"TERM={shlex.quote(term)}", box._TERM_FALLBACK_SNIPPET, 'printf %s "$TERM"']
    out = subprocess.run(["bash", "-c", "\n".join(lines)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash (builtins only)
def test_term_fallback_only_replaces_a_term_the_box_cannot_describe(tmp_path):
    # Ghostty's own TERM is `xterm-ghostty`; a box image without its terminfo would leave bash and
    # less "not fully functional", so that one falls back — a known one stays.
    assert _run_term_fallback("xterm-ghostty", ("xterm-256color",)) == "xterm-256color"
    assert _run_term_fallback("xterm-256color", ("xterm-256color",)) == "xterm-256color"
    # No infocmp (a minimal image): the database's files decide, in either of ncurses' layouts.
    (tmp_path / ".terminfo" / "x").mkdir(parents=True)
    (tmp_path / ".terminfo" / "x" / "xterm-fy-letter").touch()
    (tmp_path / ".terminfo" / "78").mkdir()  # 0x78 = "x", the hex layout macOS uses
    (tmp_path / ".terminfo" / "78" / "xterm-fy-hex").touch()
    assert _run_term_fallback("xterm-fy-letter", None, tmp_path) == "xterm-fy-letter"
    assert _run_term_fallback("xterm-fy-hex", None, tmp_path) == "xterm-fy-hex"
    assert _run_term_fallback("xterm-fy-absent", None, tmp_path) == "xterm-256color"
    # …and the TERMINFO_DIRS list ncurses also searches (colon-separated; an empty entry = default).
    (tmp_path / "extra" / "x").mkdir(parents=True)
    (tmp_path / "extra" / "x" / "xterm-fy-dirs").touch()
    dirs = f":/nonexistent:{tmp_path / 'extra'}"
    assert (
        _run_term_fallback("xterm-fy-dirs", None, tmp_path / "elsewhere", dirs) == "xterm-fy-dirs"
    )


# ── exec (non-interactive; the git-hooks dispatch primitive) ──────────────────────────


def test_exec_refuses_when_down(fake, capsys):
    assert box.main("exec", ["pnpm lint"]) == 1
    assert "not running" in capsys.readouterr().err


def test_exec_skips_when_down_with_flag(fake, capsys):
    # --skip-if-down turns a stopped box into a clean no-op (so a Mac commit isn't blocked).
    assert box.main("exec", ["--skip-if-down", "pnpm lint"]) == 0
    assert "skipping" in capsys.readouterr().err


def test_exec_runs_command_when_running(fake):
    fake["state"]["running"] = True
    assert box.main("exec", ["pnpm lint"]) == 0
    ex = _find(fake["calls"], has=["exec", "-w", "tangible-podman-devbox", "bash", "-lc"])
    assert ex and ex[0][-1] == "pnpm lint"  # the shell string runs verbatim in the box


def test_exec_relays_what_the_box_prints_and_keeps_its_exit_code(fake, monkeypatch):
    # The git hooks run it during a `git commit` on your computer: what a hook or linter in the box
    # prints reaches your terminal through the cleaner, and its exit code still blocks the commit.
    # Output that isn't going to a terminal (`> dump.sql`, `| xargs -0`) is data: handed over as is.
    fake["state"]["running"] = True
    seen: list[tuple] = []

    def stream_here(cmd, env, cwd=None, on_spawn=None, *, clean_only_terminals=False, **_):
        assert clean_only_terminals
        seen.append((cmd, env, cwd))
        return 3

    monkeypatch.setattr(box.guestcompose, "stream_here", stream_here)
    assert box.main("exec", ["pnpm lint"]) == 3
    [(cmd, env, cwd)] = seen
    devbox = "tangible-podman-devbox"
    assert cmd == ["podman", "exec", "-w", os.getcwd(), devbox, "bash", "-lc", "pnpm lint"]
    assert env == fake["ctx"].env and cwd is None


def test_exec_requires_a_command(fake, capsys):
    fake["state"]["running"] = True
    assert box.main("exec", ["--skip-if-down"]) == 2
    assert "usage" in capsys.readouterr().err


def test_down_removes_when_exists(fake, capsys):
    fake["state"]["exists"] = True
    assert box.main("down") == 0
    assert _find(fake["calls"], has=["rm", "-f", "tangible-podman-devbox"])
    assert "stopped" in capsys.readouterr().out


def test_down_archives_transcripts_first(fake, monkeypatch):
    from foldyard import transcripts

    seen = []
    monkeypatch.setattr(transcripts, "sync_current", lambda env, **k: (seen.append(env), 0)[1])
    fake["state"]["exists"] = True
    assert box.main("down") == 0
    assert seen  # transcripts archived before the container is dropped


def test_down_removes_the_posture_mirror(fake):
    # The mirror exists FOR box sessions — with the box gone it's just an untracked file
    # dirtying the checkout (release flows choke on it), so `box down` drops it.
    fake["state"]["exists"] = True
    fake["mirror"].write_text("{}\n")
    assert box.main("down") == 0
    assert not fake["mirror"].exists()


def test_down_noops_without_provisioning_when_machine_gone(fake, monkeypatch):
    # `fy box down` after the machine was deleted must not ensure/provision a VM just to
    # find no box in it — but it still clears a stale posture mirror.
    resolved: list = []
    monkeypatch.setattr(box.stack, "resolve", lambda *a, **k: resolved.append(1))
    monkeypatch.setattr(box.stack, "engine_reachable", lambda *a, **k: False)
    fake["mirror"].write_text("{}\n")
    assert box.main("down") == 0
    assert resolved == [] and fake["calls"] == []
    assert not fake["mirror"].exists()


@pytest.mark.parametrize("worktree", ["", "feat"])
@pytest.mark.parametrize("cmd", ["down", "recreate"])
def test_a_box_is_never_removed_from_inside_a_box(fake, monkeypatch, capsys, cmd, worktree):
    # Its own would end the agent asking, half-way through. Another worktree's is as much somebody
    # else's session, and on your computer that worktree goes by `fy worktree remove`.
    monkeypatch.setattr(config, "in_box", lambda: True)
    monkeypatch.setenv("WORKTREE", worktree)
    _running_box(fake, monkeypatch)
    fake["mirror"].write_text("{}\n")
    assert box.main(cmd, ["--yes"]) == 1
    assert fake["calls"] == [] and fake["mirror"].exists()
    err = capsys.readouterr().err
    assert f"`fy box {cmd}`" in err and "your computer" in err


def test_the_refused_down_says_how_a_box_lets_go_of_a_worktree(monkeypatch, capsys):
    monkeypatch.setattr(config, "in_box", lambda: True)
    assert box.main("down") == 1
    assert "fy worktree remove" in capsys.readouterr().err


# ── recreate ───────────────────────────────────────────────────────────────────────────


def _running_box(fake, monkeypatch) -> None:
    """A box that is up until something removes it (the fixture's state is otherwise fixed)."""
    fake["state"].update(running=True, exists=True)
    run = box.subprocess.run

    def removing(cmd, **kw):
        if cmd[1:3] == ["rm", "-f"]:
            fake["state"].update(running=False, exists=False)
        return run(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", removing)


def test_recreate_removes_the_running_box_then_creates_it(fake, monkeypatch, capsys):
    from foldyard import transcripts

    _running_box(fake, monkeypatch)
    synced: list = []
    monkeypatch.setattr(transcripts, "sync_current", lambda env, **k: (synced.append(env), 0)[1])
    assert box.main("recreate", ["--yes"]) == 0
    calls = fake["calls"]
    rm = calls.index(_find(calls, has=["rm", "-f", "tangible-podman-devbox"])[0])
    run = calls.index(_find(calls, has=["run", "-d", "sleep"])[0])
    assert rm < run
    assert synced  # the transcripts promoted before the container went, as by `down`
    out = capsys.readouterr().out
    assert "creating it again" in out and "already up" not in out


def test_recreate_without_a_box_just_creates_one(fake):
    assert box.main("recreate") == 0
    assert _find(fake["calls"], has=["run", "-d", "sleep"])


def test_recreate_leaves_the_box_when_the_supervisor_isnt_ready(fake, monkeypatch):
    # Everything that can refuse runs BEFORE the removal: a refused recreate is a running box.
    _running_box(fake, monkeypatch)
    fake["readiness"]["ok"] = False
    assert box.main("recreate", ["--yes"]) == 1
    assert not _find(fake["calls"], has=["rm", "-f"])


def test_recreate_keeps_the_box_when_its_agents_shouldnt_stop(fake, monkeypatch, capsys):
    _running_box(fake, monkeypatch)
    monkeypatch.setattr(box, "_agents_may_stop", lambda *a: False)
    assert box.main("recreate") == 1
    assert not _find(fake["calls"], has=["rm", "-f"])
    assert "Aborted" in capsys.readouterr().out


def test_recreate_passes_yes_to_the_agents_question(fake, monkeypatch):
    _running_box(fake, monkeypatch)
    asked: list = []
    monkeypatch.setattr(box, "_agents_may_stop", lambda *a: asked.append(a[-1]) or True)
    assert box.main("recreate", ["--yes"]) == 0
    assert asked == [["--yes"]]


def test_recreate_keeps_the_box_when_its_image_wont_build(fake, monkeypatch, capsys):
    # A changed box.Dockerfile is what recreate is run for, and its build is what a wall refuses:
    # the build runs while the old box still serves, and a failed one leaves it serving.
    _running_box(fake, monkeypatch)
    monkeypatch.setattr(box, "_fingerprint", lambda *a: "older")
    monkeypatch.setattr(box, "_from_base_image", lambda *a: False)
    monkeypatch.setattr(box, "_build_img", lambda *a: 7)
    assert box.main("recreate", ["--yes"]) == 7
    assert not _find(fake["calls"], has=["rm", "-f"])
    assert "still running" in capsys.readouterr().out


def test_recreate_keeps_the_box_when_its_packages_wont_install(fake, monkeypatch, capsys):
    _running_box(fake, monkeypatch)
    monkeypatch.setattr(box, "_ensure_packages_layer", lambda engine, img, *a: (5, img))
    assert box.main("recreate", ["--yes"]) == 5
    assert not _find(fake["calls"], has=["rm", "-f"])
    assert "still running" in capsys.readouterr().out


def test_recreate_builds_before_it_removes(fake, monkeypatch):
    _running_box(fake, monkeypatch)
    order: list = []
    monkeypatch.setattr(box, "_fingerprint", lambda *a: "older")
    monkeypatch.setattr(box, "_from_base_image", lambda *a: False)
    monkeypatch.setattr(box, "_build_img", lambda *a: order.append("build") or 0)
    run = box.subprocess.run

    def recording(cmd, **kw):
        if cmd[1:3] == ["rm", "-f"]:
            order.append("rm")
        return run(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", recording)
    assert box.main("recreate", ["--yes"]) == 0
    assert order[:2] == ["build", "rm"] and order.count("build") == 1


def test_recreate_keeps_the_box_when_a_plugins_box_args_refuse(fake, monkeypatch, capsys):
    # The plugins' box args can refuse (a SystemExit naming what's missing): after the build,
    # before the create, and so before the old box goes.
    _running_box(fake, monkeypatch)
    real = box.registry()

    class _Refusing:
        def box_args(self, env):
            raise SystemExit("✗ a plugin refuses")

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(box, "registry", lambda: _Refusing())
    assert box.main("recreate", ["--yes"]) == 1
    assert not _find(fake["calls"], has=["rm", "-f"])


def test_recreate_keeps_the_box_when_its_network_is_missing(fake, monkeypatch):
    _running_box(fake, monkeypatch)
    monkeypatch.setattr(box, "_has_compose", lambda: True)
    monkeypatch.setattr(box.config, "external_network", lambda: False)
    monkeypatch.setattr(box.stack, "network_exists", lambda *a: False)
    assert box.main("recreate", ["--yes"]) == 1
    assert not _find(fake["calls"], has=["rm", "-f"])


def test_recreate_keeps_the_box_when_foldyards_wheel_wont_build(fake, monkeypatch, capsys):
    # A host editable install builds the wheel the new box installs foldyard from; built after
    # the removal, a failure left a box with no `fy` and its old self gone (CodeRabbit on #181).
    _running_box(fake, monkeypatch)
    monkeypatch.setattr(
        box,
        "_foldyard_install_subst",
        lambda c, h: {"fy_wheel": "", "fy_version": "", "fy_stage_failed": "1"},
    )
    assert box.main("recreate", ["--yes"]) == 1
    assert not _find(fake["calls"], has=["rm", "-f"])
    assert "still running" in capsys.readouterr().out


def test_recreate_builds_foldyards_wheel_once(fake, monkeypatch):
    _running_box(fake, monkeypatch)
    built: list = []

    def subst(c, h):
        built.append(c)
        return {"fy_wheel": "/w.whl", "fy_version": ""}

    monkeypatch.setattr(box, "_foldyard_install_subst", subst)
    assert box.main("recreate", ["--yes"]) == 0
    assert len(built) == 1


def test_recreate_keeps_the_box_when_the_gvisor_endpoint_refuses(fake, monkeypatch):
    # Under gVisor the create goes through an ssh endpoint, which refuses with no ssh target.
    _running_box(fake, monkeypatch)
    _gvisor(fake, monkeypatch)

    def no_target(*a, **k):
        raise SystemExit("✗ needs ssh access to the VM")

    monkeypatch.setattr(box.sandbox, "engine_env", no_target)
    with pytest.raises(SystemExit):
        box.main("recreate", ["--yes"])
    assert not _find(fake["calls"], has=["rm", "-f"])


def test_recreate_removes_the_old_box_right_before_the_new_one_is_created(
    fake, monkeypatch, tmp_path
):
    _running_box(fake, monkeypatch)
    (tmp_path / "from-box").mkdir()
    monkeypatch.setattr(box.boxmounts, "from_box_dir", lambda: tmp_path / "from-box")
    order: list = []
    run = box.subprocess.run

    def recording(cmd, **kw):
        if cmd[1:3] == ["rm", "-f"]:
            order.append("rm")
        elif cmd[1:3] == ["run", "-d"]:
            order.append("create")
        return run(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", recording)
    from foldyard import transcripts

    monkeypatch.setattr(transcripts, "migrate_legacy", lambda *a, **k: order.append("migrate"))
    monkeypatch.setattr(box.machine, "from_box_mounted", lambda: True)
    real = box.registry()

    class _Recording:
        def box_args(self, env):
            order.append("box args")
            return real.box_args(env)

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(box, "registry", lambda: _Recording())
    assert box.main("recreate", ["--yes"]) == 0
    # Everything that can refuse first; the legacy transcripts move only once the box that bound
    # them is gone.
    assert order == ["box args", "rm", "migrate", "create"]


def test_recreate_refuses_to_create_through_a_link_planted_in_the_slot(
    fake, monkeypatch, tmp_path, capsys
):
    # Only the old box can plant it, after the slot was checked and before its own removal. The
    # move after the removal is the check nothing can race: it refuses, and the create never binds
    # through the link (CodeRabbit on #181 asked to carry on; that would bind where it points).
    _running_box(fake, monkeypatch)
    (tmp_path / "from-box").mkdir()
    monkeypatch.setattr(box.boxmounts, "from_box_dir", lambda: tmp_path / "from-box")
    monkeypatch.setattr(box.machine, "from_box_mounted", lambda: True)
    from foldyard import transcripts

    def planted(*a, **k):
        raise OSError(40, "Too many levels of symbolic links", "slot")

    monkeypatch.setattr(transcripts, "migrate_legacy", planted)
    assert box.main("recreate", ["--yes"]) == 1
    assert not _find(fake["calls"], has=["run", "-d"])
    err = capsys.readouterr().err
    assert "slot" in err and "fy box up" in err


def test_recreate_checks_each_slot_again_after_the_removal_with_no_legacy_tree(
    fake, monkeypatch, tmp_path, capsys
):
    # The old box runs until `_remove`, so it can swap its slot for a link after `box_args` made
    # it. With no legacy transcripts there is nothing to move, and nothing looked again: the
    # create bound the slot through the link (CodeRabbit on #181).
    _running_box(fake, monkeypatch)
    root = tmp_path / "from-box"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr(box.boxmounts, "from_box_dir", lambda: root)
    monkeypatch.setattr(box.machine, "from_box_mounted", lambda: True)
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    slot = root / box.boxmounts.claude_rel("")
    real_remove = box._remove

    def planting(*a, **k):  # the old box's last act, after the slot was checked
        slot.rmdir()
        slot.symlink_to(elsewhere)
        return real_remove(*a, **k)

    monkeypatch.setattr(box, "_remove", planting)
    assert box.main("recreate", ["--yes"]) == 1
    assert not _find(fake["calls"], has=["run", "-d"])
    assert "fy box up" in capsys.readouterr().err


def test_recreate_fails_when_the_old_box_wont_go(fake, monkeypatch, capsys):
    # `rm -f` refused: the old box still runs, with its old env and mounts. Saying "removed" and
    # then "already up" would be a recreate that did nothing and reported success.
    fake["state"].update(running=True, exists=True)
    run = box.subprocess.run

    def refusing(cmd, **kw):
        if cmd[1:3] == ["rm", "-f"]:
            run(cmd, **kw)
            return subprocess.CompletedProcess(cmd, 125)
        return run(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", refusing)
    assert box.main("recreate", ["--yes"]) == 1
    out = capsys.readouterr().out
    assert "still running" in out and "removed" not in out and "already up" not in out
    assert not _find(fake["calls"], has=["run", "-d", "sleep"])


def test_down_says_so_when_the_box_wont_go(fake, monkeypatch, capsys):
    fake["state"].update(running=True, exists=True)
    run = box.subprocess.run
    monkeypatch.setattr(
        box.subprocess,
        "run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 125) if cmd[1:3] == ["rm", "-f"] else run(cmd, **kw)
        ),
    )
    assert box.main("down", ["--yes"]) == 1
    assert "stopped" not in capsys.readouterr().out


def test_recreate_refuses_in_the_box(fake, monkeypatch, capsys):
    # It would remove the container running it, half-way, with nothing left to create it again.
    monkeypatch.setattr(config, "in_box", lambda: True)
    assert box.main("recreate") == 1
    assert fake["calls"] == [] and fake["hosted"] == []
    assert "from your computer" in capsys.readouterr().err


def test_recreate_runs_preflight_first(fake, monkeypatch):
    from foldyard import preflight

    seen: list = []

    def refused(context):
        seen.append(context)
        raise SystemExit(1)

    monkeypatch.setattr(preflight, "check_or_abort", refused)
    with pytest.raises(SystemExit):
        box.main("recreate")
    assert seen == ["fy box recreate"] and fake["calls"] == []


def test_ps_noops_when_machine_gone(fake, monkeypatch):
    monkeypatch.setattr(box.stack, "engine_reachable", lambda *a, **k: False)
    assert box.main("ps") == 0
    assert fake["calls"] == []


@pytest.mark.parametrize(
    ("cmd", "args", "rc"),
    [("shell", None, 1), ("exec", ["true"], 1), ("exec", ["--skip-if-down", "true"], 0)],
)
def test_attach_verbs_never_boot_a_stopped_machine(fake, monkeypatch, cmd, args, rc):
    # No box runs on a stopped VM, so shell/exec refuse from the read-only probe — letting _ctx()
    # resolve would ENSURE (boot) the machine only to say "not running". `--skip-if-down` (the
    # git-hook path) stays a clean no-op. The gate's note points at `fy box up`, not `fy up`.
    resolved: list = []
    monkeypatch.setattr(box.stack, "resolve", lambda *a, **k: resolved.append(1))
    hints: list = []
    monkeypatch.setattr(box.stack, "engine_reachable", lambda _to, start: hints.append(start))
    assert box.main(cmd, args) == rc
    assert resolved == [] and fake["calls"] == []
    assert hints == ["fy box up"]


def test_start_hint_keeps_the_worktree_name_verbatim():
    # Built directly, never by rewriting the attach hint: a `.replace("shell", "up")` mangled a
    # worktree whose NAME contains "shell" into one that doesn't exist.
    assert box._start_hint("myshell") == "WORKTREE=myshell fy box up"
    assert box._start_hint("") == "fy box up"


def test_ps_lists_box(fake):
    assert box.main("ps") == 0
    ps = _find(fake["calls"], has=["ps", "-a"])
    assert ps and "name=^tangible-podman-devbox$" in ps[0]


def test_unknown_subcommand(fake):
    assert box.main("bogus") == 2


def test_up_mounts_the_worktrees_root_so_boxes_see_siblings(fake, monkeypatch, tmp_path):
    # The MACHINE has always mounted the worktrees root; the box container didn't, so an agent in
    # main's box couldn't read a worktree copy at all. Mounting it also lets `worktree init_config`
    # run the consumer's init script in here rather than on the host. Cross-worktree reach sits in
    # the existing trust tier (ADR-0004) and posture state stays host-side, so no box picks up
    # another worktree's credentials.
    wt_root = tmp_path / "repo-worktrees"
    wt_root.mkdir()
    monkeypatch.setattr(config, "worktrees_root", lambda m: wt_root)
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    assert f"{wt_root}:{wt_root}" in run


def test_up_mounts_the_shared_shell_volume_and_history_points_at_it(fake):
    # bash history lives in an agent-neutral persisted volume (devbox_shell → ~/.devbox), not in
    # ~/.claude: a shell-only box (no [claude]) must keep history across recreation too, and shell
    # state doesn't belong in an agent's config dir. The volume is unconditional like devbox_tools.
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    assert "devbox_shell:/home/vscode/.devbox" in run
    assert 'HISTFILE="$HOME/.devbox/.bash_history"' in box._BASE_SCRIPT
    assert ".claude/.bash_history" not in box._BASE_SCRIPT.replace(
        'cp "$HOME/.claude/.bash_history"',
        "",  # the one-time migration copy is the only mention
    ).replace('[ -f "$HOME/.claude/.bash_history" ]', "")


def _run_path_snippet(*applications: tuple[str, ...], start: str) -> str:
    """Execute the REAL `_PATH_PREPEND_SNIPPET` under bash and return the resulting PATH.

    Shell string-munging is exactly the kind of code that reads correct and isn't (one
    substitution pass can't remove ADJACENT duplicates), so this runs it rather than asserting on
    its text. Each entry in ``applications`` is one `fy_path_prepend` argument list — the nesting
    a `box shell` produces when `bash -l` re-reads the rc files on top of the wrapper's export.
    """
    import subprocess

    lines = [box._PATH_PREPEND_SNIPPET, f"PATH={shlex.quote(start)}"]
    lines += ["fy_path_prepend " + " ".join(shlex.quote(a) for a in args) for args in applications]
    lines.append('printf %s "$PATH"')
    out = subprocess.run(
        ["bash", "-c", "\n".join(lines)],
        capture_output=True,
        text=True,
        env={"HOME": "/home/vscode", "PATH": "/usr/bin:/bin"},
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


_FY_DIRS = ("/opt/fy-tools/bin", "/home/vscode/.local/bin")


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash (builtins only)
def test_path_prepend_is_idempotent_across_nested_shells():
    # The bug: four sites prepend the same two dirs and every one runs AGAIN in a nested shell
    # (`box shell` execs `bash -l`, which re-reads the rc files over the wrapper's export). None
    # checked what $PATH already held, so a live box reached 19 entries for 10 distinct dirs —
    # harmless for resolution, but `which -a claude` then prints one install six times, which is
    # the signature of a leftover npm install you'd be hunting for.
    once = _run_path_snippet(_FY_DIRS, start="/usr/bin:/bin")
    assert once == "/home/vscode/.local/bin:/opt/fy-tools/bin:/usr/bin:/bin"
    six = _run_path_snippet(*([_FY_DIRS] * 6), start="/usr/bin:/bin")
    assert six == once, "PATH grew across nested applications"


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash (builtins only)
def test_path_prepend_restores_order_rather_than_skipping():
    # Why it's remove-then-prepend and NOT skip-if-present: ~/.local/bin must beat
    # /opt/fy-tools/bin (the native Claude installer hardcodes ~/.local/bin/claude; an npm install
    # would pin the stale prefix). A parent shell that already put them the other way round must
    # be CORRECTED — skip-if-present would silently inherit the wrong order.
    out = _run_path_snippet(_FY_DIRS, start="/opt/fy-tools/bin:/home/vscode/.local/bin:/usr/bin")
    assert out == "/home/vscode/.local/bin:/opt/fy-tools/bin:/usr/bin"


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash (builtins only)
def test_path_prepend_collapses_adjacent_duplicates():
    # The one-pass version of this looked right and wasn't: bash substitutes non-overlapping
    # matches, so `:a:a:` → `:a:` and a duplicate survived every run. Hence the loop to fixpoint.
    out = _run_path_snippet(
        ("/home/vscode/.local/bin",),
        start="/home/vscode/.local/bin:/home/vscode/.local/bin:/usr/bin",
    )
    assert out == "/home/vscode/.local/bin:/usr/bin"


def test_path_prepend_is_wired_into_every_prepend_site(fake, monkeypatch):
    # Three sites, one snippet: the ~/.bashrc block the bootstrap writes, the bootstrap's own
    # in-process export, and the `box shell` wrapper. A raw `PATH=…:$PATH` reintroduces the growth.
    assert box._BASE_SCRIPT.count("fy_path_prepend()") == 2  # written into ~/.bashrc, and run now
    assert "<<'BASHPATH'" in box._BASE_SCRIPT  # the ~/.bashrc block, guarded by the grep above it
    monkeypatch.setattr(box, "_running", lambda *a, **k: True)
    box.main("shell")
    attach = _find(fake["calls"], has=["exec", "-it"])[0]
    assert "fy_path_prepend " in attach[-1] and "exec bash -l" in attach[-1]
    assert 'PATH="$HOME/.local/bin:/opt/fy-tools/bin:$PATH"' not in attach[-1]


# ── the editor attach's host bridges, neutralised in-box ─────────────────────────────────


def _run_harden(home, env_in: dict[str, str]) -> dict[str, str]:
    """Run the REAL `_HARDEN_SNIPPET` under bash with ``home`` as $HOME, then source the file it
    wrote in a shell that starts with ``env_in`` and print the bridge vars as they end up. The
    reaper is kept from spawning by a `nohup` function shadowing the real one (the snippet
    launches the loop through it), so nothing is left behind and no real /tmp is touched."""
    import subprocess

    script = "\n".join(
        [
            "nohup() { :; }",
            box._HARDEN_SNIPPET,
            "for v in SSH_AUTH_SOCK GIT_ASKPASS VSCODE_GIT_IPC_HANDLE VSCODE_IPC_HOOK_CLI BROWSER; do",
            '  printf "%s=%s\\n" "$v" "${!v-<unset>}"',
            "done",
        ]
    )
    out = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin", **env_in},
    )
    assert out.returncode == 0, out.stderr
    return dict(line.split("=", 1) for line in out.stdout.splitlines())


@pytest.mark.spawns("bash")  # runs the REAL snippet under bash
def test_harden_unsets_the_attach_bridges_and_hooks_bashrc_once(tmp_path):
    # Seen live 2026-09-17: a `fy code` attach put a LIVE agent socket (1 key) and the git
    # credential bridge into a box whose posture read "never push". The hygiene half: every var
    # the attach sets is gone after the file is sourced, and the file is sourced from ~/.bashrc
    # line 1 — before the interactive guard — exactly once however many times the snippet runs.
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("# existing rc\n")
    attached = {
        "SSH_AUTH_SOCK": "/tmp/vscode-ssh-auth-x.sock",
        "GIT_ASKPASS": "/root/.vscode-server/bin/x/extensions/git/dist/askpass.sh",
        "VSCODE_GIT_IPC_HANDLE": "/tmp/vscode-git-x.sock",
        "VSCODE_IPC_HOOK_CLI": "/tmp/vscode-ipc-x.sock",
        "BROWSER": "/root/.vscode-server/bin/x/bin/helpers/browser.sh",
    }
    seen = _run_harden(home, attached)
    assert seen["SSH_AUTH_SOCK"] == "" and seen["BROWSER"] == ""  # empty, so no default kicks in
    assert seen["GIT_ASKPASS"] == "<unset>" and seen["VSCODE_GIT_IPC_HANDLE"] == "<unset>"
    assert seen["VSCODE_IPC_HOOK_CLI"] == "<unset>"
    _run_harden(home, attached)  # idempotent
    rc = (home / ".bashrc").read_text().splitlines()
    assert rc[0].startswith('source "$HOME/.config/foldyard/harden.sh"')
    assert rc.count(rc[0]) == 1 and rc[-1] == "# existing rc"
    harden = (home / ".config" / "foldyard" / "harden.sh").read_text()
    assert box._REAPER_PASS in harden  # the reaper (what it reaps: the test below)


_REAPED_DIRS = ("tmp", "tmp/user/1000", "xdg", "tmpdir")


@pytest.mark.spawns("sh")  # runs one REAL pass of the reaper's loop under sh
def test_reaper_unlinks_every_attach_bridge_socket_in_every_dir_it_can_land_in(tmp_path):
    # The four host bridges an attach drops — the SSH agent, the git askpass IPC, Dev Containers'
    # own IPC (its host side answers `git credential fill` and docker credential requests without
    # checking any setting) and the `code` CLI's IPC (it drives the host's VS Code, URL opens
    # included: an egress path around the proxy) — wherever they land: /tmp, the per-user
    # /tmp/user/<uid>/ the git socket has been seen in, $XDG_RUNTIME_DIR (VS Code prefers it for
    # its IPC handles on Linux) and $TMPDIR (Dev Containers' choice when set). One pass, with
    # /tmp rewritten to a scratch root so the real /tmp is never touched.
    root = tmp_path / "r"
    reaped = (
        "vscode-ssh-auth-a1.sock",
        "vscode-git-b2.sock",
        "vscode-remote-containers-ipc-c3.sock",
        "vscode-ipc-d4.sock",
    )
    kept = ("vscode-remote-containers-c3.js", "other.sock", "vscode-git-b2.txt")
    for d in _REAPED_DIRS:
        (root / d).mkdir(parents=True, exist_ok=True)
        for name in (*reaped, *kept):
            (root / d / name).write_text("")
    out = subprocess.run(
        ["sh", "-c", box._REAPER_PASS.replace("/tmp", str(root / "tmp"))],
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "XDG_RUNTIME_DIR": str(root / "xdg"),
            "TMPDIR": str(root / "tmpdir"),
        },
    )
    assert out.returncode == 0, out.stderr
    for d in _REAPED_DIRS:
        left = sorted(p.name for p in (root / d).iterdir() if p.is_file())
        assert left == sorted(kept), (d, left)
    # verify's socket row looks for exactly what the reaper removes.
    from foldyard import verify

    assert set(verify._BRIDGE_SOCKET_GLOBS) == set(box._BRIDGE_SOCKET_GLOBS)


def _harden_with_stub_nohup(home: Path) -> None:
    """Run the REAL snippet with `nohup` shadowed by a function that logs each launch and starts a
    harmless stand-in with the real launch's argv shape (`sh -c <loop> <name>`, the loop swapped
    for a sleep) — so the one-reaper-per-box logic runs for real and nothing reaps /tmp."""
    stub = (
        'nohup() { printf "%s\\n" "$4" >> "$HOME/launched"; exec "$1" "$2" \'sleep 30; :\' "$4"; }'
    )
    out = subprocess.run(
        ["bash", "-c", f"{stub}\n{box._HARDEN_SNIPPET}"],
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
    )
    assert out.returncode == 0, out.stderr
    _await_reaper(home)


def _await_reaper(home: Path, timeout: float = 10.0) -> None:
    """Wait until the pidfile's process carries the reaper's name, as the snippet's own check
    reads it. `nohup … &` launches in the BACKGROUND and the snippet returns at once, so under
    load the test read `launched` before the stub had written it (CI, 2026-11-11), and a second
    harden could find the pid still bash, not yet exec'd into the reaper, and start another."""
    probe = (
        'p=$(cat "$HOME/.config/foldyard/bridge-reaper.pid")\n'
        '{ cat "/proc/$p/cmdline" 2>/dev/null || ps -ww -o args= -p "$p"; } | tr "\\0" " "'
    )
    deadline = time.monotonic() + timeout
    args = ""
    while time.monotonic() < deadline:
        args = subprocess.run(
            ["bash", "-c", probe],
            capture_output=True,
            text=True,
            env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        ).stdout
        # Before the exec the pid is a fork of `bash -c <snippet>`, whose argv holds the name too.
        if args.split()[:2] == ["sh", "-c"] and args.split()[-1] == box._REAPER_NAME:
            return
        time.sleep(0.05)
    raise AssertionError(f"no reaper running after {timeout}s: {args!r}")


_SH_ENV = {"PATH": "/usr/bin:/bin"}  # the suite scrubs PATH; these stand-ins need `sleep`


def _kill_launched(home: Path) -> None:
    pid = int((home / ".config" / "foldyard" / "bridge-reaper.pid").read_text().split()[0])
    try:
        os.kill(pid, 15)
    except ProcessLookupError:
        pass


@pytest.mark.spawns("bash", "sh")  # the REAL snippet + stand-in reaper processes
def test_an_older_reaper_is_replaced_so_a_running_box_picks_up_new_globs(tmp_path):
    # "One reaper per box" used to mean "any live pid in the pidfile": a box already running the
    # older loop (two globs, /tmp only) would keep it forever — every `box up` / `fy code`
    # re-apply saw it alive and never started the wider one. Now the running reaper must be THIS
    # snippet's (its argv carries a name derived from the loop text); an older one is killed and
    # replaced, and a recycled pid that isn't a reaper at all is left alone and not trusted.
    home = tmp_path / "home"
    (home / ".config" / "foldyard").mkdir(parents=True)
    (home / ".bashrc").write_text("")
    pidfile = home / ".config" / "foldyard" / "bridge-reaper.pid"
    # The pre-widening loop's argv shape, with the rm made inert (`:`) — never reap the real /tmp.
    old_loop = (
        "while :; do : rm -f /tmp/vscode-ssh-auth-*.sock /tmp/vscode-git-*.sock; sleep 1; done"
    )
    old = subprocess.Popen(["sh", "-c", old_loop], env=_SH_ENV)
    try:
        pidfile.write_text(f"{old.pid}\n")
        _harden_with_stub_nohup(home)
        assert old.wait(timeout=5) != 0  # the old loop was killed…
        assert (home / "launched").read_text().split() == [box._REAPER_NAME]  # …and replaced
        _harden_with_stub_nohup(home)  # every shell re-sources harden.sh: still exactly one
        assert (home / "launched").read_text().split() == [box._REAPER_NAME]
    finally:
        old.kill()
        old.wait()
        _kill_launched(home)

    (home / "launched").unlink()
    # A restarted box: the pidfile survived, its pid now belongs to something else.
    stranger = subprocess.Popen(["sh", "-c", "sleep 30; :"], env=_SH_ENV)
    try:
        pidfile.write_text(f"{stranger.pid}\n")
        _harden_with_stub_nohup(home)
        assert stranger.poll() is None  # not ours: never killed…
        assert (home / "launched").read_text().split() == [box._REAPER_NAME]  # …nor trusted
    finally:
        stranger.kill()
        stranger.wait()
        _kill_launched(home)


def test_harden_is_in_the_bootstrap_and_reapplied_to_an_already_up_box(fake, monkeypatch):
    # Both entry points: every new box gets it from the base bootstrap (image-agnostic — the
    # consumer image is not where a posture guard belongs), and a box created before it shipped
    # gets it on its next `box up` without a recreate.
    assert box._HARDEN_SNIPPET in box._BASE_SCRIPT
    monkeypatch.setattr(box, "_running", lambda *a, **k: True)
    assert box.main("up") == 0
    reapplied = [c for c in fake["calls"] if "exec" in c and any("harden.sh" in t for t in c)]
    assert reapplied and reapplied[0][-1] == box._HARDEN_SNIPPET


def test_up_skips_the_worktrees_mount_when_there_is_none(fake, monkeypatch, tmp_path):
    # A project that has never made a worktree gets no phantom mount (podman would create the dir).
    monkeypatch.setattr(config, "worktrees_root", lambda m: tmp_path / "never-created")
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    assert not any("never-created" in tok for tok in run)


def test_declared_secrets_and_keyless_creds_are_captured_even_when_the_box_is_already_up(
    fake, monkeypatch
):
    # Both captures feed HOST-side minters that read host.env at mint time, so what matters is
    # whether the posture needs the value — not whether the box was just created. Turning
    # a `github-app` switch on with a box already running must still prompt for the PEM, and declaring
    # [claude] keyless with a box already running must still prompt for the token (the regression
    # this pins: no prompt until `fy box down`, and the box 401'd for days). Only the DUMMY
    # credential baked into the container still needs a recreate — that's a nag, not a skip.
    calls: list[str] = []
    monkeypatch.setattr(box, "_capture_secrets", lambda: calls.append("secrets"))
    monkeypatch.setattr(box, "_capture_keyless", lambda: calls.append("keyless"))
    fake["state"]["running"] = True
    assert box.main("up") == 0
    assert calls == ["secrets", "keyless"]  # both ran despite the already-up early return


def test_up_nags_when_running_box_predates_a_declared_claude(fake, capsys, monkeypatch):
    # [claude] added with the box already running: the container has no Claude install, volumes or
    # dummy credential (all create-time), so `fy box up` must say so instead of "already up" alone.
    # A box created WITH [claude] bakes CLAUDE_CONFIG_DIR (claude.py box_args), so its absence in
    # the frozen Config.Env is the drift signal.
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    fake["state"]["running"] = True
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "[claude]" in out and "fy box recreate" in out


def test_up_no_claude_nag_when_the_box_was_created_with_it(fake, capsys, monkeypatch):
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    fake["state"]["running"] = True
    fake["state"]["baked_env"]["CLAUDE_CONFIG_DIR"] = "/home/vscode/.claude"
    assert box.main("up") == 0
    assert "[claude]" not in capsys.readouterr().out


def test_up_nags_when_running_box_predates_a_declared_codex(fake, capsys, monkeypatch):
    # Same drift as claude's, and it needs the same nag: without it the box simply has no codex,
    # `fy codex` answers "add a [codex] table" (already done), and nothing names the recreate.
    # CODEX_HOME (codex.py box_args) is the create-time signal.
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    fake["state"]["running"] = True
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "[codex]" in out and "fy box recreate" in out


def test_up_no_codex_nag_when_the_box_was_created_with_it(fake, capsys, monkeypatch):
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    fake["state"]["running"] = True
    fake["state"]["baked_env"]["CODEX_HOME"] = "/home/vscode/.codex"
    assert box.main("up") == 0
    assert "[codex]" not in capsys.readouterr().out


# ── a running box's environment vs the config (box.env_drift) ──────────────────────────
#
# A box's environment is fixed when it is created, so config adopted afterwards — an `[[inject]]`
# row, a `[box].env` entry, your computer's timezone — reaches it only through a recreate. The
# create path and the check share `_create_env` (+ the plugins' `box_args`), so the round trip
# "create, then check" must come back clean; each test below then moves ONE input.


def _created_env(fake) -> dict[str, str]:
    """The Config.Env the engine would hold for the box ``box.main("up")`` just created: each
    ``-e NAME=value``, a bare ``-e NAME`` copied from the create env, and what podman adds."""
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[-1]
    create_env = fake["envs"][fake["calls"].index(run)] or {}
    out = {"PATH": "/usr/bin", "HOME": "/root", "HOSTNAME": "ad202bf4c219", "container": "podman"}
    for value in _env_values(run):
        name, sep, val = value.partition("=")
        if sep:
            out[name] = val
        elif name in create_env:
            out[name] = create_env[name]
    return out


def _create_then_run(fake) -> None:
    """Create the box, then leave the fake engine reporting it running with that environment."""
    assert box.main("up") == 0
    created = _created_env(fake)
    fake["state"].update(running=True, exists=True, box_config_env=created, baked_env=created)
    fake["calls"].clear()


def _drift_line(out: str) -> str:
    lines = [ln for ln in out.splitlines() if "environment" in ln and ln.startswith("⚠")]
    assert len(lines) <= 1, lines  # one warning, however many names moved
    return lines[0] if lines else ""


def _routed(fake, monkeypatch, tmp_path):
    """The proxy routed, with a CA — the box every keyless/inject dummy needs."""
    fake["ctx"].env["FY_PROXY"] = "h:41001"
    monkeypatch.setattr(config, "proxy_enabled", lambda: True)
    ca = tmp_path / "mitm" / "mitmproxy-ca-cert.pem"
    ca.parent.mkdir()
    ca.write_text("CERT")
    monkeypatch.setenv("MITMPROXY_CA", str(ca))


_HAIKU = {"switch": "haiku", "host": "api.haiku.test", "box_env": {"HAIKU_API_KEY": "dummy-x"}}


def test_a_box_checked_against_the_config_it_was_created_from_has_no_drift(
    fake, monkeypatch, tmp_path, capsys
):
    # By construction: the check derives the environment from the same function the create path
    # emits, so a box nothing has moved under reads clean — with every source of box env in play.
    _routed(fake, monkeypatch, tmp_path)
    fake["ctx"].env.update(APP_PORT="3001", PG_PORT="5534")
    monkeypatch.setattr(config, "inject_specs", lambda: [_HAIKU])
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(box, "_capture_keyless", lambda: None)  # never the real ~/.codex
    _clock(monkeypatch, zone="Europe/London", locale="en_GB.UTF-8")
    fake["state"]["image_locales"] = ["en_GB.utf8"]
    _create_then_run(fake)
    capsys.readouterr()
    assert box.main("up") == 0
    assert _drift_line(capsys.readouterr().out) == ""
    assert not _find(fake["calls"], has=["run", "-d"])  # checked, never recreated


def test_a_plain_box_round_trip_has_no_drift(fake, capsys):
    # The fixture's defaults: no proxy, a `~` in [box].env (expanded against the box HOME the
    # `devbox_shell` mount records), and `[ports]` names the create env carries no value for —
    # which the engine then skips, so the check must not expect them either.
    _create_then_run(fake)
    capsys.readouterr()
    assert box.main("up") == 0
    assert _drift_line(capsys.readouterr().out) == ""


def test_up_names_an_inject_row_added_after_the_box_was_created(
    fake, monkeypatch, tmp_path, capsys
):
    # The case that went silent: a new `[[inject]]` row's dummy is baked only at create, so the
    # running box lacks it and the client never sends a header the proxy can rewrite.
    _routed(fake, monkeypatch, tmp_path)
    _create_then_run(fake)
    monkeypatch.setattr(config, "inject_specs", lambda: [_HAIKU])
    capsys.readouterr()
    assert box.main("up") == 0
    line = _drift_line(capsys.readouterr().out)
    assert "HAIKU_API_KEY: missing" in line
    assert "fy box recreate" in line
    assert "dummy-x" not in line  # names, never a credential slot's value


def test_up_names_a_removed_row_whose_dummy_the_box_still_holds(
    fake, monkeypatch, tmp_path, capsys
):
    # A stale dummy is not harmless: it shadows a real login made in the box (GH_TOKEN beats
    # `gh auth login`), so the row that is gone from the config is drift too.
    _routed(fake, monkeypatch, tmp_path)
    monkeypatch.setattr(config, "inject_specs", lambda: [_HAIKU])
    _create_then_run(fake)
    monkeypatch.setattr(config, "inject_specs", lambda: [])
    capsys.readouterr()
    assert box.main("up") == 0
    assert "HAIKU_API_KEY: no longer set" in _drift_line(capsys.readouterr().out)


def test_up_shows_the_timezone_it_had_and_the_one_it_would_get(fake, monkeypatch, capsys):
    # The clock is the one place the value IS the news (and holds nothing sensitive).
    _clock(monkeypatch, zone="Europe/London")
    _create_then_run(fake)
    _clock(monkeypatch, zone="Asia/Tokyo")
    capsys.readouterr()
    assert box.main("up") == 0
    line = _drift_line(capsys.readouterr().out)
    assert "TZ: Europe/London → Asia/Tokyo" in line
    assert "your computer's clock settings" in line  # not "the config": nothing was adopted
    assert "fy box recreate" in line


def test_a_box_env_pin_of_the_timezone_is_config_not_your_computers_clock(
    fake, monkeypatch, capsys
):
    # `[box].env` may pin TZ/LC_TIME over your computer's; a change to that pin is adopted config,
    # so it is drift like any other entry, not the clock warning.
    pinned = config.box_env()
    monkeypatch.setattr(config, "box_env", lambda: {**pinned, "TZ": "UTC"})
    _create_then_run(fake)
    monkeypatch.setattr(config, "box_env", lambda: {**pinned, "TZ": "Asia/Tokyo"})
    capsys.readouterr()
    assert box.main("up") == 0
    line = _drift_line(capsys.readouterr().out)
    assert "TZ: UTC → Asia/Tokyo" in line and "no longer matches the config" in line


def test_up_names_the_config_when_more_than_the_clock_moved(fake, monkeypatch, capsys):
    _clock(monkeypatch, zone="Europe/London")
    _create_then_run(fake)
    _clock(monkeypatch, zone="Asia/Tokyo")
    monkeypatch.setattr(config, "box_env", lambda: {"NEW_ONE": "1"})
    capsys.readouterr()
    assert box.main("up") == 0
    line = _drift_line(capsys.readouterr().out)  # still one line, every name in it
    assert "TZ: Europe/London → Asia/Tokyo" in line and "NEW_ONE: missing" in line
    assert "no longer matches the config" in line


def test_up_names_a_changed_box_env_entry_without_printing_values(fake, monkeypatch, capsys):
    _create_then_run(fake)
    monkeypatch.setattr(config, "box_env", lambda: {"UV_LINK_MODE": "hardlink", "NEW_ONE": "1"})
    capsys.readouterr()
    assert box.main("up") == 0
    line = _drift_line(capsys.readouterr().out)
    assert "UV_LINK_MODE: changed" in line and "hardlink" not in line
    assert "NEW_ONE: missing" in line
    assert "npm_config_store_dir: no longer set" in line  # dropped from [box].env


def test_up_leaves_what_the_image_and_the_engine_set_alone(fake, monkeypatch, capsys):
    # Only what foldyard set is foldyard's to judge: the image's own ENV and the engine's
    # additions (podman's container/HOME/HOSTNAME) are not "no longer set".
    _create_then_run(fake)
    fake["state"]["box_image_env"] = {"PATH": "/usr/bin", "LANG": "C.UTF-8"}
    fake["state"]["box_config_env"]["LANG"] = "C.UTF-8"
    capsys.readouterr()
    assert box.main("up") == 0
    assert _drift_line(capsys.readouterr().out) == ""


def test_a_moved_port_band_is_the_proxy_port_rows_alone(fake, monkeypatch, tmp_path, capsys):
    # One change, one warning: FY_PROXY_PORT/GCP_MINTER_PORT and the proxy URLs (which carry the
    # per-worktree port) all move with the band, and `_warn_stale_proxy_port` already says so.
    _routed(fake, monkeypatch, tmp_path)
    fake["ctx"].env.update(APP_PORT="3001")
    _create_then_run(fake)
    moved = {
        **fake["state"]["box_config_env"],
        "FY_PROXY_PORT": "8088",
        "GCP_MINTER_PORT": "8188",
        "HTTPS_PROXY": "http://h:8089",
        "APP_PORT": "3000",
    }
    fake["state"].update(box_config_env=moved, baked_env=moved)
    capsys.readouterr()
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "8088" in out  # the proxy-port row
    assert _drift_line(out) == ""


def test_a_worktree_added_since_the_box_was_created_is_no_drift(
    fake, monkeypatch, tmp_path, capsys, register_worktree
):
    # Every worktree's offset is baked in, so the set changes whenever one is added — no reason to
    # recreate this box. Its OWN offset moving is the proxy-port row's.
    _create_then_run(fake)
    main = fake["main"]
    register_worktree(main, "later", main.parent / "repo-worktrees" / "later")
    capsys.readouterr()
    assert box.main("up") == 0
    assert _drift_line(capsys.readouterr().out) == ""


def test_a_declared_claude_is_its_own_rows_alone(fake, monkeypatch, tmp_path, capsys):
    # [claude] added under a running box: its dedicated row says more than the env can (the
    # install and the volumes are create-time too), so the env line doesn't repeat its names.
    _routed(fake, monkeypatch, tmp_path)
    monkeypatch.setattr(config, "claude_enabled", lambda: False)
    _create_then_run(fake)
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    capsys.readouterr()
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "[claude] is declared" in out
    assert _drift_line(out) == ""


def test_a_dropped_claude_keyless_dummy_is_drift(fake, monkeypatch, tmp_path, capsys):
    # [claude] removed from the config: the box still carries the dummy it was created with.
    _routed(fake, monkeypatch, tmp_path)
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "claude_keyless", lambda: "oauth")
    monkeypatch.setattr(box, "_capture_keyless", lambda: None)
    _create_then_run(fake)
    monkeypatch.setattr(config, "claude_enabled", lambda: False)
    monkeypatch.setattr(config, "claude_keyless", lambda: "")
    capsys.readouterr()
    assert box.main("up") == 0
    assert "CLAUDE_CODE_OAUTH_TOKEN: no longer set" in _drift_line(capsys.readouterr().out)


def test_up_asks_the_boxs_image_for_its_locales_not_the_box(fake, monkeypatch, capsys):
    # The create asked the IMAGE (a throwaway `run --rm`), so the check asks it too: a box that
    # gained the locale since (a tools step, an agent's `localedef`) would otherwise read
    # "LC_TIME: missing" forever — the recreate it points at probes the image again and finds
    # nothing, so the warning would never clear.
    _clock(monkeypatch, locale="en_GB.UTF-8")
    _create_then_run(fake)  # the image lacks en_GB: created without LC_TIME
    fake["state"]["box_locales"] = ["en_GB.utf8"]
    capsys.readouterr()
    assert box.main("up") == 0
    assert _drift_line(capsys.readouterr().out) == ""
    assert not [c for c in fake["calls"] if c[1] == "exec" and "locale -a" in c[-1]]
    probes = _find(fake["calls"], has=["run", "--rm"])
    assert [c[3] for c in probes] == ["sha256:boximg"]  # the box's own image, by id


def test_up_shows_the_time_locale_it_had_and_the_one_it_would_get(fake, monkeypatch, capsys):
    _clock(monkeypatch, locale="en_GB.UTF-8")
    fake["state"]["image_locales"] = ["en_GB.utf8", "en_US.utf8"]
    _create_then_run(fake)
    _clock(monkeypatch, locale="en_US.UTF-8")
    capsys.readouterr()
    assert box.main("up") == 0
    assert "LC_TIME: en_GB.UTF-8 → en_US.UTF-8" in _drift_line(capsys.readouterr().out)


def test_up_leaves_the_time_locale_out_when_the_image_cannot_say(fake, monkeypatch, capsys):
    # A failed probe is "unknown", never "the image has no locales" — which would read a box
    # created WITH the locale as "LC_TIME: no longer set".
    _clock(monkeypatch, locale="en_GB.UTF-8")
    fake["state"]["image_locales"] = ["en_GB.utf8"]
    _create_then_run(fake)
    fake["state"]["image_probe_rc"] = 125
    capsys.readouterr()
    assert box.main("up") == 0
    assert _drift_line(capsys.readouterr().out) == ""


def test_up_bounds_every_engine_call_the_drift_check_makes(fake, monkeypatch, capsys):
    # A wedged engine (or a `locale` that hangs in the image) must not hang `fy box up`.
    _clock(monkeypatch, locale="en_GB.UTF-8")
    _create_then_run(fake)
    fake["timeouts"].clear()
    assert box.main("up") == 0
    drift_calls = [
        i
        for i, c in enumerate(fake["calls"])
        if "{{json .Config.Env}}" in " ".join(c) or c[1:3] == ["run", "--rm"]
    ]
    assert len(drift_calls) == 3  # the box, its image's env, its image's locales
    assert all(fake["timeouts"][i] for i in drift_calls)


def test_the_status_hint_never_runs_anything_in_the_box(fake, monkeypatch):
    # `fy mode`, `fy state` and every TUI refresh ask this: an exec there is an engine round trip
    # per call and, under the guest monitor, a stream of events nobody started. Without the
    # image's locales LC_TIME can't be judged, so it is left out rather than guessed.
    from foldyard import devmode

    _clock(monkeypatch, locale="en_GB.UTF-8")
    fake["state"]["image_locales"] = ["en_GB.utf8"]
    _create_then_run(fake)
    fake["state"].update(image_locales=[], box_locales=[])  # either probe would now say "gone"
    monkeypatch.setattr(config, "engine", lambda: "podman")
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    monkeypatch.setattr(devmode, "_engine_env", lambda: dict(fake["ctx"].env))
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": {}})
    monkeypatch.setattr(devmode, "derive_env", lambda mode: {})
    assert devmode._box_env_hint(project="tangible-podman") is None
    assert fake["calls"]  # it did read the box…
    assert not [c for c in fake["calls"] if c[1] in ("exec", "run")]  # …and ran nothing in one


def test_the_status_check_compares_a_pinned_time_locale(fake, monkeypatch):
    # An unpinned LC_TIME needs the image's locales, so the status path (no probe) leaves it out;
    # a `[box].env` pin is passed whatever the image has, so `fy state` judges it — as drift.
    from foldyard import devmode

    pinned = config.box_env()
    monkeypatch.setattr(config, "box_env", lambda: {**pinned, "LC_TIME": "en_GB.UTF-8"})
    _create_then_run(fake)
    monkeypatch.setattr(config, "box_env", lambda: {**pinned, "LC_TIME": "en_US.UTF-8"})
    monkeypatch.setattr(config, "engine", lambda: "podman")
    monkeypatch.setattr(devmode, "in_box", lambda: False)
    monkeypatch.setattr(devmode, "_engine_env", lambda: dict(fake["ctx"].env))
    monkeypatch.setattr(devmode, "read", lambda *a, **k: {"mode": {}})
    monkeypatch.setattr(devmode, "derive_env", lambda mode: {})
    drift = devmode._box_env_drift(project="tangible-podman")
    assert [(str(d), d.advisory) for d in drift] == [("LC_TIME: en_GB.UTF-8 → en_US.UTF-8", False)]


def test_the_drift_check_is_silent_when_the_box_cannot_be_read(fake, capsys):
    fake["state"]["running"] = True  # box_config_env None: the inspect fails
    assert box.main("up") == 0
    assert _drift_line(capsys.readouterr().out) == ""


# ── the comparison itself (pure) ──────────────────────────────────────────────────────


def test_env_pairs_reads_only_the_env_args():
    args = ["-v", "a:b", "-e", "A=1", "--label", "x=y", "-e", "B", "-e", "C=x=y"]
    assert box._env_pairs(args) == {"A": "1", "B": None, "C": "x=y"}


def test_compare_env_reports_missing_changed_and_stale_names():
    expected = {"A": "1", "B": "2", "TZ": "Asia/Tokyo", "P": None}
    baked = {"B": "3", "TZ": "Europe/London", "P": "anything", "OLD": "x", "IMG": "i"}
    got = box._compare_env(expected, baked, image_env={"IMG": "i"})
    assert [str(d) for d in got] == [
        "A: missing",
        "B: changed",
        "TZ: Europe/London → Asia/Tokyo",
        "OLD: no longer set",
    ]


def test_compare_env_marks_only_your_computers_clock_advisory():
    # TZ/LC_TIME move with your computer (you travelled): worth saying, never a broken box — so
    # they are the only names that don't count as drift for `fy state`.
    expected = {"TZ": "Asia/Tokyo", "LC_TIME": "en_US.UTF-8", "A": "1"}
    baked = {"TZ": "Europe/London", "LC_TIME": "en_GB.UTF-8"}
    got = box._compare_env(expected, baked, image_env={})
    assert {d.name: d.advisory for d in got} == {"TZ": True, "LC_TIME": True, "A": False}
    pinned = box._compare_env(expected, baked, image_env={}, advisory={"LC_TIME"})
    assert {d.name: d.advisory for d in pinned} == {"TZ": False, "LC_TIME": True, "A": False}


def test_compare_env_presence_only_and_ignored_names():
    expected = {"HTTPS_PROXY": "http://h:2", "FY_PROXY_PORT": "2", "X": "1"}
    baked = {"HTTPS_PROXY": "http://h:1", "FY_PROXY_PORT": "1", "X": "1", "SKIP": "s"}
    assert box._compare_env(expected, baked, image_env={}, ignore={"SKIP"}) == []


def test_compare_env_reports_an_image_name_the_box_overrode_and_no_longer_sets():
    # The image's own value is the image's; a different one in the box was set at create.
    baked = {"UV_LINK_MODE": "copy", "LANG": "C.UTF-8"}
    image = {"UV_LINK_MODE": "hardlink", "LANG": "C.UTF-8"}
    got = box._compare_env({}, baked, image_env=image)
    assert [str(d) for d in got] == ["UV_LINK_MODE: no longer set"]


def test_compare_env_without_the_image_env_names_nothing_stale():
    # Unknown image env (an unreadable image, or a check that couldn't derive every plugin's
    # names): "no longer set" would be a guess, so only missing/changed are reported.
    assert box._compare_env({"A": "1"}, {"A": "1", "OLD": "x"}, image_env=None) == []


# ── a keyless agent whose axis is still at rest ──────────────────────────────────────


@pytest.fixture
def keyless_posture(monkeypatch):
    """Declare keyless for either agent and pin the stored posture, over the REAL plugins.

    The axis exists only because `keyless` is set (`ClaudePlugin.axes` returns nothing without
    it), so the registry is built from the real plugins rather than stand-ins — a synthetic axis
    would not pin the coupling this warning is about."""
    from foldyard import devmode
    from foldyard.plugins import Registry, claude, codex

    def _wire(mode, *, claude_keyless="", codex_keyless=""):
        from conftest import GENERIC_TOML, make_config

        monkeypatch.setattr(config, "claude_keyless", lambda: claude_keyless)
        monkeypatch.setattr(config, "codex_keyless", lambda: codex_keyless)
        # An agent with no keyless is an undeclared one: a declared table without it is refused
        # (ADR-0008, amended 2026-11-18), which isn't what these tests are about.
        monkeypatch.setattr(config, "claude_enabled", lambda: bool(claude_keyless))
        monkeypatch.setattr(config, "codex_enabled", lambda: bool(codex_keyless))
        reg = Registry(
            [claude.ClaudePlugin(), codex.CodexPlugin()], config=make_config(GENERIC_TOML)
        )
        monkeypatch.setattr(devmode, "registry", lambda: reg)
        monkeypatch.setattr(devmode, "read", lambda apply_expiry=True: {"mode": mode})

    return _wire


def test_up_warns_when_a_keyless_agent_axis_is_still_off(fake, capsys, keyless_posture):
    # The step-2 papercut: [claude].keyless declared, box built fine, but nobody ran `fy mode
    # claude=on` — so the proxy injects nothing, the box keeps its dummy, and Claude 401s against
    # a box where everything else is right.
    keyless_posture({"claude": "off"}, claude_keyless="oauth")
    assert box.main("up") == 0
    err = capsys.readouterr().err
    assert "[claude].keyless" in err and "claude=off" in err
    assert "fy mode claude=on" in err and "fy tui" in err


def test_up_is_quiet_once_the_axis_is_armed(fake, capsys, keyless_posture):
    keyless_posture({"claude": "on"}, claude_keyless="oauth")
    assert box.main("up") == 0
    assert "[claude].keyless" not in capsys.readouterr().err


def test_up_refuses_a_bare_agent_table_without_naming_an_axis(
    fake, capsys, monkeypatch, keyless_posture
):
    # No keyless ⇒ no `claude` axis exists, so the refusal must not tell this user to run
    # `fy mode claude=on`: it names the line to add instead.
    keyless_posture({})
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    assert box.main("up") == 1
    err = capsys.readouterr().err
    assert "[claude] has no `keyless`" in err and "fy mode" not in err


def test_up_warns_per_agent_not_once_for_both(fake, capsys, keyless_posture):
    keyless_posture(
        {"claude": "off", "codex": "on"}, claude_keyless="oauth", codex_keyless="chatgpt"
    )
    assert box.main("up") == 0
    err = capsys.readouterr().err
    assert "[claude].keyless" in err
    assert "[codex].keyless" not in err  # codex is armed; only the one at rest speaks


def test_up_warns_about_a_resting_axis_even_when_the_box_is_already_up(
    fake, capsys, keyless_posture
):
    # Arming is host-side and needs no recreate, so an already-up box is exactly where this is
    # most likely to be the one thing still missing — it must not sit below the early return.
    keyless_posture({"claude": "off"}, claude_keyless="oauth")
    fake["state"]["running"] = True
    assert box.main("up") == 0
    assert "fy mode claude=on" in capsys.readouterr().err


# ── ADR-0033: transcripts bind out to the from-box; the to-box binds in read-only ─────────


@pytest.fixture
def lima_dirs(fake, monkeypatch, tmp_path):
    """The VM shares both of foldyard's directories (lima, vz or qemu)."""
    monkeypatch.setattr(box.machine, "from_box_mounted", lambda: True)
    monkeypatch.setattr(box.machine, "to_box_mounted", lambda: True)
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    monkeypatch.setattr(config, "codex_enabled", lambda: True)
    monkeypatch.setattr(box, "_capture_keyless", lambda: None)  # never the real ~/.codex
    (tmp_path / "state" / "from-box").mkdir(parents=True)
    (tmp_path / "state" / "to-box").mkdir(parents=True)
    return tmp_path / "state"


def test_up_binds_the_agents_transcripts_into_the_checkouts_from_box_slot(fake, lima_dirs):
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d"])[0]
    slot = lima_dirs / "from-box" / "main"
    assert f"{slot}/claude/projects:/home/vscode/.claude/projects" in run
    assert f"{slot}/codex/sessions:/home/vscode/.codex/sessions" in run
    assert (slot / "claude" / "projects").is_dir() and (slot / "codex" / "sessions").is_dir()
    assert f"FY_FROM_BOX={lima_dirs / 'from-box'}" in _env_values(run)
    # nothing bound out into the checkout any more
    assert not (fake["main"] / "dev-stack" / ".devbox-claude").exists()
    assert not any(".devbox-claude" in tok or ".devbox-codex" in tok for tok in run)


def test_up_binds_the_to_box_read_only_at_its_fixed_path(fake, lima_dirs):
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d"])[0]
    assert f"{lima_dirs / 'to-box'}:/run/foldyard/to-box:ro" in run
    assert f"FY_TO_BOX={lima_dirs / 'to-box'}" in _env_values(run)


def test_up_binds_no_to_box_where_the_vm_shares_none(fake, lima_dirs, monkeypatch):
    monkeypatch.setattr(box.machine, "to_box_mounted", lambda: False)  # krunkit, say
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d"])[0]
    assert not any("/run/foldyard/to-box" in tok for tok in run)
    assert not any(v.startswith("FY_TO_BOX=") for v in _env_values(run))


def test_a_worktrees_box_binds_its_own_slot(fake, lima_dirs, monkeypatch):
    monkeypatch.setattr(fake["ctx"], "worktree", "feat")
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d"])[0]
    slot = lima_dirs / "from-box" / "worktrees" / "feat"
    assert f"{slot}/claude/projects:/home/vscode/.claude/projects" in run


def test_a_worktree_name_no_slot_can_carry_keeps_the_legacy_bind_out(fake, lima_dirs, monkeypatch):
    monkeypatch.setattr(box.boxmounts, "claude_rel", lambda wt: (_ for _ in ()).throw(ValueError()))
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d"])[0]
    legacy = fake["main"] / "dev-stack" / ".devbox-claude" / "projects"
    assert f"{legacy}:/home/vscode/.claude/projects" in run
    # …but the VM still shares the from-box: in-box verify exempts it, and no recreate nag
    assert f"FY_FROM_BOX={lima_dirs / 'from-box'}" in _env_values(run)


def test_up_refuses_a_slot_the_box_planted_as_a_symlink(fake, lima_dirs, tmp_path):
    # Any box can plant `from-box/worktrees/<wt>` before that worktree's first `fy box up`; the
    # host's mkdir must not create directories wherever it points.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (lima_dirs / "from-box" / "main").symlink_to(elsewhere)
    with pytest.raises(OSError):
        box.main("up")
    assert list(elsewhere.iterdir()) == []
    assert not _find(fake["calls"], has=["run", "-d"])


def test_up_on_the_podman_backend_keeps_the_legacy_bind_out(fake, monkeypatch):
    monkeypatch.setattr(config, "claude_enabled", lambda: True)
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d"])[0]
    legacy = fake["main"] / "dev-stack" / ".devbox-claude" / "projects"
    assert f"{legacy}:/home/vscode/.claude/projects" in run
    assert not any(v.startswith(("FY_FROM_BOX=", "FY_TO_BOX=")) for v in _env_values(run))


def test_up_moves_the_legacy_transcripts_into_the_slot_before_the_box_starts(
    fake, lima_dirs, capsys, monkeypatch
):
    from foldyard import transcripts

    legacy = fake["main"] / "dev-stack" / ".devbox-claude" / "projects"
    codex_legacy = fake["main"] / "dev-stack" / ".devbox-codex" / "sessions"
    own = transcripts.claude_project_dir(str(fake["main"]))
    (legacy / own).mkdir(parents=True)
    (legacy / own / "s.jsonl").write_text("{}")
    (codex_legacy / "2026/10/01").mkdir(parents=True)
    (codex_legacy / "2026/10/01/rollout.jsonl").write_text("{}")
    seen: list[bool] = []  # was the slot filled by the time the box was created?
    slot = lima_dirs / "from-box" / "main"
    real_run = box.subprocess.run

    def run(cmd, *a, **kw):
        if "run" in cmd and "-d" in cmd:
            seen.append((slot / "claude/projects" / own / "s.jsonl").exists())
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(box.subprocess, "run", run)
    assert box.main("up") == 0
    assert seen == [True]
    assert (slot / "codex/sessions/2026/10/01/rollout.jsonl").exists()
    assert not (fake["main"] / "dev-stack" / ".devbox-claude").exists()
    assert not (fake["main"] / "dev-stack" / ".devbox-codex").exists()
    assert "moved out of the checkout" in capsys.readouterr().out


def test_an_override_keeps_the_legacy_transcripts_archived_in_place(
    fake, lima_dirs, capsys, monkeypatch, tmp_path
):
    from foldyard import transcripts

    monkeypatch.setenv("DEVBOX_TRANSCRIPTS", str(tmp_path / "mine"))
    legacy = fake["main"] / "dev-stack" / ".devbox-claude" / "projects"
    own = transcripts.claude_project_dir(str(fake["main"]))
    (legacy / own).mkdir(parents=True)
    (legacy / own / "s.jsonl").write_text("{}")
    assert box.main("up") == 0
    assert (legacy / own / "s.jsonl").exists()  # the box binds the override, not the slot
    assert "can be deleted" in capsys.readouterr().out


def test_up_nags_when_a_running_box_still_binds_into_the_checkout(fake, lima_dirs, capsys):
    fake["state"]["running"] = True
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "predates foldyard's to-box and from-box" in out and "fy box recreate" in out
    assert "binds its transcripts into the checkout" in out
    fake["state"]["baked_env"]["FY_FROM_BOX"] = str(lima_dirs / "from-box")
    assert box.main("up") == 0
    assert "predates foldyard's to-box" not in capsys.readouterr().out


def test_the_nag_for_a_box_with_no_agents_names_only_the_to_box(
    fake, lima_dirs, capsys, monkeypatch
):
    monkeypatch.setattr(config, "claude_enabled", lambda: False)
    monkeypatch.setattr(config, "codex_enabled", lambda: False)
    fake["state"]["running"] = True
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "has no /run/foldyard/to-box." in out and "transcripts" not in out


def test_no_nag_on_the_podman_backend(fake, capsys):
    fake["state"]["running"] = True
    assert box.main("up") == 0
    assert "predates foldyard's to-box" not in capsys.readouterr().out


# ── masks over OTHER checkouts' dependency dirs (#91) ────────────────────────────────


def _masked(fake, monkeypatch, *, mounts=None, volume_exists=True):
    """Wrap the golden engine: the note volume's inspect answers ``volume_exists``, the running
    box's ``{{json .Mounts}}`` answers ``mounts`` (None → the inspect fails), and each call's env
    and stdin are recorded."""
    monkeypatch.setenv("FOLDYARD_PROJECT_PREFIX", "tangible-podman")
    inner = box.subprocess.run
    seen: list[tuple[list[str], dict | None, str | None]] = []

    def run(cmd, **kw):
        seen.append((cmd, kw.get("env"), kw.get("input")))
        if cmd[1:3] == ["volume", "inspect"]:
            fake["calls"].append(cmd)
            return _Proc(0 if volume_exists else 1)
        if cmd[1] == "inspect" and cmd[-1] == "{{json .Mounts}}":
            fake["calls"].append(cmd)
            return _Proc(0, json.dumps(mounts) + "\n") if mounts is not None else _Proc(1)
        return inner(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", run)
    return seen


def _mask_args(run: list[str]) -> list[str]:
    return [run[i + 1] for i, tok in enumerate(run) if tok == "-v" and "elsewhere" in run[i + 1]]


def _filler(calls: list[list[str]]) -> list[str]:
    (filler,) = [c for c in calls if "tangible-podman-elsewhere:/fy-note" in c]
    return filler


def test_up_main_box_masks_each_registered_worktrees_dirs_read_only(
    fake, monkeypatch, register_worktree
):
    main = fake["main"]
    wt_root = config.worktrees_root(main)
    for name in ("a", "b"):
        register_worktree(main, name, wt_root / name)
    seen = _masked(fake, monkeypatch, volume_exists=False)
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    assert _mask_args(run) == [
        f"tangible-podman-elsewhere:{wt_root}/a/data/.venv:ro",
        f"tangible-podman-elsewhere:{wt_root}/a/platform/node_modules:ro",
        f"tangible-podman-elsewhere:{wt_root}/b/data/.venv:ro",
        f"tangible-podman-elsewhere:{wt_root}/b/platform/node_modules:ro",
    ]
    # Its own checkout keeps its real per-box shadow volumes, unchanged.
    assert f"tangible-podman-devbox-shadow-data--venv:{main}/data/.venv" in run
    # The note volume: created when missing, then filled by a throwaway container BEFORE the box.
    calls = fake["calls"]
    create = calls.index(["podman", "volume", "create", "tangible-podman-elsewhere"])
    filler = _filler(calls)
    assert create < calls.index(filler) < calls.index(run)
    assert filler[1:3] == ["run", "--rm"]
    assert filler[filler.index("--network") + 1] == "none"
    assert filler[filler.index("--user") + 1] == "0"  # a fresh volume's root is root's
    assert filler[filler.index("--cap-drop") + 1] == "ALL"  # root that owns the files, no more
    (note,) = [stdin for cmd, _, stdin in seen if cmd is filler]
    assert note is not None and "WORKTREE=<name> fy box exec '<command>'" in note


def test_up_worktree_box_masks_main_and_its_siblings_not_itself(
    fake, monkeypatch, register_worktree
):
    main = fake["main"]
    wt_root = config.worktrees_root(main)
    for name in ("a", "b"):
        register_worktree(main, name, wt_root / name)
    ctx = fake["ctx"]
    ctx.worktree, ctx.project = "a", "tangible-podman-a"
    ctx.env["FOLDYARD_CHECKOUT"] = str(wt_root / "a")
    _masked(fake, monkeypatch)
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    masks = _mask_args(run)
    assert f"tangible-podman-elsewhere:{main}/data/.venv:ro" in masks
    assert f"tangible-podman-elsewhere:{wt_root}/b/platform/node_modules:ro" in masks
    assert len(masks) == 4 and not [a for a in masks if f"{wt_root}/a/" in a]
    # its own dirs: the worktree box's own shadow volumes, as before
    assert f"tangible-podman-a-devbox-shadow-data--venv:{wt_root}/a/data/.venv" in run
    # an existing note volume is reused (no create), and still refilled for this foldyard
    assert not _find(fake["calls"], has=["volume", "create"])
    assert _filler(fake["calls"])


def test_up_with_no_other_checkout_touches_no_note_volume(fake, monkeypatch):
    _masked(fake, monkeypatch)
    assert box.main("up") == 0
    assert not [c for c in fake["calls"] if "elsewhere" in " ".join(c)]


def test_up_says_which_dirs_it_could_not_mask(fake, monkeypatch, register_worktree, capsys):
    wt_root = config.worktrees_root(fake["main"])
    register_worktree(fake["main"], "x:y", wt_root / "x:y")
    _masked(fake, monkeypatch)
    assert box.main("up") == 0
    run = _find(fake["calls"], has=["run", "-d", "sleep"])[0]
    # No mount names it (its offset in FY_WORKTREE_OFFSETS is an env value, which a colon can't break)
    assert not [
        a
        for a in run
        if "x:y" in a and not a.startswith(("FY_WORKTREE_OFFSETS=", "FY_WORKTREE_PORTS="))
    ]
    out = capsys.readouterr().out
    assert f"{wt_root}/x:y/data/.venv" in out and "not masked" in out


def test_up_masks_even_when_the_note_cannot_be_written(
    fake, monkeypatch, register_worktree, capsys
):
    # The mask is the protection; the note only explains it. A failed fill still masks.
    wt_root = config.worktrees_root(fake["main"])
    register_worktree(fake["main"], "a", wt_root / "a")
    _masked(fake, monkeypatch)
    inner = box.subprocess.run

    def failing_fill(cmd, **kw):
        if any("/fy-note" in tok for tok in cmd):
            fake["calls"].append(cmd)
            return _Proc(1, "", "boom")
        return inner(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", failing_fill)
    assert box.main("up") == 0
    assert _mask_args(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert "note" in capsys.readouterr().out


def test_a_wedged_note_filler_costs_the_note_never_box_up(
    fake, monkeypatch, register_worktree, capsys
):
    wt_root = config.worktrees_root(fake["main"])
    register_worktree(fake["main"], "a", wt_root / "a")
    _masked(fake, monkeypatch)
    inner = box.subprocess.run
    timeouts: list[float | None] = []

    def hanging_fill(cmd, **kw):
        if any("/fy-note" in tok for tok in cmd):
            fake["calls"].append(cmd)
            timeouts.append(kw.get("timeout"))
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout") or 0)
        return inner(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", hanging_fill)
    assert box.main("up") == 0
    assert timeouts == [box._DRIFT_TIMEOUT_S]  # bounded
    assert _mask_args(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert "note" in capsys.readouterr().out


def test_up_does_not_mask_when_the_note_volume_cannot_be_created(
    fake, monkeypatch, register_worktree, capsys
):
    wt_root = config.worktrees_root(fake["main"])
    register_worktree(fake["main"], "a", wt_root / "a")
    _masked(fake, monkeypatch, volume_exists=False)
    inner = box.subprocess.run

    def failing_create(cmd, **kw):
        if cmd[1:3] == ["volume", "create"]:
            fake["calls"].append(cmd)
            return _Proc(1, "", "no space")
        return inner(cmd, **kw)

    monkeypatch.setattr(box.subprocess, "run", failing_create)
    assert box.main("up") == 0
    assert not _mask_args(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    assert "not masked" in capsys.readouterr().out


def test_up_under_gvisor_masks_too_and_fills_the_note_off_the_runsc_endpoint(
    fake, monkeypatch, register_worktree
):
    uri = _gvisor(fake, monkeypatch)
    wt_root = config.worktrees_root(fake["main"])
    register_worktree(fake["main"], "a", wt_root / "a")
    seen = _masked(fake, monkeypatch)
    assert box.main("up") == 0
    assert _mask_args(_find(fake["calls"], has=["run", "-d", "sleep"])[0])
    # The filler is foldyard's own throwaway on the stack env, like the image probe: only the
    # box's create goes through the runsc socket (both share the VM's one store).
    filler = _filler(fake["calls"])
    (env,) = [e for cmd, e, _ in seen if cmd is filler]
    assert env is not None and env.get("CONTAINER_HOST") != uri


def _box_mounts(*dests: str, name: str = "tangible-podman-elsewhere") -> list[dict]:
    return [{"Type": "volume", "Name": name, "Destination": d, "RW": False} for d in dests]


def test_up_already_up_names_worktrees_its_box_does_not_mask(
    fake, monkeypatch, register_worktree, capsys
):
    main = fake["main"]
    wt_root = config.worktrees_root(main)
    register_worktree(main, "a", wt_root / "a")
    register_worktree(main, "late", wt_root / "late")
    mounts = _box_mounts(f"{wt_root}/a/data/.venv", f"{wt_root}/a/platform/node_modules")
    mounts += _box_mounts(f"{main}/data/.venv", f"{main}/platform/node_modules", name="own")
    fake["state"]["running"] = True
    _masked(fake, monkeypatch, mounts=mounts)
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert f"{wt_root}/late/data/.venv" in out and f"{wt_root}/a/" not in out
    assert "fy box recreate" in out


def test_up_already_up_in_a_box_tells_an_unregistered_checkout_from_a_late_one(
    fake, monkeypatch, register_worktree, capsys
):
    # In a box the registry is what the host baked in at create: `stray` (a plain `git worktree
    # add`) was never registered, so the fix is registering it, not "added after it was created".
    main = fake["main"]
    wt_root = config.worktrees_root(main)
    register_worktree(main, "a", wt_root / "a")
    (wt_root / "stray").mkdir(parents=True)
    (wt_root / "stray" / ".git").write_text("gitdir: x\n")
    monkeypatch.setattr(config, "in_box", lambda: True)
    monkeypatch.setenv(crossmask.SNAPSHOT_ENV, '{"a": 1}')
    mounts = _box_mounts(f"{wt_root}/a/data/.venv", f"{wt_root}/a/platform/node_modules")
    mounts += _box_mounts(f"{main}/data/.venv", f"{main}/platform/node_modules", name="own")
    fake["state"]["running"] = True
    _masked(fake, monkeypatch, mounts=mounts)
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert f"{wt_root}/stray/data/.venv" in out and "`fy worktree add stray`" in out
    assert "added after" not in out and f"{wt_root}/a/" not in out


def test_up_already_up_says_when_its_own_dirs_are_not_shadowed(fake, monkeypatch, capsys):
    main = fake["main"]
    fake["state"]["running"] = True
    _masked(fake, monkeypatch, mounts=_box_mounts(f"{main}/data/.venv", name="own"))
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "platform/node_modules" in out and "fy box recreate" in out


def test_up_already_up_is_quiet_when_the_mounts_cannot_be_read(fake, monkeypatch, capsys):
    fake["state"]["running"] = True
    _masked(fake, monkeypatch, mounts=None)
    assert box.main("up") == 0
    assert "shadow" not in capsys.readouterr().out


# ── masks added to a box that is already running (crossinject) ────────────────────────


def _late_box(fake, monkeypatch, register_worktree):
    """main's box running, masking a's dirs but created before `late` was registered."""
    main = fake["main"]
    wt_root = config.worktrees_root(main)
    register_worktree(main, "a", wt_root / "a")
    register_worktree(main, "late", wt_root / "late")
    mounts = _box_mounts(f"{wt_root}/a/data/.venv", f"{wt_root}/a/platform/node_modules")
    mounts += _box_mounts(f"{main}/data/.venv", f"{main}/platform/node_modules", name="own")
    fake["state"]["running"] = True
    _masked(fake, monkeypatch, mounts=mounts)
    late = [
        crossmask.Mask("late", f"{wt_root}/late/data/.venv"),
        crossmask.Mask("late", f"{wt_root}/late/platform/node_modules"),
    ]
    return main, wt_root, late


def test_up_already_up_masks_a_late_worktree_in_the_running_box(
    fake, monkeypatch, register_worktree, capsys
):
    main, wt_root, late = _late_box(fake, monkeypatch, register_worktree)
    asked: list[tuple] = []

    def inject(engine, box_name, env, masks, *, main, wt_root, ensure_note):
        asked.append((box_name, list(masks), main, wt_root))
        return crossinject.Injected(list(masks), [], "")

    monkeypatch.setattr(crossinject, "inject", inject)
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert asked == [("tangible-podman-devbox", late, main, wt_root)]
    assert "✓ masked 'late' in tangible-podman-devbox without recreating it" in out
    assert "doesn't mask" not in out  # nothing left to nag about
    assert not _find(fake["calls"], has=["rm", "-f"])  # never recreated


def test_up_already_up_names_what_it_could_not_mask_and_why(
    fake, monkeypatch, register_worktree, capsys
):
    _, wt_root, _ = _late_box(fake, monkeypatch, register_worktree)

    def inject(engine, box_name, env, masks, **kw):
        masks = list(masks)
        return crossinject.Injected(
            [masks[0]], [(masks[1], "a symlink on the path (refused, never followed)")], ""
        )

    monkeypatch.setattr(crossinject, "inject", inject)
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert "✓ masked" not in out  # 'late' is only half masked: no claim it is
    assert f"{wt_root}/late/platform/node_modules" in out
    assert f"{wt_root}/late/data/.venv" not in out
    assert "not while it runs: a symlink on the path" in out and "fy box recreate" in out


def test_up_already_up_falls_back_to_the_recreate_when_it_cannot_inject(
    fake, monkeypatch, register_worktree, capsys
):
    # In the hermetic suite there's no ssh route into a VM: the real crossinject refuses, and the
    # nag is today's, with the reason.
    _, wt_root, _ = _late_box(fake, monkeypatch, register_worktree)
    assert box.main("up") == 0
    out = capsys.readouterr().out
    assert f"{wt_root}/late/data/.venv" in out and "no ssh route into the VM" in out
    assert "fy box recreate" in out


def test_mask_gaps_believes_the_kernel_over_the_engines_record(
    fake, monkeypatch, register_worktree
):
    # `inspect` lists only create-time mounts: an injected mask is absent from it, and a recorded
    # one may be gone (its dir removed). What `check` reads in the VM wins when it can be read.
    main, wt_root, late = _late_box(fake, monkeypatch, register_worktree)
    a = f"{wt_root}/a/data/.venv"
    seen: list[dict] = []

    def check(engine, box_name, env, paths, *, timeout, mine):
        seen.append({"paths": list(paths), "timeout": timeout, "mine": mine})
        return {late[0].path, late[1].path, f"{wt_root}/a/platform/node_modules"}

    monkeypatch.setattr(crossinject, "check", check)
    gaps = box._mask_gaps(
        "podman", "tangible-podman-devbox", {}, checkout=str(main), main=main, timeout=7
    )
    assert gaps is not None
    assert gaps.others == [crossmask.Mask("a", a)]
    assert seen[0]["timeout"] == 7 and seen[0]["mine"] is False
    assert set(seen[0]["paths"]) == {
        a,
        f"{wt_root}/a/platform/node_modules",
        *(m.path for m in late),
    }


def test_mask_gaps_in_a_box_reads_its_own_box_only(fake, monkeypatch, register_worktree):
    # A box can read only its own mount table: the box created for the checkout it was baked with.
    main, wt_root, _ = _late_box(fake, monkeypatch, register_worktree)
    monkeypatch.setenv("FOLDYARD_CHECKOUT", str(main))
    seen: list[bool] = []

    def record(*a, mine, **k):
        seen.append(mine)
        return None

    monkeypatch.setattr(crossinject, "check", record)
    box._mask_gaps("podman", "x", {}, checkout=str(main), main=main)
    box._mask_gaps("podman", "x", {}, checkout=str(wt_root / "a"), main=main)
    assert seen == [True, False]


def test_exec_from_inside_a_box_says_where_to_start_the_missing_box(fake, monkeypatch, capsys):
    # `WORKTREE=a fy box exec …` from main's box, with a's box down: `fy box up` can't run in a
    # box, so the hint says where it does.
    monkeypatch.setattr(config, "in_box", lambda: True)
    fake["ctx"].worktree = "a"
    assert box.main("exec", ["pnpm install"]) == 1
    err = capsys.readouterr().err
    assert "WORKTREE=a fy box up" in err and "on your computer" in err


def test_box_restart_is_an_alias_of_recreate(monkeypatch):
    from typer.testing import CliRunner

    from foldyard import cli

    seen: list = []
    monkeypatch.setattr(config, "in_box", lambda: True)  # the root callback's host gates stand down
    monkeypatch.setattr(box, "main", lambda cmd, args=None: seen.append((cmd, args)) or 0)
    for verb in ("recreate", "restart"):
        result = CliRunner().invoke(cli.app, ["box", verb, "--yes"])
        assert result.exit_code == 0, result.output
    assert seen == [("recreate", ["--yes"])] * 2
    shown = CliRunner().invoke(cli.app, ["box", "--help"]).output
    assert "recreate" in shown and "restart" not in shown


# ── [box].git_hooks: the checkout's hooks, run by git in the box only ────────────────────────


@pytest.mark.parametrize(
    ("raw", "want"),
    [(None, ""), ("", ""), (".githooks", ".githooks"), ("tools/hooks/", "tools/hooks")],
)
def test_box_git_hooks_reads_a_dir_in_the_checkout(monkeypatch, raw, want):
    monkeypatch.setattr(config, "_box_table", lambda: {} if raw is None else {"git_hooks": raw})
    assert config.box_git_hooks() == want


@pytest.mark.parametrize(
    "raw", ["/etc/hooks", "../elsewhere", "a/../../b", "./hooks", "-c", "a b", "$HOME", 3, [".g"]]
)
def test_box_git_hooks_refuses_what_leaves_the_checkout(monkeypatch, raw):
    monkeypatch.setattr(config, "_box_table", lambda: {"git_hooks": raw})
    with pytest.raises(SystemExit, match=r"\[box\]\.git_hooks"):
        config.box_git_hooks()


def test_bootstrap_sets_the_hooks_dir_only_when_asked(monkeypatch):
    monkeypatch.setattr(
        box, "_foldyard_install_subst", lambda c, h: {"fy_wheel": "", "fy_version": ""}
    )
    monkeypatch.setattr(box.config, "box_tools", lambda: [])
    monkeypatch.setattr(box.config, "box_bootstrap", lambda: "")
    monkeypatch.setattr(box, "registry", lambda: _StubRegistry([]))
    monkeypatch.setattr(box.config, "box_git_hooks", lambda: "")
    assert "gitconfig-foldyard-hooks" not in box._bootstrap_script("/repo", "dev-stack", {})
    monkeypatch.setattr(box.config, "box_git_hooks", lambda: ".githooks")
    script = box._bootstrap_script("/repo", "dev-stack", {})
    step = box._git_hooks_step("/repo")
    assert step is not None and box._step_line(*step) in script
    # Before the install steps: anything a later step commits already runs the repo's hooks.
    assert script.index(box._step_line(*step)) < script.index("run_step 'foldyard CLI'")


@pytest.mark.spawns("bash")  # the real script under bash and git, against a throwaway HOME
def test_git_hooks_script_scopes_the_hooks_to_this_checkout_and_its_worktrees(tmp_path):
    # `repo[1]` is a glob for `repo1` as git reads a gitdir: pattern: the escape keeps the hooks
    # on the checkout, and off the other repo the bare pattern would match instead.
    repo, other, wt = tmp_path / "repo[1]", tmp_path / "repo1", tmp_path / "wt"
    for r in (repo, other):
        subprocess.run(["git", "init", "-q", str(r)], check=True)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
    }
    (tmp_path / "home").mkdir()
    git = functools.partial(subprocess.run, env=env, capture_output=True, text=True)
    git(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "c"], check=True)
    git(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)

    def hooks_path(where) -> str:
        return git(["git", "-C", str(where), "config", "--get", "core.hooksPath"]).stdout.strip()

    script = box._git_hooks_script(str(repo), ".githooks")
    for _ in range(2):  # idempotent: `fy box up` re-applies it to a running box
        out = git(["bash", "-c", script])
        assert out.returncode == 0, out.stderr
    assert hooks_path(repo) == ".githooks"
    assert hooks_path(wt) == ".githooks"  # a worktree's git dir is under <common>/worktrees/
    assert hooks_path(other) == ""  # another repo in the box keeps its own hooks
    assert "hooksPath" not in (repo / ".git" / "config").read_text()  # git on your computer

    # The repo's own .git/config wins over a global include: say so, with its own status.
    git(["git", "-C", str(repo), "config", "core.hooksPath", "elsewhere"], check=True)
    out = git(["bash", "-c", script])
    assert out.returncode == 3 and "wins over [box].git_hooks" in out.stderr


@pytest.mark.parametrize(
    ("rc", "why"), [(0, None), (3, "wins over [box].git_hooks"), (1, "couldn't write")]
)
def test_ensure_git_hooks_reapplies_in_a_running_box(monkeypatch, rc, why):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, rc)

    monkeypatch.setattr(box.subprocess, "run", run)
    monkeypatch.setattr(box.config, "box_git_hooks", lambda: ".githooks")
    got = box.ensure_git_hooks("podman", "fy-box", {}, "/repo")
    assert calls and calls[0][:5] == ["podman", "exec", "fy-box", "bash", "-lc"]
    if why is None:
        assert got is None
    else:
        assert got is not None and why in got


@pytest.mark.parametrize(("rc", "why"), [(0, None), (1, "may still run hooks")])
def test_ensure_git_hooks_takes_the_hooks_off_when_unset(monkeypatch, rc, why):
    # Cleared after a box had it: foldyard's include file goes, so git there is back to its own
    # .git/hooks without a recreate. Only that file, and nothing the box says is acted on — a
    # removal that failed is said, in foldyard's words, rather than passed off as done.
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, rc)

    monkeypatch.setattr(box.subprocess, "run", run)
    monkeypatch.setattr(box.config, "box_git_hooks", lambda: "")
    got = box.ensure_git_hooks("podman", "fy-box", {}, "/repo")
    assert got is None if why is None else (got is not None and why in got)
    assert calls == [
        ["podman", "exec", "fy-box", "bash", "-lc", f'rm -f "{box._GIT_HOOKS_INCLUDE}"']
    ]


@pytest.mark.spawns("bash")
def test_clearing_git_hooks_puts_git_back_on_its_own_hooks(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (tmp_path / "home").mkdir()
    env = {**os.environ, "HOME": str(tmp_path / "home")}
    env["GIT_CONFIG_GLOBAL"] = str(tmp_path / "gitconfig")
    git = functools.partial(subprocess.run, env=env, capture_output=True, text=True)
    assert git(["bash", "-c", box._git_hooks_script(str(repo), ".githooks")]).returncode == 0
    include = tmp_path / "home" / box._GIT_HOOKS_INCLUDE.removeprefix("$HOME/")
    include.unlink()  # what the unset path's `rm -f` does (rm isn't on the suite's PATH)
    got = git(["git", "-C", str(repo), "config", "--get", "core.hooksPath"])
    assert got.returncode == 1 and got.stdout == ""  # unset, and the include left is no error


@pytest.mark.parametrize("cmd", ["up", "recreate"])
def test_a_bad_git_hooks_is_refused_before_the_old_box_goes(fake, monkeypatch, capsys, cmd):
    # The bootstrap reads it after `_up` has removed the old box and created the new one: refused
    # only there, the new box would be left without any of its setup.
    monkeypatch.setattr(box.config, "_box_table", lambda: {"git_hooks": "../elsewhere"})
    assert box.main(cmd) == 1
    assert fake["calls"] == []
    assert "[box].git_hooks" in capsys.readouterr().err


def test_a_failed_notes_reason_reaches_you_inert(tmp_path, monkeypatch, capsys):
    # The filler runs the project's own box image: what it prints on failure is the box's.
    def run(cmd, **kw):
        if cmd[1] == "run":
            return subprocess.CompletedProcess(cmd, 1, "", "\x1b]52;c;ZXZpbA==\x07\x1b[2Jdenied")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(box.subprocess, "run", run)
    assert box._ensure_note("podman", "img", {}, tmp_path, tmp_path) is True
    out = capsys.readouterr().out
    assert "couldn't write the note" in out and "denied" in out and "\x1b" not in out
