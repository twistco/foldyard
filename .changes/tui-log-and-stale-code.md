---
section: Fixed
bump: patch
---

- **`fy tui` keeps what its toasts said in `~/.foldyard/<project>/tui.log`.** A failed stack
  reconcile, a config check that broke or any other warning or error used to exist only as a toast
  that was gone in seconds. Each now leaves its message there. When a caught failure is behind it,
  its traceback goes there too, and the toast says where that is.
- **`fy tui` says when foldyard's code changed on disk under it.** After an upgrade, or a branch
  switch under an editable install, a long-running TUI held the old modules and loaded new ones
  beside them, which failed in ways that didn't say "restart me" (`cannot import name 'printable'`).
  It now says so in a toast, the Mode tab's banner and the header.
- **The host supervisor says once, in its log, when foldyard's code changed on disk under it, and
  `fy tui` shows it in the Mode tab.** It runs the code it started with until `fy host restart` or
  the next `fy up` replaces it, unless an import between the old code and the new fails first, which
  stops it and its daemons. Before this, nothing said so in between.
