# Git as a boundary: scope

Status: **explored and prototyped on 2026-12-31; nothing is built.** Both levels below ran end to
end in a prototype, level 1 also in a real VM. What hasn't been tried is a Mac: see
[What isn't verified](#what-isnt-verified). This page takes over from
[git-guard-scope.md](./git-guard-scope.md) on how to protect `.git`; that page keeps the record of
the first spike, the report, and `fy share`. Related:
[ADR-0021](./adrs/0021-per-kernel-git-index-split.md) (the shared index),
[ADR-0023](./adrs/0023-no-host-executed-code-from-the-repo-mount.md) (no host-executed code from the
repo mount), [ADR-0033](./adrs/0033-a-to-box-and-a-from-box-beside-the-checkout.md) (the two one-way
folders). The kit: [git-boundary-spike-kit/](./git-boundary-spike-kit/).

## In short

- **Protecting parts of a shared `.git` can't work.** With `config`, `hooks/`, `commondir` and every
  pointer locked, a box still ran its own command in your git four ways, and made your git show you
  something false seven ways.
- **So stop sharing it.** Your computer keeps its repository and the box gets one of its own. Only
  commits and branch names cross, through a checked transfer that git itself was designed to make
  safe.
- **Level 1, own git, shared files.** Your `.git` stays where it is, an ordinary folder. The VM
  can't see into it, and the box's own repository is mounted at the same path. Files are shared as
  today, and your git app should see nothing new but a remote called `box`.
- **Level 2, no shared files.** The box has its own checkout on the VM's disk. Its work reaches you
  as branches named `box/<branch>`, and nothing changes on your computer until you merge.
- Both use the same transfer (the **airlock**), so it is the piece to build first.

## Why locking parts of `.git` isn't enough

The first scope listed what makes git run something (`config`, `hooks/`, `modules/`, `commondir`,
the pointers) and looked for a way to lock those. `denylist-attacks.sh` takes that as done and lets
the box write only the rest. The results are the same on git 2.43.0, 2.56.1 and 2.98.0:

| the box writes | then you | result |
| -- | -- | -- |
| an `exec` line in the todo list of a rebase you stopped in | `git rebase --continue` | **its command runs** |
| a whole stopped rebase you never started (`git status` advertises it) | `git rebase --continue` | **its command runs** |
| a bare repository in a subdirectory, with no `.git` anywhere | have a git prompt in that folder | **its command runs** |
| a `.git` in a subdirectory | the same | **its command runs** |
| a "skip this file" bit in the index | `git status`, `git diff` | a changed `Makefile` isn't shown |
| `refs/remotes/origin/main` | `git log origin/main..feat`, then push | lists 1 commit, sends 3 |
| `refs/replace/*` | `git show feat`, then push | shows a harmless version, sends the other |
| the bytes of a stored object | `git worktree add` of the main you had pushed | the box's `Makefile`, with exit code 0 |
| a forged commit-graph | `git log main..feat` | the bad commit is missing |
| `info/exclude` | `git status` | a planted `.envrc` isn't shown |
| `refs/stash` | `git stash pop` | applies the box's change |

And one that reaches the root of the checkout: once `git add .` has recorded a planted repository as
a submodule entry, a plain `git status` at the top runs its command (`gitlink-matrix.sh`;
CVE-2026-154724 is this trick).

The second half of the table matters as much as the first. If the tool you review with can be made
to lie, reviewing the box's work before you run it isn't a defence.

Git's own documentation says the same. `gitsecurityboundary(7)`, new in git 2.98: "there is no way
to verify by inspection that the binary files in an untrusted object database are safe, so the
repository must be re-cloned through the transport layer rather than trusted in place." The
transport is the one place where git expects a hostile other side. Both levels are that sentence,
applied.

## The airlock: how commits cross

A bare repository on your computer, outside every share, that holds exactly what the box has been
shown and what it sent back. Nothing from the box reaches your repository until the airlock has
accepted it.

```
 your computer                                                        the box
 ┌──────────────┐  fetch   ┌─────────────┐   to-box/  (read-only)   ┌──────────────┐
 │ your .git    │ ───────▶ │ airlock.git │ ───── N.pack, N.json ──▶ │ the box's    │
 │              │ ◀─────── │ (you only)  │ ◀──── N.pack, N.json ─── │ own .git     │
 └──────────────┘ checked  └─────────────┘   from-box/              └──────────────┘
```

**What crosses.** A pack file (objects) and a small JSON file (branch names, commit ids, which
branch each checkout is on). The box sends only its branches. It gets your branches, remote-tracking
branches and tags. No config, hooks, index, stash, reflog or replace refs go either way. That also
closes a leak: today a box can read a token in a remote's URL, and anything you committed and then
dropped.

**What the airlock does with it.** It reads the files without following links, refuses anything that
isn't a regular file of a sane size, and checks every name and id. The pack goes to
`git index-pack --strict` on a pipe, into a quarantine folder, as `git receive-pack` treats a push.
Then it checks that every commit is built only on things the box sent or had been shown, and that no
new submodule entry appears. Only then does your repository fetch from it, as from any remote.

**Why not a bundle, or a patch.** `git fetch <file>` first tries the file as a pointer: a "bundle"
whose one line is `gitdir: /path/to/another/repo` makes your git fetch *that* repository
(`bundle-attack.sh`, all three gits). So the bundle `fy share` was going to use has the same hole,
even when you copy it somewhere the box can't write; it should use this instead. Patches lose merges
and commit ids, and `git apply` has written outside the tree more than once (CVE-2023-23946,
CVE-2023-25652). A patch is the right way to *show* you a change, not to carry it.

**Who moved the branch.** Each side sends its value and the last value both had, so a move is never
a guess. A branch is replaced only if yours hasn't moved since; if both moved, yours stays and the
box's is at `box/<branch>`. A replaced value stays in your reflog, and a deleted branch at
`refs/fy/gone/<branch>`.

`airlock-test.sh` covers ordinary work (commits, amend, rebase, branch switches, staged work carried
over, both sides committing at once, linked worktrees), the attacks above, and 17 hand-made hostile
transfers: 57 checks, all passing on the three git versions. With `CONTROL=1` the box shares your
`.git` as it does today, and the attack checks fail as they should.

**Files staged that nobody staged.** This is the everyday cost of one `.git` shared by two systems,
and two repositories remove its cause: your index is only ever written on your computer, where git's
own lock works. The transfer still has to get one thing right. The prototype first moved the branch
and then updated the index, and an app holding the lock in between left the whole commit showing as
staged, for good. It now takes git's lock before it moves anything, puts the transfer off if it
can't, and changes only the paths the box's commit changed. `staged-test.sh` commits from the box 25
times under a program that never stops refreshing the repository: nothing is ever staged that you
didn't stage. One case is real rather than spurious: if you staged a file and the box then committed
it, your version stays staged, and the transfer says so.

| time taken, native disk | foldyard's repository (306 commits, 463 files) | a synthetic one (3,000 commits, 40,000 files) |
| -- | -- | -- |
| set up, once | 2.8 s | 20 s |
| a box commit reaching you | 0.25 s | 0.7 s |
| your commit reaching the box | 0.25 s | 0.4 s |
| a check that finds nothing | 0.04 s | 0.04 s |

These leave out the wait for the next check, which depends on how often the supervisor looks.

## Level 1: own git, shared files

The checkout is shared as it is now. Your `.git` stays an ordinary folder in the same place, and
nothing in the VM can see into it. The box mounts its own repository, on the VM's disk, at that same
path. Every path git writes down (such as the pointer in a linked worktree) is then valid on both
sides, each leading to its own repository.

Two things have to be enforced: nothing in the VM goes into your `.git`, and nothing in the VM makes
a new name that your git would read as `.git`.

**On every host, a rule in the guest's kernel** (`nodotgit.bpf.c`, a small BPF security module
loaded by guest root at boot). On shared folders it refuses entering a directory called `.git`, and
creating, renaming, removing or writing that name in any spelling macOS or Windows would accept. The
first spike's guard was a mount, and died when your computer renamed a file under it. This goes by
name, so there is nothing to detach, and it covers worktrees made later.

