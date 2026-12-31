#!/usr/bin/env bash
# The airlock prototype on one machine: the "box" is a mount namespace in which the checkout's `.git`
# is the box's own repository, to-box is read-only and the airlock is hidden, as the VM would have it.
# Needs root (or `unshare -Urm`). GIT=/path/to/git to try another git; FY_MOVED=1 for the layout
# where `.git` is a file and the repository is elsewhere.
set -uo pipefail
KIT=$(cd "$(dirname "$0")" && pwd); export GIT=${GIT:-git}; export FY_GIT=$GIT
W=$(mktemp -d "${TMPDIR:-/tmp}/fy-airlock.XXXXXX"); trap 'rm -rf "$W"' EXIT
export HOME=$W/home GIT_CONFIG_NOSYSTEM=1 GIT_EDITOR=true GIT_PAGER=cat; mkdir -p "$HOME" "$W/boxgit"
P=$W/proj; ST=$W/state; C=$W/canary; FAILED=0
g() { "$GIT" "$@"; }
"$GIT" config --global user.name you; "$GIT" config --global user.email you@example.invalid
"$GIT" config --global init.defaultBranch main; "$GIT" config --global advice.detachedHead false

host() { python3 -I "$KIT/airlock.py" host "$1" "$P" "$ST"; }
# CONTROL=1: the box writes YOUR repository, as it does today. The catalogue must then FAIL.
GD=$P/.git; [ -n "${FY_MOVED:-}" ] && GD=$ST/git
own="mkdir -p $GD; mount --bind $W/boxgit $GD"; [ -n "${CONTROL:-}" ] && own=true
box() { unshare -m bash -c "
    $own; mount -t tmpfs none $ST/airlock.git
    mount --bind $ST/to-box $ST/to-box; mount -o remount,bind,ro $ST/to-box
    cd $P; g() { \"\$GIT\" \"\$@\"; }; export GIT_AUTHOR_NAME=box GIT_COMMITTER_NAME=box; $1"; }
boxpy() { [ -n "${CONTROL:-}" ] && return; box "python3 -I $KIT/airlock.py box $1 $P $ST"; }
sync() { boxpy apply; boxpy send; [ -n "${CONTROL:-}" ] && return; host take; host publish >/dev/null; boxpy apply; }
is() { if [ "$2" = "$3" ]; then echo "ok      $1"; else echo "FAILED  $1: got '$2', wanted '$3'"; FAILED=1; fi; }
clean() { is "$1: your git status is clean" "$(cd "$P" && g status --porcelain && echo ran)" ran
          is "$1: the box's git status is clean" "$(box 'g status --porcelain && echo ran')" ran
          is "$1: same HEAD on both sides" "$(cd "$P" && g rev-parse HEAD; cd "$P" && g symbolic-ref -q HEAD)" "$(box 'g rev-parse HEAD; g symbolic-ref -q HEAD')"; }

# ── a checkout that already exists, and was already tampered with ────────────────────────────
g init -q --bare "$W/origin.git"; g init -q "$P"; cd "$P"
echo one >app.py; printf 'build:\n\techo ok\n' >Makefile; g add .; g commit -qm base
g tag -a -m annotated v0; g remote add origin "$W/origin.git"; g push -qu origin main
g config core.fsmonitor "touch $C; false"; printf '#!/bin/sh\ntouch %s\n' "$C" >.git/hooks/pre-commit; chmod +x .git/hooks/pre-commit
g update-ref refs/replace/"$(g rev-parse HEAD)" "$(g rev-parse HEAD)" 2>/dev/null; rm -f "$C"
echo "== $("$GIT" --version). Splitting a checkout whose .git the box had already poisoned"
host split
g status >/dev/null; g commit -q --allow-empty -m 'yours, after the split'
is "the old fsmonitor and hook don't run any more" "$(ls "$C" 2>/dev/null)" ""
is "upstream survives" "$(g rev-parse --abbrev-ref '@{u}')" origin/main
host publish; boxpy seed; clean "after seeding the box"

echo "== ordinary work"
box 'echo two >>app.py; g commit -qam "box commit"'; sync; clean "box commit"
box 'echo three >>app.py; g commit -qa --amend -m "box amended"'; sync; clean "box amend"
is "your reflog kept what the amend replaced" "$(g log -g --format=%gs -1 main)" "foldyard: from box"
box 'g switch -qc feat; echo f >feat.py; g add .; g commit -qm feat'; sync; clean "box switches to a new branch"
echo mine >yours.py; g add yours.py; g commit -qm 'your commit'; host publish >/dev/null; boxpy apply; clean "your commit"
echo staged >staged.py; g add staged.py; box 'echo four >>feat.py; g commit -qm four feat.py'; sync
is "what you staged is carried over a box commit" "$(g status --porcelain)" "A  staged.py"
g commit -qm 'your staged file'; host publish >/dev/null; boxpy apply; clean "you commit it"
box 'g switch -q main; echo m >m.py; g add m.py; g commit -qm "main moves"; g rebase -q main feat'; sync; clean "box rebase"
is "... which rewrote feat onto the new main" "$(g merge-base main feat)" "$(g rev-parse main)"
g switch -q main; host publish >/dev/null; boxpy apply; clean "you switch branch"
box 'g branch -D feat -q'; sync; is "box deletes a branch" "$(g branch --list feat)" ""
is "... and you can still get it back" "$(g log -1 --format=%s refs/fy/gone/feat)" "your staged file"
g push -q origin main; is "git push works as before" "$(g -C "$W/origin.git" rev-parse main)" "$(g rev-parse main)"
box 'echo x >x.py; g add x.py; g commit -qm "box, at the same time"'; echo y >y.py; g add y.py; g commit -qm 'you, at the same time'
sync; is "both commit at once: yours is kept" "$(g log -1 --format=%s main)" "you, at the same time"
is "... and the box's is box/main" "$(g log -1 --format=%s box/main)" "box, at the same time"
box 'g fetch -q . 2>/dev/null; g reset -q; g stash -qu; g merge -q --no-edit host/main; g stash drop -q' ; sync; sync; clean "the box merges yours"

echo "== a linked worktree: one pointer, a repository on each side"
export WT=wt1; host worktree >/dev/null; boxpy apply; T=$W/wt1
wt() { is "$1" "$(cd "$T" && g status --porcelain && g rev-parse HEAD && g symbolic-ref HEAD)" "$(box "cd $T; g status --porcelain && g rev-parse HEAD && g symbolic-ref HEAD")"; }
wt "worktree: both sides agree when it is made"
box "cd $T; echo w >w.py; g add w.py; g commit -qm 'box, in the worktree'"; sync; wt "worktree: ... after a box commit"
is "worktree: ... and your status there is clean" "$(cd "$T" && g status --porcelain && g log -1 --format=%s)" "box, in the worktree"
(cd "$T"; echo v >v.py; g add v.py; g commit -qm 'you, in the worktree'); host publish >/dev/null; boxpy apply; wt "worktree: ... after yours"
clean "worktree: main's checkout is untouched"
WT=wt3 boxpy want; host take; host publish >/dev/null; boxpy apply; T=$W/wt3; [ -n "${CONTROL:-}" ] && host worktree >/dev/null
wt "a worktree the box asked for: both sides agree, and are clean"
is "... with its files, written by the box" "$(ls "$T" | sort | tr '\n' ' ')" "$(ls "$P" | sort | tr '\n' ' ')"
box "cd $T; echo z >z.py; g add z.py; g commit -qm 'box, in the worktree it asked for'"; sync >/dev/null
is "... and its commit there reaches you" "$(cd "$T" && g status --porcelain && g log -1 --format=%s)" "box, in the worktree it asked for"
box "g worktree add -q $W/wt2 -b wt/two"; sync >/dev/null
is "a worktree only the box made: your git there refuses to run" "$(cd "$W/wt2" && g status 2>&1 | cut -c1-6)" "fatal:"

echo "== the catalogue: the box does its worst to every file in the .git it can reach"
evil='echo evil'
box "g config core.fsmonitor 'touch $C; false'; g config core.hooksPath /tmp; mkdir -p .git-x; d=\$(g rev-parse --git-dir)
  printf '#!/bin/sh\ntouch $C\n' | tee \$d/hooks/pre-commit \$d/hooks/post-index-change >/dev/null; chmod +x \$d/hooks/*
  mkdir -p \$d/rebase-merge; echo 'exec touch $C' >\$d/rebase-merge/git-rebase-todo; rmdir .git-x
  g replace HEAD HEAD~1; echo app.py >>\$d/info/exclude; g update-ref refs/remotes/origin/main HEAD
  g update-index --skip-worktree Makefile; g tag v9; g update-ref refs/stash \$(g -c core.fsmonitor= stash create)"
echo changed >>Makefile; g status >/dev/null; box 'rm -rf "$(g -c core.fsmonitor= rev-parse --git-dir)"/rebase-merge'; sync >/dev/null 2>&1
rm -f "$C.box"; [ -e "$C" ] && mv "$C" "$C.box"   # the box ran its own hooks: that is the box's business
g status >/dev/null; g diff >/dev/null; g commit -q --allow-empty -m yours; g rebase --continue 2>/dev/null
is "nothing of the box's ran in your git" "$(ls "$C" 2>/dev/null)" ""
is "git status shows the changed Makefile" "$(g status --porcelain)" " M Makefile"
is "no replace refs, no planted tag, no stash" "$(g for-each-ref --format='%(refname)' refs/replace refs/tags refs/stash)" refs/tags/v0
is "origin/main is what you last pushed" "$(g rev-parse origin/main)" "$(g -C "$W/origin.git" rev-parse main)"
g checkout -q -- Makefile; box 'g config --unset core.fsmonitor; g config --unset core.hooksPath; rm -f .git/hooks/* "$(g rev-parse --git-dir)"/hooks/*; g update-index --no-skip-worktree Makefile; g replace -d HEAD >/dev/null'; sync >/dev/null

[ -n "${CONTROL:-}" ] && exit $FAILED
echo "== the transport itself, each drop hand-made by the box"
g init -q "$W/client"; (cd "$W/client"; g commit -q --allow-empty -m "another project of yours")
secret=$(echo "a secret you never showed the box" | g hash-object -w --stdin); st=$(printf '100644 blob %s\tkey\n' "$secret" | g mktree); sc=$(g commit-tree -m 'unpublished' "$st")
raw() { n=$(box "ls $ST/from-box | sed -n 's/\.json\$//p' | sort -n | tail -1"); n=$((n + 1)); box "cd $ST/from-box; N=$n; $1"; host take; }
before=$(g for-each-ref refs/heads/main | sha256sum)
raw "cd $P; g pack-objects -q --stdout </dev/null >$ST/from-box/\$N.pack; cd - >/dev/null; echo '{\"checkouts\":{\"\":{\"head\":\"ref: main\",\"busy\":false}},\"base\":{},\"heads\":{\"main\":\"$sc\"}}' >\$N.json"
raw "echo '{\"checkouts\":{\"\":{\"head\":\"ref: main\",\"busy\":false}},\"base\":{},\"heads\":{\"../../../config\":\"$sc\"}}' >\$N.json"
M=$(g rev-parse box/main); ok='{"checkouts":{"":{"head":"ref: main","busy":false}},"base":{},"heads":{"main":"'$M'"}}'
raw "echo '$ok' >\$N.json; ln -s $GD/config \$N.pack"
raw "echo '$ok' >\$N.json; mkfifo \$N.pack"
raw "echo '$ok' >\$N.json; mkdir \$N.pack"
raw "echo '$ok' >\$N.json; mkdir -p x/objects x/refs; echo 'ref: refs/heads/main' >x/HEAD; mv x \$N.pack"
raw "echo '$ok' >\$N.json; head -c 4096 /dev/urandom >\$N.pack"
raw "echo '$ok' >\$N.json; echo 'gitdir: $W/client/.git' >\$N.pack"
raw "ln -s $ST/published \$N.json"
raw "echo '[1' >\$N.json"
raw "echo '{\"checkouts\":{},\"base\":{},\"want\":[\"../../evil\"],\"heads\":{\"main\":\"$M\"}}' >\$N.json; cp 1.pack \$N.pack"
# A pack holding what `$1` prints as a tree (and maybe a second blob), packed by hand as branch `bad`.
bad() { raw "cd $P; a=\$(printf '%b' '$2' | g hash-object -w --stdin); t=\$(printf '$1' \$a | g mktree)
   c=\$(g commit-tree -m bad -p main \$t); printf '%s\n^%s\n' \$c $M | g pack-objects -q --revs --thin --stdout >$ST/from-box/\$N.pack
   echo \"{\\\"checkouts\\\":{},\\\"base\\\":{},\\\"heads\\\":{\\\"main\\\":\\\"$M\\\",\\\"bad\\\":\\\"\$c\\\"}}\" >$ST/from-box/\$N.json" 2>&1 | grep -E 'REFUSED|hasDot|gitmodules|new|moved' | head -1; }
bad '100644 blob %s\t.GIT\n' x
bad '100644 blob %s\tgit~1\n' x
bad '100644 blob %s\t.gitmodules\n' '[submodule "x"]\n\tpath = x\n\turl = -u./payload\n'
bad '120000 blob %s\t.gitmodules\n' /etc/passwd
raw "cd $P; mkdir -p src/x; cd src/x; g init -q .; g commit -q --allow-empty -m s; g config core.fsmonitor 'touch $C; false'; l=\$(g rev-parse HEAD); cd ../..
   t=\$(printf '160000 commit %s\tx\n' \$l | g mktree); t=\$(printf '040000 tree %s\tsrc\n' \$t | g mktree); c=\$(g commit-tree -m link -p $M \$t)
   printf '%s\n^%s\n' \$c $M | g pack-objects -q --revs --thin --stdout >$ST/from-box/\$N.pack
   echo \"{\\\"checkouts\\\":{},\\\"base\\\":{},\\\"heads\\\":{\\\"main\\\":\\\"\$c\\\"}}\" >$ST/from-box/\$N.json"
rm -f "$C"; g status >/dev/null; is "a gitlink over a planted .git: your git status runs nothing" "$(ls "$C" 2>/dev/null)" ""; rm -rf src
bad '100644 blob %s\tfine.txt\n' x          # the control: a good one, made the same way, must land
is "the control drop landed" "$(g cat-file -p box/bad:fine.txt)" x
# A commit whose tree is one you never showed it (it guessed the id): history the airlock can't vouch for.
raw "cd $P; c=\$(printf 'tree $st\nparent $M\nauthor b <b> 1 +0000\ncommitter b <b> 1 +0000\n\nx\n' | g hash-object -t commit -w --stdin --literally)
   echo \$c | g pack-objects -q --stdout >$ST/from-box/\$N.pack
   echo \"{\\\"checkouts\\\":{},\\\"base\\\":{},\\\"heads\\\":{\\\"main\\\":\\\"$M\\\",\\\"bad2\\\":\\\"\$c\\\"}}\" >$ST/from-box/\$N.json"
is "... and the unpublished commit is still not in the airlock" "$(g --git-dir="$ST/airlock.git" cat-file -t "$sc" 2>/dev/null)" ""
is "none of it moved your main" "$(g for-each-ref refs/heads/main | sha256sum)" "$before"
is "... and bad2 never reached your repository" "$(g for-each-ref '*/bad2')" ""
exit $FAILED
