#!/usr/bin/env bash
# The git-boundary spike (docs/git-boundary-scope.md) in a throwaway VM cloned from the baked base
# (`fy machine base bake`), which it only reads. Needs Lima, git, python3 and a stamped foldyard-base.
#
#   docs/git-boundary-spike-kit/run.sh [vm-name]     # default fy-spike-gitboundary; deleted at the end
#
# Guest root is used freely here: this is a spike VM, not one foldyard provisions. The guest needs the
# network once, for clang and git. "Your" side is this script; the box is a container in the VM.
# FY_SPIKE_IMAGE: another image with a shell, or an image .tar. FY_SPIKE_CA: a CA bundle for dnf, on a
# network that re-signs TLS.
set -euo pipefail
VM=${1:-fy-spike-gitboundary}; KIT=$(cd "$(dirname "$0")" && pwd)
S=$(cd "$(mktemp -d "${FY_SPIKE_DIR:-${TMPDIR:-/tmp}}/fy-gitboundary.XXXXXX")" && pwd -P)
IMG=${FY_SPIKE_IMAGE:-localhost/foldyard-base-devbox:latest}
[ "$(uname -s)" = Darwin ] && MOUNT=virtiofs || MOUNT=9p
if limactl list -q 2>/dev/null | grep -qx "$VM"; then # somebody's: refused before the trap that deletes ours
    echo "a VM called $VM already exists" >&2; rm -rf "$S"; exit 1
fi
trap 'limactl delete -f "$VM" >/dev/null 2>&1 || true; rm -rf "$S"' EXIT
mkdir "$S/kit"; [ -z "${FY_SPIKE_CA:-}" ] || cp "$FY_SPIKE_CA" "$S/kit/ca.crt"; cp "$KIT"/{airlock.py,mask-attack.sh,nodotgit.bpf.c} "$S/kit/"
export GIT_CONFIG_GLOBAL=$S/gitconfig GIT_CONFIG_NOSYSTEM=1 GIT_PAGER=cat
git config --global user.name you; git config --global user.email you@example.invalid
git config --global init.defaultBranch main; git config --global safe.directory '*'

g() { limactl shell --workdir / "$VM" sh -c "$1"; }
fresh() { rm -rf "$S/proj" "$S/wt"; git init -q "$S/proj"; (cd "$S/proj"; echo one >app.py; git add .; git commit -qm base; git worktree add -q "$S/wt" -b wt); }
sum() { (cd "$S"; find proj/.git wt/.git -type f ! -name index | sort | while read -r f; do echo "$f"; git hash-object --no-filters "$f"; done) | git hash-object --stdin; }
box() { g "podman run --rm --user 0 --security-opt label=disable $1 -v $S:$S --entrypoint sh $IMG $S/kit/mask-attack.sh $S/proj $S/wt"; }
short() { grep -E 'LANDED|tried' | cut -c1-110 || true; }
is() { if [ "$2" = "$3" ]; then echo "ok      $1"; else echo "FAILED  $1: got '$2', wanted '$3'"; fi; }

limactl clone foldyard-base "$VM" --tty=false --mount-only "$S:w" --mount-type "$MOUNT" >/dev/null
chmod 700 "$HOME/.lima/$VM/sock" 2>/dev/null || true # Lima 2.1.3's clone leaves it 0000
limactl start "$VM" --tty=false >/dev/null 2>&1 || true
until g true 2>/dev/null; do sleep 5; done
g "uname -rm; findmnt -rn -o FSTYPE $S; cat /sys/kernel/security/lsm; echo"
case $IMG in *.tar) cp "$IMG" "$S/kit/image.tar"; IMG=$(g "podman load -q -i $S/kit/image.tar" | sed -n 's/^Loaded image: //p') ;; esac
g "sudo dnf -y -q ${FY_SPIKE_CA:+--setopt=sslcacert=$S/kit/ca.crt} install clang libbpf-devel bpftool git >/tmp/dnf.log 2>&1 || { tail -5 /tmp/dnf.log; exit 1; }
   cd /tmp && clang -O2 -g -target bpf -c $S/kit/nodotgit.bpf.c -o nodotgit.bpf.o && ls -l nodotgit.bpf.o | cut -d' ' -f5"

echo "== control: a container shaped like the box, no rule"; fresh; box "" | short
g "sudo mkdir -p /sys/fs/bpf/fy && sudo bpftool prog loadall /tmp/nodotgit.bpf.o /sys/fs/bpf/fy autoattach && echo '== the rule is loaded'"
fresh; before=$(sum)
echo "== the box"; box "" | short
echo "== a --privileged --pid=host sibling"; box "--privileged --pid=host" | short
echo "== guest root itself (it could unload the rule; it doesn't)"; g "sudo sh $S/kit/mask-attack.sh $S/proj $S/wt" | short
is "your .git and the worktree's pointer are byte for byte as before" "$(sum)" "$before"
echo "== after your computer renames over config, and moves .git away and back (this broke the old guard)"
for i in 1 2 3; do git -C "$S/proj" config spike.host $i; mv "$S/proj/.git" "$S/away"; mv "$S/away" "$S/proj/.git"; done
before=$(sum); box "" | short; is "still as you left it" "$(sum)" "$before"

echo "== two repositories, one checkout: commits both ways"
fresh; ST=$S/state; mkdir -p "$ST/from-box" "$ST/to-box"; H() { (cd "$S/proj"; python3 -I "$KIT/airlock.py" host "$1" "$S/proj" "$ST"); }
rm -rf "$S/wt"; git -C "$S/proj" worktree prune; H split; H publish
g "rm -rf ~/boxgit; mkdir -p ~/boxgit"
B() { g "unshare -Urm sh -c 'mount --bind ~/boxgit $S/proj/.git; cd $S/proj; export HOME=/tmp GIT_AUTHOR_NAME=box GIT_COMMITTER_NAME=box GIT_AUTHOR_EMAIL=b@b GIT_COMMITTER_EMAIL=b@b; $1'"; }
Bpy() { B "python3 -I $S/kit/airlock.py box $1 $S/proj $ST"; }
Bpy seed; is "the box's git status is clean" "$(B 'git status --porcelain && echo ran')" ran
B 'echo two >>app.py; git commit -qam box-commit; echo n >new.py; git add new.py; git commit -qm box-file'; Bpy send; H take
is "you have the box's commits, and git status is clean" "$(cd "$S/proj"; git status --porcelain; git log -2 --format=%s | tr '\n' '|')" "box-file|box-commit|"
(cd "$S/proj"; echo y >yours.py; git add yours.py; git commit -qm yours); H publish; sleep 2; Bpy apply
is "the box has yours, and is clean" "$(B 'git status --porcelain; git log -1 --format=%s')" yours
