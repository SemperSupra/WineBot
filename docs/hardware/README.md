# WineBot virtual and physical hardware venue preflight (R081)

**Disposition: NOT_READY_FOR_HARDWARE_TEST.** This is an executable *plan*
and a synthetic fail-closed shape check, not a device test, security review,
image admission, or permission to access actual hardware. All eight mandatory
pre-hardware gates in the [roadmap](../roadmaps/2026-11-autonomous-rdte-hardware-gates.md)
remain open.

## Purpose and evidence boundaries

WineBot can be hosted inside a Linux/amd64 container or a Linux VM, but
container qualification does not establish actual TrueNAS/KVM, QEMU TCG,
GPU/audio/USB/gamepad, native Windows or assistive-technology behavior.
The venue plan deliberately separates those execution environments.

| Venue | Required observation before acceptance |
| --- | --- |
| Linux/amd64 OCI container | Pinned image, cgroup/UID/permissions, real app input/output, STOP and state replay |
| TrueNAS/KVM Linux VM | Exact guest/kernel, VirtIO/display/audio interfaces, qualified container inside guest, replay |
| QEMU/TCG emulated devices | Exact synthetic motherboard/device/driver contract and observable event evidence; no physical claims |
| Existing WinBot native Windows VM | Exact licensed Windows build and matched application/fixture postconditions as a behavioral oracle |
| Physical GPU/audio/USB/gamepad/AT | Explicit owner venue admission, device/driver inventory, real human and assistive acceptance, rollback |

No source or binary with private provenance is to be put on public hosted runners.
Historical GHCR development digests are **not** admitted hardware candidates.
No source upgrade, live Wine prefix mutation, Docker socket mount, arbitrary
host-device pass-through, external network access or new registry publication is
authorized by this planning artifact.

## Offline validation

The [machine-readable plan](venue-plan-v1.json) intentionally has missing
candidate digests, NOT_RUN observations and no review or rollback receipts.
From repository root:

    python3 scripts/ci/verify_hardware_venue_plan.py docs/hardware/venue-plan-v1.json
    python3 -m pytest -q tests/test_hardware_venue_plan.py

The first command succeeds only as valid-draft: NOT_READY_FOR_HARDWARE_TEST.
The following command **must return exit code 3** and refuse a promotion claim:

    python3 scripts/ci/verify_hardware_venue_plan.py docs/hardware/venue-plan-v1.json --require-ready

This checker validates a small static public plan. It cannot authenticate
GitHub receipts, OCI descriptors, keyless attestations, independent security
reviewers, workload-capture privacy, or physical test results. A syntactically
valid receipt is **not** provenance proof. Do not promote images or update
readiness gates using this checker alone.

## Next admitted work

1. Independently bind a *new* candidate source SHA, exact OCI manifest subjects,
   rights/driver inventory, tested objects and signed review evidence without
   enabling publication. Use read-only verification and negative tests.
2. In authorized disposable **VMs**, exercise actual KVM, guest/container
   cgroup and UID boundaries, QEMU emulated display/input/audio/USB sensors,
   state preservation and human STOP. Record UNKNOWN where not observable.
3. Use existing WinBot for the native Windows oracle, and install only an
   admitted WinInspect provider with the required wire contract. Keep private
   source and raw traces in private custody.
4. Prepare backup/restore and device rollback manifests before any physical
   GPU, audio, gamepad or accessibility hardware test; acquire the required
   physical venue approval separately.

Software emulation, synthetic CI, or a successful hosted-runner screenshot
does not establish physical hardware qualification.
