#!/bin/bash
# For Linux and WSL2 hosts: Lima starts this instead of QEMU (QEMU_SYSTEM_X86_64=<this file>). QEMU
# then runs in a mount namespace of its own, where each FY_MASK checkout's `.git` is an empty
# read-only folder and each FY_PIN worktree's `.git` file is read-only. The kernel enforcing that is
# your computer's, so guest root can't undo it, and it needs no root to set up. The second unshare
# gives QEMU your own user id back, so files it writes on the share are yours as before.
u=$(id -u) g=$(id -g) here=$(cd "$(dirname "$0")" && pwd); export u g here
exec unshare -Urm bash -c 'python3 -I "$here/linux-mask.py" self $FY_MASK -- $FY_PIN || exit 1
  exec unshare -U --map-user=$u --map-group=$g "${FY_QEMU:-/usr/bin/qemu-system-x86_64}" "$@"' _ "$@"
