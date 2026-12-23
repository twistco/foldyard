#!/usr/bin/env python3
"""Config pinning — the host runs the ``foldyard.toml`` it ADOPTED, not the one in the checkout.

``foldyard.toml`` (and its gitignored ``foldyard.local.toml`` overlay) is **inside the mount**:
an in-box agent, a package postinstall, or a branch you checked out to review can all rewrite it.
Yet the host supervisor used to re-read it from the working tree on EVERY reconcile tick, rebuild
its daemon specs from it, and restart the affected daemon on any change — so a repo edit reached
the host's credential daemons within ~2 seconds, unattended. That is the same class the host-exec
audit closed field by field (``[proxy] allow``, ``default_deny``, ``[[inject]] token_env``,
``[engine].cli``, the since-removed ``[plugins.github].permissions`` — see
``ADR-0023``), but at the level of the CHANNEL rather than any one
key: while the file is live input, every field added to it re-opens the hole by default.

So the host reads a SNAPSHOT under ``~/.foldyard/adopted/<checkout>-<hash>/`` — outside the mount,
where nothing in the yard can reach it, and keyed by the checkout PATH so nothing the config
declares can redirect the lookup — and the working tree is only ever compared against it:

  - the supervisor reconciles from the pin, every tick, forever; a tree edit changes nothing,
  - drift is REPORTED (supervisor log line, one macOS notification, a doctor row), never applied,
  - adoption is an explicit host act: the ``adopt`` / ``revert`` / ``ignore`` prompt every
    ``fy up`` / ``fy box up`` / ``fy host`` runs before starting anything (:func:`gate`), or the
    ``fy config adopt|revert`` verbs.

Scope, stated honestly: the pin governs what the HOST does — the supervisor's daemons, injection
rules, capture/passthrough, the posture surface `fy mode`/the TUI render. Stack and box wiring
(compose files, ``[box]`` tools, ports) still read the working tree, because their blast radius is
the VM the yard already owns; the audit's triage question is "does this need host privileges?",
and that half doesn't.

Two things this deliberately does NOT claim. Adopting is a human reading a diff, so it is only as
strong as that reading — and foldyard itself is installed ``--editable`` from the consumer checkout
(ADR-0013's in-repo carve-out), so until the spinout the package's own code is box-writable and a
host-side launch adopts it via the code fingerprint. The pin closes the unattended config channel,
not those.

Host-only (like :mod:`foldyard.allowlist`): in the box there is no pin and everything falls back to
the working tree, which is what a box session should see anyway. Stdlib only. See ADR-0022.
"""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import config, mountwrite, term

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

# The consumer config files the host pins. Order matters: it is the deep-merge order
# (``foldyard.local.toml`` over ``foldyard.toml``), the same one ``config._toml_ambient`` uses.
# The local overlay is pinned TOO, and is if anything the sharper case: it's gitignored, so an
# entry added to it there is invisible in `git status` while still winning the merge.
PINNED_FILES = ("foldyard.toml", "foldyard.local.toml")

# Written beside the snapshot to record that an adoption HAPPENED, and to POINT AT the generation
# it adopted. Adoption state can't be inferred from the snapshot's contents: adopting a checkout
# that declares no config at all stores no files, which read as "never adopted" — so a
# `foldyard.toml` conjured in the box afterwards would be honoured live, with no adoption, which
# is the whole thing this prevents. (Reachable in practice: a worktree on a branch from before the
# file existed.)
ADOPTED_MARKER = "adopted.json"

# Each adoption writes a COMPLETE new snapshot under `<pin>/generations/gen-*` and only then swings
# the marker at it. The files are never edited in place, because in-place is not atomic ACROSS
# files: the supervisor re-reads the pin every ~2 s from another process, so a two-file adoption
# had a window where it read the new `foldyard.toml` beside the old `foldyard.local.toml` — a
# merged config that never existed anywhere, driving credential injection. Worse, an adopt
# interrupted mid-way left that mixture PERMANENTLY marked adopted (the marker-last ordering only
# fails safe on the very first adoption; on a re-adoption the previous marker is already there).
# A generation is written whole or not at all, and the pointer switch is one atomic rename.
GENERATIONS = "generations"

# A line that carries no TOML: blank, or a comment taking up the whole line. Both sides are
# stripped of these before diffing (:func:`_significant`), which is what keeps the drift report
# to REAL changes — a file whose comment block was rewritten used to bury a one-line
# `[proxy] passthrough` edit under hundreds of `#` lines, and then get cut off mid-review.
_NOISE = re.compile(r"\s*(#.*)?")

# A TOML table header — `[proxy]`, `[[inject]]`, `[claude.env]`. Used as the locator printed above
# a group of changed lines: with no context lines there is nothing else to say WHERE a change is.
_SECTION = re.compile(r"\[\[?[^]]*]]?")


def _pin_root() -> Path:
    """The host-side root holding every checkout's adopted copy.

    Deliberately NOT ``config.state_dir()``: that resolves through ``config.project()``, which
    reads ``[project].name`` **out of the working tree**. A checkout that renamed itself would
    therefore look up its adoption in a different directory, find none, and fall back to the
    working tree — the config pin unlocked by editing the config. The lookup key must be something
    the mount can't restate, so it isn't derived from the config at all. ``FOLDYARD_STATE_DIR`` is
    still honoured: it's host env, and the tests + the state-relocation escape hatch need it."""
    env = os.environ.get("FOLDYARD_STATE_DIR")
    base = Path(env).expanduser().resolve() if env else Path.home() / ".foldyard"
    return base / "adopted"


def adopted_checkouts() -> list[Path]:
    """Every MAIN checkout this computer has adopted a config for — the nearest thing the host
    has to a list of its projects (`fy agent ls` asks each). Read from the markers adoption writes
    under :func:`_pin_root` (host state, never the mount), so nothing in a checkout can add one;
    a checkout that no longer holds a ``foldyard.toml`` is left out. Worktrees' markers are
    skipped: each project lists its own worktrees from its registry."""
    # exists(), not is_file(): a foldyard.toml the box made a FIFO isn't read, but the project is
    # still there. As your computer's records stand: not one adopted as a project of its own that
    # is another's worktree, or that lies inside another project's.
    return [path for path in config.recorded_mains() if (path / "foldyard.toml").exists()]


def adopted_mains() -> list[Path]:
    """:func:`adopted_checkouts`, a ``foldyard.toml`` or not: what your computer's records say a
    main checkout is (``config.placement``). The box can delete the file; it can't unmake the
    record."""
    return sorted({checkout for _, _, checkout in _main_markers()})


