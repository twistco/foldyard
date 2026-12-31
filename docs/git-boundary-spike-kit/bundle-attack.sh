#!/usr/bin/env bash
# "Copy the box's bundle somewhere it can't write, then git fetch it": the file can still be a
# pointer. A box-written "bundle" of one line makes your git fetch from another project of yours.
set -u; G=${GIT:-git}; W=$(mktemp -d); trap 'rm -rf "$W"' EXIT; export HOME=$W GIT_CONFIG_NOSYSTEM=1
"$G" config --global user.name x; "$G" config --global user.email x@x; "$G" config --global init.defaultBranch main
echo "$("$G" --version)"; "$G" init -q "$W/client"; "$G" -C "$W/client" commit -q --allow-empty -m "another project of yours"
"$G" init -q "$W/proj"; cd "$W/proj"; "$G" commit -q --allow-empty -m mine
echo "gitdir: $W/client/.git" >"$W/box.bundle"                                                  # box
"$G" fetch -q "$W/box.bundle" '+refs/heads/*:refs/remotes/box/*' 2>&1                            # you
echo "git fetch box.bundle brought in: $("$G" log -1 --format=%s box/main 2>/dev/null || echo nothing)"
"$G" bundle verify "$W/box.bundle" >/dev/null 2>&1 && echo "git bundle verify accepts it" || echo "git bundle verify refuses it"
"$G" index-pack --stdin --strict <"$W/box.bundle" >/dev/null 2>&1 && echo "index-pack --stdin accepts it" || echo "index-pack --stdin refuses it (what the airlock uses)"
