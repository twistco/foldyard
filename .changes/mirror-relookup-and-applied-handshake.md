---
section: Fixed
bump: patch
---

- **In a box, `fy mode`, `fy doctor` and `fy state` no longer briefly read the posture as missing.**
  The host supervisor replaces the box's copy of the posture every tick, and over virtiofs a file
  your computer renames over reads as missing in the VM until the guest's cached lookup expires (up
  to ~1 s on vz, 5 s on libkrun). A read in that window saw every switch at its default and called
  the supervisor stale. The box now looks the file up afresh before reading it, as the git shim
  already does for refs.
- **A keyless `fy claude` or `fy codex` launched just after a switch is turned on now waits until
  the proxy has it.** Every posture write now carries a generation number, and the supervisor
  records each switch as applied, at the generation it took effect, once its daemon is up and holds
  its settings. The box waits for a record of this flip instead of counting writes to its copy of
  the posture, which a read in the gap above could miscount, and a record from an earlier flip (a
  switch turned off and on again within a tick) no longer counts. With a supervisor still running
  older code, the launch counts writes as before.
- **Two mode changes at once no longer undo each other.** A `fy mode` (or a TUI toggle) landing
  while the supervisor wrote back a lapsed time limit could lose one of the two changes, as each
  read the posture before the other wrote it. Posture writes now take turns, so each starts from the
  last one's result and gets a generation of its own.