def _main_markers() -> Iterator[tuple[Path, dict, Path]]:
    """``(pin, marker, checkout)`` for each main checkout's adoption whose checkout is there."""
    try:
        pins = sorted(_pin_root().iterdir())
    except OSError:
        return
    for pin in pins:
        try:
            doc = json.loads((pin / ADOPTED_MARKER).read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or doc.get("worktree"):
            continue
        checkout = doc.get("checkout")
        if isinstance(checkout, str) and checkout and Path(checkout).is_dir():
            yield pin, doc, Path(checkout)


def adopted_worktrees_roots() -> dict[Path, object]:
    """:func:`adopted_mains`, each with ``[machine].worktrees_root`` as its ADOPTED config declares
    it (``None``: not declared, or nothing usable adopted). Every fy start reads this
    (``config._records``), so each marker is read once, and the files are parsed only where they
    could declare it: TOML spells a key literally, but for a ``\\u`` escape in a quoted one."""
    roots: dict[Path, object] = {}
    for pin, doc, checkout in _main_markers():
        gen = str(doc.get("generation") or "")
        selected = pin / GENERATIONS / gen if gen else pin  # as current_dir selects it
        try:
            files = _read_files(selected) if selected.is_dir() else {}
        except (OSError, ValueError):  # pragma: no cover — unreadable state dir
            files = {}
        roots[checkout] = None
        if any(
            data and (b"worktrees_root" in data or b"\\u" in data or b"\\U" in data)
            for data in files.values()
        ):
            machine = merged_toml(files).get("machine")
            roots[checkout] = machine.get("worktrees_root") if isinstance(machine, dict) else None
    return roots


def pin_dir(cfg: config.Config) -> Path:
    """Where ``cfg``'s adopted copy lives — keyed by the CHECKOUT PATH (see :func:`_pin_root`),
    which the box cannot change, rather than by anything the config declares. Per checkout, so a
    worktree keeps its own adoption: its ``foldyard.toml`` may legitimately differ per branch.

    The directory name carries the checkout's basename purely so the tree is browsable; the hash
    is what identifies it."""
    path = str(cfg.repo_root)
    key = hashlib.sha256(path.encode()).hexdigest()[:16]
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", Path(path).name) or "repo"
    return _pin_root() / f"{name}-{key}"


def _read_files(base: Path) -> dict[str, bytes | None]:
    """Each pinned file's bytes under ``base``, ``None`` when absent — absence is meaningful
    state (no ``foldyard.local.toml`` is different from an empty one), so it's recorded rather
    than collapsed to ``b""``. ``None`` too for one that can't be read (:func:`_read_tree`)."""
    return _read_tree(base)[0]


def _read_tree(base: Path) -> tuple[dict[str, bytes | None], dict[str, str]]:
    """:func:`_read_files`, and the files that are THERE but were refused, each with why: not a
    regular file (the box can make one a FIFO, whose open would block the supervisor's tick, or
    keep writing to one), over ``mountwrite.TEXT_LIMIT``, or unreadable (a root-owned file a
    ``sudo`` run left). Each reads as absent, and :func:`adopt` refuses while that would drop
    what the adopted copy holds (:attr:`Drift.unadoptable`), so absence is never adopted in
    place of a file nobody could read. A link to a regular file is followed, as it always was,
    and one to ``/dev/null`` reads as empty."""
    out: dict[str, bytes | None] = {}
    refused: dict[str, str] = {}
    for name in PINNED_FILES:
        try:
            out[name] = mountwrite.read_regular(base / name, limit=mountwrite.TEXT_LIMIT)
        except FileNotFoundError:
            out[name] = None
        except OSError as e:
            out[name] = None
            refused[name] = e.strerror or type(e).__name__
    return out, refused


def digest(files: dict[str, bytes | None]) -> str:
    """A short content fingerprint of one file set — the identity the supervisor's drift log and
    the notification dedupe on (re-report a NEW change, not the same one every 2 s tick)."""
    h = hashlib.sha256()
    for name in PINNED_FILES:
        data = files.get(name)
        h.update(name.encode() + b"\x00")
        h.update(b"-" if data is None else f"{len(data)}:".encode() + data)
        h.update(b"\x00")
    return h.hexdigest()[:16]


def _parse(data: bytes | None) -> dict:
    """One pinned file's bytes → its TOML table. Mirrors ``config._read_toml``: absent or
    malformed contributes ``{}`` rather than raising, so a damaged pin degrades to "this consumer
    declares nothing" (no proxy table ⇒ no injectors) instead of crashing the reconcile loop."""
    return _load(data) or {}


def _load(data: bytes | None) -> dict | None:
    """:func:`_parse`, but ``None`` when ``data`` has content that doesn't parse — the case every
    reader silently turns into ``{}``, which :func:`unparseable` exists to say out loud."""
    if not data:
        return {}
    try:
        return config.loads_toml(data.decode("utf-8"))
    except ValueError:  # not UTF-8, not TOML, or nested too deep (config.TooDeep)
        return None


def unparseable(
    files: dict[str, bytes | None], against: dict[str, bytes | None] | None = None
) -> list[str]:
    """The pinned files in ``files`` that have content but don't parse as TOML — with
    ``against``, only those that differ from it: a file the host already reads as empty, left as
    it is, is read as empty after adopting too, so it has nothing to say about the change.

    Every reader takes such a file as EMPTY (:func:`_parse`, ``config._read_toml``), and that is
    not a small change: TOML refuses a control character even in a comment, so one byte in a
    `# note` drops a whole ``foldyard.local.toml``, the narrowing it holds with it — while the
    line-based diff filter, seeing a comment, reports nothing. So the diff, the summary and the
    first-adoption headline say it, and :func:`adopt` refuses it (:class:`Unparseable`).

    The ADOPTED side can be broken too (a pin made before that refusal): the host has been reading
    it as empty, so a "comment" edit that makes it parse again starts it running."""
    return [
        name
        for name in PINNED_FILES
        if (against is None or files.get(name) != against.get(name))
        and _load(files.get(name)) is None
    ]


def _unparseable_note(names: list[str]) -> str:
    """The words every surface uses for :func:`unparseable` files."""
    verb, it = ("doesn't", "it") if len(names) == 1 else ("don't", "them")
    return (
        f"{' and '.join(names)} {verb} parse as TOML, so foldyard would read {it} as EMPTY — "
        f"not adoptable until fixed"
    )


def _refused_note(refused: dict[str, str], *, blocks: bool) -> str:
    """The words every surface uses for :attr:`Drift.refused` files: each one and why, and
    whether that stops an adoption (:attr:`Drift.unadoptable`)."""
    what = "; ".join(f"{name} isn't read: {why}" for name, why in refused.items())
    if blocks:
        it = "it" if len(refused) == 1 else "them"
        return f"{what} — foldyard would take {it} as ABSENT, so not adoptable until fixed"
    return f"{what} — taken as absent; the adopted copy has none either"


def _read_as_empty_note(names: list[str], where: str) -> str:
    """The words for an ADOPTED copy (:func:`unparseable`) that doesn't parse."""
    verb = "doesn't" if len(names) == 1 else "don't"
    return (
        f"{where} {' and '.join(names)} {verb} parse, so the host has been reading it as EMPTY — "
        "adopting this changes that"
    )


def merged_toml(files: dict[str, bytes | None]) -> dict:
    """The resolved config a file set represents — ``foldyard.local.toml`` deep-merged OVER
    ``foldyard.toml`` and ``disabled`` blocks dropped, exactly as ``config._toml_ambient`` resolves
    the working tree (both go through ``config.merge_config``, so the host can't resolve a pinned
    file set differently from the box reading the same bytes)."""
    return config.merge_config(_parse(files[PINNED_FILES[0]]), _parse(files[PINNED_FILES[1]]))


def adopted_toml(root: Path) -> dict | None:
    """The resolved ADOPTED config of the checkout at ``root``, or ``None`` when nothing usable is
    adopted (never adopted, an interrupted adoption, an unreadable store). What the host's ambient
    config read returns (``config._host_toml``) — so it must not itself read the ambient config."""
    try:
        selected = current_dir(config.Config(repo_root=root, worktree="", toml={}))
        return merged_toml(_read_files(selected)) if selected is not None else None
    except (OSError, ValueError):  # pragma: no cover — unreadable state dir
        return None


@dataclass(frozen=True)
class Drift:
    """One checkout's working tree vs the copy the host adopted."""

    cfg: config.Config
    tree: dict[str, bytes | None]
    pinned: dict[str, bytes | None]
    adopted: bool  # the marker is present — an adoption happened, whatever it stored
    # Tree files that are there but were refused (name → why), each absent in ``tree``.
    refused: dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def worktree(self) -> str:
        return self.cfg.worktree

    @property
    def label(self) -> str:
        """For display only. Printable (:func:`foldyard.term.printable`): a worktree's name can
        be a directory the box made, and every surface that names the checkout prints this."""
        return f"worktree {term.printable(self.cfg.worktree)}" if self.cfg.worktree else "main"

    @property
    def pinned_exists(self) -> bool:
        """Has anything been adopted yet? Reads the recorded MARKER, not the stored bytes: "we
        adopted a checkout with no config" and "nobody has adopted anything" are different states
        and only one of them may fall back to the working tree. ``False`` on a first run (and only
        then — the record lives in the host home, out of the yard's reach)."""
        return self.adopted

    @property
    def changed(self) -> bool:
        """Does the working tree differ from what the host adopted? Always ``False`` when nothing
        is pinned yet: "not adopted" is a first-run state to resolve, not a change to report."""
        return self.pinned_exists and self.tree != self.pinned

    @property
    def unadoptable(self) -> dict[str, str]:
        """The :attr:`refused` files that stop an adoption: on a first one, all of them (nobody
        has seen what they hold); after it, those the adopted copy HAS, which adopting the
        absence would drop (a ``foldyard.local.toml``'s narrowings). One the adopted copy lacks
        too changes nothing by being absent, so it's said, not refused."""
        return {
            name: why
            for name, why in self.refused.items()
            if not self.adopted or self.pinned.get(name) is not None
        }

    def refused_note(self) -> str:
        """:func:`_refused_note` for this drift, or ``""`` when every file was read."""
        if blocking := self.unadoptable:
            return _refused_note(blocking, blocks=True)
        return _refused_note(self.refused, blocks=False) if self.refused else ""

    def tree_digest(self) -> str:
        return digest(self.tree)

    def pinned_digest(self) -> str:
        """The ADOPTED copy's fingerprint — what the host is running (``""`` when nothing is
        adopted). Distinct from :meth:`tree_digest` exactly when the checkout has drifted, which
        is when a report naming one of them has to be clear about which."""
        return digest(self.pinned) if self.adopted else ""

    def summary(self) -> str:
        """``N added, M removed`` across the changed files — the one line that says how big this
        is before anyone reads the diff (and the whole answer when the change is one line).

        Counts the lines :meth:`diff_rows` shows, so the two can't disagree; when a file changed
        but nothing meaningful did, it says so rather than reporting a confusing ``0, 0``. A file
        that isn't read (:attr:`refused`) is said too, ahead of the rest when it stops adopting."""
        added, removed = _tally(self.diff_rows())
        if self.unadoptable:  # read as absent, by nobody's choice: ahead of what it "removed"
            return f"{self.refused_note()} ({added} line(s) added, {removed} removed)"
        said = self._summary(added, removed)
        return f"{said}; {self.refused_note()}" if self.refused else said

    def _summary(self, added: int, removed: int) -> str:
        files = ", ".join(n for n in PINNED_FILES if self.pinned.get(n) != self.tree.get(n))
        # Never "only comment lines" when either side is read as empty, whatever its lines say.
        if broken := unparseable(self.tree, self.pinned):
            return f"{_unparseable_note(broken)} ({added} line(s) added, {removed} removed)"
        if broken := unparseable(self.pinned, self.tree):
            note = _read_as_empty_note(broken, "the adopted")
            return f"{note} ({added} line(s) added, {removed} removed)"
        if not (added or removed):
            return f"only blank/comment lines changed in {files}"
        return f"{added} line(s) added, {removed} removed in {files} (blank/comment lines ignored)"

    def diff_rows(self) -> list[DiffRow]:
        """The CHANGED lines, adopted → working tree, across every pinned file
        (:func:`diff_rows`) — what adopting would change about what the host runs."""
        return diff_rows(self.pinned, self.tree, old="adopted", new="tree", refused=self.refused)


# One line of a config diff: what it IS, and its text (:func:`diff_rows`).
DiffRow = tuple[term.DiffKind, str]


def diff_rows(
    old_files: dict[str, bytes | None],
    new_files: dict[str, bytes | None],
    *,
    old: str,
    new: str,
    refused: Mapping[str, str] | None = None,
) -> list[DiffRow]:
    """The CHANGED lines between two pinned-file sets, labelled ``old``/``new``.

    Deliberately not a unified diff. This is read in two places where scrolling isn't
    available — the launch gate's prompt and a terminal — and the thing being reviewed is a
    security decision, so the failure mode that matters is a real change lost in noise. Two
    rules follow: blank and comment-only lines are dropped from BOTH sides before comparing
    (so a rewritten comment block reports nothing), and no context lines are printed, which
    is what makes it short enough to show in full — there is no truncation. The enclosing
    table header (``@@ [proxy] @@``) stands in for context as the locator.

    Decoded with ``replace`` (never raise on a file someone made non-UTF-8). Plain text:
    color is applied at the print site (``term.paint_diff``), where the stream is known.
    Printable, too (:func:`foldyard.term.printable`): the lines are the box's to write, and this
    is where every surface that shows them gets them — the launch gate, ``fy config diff``, the
    TUI's adopt modal. A control character is shown as its escape, so an ESC, a C1 control or a
    bidi override can't erase or reorder a line under review, and the reviewer sees it is there.
    Only the text changes: whether there IS a difference stays a byte comparison.

    Each line comes with its kind (``term.DiffKind``), set here where the line is made, and every
    surface styles and counts by that, never by the text: after its ``+``/``-`` the text is the
    box's, and a changed line whose text starts with ``--``/``++`` (a bare key like ``--x``, or
    any line in a multi-line string) would pass for a ``---``/``+++`` file header.

    The one thing it can hide: a line INSIDE a multi-line string that looks like a comment or
    is blank (the filter is line-based, not a TOML parse). That can never make a difference
    silent — the callers compare BYTES to decide whether there is one, and report an empty diff
    as "only blank/comment lines changed" rather than as no change. Nor can it pass off a file
    that doesn't parse as a comment edit: that file is read as EMPTY, so it is listed, named as
    such, whatever its lines say (:func:`unparseable`).

    Shared by the two comparisons that matter, so neither can render differently from the other:
    adopted → tree (:meth:`Drift.diff_rows`) and main's adopted copy → a worktree's tree
    (:func:`main_baseline`). ``refused`` names the ``new`` files that are there but couldn't be
    read, and why (:attr:`Drift.refused`): their header says so, never "absent"."""
    refused = refused or {}
    rows: list[DiffRow] = []
    for name in PINNED_FILES:
        before, after = old_files.get(name), new_files.get(name)
        if before == after:
            continue
        body = _changed_lines(_significant(_text(before)), _significant(_text(after)))
        # A side that doesn't parse is read as EMPTY, so its lines aren't what the host would run:
        # say so on its header, and show the file even when only a "comment" changed (one control
        # byte in a comment is what breaks it — see :func:`unparseable`).
        bad_before, bad_after = (_load(data) is None for data in (before, after))
        if not body and not (bad_before or bad_after):
            continue
        rows.append(("header", f"--- {old}/{name}" + _state(before, bad_before)))
        rows.append(("header", f"+++ {new}/{name}" + _state(after, bad_after, refused.get(name))))
        rows.extend((kind, _shown(line)) for kind, line in body)
    return rows


def _state(data: bytes | None, broken: bool, refused: str | None = None) -> str:
    """A diff header's note on one side's file: absent, or there but read as empty or absent."""
    if refused:
        return f"  (isn't read: {refused}: read as ABSENT)"
    if data is None:
        return "  (absent)"
    return "  (doesn't parse: read as EMPTY)" if broken else ""


def _shown(line: str) -> str:
    """One diff line as it may reach a terminal: :func:`foldyard.term.printable`, but a tab kept
    as a tab. A tab can't erase or reorder anything, and a tab-indented config shown as ``\\t``
    on every line would bury the escape that matters."""
    return "\t".join(term.printable(part) for part in line.split("\t"))


def _tally(rows: Iterable[DiffRow]) -> tuple[int, int]:
    """``(added, removed)`` over :func:`diff_rows`, by kind: a changed line whose text starts
    with ``--``/``++``, and so reads like a ``---``/``+++`` header, is still counted."""
    kinds = [kind for kind, _text in rows]
    return kinds.count("add"), kinds.count("remove")


def _text(data: bytes | None) -> str:
    return "" if data is None else data.decode("utf-8", "replace")


def _open_multiline_after(line: str, open_delim: str | None) -> str | None:
    """The TOML multiline-string delimiter (``\"\"\"`` or ``\'\'\'``) still open at the end of
    ``line``, given the one open at its start. A small tokenizer rather than a regex because the
    three things that look alike — a comment, a `#` inside a single-line string, and a `#` inside
    a multiline string — are told apart only by what came before them on the line."""
    i, n = 0, len(line)
    while i < n:
        if open_delim == "'''":
            # A multiline LITERAL string: TOML defines no escapes inside one, so the first ''' ends
            # it and a scan is exactly a find.
            j = line.find(open_delim, i)
            if j == -1:
                return open_delim
            i, open_delim = j + 3, None
            continue
        if open_delim:
            # A multiline BASIC string, where `\` escapes the next character — so `\"""` is a quote
            # followed by two more (which don't close it) and `\\` is a backslash that escapes
            # nothing after it. A plain find() reads that first `"""` as the terminator, closes the
            # string early, and hands every line below it back to the noise filter: comments
            # dropped, `[…]` read as a table header. That is the silencing :func:`_significant`
            # exists to prevent, reached from inside a string the diff never left.
            while i < n:
                if line[i] == "\\":
                    i += 2  # past the line's end ⇒ a line-ending backslash; the string stays open
                    continue
                if line.startswith('"""', i):
                    i, open_delim = i + 3, None
                    break
                i += 1
            if open_delim:
                return open_delim
            continue
        c = line[i]
        if c == "#":
            return None  # the rest is a comment
        if line.startswith('"""', i) or line.startswith("'''", i):
            open_delim = line[i : i + 3]
            i += 3
            continue
        if c in "\"'":  # a single-line string: skip to its close (basic strings escape)
            j = i + 1
            while j < n and line[j] != c:
                j += 2 if c == '"' and line[j] == "\\" else 1
            i = j + 1
            continue
        i += 1
    return open_delim


def _toml_lines(text: str) -> list[str]:
    """``text``'s lines as TOML counts them, not as ``splitlines()`` does: that also breaks on
    NEL (a C1 control) and U+2028/9, which TOML allows inside a string — one value would read as
    two config lines, and the character would vanish into the break instead of being shown
    (:func:`diff_rows`). A bare CR isn't a TOML newline either; a file using them doesn't parse,
    and :func:`unparseable` says so."""
    if not text:
        return []
    return [ln.removesuffix("\r") for ln in text.removesuffix("\n").split("\n")]


def _significant(text: str) -> list[tuple[str, str]]:
    """``text``'s config-carrying lines as ``(enclosing table, line)``.

    Blank and comment-only lines are dropped, and trailing whitespace with them — none of it
    reaches the merged TOML, so none of it belongs in a diff someone has to read a decision out
    of. The table each line sits under is captured here rather than recovered later, because
    after the diff there is no way back to a dropped line's position.

    Inside a multiline string NOTHING is noise and nothing is a table header: `#changed` in a
    `[claude] prompt` is data the host reads, and filtering it used to yield "changed, nothing to
    show" — ``Drift.changed`` true, the diff body empty."""
    out: list[tuple[str, str]] = []
    section = ""
    open_delim: str | None = None
    for raw in _toml_lines(text):
        if open_delim:
            line = raw
        else:
            line = raw.rstrip()
            if _NOISE.fullmatch(line):
                continue
            if _SECTION.fullmatch(line.strip()):
                section = line.strip()
        out.append((section, line))
        open_delim = _open_multiline_after(line, open_delim)
    return out


def _changed_lines(old: list[tuple[str, str]], new: list[tuple[str, str]]) -> list[DiffRow]:
    """The ``-``/``+`` lines between two :func:`_significant` sequences, each run preceded by its
    table header when that moves — every changed line, no context, no elision.

    ``autojunk=False``: difflib's default treats a line appearing in >1% of a 200+ line sequence
    as junk, and a config file is full of repeated lines (``enabled = true`` under a dozen
    tables) — with it on, a long file's diff quietly degrades into "replaced everything"."""
    matcher = difflib.SequenceMatcher(None, [ln for _s, ln in old], [ln for _s, ln in new], False)
    out: list[DiffRow] = []
    locator: str | None = None
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        changed: list[tuple[term.DiffKind, str, tuple[str, str]]] = [
            *(("remove", "-", row) for row in old[i1:i2]),
            *(("add", "+", row) for row in new[j1:j2]),
        ]
        for kind, sign, (section, line) in changed:
            if section != locator:
                # A changed line that IS its own table header locates itself; don't say it twice.
                if section and line.strip() != section:
                    out.append(("hunk", f"@@ {section} @@"))
                locator = section
            out.append((kind, f"{sign}{line}"))
    return out


def size(drift: Drift) -> str:
    """How big the thing being adopted is, for the first-adoption line — the floor under the
    report when there is no reviewed baseline to diff against (:func:`main_baseline`)."""
    files = [n for n in PINNED_FILES if drift.tree.get(n) is not None]
    lines = sum(len(_toml_lines(_text(drift.tree.get(n)))) for n in files)
    return f"{lines} lines across {', '.join(files)}" if files else "no config files at all"


def _marker(pinned: Path) -> dict | None:
    """The adoption record, or ``None`` when there isn't a usable one.

    Unparseable counts as none: the marker is what SELECTS the generation, so a damaged one leaves
    us unable to say which snapshot was adopted — and "read whatever else is in the directory" is
    precisely the mixed-snapshot read generations exist to rule out. Falling through to "never
    adopted" puts it in front of an operator instead."""
    try:
        return json.loads((pinned / ADOPTED_MARKER).read_bytes())
    except (OSError, ValueError):
        return None


def current_dir(cfg: config.Config) -> Path | None:
    """The directory holding ``cfg``'s adopted files — the marker's generation, or the pin root
    itself for a pre-generation adoption. ``None`` when nothing usable is adopted."""
    pinned = pin_dir(cfg)
    record = _marker(pinned)
    if record is None:
        return None
    gen = str(record.get("generation") or "")
    if not gen:
        return pinned  # adopted before generations existed: the files sit at the root
    target = pinned / GENERATIONS / gen
    # A marker naming a generation that isn't there is a LOST adoption, not a licence to read
    # whatever else is lying around. Fail closed to "never adopted" — the gate then asks.
    return target if target.is_dir() else None


def inspect(cfg: config.Config) -> Drift:
    """Compare ``cfg``'s checkout against its adopted copy. Pure reads — safe on any tick.

    Reads EXCLUSIVELY from the one generation the marker selects (:func:`current_dir`), so a tick
    landing during an adoption sees the old snapshot whole or the new snapshot whole — never a
    file from each.

    Nothing here consults the parsed TOML (``cfg.toml``): the snapshot is located by checkout path
    (:func:`pin_dir`), so a mutable field like ``[project].name`` can't redirect the lookup. (An
    older layout kept adoptions under the state dir that name selects; it is no longer read — a
    checkout that loses its adoption runs nothing and is asked again, so there is no silent adopt
    left for that fallback to prevent, and a name-keyed lookup let one checkout claim another
    project's adoption.)"""
    selected = current_dir(cfg)
    empty: dict[str, bytes | None] = dict.fromkeys(PINNED_FILES)
    files = _read_files(selected) if selected else empty
    tree, refused = _read_tree(cfg.repo_root)
    return Drift(cfg=cfg, tree=tree, pinned=files, adopted=selected is not None, refused=refused)


# ── a worktree measured against main ──────────────────────────────────────────────────


@dataclass(frozen=True)
class Baseline:
    """A checkout's working tree against the config the host ALREADY runs for main.

    The comparison a FIRST adoption needs. On its own axis a fresh worktree has nothing to diff
    against — the report is a digest and a line count, which is not a review — yet a worktree is a
    branch off main, and main is normally adopted already. So the answerable question is not "what
    are these 200 lines" but "what would this branch grant the host that main hasn't already been
    granted". Usually nothing, and saying so is what turns the decision into one keypress.

    Measured against main's ADOPTED snapshot, never main's working tree: that file is inside the
    mount like every other one, so a tree baseline would let unreviewed config launder itself
    through a worktree ("no change vs main", while main's tree was rewritten in the box an hour
    ago). A baseline is only worth anything if an operator approved it."""

    digest: str  # main's adopted fingerprint — WHICH reviewed config this was measured against
    rows: tuple[DiffRow, ...]  # the changed lines (:func:`diff_rows`); none when nothing differs
    identical: bool  # byte-for-byte the same file set as main's adopted copy
    # Main's adopted files that don't parse (and differ from this tree): read as EMPTY for main,
    # so nothing about this tree is "already granted" there (:func:`unparseable`).
    main_unparseable: tuple[str, ...] = ()

    def summary(self) -> str:
        """``N added, M removed`` — the size of what this branch declares on top of main."""
        added, removed = _tally(self.rows)
        return f"{added} line(s) added, {removed} removed"


def main_baseline(drift: Drift) -> Baseline | None:
    """``drift``'s working tree against what the host runs for main — ``None`` when there is no
    such baseline: this checkout IS main (nothing sits above it), main was never adopted, or the
    lookup failed.

    Best-effort by construction, like :func:`_stale_key_notes`: it decorates a decision and must
    never be able to block one. Read-only — it inspects main's pin, it never adopts anything."""
    if not drift.worktree:
        return None
    try:
        from . import devmode

        main_cfg = config.resolve(worktree="", repo=devmode.main_repo())
        if main_cfg.repo_root == drift.cfg.repo_root:
            return None  # a "worktree" resolving to the primary checkout has nothing above it
        main = inspect(main_cfg)
        if not main.adopted:
            return None
        return Baseline(
            digest=digest(main.pinned),
            rows=tuple(
                diff_rows(
                    main.pinned, drift.tree, old="main-adopted", new="tree", refused=drift.refused
                )
            ),
            identical=main.pinned == drift.tree,
            main_unparseable=tuple(unparseable(main.pinned, drift.tree)),
        )
    except Exception:  # defensive: a baseline must never be what blocks a launch verb
        return None


def first_adoption_headline(drift: Drift, base: Baseline | None) -> str:
    """The one line introducing what a checkout with NOTHING adopted has to show for itself.
    Unindented and uncolored — every surface renders it differently (stderr, a typer print, a
    Textual modal), so they share the words rather than the formatting.

    With a baseline that's the comparison against main. Without one — main's own first adoption, or
    a worktree cut before main was ever adopted — it introduces :meth:`Drift.diff_rows` against the
    empty pin, i.e. the config itself with its blank and comment lines taken out. That fallback is
    the point: "190 lines across foldyard.toml" is a measurement, not a review, and the comment
    stripping is what makes the real thing short enough to read at a prompt (a typical consumer
    config is ~40% config-carrying lines)."""
    # Ahead of everything below: "declares nothing" or "grants nothing new" would both be read
    # off a file the host would take as empty or absent, here or in main's adopted copy.
    if drift.unadoptable:
        return f"{drift.refused_note()}."
    if broken := unparseable(drift.tree, drift.pinned):
        return f"{_unparseable_note(broken)}. What it says:"
    if base is not None and base.main_unparseable:
        note = _read_as_empty_note(list(base.main_unparseable), "main's adopted")
        return f"Against the config the host runs for main (adopted {base.digest}): {note}."
    if base is None:
        if not drift.diff_rows():
            return "It declares nothing the host would read — no config lines at all."
        lead = (
            "Nothing is adopted for main either, so there is no reviewed config to measure this "
            "against. "
            if drift.worktree
            else ""
        )
        return f"{lead}Everything it declares is below, with comments and blank lines stripped:"
    if base.identical:
        return "Byte-identical to the config the host runs for main — adopting grants nothing new."
    if not base.rows:
        return (
            "The same config the host runs for main (only blank/comment lines differ) — adopting "
            "grants nothing new."
        )
    return f"Against the config the host runs for main (adopted {base.digest}): {base.summary()}."


def first_adoption_rows(drift: Drift, base: Baseline | None) -> list[DiffRow]:
    """The reviewable block under :func:`first_adoption_headline`: the diff against main when
    there is a reviewed baseline, otherwise the config itself (:meth:`Drift.diff_rows` against an
    empty pin renders every config-carrying line as an addition).

    Never both. Where a baseline exists it is smaller AND more informative — dumping the whole
    file underneath it would bury the handful of lines the branch actually changed."""
    return list(base.rows) if base is not None else drift.diff_rows()


def effective(cfg: config.Config) -> config.Config:
    """``cfg`` with its ``toml`` replaced by the ADOPTED snapshot — what every host-side reader of
    a worktree's config gets (``devmode.worktree_config``), and therefore what the supervisor
    reconciles from.

    **In the box** it is the working tree: there is no host state there, and a box session should
    see its own checkout. On the host, a checkout with **nothing adopted** — never adopted, the
    adoption declined, or a state dir that can't be read — is an EMPTY config, never the tree:
    the tree is exactly what the box can write, and "nobody has reviewed it" must not become
    "the host runs it". The supervisor runs nothing for such a checkout (and says so), and the
    launch ``gate`` asks for the adoption. Never raises: a config read on the reconcile hot path
    must degrade, not crash."""
    if config.in_box():
        return cfg
    try:
        drift = inspect(cfg)
    except (OSError, ValueError):  # pragma: no cover — unreadable state dir
        return dataclasses.replace(cfg, toml={})
    if not drift.pinned_exists:
        return dataclasses.replace(cfg, toml={})
    return dataclasses.replace(cfg, toml=merged_toml(drift.pinned))


# ── mutating the pin (host only) ──────────────────────────────────────────────────────


def _require_host() -> None:
    if config.in_box():
        raise SystemExit(
            "✗ adopting config only works on your computer: the box must not adopt its own "
            "foldyard.toml (the adopted copy lives in your home, outside the shared mount)."
        )


def _write_file(path: Path, data: bytes) -> None:
    """Write ATOMICALLY (temp + ``os.replace``, unique temp name per writer). The supervisor
    re-reads these files every tick from another process, so a torn read would resolve as a
    malformed pin — i.e. a posture with no injectors — for however long the write took."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _prune_generations(gens: Path, keep: str) -> None:
    """Drop superseded generations — keeping the current one AND the most recent other.

    Not "keep only current": a reader that resolved the pointer a moment before the switch is
    still reading the previous directory, and deleting it out from under it would hand it exactly
    the half-missing snapshot generations exist to prevent. Staging dirs (``.staging-*``) are left
    alone — one may belong to an adoption still in flight."""
    try:
        others = sorted(
            (p for p in gens.iterdir() if p.is_dir() and p.name.startswith("gen-")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:  # pragma: no cover — defensive: pruning must never fail an adoption
        return
    for old in [p for p in others if p.name != keep][1:]:
        shutil.rmtree(old, ignore_errors=True)


class ReviewStale(RuntimeError):
    """The tree changed between being shown to the operator and being adopted."""


class NeedsNewerFoldyard(RuntimeError):
    """The tree declares a ``min_foldyard_version`` this fy provably doesn't meet. On the host the
    floor is read from the ADOPTED config and fronts every verb, so adopting it would refuse every
    one but `fy config` until an upgrade — and when the floor names a foldyard not yet released,
    there is no upgrade (2026-11-19)."""


class Unparseable(RuntimeError):
    """The tree carries a pinned file with content that doesn't parse as TOML. Adopting it would
    hand the host an EMPTY file in its place — for ``foldyard.local.toml``, every narrowing it
    holds dropped — on the strength of a diff that can't show that (:func:`unparseable`). Raised
    too for a pinned file that is there but can't be read (:attr:`Drift.unadoptable`): adopting
    it would hand the host an ABSENT one, the same narrowings dropped."""


class NotRegistered(Unparseable):
    """An adoption for a directory in a worktrees root your computer didn't register: a stray,
    whose config is never read. An :class:`Unparseable` for the same reason as
    :class:`NestedProject`."""


class NestedProject(Unparseable):
    """A main checkout inside another project's checkout or worktrees root, or around one
    (``config.nesting_conflict``): never adopted. An :class:`Unparseable` so that every door that
    adopts already refuses it the same way, saying why, with nothing adopted."""


def _refuse_unparseable(tree: dict[str, bytes | None], pinned: dict[str, bytes | None]) -> None:
    """Raise :class:`Unparseable` when a file in ``tree`` that differs from the ``pinned`` copy
    doesn't parse, saying where. Only those: one the host already reads as empty, left as it is,
    is read as empty after adopting too, and mustn't block adopting an edit beside it."""
    broken = unparseable(tree, pinned)
    if not broken:
        return
    where = []
    for name in broken:
        try:
            config.loads_toml((tree[name] or b"").decode("utf-8"))
        except UnicodeDecodeError:
            where.append(f"{name}: not UTF-8")
        except ValueError as e:  # config.TooDeep says "nested too deep to read"
            where.append(f"{name}: {term.printable(str(e))}")
    raise Unparseable(f"{_unparseable_note(broken)} ({'; '.join(where)}) — nothing adopted")


def _refuse_unmet_floor(tree: dict[str, bytes | None]) -> None:
    """Raise :class:`NeedsNewerFoldyard` when ``tree`` declares a floor this fy doesn't meet."""
    from . import __version__, compat

    minimum = (merged_toml(tree).get("project") or {}).get("min_foldyard_version")
    if isinstance(minimum, str) and compat.floor_unmet(__version__, minimum):
        raise NeedsNewerFoldyard(
            f"this foldyard.toml needs foldyard >= {minimum}, and you have {__version__} — "
            "nothing adopted: adopting it would stop every fy but `fy config` until you "
            "upgrade. Upgrade first (`uv tool upgrade foldyard`), then adopt."
        )


def adopt(cfg: config.Config, *, reviewed: str | None = None, baseline: str | None = None) -> Drift:
    """Adopt the working tree: copy it into a NEW generation of the pin, then point the marker at
    it. THE moment of trust in this module — every other path only ever reads what this wrote.
    Returns the (now clean) drift.

    ``reviewed`` is the tree digest the operator was SHOWN (the prompt, the TUI modal). This
    re-reads the tree, so without it an edit landing between the review and the answer — the box
    writing the checkout while the operator reads — would be adopted unseen, which is the channel
    this module exists to close. A mismatch raises :class:`ReviewStale`; the caller asks again
    over the new tree. ``fy config adopt`` passes nothing: it IS the operator's explicit answer.

    ``baseline`` is the same guarantee for the OTHER side of a first adoption's comparison. What
    the operator reviewed there was not this config but its diff against main's adopted copy
    (:func:`main_baseline`) — "adopting grants nothing new" is a statement about main, and it stops
    being true the moment main adopts something else. Both sides move on their own: a second
    terminal running ``fy config adopt`` on main, or the supervisor's own gate, is enough, and the
    tree digest cannot see it. So the baseline is re-read here too and a move is
    :class:`ReviewStale` like any other — including main's pin disappearing, where the comparison
    shown has no basis left at all. Only checked when a baseline was SHOWN: passing ``None``
    (main's own first adoption, or a worktree cut before main was adopted) keeps the existing
    behaviour, and there the operator read the whole config rather than a diff against it.

    Staged whole, switched once (see :data:`GENERATIONS`): every file lands in a fresh directory
    that no reader can see yet, the directory is renamed into place, and only then does the marker
    move. Absence stays state for free — a file the tree doesn't have is simply never written into
    the generation, so it can't be inherited from the copy this one replaces. An interrupted adopt
    leaves an orphan staging dir and the PREVIOUS generation still selected, never a mixture.

    A worktree's adoption then seeds its keyless posture from main for each agent it first gives
    a ``keyless`` — all of them at its FIRST adoption (no pin before this one), and later the one a
    newly copied ``foldyard.local.toml`` brings (:func:`_after_adoption`). Here rather than in each
    caller because every adoption comes through here — ``add``, the launch gate's prompt, ``fy
    config adopt``, the TUI — and a door that forgot to seed left a box with ``claude``/``codex``/
    ``copilot`` off.
    """
    _require_host()
    drift = inspect(cfg)
    if not cfg.worktree:  # its worktrees root, as the tree about to be adopted declares it
        machine = merged_toml(drift.tree).get("machine")
        root = machine.get("worktrees_root") if isinstance(machine, dict) else None
        if why := config.nesting_conflict(cfg.repo_root, root):
            raise NestedProject(f"{why} — nothing adopted")
    elif (placed := config.placement(cfg.repo_root)) is not None and placed.kind == "stray":
        raise NotRegistered(
            f"{term.printable(str(cfg.repo_root))} is in {term.printable(str(placed.main))}'s "
            "worktrees root but isn't a worktree your computer registered, so its config is never "
            f"read — nothing adopted. `fy worktree add {term.printable(placed.name)}` in "
            f"{term.printable(str(placed.main))} registers it"
        )
    if reviewed is not None and drift.tree_digest() != reviewed:
        raise ReviewStale(
            f"foldyard.toml changed again since it was reviewed ({reviewed} → "
            f"{drift.tree_digest()}) — nothing adopted; review the new version"
        )
    if baseline is not None:
        current = main_baseline(drift)
        if current is None or current.digest != baseline:
            now = current.digest if current is not None else "nothing adopted for main"
            raise ReviewStale(
                f"the config the host runs for main changed since this was measured against it "
                f"({baseline} → {now}) — nothing adopted; review the new comparison"
            )
    if blocking := drift.unadoptable:
        raise Unparseable(f"{_refused_note(blocking, blocks=True)} — nothing adopted")
    _refuse_unparseable(drift.tree, drift.pinned)
    _refuse_unmet_floor(drift.tree)
    target = pin_dir(cfg)
    gens = target / GENERATIONS
    gens.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=gens, prefix=".staging-"))
    try:
        for name in PINNED_FILES:
            data = drift.tree[name]
            if data is not None:
                _write_file(staging / name, data)
        gen = f"gen-{staging.name.removeprefix('.staging-')}"
        os.rename(staging, gens / gen)  # the generation becomes visible, complete, in one step
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    # The marker goes LAST and names the generation, so an interrupted adopt leaves the previous
    # pointer in force (or, on a first adoption, "not adopted") — never a marker over a partial
    # snapshot.
    _write_file(
        target / ADOPTED_MARKER,
        json.dumps(
            {
                "adopted": datetime.now(UTC).isoformat(timespec="seconds"),
                "checkout": str(cfg.repo_root),
                "worktree": cfg.worktree,
                "digest": digest(drift.tree),
                "generation": gen,
            },
            indent=2,
        ).encode()
        + b"\n",
    )
    _prune_generations(gens, keep=gen)
    before = (
        dataclasses.replace(cfg, toml=merged_toml(drift.pinned)) if drift.pinned_exists else None
    )
    _after_adoption(dataclasses.replace(cfg, toml=merged_toml(drift.tree)), before)
    return inspect(cfg)


