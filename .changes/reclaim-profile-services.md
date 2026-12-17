---
section: Fixed
bump: patch
---

- **`fy reclaim` and `fy up`'s low-disk sweep now drop a removed worktree's images of services
  behind a compose profile that's off.** The sweep matches image names against the compose services,
  and it only knew the ones the active profiles render, so an image like
  `{project}-{worktree}_e2e-app` (built by a recipe with `--profile e2e`) was kept for ever: four
  2.6 GB copies on one store. It now also matches every service that has a profile, read from the
  compose files, and still keeps any name it can't place.
