---
section: Added
bump: patch
---

- **In-box `fy verify` checks the box runs under a seccomp filter.** The engine's default profile
  narrows which syscalls reach the VM's kernel, which matters on the day a kernel bug is published.
  A box created `--privileged` or with `seccomp=unconfined` (by hand, or by a plugin's arguments)
  has no filter, and nothing used to say so; the row now FAILs there. Under gVisor it reads N/A, since gVisor's own
  kernel serves the box's syscalls.