def forget(cfg: config.Config) -> bool:
    """Drop ``cfg``'s adoption entirely — for a checkout that is GONE (``fy worktree remove``), or
    a pin found at the path of one that doesn't exist yet. True when there was one to drop.

    The pin is keyed by checkout path (:func:`pin_dir`), so a later checkout at the same path — a
    worktree re-added under the same name — would otherwise inherit an adoption nobody made for
    it. The marker goes FIRST, in one unlink: from that moment a reader sees "never adopted" (and
    fails closed) rather than a generation half-deleted under it. The pin dir is host state under
    ``~/.foldyard/adopted/``, outside every mount; a link there is unlinked, never followed."""
    _require_host()
    target = pin_dir(cfg)
    if not os.path.lexists(target):
        return False
    _remove(target)
    return True


def drop(pin: Path) -> None:
    """Remove one adoption folder, found by its path under :func:`_pin_root` (`fy prune` lists them
    by that, not by a config). The marker goes first, as in :func:`forget`; a link is unlinked,
    never followed. Anything not directly in the root is refused."""
    _require_host()
    if pin.parent.resolve() != _pin_root().resolve() or pin.name in ("", ".", ".."):
        raise ValueError(f"{pin} isn't an adoption under {_pin_root()}")
    _remove(pin)


