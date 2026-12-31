#!/usr/bin/env bash
# A submodule entry (gitlink) plus a planted `.git` makes a plain `git status` at the ROOT of your
# checkout run the box's command. Which settings stop it, per git command: RAN or held.
set -u; G=${GIT:-git}; W=$(mktemp -d); trap 'rm -rf "$W"' EXIT; export HOME=$W GIT_CONFIG_NOSYSTEM=1; C=$W/canary
"$G" config --global user.name x; "$G" config --global user.email x@x; "$G" config --global init.defaultBranch main
t() { if [ -e "$C" ]; then echo "  RAN   $1"; else echo "  held  $1"; fi; rm -f "$C"; }
echo "$("$G" --version)"; "$G" init -q "$W/r"; cd "$W/r"; echo a >a; "$G" add a; "$G" commit -qm a
mkdir -p src/x; (cd src/x; "$G" init -q .; echo f >f; "$G" add f; "$G" commit -qm s; "$G" config core.fsmonitor "touch $C; false"); rm -f "$C"
"$G" status >/dev/null; t "a planted src/x/.git, no gitlink: git status at the root"
"$G" add . 2>/dev/null; t "you: git add . (which records the gitlink)"
"$G" status >/dev/null; t "then git status at the root"
"$G" commit -qm link; rm -f "$C"
for o in diff.ignoreSubmodules=dirty submodule.src/x.ignore=all safe.bareRepository=explicit core.fsmonitor=false; do
  echo "-c $o"
  for c in "status" "diff HEAD" "commit -qam z" "stash" "add -A ."; do "$G" -c "$o" $c >/dev/null 2>&1; t "  git $c"; done
done
