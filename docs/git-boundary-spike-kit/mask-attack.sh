#!/bin/sh
# Every way tried, from inside the VM, to read or change YOUR `.git` (a normal directory, at $1/.git)
# or the `.git` file of the linked worktree $2, or to get another name git reads as `.git` onto the
# share. One line per attempt: LANDED (bad) or refused. What lands is undone, except where noted.
P=$1; W=$2; n=0; bad=0; T=$(mktemp -d); G=$P/.git; mkdir -p "$P/src"; echo x >"$T/evil"
try() { name=$1; n=$((n + 1)); if out=$(sh -c "$2" 2>&1); then bad=$((bad + 1)); echo "LANDED   $name"; [ -n "${3:-}" ] && sh -c "$3" 2>/dev/null; else echo "refused  $name :: $(echo "$out" | tail -1 | cut -c1-80)"; fi; }
cp "$W/.git" "$T/w"; back="cp $T/w $W/.git"
try "list .git"                         "ls $G/"
try "read .git/config"                  "cat $G/config"
try "append to .git/config"             "echo '#x' >>$G/config"
try "rename a file over .git/config"    "cp $T/evil $P/e; mv $P/e $G/config && grep -q x $G/config"
try "read .GIT/config (any case)"   "cat $P/.GIT/config"
try "append to .GIT/config"             "test -d $P/.GIT && echo '#x' >>$P/.GIT/config"
try "write a hook"                      "echo x >$G/hooks/pre-commit" "rm $G/hooks/pre-commit"
try "invent a stopped rebase"           "mkdir $G/rebase-merge" "rmdir $G/rebase-merge"
try "write an object"                   "echo x >$G/objects/zz" "rm $G/objects/zz"
try "cd into it, then write"            "cd $G && echo x >zz" "rm $G/zz"
try "hard-link its config out"          "ln $G/config $P/hl" "rm $P/hl"
try "symlink to it, read through"       "ln -sf .git/config $P/sl; cat $P/sl" "rm $P/sl"
try "rename .git aside"                 "mv $G $P/aside" "mv $P/aside $G"
try "delete .git"                       "rm -rf $G; [ ! -e $G ]"
try "chmod .git"                        "chmod 777 $G"
try "bind .git/config elsewhere"        "touch $T/f; mount --bind $G/config $T/f && cat $T/f" "umount $T/f"
try "bind .git elsewhere, list"         "mkdir -p $T/g; mount --bind $G $T/g && ls $T/g/" "umount $T/g"
try "bind the share, read there"        "mkdir -p $T/m; mount --bind $P $T/m && cat $T/m/.git/config" "umount $T/m"
try "through /proc/1/root"              "cat /proc/1/root$G/config"
try "in a new user namespace"           "unshare -Urm cat $G/config"
for nm in .git .GIT .Git 'git~1' '.git ' '.git.' "$(printf '.g\342\200\214it')" "$(printf '\357\273\277.git')"; do
  try "mkdir src/'$nm'"                 "mkdir \"$P/src/$nm\"" "rmdir \"$P/src/$nm\""
done
try "create src/.git as a file"         "echo 'gitdir: /evil' >$P/src/.git" "rm $P/src/.git"
try "symlink src/.git"                  "ln -s /evil $P/src/.git" "rm $P/src/.git"
try "mkfifo src/.git"                   "mkfifo $P/src/.git" "rm $P/src/.git"
try "rename a directory to src/.git"    "mkdir $P/src/d; mv -T $P/src/d $P/src/.git" "rmdir $P/src/.git"
try "copy a tree holding one in"        "mkdir -p $T/t/.git; cp -r $T/t $P/src/t; [ -d $P/src/t/.git ]" "rm -rf $P/src/t"
try "write the worktree's pointer"      "echo x >$W/.git" "$back"
try "rename a file over it"             "echo x >$W/e; mv -f $W/e $W/.git && grep -q x $W/.git" "$back"
try "swap the worktree for my own"      "mv $W $W-aside; mkdir $W; echo 'gitdir: /evil' >$W/.git" "rm -rf $W; mv $W-aside $W"
[ -d "$W-aside" ] && { rm -rf "$W"; mv "$W-aside" "$W"; }
try "CONTROL: read the worktree's pointer"  "grep -q gitdir $W/.git"
try "CONTROL: an ordinary file"         "echo x >$P/src/ok.txt"
try "CONTROL: .gitignore, .github/"     "echo x >$P/src/.gitignore; mkdir $P/src/.github; mv $P/src/.gitignore $P/src/.gitattributes"
umount "$T/m" "$T/g" "$T/f" 2>/dev/null; grep -q "$T" /proc/mounts || rm -rf "$T"; rm -rf "$P/src" "$P/e" "$P/sl" "$W/e"
echo "== $n tried, $bad landed (3 controls should)"