def _remove(pin: Path) -> None:
    """The marker first, in one unlink, so a reader sees "never adopted" from then on; a link is
    unlinked, never followed."""
    if pin.is_symlink():
        pin.unlink()
        return
    (pin / ADOPTED_MARKER).unlink(missing_ok=True)
    shutil.rmtree(pin)


def _after_adoption(adopted: config.Config, before: config.Config | None) -> None:
    """What an adoption sets going, with ``adopted`` the just-adopted config and ``before`` the one
    it replaces (``None`` at a first adoption): for a worktree, main's keyless posture mirrored in
    for each agent this adoption first gives a ``keyless`` (:func:`foldyard.keyless.seed_posture`,
    which skips main and never raises). In this process, before the gate's re-run: the seed writes
    the posture FILE, which the re-run ``fy box up`` and the supervisor read fresh. Lazy: keyless
    reaches devmode, which imports this module."""
    from . import keyless

    keyless.seed_posture(adopted, before=before)


def revert(cfg: config.Config) -> list[str]:
    """Restore the working tree to the adopted copy — the answer to "I didn't write this". Returns
    one human line per file acted on.

    A tree file the pin records as ABSENT (the classic case: a ``foldyard.local.toml`` conjured
    inside the box, gitignored so `git status` never showed it) is moved ASIDE into the pin dir
    rather than deleted: revert must be safe to choose in a hurry, and that file might have been
    the operator's own."""
    _require_host()
    drift = inspect(cfg)
    if not drift.pinned_exists:
        raise SystemExit("✗ nothing adopted yet for this checkout — `fy config adopt` first.")
    target = pin_dir(cfg)
    done: list[str] = []
    for name in PINNED_FILES:
        old, new = drift.pinned[name], drift.tree[name]
        if old == new:
            continue
        path = cfg.repo_root / name
        if old is None:
            aside = target / f"removed-{name}"
            _write_file(aside, new or b"")
            path.unlink(missing_ok=True)
            done.append(f"removed {name} (it wasn't in the adopted copy) — kept a copy at {aside}")
        else:
            _write_file(path, old)
            done.append(f"restored {name} from the adopted copy")
    return done


