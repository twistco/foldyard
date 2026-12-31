#!/usr/bin/env python3
"""A prototype of two repositories over one checkout, for docs/git-boundary-scope.md. NOT foldyard
code: it exists to find out what the design gets wrong. `take --no-follow` is level 2: the box's
checkout is its own, and its branches only ever arrive as `box/*`.

    <checkout>/.git      your computer's repository, where it always was. The VM can't see into it.
                         In the box the SAME path holds the box's own repository, so every path git
                         writes down (a worktree's `.git` file) resolves on both sides, each to its
                         own. (FY_MOVED=1 tries the other layout: `.git` is a FILE naming
                         <state>/git.)
    <state>/airlock.git  bare, yours alone: exactly what the box has been shown, plus what it sent.
                         Everything the box sends is parsed and checked here, never in your
                         repository.
    <state>/from-box     the box writes <seq>.pack, then <seq>.json (ADR-0033's from-box)
    <state>/to-box       your computer writes the same; read-only in the VM (ADR-0033's to-box)

A pack carries objects and the JSON carries names, nothing else. Not a bundle: `git fetch <file>`
first tries the file as a `gitdir:` pointer, so a "bundle" the box wrote can name any repository.
Git here never opens a path the box wrote; the bytes go to `index-pack --strict` on a pipe, into a
quarantine directory, which is what `receive-pack` does with a push.

Host verbs: split, publish, worktree, take, review. Box verbs: seed, apply, want, snap, send.
Each side holds, per branch, its own value and the last value both sides had (refs/fy/base/*),
and says it, so "who moved it" is never a guess.
"""

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

GIT = os.environ.get("FY_GIT", "git")
MOVED = bool(os.environ.get("FY_MOVED"))
OID = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
WORKTREE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
MAX_PACK = 2 << 30
MAX_MANIFEST = 4 << 20
ZERO = "0" * 40
# For the airlock: none of the user's config is needed, so none is read.
CLEAN = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}
NO_HOOKS = {
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "core.hooksPath",
    "GIT_CONFIG_VALUE_0": "/dev/null",
}
STRICT = (
    "-c",
    "fetch.fsckObjects=true",
    "-c",
    "core.protectHFS=true",
    "-c",
    "core.protectNTFS=true",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
)


# Files a tool on your computer runs or loads: some on opening the folder, some on the next command.
RUNS = re.compile(
    r"(^|/)(\.vscode|\.idea|\.husky|\.githooks|\.claude|\.cursor|\.devcontainer|\.github/workflows"
    r")/|(^|/)(\.envrc|\.mcp\.json|\.gitattributes|\.gitmodules|\.lfsconfig|lefthook\.ya?ml"
    r"|\.pre-commit-config\.yaml|mise\.toml|\.tool-versions|[Jj]ustfile|Makefile|package\.json"
    r"|CLAUDE\.md|AGENTS\.md|foldyard\.toml|compose\.ya?ml)$|\.code-workspace$"
)


class Refused(Exception):
    pass


class Locked(Refused):
    """Another git has an index lock: nothing was changed, so try the same transfer again later."""


