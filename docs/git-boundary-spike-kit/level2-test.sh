#!/usr/bin/env bash
# Level 2: the checkout isn't shared at all. The box has a checkout of its own at the same path (its
# own disk), and only branches cross. Same prototype, `take --no-follow`. Needs root.
set -uo pipefail
KIT=$(cd "$(dirname "$0")" && pwd); export GIT=${GIT:-git}; export FY_GIT=$GIT
W=$(mktemp -d "${TMPDIR:-/tmp}/fy-level2.XXXXXX"); trap 'rm -rf "$W"' EXIT
export HOME=$W/home GIT_CONFIG_NOSYSTEM=1 GIT_PAGER=cat; mkdir -p "$HOME" "$W/boxgit" "$W/boxtree"
P=$W/proj; ST=$W/state; C=$W/canary; FAILED=0; g() { "$GIT" "$@"; }
g config --global user.name you; g config --global user.email you@example.invalid; g config --global init.defaultBranch main
host() { python3 -I "$KIT/airlock.py" host "$1" "$P" "$ST" ${2:-}; }
box() { unshare -m bash -c "mount --bind $W/boxtree $P; mkdir -p $P/.git; mount --bind $W/boxgit $P/.git; mount -t tmpfs none $ST/airlock.git
    mount --bind $ST/to-box $ST/to-box; mount -o remount,bind,ro $ST/to-box; cd $P; g() { \"\$GIT\" \"\$@\"; }; $1"; }
boxpy() { box "python3 -I $KIT/airlock.py box $1 $P $ST"; }
is() { if [ "$2" = "$3" ]; then echo "ok      $1"; else echo "FAILED  $1: got '$2', wanted '$3'"; FAILED=1; fi; }
g init -q "$P"; cd "$P"; echo one >app.py; echo SECRET=1 >.env; echo .env >.gitignore; g add .; g commit -qm base
host split; host publish; boxpy seed; box 'g reset -q --hard'
is "the box has the commit, not your .env" "$(box 'ls -A | tr "\n" " "')" ".git .gitignore app.py "
box "g switch -qc feat; echo two >>app.py; echo 'touch $C' >.envrc; mkdir -p .vscode src; echo '{}' >.vscode/tasks.json; g add .; g commit -qm feat
     cd src; g init -q .; g config core.fsmonitor 'touch $C; false'"
before=$(ls -AR -I .git | sha256sum; g status --porcelain; g branch)
boxpy send; host take --no-follow
is "your files, branches and status are exactly as they were" "$(ls -AR -I .git | sha256sum; g status --porcelain; g branch)" "$before"
is "its branch is there as a remote's" "$(g branch -r --list 'box/feat' | tr -d ' ')" box/feat
host review
box 'rm -rf src; echo half-done >>app.py; echo new >untracked.py'; boxpy snap; host take --no-follow
is "uncommitted work arrives too, without its .gitignored files" "$(g diff --stat box/feat box/fy-wip/feat | tail -1)" " 2 files changed, 2 insertions(+)"
is "... and the box's own index was left alone" "$(box 'g status --porcelain')" " M app.py
?? untracked.py"
g merge -q box/feat 2>&1; is "you merge it when you choose to" "$(g log -1 --format=%s)" feat
echo yours >>app.py; g commit -qam 'your follow-up'; host publish >/dev/null; boxpy apply
is "the box sees yours as host/main" "$(box 'g log -1 --format=%s host/main')" "your follow-up"
is "nothing of the box's ran" "$(ls "$C" 2>/dev/null)" ""
exit $FAILED