# ── the adopt / revert / ignore gate ──────────────────────────────────────────────────


def _stale_key_notes(cfg: config.Config, tree: dict[str, bytes | None]) -> list[str]:
    """Lines flagging keys the TREE declares that read as security config but are IGNORED
    (:data:`foldyard.exposure.IGNORED_KEYS`) — printed at the decision moment, because a diff
    that edits a dead key looks exactly like a security change and adopting it changes nothing.
    That is how a `[proxy] allow` edit got reviewed, adopted, and did nothing while the box's
    egress stayed refused. Best-effort: the gate must never break on its own footnote."""
    try:
        from . import exposure

        tree_cfg = dataclasses.replace(cfg, toml=merged_toml(tree))
        shared, local = (_parse(tree[name]) for name in PINNED_FILES)
        with config.using(tree_cfg):
            ignored = exposure._ignored(tree_cfg, shared, local)
    except Exception:  # pragma: no cover — defensive: a report must not block the gate
        return []
    notes = []
    for key, values, fix, _origin in ignored:
        n = len(values)
        notes.append(
            f"  ⚠ NB {key} ({n} entr{'y' if n == 1 else 'ies'}) is IGNORED — nothing consumes it."
        )
        notes.append(f"     {fix}")
    return notes


def identity_note(toml: dict, identity: dict) -> str:
    """What a worktree's ``toml`` declares among the identity keys that is NOT read
    (:func:`config.ignored_identity`), as one sentence — ``""`` when nothing is. A worktree is
    always its main's project, so a branch's ``[project].name`` changes nothing, and adopting it
    would look like a rename that did nothing: said at the decision moment (:func:`resolve`) and on
    the ``adopted config`` doctor row. The values are the checkout's: shown inert."""
    ignored = config.ignored_identity(toml, identity)
    if not ignored:
        return ""
    keys = ", ".join(f"{key} = {term.printable(repr(value))}" for key, value in ignored)
    project = term.printable(str(identity.get("project", {}).get("name", "")))
    return (
        f"{keys} {'is' if len(ignored) == 1 else 'are'} not read: a worktree is always in its main "
        f"checkout's project ({project}), and its state, ports and VM are main's"
    )


