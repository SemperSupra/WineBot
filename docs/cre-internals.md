# WineBot CRE-aware internals — sensors, actuators, protectors (R086)

## Purpose and ownership

WineBot must be observable and controllable as an embodiment, not only a
place for CRE to run applications. This feature presents a bounded read-only
self-description and instantaneous internal observation through the existing
authenticated HTTP API. The CRE runtime remains the owner of experiment
admission, independent observation, effect verification and validation. WineBot
remains the owner of its own ordinary input broker, Wine startup, capture,
control policy, host launcher and user data.

This is a finite **winebot.cre.sap/1** projection, not CRE's closed
**cre.products/1** contract, a replacement for WinInspect or Agent Dispatch,
a general registry, a new credential/lease issuer or an alternate actuator
execution path. No new mutation endpoints or privileges are introduced.

## Operator and machine journeys

An operator or CRE adapter first calls **GET /cre/capabilities** with the same
X-API-Key authentication already required elsewhere. A read-only token is
sufficient to discover without granting actuation. Then
**GET /cre/snapshot** samples broker, session presence, input-hook process and
bounded cgroup-v2 event counters. The response has a UTC sampling timestamp
but **no monotonic observation sequence or event loss guarantee**. The values
are local process observations, not independent evidence that a guest or host
performed a requested effect.

The human interface should show three categories, and display their exact
state without presenting disconnected entries as actionable. Deterministic
automation and reasoning agents use the same IDs and source-bound states,
rather than scraping labels from a second GUI model. Native EN/DE/TH labels
may be supplied later by the consumer without translating raw evidence, IDs
or machine states. This initial increment is an authenticated machine/API
surface; a completed human workflow or assistive technology test is **not**
claimed.

### Sensors

- **Runtime:** selected mode and source revision from the WineBot build
  environment. A build-declared source is not an OCI manifest digest or a
  trusted provenance attestation.
- **Control broker:** current control mode, STOP intent and lease-admission
  assessment from the existing broker's detached state; this does not change
  an existing lease or run a command.
- **Linux resource counters:** bounded, numeric, current cgroup-v2 memory and
  PID limit-event samples. If absent or malformed, unavailable is returned.
  These do not prove ancestor/container/host resource containment.
- **Windows input hook / WinInspect:** presence/mode/compatibility descriptions.
  Process presence does not prove event delivery, ordering, complete coverage,
  stable target identity or low loss. Native WinInspect v0.5.0/wire0.4 remains
  unadmitted.
- **Syscalls, guest kernel, hypervisor, GPU and physical hardware:** reported
  as tool-only or not connected, never manufactured from the presence of a
  debugger binary.

### Actuators

The contract names only the existing API surfaces: brokered keyboard/mouse,
session STOP, and instrumented trace start/stop. A CRE actor must first obtain
authority from the original WineBot policy; this listing is **not an execution
grant**. No generic CRE actuator, generic command execution, debugger stepping,
memory write, or checkpoint-restore endpoint is introduced.

An HTTP 200 result from the input API is only *API-acknowledged*. Actual
effects require target identity, external observation and an independent
postcondition. Current R084 cross-product public work exposed a wrong-window
actuation failure, so **input.exact-target-identity** is explicitly a
known gap even if a keyboard command was acknowledged.

### Protectors

**http.api-token**, **http.read-only-role**, **runtime.instrumentation-gate**
and the cooperative broker STOP/human-priority rules are implemented in their
existing owners. Their presence is described truthfully, not promoted to
independent system-wide security acceptance. Snapshot STOP means requested;
already completed input effects cannot be undone and a self-observed stop is
not proof that a process/VM/container is retired.

The following remain unavailable or require external verification:
stable window/process-incarnation binding before mutation, independent
per-operation effect proof, trusted lifecycle writer fencing, full Docker or
TrueNAS/KVM containment, host/guest-kernel probes, VHE/GPU/device protectors
and recovery from a compromised or unavailable WineBot process. Higher
privilege protectors should be external to the low-trust Wine workload, using
the existing CRE/HLIB/VHE/Foundry or host controllers. **Do not** grant the
default WineBot or CRE probe host PID, Docker socket or SYS_PTRACE access
merely to satisfy a sensor checkbox.

## Safety and verification

Responses include no token, session directory, file content, target window
title, process ID, private provider identity or raw event data. No network
scan, process spawn, WinInspect daemon launch, disk mutation or guest/host
control is performed by either CRE GET endpoint. Access is protected by the
existing global API authentication, including read-only role restrictions.

Mandatory **tests/test_cre_contract.py** covers unauthorized access, correct
runtime/instrumented differences, passive WinInspect handling, STOP
projection without broker mutation, absence of false target/custody claims,
malformed cgroup refusal and credential/path redaction. Source-exact public
GitHub Actions CI and candidate image qualification are required before
acceptance, and successful tests establish only this endpoint's stated
scope. No image publication, private CRE source or user data enters public
CI. R075 publication hold and all eight pre-hardware gates remain open:
**NOT_READY_FOR_HARDWARE_TEST**.

Next independent work, in order: bind stable window identity/incarnation and
atomic action admission to the existing input broker; validate real target
effects using the R084 CRE sidecar and independent state oracle; add
externally attested process/container/VM protections; consume the projection
in the real CRE workspace and the three-audience user interface. Keep source
owners and security admission separate, no parallel controller.
