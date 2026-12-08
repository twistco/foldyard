---
section: Fixed
bump: patch
---

- **Every worktree gets main's `foldyard.local.toml`, so its agents are keyless like main's.** The
  file is gitignored, so only a project's `worktree_init` script used to copy it, and a worktree a
  box made, or one registered later, never ran the script. Since 0.16.0 refuses an agent without
  `keyless`, those worktrees' boxes wouldn't start. Your computer now writes main's adopted copy
  into a worktree that has none, at `fy worktree add`, at registration and at
  `fy worktree init <name>`. The adoption that brings `keyless` in turns the agent on as main has
  it. For a worktree that's already refused: `fy worktree init <name>` on your computer, then start
  its box and adopt.
