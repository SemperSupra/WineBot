# CRE × WineBot 11 — OCI bridge smoke (R084)

This is a source-exact, public-only cross-product **interface feasibility** test,
not a release of the private CRE runtime. It makes two separate, parallel
standard free-tier hosted builds from the same pinned WineHQ 11 WineBot source:
one ordinary runtime and one instrumented image.

## Placement

The WineBot target runs in its existing read-only, resource-limited Docker
container with six external synthetic fixture volumes. A **separate** CRE-
compatible probe runs as a container with only the WineBot internal session
network, UID/GID 1000, read-only root, all capabilities dropped, no privilege
escalation, capped memory/PIDs/CPU, and one role-specific API token per process.
It does not share WineBot state volumes, the Docker socket or host PID namespace.
An independent third container, with network disabled and a read-only fixture
volume, checks the actual saved Notepad data.

The sidecar currently reuses the locally built WineBot OCI filesystem to avoid
a third, unpinned interpreter image. The Python probe is a narrowly scoped
public implementation of the **integration surface**, not the private CRE
workspace binary, a production CRE sidecar image, or a general debugger.
It does not add a competing scheduler, credential issuer or control broker.

## What is exercised

| Boundary | Runtime | Instrumented |
| --- | --- | --- |
| Exact source and passive winebot.runtime/1 discovery | Required | Required |
| Native Wine 11 Notepad GUI, granted brokered AHK keyboard and save | Required | Required |
| Observer-only credential and denied keyboard/trace mutation | Required | Required |
| Windows AHK hook keydown+keyup, independent of broker key-sent | Must be absent | Required |
| Operator toggle of Windows hook stop/start with readback | Disabled | Required |
| Disabled hook emits no fresh window key events during a distinct independently verified real GUI save | Not applicable | Required |
| Restarted hook emits fresh keydown/up during independently verified restoration of original text | Not applicable | Required |
| WinInspect observation capability discovery | 409 disabled | Not-installed, unverified |
| STOP_NOW, denied fresh grant/renewal and complete targeted edit/save, unchanged independent saved content | Required | Required |
| Still-running AHK sensor emits no fresh fixture-window keys during denied edit/save | Not applicable | Required |
| Independent persisted byte check from a network-none container | Required | Required |
| No host Docker socket, guest data mount, capabilities or writable root in the probe | Required | Required |

The actual control action remains mediated by WineBot; the probe cannot bypass
the broker. The observer cannot actuate. Published logs use fixed stage markers;
credentials, screenshots, event payloads, process contents and private CRE
source are never published. Only disposable generated test volumes are removed.

## What is *not* qualified

The private CRE instrumented runtime is **not built or deployed** by this test.
The CRE workspace's frozen API 1.1 and cre.products/1 remain with their owner.
WinInspect v0.5.0/wire 0.4.0 is not admitted; no genuine WinInspect provider or
event feed is claimed. Dynamic watchpoint/GDB attachment to Wine internals,
Wine server/kernel/syscall and driver hooks, arbitrary vantage-point selection,
QEMU/VHE GPU/MMIO/DMA/IRQ, native WinBot oracle, independently authenticated
multi-actor control, hostile guest isolation, native assistive technology,
virtual-machine fidelity and physical hardware remain separate gates.

For those deeper vantages, prefer a separately approved host or VM monitor
and typed least-authority relay; **do not** add Docker privileged mode, host
PID or SYS_PTRACE to the default target/observer just to make a test pass.
Linux containers isolate processes; they are not substitutes for a hypervisor
or a physical device probe.

## Reproduction and custody

The workflow at .github/workflows/cre-wine11-oci-bridge.yml is PR-only,
same-repository-only, and executes two mode jobs in parallel on public hosted
Ubuntu 24.04, each with a hard 45-minute timeout. The entrypoint is
scripts/cre/qualify-oci-bridge.sh; it checks exact commit identity, source
cleanliness and the unconditional R075 publication hold before any build.
A partial or stale receipt is never treated as success.

The hook differential uses the existing Windows event timestamp filter and window scope. A separate network-none verifier checks the initial, disabled-sensor and final saved data; stale hook records cannot satisfy the restarted-sensor predicate. It does not establish arbitrary key fidelity, reliable capture of every transition, or synchronized remote clocks.

Acceptance requires both actual built-mode CI jobs to pass (not merely syntax
checks), fixed independent sensor and actuator stage markers and byte readback.
New registry publication, hardware approval and protected-main merge are
forbidden. All eight pre-hardware gates remain open; status is
NOT_READY_FOR_HARDWARE_TEST.

Authoritative handoffs:
- WineBot: https://github.com/mark-e-deyoung/winebot-research/issues/3
- CRE: https://github.com/mark-e-deyoung/ghidra-tools/issues/4
- WineBot owning delivery PR: https://github.com/SemperSupra/WineBot/pull/250

## R084 follow-on: positive retirement and engine-version checks

