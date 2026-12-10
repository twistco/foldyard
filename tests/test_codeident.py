"""Tests for codeident: the fingerprint launches compare, and the cheap watch a long-running
process uses to notice the code on disk moved under it."""

from __future__ import annotations

import os
from pathlib import Path

from foldyard import codeident


def _package(tmp_path: Path) -> Path:
    pkg = tmp_path / "foldyard"
    (pkg / "plugins").mkdir(parents=True)
    (pkg / "a.py").write_text("x = 1\n")
    (pkg / "plugins" / "b.py").write_text("y = 2\n")
    (pkg / "guest-boot.sh").write_text("#!/bin/sh\n")
    return pkg


def _rewrite_keeping_mtime(path: Path, text: str) -> None:
    """``text`` in ``path`` with its old mtime put back, as `cp -p` or a restore can leave it."""
    st = path.stat()
    path.write_text(text)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def test_the_fingerprint_follows_content_not_timestamps(tmp_path):
    pkg = _package(tmp_path)
    first = codeident.fingerprint(pkg)
    assert codeident.fingerprint(pkg) == first
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "a.cpython-314.pyc").write_bytes(b"\0")
    assert codeident.fingerprint(pkg) == first  # bytecode isn't the code
    os.utime(pkg / "a.py")  # touched, same bytes
    assert codeident.fingerprint(pkg) == first
    _rewrite_keeping_mtime(pkg / "plugins" / "b.py", "y = 3\n")  # same size, same mtime
    assert codeident.fingerprint(pkg) != first
    _rewrite_keeping_mtime(pkg / "plugins" / "b.py", "y = 2\n")
    assert codeident.fingerprint(pkg) == first
    (pkg / "guest-boot.sh").write_text("#!/bin/sh\nexit 1\n")  # not only modules: what ships
    assert codeident.fingerprint(pkg) != first


def test_a_watch_says_moved_while_the_code_differs_from_its_baseline(tmp_path):
    pkg = _package(tmp_path)
    watch = codeident.Watch(codeident.fingerprint(pkg), pkg)
    assert not watch.moved()
    os.utime(pkg / "a.py", ns=(1, 1))  # a checkout that rewrote it unchanged: nothing moved
    assert not watch.moved()
    (pkg / "a.py").write_text("x = 2\n")
    assert watch.moved()
    assert watch.moved()  # and keeps saying so
    (pkg / "a.py").write_text("x = 1\n")  # switched back
    assert not watch.moved()
    (pkg / "c.py").write_text("")  # a module the new checkout added
    assert watch.moved()


def test_a_watch_hashes_only_when_a_file_looks_changed(tmp_path, monkeypatch):
    pkg = _package(tmp_path)
    watch = codeident.Watch(codeident.fingerprint(pkg), pkg)
    hashed: list[Path | None] = []
    real = codeident.fingerprint
    monkeypatch.setattr(codeident, "fingerprint", lambda p=None: hashed.append(p) or real(p))
    for _ in range(5):
        watch.moved()
    assert hashed == []  # an idle tick is a stat of each file, nothing read
    (pkg / "a.py").write_text("x = 2\n")
    watch.moved()
    watch.moved()
    assert hashed == [pkg]


def test_a_watch_without_a_baseline_takes_the_code_as_it_is_now(tmp_path):
    pkg = _package(tmp_path)
    watch = codeident.Watch(package=pkg)
    assert not watch.moved()
    (pkg / "a.py").write_text("x = 2\n")
    assert watch.moved()
