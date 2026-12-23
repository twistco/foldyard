# Configuration — `foldyard.toml` and the environment

All project config lives in `foldyard.toml` at the repo root. `foldyard init` writes a starter;
foldyard finds the repo by walking up from your working directory to that file. Terms such as
*mode*, *switch* and *level* are defined in the [glossary](./glossary.md).

## How values resolve

Every value resolves the same way, everywhere:

1. **an environment variable** (always wins),
2. **`foldyard.local.toml`** — your gitignored, personal overrides beside `foldyard.toml`,
3. **`foldyard.toml`** — the committed file the team shares,
4. **the built-in default.**

The local file is deep-merged *over* the shared one, key by key: a local `[claude] keyless` lands
beside the committed `[claude] system_prompt` instead of replacing the table. Arrays, including
arrays of tables such as `[[overlay]]`, are replaced whole. Put anything personal there (your
`keyless` choice, a private `[[inject]]`) so it never puts a credential prompt in front of a
colleague. A missing or malformed file contributes nothing.

`foldyard init` writes a commented `foldyard.local.toml.example` and gitignores
`foldyard.local.toml` itself (at any depth, so worktree copies are ignored too).

**Presence-gated tables.** Declaring the table, even empty, is the opt-in: `[proxy]`, `[claude]`,
`[codex]`, `[copilot]`, `[vscode]` and every `[plugins.<name>]`. Delete the table to turn the
feature off. `[claude]`, `[codex]` and `[copilot]` also need their `keyless` key
([below](#claude--codex--copilot--vscode)).

**Edits don't reach your computer until you adopt them.** The box and the stack read the files live;
what runs on your computer (the proxy, the token services, credential injection) reads an adopted
copy. See [The adopted config](#the-adopted-config-what-the-host-actually-runs).

### `disabled = true` — the one key that subtracts

A merge can only add, and blanking a presence-gated table's keys doesn't switch it off. So any table
can carry `disabled = true`, and it is dropped from the resolved config as if never written:

```toml
# foldyard.local.toml — the repo commits [codex]; you don't have that subscription.
[codex]
disabled = true
```

For you, that means no Codex CLI installed at box-up, no credential prompt, and no codex row in
`fy mode` or `fy state`. It works at any depth (`[plugins.gcp-metadata]`), on single entries of an
array of tables (park one `[[inject]]` rule), and in either file: a project can ship a block
disabled and a developer can opt in with `disabled = false`. Only a real TOML boolean counts. The
marker is removed after the merge and never reaches the rest of foldyard. `fy config widenings`
lists the blocks you've removed and which file removed them.

### Renamed keys

| Old name | Current name |
| -- | -- |
| `[machine] wall` | `[machine] firewall` |
| `[machine] host_wall` | `[machine] host_firewall` |
| `[proxy] default_deny` | `[proxy] enforce` |
| `axis` in `[[inject]]` / `[[require]]` | `switch` |
| `MACHINE_WALL` / `MACHINE_HOST_WALL` | `MACHINE_FIREWALL` / `MACHINE_HOST_FIREWALL` |

The old names still work as aliases (if a file has both, the new one wins); `fy doctor` and
`fy config widenings` flag them. When you rename them, raise `min_foldyard_version` in the same
commit: an older `fy` reads the new names as absent and would, for example, silently leave the VM
firewall off.

Some keys are no longer honoured at all — `[proxy] allow`, `[[inject]] minter`,
`[[inject]] token_env`, `[vscode] workspace_file`. `fy config widenings` names each one with its
replacement, and `fy doctor` warns about them.

### What your config uses, and what it doesn't

An upgrade adds features, but nothing adds them to your `foldyard.toml`. `fy config features` lists
what foldyard can do, by the release that added it and newest first, and marks what this config
uses. The releases at or below your `recommended_foldyard_version` sit under a line, since whoever
raised it read the changelog up to there. After that it lists the keys foldyard won't act on as
written:

- an unknown key, with the nearest real one (foldyard reads no schema, so a typo is otherwise
  silent);
- a removed key, with what replaced it;
- a renamed key;
- an old default written out, such as `passthrough = ["@all"]` from before 0.4.0.

It exits 1 on an unknown or removed key, so CI can run it. `fy ls --features` puts every project on
your computer side by side, with a `+` where a project doesn't use a feature newer than its
recommended version.

### Experimental settings

A setting tagged *(experimental)* below is off unless you turn it on, and makes one or both of two
claims:

- **May change.** Its config, output format or payload isn't settled, and can change in a minor
  release.
- **Unproven in use.** Its config is settled, but nobody has used it day to day yet, so expect rough
  edges.

On your computer, `fy doctor`'s `experimental` row lists the ones your adopted config turns on, and
what is still unproven about each. (Not in the box, which can't see what's adopted.) A setting stops
being experimental in a release whose changelog says so.

## `[project]`

Who the project is and what stack it drives.

```toml
[project]
name = "acme"
prefix = "acme"
app = "app"
app_port = "WEB_PORT"
compose = ["compose.yml"]
min_foldyard_version = "0.2.0"
```

- **`name`** — the project key; names the state dir `~/.foldyard/<name>/`. Default: the repo
  directory name, lowercased. Env: `FOLDYARD_PROJECT`. A plain name — letters, digits, `.`, `_` and
  `-`, starting with a letter or digit; anything else is refused. Main's names every worktree too:
  see [the adopted config](#the-adopted-config-what-the-host-actually-runs).
- **`prefix`** — container/volume/network name prefix (a worktree appends `-<name>`). Default:
  `name`. Env: `FOLDYARD_PROJECT_PREFIX`.
- **`app`** — the compose service `fy shell` targets. Default: `"app"`. Env: `FOLDYARD_APP`.
- **`app_port`** — which `[ports]` key is the browsable app; `fy open` opens it and the TUI shows
  it. Port keys are yours, so foldyard never guesses. Default: none (no app URL). Env:
  `FOLDYARD_APP_PORT_KEY`.
- **`compose`** — your compose files in `-f` order (a single string works too), relative to the
  active checkout or absolute. Default: none — the project is box-only. Every stack verb (`fy up`,
  `fy ps`, `fy logs`, `fy shell`, `fy build`, `fy down`, `fy nuke`) then says so and points at its
  `fy box …` counterpart where one exists; `fy up` still starts the VM and the supervisor. A
  declared file missing from the checkout is an error naming the file.
- **`compose_env`** — names of variables from your own environment the compose client may read, e.g.
  `["NPM_TOKEN"]` for a build arg. Default: `[]`. The client runs in the VM, and otherwise sees only
  foldyard's resolved vars (`PODMAN_PROJECT`, the `[ports]` values, …) plus what it needs to run
  (locale, `COMPOSE_*`/`PODMAN_*` settings) — never `host.env`. Each name is a widening, listed by
  `fy config widenings`: the compose files are editable from the box, and a `${NAME}` in one hands
  the value to a container. `FY_REGISTRY_AUTH_FILE` gave the client a registry login when it ran on
  your computer, and does nothing since 0.16.0: `fy doctor` says so
  ([stack](./stack.md#private-images)).
- **`ensure_dirs`** — bind-mount source dirs (checkout-relative) your compose file expects; created
  empty on `up`. Default: `[]`.
- **`external_network`** — `true` lets foldyard own the `{prefix}_default` network: created on
  `up`/`box up`, removed on `nuke`. Your compose file must then declare `networks.default` with
  `external: true` and an explicit `name`. Use it when the box's permanent attachment makes a
  compose-owned network noisy (`down` warnings, `box up` before the first `up` failing). Default:
  `false`.
- **`private`** — `true` when the project itself doesn't use foldyard and this clone's foldyard
  files are yours alone: untracked, hidden by the clone's `.git/info/exclude`. `fy init --private`
  sets it, with the rest of the setup. Each new worktree then gets main's adopted config and the
  foldyard skill from your computer, and each agent's system prompt gets a note saying the files are
  private. See [private-config.md](./private-config.md). Default: `false`.
- **`worktree_init`** — a script `fy worktree add` runs for each new worktree, to copy gitignored
  local config (env files, editor settings) across. `foldyard.local.toml` needn't be among them:
  foldyard writes main's adopted copy into every worktree that has none, before the script runs. It
  runs in a throwaway container in the VM from the box image, never on your computer, as
  `sh <script> --source <main-repo>` with the new worktree as the working directory. The path is
  relative to the repo root and must stay inside the repo. If the box image isn't built yet it is
  skipped with the command to run later (`fy worktree init <name>`). Default: none. Env:
  `FOLDYARD_WORKTREE_INIT`.
- **`dev_vm_dir`** — *transitional*: where generated assets and the `.dev-mode.json` mirror land,
  relative to the repo root. Default: `"."`. Env: `FOLDYARD_DEV_VM_DIR`.
- **`min_foldyard_version`** — a **floor**, not a pin: `fy` refuses to run in this checkout below
  it, all but `fy config`, which is how an adopted config is put right. On your computer the floor
  is the ADOPTED config's, so adopting one whose floor the running `fy` doesn't meet is refused:
  upgrade first. Must be a string. Default: none, but `fy init` stamps the version that scaffolded
  the file — unless that version can't be compared (`0+unknown` from a bare source tree, or a local
  build), in which case it writes a commented placeholder instead.
- **`recommended_foldyard_version`** — a nudge, never a block, printed only on `fy up`, `fy box up`
  and `fy host restart`. Default: none. `FOLDYARD_NO_VERSION_NUDGE=1` silences it.
- **`[project.foldyard_version_reasons]`** — a ledger of *why* this repo adopted each version, keyed
  by version. Both messages list the entries between your version and the one you're pointed at.
  Default: empty.

```toml
[project.foldyard_version_reasons]
"0.2.0" = "the verify false-pass fix; CI runs this"
"0.3.0" = "the Lima backend, for the M-series boxes"
```

```text
▸ foldyard 0.1.0 is behind the 0.3.0 this repo expects. Since yours:
    0.2.0  the verify false-pass fix; CI runs this
    0.3.0  the Lima backend, for the M-series boxes
  Run `uv tool upgrade foldyard`.
```

Append entries; never rewrite them — an entry describes a version that's already frozen, so it can't
go stale. Delete entries below the floor: they can no longer be shown. A malformed key or a
non-string reason drops that one line.

### Using the two version bounds

1. Adopt a version: pin CI to it, run the suite, merge. `fy changelog` lists what changed since the
   version this file declares (the higher of the two bounds) up to the installed one — what the
   config may need to catch up on.
2. Set `recommended_foldyard_version` to it. Colleagues see one line at their next session start and
   upgrade when it suits them.
3. When something actually *needs* that version, raise `min_foldyard_version` to match. By then
   almost everyone has upgraded, so the floor blocks nobody mid-task.

Time-box a recommendation: one left unchanged for months is noise — promote it to a floor or delete
it. Leave it unset if unsure.

Why it works this way:

- **The floor refuses instead of warning** because foldyard ignores unknown keys, so an old `fy`
  reading a new config silently does the old thing.
- **The nudge speaks only on session-start verbs** so it stays worth reading. `fy doctor` always
  shows the version window, even with `FOLDYARD_NO_VERSION_NUDGE` set.
- **foldyard never asks PyPI for the latest release.** `fy` also runs in the box, where egress goes
  through the allowlist; the repo's own tested version is the useful answer anyway.
- **A floor only protects from the release that implements it onward** — an older `fy` ignores the
  key.

## `[machine]`

The rootless VM that mounts only this repo. Sizing, `vmtype` and mounts apply at **first creation**;
change them with `fy machine recreate`. The one exception is foldyard's two directories, below,
which a restart adds.

### What the VM mounts

The checkout and the worktrees root, both writable — and two directories of foldyard's own beside
them, one per direction ([ADR-0033](./adrs/0033-a-to-box-and-a-from-box-beside-the-checkout.md)):

- **`to-box`** (`~/.foldyard/<project>/to-box/`) — your computer writes it; the VM and every box can
  only read it (the box sees it at `/run/foldyard/to-box`). Read-only is enforced outside the guest,
  so even root in the VM can't change what is there. That holds only for `vz` with virtiofs and
  `qemu` with 9p, so foldyard pins Lima's `mountType` to match the `vmtype` and mounts no to-box on
  any other pair (`krunkit`, say). On 9p it also pins the guest's cache to `mmap`: Lima's default
  for a read-only 9p share caches without ever re-checking, so what your computer writes there could
  stay invisible to the box. On vz, a write reaches the box after about a second, and a file your
  computer replaces reads as missing for that second (measured 2026-10-22; the Freshness note under
  [ADR-0033's read-only enforcement](./adrs/0033-a-to-box-and-a-from-box-beside-the-checkout.md#read-only-enforcement-by-backend)).
  Every box of the project can read it, so it never holds a secret. It holds your registered
  worktrees' names, which `fy worktree remove` in a box [goes by](./git.md#worktrees-a-box-makes),
  and their ports, and the monitor's file sink, if you add one
  (`fy monitor hook add NAME --to-box`).
- **`from-box`** (`~/.foldyard/<project>/from-box/`) — the box writes it: one slot per checkout
  (`main/`, `worktrees/<name>/`), where the agents' transcripts are bound out (see
  [`transcript_sync_seconds`](#claude--codex--copilot--vscode)). Your computer reads it as untrusted
  input, never through a link.

A VM that predates them is refused while it runs (`fy machine stop && fy up` once adds them;
containers and volumes are kept), and `FOLDYARD_STATE_DIR` must point outside the checkout and the
worktrees root. `fy doctor` shows a `to-box` row; `fy verify` checks both.

```toml
[machine]
# vmtype = "vz"   # unset: the best each computer has
firewall = true
host_firewall = true
name = "acme"
cpus = 4
memory_mib = 8192
disk_gib = 60
```

- **`backend`** — legacy: `"lima"` is the only value and the default, so leave it out (a config that
  says `"lima"` keeps working). One VM per project, running concurrently. Lima needs `limactl` *and*
  `podman` (which drives the VM's socket); a missing one is a hard error. The `podman` backend was
  removed ([ADR-0036](./adrs/0036-lima-only-podman-machine-backend-removed.md)) and `native` before
  it ([ADR-0027](./adrs/0027-always-a-vm-native-backend-retired.md)): a config still naming either
  is refused before anything touches a VM, with your old VM and its volumes left as they are. Run
  your project's migration if it has one; otherwise set `backend = "lima"` (or drop the key) and
  `fy config adopt`, and the next `fy up` creates a new, empty VM. Env: `MACHINE_BACKEND`.

- **`firewall`** — the VM firewall: nftables rules in the VM, installed as root at boot, so the
  box's only way out is the proxy on your computer. Traffic that ignores the proxy settings is
  rejected, not let through. Needs `[proxy]` declared, or the box has no way out at all. Default:
  `false` (`init` writes `true`). Env: `MACHINE_FIREWALL` (`1`/`true`/`on`/`yes`).

- **`firewall_allow`** — direct openings in the VM firewall, for a client that can't use an HTTP
  proxy (cloud-sql-proxy dials its instance on TCP 3307, say). A list of `{ to, port, why }`: `to`
  one IP address (never a range or a host name: nothing resolves at boot), `port` one TCP port other
  than 53 (DNS stays with local resolvers), `why` the reason, which `fy verify` shows beside the
  opening. Default: none.

  ```toml
  firewall_allow = [
    { to = "34.147.131.70", port = 3307, why = "Cloud SQL instance: cloud-sql-proxy dials it directly" },
  ]
  ```

  An opening can't name an address the proxy treats as local: anything private, loopback,
  link-local, CGNAT, multicast or reserved, including a v4 address wrapped in v6 (mapped, 6to4,
  Teredo, NAT64), is refused, and so is a range: list each address as its own entry. Your computer's
  own public address can't be known here: don't open one, or use `host_firewall`. It is applied at
  boot like the rest of the firewall, so a change takes `fy machine stop && fy up`. With
  `host_firewall`, the host's rules carry the openings too, and a change means installing them again
  (`fy machine host-firewall`). Read from the adopted config, so the box can't add one.

- **`host_firewall`** — the host firewall: the same rules again on your computer, matching the VM
  process's own traffic, so a guest-kernel exploit that removes the VM firewall still can't get out.
  It allows only DNS, this project's port range, and the VM's own loopback plumbing (the SSH
  forward, Lima's DNS resolver). Default: `false`. Env: `MACHINE_HOST_FIREWALL`.

  - **Needs** `firewall = true` and a Linux host with `nft`, cgroup v2 and a kernel built with
    `CONFIG_NFT_SOCKET` (the rule matches `socket cgroupv2`). macOS can't provide it and the stock
    WSL2 kernel lacks that option; preflight refuses rather than silently downgrading (on WSL2 the
    VM firewall still applies).
  - **You install it once** — foldyard never loads it
    ([ADR-0028](./adrs/0028-no-elevation-on-the-host-operator-applies.md)).
    `fy machine host-firewall` writes the user slice the VM runs in
    (`~/.local/share/systemd/user/fy-machine-<vm>.slice`) and prints the table, a system unit that
    loads it, and the root commands to install them; `--uninstall` prints the removal steps. Launch
    verbs refuse until it's installed.
  - **Every `fy up` checks it's enforcing**, from inside the VM's slice, and refuses with the reason
    if not (not installed; installed before a reboot changed the slice's id; the port range
    changed). `fy doctor` shows the same row. A VM already running outside its own slice is refused
    with `fy machine stop && fy up`. `fy machine stop` and `fy machine rm` leave the install alone.

- **`vmtype`** — the Lima driver, i.e. the hypervisor: `"vz"` (Apple Virtualization.framework) |
  `"qemu"` | `"krunkit"` | any external Lima driver plugin. Create-only. Default: the best of `vz` →
  `qemu` that `limactl info` reports on each computer (so `vz` on macOS, `qemu` on Linux and WSL2),
  printed at create. It's shared config, so a value only works if every developer's computer has
  that driver. Pin it deliberately: the hypervisor is a security decision, and QEMU is where nearly
  every published VM escape lives (see
  [isolation-layers.md](https://github.com/twistco/foldyard/blob/main/docs/isolation-layers.md#macos-arm64--the-machine-layer-does-the-work)).
  `krunkit` *(experimental)* (libkrun microVM) is never picked automatically: experimental upstream,
  macOS/arm64 only, needs `brew install krunkit`. Env: `MACHINE_VMTYPE`.

- **`runtime`** *(experimental)* — `"gvisor"` runs the box, and every container the box creates,
  under gVisor's userspace kernel (`runsc`) instead of directly on the VM kernel — layer ③ in
  [isolation-layers.md](https://github.com/twistco/foldyard/blob/main/docs/isolation-layers.md). A
  kernel exploit from the box then has to get through gVisor before it reaches the engine socket,
  the stack and your checkout. Default: unset (the engine's own runtime); any other value is an
  error. Env: `MACHINE_RUNTIME`.

  - `machine ensure` (run by `fy up`/`fy box up`) installs a pinned, checksummed `runsc` user-level
    in the VM plus a second podman API socket that defaults to it, and creates the box through that
    socket.
  - The box gets a *filtered* view of that socket as its own engine socket: the filter strips
    runtime-selecting fields from every container create, so the box can't opt a container out of
    gVisor, and refuses a create it can't parse. A box that came up under another runtime is removed
    before bootstrap. On lima, `/run/foldyard/engine.sock` (the engine socket a stack service
    mounts, [gcp.md](./gcp.md#in-your-compose-file)) is that filtered socket too.
  - Changing it means `fy box recreate`. On lima, also restart the VM first
    (`fy machine stop && fy up`): its boot script points `/run/foldyard/engine.sock` at the socket
    for the runtime, so `fy up` refuses the running VM until it restarts.
  - Cost: about 1.2× on a Python test suite, 2–4× on sub-second git/lint calls.
  - File watching: edits made on your computer don't fire `inotify` in the box, so a dev server that
    hot-reloads on them must poll (`CHOKIDAR_USEPOLLING=1`, Vite `server.watch.usePolling`, webpack
    `watchOptions.poll`). Edits made in the box work normally.
  - `fy verify` in the box adds a row checking the kernel it runs on; its VM mount audit reads `N/A`
    there, so run `fy verify` on your computer for that.
  - With the compose client in the VM (the only way since 0.16.0), the VM user that runs it reads
    nothing a gVisor box can't: checked by hand on the x86 rig, not yet by a test (#236).
  - On Linux, a box can't create files on the checkout when your user's primary group id differs
    from the VM user's (#234).

- **`monitor`** *(experimental)* — `"observe"` runs a guest monitor: a root eBPF collector
  ([Tetragon](https://tetragon.io/)) in the VM that records what processes start, which connections
  they open and which selected files they touch, in every container and in the VM itself. It
  records; it blocks nothing. Default: `"off"`; any other value is an error. Lima only (preflight
  enforces it). Env: `MACHINE_MONITOR`.

  - *Experimental*: nothing changes unless you turn it on, but its event format, `fy monitor --json`
    output and hook payload may change in a minor release while it settles.

  - It is installed by a second root boot script, so changing it means `fy machine stop && fy up`.
    `fy up` downloads a pinned, checksummed Tetragon release on your computer and copies it into the
    VM; the VM checks the checksum again as root before installing it. Nothing comes from the
    checkout.

  - `"observe-files"` *(experimental)* records the same, plus containers' writes under `/etc/`,
    `/usr/local/`, `/opt/` and `/root/`: which path was written and by what process, never the
    content. It also records renames, deletions, `chmod`, truncation and hard links there, as
    attempts: one refused for lack of permission reads like one that worked. Writes through `mmap`,
    or through a second name a file already has, aren't recorded, and unpacking an image is
    (labelled `podman`). A name in a volume or another mount is the path its process used, followed
    by what its own filesystem calls it. A `chroot` by a container is recorded too: after one, every
    path that process uses is another file's than it says.

  - The box's user can't stop it, change its policy or read its log.

  - `fy doctor` shows whether it is running, and why not if it isn't. If the monitor fails, `fy up`
    warns and carries on: it only observes.

  - `fy monitor` shows what it recorded, each event labelled with its container and worktree.
    `fy monitor -w <worktree>` narrows to one worktree; `--json` gives one object per line.
    `fy monitor --since 2h` (or an ISO time, UTC unless it gives an offset; `--until` too) reads any
    stretch the store still holds, labelled exactly as when it was recorded, and says what is
    missing in it.

    - The host supervisor copies the events to your computer every few seconds, into
      `~/.foldyard/<project>/logs/`: `monitor.jsonl` is the newest 32 MB, and older events are in
      gzip-compressed `monitor.<id>.jsonl.gz` files (about 30 times smaller: roughly 80 bytes an
      event).
    - The store keeps **8 GB** on disk by default — about 106 million events: over two days of the
      busiest stack starts measured (520 events a second), about six weeks at a steady 30. The
      budget is per project, so each monitored project takes up to that much. Set it in
      `~/.foldyard/<project>/monitor-store.toml` on your computer, never in `foldyard.toml`, so the
      box can't shorten what is kept about it: `max_mb = 16384` (64 MB–64 GB; read every few
      seconds). `fy monitor` and `fy doctor` show how much it holds and how far back.
    - What happened around a process stepping out of a container (a crossing, below) outlives that
      budget: the minute either side of it is copied to `~/.foldyard/<project>/logs/evidence/`, up
      to 256 MB in all (`evidence_mb` in the same file: 64 MB–4 GB, or `0` to keep none). In each VM
      boot the first crossings are the ones kept. When it is full a new one waits in the store and
      you are told; the oldest goes only when the store is about to lose the new one's records.
      `fy monitor evidence` lists it, prints one and removes one. While it can't be copied (the
      monitor's catalogue can't be opened, say), the store may pass its budget by a tenth, or reach
      twice the budget where that leaves 50 GB free.
    - Each line is signed in the VM with a key the box's user can't read, so a line that was altered
      on the way is dropped and counted. One that went missing shows as a gap. `fy doctor`'s
      `monitor events` row shows both counts.

  - How to read the labels (`who`). Each one comes from what the VM's kernel reports, never from a
    process's name, which anything can choose:

    - A **container** is identified from the kernel's own records, and only between its start and
      its exit. Its name and worktree are what the engine reports, which is whatever the container's
      creator set. Anything holding the engine socket can claim to be another worktree's container.
    - **`build`** is an image build's step (a `RUN` line). It runs what the box wrote, so treat it
      as the box's activity.
    - **`podman`** is podman's own: conmon, pasta (a container's connections), crun, netavark and
      the engine's API service. On a busy VM that is hundreds of thousands of events an hour, and
      thousands an hour when idle.
    - **`vm`** is the VM itself: its login sessions, systemd and its services, and the monitor's own
      transport.
    - **`ambiguous`** means the records disagree, and foldyard doesn't guess. Usually a namespace
      number one container left and the next one took within the same minute, for an event the
      containers' own start and exit don't place on either side. Also a container holding a process
      in the VM's or podman's own namespace, which a privileged container can do.
    - **`unattributed`** is none of these. Mostly podman's tools running for an instant in a
      namespace of their own, which the kernel's records can't tell apart from a container started
      the same way. Also processes the monitor never saw start, and containers that came and went
      before any record of them was taken.
    - **`crossed`** (`true` on an event) means a process ran in the VM's or podman's namespace but
      its parent was in a container's or a build's. Something got out of a container. It is labelled
      with the container it came from, every hook gets it, and hooks stop filtering by `who` for the
      rest of that VM boot (see Hooks below).

  - Each event also names the process that started it: `--json` and hooks carry `ppid`, `parent` and
    `parent_args` (that process's id, binary and arguments), plus `exec_id` and `parent_exec_id`
    (the ids of the process's own `exec` event and its parent's), so you can rebuild the whole
    process tree. Use them to tell a container's own background daemons from what a session ran. An
    event Tetragon reported without them has them empty (`ppid` is `null`).

  - **Hooks** send batches of these events to your own program or endpoint: a scoring script, a
    notifier, a model. They are configured in `~/.foldyard/<project>/monitor-hooks.toml` on your
    computer, never in `foldyard.toml`. Anything in the box can write the checkout, so a command
    there would run the box's code on your computer, and a URL there would send your events wherever
    it chose.

    ```toml
    [[hook]]
    name = "score"
    command = ["/usr/local/bin/my-scorer", "--json"]   # absolute path, argv, no shell
    # url = "https://hooks.example.org/fy"             # or POST each batch as JSON
    # file = "/abs/path/events.jsonl"                  # or append each batch as a signed line
    kinds = ["exec", "connect", "file"]                # optional filters
    who = ["container", "build", "unattributed"]
    ```

    - Without `who`, a hook gets every event except `vm` and `podman`. To change that for every such
      hook, set `skip_unless_asked` at the top of the file, before any `[[hook]]`, for example
      `skip_unless_asked = ["vm", "podman", "build"]`. A hook whose `who` names a label gets it
      either way.

    - What a hook's filters pass over is never dropped silently. Every batch has a `passed` table
      counting the events left out since the hook's last batch, by label
      (`{"podman": 41230, "vm": 2210}`). `fy monitor hook` shows the counts still owed to the next
      batch.

    - Leaving `vm` and `podman` out has a cost. A process that escaped a container into the VM would
      be labelled `vm` or `podman` from then on, so a hook that skips them would miss everything
      after the escape. foldyard narrows that blind spot three ways. The step out itself is
      `crossed` and reaches every hook. A container holding a process in either namespace is
      `ambiguous`. And from the first `crossed` event of a VM boot on, `who` stops filtering for the
      rest of that boot (until the VM restarts).

    - After a crossing, every hook gets every event of that boot that its `kinds` let through: the
      `vm` and `podman` events a hook without `who` would skip, and also every label a hook's own
      `who` leaves out. Its `worktrees` still filters events from other worktrees' containers, but
      no longer the ones with no worktree, which is where an escaped process's land. The `crossed`
      events themselves reach every hook, whatever its `who` or `worktrees`. If the monitor's
      catalogue can't be read, a crossing earlier in the boot can't be ruled out, so that round's
      batches are unfiltered too and say why. Each batch that includes such events says so in
      `unfiltered`, which names the boot, the crossing's position and time, and the container it
      came from. A crossing should be rare, and sifting through extra events is better than missing
      what an escaped process did next. A hook that can't take that, for example a scorer that only
      understands containers' events, can set `keep_who_after_crossing = true` to keep its filter.
      It still gets the `crossed` events themselves. `fy monitor` and `fy doctor` say when this VM
      boot has had a crossing, and `fy monitor` always shows everything. The first crossing of each
      VM boot is also told on your computer, once: a line in `fy host logs` and, with
      `[host] notifications` on, a desktop notification naming the container it came from (its id,
      and the name the engine reports). One that can't be judged for a minute (the monitor's
      catalogue keeps failing) is told as a crossing that may have happened, and again if it turns
      out to be one.

    - `fy monitor hook add` writes this file for you, checking each hook the way the supervisor
      will. Your own edits and comments are kept. For example, to give the box a file of its
      containers' events:

      ```sh
      fy monitor hook add events --file ~/code/app/logs/events.jsonl --who container
      ```

      Bare `fy monitor hook` lists the hooks and how their deliveries are going, and
      `fy monitor hook remove <name>` removes one.

    - A command gets each batch as JSON on stdin, with only `PATH`, `HOME`, `LANG`, `FY_PROJECT` and
      `FY_HOOK` set. Your other environment, including `host.env`'s secrets, is not passed.

    - A `file` hook appends each batch as one JSON line. Use it rather than a shell command that
      appends: a file the box can read is a file in the checkout, which the box can also write.

      - It never writes through a symlink. A symbolic link the box could have made (`logs → ~`)
        would aim your computer's writes anywhere. The only links it follows are the system's own,
        such as `/tmp` on macOS: owned by root, in a directory you can't write. Give the real path
        otherwise; the refusal names it.
      - The directory must exist. The file is created if it doesn't. Each file belongs to one hook;
        pointing a hook at a new file starts its numbering again there. Give it a file no earlier
        hook wrote: lines starting again at 1 after old ones fail `fy monitor check`.
      - It grows without limit unless you give it one: about 1 KB an event, uncompressed (a busy
        experiment wrote 25 GB in two and a half weeks). `fy monitor hook add … --gzip`, or a `file`
        ending in `.gz`, compresses each line, some 15–20 times smaller; any gzip reader reads it.
        `--max-mb 512` (`max_mb = 512`) moves a full file aside and begins a new one:
        `events.1-72.jsonl`, named by its lines' numbers. The numbering runs on, and each file
        checks on its own at its own path. Moving one elsewhere or deleting it is yours to do, and
        one moved elsewhere no longer checks.
      - Each line is signed with a key only your computer holds
        (`~/.foldyard/<project>/monitor-sink.key`), numbered, and linked to the line before it. The
        box can still edit the file, but `fy monitor check <path>` finds any line edited, removed,
        moved or added, and lines cut from the end.

    - Events are sent once their container is settled. A batch is retried until the command exits 0,
      the URL answers 2xx or the line is written; after five failures it is skipped and counted.
      `fy doctor` shows each hook's health.

    - Every batch has a `gaps` list, usually empty. An entry means the hook can't vouch for a
      stretch of time: the store removed events before the hook read them, events were lost between
      the VM and your computer, a batch was skipped, events were labelled without the record that
      would confirm their container, or events the hook's `who` filter passed over because foldyard
      couldn't tell which of two containers they were (`ambiguous`). Read those times as "no
      evidence", not "nothing happened". Each event also carries `mnt`, its mount namespace number.
      The format:
      [docs/monitor-pipeline.md](https://github.com/twistco/foldyard/blob/main/docs/monitor-pipeline.md#6-hooks-built).

    - The design, and the analysis pipeline hooks are meant for:
      [docs/monitor-pipeline.md](https://github.com/twistco/foldyard/blob/main/docs/monitor-pipeline.md).

  - Details: [ADR-0032](./adrs/0032-a-root-collector-in-the-guest.md).

- **`attribution`** *(experimental)* — `"record"` makes the egress proxy know which container sent
  each request. A root forwarder in the VM stands where every container still has its own address
  and is made the only way from the VM to the proxy and the token services on your computer. It adds
  a signed note of where each proxy request came from, and the network log keeps it: the Network Log
  shows who used each host and who was refused. Nothing is decided on it yet — no grant or
  credential changes. Default: `"off"`; any other value is an error. Lima only, and needs
  `firewall = true` (preflight enforces both). Env: `MACHINE_ATTRIBUTION`.

  - *Experimental*: the `origin` field it adds to the network log may change, and it hasn't been
    used day to day yet.
  - It is installed by its own root boot script, so changing it means `fy machine stop && fy up`.
    The VM firewall's own script doesn't change, so turning it on stales nothing else.
  - Containers keep the proxy address they have. Plain `podman run` containers default to a bridge
    network instead of a pasta helper of their own, and a container started with `--network pasta`
    can't reach the proxy at all: its traffic can't be told apart from any other container's.
  - If the forwarder stops, containers can't reach the proxy, never around it: `fy up` refuses and
    `fy doctor` shows the row red until it is serving again.
  - The note is signed with a key that stays on your computer
    (`~/.foldyard/<project>/forwarder.key`) and is written into the VM where only root can read it,
    so a container can't claim to be another. The box holds the engine socket, so it can still act
    from inside another container: the note says where a request came from, not who steered it.
  - Details: [ADR-0034](./adrs/0034-the-proxy-knows-which-container-asked.md).

- **`compose`** — where the stack's compose client runs, which is always the VM since 0.16.0.
  foldyard runs its own podman-compose there over the VM's ssh route, so a path in a compose file
  reads the VM, where the checkout and its worktrees are the only files of yours
  ([stack](./stack.md#who-runs-compose)). `"vm"` is accepted and changes nothing. Any other value,
  `"host"` included (the default before 0.16.0), is ignored, and `fy doctor` and the stack verbs say
  so. So is `MACHINE_COMPOSE`.

  - Every compose call, the stack's image builds and the build of a project's own box image run in
    the VM. `fy shell` enters the container through the engine instead.
  - The VM must mount the checkout. `fy machine ensure` does, for a VM created from it; otherwise
    the verb refuses and names `fy machine recreate`.
  - Registry logins on your computer don't reach the VM, so a private image won't pull by itself
    ([what to do instead](./stack.md#private-images)).
  - `${HOME}`, `~` and `$USER` in a compose file are the VM's, not your computer's.
  - Your own recipes that run `"$ENGINE" compose` are still a client on your computer.
  - The VM runs foldyard's own podman-compose, never one a `PODMAN_COMPOSE_PROVIDER` of yours names.
  - Inside the box nothing changes: the client there already ran in the VM.
  - Not yet run under `[machine] runtime = "gvisor"`.
  - The design:
    [compose-in-vm-scope.md](https://github.com/twistco/foldyard/blob/main/docs/compose-in-vm-scope.md).

- **`name`** — the VM's name. Default: the project name. Env: `PODMAN_MACHINE`. Same rule as
  `[project].name`.

- **`cpus`** / **`memory_mib`** / **`disk_gib`** — sizing at first creation. Defaults: `4` / `8192`
  / `60`. Env: `MACHINE_CPUS` / `MACHINE_MEMORY` / `MACHINE_DISK`.

- **`release_files`** — how often, in seconds, the VM lets go of the shared files nothing is using.
  Your computer keeps a file open for every file the VM remembers, and without this it remembers
  each one it ever touched: a few worktrees with their own `node_modules` can use up every open file
  macOS allows ("Too many open files in system"). Files in use are kept. The cost is that the next
  read of a dropped file starts cold (`git status` on 10,000 files: 1.7 s instead of 0.14 s, about
  once a minute at most), so a longer period is gentler and a shorter one holds fewer files. `0`
  turns it off; otherwise `5` to `65535`. Default: `60`. A guest kernel without the setting ignores
  it. A change takes `fy machine stop && fy up`. Env: `MACHINE_RELEASE_FILES`.

- **`worktrees_root`** — the parent dir of sibling worktree checkouts, mounted into the VM beside
  the repo. Relative values resolve against the main checkout's path. Default: `<repo>-worktrees`
  beside the repo. Env: `FOLDYARD_WORKTREES_ROOT`. Give it a directory of its own: your computer
  reads anything in it as one of the project's worktrees (one `fy worktree add` didn't register
  reads as nothing of its own), so a repository you clone there is never a project of its own, and
  fy refuses to act in the root itself. A root that holds the main checkout too (`".."` or above),
  where your other repositories live, claims nothing: there only the worktrees `fy worktree add`
  registered are the project's. A root reached through a link claims nothing: declare its real path.
  Nor can it lie at or inside another project's checkout, registered worktree or worktrees root, or
  hold one, wherever its path really leads: adopting such a config is refused, and one adopted
  before claims nothing and isn't mounted — `fy up`, `fy box up` and `fy machine recreate` refuse,
  and `fy doctor` fails saying what to change (a VM made before keeps its mount until
  `fy machine recreate`). A root inside a root that holds it is the outer one's problem, not its
  own. Your computer goes by the value adopted for main, never this env var, when it decides which
  project a directory belongs to.

  A project can't lie inside another one's checkout (main or a worktree) or worktrees root: the
  outer project's box could write the inner one's files, and the inner one's box what the outer one
  reads, so neither wall would hold. fy refuses to act in a `foldyard.toml` or a repository of its
  own in a subdirectory, and `fy init` and `fy config adopt` refuse there, and around an adopted
  project too. Move it out to make it a project of its own, or make it part of the outer project.
  One adopted inside another's checkout before this rule is skipped (`fy doctor` names it) and
  refused where it is; one inside another's worktrees root stays a project, and that root loses. A
  project in a subdirectory of a repository that is no fy project (`mono/svc`) is fine.

- **`worktree_base`** — the git ref a new worktree branch forks from. Default: auto-detected
  (`origin/HEAD`, then `main`/`master`), so new worktrees fork off the trunk rather than whatever
  your main checkout has out. Env: `FOLDYARD_WORKTREE_BASE`.

**Podman Desktop** (no `foldyard.toml` key — it's a personal preference). `fy machine desktop`
registers the VM as a podman connection named `fy-<machine>`, so each project appears as its own
entry once you turn on "Load remote system connections (ssh)" in Podman Desktop's preferences. Where
Podman Desktop is installed, every `fy up`/`fy box up` keeps the entry current and pins the VM's ssh
port to its port range (from the next VM start). `fy machine rm` removes the connection. Env:
`FOLDYARD_PODMAN_DESKTOP=0` opts out, `=1` forces it on where foldyard doesn't detect the install.

## `[engine]`

```toml
[engine]
cli = "podman"
```

- **`cli`** — the container-engine CLI, and it can only say `"podman"`: anything else is refused, in
  a box and in CI too. It is run on your computer, so it is a name, never a path
  ([ADR-0023](./adrs/0023-no-host-executed-code-from-the-repo-mount.md)). Env: `FOLDYARD_ENGINE`.

foldyard drives podman everywhere: VM lifecycle has no docker equivalent, a docker client would send
the VM your registry logins ([stack](./stack.md#private-images)), and CI should test what you run. A
docker CLI of your own in a box still works: foldyard exports the VM's socket as both
`CONTAINER_HOST` and `DOCKER_HOST`.

A refusal stops the command you ran. A supervisor already running stays, so modes still expire and
`fy mode … off` still stops the daemons, and it treats every box as down: a worktree's daemons stop
until the refusal is gone. It logs and notifies once, and `fy doctor` has an `engine` row.

## `[ports]`

Ports your stack publishes on your computer. **Keys are the exact env-var names your compose file
reads.**

```toml
[ports]
WEB_PORT = 3000
PG_PORT = 5544
```

In-container ports never move. Each worktree adds its own offset (1–89) to every base, so a second
stack beside main never collides. No `[ports]` table means worktrees publish no offset ports.

**A key must be a port's name:** upper case, with `PORT` as a word in it (`APP_PORT`,
`SUPABASE_DB_PORT`, `PORT`, `PORT_2`), and not one foldyard or the engine reads itself (`FY_*`,
`FOLDYARD_*`, `DOCKER_*`, `PODMAN_*`, `MACHINE_*`, `CONTAINER_*`, `GCP_MINTER_PORT`). The keys are
exported to your recipes by `fy shellenv` and passed into the box, so any other name (`PYTHONPATH`,
`BASH_ENV`, `IN_DEVBOX`, …) would change what runs on your computer. One is ignored, never exported
or passed in, and `fy doctor` names it.

The offset resolves as: `WT_OFFSET` env → a pin in the main checkout's `foldyard.local.toml` → the
offset your computer recorded for the worktree. It records one per worktree it knows: a hash of the
name while no other worktree has that offset, else a free one. Two worktrees never share one, and a
worktree keeps its offset until it's removed. Pin one when a worktree's app must land on a known
port (say, one a third-party callback allowlist accepts); a pinned offset is never given to another
worktree:

```toml
# foldyard.local.toml (main checkout, gitignored)
[worktree-offsets]
my-feature = 2
```

### A port from a pool

When something outside allows only a few ports for one key, give that key a pool. A typical case is
an OAuth tenant that redirects only to `localhost:3000`–`3005`. The key's worktrees then take their
port from the pool, not from their offset:

```toml
[ports]
WEB_PORT = { base = 3000, worktrees = "3001-3005" }   # main on 3000, worktrees from the pool
PG_PORT = 5544                                        # every other key keeps the offset
```

- **`fy worktree add`** gives the new worktree the lowest free port of the pool, recorded on your
  computer, and keeps it until `fy worktree remove`. When every port is taken it refuses before
  making anything, and names which worktree holds each. Only `fy worktree add` worktrees count: one
  [a box made](./git.md#worktrees-a-box-makes) has no stack and takes none.
- **The pool is the project's: the main checkout's `[ports]` defines it**, wherever `fy` runs. A
  worktree on a branch cut before the pool still gets its pooled port, run from inside it or with
  `WORKTREE=<name>` from main. Every other key keeps the checkout's own base; should one of them
  land on the worktree's pooled port, `fy up` refuses and names both.
- **Only that key leaves the offset.** The worktree's other ports, its proxy and token-service ports
  keep it, so nothing else moves.
- **A worktree registered before the pool** keeps publishing on its offset port. `fy doctor`'s
  `ports pool` row names it. `fy worktree add <name>` again gives it a pool port; recreate its box
  and run `fy up` for it to publish there.
- **A box** is given its worktrees' pool ports when it's made, and reads those of one added since
  from the list your computer publishes in the [to-box](#what-the-vm-mounts). Where it can't, it
  refuses rather than guess: `fy box recreate`, or run it from that worktree's own box. One made
  with plain `git worktree add` is refused until `fy worktree add <name>` on your computer registers
  it. A worktree [a box made](./git.md#worktrees-a-box-makes) isn't refused: it has no stack, so
  `fy shellenv` there gives it the offset ports.
- **The pool may sit in the key's own offset range** (`3001-3005` above), but not in another key's
  ports (its base to base + 89) or another pool. `fy worktree add` refuses, and `fy doctor` fails,
  until it doesn't.

## `[proxy]`

**Presence-gated.** Declaring `[proxy]`, even empty, routes the box's internet traffic through the
proxy on your computer (the box gets its CA and `HTTPS_PROXY`/`NO_PROXY`). Required when
`[machine] firewall = true`. Declaring a credential (an `[[inject]]` row, or keyless Claude or
Codex) routes the box the same way, even while its switch is off, so switching it on later reaches a
box that already exists. Neither: no proxy settings in the box at all.

```toml
[proxy]
enforce = "learn"
# passthrough = ["@jvm", "@linux"]   # the default
# no_proxy = ["{project}-postgres", "redis"]
```

- **`enforce`** — where the allowlist *starts*:

  - `true` — refuse any host not granted (a 403, and no connection to it) from the first run.
  - `"learn"` — the first `fy up`/`fy box up` opens a one-hour learn window: nothing is refused,
    every host that *would* be is recorded with the client's User-Agent, and enforcement turns on by
    itself when the window ends. `fy allow learn` then grants what it recorded in one reviewed
    batch. `init` writes this.
  - `false` — observe only, never block. Default (key absent).

  Any other value counts as `true`, so a typo never loosens the allowlist. It is a *seed*: once
  `fy allow enforce on|off|learn` has run (or a learn window has), the setting stored on your
  computer wins and this key is ignored — the box can write repo config, so it mustn't be able to
  switch enforcement off. Reopen a window with `fy allow enforce learn --for 30m` (8 h max); end one
  early with `fy allow enforce on`. Blocked hosts show live in `fy tui`, where you can grant them
  without a restart.

  There is **no `allow` list here**. Grants of every level live on your computer in
  `~/.foldyard/<project>/allow-store.json`, outside the repo:
  `fy allow add <host> [--level once|session|permanent]`, `fy allow list`, or `a` on a blocked row
  in the TUI. Hosts the proxy injects credentials for are allowed automatically. **A grant means
  `host:443`** — another port is its own grant (`fy allow add github.com:22`), because CONNECT
  relays whatever the client speaks.

- **`recommend`** — hosts this repo *asks* you to grant, each `{ host = "…", why = "…" }` or a bare
  host string. The proxy never reads it. `fy up`, `fy box up`, `fy host restart`, `fy allow sync`
  and the TUI's Network Log offer each pending host, and you answer yes (permanent) / session / once
  (15 minutes) / not now / never; the answer is stored on your computer. The offer reads the
  *adopted* config, and a "never" is remembered. `when = "build"` marks a host only an image build
  needs: it's offered when a build is refused, not at launch, and granted for builds only. `host`
  may be a [path grant](networking.md#path-grants-one-path-of-a-shared-host), `host/path/`: reads
  under that path only, which a grant of the whole host also answers. With `redirects_to = ["…"]`
  the entry asks for a [follow grant](networking.md#follow-grants-where-a-trusted-path-redirects)
  instead: `host` is a source path, and the box may read the exact URL a redirect from under it
  names when one of those targets (`host` or `*.suffix`, optionally with a path) covers it. It's
  offered and declined apart from a grant of the same path, never for a build, and asked again when
  the list gains a target. An entry that is neither a host nor a path grant, or a follow entry with
  a target that isn't valid, is ignored, and `fy config widenings` names it. Default: `[]`.

  ```toml
  [proxy]
  recommend = [
    { host = "pypi.org", why = "uv/pip — box bootstrap + deps" },
    { host = "unpkg.com", why = "vis-timeline, loaded by the generated pages under test" },
    { host = "cdn.playwright.dev", why = "Playwright's browsers, baked into the image", when = "build" },
    { host = "storage.googleapis.com/chrome-for-testing-public/", why = "where cdn.playwright.dev redirects", when = "build" },
    { host = "api.github.com/repos/acme/app/actions/", redirects_to = ["*.blob.core.windows.net/actions-results/", "results-receiver.actions.githubusercontent.com/rest/runs/"], why = "CI logs and artifacts (gh run view --log)" },
  ]
  ```

  `init` seeds it with the box-bootstrap hosts. Declared `[claude]`/`[codex]`/`[copilot]` tables
  (and any plugin with an `egress_recommend` hook) add the hosts their own installers reach
  (`claude.ai`/`downloads.claude.ai`, `chatgpt.com`/`releases.openai.com`,
  `github.com`/`raw.githubusercontent.com`) — don't list those. `fy allow sync --yes` grants every
  pending host permanently for unattended setup; without it, a run with no terminal grants nothing.
  `fy config widenings` shows each entry's answer.

- **`passthrough`** — trusted hosts the proxy tunnels *without* decrypting; everything else is
  decrypted and logged, always ([ADR-0029](./adrs/0029-the-proxy-always-decrypts.md)). Entries are
  exact hosts, `*.suffix` globs, or `@bundle` names (`@all` = every built-in toolchain bundle).
  Default: `["@jvm", "@linux"]`, what still fails decrypted (Java's own trust store, `apt` over
  HTTPS); `["@all"]` tunnels the whole toolchain; `[]` decrypts everything. Also the escape hatch
  for a host that breaks under decryption (pinned certificate, client certificate, own trust roots):
  a certificate error naming the proxy's CA (`mitmproxy`) is the sign. Like every host-side key it
  takes effect when adopted. `fy config widenings` shows how many hosts your list resolves to and
  flags a mistyped `@bundle` (which expands to nothing).

- **`no_proxy`** — your stack's own hostnames the box, and with the VM firewall on every stack
  container, must reach **directly**. The proxy runs on your computer and can't resolve them, so a
  proxied call hangs, then fails with 502 (or the proxy refuses it) — usually seen as a mysteriously
  slow test against an emulator. Default: `[]`.

  ```toml
  [proxy]
  no_proxy = ["{project}-postgres", "redis", "fake-gcs"]
  ```

  `{project}` expands to the compose project name, so one entry covers every worktree's box. Stack
  containers share one list for the whole VM, set when it boots, where `{project}` is the main
  checkout's: a change takes `fy machine stop && fy up`, then `fy down && fy up` to recreate the
  containers
  ([Stack containers trust the proxy too](networking.md#stack-containers-trust-the-proxy-too)).
  `localhost`, `127.0.0.1` and foldyard's own services are always included. Listing a service that
  isn't running is harmless. **Entries may not contain a dot or a `*`** (`fy up` refuses them): a
  bypassed host skips the proxy entirely — no logging, no allowlist — and single-label names can
  never be public hosts. The one dotted form allowed is a name under `.localhost`
  (`supabase.localhost`), which resolves to loopback — useful for one URL that must work from your
  browser and from a container (give the gateway service that alias, published on the port it
  listens on). To reach an external host, grant it: `fy allow add <host>`.

## `[[inject]]`

![A credential is a row plus a kind: one [[inject]] row becomes a switch, a proxy rule pinned to one host, a secret name in host.env on your computer, and a dummy in the box. The kinds are token protocols shipped as foldyard's own code: static, github-app and gh-cli. The credential owns its scope, and foldyard reports what it was seen to grant.](https://github.com/twistco/foldyard/raw/main/docs/assets/foldyard-credential-kinds.svg)

A credential from config alone. Each entry becomes one on/off switch (`fy mode <switch>=on`) and one
proxy rule that adds a credential to requests for one host, minted on your computer. The secret
lives only in `host.env` there; turning the switch on prompts for it if missing.

```toml
[[inject]]
switch = "tracker"                 # → `fy mode tracker=on`; token = host.env's FY_INJECT_TRACKER
host = "api.tracker.example"       # the host to inject on
header = "Authorization"           # XOR query_param = "userToken"
box_env = { TRACKER_TOKEN = "x" }  # the dummy the client in the box needs to send the header
```

A row's **`kind`** names the token protocol — how the credential is made — and decides which other
fields the row takes
([ADR-0031](./adrs/0031-credentials-are-protocol-kinds-the-credential-owns-its-scope.md)). A kind is
code that ships with foldyard; the row is only its data. A field the kind doesn't take, or a kind
that doesn't exist, stops foldyard loading the config with a message naming what is allowed.

Every kind takes:

- **`switch`** — the switch name (required). It also names the secret: `host.env`'s
  **`FY_INJECT_<SWITCH>`** (uppercased, non-alphanumerics become `_`). You can't choose another
  variable, so a repo edit can't point a rule at another mechanism's secret.
- **`kind`** — `static` (the default), `github-app` or `gh-cli`.
- **`host`** — the host to inject on. Required for `static`; the GitHub kinds fix it to
  `api.github.com` and refuse any other value, so a minted token is never aimed elsewhere.
- **`emergency`** — `true` makes `on` an emergency level: it expires (`fy mode <switch>=on ttl=30m`;
  default 1 h, max 8 h) and switches itself off. For tokens you never want left on (write access, a
  shared account).
- **`box_env`** — dummies baked into the box's environment, `{ NAME = "dummy" }`: what a client
  needs to see before it sends the header the proxy then overwrites. They're baked whenever the box
  routes through the proxy, whatever the switch's level, so turning the switch on needs no box
  recreate; a dummy grants nothing. Adding a row, or changing or removing its `box_env`, does need
  one: the box's environment is fixed when it's created, so run `fy box recreate`. `fy box up` on a
  running box and `fy mode` name a dummy the box lacks, or one it still holds after its row is gone
  (that one would shadow a real login made in the box). `fy verify` checks each still holds its
  dummy (anything else is a possible real credential in the box). A name foldyard sets in the box
  itself (`FY_*`, `FOLDYARD_*`, the proxy and CA variables, `CONTAINER_HOST`, `DOCKER_HOST`, …) is
  refused, and two rows can't give one name different dummies. While the switch is off, the proxy
  answers a request that carries the dummy where the row would inject (its host, `path_prefix`, and
  header or `query_param`) with a 401 whose JSON `message` names the switch and the command that
  turns it on, instead of sending the dummy upstream. In a header the dummy may stand alone or
  follow one auth scheme (`token x`, `Bearer x`), whichever the client writes. Requests without the
  dummy go on as usual, so a public call to the same API still works. The Network Log marks the
  answered requests as held, and the first one raises a notification on your computer.
- **`replay_on_401`** — re-mint and replay once on a 401. Default: `false` for `static`, `true` for
  the GitHub kinds.
- **`label`** — shown in daemon status.

**`kind = "static"`** — a long-lived token from `host.env`, echoed as-is:

- **`header`** XOR **`query_param`** — where the token goes. Neither: the `Authorization` header.
- **`value_prefix`** — prefix for the injected value, e.g. `"Bearer "`.
- **`path_prefix`** — only inject on paths under this prefix.
- **`ttl`** — how often (seconds) the token is re-read. Not the switch's lifetime — that's
  `emergency`.

**`kind = "github-app"`** — a GitHub App installation token, minted on your computer from the App's
private key and good for an hour. Registering and installing the App, then checking it from the box:
[github-app.md](./github-app.md).

```toml
[[inject]]
switch = "github"                  # `fy mode github=on`; the PEM is host.env's FY_INJECT_GITHUB
kind = "github-app"
app_id = "123456"
installation_id = "7654321"
repositories = ["my-repo"]         # optional: a subset of the installation's repositories
box_env = { GH_TOKEN = "x" }       # so `gh` in the box sends a header to overwrite
```

- **`app_id`** / **`installation_id`** — the App's id and its installation's id (required; numbers,
  as a string or a TOML integer).
- **`repositories`** — bare repository names (not `owner/repo`) to narrow the token to. It can only
  narrow: GitHub refuses a repository the installation doesn't cover.
- The secret is the App's private key, base64 in `FY_INJECT_<SWITCH>` (`host.env` is single-line).
  `fy mode <switch>=on` prompts for it: give it the `.pem` file's full path and foldyard encodes it,
  so the key never shows on your screen. `fy doctor` checks it's there and shaped like a key.

**The App's installation permissions are the token's scope** — foldyard asks for none and caps none.
To change what the box can do on GitHub, change the App on github.com (an org owner approves it
there). For a different scope, create a different App and give it its own row and switch — one App
per purpose, installed only on the repositories it serves, since a shared App hands the box the
other purpose's permissions too. A token that can't reach an endpoint gets GitHub's own 403, which
names the permission the App is missing.

foldyard **reports** the scope instead of capping it. While the switch is on, its capability probe
(every 5 minutes, authenticated as the App, minting nothing) reads the installation's permissions
and which repositories it covers. `fy config widenings` shows the last reading under the row, with
when it was taken and any `write` or `admin` permission flagged, or "not yet probed" until the
switch has been on; `fy mode` and `fy tui` show it, with its age, beside the switch while it's on. A
level foldyard doesn't recognise (one GitHub adds later) is kept as GitHub wrote it and flagged like
`write`, since nothing says it's harmless. Both read the record on your computer
(`credential-scopes.json` in foldyard's state directory) and never call GitHub. When a reading
differs from the last one, for example after someone accepted a new permission on github.com, the
supervisor logs one line naming what was added, removed or changed level (`fy host logs`) and sends
one desktop notification. The first reading of an App is a baseline, not a change. When a probe
can't read the scope (GitHub unreachable, an answer it can't parse), the last reading stays, the
supervisor logs one line saying the scope shown is from that reading and may be stale, and
`fy config widenings` and `fy mode` say so until a probe reads it again. An uninstalled or suspended
installation shows the switch as degraded.

**`kind = "gh-cli"`** — your own `gh` token (`gh auth token` on your computer), push included. It
takes no fields of its own and must be `emergency = true`:

```toml
[[inject]]
switch = "github-user"             # `fy mode github-user=on ttl=30m`
kind = "gh-cli"
emergency = true
box_env = { GH_TOKEN = "x" }
```

There is no `minter` key: a token service that needs more than a static token is a kind built into
foldyard or an installed plugin, never a command from config
([ADR-0023](./adrs/0023-no-host-executed-code-from-the-repo-mount.md)). Any number of injectors can
be on at once. Two on the same host and path must be **header-disjoint**: each writes a different
header (or query parameter), and the box holds a placeholder for each (a row's `box_env`; keyless
Claude and Codex bake their own). The proxy then routes each request by the placeholder it carries
in each injector's header, and injects only that injector's credential. A request that carries
neither placeholder, or both, isn't sent: the proxy answers it with a 502 whose JSON `message` names
the host and both switches, and the Network Log marks the row `no credential named`. Two injectors
that write the same header on one host, or one whose row has no `box_env`, still can't both be on:
`fy mode` refuses the second one ([modes](./modes.md#tokens-never-enter-the-box)). Installing `gh`
(or any other client) in the box is your box image's job.

For example, Claude Code on your Claude subscription and an evaluation harness in the same box that
calls the Anthropic API with its own key:

```toml
[claude]
keyless = "oauth"                  # Claude Code: `authorization: Bearer …` on api.anthropic.com

[[inject]]
switch = "haiku"                   # the harness: `fy mode haiku=on`
host = "api.anthropic.com"
path_prefix = "/v1/messages"       # only the calls the harness makes
header = "x-api-key"
box_env = { HAIKU_API_KEY = "x" }  # the harness reads its key from HAIKU_API_KEY
```

With `claude=on` and `haiku=on`, Claude Code's requests carry its OAuth placeholder in
`authorization` and get your OAuth token, and the harness's carry `x` in `x-api-key` and get the key
in `FY_INJECT_HAIKU`. With only `claude=on`, a harness request is answered with the usual 401 saying
to turn `haiku` on, rather than sent out on your OAuth token.

- **Give the row's placeholder a variable only the harness reads.** Claude Code prefers
  `ANTHROPIC_API_KEY` over its OAuth token, so `box_env = { ANTHROPIC_API_KEY = "x" }` would move
  Claude Code onto the harness's API key.
- **Scope the row to the paths the harness calls.** Where both rules match, a request that carries
  neither placeholder gets the 502. Outside the row's `path_prefix` only Claude's rule matches, so
  any other request Claude Code makes to the host is injected as it was before the row existed,
  placeholder or not. A harness request outside the prefix isn't sent on Claude's token: it carries
  the row's placeholder, so the proxy answers it with a 502 naming the path to widen the prefix to
  (the Network Log marks it `placeholder out of scope`).

## `[[secret]]`

Secrets a mode needs present in `host.env` before its token service can work. foldyard checks
presence, shows a `fy doctor` row, and prompts once for a paste; where the value comes from is up to
you.

The prompt comes when you change mode: `fy mode sanity=on` asks on your terminal *before* switching,
so Ctrl-C leaves the mode unchanged; a mode button in `fy tui` shows the same prompt (an empty paste
arms now, paste later; esc cancels). `fy box up` re-checks as a backstop. With no terminal foldyard
warns and carries on — a missing secret breaks that one host, nothing else.

```toml
[[secret]]
var     = "SENTRY_AUTH_TOKEN"                # the host.env key (required)
label   = "Sentry auth token"                # shown at the prompt
how     = "op read op://dev/sentry/token"    # where to get it — printed, never run
pattern = "sntrys_*"                         # glob the value must match
base64  = false                              # store encoded? (host.env is single-line)
when    = { sentry = "on" }                  # mode gate, same semantics as `[[overlay]]`
```

- **`var`** — the `host.env` key. Required; missing is an error at startup.
- **`label`** — the name at the prompt. Default: `var`.
- **`how`** — "where do I get this?" — **printed, never run** (a gcloud command, an `op read`, a
  URL, "ask Ops").
- **`pattern`** — a glob (`*`, `?`, `[seq]`) the value must match, checked after decoding when
  `base64`. A non-matching paste stores nothing. `|` separates whole-value alternatives — any may
  match, e.g. `sk-ant-api*|sk-ant-oat*` for a token a provider accepts in several shapes. These are
  still globs, not a regex: no backtracking, so a crafted pattern from repo config can't hang
  `fy box up`.
- **`base64`** — store the value base64-encoded, the only way `host.env` (single-line `KEY=VALUE`)
  can hold a multi-line secret such as a PEM; a truncated paste then fails loudly. The prompt also
  takes the full path of the secret's file, which foldyard reads and encodes on your computer, so
  the secret never shows on your screen (a relative path isn't read: the prompt runs in the
  checkout, which the box can write).
- **`when`** — mode gate: `switch = level` or `switch = [levels]`, AND across keys. When overriding
  a plugin's secret, repeat its gate.

Plugins and `[[inject]]` kinds declare their own secrets (e.g. a `github-app` row's PEM, as
`FY_INJECT_<SWITCH>`). A `[[secret]]` with the same `var` overrides only the fields it names, so
retargeting the hint at your own vault is one `how = …` line:

```toml
[[secret]]
var = "FY_INJECT_GITHUB"
how = "gcloud secrets versions access <resource> --impersonate-service-account=<sa> | base64"
```

## `[[overlay]]`

Compose files added to the `-f` chain while the mode matches.

```toml
[[overlay]]
file = "compose.identity.yml"       # required — checkout-relative or absolute
when = { gcp = "sa" }               # optional — AND across keys, OR within a list
env  = "MY_IDENTITY_COMPOSE"        # optional — path-override env var (test/CI hatch)
```

- **`file`** — the compose file to add. Silently skipped if it doesn't exist.
- **`when`** — `switch = level` or `switch = [levels]`; matches when every named switch is at one of
  its levels. Missing or empty always matches.
- **`env`** — if this variable is set, its value replaces `file`.

Declaration order is `-f` order: later files override earlier ones. Details and a worked example:
[compose-overlays.md](./compose-overlays.md).

## `[[require]]`

Rules that one switch needs another, from config. The same check as a plugin's `Switch.requires`:
while `switch` is at a level in `when`, `needs` must be at a level in `accepts`, otherwise `fy mode`
refuses (`severity = "error"`) or warns and applies (`"warn"`).

```toml
[[require]]
switch = "llm"               # required — the owning switch (whose levels activate the rule)
when = ["record", "live"]    # required — owning-switch levels; scalar or list
needs = "gcp"                # required — the required switch, by name
accepts = ["sa", "user"]     # levels of `needs` that satisfy it; FIRST is the suggested fix
reason = "the runtime-SA identity"   # optional — human name for what's needed
severity = "error"           # optional — "error" (default) | "warn"
message = ""                 # optional — full custom message, overrides the generated one
```

Use it when the coupling comes from *your wiring* — `llm=record/live` needs gcp only because your
`[[overlay]]` sends LLM traffic through Vertex; another project would need something else, perhaps
an `[[inject]]` switch no plugin could name. Couplings intrinsic to a switch ship in its plugin's
`Switch.requires`.

An absent `needs` switch satisfies nothing; an owning switch missing from a mode reads as its
default. Config rows are checked after the plugin's own. Mistakes fail every command: an unknown
owning `switch`, a `when` level it doesn't have, or a bad `severity`.

## `[box]`

The dev box. With no `image`, foldyard uses its packaged generic box (engine client + git + uv), so
a stack-less project can `fy box up` with no Dockerfile.

```toml
[box]
image = { dockerfile = "box.Dockerfile", tag = "acme-box:latest" }
packages = ["postgresql-client", "just"]
shadow_volumes = ["web/node_modules"]
caches = [{ volume = "shared-pnpm", path = ".local/share/pnpm" }]
warmup = [{ dir = "web", run = "pnpm install --frozen-lockfile" }]
```

- **`image`** — your toolchain image: `{ dockerfile, tag?, context?, target?, build_args? }`.
  `dockerfile` is repo-root-relative; `context` defaults to the repo root; `tag` to
  `<prefix>-devbox:latest`; `target` picks a multi-stage stage. The image needs an engine client and
  git; foldyard adds its own pieces (socket, CLI, proxy CA) at box-up.

  The box doesn't use the image's `USER` or `WORKDIR`, and `fy box up` says so when it creates a box
  from an image that sets them:

  - **It runs as root.** The engine is rootless, so root in the box is the VM's user, not root on
    your computer, and it's the user that can write your checkout. An image's own user, such as
    `dev` with uid 1000, would map to another uid in the VM and couldn't. `fy shell`, `fy claude`
    and the agents run as root too.
  - **It starts in the checkout, at the path it has on your computer.** The checkout is at that path
    on your computer, in the VM and in the box, and several things rely on it: a worktree's `.git`
    file names its main by absolute path, a container started from the box (`fy up`, a compose bind
    mount) is given paths the VM must find, and `fy transcripts` files Claude's sessions under the
    folder named after that path, so `claude --resume` on your computer finds them.

  So the box can see your checkout's path, and with it your user name and where you keep your code.
  The path gives it no way in: the VM mounts only the checkout, its worktrees and foldyard's own
  to-box and from-box. If the path matters to you, keep the checkout somewhere that says nothing
  about you.

- **`packages`** — system packages for the box, baked into a cached image layer on top of `image`
  (tagged `<tag>-packages`). It is built once and reused, so a recreated box doesn't reinstall them
  through the egress wall, and it is rebuilt when the list changes, when the base image is rebuilt,
  or by `fy box build`. The layer uses whichever package manager the image has (`apt-get`, `apk`,
  `dnf`, `microdnf`, `yum`, `zypper`, `pacman`) and fails the build if it has none; the names are
  that manager's, for the image you chose (the packaged box is Debian). Order doesn't matter. A box
  already running from the bare image keeps it until `fy box recreate`. Packages are frozen at build
  time, so run `fy box build` to pick up the distro's updates. Default: `[]`.

- **`sock_in_vm`** — the rootless podman socket inside the VM, mounted as the box's
  `/var/run/docker.sock`. Default: Lima's rootless socket. Env: `PODMAN_SOCK_IN_VM`. Rarely needed.

- **`shadow_volumes`** — in-tree dirs (checkout-relative) covered by per-box named volumes. Works
  around bind-mount uid squashing, runs installs at VM-disk speed, and keeps what the box installs
  (compromised or merely different) off your checkout, where your own tools would load it (see
  [isolation-layers.md](https://github.com/twistco/foldyard/blob/main/docs/isolation-layers.md)).
  Each box shadows only its own checkout's dirs, but it can see every checkout of the project: the
  same dirs of the others (main's from a worktree's box, every registered worktree's) are masked
  read-only, so an install there fails instead of landing on your computer. The one file in a masked
  dir, `RUN-IT-IN-ITS-OWN-BOX`, says how to run the command in that checkout's own box
  ([git.md](./git.md#worktrees)). Podman creates a missing mountpoint, so a declared dir that
  doesn't exist yet appears empty in each checkout once a box is created. A box's mounts are fixed
  when it's created: a dir added here needs `fy box recreate`. A worktree added while a box runs
  gets its masks in that box without a recreate (`fy worktree add`, and `fy box up` on a running
  box, add them where the VM allows — see [git.md](./git.md#worktrees)), and `fy doctor`'s
  `box shadowing` row says when a running box lacks one. Default: `[]`.

- **`caches`** — shared cache volumes: `[{ volume, path }]`, `path` relative to the box's `HOME`.
  Default: `[]`.

- **`warmup`** — background steps after box-up: `[{ dir, run }]`, each run in `<checkout>/<dir>`.
  Default: `[]`.

- **`env`** — your project's environment in the box; `~` expands to the box's `HOME`. Default: `{}`.
  A name foldyard sets in the box itself is refused at `fy box up`, as it is in an `[[inject]]`
  row's `box_env`: `FY_*`, `FOLDYARD_*`, the proxy and CA variables, the engine socket
  (`CONTAINER_HOST`, `DOCKER_HOST`, `DOCKER_CONFIG`), the agents' homes, `PATH` and the like. An
  override would quietly undo the box's wiring, and the refusal names the setting to use instead
  where there is one. A key must be a plain name (`[A-Za-z_][A-Za-z0-9_]*`). It does override the
  clock settings the box takes from your computer: `TZ`, your timezone, and `LC_TIME`, your time
  locale, which decides a 12- or 24-hour clock. Set `TZ = "UTC"` here to keep the box on UTC. It
  also overrides the Node and npm proxy settings a box routed through the proxy gets by default —
  `NODE_USE_ENV_PROXY=1`, `npm_config_https_proxy` and `npm_config_proxy`
  ([networking.md](./networking.md#node-and-npm)). `LC_TIME` is passed only when the image has that
  locale (`locale -a`), because a missing one does nothing and makes perl warn on every run, and
  never under an `LC_ALL` (the image's or this table's), which would override it. Debian images add
  it with the `locales` package and `localedef -i en_GB -f UTF-8 en_GB.UTF-8`. `date` and `ls -l`
  need `tzdata` in the image; the packaged box has it, and Claude Code doesn't need it. Both are
  read when the box is created, so `fy box recreate` picks up a change. So is the rest of this
  table: the box's environment is fixed when it's created, so adding, changing or removing an entry
  needs `fy box recreate` too. `fy box up` on a running box and `fy mode` name each variable that no
  longer matches; they print the values only for `TZ` and `LC_TIME`. Only `fy box up` judges an
  `LC_TIME` copied from your computer, by asking the box's image which locales it has, as the create
  did; one this table pins is judged everywhere. `fy state` counts a different `TZ` or `LC_TIME` as
  a warning, not drift: your computer's clock settings moved (you travelled, say) and the box still
  works, so it passes and shows the old → new value. Any other variable that no longer matches makes
  it exit non-zero, and so does a `TZ` or `LC_TIME` this table pins, since changing the pin is a
  config change.

  The box also commits as you. Its home directory is new with every box, so it has no global git
  config of its own: a new box gets your computer's `user.name` and `user.email` (from your global
  git config — those two keys, nothing else) in its own global config, each only where the box
  doesn't already have one. Git's own order is unchanged: `GIT_AUTHOR_*` and `GIT_COMMITTER_*` set
  here, or a `user.name` in the repo's own `.git/config`, still win. An `includeIf` identity isn't
  followed, because matching it means running git against the checkout, which the box can write.
  When your global config has any `includeIf` rule, a new box says so as it sets up, unless the repo
  already sets its own email; set that identity in the repo (`git config user.email …`).

- **`[[box.tools]]`** — one-time tool installs, run as bootstrap steps reported ✓/✗:
  `{ name, install, check? }`. `check` is a shell test that skips the install when it succeeds;
  default `command -v <name>`. These run on every newly created box; a distro package belongs in
  `packages` instead, which installs once.

  ```toml
  [[box.tools]]
  name = "pulumi"
  install = "curl -fsSL https://get.pulumi.com | sh -s -- --install-root /opt/fy-tools --no-edit-path"
  ```

  The packaged box image ships no apt package lists, so a bare `apt-get install` in a step fails
  with `Unable to locate package` (`packages` fetches its own). Add the lists as the first step:

  ```toml
  [[box.tools]]
  name = "apt-lists"
  check = "ls /var/lib/apt/lists/*Packages >/dev/null 2>&1"
  install = "apt-get update -qq"
  ```

- **`bootstrap`** — free-form shell run once per fresh box, after the steps above. Default: `""`.
  The bootstrap then ends with the box's own `fy doctor`, as a report: a failing row doesn't fail
  `fy box up`.

- **`git_hooks`** — a directory in the checkout whose hooks git runs in the box (`core.hooksPath`),
  such as `".githooks"`. It is set in the box's own git config, for this checkout and its worktrees
  only: other repos in the box keep their own hooks, and git on your computer runs none of it,
  because a box can rewrite these files ([git](./git.md#hooks-that-run-only-in-the-box)).
  `fy box up` sets it on a box that's already running too, and takes it off again once you clear it,
  so no recreate. If the repo's `.git/config` sets another `core.hooksPath`, that wins, and the box
  says so. Default: `""` (git's own `.git/hooks`).

- **`clean_docker_config`** — point `DOCKER_CONFIG` at a clean foldyard-owned dir instead of
  `~/.docker`, whose editor-injected credential helper fails as root and breaks even anonymous
  pulls. `docker login` still works. Default: `true`.

- **`git_index_split`** — box-side git uses its own `.git/index-box`, so it doesn't race git on your
  computer over the shared index ([ADR-0021](./adrs/0021-per-kernel-git-index-split.md)). Default:
  `true`. `fy doctor` in the box checks that `git` on PATH is the shim and its hooks are installed,
  and a new box runs it once as the last step of `fy box up`.

## `[claude]` / `[codex]` / `[copilot]` / `[vscode]`

All four are **presence-gated**: declare the table to opt in. `[vscode]` may be empty; `[claude]`,
`[codex]` and `[copilot]` need `keyless`, since an agent in the box only ever holds a dummy
credential.

```toml
[claude]
keyless = "oauth"
system_prompt = """
You are root in this project's locked-down foldyard dev box. …
"""

[claude.settings]         # → claude --settings '{"showThinkingSummaries": "…"}'
showThinkingSummaries = true

[codex]
keyless = "chatgpt"

[codex.config]            # → codex -c 'model_reasoning_summary="auto"' -c tui.raw_output_mode=false
model_reasoning_summary = "auto"
tui = { raw_output_mode = false }

[copilot]
keyless = "api-key"       # a GitHub PAT: the proxy injects it, the box holds a dummy
system_prompt = """…"""   # written to $COPILOT_HOME/instructions/foldyard.instructions.md
```

- **`[claude]`** — installs Claude Code at box-up and mounts its config/transcript volumes.

  - **`keyless`** — required. It keeps the real credential out of the box: the box holds a dummy,
    and the proxy swaps in the real one from `host.env`. `"oauth"` injects a `claude setup-token`
    token as the bearer; `"api-key"` (or `true`) injects `x-api-key` on `api.anthropic.com`. A
    `[claude]` table without it is refused, by `fy box up` and `fy box recreate` on your computer
    and by `fy claude` in the box, each naming the fix. On a team, set it in your
    `foldyard.local.toml`: which subscription you pay for is personal, and a shared `keyless` asks
    every colleague for a credential they may not have. There is no in-box login: a real one stored
    in the box (`.credentials.json` under `$CLAUDE_CONFIG_DIR`, or a `primaryApiKey` in its
    `.claude.json`) fails `fy verify`, and `fy doctor` in the box names the file. Remove it with
    `/logout` in `claude`, or delete the file.
  - **`system_prompt`** — text `fy claude` passes via `--append-system-prompt`. `init` seeds a
    generic one. Default: `""`.
  - **`[claude.settings]`** — a settings table `fy claude` passes as JSON to `--settings`; Claude
    merges it over the box's `~/.claude/settings.json` per key. Any `settings.json` key works
    (`model`, `env`, `permissions`, `statusLine`, …). Default: `{}`. `fy claude --settings …` wins.

  `fy claude` also answers Claude Code's first-run questions in the box, so a fresh box starts at
  the prompt: it trusts the checkout you launch from, accepts the bypass-permissions warning, and
  starts the theme on `auto`, which follows your terminal's light or dark background. These are
  defaults written into the box's own Claude config, so a theme you pick with `/theme` stays.
  Trusting the folder is safe because the box is the boundary: the repo's hooks and MCP servers can
  reach nothing the agent itself can't.

- **`[codex]`** — installs the OpenAI Codex CLI at box-up (native installer, no node) and mounts its
  `~/.codex`.

  - **`keyless`** — required, and refused without it, as for `[claude]` (`fy codex` in the box).
    `"chatgpt"` uses your ChatGPT subscription (run `codex login` on your computer once): the box
    holds a dummy `auth.json` and the proxy injects a current access token, refreshed on your
    computer from your real one. `"api-key"` (or `true`) injects the real `OPENAI_API_KEY` as a
    bearer on `api.openai.com`. A real login stored in the box (an `auth.json` under `$CODEX_HOME`
    holding anything but foldyard's dummy) fails `fy verify`; `codex logout` in the box removes it,
    and under `"chatgpt"` a `fy box recreate` on your computer puts the dummy back.
  - **`system_prompt`** — same job as `[claude]`'s; `fy codex` passes it as
    `-c developer_instructions="…"`, which adds to (doesn't replace) Codex's own prompt. Default:
    `""`.
  - **`[codex.config]`** — overrides in the shape of Codex's `~/.codex/config.toml`. Each leaf
    becomes one `-c key=value`, nested tables flattened to dotted paths, so one knob is overridden
    without replacing its table. Default: `{}`. Later `-c` wins: `[codex.config]` beats
    `system_prompt` on `developer_instructions`, and `fy codex -c …` beats both.
  - `fy codex` runs Codex without its shared background server
    (`-c features.daemon_auto_start=false`, before every other `-c`). Codex starts that server by
    default, and needs `ps` to manage it, which a box needn't have. With the server, an agent's work
    would also run outside its terminal, so stopping an `fy agent` session wouldn't stop the agent.
    `features.daemon_auto_start = true` in `[codex.config]` turns it back on.

- **`[copilot]`** — installs the GitHub Copilot CLI at box-up (its installer's static release
  tarball) and mounts its `$COPILOT_HOME` (settings, `session-state`). The binary is cached in that
  volume too, so a recreated box just relinks it with no downloads: the recommended GitHub hosts are
  needed for the first install only.

  - **`keyless`** — keeps the real token out of the box: the box holds a dummy
    `COPILOT_GITHUB_TOKEN` and the proxy supplies the real one host-side. Copilot validates the
    token on `api.github.com` before its first call and then talks to a **plan-specific** API host
    (individual/business/enterprise), so the injection covers every host that can carry it, not one.
    The list is fixed to github.com's hosts: keyless does not yet cover GitHub Enterprise Cloud with
    data residency (`*.ghe.com`). Required: a `[copilot]` without it is refused, by `fy box up` and
    `fy box recreate` on your computer and by `fy copilot` in the box. There is no in-box login: a
    real token in `$COPILOT_HOME/config.json` (which the CLI can write with its own
    `storeTokenPlaintext` setting) or in `COPILOT_GITHUB_TOKEN` fails `fy verify`, and `fy doctor`
    in the box names it. The config.json **user rows** alone are not a finding — a keyless session
    legitimately names its user there — and foldyard never edits that CLI-managed file. A keyless
    `[copilot]` also needs `api.github.com` to itself: the two GitHub `[[inject]]` rows deliver a
    credential to that same host, and one host takes one injection rule — turn those rows off while
    a Copilot rung is on (`fy mode` reports the conflict and the fix).

    - **`"api-key"`** *(experimental)* — `"api-key"` (or `true`) is the recommended rung. Create a
      [fine-grained PAT](https://github.com/settings/personal-access-tokens/new) with **resource
      owner your personal account** and **Account permissions → Copilot Requests**, nothing else —
      no repository access. It is captured once into `host.env`; the box bakes a dummy and the proxy
      rewrites `Authorization` with `Bearer ` + that PAT on every Copilot host. That rule has no
      path limit, so the PAT must be able to do nothing else on GitHub's API: that is how "the
      credential owns its scope"
      ([ADR-0031](./adrs/0031-credentials-are-protocol-kinds-the-credential-owns-its-scope.md))
      holds. Classic `ghp_` PATs are refused by Copilot itself, and pasted `gho_`/`ghu_` values are
      refused too — they carry your whole GitHub identity, which is what the `oauth` rung contains.
      Some seats (SAML SSO, managed users) may not be able to create such a PAT; use `oauth` then.

    - **`"oauth"`** *(experimental)* — nothing is pasted or stored. With `fy mode copilot=on` the
      packaged `gh-cli` minter runs `gh auth token` on **your computer**, so the token never enters
      the box or `host.env`. That is your whole GitHub identity (repositories, workflows, gists,
      organisations…), so this rung has two limits the PAT rung does not need. `on` is an
      **emergency** level with a TTL (`fy mode copilot=on ttl=30m`, default 1h) that auto-reverts;
      and the `api.github.com` rule injects only on `/copilot_internal/`, the calls the CLI needed
      in the observed trace. Copilot's own hosts still receive the token, including the GitHub MCP
      endpoint (`/mcp/…` on `api.*.githubcopilot.com`) that acts with the token's full scope — the
      TTL is what bounds that reach without chasing the CLI's endpoints. `gh auth logout` revokes
      the source token within the minter's short TTL.

      `oauth_user` (optional, oauth rung only) names which github.com account supplies the token:
      the minter runs `gh auth token --hostname github.com --user <login>` on your computer, so
      several regular accounts can coexist in `gh` and each box picks its own without a global
      `gh auth switch`. With no `oauth_user`, that host's active github.com account is used. The
      hostname is pinned to github.com, not configurable: the injection hosts are github.com's, so a
      GHE login would only earn `401`s on `api.github.com` (the `*.ghe.com` gap above). A login is
      1–39 letters, digits or inner hyphens; preflight refuses an invalid one and any `oauth_user`
      on the `api-key` rung.

  - **`system_prompt`** — same key and job as `[claude]`'s, but a different delivery: the Copilot
    CLI has no `--append-system-prompt` and no ad-hoc config override, so `fy copilot` writes it to
    `$COPILOT_HOME/instructions/foldyard.instructions.md`, one of the personal instruction sources
    the CLI loads for every session. Setting it to `""` removes the file again. Every box of a
    project shares that volume, so two launches from different worktrees with **different** prompts
    race (last writer wins) — identical prompts make it invisible. Default: `""`.

  - `fy copilot` runs the CLI with `--allow-all` (tools, file paths and URLs — the rootless box IS
    the boundary) and `COPILOT_ALLOW_ALL=true`, which additionally trusts the working directory it
    starts in (its skills, plugins, MCP servers and hooks). It also sets
    `COPILOT_AUTO_UPDATE=false`, so the box runs the build its bootstrap installed instead of
    downloading another on a cache dir that is recreated with the box.

- **`transcript_sync_seconds`** (all three agent tables) — while the box is up, the supervisor
  copies that agent's transcripts into their archive on your computer (`~/.claude/projects`,
  `~/.foldyard/<project>/transcripts/codex/sessions`,
  `~/.foldyard/<project>/transcripts/copilot/session-state`) at this interval, so a crashed box or a
  `git clean -fdx` loses nothing. Default: `0` (off — transcripts are archived at `fy box down`, or
  by hand with `fy transcripts`). Rounded down to a multiple of the 2-second supervisor tick
  (minimum one tick). A failing sync logs once to `host-supervisor.log` when it breaks and once when
  it heals, and notifies only if it stays broken. Read from the adopted config.

  Of Claude's sessions, only those started at the checkout's root are archived — the folder named
  after the checkout itself (worktrees archive their own). The box names those folders, and a folder
  named after any other directory would be offered by `claude --resume` there, so sessions started
  in a subdirectory or elsewhere stay in the bound-out dir and are named in the log (once each) and
  by `fy transcripts`.

  Where the box binds them out: on Lima, the checkout's slot in foldyard's from-box
  (`~/.foldyard/<project>/from-box/main/` or `…/worktrees/<name>/`), out of the checkout, so
  `git clean -fdx` and `fy worktree remove` don't take them (`remove` archives the slot, then
  deletes it). A box created before that binds them into the checkout (`.devbox-claude/`,
  `.devbox-codex/`, `.devbox-copilot/`); for this release the sync reads both places. Creating a box
  on Lima moves what that old place holds out of the checkout: copied into the new box's slot (an
  in-box resume still lists those sessions) and into the archive, then deleted. Whatever can't be
  copied whole stays, with a warning, and the next new box tries again. `DEVBOX_TRANSCRIPTS` /
  `DEVBOX_CODEX_TRANSCRIPTS` / `DEVBOX_COPILOT_TRANSCRIPTS` still name a place of your own (the old
  place is then only archived).

  Codex records a session's directory inside the file instead, where the host can't check it, so box
  Codex sessions never go into your own `~/.codex/sessions`: a Codex there would offer a session
  claiming another project's directory when you resume in that project. They go to a Codex home of
  their own, one per project — `~/.foldyard/<project>/transcripts/codex` — and there is no setting
  that puts them back in `~/.codex`. To resume one, point Codex at that home from the checkout
  (`fy transcripts` prints the line):

  ```bash
  cd <checkout> && CODEX_HOME=~/.foldyard/<project>/transcripts/codex codex resume
  ```

  It is a separate Codex home, so log in there once (`CODEX_HOME=… codex login`, or have
  `OPENAI_API_KEY` set) — don't copy your `auth.json` in — and your `~/.codex/config.toml` is not
  read. `codex resume` lists the interactive sessions started in the directory you run it from;
  `--all` drops the directory filter and `--include-non-interactive` adds `codex exec` runs.
  Resuming still puts text the box wrote in front of a Codex on your computer, for the project that
  box was given: the same trade-off as Claude's archive. Box sessions archived into
  `~/.codex/sessions` by earlier foldyard versions stay there; each also still sits, under the same
  name, in the checkout's `.devbox-codex/sessions` unless that was cleaned.

  Copilot's `session-state/` carries the same shape of risk: each session directory records its
  working directory (`workspace.yaml`), and `copilot --resume` moves there, so a session from
  another project would switch a Copilot on your computer into that directory. Box sessions
  therefore go to a Copilot home of foldyard's own, one per project —
  `~/.foldyard/<project>/transcripts/copilot` — and never into `~/.copilot`. Only UUID-named session
  directories are copied, so the CLI's housekeeping siblings (its lock directory) stay behind. To
  resume one:

  ```bash
  cd <checkout> && COPILOT_HOME=~/.foldyard/<project>/transcripts/copilot copilot --resume
  ```

  It is a separate Copilot home, so log in there once (`COPILOT_HOME=… copilot login`), and your own
  `~/.copilot` settings are not read.

  With an explicit archive dir (`fy transcripts <dir>` or `FOLDYARD_TRANSCRIPTS_ARCHIVE`) all three
  agents go there, Codex's under `codex-sessions/` and Copilot's under `copilot-sessions/`.

  ```toml
  [claude]
  transcript_sync_seconds = 30
  ```

All three agent tables deep-merge, so `foldyard.local.toml` can set one key (your model) without
redeclaring the team's. `fy config widenings` lists their keys under **agent steering**.

- **`[vscode]`** — mounts the vscode-server volume so `fy code` reuses its server across box
  recreations, and has `fy code` write the attached-container config (extensions + settings) from
  these keys. foldyard writes that file itself; nothing from the repo (such as
  `.vscode/extensions.json`) feeds it. The table is read from the *adopted* config, and `fy code`
  runs the adopt gate first, because extensions can install into your own `~/.vscode/extensions`
  ([ADR-0026](./adrs/0026-vscode-attach-config-is-declarative.md)). `fy code` also starts VS Code
  with an empty SSH agent, an empty git config and the editor's credential forwarders pinned off
  ([security](./security.md#editor-attach-credential-bridges)); what a manual attach still brings is
  removed in the box, and `fy verify` reports what's left
  ([security](./security.md#fy-verify-prove-it-dont-trust-it)).

  - **`extensions`** — marketplace ids (`publisher.name`) installed on attach, without a click. The
    Dev Containers extension and invalid ids are dropped. Default: `[]`.
  - **`settings`** — VS Code settings applied to the box's server (Remote [Machine] scope), e.g.
    `"remote.autoForwardPorts" = false`. Settings can't run code. foldyard adds its own pin (the
    proxy and token-service ports are never auto-forwarded). Values must be JSON-compatible (no TOML
    dates). `fy code` re-applies them on the next attach after a change. Default: `{}`.

  The settings sit above the instance's own user settings and below the checkout's gitignored
  `.vscode/settings.json`, so the table is team policy and that file stays yours. They reach the
  `fy code` window only. Personal tweaks go in `foldyard.local.toml`. Deleting the `_generatedBy`
  key from the written config file stops `fy code` writing it.

  Each worktree gets its own VS Code instance. The first `fy code` for a worktree copies your own VS
  Code's user settings, keybindings and snippets into it, leaving out settings that point at another
  container engine (Docker Desktop's socket or context). After that the instance's settings are its
  own; delete its `User/settings.json` to copy yours again. Some settings are foldyard's on every
  `fy code`, whatever the instance or this table says: `dev.containers.dockerPath`, the program Dev
  Containers runs to reach containers, is set to foldyard's own engine CLI (podman), so the attach
  needs no `docker` on your computer; and the credential forwarders listed in
  [security](./security.md#editor-attach-credential-bridges) are switched off. Because those pins
  have to land, `fy code` refuses to launch when it can't rewrite the instance's `settings.json`
  (comments or invalid JSON in it): fix the file or delete it. `fy code` also installs the Dev
  Containers extension (`ms-vscode-remote.remote-containers`) when it's missing; it goes into
  `~/.vscode/extensions`, so your everyday VS Code gets it too.

  ```toml
  [vscode]
  extensions = ["anthropic.claude-code", "charliermarsh.ruff", "biomejs.biome"]

  [vscode.settings]
  "remote.autoForwardPorts" = false
  ```

## `[reclaim]`

Your project's own disk cleanup. foldyard decides *when* — before a `fy up` build when the engine
store is under 20% free (or under 5 GiB), the same threshold `fy doctor` warns at, or on demand with
`fy reclaim` — and first runs its own sweeps: dangling images over a day old, images of removed
worktrees, and images its build just replaced. Then it runs your script **in the box**, with the
checkout as working directory.

```toml
[reclaim]
script = "dev-stack/reclaim.sh"   # checkout-relative; e.g. pnpm store prune, uv cache prune,
                                  # trimming test artefacts, a stale buildx state volume
```

- **`script`** — checkout-relative path. Default: none. An executable script runs by its own shebang
  (`#!/usr/bin/env bash` gets bash); a file without the executable bit runs under `sh`, which in a
  Debian-based box is dash, not bash.

The script gets the box's environment and nothing more: it needn't (and shouldn't) `eval`
`fy shellenv`, which is for recipes — it switches on `set -euo pipefail` and moves to the main
checkout, and its output is bash.

Best-effort: output streams to the terminal, a non-zero exit is reported but doesn't stop `fy up`,
and a stopped box is a note (run `fy reclaim` in the box to reach its volumes). Per-worktree caches
are reachable only from that worktree's box.

**A prune that fails with `Permission denied` in a shared volume** is usually SELinux, which the
VM's guest enforces. Each container has its own label, and a file copied into a volume from the
container's own filesystem (`/tmp`, say) can keep it. Once that container is recreated, no other
container can delete the file. `ls -Z` shows the label. Point the step that writes such files at a
temp dir on the volume itself (`TMPDIR`), and clear the stuck ones once from a throwaway container
run with `--security-opt label=disable`.

## `[plugins.<name>]`

Plugin opt-ins: declaring the table, even empty, loads the plugin. Without it you never see its
switches, daemons or box wiring.

```toml
[plugins.gcp-metadata]
project = "my-gcp-project"
sa_labels = { app = "app-runtime", box = "log-reader" }
```

- **`[plugins.gcp-metadata]`** — the GCP metadata emulator and its token service.
  - **`project`** — the GCP project whose service accounts it impersonates; the gcp levels need it.
    Env: `GCP_PROJECT`.
  - **`sa_labels`** — service-account names by role, e.g.
    `{ app = "app-runtime", box = "log-reader" }`. Default: `{}`.
- **`[plugins.github]`** — **removed**: GitHub is `[[inject]]` rows now (`kind = "github-app"`,
  `kind = "gh-cli"`, above). A config still carrying the table stops `fy up` and `fy box up`, which
  print the rows to replace it with, computed from it. The App's private key moves from `GH_PEM_B64`
  to the switch's `FY_INJECT_<SWITCH>` in `host.env`, and `permissions` has no successor: the App
  installation's permissions are the scope
  ([ADR-0031](./adrs/0031-credentials-are-protocol-kinds-the-credential-owns-its-scope.md)).
- **`[plugins.fakecred]`** — a zero-secret testing switch pair and fake token service, for
  exercising modes, TTLs and daemons without real credentials; see
  [testing-modes.md](./testing-modes.md). Env: `FAKECRED_PORT` (the fake service's port).
- **`[plugins.auth0-sim]`** — an Auth0-simulator harness (project-specific; slated for removal from
  foldyard, [ADR-0024](./adrs/0024-declarative-consumer-axes-no-repo-path-plugins.md)).
  - **`sim_dir`** — repo-relative harness dir; its `.certs-local/` holds the localhost cert the
    doctor checks read. Absent disables those checks. Env: `FOLDYARD_AUTH0_SIM_DIR`.
  - **`container`** — the simulator's compose-service suffix (full name `<prefix>-<suffix>`),
    restarted when a fresh cert is served. Default: `"auth0-sim"`. Env:
    `FOLDYARD_AUTH0_SIM_CONTAINER`.
- **`[plugins.llm]`** — enables the `llm` switch (project-specific, slated for removal likewise). No
  keys.

## Supervisor settings

Two more top-level tables tune the supervisor, foldyard's background process on your computer:

- **`[host] notifications`** — post desktop notifications when a credential stops or starts working
  again, and when a process first crosses out of a container in a monitored VM boot (macOS only
  today). Default: `true`.
- **`[resnapshot_on_capability]`** — `switch = ["service", …]`: compose services the supervisor
  recreates when that switch's credential check goes from failing to working — from the current
  mode, so a service still on an older mode's settings catches up too. For a service that fetches
  credentials once at startup and would otherwise keep the broken state. Running services are
  recreated, and so are ones that crashed (exited with an error, e.g. because that startup fetch
  failed); one that was stopped or never started is left alone. Default: `{}`.

```toml
[resnapshot_on_capability]
gcp = ["api"]
```

## The adopted config: what the host actually runs

![A repo edit does nothing until you adopt it: anything that can write the checkout can change foldyard.toml, but your computer keeps running the copy you adopted. The change is logged and shown by fy doctor, and launches show the diff and offer adopt, revert or ignore. The box can't adopt; only you can, from your computer.](https://github.com/twistco/foldyard/raw/main/docs/assets/foldyard-adopted-config.svg)

`foldyard.toml` and its local overlay sit **inside the repo**, so anything that can write the
checkout can change them: an agent in the box, an `npm install` script, a branch you checked out to
review. Parts of it decide what your computer does with credentials — which host an `[[inject]]`
switch sends its token to, which traffic `passthrough` leaves undecrypted. So your computer doesn't
read the working tree. It reads a copy you **adopted**, kept in
`~/.foldyard/adopted/<checkout>-<hash>/`, keyed by the checkout's path so the config can't redirect
the lookup ([ADR-0022](./adrs/0022-host-runs-the-adopted-config.md)).

Day to day:

- The first `fy up` / `fy host restart` in a fresh checkout shows its config and asks to adopt it:
  Enter adopts, anything else stops there. Until it is adopted, your computer runs nothing for that
  checkout — no proxy, no token services — and `fy doctor` says so. Other commands say so up front
  too; the ones whose answer would be a guess (`fy shellenv`, and every command that acts on the
  stack or the box, such as `fy build`, `fy ps` or `fy reclaim`) stop there rather than act on no
  config.

- After that, an edit does nothing on your computer until adopted. The supervisor logs the change
  once and notifies you, and `fy doctor` shows a warning row.

- `fy up`, `fy box up`, `fy host restart` and `fy code` ask before starting anything:

  ```
  ⚠ foldyard.toml changed since the host adopted it [main]
    --- adopted/foldyard.toml
    +++ tree/foldyard.toml
    @@ …
    [a]dopt · [r]evert the file · [i]gnore for now (default):
  ```

  **adopt** runs the new config (within a tick, no restart). **revert** puts the file back to the
  adopted copy (a file the copy doesn't have is moved aside into the adopted dir, not deleted).
  **ignore** keeps the adopted copy and asks again next time. With no terminal (CI, a detached
  launch) nothing is adopted.

- The same as commands: `fy config status`, `fy config diff`, `fy config adopt`, `fy config revert`.
  They run on your computer only — the box can't adopt its own config.

- `fy config widenings` lists what the adopted config lets through: how many hosts `passthrough`
  leaves undecrypted (`@all` is about 200), where each switch delivers its credential (including
  ones not switched on, and marking `HELD BACK` a switch that is on but overlaps another, so the
  proxy injects neither), which agent prompts are shared vs personal, and keys that are renamed or
  no longer honoured. A `fy doctor` row summarises it.

- Each worktree has its own adopted copy, since a branch may declare different plugins. Switching
  branches counts as a change and gets asked about. `fy worktree add` settles a new worktree's first
  adoption: identical to main's adopted copy is adopted without asking, anything else is shown as a
  diff against main and adopted only at the prompt ([git](./git.md#worktrees)). Until a worktree you
  made with `fy worktree add` is adopted, your computer runs nothing for it.

- **A worktree is always in main's project**, adopted or not: it shares main's state dir, port band
  and VM. Its project and machine (`[project] name`/`prefix`,
  `[machine] name`/`backend`/`worktrees_root`) come from main's adopted copy; where main declares no
  `[project].name`, from main's directory name, as main's own does. A box is given them when it's
  made, so it names a worktree's stack (and main's) as your computer does, never from a working tree
  holding an edit nobody adopted; a box made before that reads main's tree, and `fy box up` asks
  once for `fy box recreate` to give it them. What a worktree's own `foldyard.toml` says for those
  keys isn't read, and the review at its adoption and `fy doctor`'s `adopted config` row say so (a
  branch that renames the project takes effect once main adopts the rename).

**Scope:** adoption governs what your computer does — daemons, injection, `passthrough`, and the
switches `fy mode`/the TUI show. Compose files, `[box]` tools and bootstrap, and ports still read
the working tree: they only affect the VM, which untrusted code can already reach.

## Host state: `~/.foldyard/`

![Config in the repo, control on your computer: foldyard.toml and the gitignored foldyard.local.toml live in the repo, where the box can write them; your computer holds the adopted copy, the mode for each checkout, host.env with the secrets, the allowlist store and the logs under ~/.foldyard/, where nothing in the box can reach them — apart from the folders the VM shares on Lima: from-box, which the box writes, and, where the share can enforce read-only, to-box, which it can only read.](https://github.com/twistco/foldyard/raw/main/docs/assets/foldyard-config-and-state.svg)

All state on your computer lives under `~/.foldyard/`, outside the repo, so nothing in the VM or box
can read it or raise its own access. The exceptions are the two folders a Lima VM shares, both empty
of secrets: the from-box, which the box writes, and the to-box, which it can only read and which is
mounted only where Lima's share enforces that (`vz` with virtiofs, `qemu` with 9p;
[security](./security.md#the-boundary-a-disposable-vm-that-mounts-only-your-repo)).

Shared by all projects:

- **`ports.json`** — the port-range registry. Each project gets 200 ports (first come, from 41000):
  proxy listeners at `base+0..89` (one per worktree offset), token services at `base+100..189`, the
  VM's ssh forward at `base+190`. Stable across restarts; entries for deleted projects are harmless
  and can be removed by hand. Env: `FY_PORTS_FILE`; `FY_PROXY_PORT` / `GCP_MINTER_PORT` bypass
  allocation.
- **`adopted/<checkout>-<hash>/`** — the adopted config per checkout (see above).

Per project, `~/.foldyard/<project>/` (env `FOLDYARD_STATE_DIR` relocates it):

- **`host.env`** — secrets and identities the token services read (App ids, captured keyless tokens,
  injector tokens). One per project, shared by every worktree.
- **`allow-store.json`** — the egress grants, at every level. Outside the repo, so the box can't
  grant itself access.
- **`allow-effective.json`** — the resolved allowlist the proxy re-reads per request (the store
  minus expired grants).
- **`build-tokens.json`** — hashed secrets for live image builds, which unlock build-only grants at
  the proxy.
- **`host-supervisor.log`** — the supervisor's combined log, including every daemon it runs. Past 16
  MiB it moves to `host-supervisor.<UTC time>.log`, and the newest three of those are kept; a line
  longer than 8 KiB keeps its start and says how much was cut.
- **`tui.log`** — every warning and error `fy tui` showed, with the traceback of any failure it
  caught, so a toast that's gone isn't lost (`tui.log.1` holds the previous megabyte).
- **`host-supervisor.heartbeat`** — refreshed each supervisor tick; launch verbs read its age to
  tell a healthy supervisor from a stuck one.
- **`capabilities.json`** — the latest credential-check results `fy mode`/`fy state` show.
- **`blocked-daemons.json`** — daemons the supervisor is holding back, with the reason.
- **`clock-offset`** — test-only clock skew set by `fy clock`; absent normally.
- **`to-box/`**, **`from-box/`** — the two directories the VM shares on Lima (see
  [What the VM mounts](#what-the-vm-mounts)): read-only to the box, and box-writable.
- **`main/`** — the main checkout's `dev-mode.json` (its mode) and `logs/` (per-daemon JSONL logs:
  proxy, token services).
- **`worktrees/<name>/`** — the same for each worktree, so each branch holds its own mode (a
  per-branch setting, not an isolation boundary — see [security.md](./security.md#threat-model)).

(An older install may still have a top-level `dev-mode.json`; the main checkout keeps using it until
`main/dev-mode.json` exists.)

In the repo, foldyard also generates gitignored files next to `foldyard.toml` (`init` adds them to
`.gitignore`): `.devbox-ca/`, `.devbox-claude/`, `.devbox-codex/` and `.devbox-copilot/`
(transcripts, where they are still bound into the checkout), `.devbox-foldyard/`, and
`.dev-mode.json` — a read-only copy of the mode for tools in the box. Nothing grants access based on
it.

## Environment variables

Per-key overrides are listed with their keys above. The globals:

| Variable | What it does |
| -- | -- |
| `FOLDYARD_REPO` | The repo root, skipping the walk up from the working directory. |
| `FOLDYARD_PROJECT` | The project name (state-dir key). |
| `FOLDYARD_ENGINE` | The engine CLI (`podman`/`docker`). |
| `WORKTREE` | The active worktree; empty = the main checkout. Set in the box; inferred from the working directory on your computer. |
| `WT_OFFSET` | Worktree port offset, bypassing pins and the hash. |
| `PODMAN_MACHINE` | The VM name. |
| `MACHINE_BACKEND` / `MACHINE_VMTYPE` / `MACHINE_FIREWALL` / `MACHINE_HOST_FIREWALL` / `MACHINE_RUNTIME` / `MACHINE_MONITOR` / `MACHINE_RELEASE_FILES` / `MACHINE_CPUS` / `MACHINE_MEMORY` / `MACHINE_DISK` | `[machine]` overrides. |
| `FY_PROXY_PORT` | The proxy's base port, bypassing the port-range registry. |
| `GCP_MINTER_PORT` | The gcp token service's base port, likewise. |
| `FY_HOST_ALIAS` | The address containers use to reach daemons on your computer — for a customised Lima network with a different host gateway. |
| `FOLDYARD_COMPOSE_EXTRA` | Extra compose files (path-separator-joined), appended last so they win. |
| `FOLDYARD_NO_VERSION_NUDGE` | Silences the `recommended_foldyard_version` nudge. Never affects the floor or `fy doctor`. |
| `FOLDYARD_PODMAN_DESKTOP` | `0`/`1`: Podman Desktop integration off/forced on (see `[machine]`). |
| `IN_DEVBOX` | `1` inside the box; what foldyard's "am I on your computer?" checks use. Set by foldyard — don't set it yourself. |

## Internal / advanced

Test and CI hatches with no `foldyard.toml` keys; you shouldn't normally need them.

- **State-path overrides** — `FOLDYARD_STATE_DIR`, `FOLDYARD_MODE_FILE`, `FOLDYARD_HOST_ENV`,
  `FOLDYARD_ALLOW_STORE`, `FOLDYARD_ALLOW_FILE`, `FOLDYARD_BUILD_TOKENS`, `FOLDYARD_LOG_DIR`,
  `FOLDYARD_SUPERVISOR_LOG`, `FOLDYARD_HEARTBEAT_FILE`, `FOLDYARD_CAPABILITIES_FILE`,
  `FOLDYARD_BLOCKED_DAEMONS_FILE` — each repoints one of the state files above.
- **`FOLDYARD_CLOCK_OFFSET`** — clock skew in seconds, overriding `fy clock`'s file.
- **`FOLDYARD_LOG_TAIL_BYTES`** — how much of the GCP minter log's end the TUI reads (default 256
  KiB). The Network Log reads the whole retained egress log instead.
- **`FOLDYARD_CHECKOUT`** / **`FOLDYARD_ENV_OVERRIDE`** — set *by* foldyard for the stack: the
  checkout it mounts (main or a worktree) and the per-checkout env-override file.
