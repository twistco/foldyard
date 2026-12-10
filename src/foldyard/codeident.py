"""Which foldyard code a process runs, and whether the code on disk has moved since it started.

A long-running foldyard process (the host supervisor, `fy tui`) keeps the modules it imported at
start, and imports others lazily as it goes. An upgrade, `just pin` or a branch switch under an
editable install moves the code on disk under it. From then on it holds the old code and loads the
new beside it, and a name one expects of the other fails at that import (`cannot import name …`),
which reads as anything but "restart me".

:func:`fingerprint` is the identity the supervisor stamps into its lock, and a launch compares
against it to replace a supervisor running other code (``supervisor._holder_stale_reason``).
:class:`Watch` is how a process notices, while it runs, that the code has moved: a stat of each
file every look, and the full hash only when one of them looks changed.

Under an editable install from a checkout the box can write, the box already chooses the code this
process runs, so reading that tree widens nothing.

Stdlib-only and import-light: the supervisor uses it.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent


def _files(package: Path) -> list[Path]:
    """Every file foldyard ships under ``package``, bytecode caches aside, in a stable order."""
    return sorted(f for f in package.rglob("*") if "__pycache__" not in f.parts)


def fingerprint(package: Path | None = None) -> str:
    """A hash over the CONTENTS of every file in the package (keyed by relpath and size), plus the
    interpreter path. Contents, not (size, mtime): any edit flips it even when the mtime can't be
    trusted (`cp -p` or a restore can put an old timestamp on same-size content), and a checkout
    that rewrote a file unchanged doesn't. Best-effort: an unreadable file is skipped."""
    package = package or _PACKAGE
    digest = hashlib.sha256(sys.executable.encode())
    for f in _files(package):
        try:
            if not f.is_file():
                continue
            data = f.read_bytes()
        except OSError:
            continue
        # relpath + size act as an unambiguous length-prefixed delimiter before the content
        digest.update(f"{f.relative_to(package)}:{len(data)}:".encode())
        digest.update(data)
        digest.update(b"\n")
    return digest.hexdigest()[:16]


def _stats(package: Path) -> str:
    """Each file's path, mtime, change time and size, hashed: what a look costs when nothing
    changed. The change time because `cp -p` or a restore can put an edited file's old size and
    mtime back, and nothing can set it back."""
    digest = hashlib.sha256()
    for f in _files(package):
        try:
            st = f.stat()
        except OSError:  # gone between the listing and the stat: the next look sees it gone
            continue
        meta = f"{st.st_mtime_ns}\0{st.st_ctime_ns}\0{st.st_size}"
        digest.update(f"{f.relative_to(package)}\0{meta}\n".encode())
    return digest.hexdigest()


class Watch:
    """Whether the code on disk still has the ``baseline`` fingerprint: the one this process's
    code had at its start. Without a baseline, the code as it is when the watch is made.

    The first look is taken when the watch is made, and it compares with the baseline: a
    supervisor stamps its fingerprint at start but builds its watch at its first tick, and code
    that moved in between is already moved."""

    def __init__(self, baseline: str | None = None, package: Path | None = None) -> None:
        self._package = package or _PACKAGE
        self._baseline = baseline
        self._stats: str | None = None  # nothing looked at yet: the first look hashes
        self._moved = False
        self.moved()

    def moved(self) -> bool:
        """True while the code on disk differs from the baseline. Re-hashed only when a file's
        path, mtime, change time or size changed since the last look, so an idle look reads
        nothing. A look that fails (a checkout removed a directory under the walk) keeps the last
        answer, and the next look asks again: it never raises into a supervisor's tick or a TUI's
        timer."""
        try:
            stats = _stats(self._package)
            if stats != self._stats:
                current = fingerprint(self._package)
                if self._baseline is None:
                    self._baseline = current
                self._moved = current != self._baseline
                self._stats = stats  # only once hashed, so a failed hash is retried
        except OSError:
            pass
        return self._moved