**On Linux and WSL2, your computer's kernel too** (`linux-qemu.sh`, `linux-mask.py`). QEMU runs in a
mount namespace where your `.git` is an empty read-only folder and each worktree's pointer is
read-only. It needs no root, a worktree made later can be added while the VM runs, and it holds
against guest root. macOS has no equivalent.

| tried | result |
| -- | -- |
| 34 attacks on a shared `.git` with no rule | 28 land |
| the same with the rule, 9p: from the box, from a `--privileged --pid=host` sibling, from a guest root shell | 0 land |
| the same on virtiofs, from the box and the sibling, after your computer renamed `config` and moved `.git` away and back | 0 land |
| the **first spike's guard** on that same virtiofs, after one `git config` on your computer | the box sets `core.hooksPath` and your git reads it, as on macOS |
| the first spike's guard on 9p, after one `git config` | still holds, but the box reads a torn `config` and its git stops working |
| Linux masking alone, no rule, from guest root | your `.git` can't be read or changed; a new `.git` in a subdirectory lands, which is what the rule is for |
| an arm64 guest, the same compiled rule, 9p and virtiofs, from guest root | 0 land |
| the whole workflow in the VM, on 9p and on virtiofs: commits both ways, a linked worktree, `git status` clean on both sides | works |

The virtiofs here is QEMU with `virtiofsd`, not Apple's server. The guest side is the same Linux
code, which is where the first guard broke, and it broke here in the same way.

