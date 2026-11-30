---
section: Changed
bump: patch
---

- **`fy box up` says when it doesn't use your box image's `USER` or `WORKDIR` (#240).** The box
  always runs as root, which in the rootless engine is the VM's user (the one that can write your
  checkout), and starts in the checkout at the path it has on your computer, which git worktrees,
  containers started from the box and the agents' transcripts rely on. Creating a box from a
  `[box].image` that sets another user or working directory used to drop them without a word; now it
  prints a line naming them, and docs/configuration.md says why and what that path shows the box.
