"""experimental.py — what foldyard ships as EXPERIMENTAL, and what would graduate each one.

"Experimental" makes one or both of two claims, and they graduate differently:

- **may change** — the interface (a config key, an output format, a payload) isn't frozen. It
  graduates when a maintainer decides to freeze it: a decision, not evidence.
- **unproven in use** — the interface is settled but nobody has lived with it yet. It graduates on
  evidence. foldyard has no telemetry, so in practice that is a maintainer's own day-to-day use on
  a real project — and it proves the feature for that kind of project only.

Each entry names the config that turns the feature on, what is unproven, and what would graduate
it, so the label is a to-do list rather than a mood: without the last field, labels either stay
forever (and readers learn to ignore them) or are dropped quietly with nothing having changed.

Everything that SAYS experimental derives from here: the ``experimental`` row of ``fy doctor``
(what the adopted config turns on — :func:`doctor_row`), the Experimental panel of ``fy --help``
(each entry's ``verbs``) and the ``*(experimental)*`` tags in
docs/configuration.md (``tests/test_experimental.py`` holds docs and register together, both
ways). A changelog fragment introducing one carries ``experimental: true`` in its frontmatter
(``.changes/README.md``). Graduating one is deleting its entry and its doc tag, plus a
``.changes/`` entry under Changed that says so.

Stdlib only; reads config through the ambient readers (on the host, the ADOPTED snapshot).
"""

from __future__ import annotations

from dataclasses import dataclass

MAY_CHANGE = "may change"
UNPROVEN = "unproven in use"


@dataclass(frozen=True)
class Feature:
    key: str  # "<table>.<field>", as docs/configuration.md lists it
    value: str  # the value that turns it on
    reader: str  # the `config` reader that resolves it (env var included), by name
    kinds: tuple[str, ...]  # MAY_CHANGE and/or UNPROVEN
    unproven: str  # what isn't known yet — shown by `fy doctor`
    graduates_when: str  # what would end it — for maintainers; reviewed when it's met
    doc_mark: str  # the exact text in docs/configuration.md that carries its tag
    # Top-level `fy` verbs that exist for this feature: `fy --help` lists them under Experimental.
    verbs: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        table, field = self.key.split(".", 1)
        return f'[{table}] {field} = "{self.value}"'


