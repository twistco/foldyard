#!/usr/bin/env bash
# A git app that keeps refreshing your repository, while the box commits: does `git status` ever show
# staged files nobody staged? Two rounds: one lock held across a transfer, then a busy app throughout.
set -uo pipefail
KIT=${KIT:-$(cd "$(dirname "$0")" && pwd)}; export GIT=${GIT:-git}; export FY_GIT=$GIT N=${N:-25}
W=$(mktemp -d "${TMPDIR:-/tmp}/fy-staged.XXXXXX"); trap 'touch "$W/stop"; wait; rm -rf "$W"' EXIT
export HOME=$W/home GIT_CONFIG_NOSYSTEM=1 GIT_PAGER=cat; mkdir -p "$HOME" "$W/boxgit"; P=$W/proj; ST=$W/state; BAD=0
g() { "$GIT" "$@"; }; g config --global user.name you; g config --global user.email you@example.invalid; g config --global init.defaultBranch main
host() { python3 -I "$KIT/airlock.py" host "$1" "$P" "$ST"; }
box() { unshare -m bash -c "mount --bind $W/boxgit $P/.git; mount -t tmpfs none $ST/airlock.git; cd $P; g() { \"\$GIT\" \"\$@\"; }; $1"; }
send='python3 -I '$KIT'/airlock.py box send '$P' '$ST' >/dev/null'
staged() { g diff --cached --name-only | tr '\n' ' '; }
say() { if [ -z "$2" ]; then echo "ok      $1"; else echo "FAILED  $1: $2"; BAD=1; fi; }
g init -q "$P"; cd "$P"; for i in $(seq 200); do echo "$i" >"f$i"; done; g add .; g commit -qm base
host split; host publish >/dev/null; box "python3 -I $KIT/airlock.py box seed $P $ST >/dev/null"

box "echo one >>f1; echo n >new1; g add .; g commit -qm one; $send"
touch .git/index.lock; host take | cut -c1-150; rm -f .git/index.lock             # an app has the lock
say "a transfer while an app holds the index lock: nothing half done" "$(staged)"
host take | cut -c1-150
say "... and it arrives once the lock is gone" "$(staged)$([ "$(g log -1 --format=%s)" = one ] || echo 'commit missing')"

echo mine >f2; echo mine >f3; g add f2 f3; box "echo theirs >f3; echo x >>f4; g add f3 f4; g commit -qm two; $send"; host take | cut -c1-150
is="$(staged)"; [ "$is" = "f2 f3 " ] && is=""; say "you had f2 and f3 staged, the box commits f3 and f4: only yours stay staged" "$is"
g reset -q; g checkout -q -- f2; box "g reset -q; $send"; host take >/dev/null

(while [ ! -e "$W/stop" ]; do touch -c "$P/f$((RANDOM % 200 + 1))"; "$GIT" -C "$P" status >/dev/null 2>&1; done) & # the app
seen=0; for i in $(seq "$N"); do
  box "echo $i >>f$i; echo $i >n$i; g rm -q --cached f$((i + 100)); mv f$((i + 100)) m$i; g add .; g commit -qm c$i; $send"
  host take >/dev/null; [ -z "$(staged)" ] || seen=$((seen + 1))
done
for _ in 1 2 3; do host take >/dev/null; sleep 0.2; done; touch "$W/stop"; wait
[ "$seen" = 0 ] || r="staged files after $seen of $N"; say "$N box commits under an app that never stops refreshing" "${r:-}"
say "at the end: same commit, nothing staged, nothing changed" "$(g status --porcelain | head -3)$([ "$(g log -1 --format=%s)" = "c$N" ] || echo ' last commit missing')"
exit $BAD