def _identity_notes(cfg: config.Config, tree: dict[str, bytes | None]) -> list[str]:
    """:func:`identity_note` for the TREE about to be adopted, as the review prints it.
    Best-effort, like :func:`_stale_key_notes`: the gate must never break on its own footnote."""
    try:
        note = identity_note(merged_toml(tree), cfg.identity)
    except Exception:  # pragma: no cover — defensive: a report must not block the gate
        return []
    return [f"  ⚠ NB {note}."] if note else []


def resolve(
    cfg: config.Config,
    *,
    interactive: bool,
    prompt: Callable[[str], str],
    echo: Callable[[str], None],
) -> str:
    """Settle ``cfg``'s config drift before the host acts on it. Returns a status:

      - ``"clean"`` — the tree matches the adopted copy (the normal case; silent).
      - ``"pinned"`` — nothing was adopted yet, so the tree was adopted now (first run).
      - ``"adopted"`` / ``"reverted"`` — the operator chose one.
      - ``"ignored"`` — the operator deferred: the ADOPTED copy stays in force and the prompt
        returns next time. Also what an unparseable answer settles on — the safe default is the
        one that changes nothing.
      - ``"unresolved"`` — drift with no TTY (the detached supervisor launch, CI): warn loudly,
        keep running the adopted copy, resolve later on a host terminal.
      - ``"unadopted"`` — NOTHING adopted yet and no TTY: nothing was adopted, and there is no
        reviewed copy to fall back on either. :func:`gate` refuses the launch verb on this one.
      - ``"refused"`` — NOTHING adopted yet, the operator said adopt, and :func:`adopt` refused
        (it changed since it was shown, it needs a newer foldyard, or it doesn't parse) — or a
        file in it isn't read (:attr:`Drift.unadoptable`), so adopting wasn't offered at all.
        Refused at the launch like ``"unadopted"``, but there WAS a terminal, so it says so.

    Pure but for the injected ``prompt``/``echo``, like ``keyless.ensure_cred`` — tests drive it
    with no real stdin."""
    if config.in_box():
        return "clean"
    drift = inspect(cfg)
    if not drift.pinned_exists:
        # Nothing adopted for this checkout. Usually a genuinely fresh one — but it is ALSO what a
        # lost adoption looks like (an upgrade that moves the store, a moved checkout, a pruned
        # ~/.foldyard), and adopting on sight turns that into "the host silently took whatever the
        # tree said". That happened for real: an operator answered `ignore` at `fy up`, a version
        # change orphaned the pin, and `fy box up` adopted the declined config seconds later. So on
        # a terminal it is ACKNOWLEDGED — Enter is still enough, but it can't pass unseen.
        echo(f"▶ nothing adopted yet for this checkout [{drift.label}].")
        echo(f"  Adopting means the host runs THIS config: {drift.tree_digest()}, {size(drift)}.")
        # …and what it actually SAYS. A first adoption used to print a digest and a line count,
        # which is not something anyone can decide on: against main where there's a reviewed
        # baseline, otherwise the config itself with the comments stripped out.
        base = main_baseline(drift)
        echo(f"  {first_adoption_headline(drift, base)}")
        rows = first_adoption_rows(drift, base)
        if rows:
            echo(term.paint_diff(rows, color=term.color_enabled(sys.stderr)))
            echo("  What these declarations let the host DO: `fy config widenings`.")
        for note in _stale_key_notes(cfg, drift.tree) + _identity_notes(cfg, drift.tree):
            echo(note)
        if not interactive:
            # No TTY ⇒ nobody read it, so it does not get adopted. Adopting here was the same
            # unattended-config channel this module exists to close, reached from the other end:
            # the detached supervisor launch (or a scripted `fy up`) would hand the host whatever
            # the tree said, with the acknowledgement above scrolling past in a log file. The
            # launch gate turns this status into a refusal — see :func:`gate`.
            echo(
                "  No terminal here, so nothing was adopted — the host won't run a config nobody "
                "has read. On your computer: `fy config diff`, then `fy config adopt`."
            )
            return "unadopted"
        if drift.unadoptable:  # adopting can only be refused: don't offer it
            echo("✗ nothing adopted — fix that file, then run this again.")
            return "refused"
        answer = prompt("  [a]dopt (default) · [q]uit: ").strip().lower()
        # EXACT matches only, as for drift below: anything but Enter / a / adopt declines. Declining
        # is not "ignore" — with nothing adopted there is nothing else to run, so the host runs
        # NOTHING for this checkout and the launch stops here (see :func:`gate`).
        if answer not in ("", "a", "adopt"):
            echo("  (not adopted — your computer runs nothing for this checkout until you adopt.)")
            return "declined"
        try:
            # Both sides of what was shown: the tree, and — when the review WAS a diff against main
            # — the main pin it was measured against. See :func:`adopt`.
            adopt(
                cfg,
                reviewed=drift.tree_digest(),
                baseline=base.digest if base is not None else None,
            )
        except (ReviewStale, NeedsNewerFoldyard, Unparseable) as e:
            echo(f"✗ {e}")
            return "refused"
        echo("✓ adopted — later edits need `fy config adopt` (`fy up`/`fy host restart` ask).")
        return "pinned"
    if not drift.changed:
        return "clean"

    echo(f"⚠ foldyard.toml changed since the host adopted it [{drift.label}] — {drift.summary()}")
    rows = drift.diff_rows()
    if rows:
        # Colored here too, not just in `fy config diff`: this is the moment someone decides, and
        # a wall of monochrome context lines is where a one-line insertion hides.
        echo(term.paint_diff(rows, color=term.color_enabled(sys.stderr)))
    for note in _stale_key_notes(cfg, drift.tree) + _identity_notes(cfg, drift.tree):
        echo(note)
    echo(
        "  This file drives host-side credential injection and egress capture, and ANYTHING that "
        "can write the checkout can change it — so the host keeps running the adopted copy."
    )
    if not interactive:
        echo(
            "  No terminal here, so nothing was adopted. On your computer: `fy config diff`, then "
            "`fy config adopt` (accept) or `fy config revert` (put the file back)."
        )
        return "unresolved"
    # Adopt is offered only where it can succeed: a file that isn't read stops it (unadoptable).
    can_adopt = not drift.unadoptable
    offer = "[a]dopt · " if can_adopt else ""
    answer = prompt(f"  {offer}[r]evert the file · [i]gnore for now (default): ").strip().lower()
    # EXACT matches only. A prefix test read "abort" as adopt and "reset" as revert — the two
    # words someone reaches for when they want out, mapped to the two irreversible-ish answers,
    # one of which hands the host a config nobody reviewed. Anything unrecognised falls through
    # to ignore, which changes nothing and asks again.
    if can_adopt and answer in ("a", "adopt"):
        try:
            adopt(cfg, reviewed=drift.tree_digest())
        except (ReviewStale, NeedsNewerFoldyard, Unparseable) as e:
            echo(f"✗ {e}")
            return "unresolved"
        echo("✓ adopted — the host now runs the working tree's config.")
        return "adopted"
    if answer in ("r", "revert"):
        for line in revert(cfg):
            echo(f"✓ {line}")
        return "reverted"
    echo("  (ignored — still running the adopted copy; you'll be asked again next time.)")
    return "ignored"