@contextlib.contextmanager
def index_locks(gds, wait=1.0):
    """git's own lock on each index, held BEFORE any branch moves. Moving the branch first and then
    failing to get the lock leaves the whole commit showing as staged, the other way round. While
    it's held no git here can commit, stage or refresh the index."""
    held, end = [], time.monotonic() + wait
    try:
        for gd in gds:
            while True:
                try:
                    os.close(
                        os.open(gd / "index.lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                    )
                    held.append(gd / "index.lock")
                    break
                except FileExistsError:
                    if time.monotonic() > end:
                        raise Locked(f"{gd}/index.lock is held: trying again later") from None
                    time.sleep(0.02)
        yield
    finally:
        for lock in held:
            lock.unlink(missing_ok=True)


def carry_index(d, tree, old, new):
    """Under the lock: move the index from commit `old` to `new`, path by path. A path you staged
    yourself keeps what you staged; every other path the commits differ in becomes `new`'s. Returns
    the paths both of you changed: committing those as staged would undo the other side's."""
    index, tmp = d / "index", d / "fy-index"
    shutil.copyfile(index, tmp)
    env = {"GIT_INDEX_FILE": str(tmp)}
    staged = {}
    for e in git(d, "ls-files", "-s", "-z", env=env, tree=tree).split("\0"):
        if e:
            meta, path = e.split("\t", 1)
            staged[path] = tuple(meta.split()[:2])
    feed, both, none = [], [], ("000000", ZERO)
    it = iter(git(d, "diff-tree", "-r", "-z", "--no-renames", old, new).split("\0"))
    for meta in it:
        if meta.startswith(":"):
            m1, m2, o1, o2, _ = meta[1:].split()
            path = next(it)
            have = staged.get(path, none)
            if have == (m1, o1):
                feed.append(f"{m2} {o2}\t{path}\0")
            elif have != (m2, o2):
                both.append(path)
    # Removals first, so a file can become a folder of the same name.
    feed.sort(key=lambda e: not e.startswith("000000"))
    git(
        d,
        "update-index",
        "--replace",
        "-z",
        "--index-info",
        env=env,
        tree=tree,
        stdin="".join(feed),
    )
    git(d, "update-index", "-q", "--refresh", env=env, tree=tree, ok=True)
    os.replace(tmp, index)
    return both


def git(gd, *args, env=None, ok=False, tree=None, stdin=None, raw=False):
    cmd = [GIT, f"--git-dir={gd}", *([f"--work-tree={tree}"] if tree else []), *args]
    r = subprocess.run(
        cmd,
        env={**os.environ, **(env or {})},
        capture_output=True,
        cwd=tree or "/",
        input=stdin.encode() if isinstance(stdin, str) else stdin,
    )
    r = subprocess.CompletedProcess(
        r.args,
        r.returncode,
        r.stdout if raw else r.stdout.decode(errors="replace"),
        r.stderr.decode(errors="replace"),
    )
    if r.returncode and not ok:
        raise Refused(f"git {' '.join(args[:4])}: {r.stderr.strip()[-400:]}")
    return r if ok else r.stdout if raw else r.stdout.rstrip("\n")


def new_repo(gd):
    """An empty non-bare repository at ``gd``, for a checkout whose ``.git`` file will name it."""
    with tempfile.TemporaryDirectory() as t:
        subprocess.run([GIT, "init", "-q", f"--separate-git-dir={gd}", t], check=True)


def refs(gd, prefix):
    out = git(gd, "for-each-ref", "--format=%(objectname) %(refname)", prefix)
    return {n[len(prefix) :]: o for o, n in (ln.split(" ", 1) for ln in out.splitlines())}


def ancestor(gd, a, b):
    return git(gd, "merge-base", "--is-ancestor", a, b, ok=True).returncode == 0


def read_untrusted(path, limit):
    """A regular file the other side wrote: no link followed, no FIFO waited on, bounded."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(f"{path.name}: not a regular file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise Refused(f"{path.name}: over {limit} bytes")
    return data


def manifest(data):
    """The other side's manifest, reduced to shapes we chose. Anything else refuses the lot."""
    m = json.loads(data)
    heads, base = m["heads"], m["base"]
    if not isinstance(heads, dict) or not isinstance(base, dict) or len(heads) + len(base) > 40000:
        raise Refused("manifest: heads")
    for name, oid in [*heads.items(), *base.items()]:
        if (
            not OID.fullmatch(oid)
            or name.startswith("-")
            or subprocess.run([GIT, "check-ref-format", "refs/heads/" + name]).returncode
        ):
            raise Refused(f"manifest: {name!r}")
    outs = {}
    for wt, c in m["checkouts"].items():
        head = c["head"]
        if not (OID.fullmatch(head) or head.removeprefix("ref: ") in heads):
            raise Refused(f"manifest: HEAD of {wt!r}")
        outs[wt] = {"head": head, "busy": bool(c["busy"])}
    want = m.get("want", [])
    if not isinstance(want, list) or len(want) > 50 or not all(map(WORKTREE.fullmatch, want)):
        raise Refused("manifest: worktree names")
    return {"heads": heads, "base": base, "checkouts": outs, "want": want}


def head_of(gd):
    r = git(gd, "symbolic-ref", "-q", "HEAD", ok=True)
    if r.returncode == 0:
        return "ref: " + r.stdout.strip().removeprefix("refs/heads/")
    return git(gd, "rev-parse", "HEAD")


def busy(gd):
    return any(
        (gd / n).exists()
        for n in (
            "rebase-merge",
            "rebase-apply",
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "sequencer",
        )
    )


def next_seq(d):
    d.mkdir(parents=True, exist_ok=True)
    return 1 + max((int(p.stem) for p in d.glob("*.json") if p.stem.isdigit()), default=0)


def checkouts(gd):
    """id -> (git dir, tree) of this repository's checkouts, from its own records. "" is main."""
    out = {"": (gd, None)}
    for d in sorted((gd / "worktrees").glob("*")):
        out[d.name] = (d, Path((d / "gitdir").read_text().strip()).parent)
    return out


def drop(d, seq, gd, tips, known, body):
    """<seq>.pack, then <seq>.json: the manifest's rename is what makes both visible, so a reader
    never meets half a drop. New names only (ADR-0021)."""
    spec = "\n".join([*{*tips}, *("^" + o for o in {*known})]) + "\n"
    pack = git(
        gd,
        "pack-objects",
        "-q",
        "--revs",
        "--thin",
        "--delta-base-offset",
        "--stdout",
        stdin=spec,
        raw=True,
    )
    (d / f"{seq}.pack").write_bytes(pack)
    tmp = d / f".{seq}.tmp"
    tmp.write_text(json.dumps(body))
    tmp.rename(d / f"{seq}.json")
    return len(pack)


def refuse_gitlinks(gd, env, tips, known):
    """A commit entry (mode 160000) makes plain `git status` at the root run git inside that
    directory, with whatever config a `.git` there has. Allowed only for a path that was already a
    submodule in what you published."""
    spec = "\n".join([*{*tips}, "--not", *(f"--glob={k}" for k in known)]) + "\n"
    new = git(gd, "rev-list", "--stdin", env=env, stdin=spec).split()
    had = set()
    for o in refs(gd, "refs/host/heads/").values():
        had |= {
            ln.split("\t", 1)[1]
            for ln in git(gd, "ls-tree", "-rz", o).split("\0")
            if ln[:6] == "160000"
        }
    out = (
        git(
            gd,
            "diff-tree",
            "--stdin",
            "-r",
            "-z",
            "-m",
            "--root",
            "--no-commit-id",
            env=env,
            stdin="\n".join(new) + "\n",
        )
        if new
        else ""
    )
    it = iter(out.split("\0"))
    for meta in it:
        if meta.startswith(":"):
            path = next(it)
            if meta.split()[1] == "160000" and path not in had:
                raise Refused(f"{path!r} is a new submodule entry: add submodules on your computer")


def unpack(gd, pack, tips, *known, commits=False):
    """Take a pack's bytes into ``gd`` the way `receive-pack` does: indexed and fsck'd in a
    quarantine directory, walked from ``tips`` to prove nothing is missing, and only then moved in.
    ``known``: the refs whose history is taken as whole."""
    with tempfile.TemporaryDirectory(dir=gd / "objects", prefix="incoming-") as q:
        env = {
            **CLEAN,
            "GIT_OBJECT_DIRECTORY": q,
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": f"{gd}/objects",
        }
        if pack[:4] != b"PACK" or len(pack) < 32:
            raise Refused("not a pack")
        if pack[8:12] != b"\0\0\0\0":
            git(gd, *STRICT, "index-pack", "--stdin", "--fix-thin", "--strict", env=env, stdin=pack)
        spec = "\n".join([*{*tips}, "--not", *(f"--glob={k}" for k in known)]) + "\n"
        r = git(gd, "rev-list", "--objects", "--quiet", "--stdin", env=env, stdin=spec, ok=True)
        if r.returncode:
            raise Refused(
                "names something it neither sent nor was shown: " + r.stderr.strip()[:120]
            )
        for t in {*tips} if commits else ():
            if git(gd, "cat-file", "-t", t, env=env).strip() != "commit":
                raise Refused(f"{t[:9]} is not a commit")
        if commits:  # from the box
            refuse_gitlinks(gd, env, tips, known)
        (gd / "objects" / "pack").mkdir(exist_ok=True)
        got = sorted((Path(q) / "pack").glob("pack-*"), key=lambda f: f.suffix == ".idx")
        for f in got:  # the .idx last, as git does: a pack is only seen once its index is there
            f.rename(gd / "objects" / "pack" / f.name)


def settle(gd, main, m, other):
    with index_locks([d for d, _ in checkouts(gd).values()]):
        return settle_locked(gd, main, m, other)


def settle_locked(gd, main, m, other):
    """Fold the other side's branches into this repository. Per branch: L ours, B the last value of
    theirs we folded in, R theirs, S the last value of ours THEY folded in before moving to R. L is
    replaced only when nothing of ours is lost by it: L hasn't moved (L = B), or they moved on from
    exactly L (L = S, what `push --force-with-lease` checks), or R contains it. What is replaced
    stays in the reflog; what is deleted, on refs/fy/gone/."""
    theirs = m["heads"]
    mine = {k: (d, t or main) for k, (d, t) in checkouts(gd).items()}
    was = {k: head_of(d) for k, (d, _) in mine.items()}
    at = {
        k: git(d, "rev-parse", "-q", "--verify", "HEAD", ok=True).stdout.strip()
        for k, (d, _) in mine.items()
    }
    ours, base, said = refs(gd, "refs/heads/"), refs(gd, "refs/fy/base/"), []
    for name in sorted({*theirs, *base}):
        L, B, R, S = ours.get(name), base.get(name), theirs.get(name), m["base"].get(name)
        if L == R:
            pass
        elif L == B or (L and L == S) or (L and R and ancestor(gd, L, R)):
            if R is None and f"ref: {name}" in was.values():
                said.append(f"kept {name}: deleted {other}, checked out here")
                continue
            msg = f"foldyard: from {other}"
            if R is None:
                git(gd, "update-ref", f"refs/fy/gone/{name}", L)
            git(
                gd,
                "update-ref",
                "--create-reflog",
                "-m",
                msg,
                *(
                    ["-d", f"refs/heads/{name}", L]
                    if R is None
                    else [f"refs/heads/{name}", R, L or ZERO]
                ),
            )
            verb = (
                "deleted"
                if R is None
                else "new"
                if L is None
                else "moved"
                if ancestor(gd, L, R)
                else f"rewritten (was {L[:9]})"
            )
            said.append(f"{verb} {name}")
        elif R == B or (L and R and ancestor(gd, R, L)):
            continue  # ours moved, theirs didn't: they take ours
        else:
            said.append(f"DIVERGED {name}: yours kept; {other}'s is {other}/{name}")
            continue
        if R:
            git(gd, "update-ref", f"refs/fy/base/{name}", R)
        else:
            git(gd, "update-ref", "-d", f"refs/fy/base/{name}", ok=True)
    # Each checkout's HEAD and index follow, files untouched: they are the same files already.
    for wt, (d, tree) in mine.items():
        c, here, tag = m["checkouts"].get(wt), was[wt], f" ({wt})" if wt else ""
        mark = d / "fy-base-head"
        if c and not c["busy"] and not busy(d):
            if c["head"] != here and mark.exists() and here == mark.read_text():
                if c["head"].startswith("ref: "):
                    git(
                        d,
                        "symbolic-ref",
                        "-m",
                        f"foldyard: from {other}",
                        "HEAD",
                        "refs/heads/" + c["head"][5:],
                    )
                else:
                    git(
                        d,
                        "update-ref",
                        "--no-deref",
                        "-m",
                        f"foldyard: from {other}",
                        "HEAD",
                        c["head"],
                    )
                said.append(f"HEAD follows to {c['head'].removeprefix('ref: ')}{tag}")
                here = c["head"]
            if here == c["head"]:
                mark.write_text(here)
        now = git(d, "rev-parse", "-q", "--verify", "HEAD", ok=True).stdout.strip()
        if now and at[wt] and now != at[wt]:
            both = carry_index(d, tree, at[wt], now)
            if both:
                said.append(f"you staged and {other} committed{tag}: {', '.join(map(ascii, both))}")
    return said


def state_of(gd, heads):
    return {
        "heads": heads,
        "base": refs(gd, "refs/fy/base/"),
        "checkouts": {
            k: {"head": head_of(d), "busy": busy(d)} for k, (d, _) in checkouts(gd).items()
        },
    }


# ── your computer ────────────────────────────────────────────────────────────────────────────
class Host:
    def __init__(self, tree, state):
        self.tree, self.s = tree, state
        self.gd = state / "git" if MOVED else tree / ".git"
        self.q = state / "airlock.git"
        self.inbox, self.outbox = state / "from-box", state / "to-box"

    def split(self):
        """Give an existing checkout a repository the box never wrote. The old `.git` was the box's
        to write, so it isn't kept: its commits are re-fetched through the transport
        (gitsecurityboundary(7)), and only config keys that run nothing come along."""
        old, self.gd = self.tree / ".git", self.s / "git"
        self.s.mkdir(parents=True, exist_ok=True)
        subprocess.run([GIT, "init", "-q", "--bare", str(self.q)], check=True)
        new_repo(self.gd)
        head = head_of(old)
        git(
            self.gd,
            *STRICT,
            "fetch",
            "-q",
            "--no-tags",
            "--update-head-ok",
            str(old),
            "+refs/heads/*:refs/heads/*",
            "+refs/remotes/*:refs/remotes/*",
            "+refs/tags/*:refs/tags/*",
        )
        keep, left = (
            re.compile(
                r"(remote\..*\.(url|fetch|pushurl)|branch\..*\.(remote|merge|rebase)"
                r"|user\.(name|email)|core\.(filemode|ignorecase|precomposeunicode))"
            ),
            [],
        )
        for entry in git(old, "config", "--local", "--no-includes", "-z", "--list").split("\0"):
            key, _, val = entry.partition("\n")
            if keep.fullmatch(key) and "::" not in val and not val.startswith("-"):
                git(
                    self.gd,
                    "config",
                    "--add" if key.endswith("fetch") else "--replace-all",
                    key,
                    val,
                )
            elif key and not key.startswith(("core.repositoryformat", "core.bare", "core.logall")):
                left.append(key)
        if head.startswith("ref: "):
            git(self.gd, "symbolic-ref", "HEAD", "refs/heads/" + head[5:])
        else:
            git(self.gd, "update-ref", "--no-deref", "HEAD", head)
        git(self.gd, "read-tree", "HEAD", tree=self.tree)
        git(self.gd, "config", "--unset", "core.worktree", ok=True)
        old.rename(self.s / "git.before-split")
        if MOVED:
            old.write_text(f"gitdir: {self.gd}\n")
        else:
            self.gd = self.gd.rename(old)
        (self.gd / "fy-base-head").write_text(head)
        for n, o in refs(self.gd, "refs/heads/").items():
            git(self.gd, "update-ref", f"refs/fy/base/{n}", o)
        # `box` is an ordinary remote: a git app's Fetch works, and reads only the airlock.
        git(self.gd, "config", "remote.box.url", str(self.q))
        git(self.gd, "config", "remote.box.fetch", "+refs/box/heads/*:refs/remotes/box/*")
        return [f"config keys not carried over: {', '.join(left)}"] if left else []

    def publish(self):
        """Show the box your branches, remote-tracking refs and tags. Never your config, index,
        stash, reflogs or anything unreachable from those."""
        git(
            self.q,
            *STRICT,
            "fetch",
            "-q",
            "--prune",
            "--no-tags",
            str(self.gd),
            "+refs/heads/*:refs/host/heads/*",
            "+refs/remotes/*:refs/host/remotes/*",
            "^refs/remotes/box/*",
            "+refs/tags/*:refs/host/tags/*",
            env=CLEAN,
        )
        now = refs(self.q, "refs/host/")
        body = {**state_of(self.gd, refs(self.q, "refs/host/heads/")), "refs": now}
        sig, mark = json.dumps(body, sort_keys=True), self.s / "published"
        if mark.exists() and mark.read_text() == sig:
            return ["nothing new to publish"]
        known = {*refs(self.q, "refs/shown/").values(), *refs(self.q, "refs/box/heads/").values()}
        seq = next_seq(self.outbox)
        size = drop(self.outbox, seq, self.q, now.values(), known, body)
        git(
            self.q,
            "update-ref",
            "--stdin",
            stdin="".join(f"update refs/shown/{n} {o}\n" for n, o in now.items()),
        )
        mark.write_text(sig)
        return [f"published {seq}: {size} bytes"]

    def worktree(self):
        """Register a linked worktree: git makes yours; the box records the same id for itself."""
        name = os.environ["WT"]
        git(self.gd, "worktree", "add", "-q", "-b", f"wt/{name}", str(self.tree.parent / name))
        (self.gd / "worktrees" / name / "fy-base-head").write_text(f"ref: wt/{name}")
        return self.publish()

    def _wanted(self, m):
        """Worktrees the box asked for (`want`): it can't write a `.git`, so your computer makes the
        record, the branch and the pointer, and no files. The box checks those out itself, so none
        of your filters or hooks run on them."""
        for name in m["want"]:
            path, branch = self.tree.parent / name, f"wt/{name}"
            if (self.gd / "worktrees" / name).exists():
                continue
            if os.path.lexists(path):
                raise Refused(f"worktree {name}: something is already there")
            exists = branch in refs(self.gd, "refs/heads/")
            git(self.gd, "worktree", "prune")
            how = [str(path), branch] if exists else ["-b", branch, str(path)]
            git(self.gd, "worktree", "add", "-q", "--no-checkout", *how, env=NO_HOOKS)
            d = self.gd / "worktrees" / name
            git(d, "read-tree", "HEAD", tree=path)
            (d / "fy-base-head").write_text(f"ref: {branch}")
            yield f"made the worktree {name}, as the box asked"

    def take(self, follow=True):
        """One pass over what the box sent. Nothing of it reaches your repository until it is whole,
        fsck-clean and built only on what the box was shown."""
        said, done = [], self.s / "taken"
        last = int(done.read_text()) if done.exists() else 0
        seqs = sorted(
            int(n[:-5]) for n in os.listdir(self.inbox) if re.fullmatch(r"\d{1,15}\.json", n)
        )
        for seq in (s for s in seqs if s > last):
            try:
                m = manifest(read_untrusted(self.inbox / f"{seq}.json", MAX_MANIFEST))
                pack = read_untrusted(self.inbox / f"{seq}.pack", MAX_PACK)
                unpack(self.q, pack, m["heads"].values(), "refs/host/*", "refs/box/*", commits=True)
                old = refs(self.q, "refs/box/heads/")
                cmds = [f"update refs/box/heads/{n} {o}" for n, o in m["heads"].items()]
                cmds += [f"delete refs/box/heads/{n}" for n in old if n not in m["heads"]]
                git(self.q, "update-ref", "--stdin", stdin="\n".join(cmds) + "\n", env=CLEAN)
                git(self.gd, *STRICT, "fetch", "-q", "--prune", "--no-tags", "box")
                if follow:
                    said += settle(self.gd, self.tree, m, "box")
                    said += self._wanted(m)
            except Locked as e:
                said.append(f"not yet {seq}: {e}")
                break
            except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                said.append(f"REFUSED {seq}: {e}")
            done.write_text(str(seq))
        return said

    def review(self):
        """Changes on the box's branches that something on YOUR computer runs, itself or by habit.
        Read from commits in your own repository; no file is written and no filter runs."""
        out = []
        for name, oid in refs(self.gd, "refs/remotes/box/").items():
            base = git(self.gd, "merge-base", "HEAD", oid, ok=True).stdout.strip()
            if not base or base == oid:
                continue
            raw = git(self.gd, "diff-tree", "-r", "-z", "--no-renames", base, oid)
            it = iter(raw.split("\0"))
            seen = [(meta.split(), next(it)) for meta in it if meta.startswith(":")]
            runs = [p for m, p in seen if RUNS.search(p) or m[1] == "120000"]
            out.append(
                f"box/{name}: {len(seen)} files"
                + (
                    f"; your computer may run {', '.join(ascii(p) for p in sorted(runs))}"
                    if runs
                    else ""
                )
            )
        return out


# ── the box ──────────────────────────────────────────────────────────────────────────────────
class Box:
    def __init__(self, tree, state):
        self.tree, self.gd = tree, state / "git" if MOVED else tree / ".git"
        self.inbox, self.outbox = state / "to-box", state / "from-box"

    def seed(self):
        new_repo(self.gd)
        return self.apply(first=True)

    def apply(self, first=False):
        said, done = [], self.gd / "fy-applied"
        last = int(done.read_text()) if done.exists() else 0
        for seq in sorted(int(p.stem) for p in self.inbox.glob("*.json") if int(p.stem) > last):
            m = json.loads((self.inbox / f"{seq}.json").read_text())
            unpack(self.gd, (self.inbox / f"{seq}.pack").read_bytes(), m["refs"].values(), "refs/*")
            cmds = [f"update refs/fy/host/{n} {o}" for n, o in m["refs"].items()]
            cmds += [
                f"update refs/{n} {o}" for n, o in m["refs"].items() if not n.startswith("heads/")
            ]
            cmds += [f"update refs/remotes/host/{n} {o}" for n, o in m["heads"].items()]
            git(self.gd, "update-ref", "--stdin", stdin="\n".join(cmds) + "\n")
            if first:
                (self.gd / "fy-base-head").write_text(head_of(self.gd))
            for wt in m["checkouts"]:
                if wt and not (self.gd / "worktrees" / wt).exists():
                    self._record(wt, m["checkouts"][wt]["head"], m["heads"])
            said += settle(self.gd, self.tree, m, "host")
            if first:
                git(self.gd, "read-tree", "HEAD", tree=self.tree)
                first = False
            done.write_text(str(seq))
        return said

    def _record(self, wt, head, heads):
        """This repository's own record of a worktree your computer made: the files are there, and
        the `.git` in it already names this path."""
        d, tree = self.gd / "worktrees" / wt, self.tree.parent / wt
        d.mkdir(parents=True)
        (d / "commondir").write_text("../..\n")
        (d / "gitdir").write_text(f"{tree}/.git\n")
        (d / "HEAD").write_text(
            f"ref: refs/heads/{head[5:]}\n" if head[:5] == "ref: " else head + "\n"
        )
        (d / "fy-base-head").write_text(head)
        git(d, "read-tree", heads[head[5:]] if head[:5] == "ref: " else head, tree=tree)
        if os.listdir(tree) == [".git"]:  # one this box asked for: its files are the box's to write
            git(d, "checkout-index", "-a", "-q", "-u", tree=tree)

    def want(self):
        """Ask for a worktree (WT=name). It exists once your computer has taken and published."""
        asked = self.gd / "fy-want"
        names = {*(asked.read_text().split() if asked.exists() else []), os.environ["WT"]}
        asked.write_text("\n".join(sorted(names)))
        return self.send()

    def snap(self):
        """Uncommitted work as a commit on `fy-wip/<branch>`, through an index of its own: nothing
        the agent staged, and no file, is touched. .gitignore holds: no node_modules, no .env."""
        with tempfile.TemporaryDirectory() as t:
            env = {
                "GIT_INDEX_FILE": f"{t}/index",
                "GIT_COMMITTER_DATE": "@0 +0000",
                "GIT_AUTHOR_DATE": "@0 +0000",
            }
            git(self.gd, "read-tree", "HEAD", env=env, tree=self.tree)
            git(self.gd, "add", "-A", env=env, tree=self.tree)
            made = git(self.gd, "write-tree", env=env)
            ref = "refs/heads/fy-wip/" + head_of(self.gd).removeprefix("ref: ")
            if made == git(self.gd, "rev-parse", "HEAD^{tree}"):
                git(self.gd, "update-ref", "-d", ref, ok=True)
            else:
                oid = git(
                    self.gd,
                    "commit-tree",
                    "-p",
                    "HEAD",
                    "-m",
                    "foldyard: uncommitted work",
                    made,
                    env=env,
                )
                git(self.gd, "update-ref", ref, oid)
        return self.send()

    def send(self):
        heads = refs(self.gd, "refs/heads/")
        body, asked = state_of(self.gd, heads), self.gd / "fy-want"
        names = asked.read_text().split() if asked.exists() else []
        body["want"] = [n for n in names if not (self.gd / "worktrees" / n).exists()]
        sig, mark = json.dumps(body, sort_keys=True), self.gd / "fy-sent"
        if mark.exists() and mark.read_text() == sig:
            return []
        known = {*refs(self.gd, "refs/fy/host/").values(), *refs(self.gd, "refs/fy/sent/").values()}
        seq = next_seq(self.outbox)
        size = drop(self.outbox, seq, self.gd, heads.values(), known, body)
        git(
            self.gd,
            "update-ref",
            "--stdin",
            stdin="".join(f"update refs/fy/sent/{n} {o}\n" for n, o in heads.items()),
        )
        mark.write_text(sig)
        return [f"sent {seq}: {size} bytes"]


if __name__ == "__main__":
    side, verb, tree, state = sys.argv[1:5]
    who = {"host": Host, "box": Box}[side](Path(tree), Path(state))
    try:
        for line in (
            getattr(who, verb)(*([False] if verb == "take" and "--no-follow" in sys.argv else []))
            or []
        ):
            print(f"  [{side} {verb}] {line}")
    except Refused as e:
        sys.exit(f"  [{side} {verb}] REFUSED: {e}")