REGISTER: tuple[Feature, ...] = (
    Feature(
        key="machine.runtime",
        value="gvisor",
        reader="machine_runtime",
        kinds=(UNPROVEN,),
        unproven=(
            "no maintainer runs a project under it day to day yet, and CI can't (it needs nested "
            "virtualisation); the box's runtime strip has been seen to matter only once, on a "
            "podman 6 guest. Compose runs in the VM under it since 0.16.0: the premise that the VM "
            "user reads nothing a box can't was checked by hand on the x86 rig, but no test "
            "probes it through the filtered socket yet (#236), and on Linux a box can't create "
            "files on the checkout when your user's primary gid differs from the VM user's (#234)"
        ),
        graduates_when=(
            "a maintainer has run a real project under it day to day for a month, with nothing "
            "filed against it in that time still open"
        ),
        doc_mark="- **`runtime`** *(experimental)*",
    ),
    Feature(
        key="machine.vmtype",
        value="krunkit",
        reader="machine_vmtype",
        kinds=(UNPROVEN,),
        unproven=(
            "krunkit is experimental upstream, macOS/arm64 only, and not covered by CI; foldyard "
            "never picks it on its own"
        ),
        graduates_when=(
            "upstream calls krunkit stable, and a maintainer has run a real project on it day to "
            "day for a month with nothing filed against it in that time still open"
        ),
        doc_mark="`krunkit` *(experimental)*",
    ),
    Feature(
        key="machine.monitor",
        value="observe-files",
        reader="machine_monitor",
        kinds=(MAY_CHANGE, UNPROVEN),
        unproven=(
            "its event volume is measured on one kernel and a few installs only, and no guest has "
            "loaded its policy in CI yet"
        ),
        graduates_when=(
            "the pilot has measured its volume, and the host-tier e2e loads it and sees a write"
        ),
        doc_mark='`"observe-files"` *(experimental)*',
    ),
    Feature(
        key="machine.monitor",
        value="observe",
        reader="machine_monitor",
        kinds=(MAY_CHANGE, UNPROVEN),
        unproven=(
            "its event format, `fy monitor --json` output and hook payload aren't frozen; it "
            "passes the host-tier e2e on Linux and WSL2 hosts, but no maintainer runs it day to "
            "day yet"
        ),
        graduates_when=(
            "the event format and hook payload are declared stable (docs/monitor-pipeline.md's "
            "open questions settled), and a maintainer has run it on a real project day to day "
            "for a month with nothing filed against it in that time still open"
        ),
        doc_mark="- **`monitor`** *(experimental)*",
        verbs=("monitor",),
    ),
    Feature(
        key="machine.attribution",
        value="record",
        reader="machine_attribution",
        kinds=(MAY_CHANGE, UNPROVEN),
        unproven=(
            "the network log's `origin` field may change before step 3 of ADR-0034 builds on it; "
            "it passes the host-tier e2e on Linux and WSL2 hosts and was tried by hand on one "
            "macOS (vz, arm64) guest, but no maintainer runs it day to day yet, and real "
            "image-build load, gVisor, podman 6, `fy verify` and `fy box up` haven't been tried "
            "under it"
        ),
        graduates_when=(
            "the `origin` field is declared stable (or step 3's ADR has settled it), and a "
            "maintainer has run it on a real project day to day for a month — parallel image "
            "builds included — with nothing filed against it in that time still open"
        ),
        doc_mark="- **`attribution`** *(experimental)*",
    ),
    Feature(
        key="machine.compose",
        value="vm",
        reader="machine_compose",
        kinds=(MAY_CHANGE, UNPROVEN),
        unproven=(
            "every compose call and a project's own box image run in the VM, and its own e2e "
            "module passes on vz, Linux and WSL2 hosts, but the other host-tier modules have run "
            "with it on under vz only, it hasn't run under gVisor, and "
            "no maintainer uses it day to day yet. Registry logins on your computer don't reach "
            "the VM, and a box that writes the VM user's ~/.bashrc can read a build's gate token "
            "before the runner starts (docs/compose-in-vm-scope.md)"
        ),
        graduates_when=(
            "the host tiers pass with it on in CI on Linux and WSL2, a maintainer has run a real "
            "project on it day to day for a month with nothing filed against it in that time "
            "still open, and it becomes the default with the host path and composeguard deleted "
            "(phase 4 of docs/compose-in-vm-scope.md)"
        ),
        doc_mark="- **`compose`** *(experimental)*",
    ),
    Feature(
        key="copilot.keyless",
        value="api-key",
        reader="copilot_keyless",
        kinds=(UNPROVEN,),
        unproven=(
            "the fixed host list has only been exercised with one CLI build and a Copilot-only "
            "fine-grained PAT on github.com; it hasn't been lived with across the "
            "individual/business/enterprise hosts, and the PAT's Copilot Requests scope hasn't "
            "been checked against every CLI call. The `oauth` rung has its own entry."
        ),
        graduates_when=(
            'a maintainer has run a real project with `[copilot] keyless = "api-key"` day to day '
            "for a month, on the plan-specific hosts their seat uses, with nothing filed against "
            "it in that time still open"
        ),
        doc_mark='    - **`"api-key"`** *(experimental)*',
    ),
    Feature(
        key="copilot.keyless",
        value="oauth",
        reader="copilot_keyless",
        kinds=(UNPROVEN,),
        unproven=(
            "the `/copilot_internal/` path limit and the emergency TTL are a bet on the CLI's "
            "current endpoints: a new api.github.com call outside that prefix gets no token, and "
            "the broad gh token still reaches Copilot's own hosts (including the MCP endpoint) "
            "until the TTL lapses. Neither has been lived with on an org/enterprise seat, and the "
            "optional `oauth_user` login selector hasn't been tried with several github.com "
            "accounts on one host."
        ),
        graduates_when=(
            'a maintainer has run a real project with `[copilot] keyless = "oauth"` day to day for '
            "a month, including an org/enterprise seat, finding no missing path and no need to "
            "lengthen the TTL, with nothing filed against it in that time still open"
        ),
        doc_mark='    - **`"oauth"`** *(experimental)*',
    ),
)


def turned_on() -> list[Feature]:
    """The register's features the current config turns on. A value the reader refuses is
    preflight's to report, not this one's: it reads as off here."""
    from . import config

    on = []
    for f in REGISTER:
        try:
            value = getattr(config, f.reader)()
        except SystemExit:
            continue
        if value == f.value:
            on.append(f)
    return on


def doctor_row() -> tuple[bool | None, str, str]:
    """``(ok, name, detail)`` for ``fy doctor``. Always green: turning on an experimental feature
    is a choice, not a fault — the row exists so the choice is never forgotten."""
    on = turned_on()
    if not on:
        return True, "experimental", "none turned on"
    detail = "; ".join(f"{f.label} — {', '.join(f.kinds)}: {f.unproven}" for f in on)
    return True, "experimental", detail