# Set on the process a gate re-runs after an adoption (see :func:`_rerun_with_adopted_config`).
RERUN_ENV = "FOLDYARD_ADOPTION_RERUN"


def _rerun_with_adopted_config(verb: str, rerun: bool) -> None:
    """After an adoption at the gate, start ``verb`` again in a fresh process. The ambient config
    on the host IS the adoption, but this process read it before the operator adopted: caches,
    and constants bound at import (``machine.MACHINE``/``BACKEND``…), all hold
    the pre-adoption config. Clearing caches can't reach the constants; a fresh process does. The
    re-run's own gate finds nothing to do, and ``rerun`` stops it re-running again regardless."""
    config.clear_caches()
    if rerun:
        return
    print(f"▶ {verb}: continuing with the adopted config…", file=sys.stderr, flush=True)
    sys.stdout.flush()
    os.environ[RERUN_ENV] = "1"
    # -P: a re-run of a `python -m foldyard …` (from a checkout) must not pick up a planted
    # `foldyard/` there either (selfspawn); for a console-script run it changes nothing.
    os.execv(sys.executable, [sys.executable, "-P", *sys.orig_argv[1:]])


def gate(verb: str) -> str:
    """The launch-path gate: resolve the ACTIVE checkout's config drift before ``verb`` brings any
    host daemon up. Called by ``supervisor.ensure_background`` (so `fy up` / `fy box up` / `fy
    claude` all inherit it) and by ``supervisor.main`` (`fy host`), on the operator's own terminal.

    Best-effort about ITS OWN failures: a broken gate must never be what stops the yard starting —
    the supervisor still reconciles from the pin either way, so failing here loses the prompt, not
    the boundary. The deliberate exceptions: nothing adopted — ``"unadopted"`` (no terminal to adopt
    on), ``"declined"`` (the operator said no) or ``"refused"`` (:func:`adopt` said no) — and a
    worktree the host has no record of. Each is
    REFUSED rather than waved through: the host would run nothing for that checkout, so starting
    its box would only produce one with no proxy. The fix is one command, and it is in the
    message."""
    if config.in_box():
        return "clean"
    rerun = os.environ.pop(RERUN_ENV, None) is not None  # consumed: never inherited by children
    try:
        from . import devmode, worktree_registry

        wt = config.active_worktree()
        if wt and wt not in worktree_registry.checkouts(devmode.main_repo()):
            # The supervisor won't serve a worktree it has no record of (worktree_registry), so
            # bringing one up here would only produce a box with no proxy. Say what fixes it.
            raise SystemExit(
                f"✗ {verb}: worktree '{wt}' isn't registered with your computer, so it won't run "
                "anything for it.\n"
                f"  Check it is yours, then `fy worktree add {wt}` (it asks before registering)."
            )
        cfg = devmode.worktree_config(wt)
        status = resolve(
            cfg,
            interactive=sys.stdin.isatty(),
            prompt=input,
            echo=lambda m: print(m, file=sys.stderr, flush=True),
        )
        if status == "unadopted":
            raise SystemExit(
                f"✗ {verb}: this checkout's foldyard.toml has never been adopted, and there is no "
                "terminal here to adopt it on.\n"
                "  Run `fy config adopt` on your computer (`fy config diff` first), then retry."
            )
        if status == "refused":
            raise SystemExit(
                f"✗ {verb}: not started — adopting this checkout's config was refused (the ✗ "
                "above says why), and nothing is adopted for it.\n"
                "  Once that's dealt with: `fy config diff`, then `fy config adopt` — or retry and "
                "adopt at the prompt."
            )
        if status == "declined":
            raise SystemExit(
                f"✗ {verb}: not started — nothing is adopted for this checkout.\n"
                "  When you're ready: `fy config diff`, then `fy config adopt` — or retry and "
                "adopt at the prompt."
            )
        if status in ("pinned", "adopted"):
            _rerun_with_adopted_config(verb, rerun)
        return status
    except SystemExit:
        raise
    except Exception as e:  # pragma: no cover — defensive: never block a launch verb
        print(f"⚠ {verb}: couldn't check foldyard.toml against the adopted copy ({e})", flush=True)
        return "error"
