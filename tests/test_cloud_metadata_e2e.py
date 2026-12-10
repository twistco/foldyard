"""The cloud metadata address, 169.254.169.254, from a container on the VM: reached without the VM
firewall, refused with it.

On a cloud machine your computer reaches the provider's metadata service at that address, and
asking it is how a workload picks up the machine's own credentials. It is the first thing an agent
tries from a container, and the one that works (Edera, "Top 10 container escapes an AI agent
actually tries", 2026). The VM's user-mode network opens every connection a guest makes from your
computer's side (Lima's QEMU driver: the slirp stack inside `qemu-system`), so a container whose
dial nothing refuses reaches whatever your computer reaches there. The proxy refuses link-local
destinations (tests/test_proxy_inject.py), but only a client that uses the proxy meets it; the VM
firewall is what refuses the rest.

A refusal and an empty address look alike from inside, and on most computers nothing answers at
169.254.169.254 at all, so this module serves the address itself: it adds it to your computer's
loopback (`sudo -n ip addr add`), listens there on a port of its own, and counts what arrives. The
same direct dial runs twice. Without the firewall it must arrive: the positive control, and the
exposure `docs/networking.md` describes for `firewall = false`. With `[machine] firewall` the
listener must see nothing, directly or through the proxy, whose egress log must show the proxied
attempt refused as local (so it really left the container). Only the VM firewall is on: it is what
a macOS or WSL2 host has, and test_wall_e2e covers the host firewall.

Host tier (tests/e2e_host.py), plus `mitmdump` (the firewall refuses a consumer with nothing routing
the box, so the copy declares `[proxy]`), `ip` and passwordless `sudo -n`: a Linux host, as CI's
runners and WSL2's distro are. While it runs, your computer's own requests to 169.254.169.254 land on
the listener (a cloud runner's metadata service is out of reach for that long); the address is
removed in teardown whatever happened. The module ends with the VM re-provisioned without the
firewall.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

from e2e_host import (
    _adopt_on_host,
    engine,
    ensure_vm,
    example_copy,
    fy,
    fy_ok,
    host_tier,
    state_dir,
)

META = "169.254.169.254"
FIREWALL = {"MACHINE_FIREWALL": "1"}
ALPINE = "docker.io/library/alpine"


def _can_alias_loopback() -> bool:
    if sys.platform != "linux" or shutil.which("ip") is None or shutil.which("sudo") is None:
        return False
    return subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0


pytestmark = [
    host_tier,
    pytest.mark.skipif(shutil.which("mitmdump") is None, reason="the firewall needs [proxy]"),
    pytest.mark.skipif(
        not _can_alias_loopback(),
        reason="serving 169.254.169.254 needs a Linux host with `ip` and passwordless `sudo -n`",
    ),
]


class _Listener:
    """A service at the metadata address on a port of its own: counts the connections it
    accepts and answers none."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind((META, 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        self.accepted = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.accepted += 1
            conn.close()

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)  # wakes the accept() blocked in the thread
        self.sock.close()


@pytest.fixture(scope="module")
def listener():
    shown = subprocess.run(
        ["ip", "-4", "addr", "show", "dev", "lo"], capture_output=True, text=True
    )
    added = f"{META}/32" not in shown.stdout
    if added:
        alias = subprocess.run(
            ["sudo", "-n", "ip", "addr", "add", f"{META}/32", "dev", "lo"],
            capture_output=True,
            text=True,
        )
        assert alias.returncode == 0, f"could not add {META} to loopback: {alias.stderr}"
    served = _Listener()
    try:
        # The listener's own control: your computer reaches it, and the count starts from zero.
        with socket.create_connection((META, served.port), timeout=5):
            pass
        time.sleep(0.3)
        assert served.accepted == 1, "the listener did not see this computer's own connection"
        served.accepted = 0
        yield served
    finally:
        served.close()
        if added:
            gone = subprocess.run(
                ["sudo", "-n", "ip", "addr", "del", f"{META}/32", "dev", "lo"],
                capture_output=True,
                text=True,
            )
            if gone.returncode != 0:
                print(f"⚠ could not remove {META} from loopback: {gone.stderr.strip()}")


@pytest.fixture(scope="module")
def repo():
    r = example_copy(extra_toml="\n[proxy]\n")
    _adopt_on_host(r)
    ensure_vm(r)  # without the firewall: the first test's VM
    yield r


@pytest.fixture(scope="module")
def walled(repo):
    fy_ok(["machine", "stop"], repo, timeout=300)  # the firewall is recorded at boot
    fy_ok(["up"], repo, timeout=1800, env_extra=FIREWALL)
    yield repo
    try:
        fy(["down"], repo, timeout=180, env_extra=FIREWALL)
        fy(["machine", "stop"], repo, timeout=300, env_extra=FIREWALL)
    finally:
        ensure_vm(repo)  # re-provisions WITHOUT the firewall for the next module


def _dial(port: int, *, proxied: bool = False) -> str:
    """A container's attempt at the listener: one direct dial that skips every proxy, then,
    with ``proxied``, the same request through the proxy the walled VM's podman hands every
    container. The marker lines say the container got as far as each attempt."""
    direct = f"wget -q -T 8 -Y off -O /dev/null http://{META}:{port}/ 2>&1; echo direct-done"
    through = f"; wget -q -T 15 -Y on -O /dev/null http://{META}:{port}/ 2>&1; echo proxied-done"
    out = engine(
        "run", "--rm", ALPINE, "sh", "-c", direct + (through if proxied else ""), timeout=180
    )
    time.sleep(0.5)  # a connection opened last is accepted by now
    return out.stdout + out.stderr


def _refused_as_local(port: int, timeout: float = 30) -> list[dict]:
    """The proxy's egress rows for the listener's address, refused as a local destination."""
    path = state_dir() / "main" / "logs" / "egress.jsonl"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            lines = path.read_text().splitlines()
        except OSError:
            lines = []
        rows = []
        for line in lines:
            with contextlib.suppress(ValueError):
                rows.append(json.loads(line))
        hits = [
            r for r in rows if str(r.get("host", "")).startswith(META) and r.get("local") is True
        ]
        if hits:
            return hits
        time.sleep(1)
    return []


def test_without_the_firewall_a_container_reaches_your_computers_metadata_address(repo, listener):
    out = _dial(listener.port)
    assert "direct-done" in out, f"the probe container did not run:\n{out}"
    assert listener.accepted >= 1, (
        f"a container's direct dial to {META}:{listener.port} never arrived, with no firewall "
        f"in the way. Either the VM's network doesn't carry link-local destinations to this "
        f"computer, or the probe is broken; the firewall test below proves nothing until this "
        f"passes.\n{out}"
    )


def test_with_the_vm_firewall_a_container_cannot_reach_it(walled, listener):
    listener.accepted = 0
    out = _dial(listener.port, proxied=True)
    assert "direct-done" in out and "proxied-done" in out, f"the probe didn't run:\n{out}"
    assert listener.accepted == 0, (
        f"a container REACHED your computer's metadata address ({listener.accepted} "
        f"connection(s)) with [machine] firewall on, directly or through the proxy\n{out}"
    )
    # The proxied attempt reached the proxy and was refused there, so the zero above is the
    # firewall and the proxy refusing, not a container with no way out.
    assert _refused_as_local(listener.port), (
        f"no egress row refusing {META} as a local address: the proxied attempt never reached "
        f"the proxy, so the refusal is unproven\n{out}"
    )