The final `qualified` marker now requires independent actual `wine --version`
major 11 or later and successful Docker provider inventory **after** explicit
Compose teardown and removal of this run's six synthetic external volumes.
Exact pre-teardown Compose container IDs, the Compose project label, the unique
sidecar/verifier workcell label and names, and both expected network and volume
names must be absent from successful inventories. An inventory failure is a
failed qualification, not evidence of absence. Emergency cleanup remains best
effort on failure and cannot generate PASS. No global prune or deletion of
unrelated objects; this checks Docker-scoped retirement, not arbitrary host
process or hardware retirement. The verifier checks decoded fixture file text,
not a fixed encoding or byte-identical cross-platform file representation.

## R084 follow-on: post-STOP denied-effect witness

The independent verifier checks saved content immediately before STOP and
again after a complete denied targeted edit/save sequence. The synthetic
writer must receive refusal for renewal and for a fresh valid acknowledged
grant, followed by 423 for each key request; the session must still report
STOP, USER control and no lease. Instrumented mode also requires its previously
positive Windows hook to remain running and report no fresh fixture-window
keydown/up during the bounded denied sequence. The runtime mode checks saved
content and broker state, not independent absence of keyboard delivery.
This is a bounded same-session effect witness; it does not prove every
in-memory GUI state remained unchanged, all events were captured, the control
broker survives crashes, or arbitrary actors are isolated.

## R084 follow-on: selectable application vantage

The fixture now starts two actual Wine Notepad windows with separate synthetic
files. The restricted observer discovers both through the existing X11
`/windows` inventory and requires disjoint nonempty numeric X11 identifiers.
The brokered writer selects the second title, checks both identities remain
observable, and edits/saves only that window. The network-none verifier checks
the second file changed and the original did not; both are checked again after
STOP. In instrumented mode the independent AHK hook must record fresh
keydown/up for the selected sibling and none for the original during the
bounded operation. Runtime does not claim independent Windows key sensing.
This correlates two application-level observation sources and independently
checked effects. X11 identifiers are not Windows HWNDs; title matching is not
a proof of arbitrary unique native targeting or capture of every event.
No private CRE runtime, new provider, system-call, debugger, VM or hardware
vantage is added. No identifiers, event payloads or fixture files are uploaded.

## R084 follow-on: lease expiry and explicit recovery

Before selecting the second window, renew the existing hybrid-control grant
for two seconds and wait for actual elapsed time. A complete targeted edit/save
must be denied with 423, renewal must be denied with 403, and the same session
must report USER control, no lease and WAIT rather than STOP. The independent
network-none verifier checks both original and sibling saved text unchanged.
Instrumented mode requires no fresh hook events for either fixture window
during the denied sequence while the hook remains active. A new acknowledged
challenge/grant must then succeed; the existing real sibling edit, hook pair
and independently verified saved contents establish recovery of useful
actuation before the separate STOP experiment. Runtime claims no independent
key sensing. This is a bounded same-session lease-expiry and recovery witness,
not durable authority across process crashes, concurrent actor isolation, or
arbitrary host/VM/device instrumentation.

## R084 follow-on: unresolved target fail-closed witness

While a valid acknowledged lease remains active and both positively exercised
fixture windows remain live, request a fixed nonexistent window title using
explicit X11 and AHK keyboard backends. A complete synthetic edit/save sequence
must receive target/dispatch refusal (not lease denial), and instrumented mode
must see no fresh fixture-window hook events. Independently verify both saved
texts unchanged even if a backend reports unexpected success. Fixed result
markers identify the backend and refusal/hook predicate without publishing
raw event or response data. An actual failure is a production-owner blocker,
not permission to relax this test or modify other workcells. X11 identifiers
and AHK title matching remain distinct; this does not prove arbitrary native
handle, stale-window race or in-flight cancellation behavior.

### Unresolved-target failure containment

The exact predecessor `61783783c388b4e6720a67f2fada80022c1611a5` failed the AHK missing-window refusal in both Wine 11 modes (public Actions run [46414370762](https://github.com/SemperSupra/WineBot/actions/runs/46414370762)). Instrumented AHK hook absence and independent sibling saved-content preservation also failed; xdotool refusal passed. This is a production actuator targeting defect, not permission to repair the actuator in this workcell. The negative assertions remain mandatory. The runner now attempts both independent readbacks, STOP and the same confirmed Docker retirement even after a missing-target failure. A successful STOP or retirement never turns an actuator/effect failure into qualification. Post-STOP content checks retain the original expected content; a pre-existing mismatch can therefore still fail them. This is failure-path evidence, not a production fix or arbitrary vantage integration. No raw evidence, registry push or bridge artifact upload.

### Distinguish new saved effects after STOP from prior corruption

The independent network-none verifier snapshots each synthetic file immediately
before STOP and again after the denied sequence. Each read is bounded to 1 MiB;
missing, oversized or malformed receipts fail closed. Only fixed pass/fail
markers are emitted; digests remain in disposable runner scratch and are never
printed or uploaded. Matching before/after byte digests establish no newly
observed saved-byte change for that file even if the earlier wrong-target
operation already corrupted its contents. This does not clear the original
expected-text or missing-target failure. Both valid snapshots, both equalities,
STOP, existing expected-text checks and confirmed retirement are mandatory for
qualification. Two observed snapshots do not establish the absence of transient
writes or unsaved/in-memory effects. This is a staged qualification change, not
a production actuator repair, new runtime result or arbitrary CRE vantage.