**What you'd notice:**

- A commit takes a moment to appear on the other side, instead of being there at once.
- If you and the box commit to one branch at the same moment, you get `main` and `box/main` to
  merge.
- The box can't `git init` or `git clone` inside the checkout. That affects tools that clone into
  the project (`pip install -e git+…` into `src/`, CMake's `FetchContent`, Composer from source).
  Those folders need a volume, as `node_modules` has.
- `fy worktree add` still works in the box, but as a request. The box can't write a worktree's
  `.git`, so it asks in its next transfer; your computer makes the branch, the record and the
  pointer, with no files and no hooks, and the box then writes the files. This is prototyped and
  tested. Removing one would go the same way. Claude Code's own worktrees (`.claude/worktrees/`) are
  made by plain git, so that folder needs a volume in the box, or its worktree hook pointed at `fy`.
- A stack container that mounts the checkout gets "permission denied" on `.git`: `git describe` in a
  service fails, and so does a build context read in the VM that doesn't ignore `.git`.
- The box's git config is its own. What you set on one side doesn't show on the other.

**What it would let foldyard remove.** Most of ADR-0021 exists because two kernels write one `.git`:
the index shim, its refusals, the ref-race checks, `githeal`. With two repositories there is nothing
to race on.

**What it doesn't close:**

- **The files themselves.** The box still writes your `Makefile`, `package.json`, `.envrc` and
  `.vscode/tasks.json`, and your tools run them. Git stops being the way in; the shared files don't.
  No boundary can close this fully, since harmful code can sit in the application itself. What it
  leaves you is review, which is why git has to tell the truth. The short list worth a notice is
  what runs on your computer without you choosing it: editor tasks, `.envrc`, hooks.
- **Hooks kept in tracked files.** If your own config says `core.hooksPath = .husky`, your git runs
  a file the box can edit. Your computer would have to run those hooks in the box, or `fy doctor`
  name them.
- **A bare repository in a subdirectory**, which needs no `.git`. `safe.bareRepository = explicit`
  in your global git config stops it. That is the default from git 3.0; until then it is a doctor
  row.
- **Someone with root in the guest's kernel** can unload the rule. It stands where the VM firewall
  does. Like the firewall, it has to be loaded before any container starts, and a VM where it isn't
  has to refuse to start the box.

## Level 2: no shared files

The box's checkout is on the VM's disk, at the same path, so compose files and scripts still work.
Nothing of yours is mounted. The airlock runs with `--no-follow`: branches arrive as `box/<branch>`,
beside `origin/<branch>` in your git app, and your files, branches and `HEAD` don't move until you
merge.

It closes everything above, including the files, because nothing the box writes is on your disk
until you bring it there. It needs neither the guest rule nor the masking. `level2-test.sh` passes 8
checks on the three git versions.

- **Uncommitted work** can cross too: the box's `snap` commits a copy to `fy-wip/<branch>` through
  an index of its own, leaving the agent's staging alone. That answers why ADR-0021 turned this
  model down (uncommitted work living only on a VM disk that gets recreated).
- **Ignored files stay behind**, `.env` included. A stack that needs one has to be given it
  explicitly, which is arguably better, and is certainly a change.
- **A place to look before merging.** `fy` can list what a branch touches that your tools would run
  (`review` in the prototype:
  `box/feat: 3 files; your computer may run .envrc, .vscode/tasks.json`), read from commits, before
  any of it is a file on your disk.
- **`foldyard.toml` is no longer the box's to edit in place**, which would simplify the rules around
  the adopted config.
- **It should be faster**, since the box works on its own disk. Not measured here.

**What it costs:** you can't open the box's files in your own editor as they change. You attach the
editor to the box, or wait for a branch. And it is wide work inside foldyard: worktrees, compose
mounts and every path keyed on the main checkout.

**The transfer needs no mount either.** The prototype uses ADR-0033's two folders, which hold only
opaque files. The same bytes could go over `limactl shell`'s pipe, and then nothing at all is
shared.

## Choosing

|  | today | level 1 | level 2 |
| -- | -- | -- | -- |
| the box can run something through your git | yes | only through hooks in tracked files | only through those, once merged |
| the box can make your git lie to you | yes | no | no |
| the box can change files your tools run | yes | yes | only when you merge |
| you see the box's edits live | yes | yes | through an attached editor |
| commits appear | at once | after a check | after a check, as `box/*` |
| depends on | nothing | the guest rule, plus masking on Linux | only the airlock |
| work in foldyard | none | medium | large |

**Recommendation: the airlock, then level 1.** The maintainer reads the box's uncommitted changes as
they happen, in a git app, and the two sides' git falling out of step is the daily annoyance. Level
1 keeps the first and removes the cause of the second. Level 2 stays as a later mode for work you
trust less.

### Pushing

The box doesn't push today. It has no credential for it, the proxy refuses a push whatever
credential comes with it, and the GitHub App is set up without write access to contents. The airlock
allows something in between: **your computer pushes what the airlock accepted**, to `box/<branch>`
only, on rules you set. The box still holds nothing that can push, and a change to
`.github/workflows/` or another file on the list can wait for you.

What that would share with everyone else is less about colleagues checking a branch out than about
what runs by itself when it lands:

- **CI runs before any reviewer looks**, bots included. A job that runs on a push or a pull request,
  runs code from the branch, and holds a secret gives that secret to whatever the box wrote.
- **Review bots read what the box wrote**, so they can be talked round. They are good at mistakes
  and weaker against an attacker, and two of them may fail together. They shouldn't count as the
  approval.
- **The main branch has to need a person.** If it needs only a passing check, whatever can push can
  also merge.

## Options set aside

| option | why |
| -- | -- |
| locking more parts of `.git`, or making the list longer | the table at the top; there's no knowing when the list is complete |
| read-only mounts in the guest | the first spike, and the virtiofs and 9p rows above. Also untested: whether `.GIT/config` gets round one on a Mac's case-insensitive disk |
| symlinks to files outside, locked with macOS's immutable flag | protects `config` and `hooks/` only, so the table still applies |
| **your repository outside the checkout, `.git` a one-line file** | works (`FY_MOVED=1`, the same 57 checks), and on macOS the one file could be locked with the immutable flag. Kept in reserve: it is the only host-side lock macOS offers, but it changes your checkout and needs every git app to follow the pointer |
| a filesystem of ours over `.git` (FUSE) | a second slow layer for every git operation, to enforce a list we can't know is complete |
| settings that switch hooks and `fsmonitor` off for your git | each covers some commands; git apps with their own library ignore them |
| file sync (Mutagen, rsync) | leaves out only a *folder* called exactly `.git`: a `.git` file or `.GIT` still syncs |
| a read-only share with a writable layer in the VM | Linux doesn't define what happens when the files underneath change |

## What others do

- **Docker Sandboxes** (`--clone`) is level 2: your repository read-only, a private clone in the VM,
  and a `sandbox-<name>` remote on your side
  ([docs](https://docs.docker.com/sandboxes-cli/workflows/git/)). Its own host-side git still ran
  repository-controlled config until 0.50.0 (CVE-2026-121614): foldyard's git on your computer has
  to be as careful as the airlock.
- **container-use** keeps a private fork and adds a `container-use` remote.
- **Codex, Cursor and Claude Code's sandbox runtime** deny writes to parts of `.git`. ai-jail did,
  and was beaten through `commondir`, a worktree's pointer, and by renaming `.git`
  (CVE-2026-160020).

## What isn't verified

- **A Mac.** The rule ran on arm64 and on virtiofs, but not under `vz` with Apple's virtiofs server,
  whose disk is also case-insensitive. This is the one result that decides level 1:

  ```bash
  docs/git-boundary-spike-kit/run.sh   # a throwaway VM, deleted at the end; needs a baked base
  ```

  Every round after the control should end `3 landed`, and every last check say `ok`. It passed on a
  Linux host over 9p, compiling the rule in the guest. It makes 36 attacks: the two added since the
  table use the name `.GIT/config`, which only a disk like a Mac's would find.

- **Git apps.** Fork, VS Code and others haven't been opened on such a checkout. Level 1 leaves an
  ordinary `.git`, so there is little to go wrong; the `box` remote is the one new thing they would
  show.

- **Speed in a real VM.** This VM had no hardware virtualisation, so only the native timings mean
  anything.

- **What the prototype doesn't do:** shallow clones, submodules, Git LFS objects, moving existing
  stashes and linked worktrees across, two transfers at once, cleaning up old ones, a size limit per
  box.

- **Moving an existing project over.** Its `.git` has been the box's to write, so it is re-fetched
  rather than kept, with only harmless config keys carried across and the rest listed for you.
  Stashes, reflogs and hooks need a decision each.

- **`git index-pack` reading hostile bytes on your computer.** It is the parser every `git fetch`
  uses, and what git means to be safe. It could still run confined (Seatbelt, bubblewrap) at little
  cost.

## Phases

1. **Now, whatever is decided:** a doctor row for `safe.bareRepository`; `fy share` on the airlock's
   transfer instead of a bundle.
2. The Mac run above.
3. The airlock, used first by `fy share`, where a mistake costs least.
4. Level 1, experimental, for new projects first: the guest rule (which changes the provisioning id,
   so every VM is recreated or upgraded once), the Linux masking, the box's repository, the
   supervisor's check. `fy verify` gains the attack list.
5. Level 2, experimental.
6. Once level 1 is the default: retire ADR-0021's shim and what goes with it.

## Decisions

Following from the maintainer's answers to the first draft, and theirs to overrule:

- **Level 1 first**, for the reasons under [Choosing](#choosing).
- **In level 1 the box's commits move your branch**, as now. The files are shared, so if your branch
  stayed behind, everything the box had committed would show as your uncommitted changes. In level 2
  the box only ever gets `box/*`.
- **Worktrees made from the box stay**, as a request your computer carries out.

Open:

1. Whether your computer may push `box/*` by itself, and what holds a push back (see
   [Pushing](#pushing)).
2. Whether a transfer that changes files your computer runs unasked gives a notice, or nothing.
3. Whether `git commit` in the box waits for your computer to take it, so it behaves as today, or
   returns at once.
4. Whether macOS is content with a rule in the guest's kernel, or should also move the repository
   out and lock the pointer.
5. The setting's name: `[project] git = "shared" | "own" | "branches"` is a first guess.
