#!/usr/bin/env bash
# How long a box commit takes to be on your side, and what the split costs once: `timing.sh <repo>`.
set -euo pipefail
KIT=$(cd "$(dirname "$0")" && pwd); W=$(mktemp -d); trap 'rm -rf "$W"' EXIT; ST=$W/state
export HOME=$W GIT_CONFIG_NOSYSTEM=1; git config --global user.name x; git config --global user.email x@x; git config --global safe.directory '*'
git clone -q --no-local "$1" "$W/proj"; cd "$W/proj"; mkdir -p "$W/boxgit"
now() { date +%s%N; }; ms() { echo "$(( ($(now) - $1) / 1000000 )) ms"; }
H() { python3 -I "$KIT/airlock.py" host "$1" "$W/proj" "$ST" >/dev/null; }
echo "$(git rev-list --count HEAD) commits, $(git ls-files | wc -l) files, $(du -sh .git | cut -f1) .git"
F=$(git ls-files | sed -n 1p)
t=$(now); H split; echo "split:            $(ms "$t")   (once)"
t=$(now); H publish; echo "first publish:    $(ms "$t")   (once; $(du -h "$ST/to-box/1.pack" | cut -f1) pack)"
unshare -m bash -c "mount --bind $W/boxgit $W/proj/.git; cd $W/proj; now() { date +%s%N; }; ms() { echo \$(( (\$(now) - \$1) / 1000000 )) ms; }
  B() { python3 -I $KIT/airlock.py box \$1 $W/proj $ST >/dev/null; }
  t=\$(now); B seed; echo \"seed the box:     \$(ms \$t)   (once)\"
  for i in 1 2 3; do echo \$i >>$F; git commit -qam \"box \$i\"; done; t=\$(now); B send; echo \"box send:         \$(ms \$t)\""
t=$(now); H take; echo "take:             $(ms "$t")"
t=$(now); H take; echo "take, nothing new: $(ms "$t")"
echo y >>$F; git commit -qam yours; t=$(now); H publish; echo "publish a commit: $(ms "$t")"
t=$(now); H publish; echo "publish, nothing new: $(ms "$t")"
unshare -m bash -c "mount --bind $W/boxgit $W/proj/.git; cd $W/proj; t=\$(date +%s%N); python3 -I $KIT/airlock.py box apply $W/proj $ST >/dev/null; echo \"box apply:        \$(( (\$(date +%s%N) - t) / 1000000 )) ms\""
[ -z "$(git status --porcelain)" ] && echo "status clean" || echo "STATUS DIRTY"
