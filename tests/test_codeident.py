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


def test_a_watch_whose_baseline_already_differs_says_so_at_once(tmp_path):
    # The supervisor stamps its fingerprint at start and builds the watch at its first tick: code
    # that moved in between must read as moved, without waiting for another file to change.
    pkg = _package(tmp_path)
    baseline = codeident.fingerprint(pkg)
    (pkg / "a.py").write_text("x = 2\n")
    assert codeident.Watch(baseline, pkg).moved()


def test_a_walk_that_fails_keeps_the_last_answer_and_asks_again(tmp_path, monkeypatch):
    # A checkout can remove a directory while the walk is in it (on 3.11 the glob raises): the
    # supervisor's tick and the TUI's timer must not end over it.
    pkg = _package(tmp_path)
    watch = codeident.Watch(codeident.fingerprint(pkg), pkg)
    (pkg / "a.py").write_text("x = 2\n")
    real = codeident._stats

    def gone(package):
        raise FileNotFoundError(package / "plugins")

    monkeypatch.setattr(codeident, "_stats", gone)
    assert watch.moved() is False  # nothing seen yet: still the last answer
    monkeypatch.setattr(codeident, "_stats", real)
    assert watch.moved() is True  # the next look sees it
    monkeypatch.setattr(codeident, "_stats", gone)
    assert watch.moved() is True
    assert codeident.Watch(package=pkg).moved() is False  # built mid-checkout: no raise


def test_a_watch_sees_a_same_size_edit_whose_old_mtime_was_put_back(tmp_path):
    # `cp -p` or a restore can leave an edited file with its old size and mtime: the change time
    # still moves (nothing sets it back), so the look re-hashes.
    import time

    pkg = _package(tmp_path)
    watch = codeident.Watch(codeident.fingerprint(pkg), pkg)
    before = (pkg / "a.py").stat().st_ctime_ns
    # Some kernels stamp ctime from a coarse clock (up to a jiffy): rewrite until it has moved.
    for _ in range(100):
        _rewrite_keeping_mtime(pkg / "a.py", "x = 2\n")
        if (pkg / "a.py").stat().st_ctime_ns != before:
            break
        time.sleep(0.005)
    assert watch.moved()
