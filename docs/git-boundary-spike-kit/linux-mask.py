#!/usr/bin/env python3
"""Hide or pin `.git` in the mount namespace QEMU sees (linux-qemu.sh): `linux-mask.py <pid|self>
<checkout>... -- <worktree>...`. With a pid it enters a running QEMU's namespace, which is how a
worktree made after boot is covered; as the user who started it, that needs no root."""

import ctypes
import fcntl
import os
import sys

NS_GET_USERNS, NEWNS, NEWUSER = 0xB701, 0x20000, 0x10000000
RDONLY, REMOUNT, BIND = 1, 32, 4096
libc = ctypes.CDLL(None, use_errno=True)


def check(result, what):
    if result:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()), what)


def mount(target, flags, source=None, fs=None, data=None):
    check(libc.mount((source or target).encode(), target.encode(), fs, flags, data), target)


pid, rest = sys.argv[1], sys.argv[2:]
cut = rest.index("--")
if pid != "self":
    mnt = os.open(f"/proc/{pid}/ns/mnt", os.O_RDONLY)
    check(libc.setns(fcntl.ioctl(mnt, NS_GET_USERNS), NEWUSER), "user namespace")
    check(libc.setns(mnt, NEWNS), "mount namespace")
for repo in rest[:cut]:
    mount(f"{repo}/.git", RDONLY, "none", b"tmpfs", b"size=4k,mode=755")
    print("masked", repo)
for tree in rest[cut + 1 :]:
    mount(tree, BIND)  # a mount point can't be renamed, so the folder can't be swapped for another
    mount(f"{tree}/.git", BIND)
    mount(f"{tree}/.git", BIND | REMOUNT | RDONLY)
    print("pinned", tree)
