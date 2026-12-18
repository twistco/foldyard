---
section: Fixed
bump: patch
---

- **`host-supervisor.log` no longer grows without limit.** Past 16 MiB it moves to a dated
  `host-supervisor.<UTC time>.log` and a new one starts, saying where the earlier lines went; the
  newest three are kept. A line over 8 KiB keeps its start and says how many bytes were cut.
  `fy host logs -f` follows into the new file.
