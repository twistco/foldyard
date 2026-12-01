---
section: Fixed
bump: patch
---

- **`fy worktree add` no longer crashes with `KeyError` when you register a worktree from inside it
  while a `[ports]` pool is set.** The pool comes from main's config, but the base port beside it
  was read from the checkout `fy` ran in. On your computer, that's only what you've adopted there,
  and a worktree a box made has nothing adopted yet. The base now comes from main's config too, as
  it does when you run the command from main. A worktree from before the pool, whose branch moved a
  pooled key's base, now also holds the port `fy up` inside it publishes on, so `fy worktree add`
  never gives that port to a new worktree as well.
