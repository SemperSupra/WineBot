# Disposable Wine 11 runtime images

The prebuilt candidate images have two explicit operating modes. Both use the
same WineHQ **11.0.0.0~trixie-1** engine and the same WineBot source revision.
Mode selection is independent of headless/interactive display, input ownership
and visual presentation. It does not grant a control lease or host privileges.

| Capability | `runtime` | `instrumented` |
| --- | --- | --- |
| Wine 11, desktop viewer, ordinary brokered keyboard/mouse input | Included | Included |
| Read-only root, UID/GID 1000, external writable state | Included | Included |
| Automatic input tracing | Disabled | X11 and Windows tracing enabled |
| Recording and debug capture | Refused | Available explicitly |
| Native debugger, syscall tracer, recording tools, Wine hook DLLs | Omitted | Included |
| WinInspect provider binary | Omitted | Separately admitted provider required |
| WinInspect observer API | Disabled | Available when a compatible provider is installed |
| Prewarmed prefix, Windows Python, AutoIt, ML models, test/development tools | Omitted | Omitted |

These are **Linux/amd64 OCI images**. The deployment recipe is intended for a
Linux container host, a Linux VM, or Docker Engine in WSL2. It does not install
Windows, configure a hypervisor, supply GPU passthrough, or claim qualification
on an untested physical device. Software graphics is the cloud baseline.

## Start a prebuilt image (historical development envelope; not hardware authorization)

**Publication hold:** The existing source-specific development images are historical
qualification objects, not hardware-approved candidates. New automatic registry
publication is suspended pending all mandatory pre-hardware gates and independent
security/publication clearance. Do not use the instructions below for a hardware
test until the owning roadmap explicitly admits the exact candidate.

Use the source revision and immutable registry digest recorded together by the
`Wine 11 Disposable Candidate Images` workflow. Image names are
`ghcr.io/sempersupra/winebot:sha-<full-source-sha>-runtime` and
`ghcr.io/sempersupra/winebot:sha-<full-source-sha>-instrumented`. Use the workflow's
`ghcr.io/sempersupra/winebot@sha256:...` result for deployment; there is no automatic
`stable` or release-tag promotion.

From that exact source checkout on the container host:

```bash
scripts/bin/winebot-runtime start --name desktop \
  --image ghcr.io/sempersupra/winebot@sha256:<qualified-runtime-digest> \
  --mode runtime --visual human
```

No local image build occurs. The launcher pulls the admitted image, creates
private random credentials, prepares six distinct external volumes, and waits
for real API readiness (`status=ok` and all runtime invariants satisfied).
Open `http://127.0.0.1:8000/ui`. The command prints the location of the private
credential file; `scripts/bin/winebot-runtime credentials --name desktop`
prints its contents in your local terminal. In the dashboard **Configuration**
panel, enter the API control token and click **Save Token**. Under **VNC Access**,
set **VNC Port** to **6080**, enter the VNC password, and click **Save Password**.
Leave **VNC Host** blank to use the dashboard's hostname. The default dashboard
port 8000 also selects viewer port 6080 when the VNC Port field is blank.
**Save Password** submits a requested password or reconnects the viewer. After
changing a host or port, click **Reconnect** above the desktop (or **Reconnect
VNC** in the settings panel) to open a fresh connection with those settings.
Never put credentials in a URL.

For a separate instrumented workcell, use the instrumented digest, another
instance name, and unused loopback ports:

```bash
scripts/bin/winebot-runtime start --name investigation \
  --image ghcr.io/sempersupra/winebot@sha256:<qualified-instrumented-digest> \
  --mode instrumented --visual cv --api-port 8010 --viewer-port 6090
```

For this example, open `http://127.0.0.1:8010/ui` and retrieve the separate
credentials with `scripts/bin/winebot-runtime credentials --name investigation`.
Save that instance's API token, then set **Configuration → VNC Access → VNC
Port** to **6090**. Enter its VNC password, click **Save Password**, and click
**Reconnect**. The dashboard cannot infer a custom viewer port from API port
8010; enter the value supplied to `--viewer-port` explicitly.

The launcher stores instance choices with its private credentials. Contradictory
explicit mode, visual or port options are rejected on subsequent starts. A new
image requires a separate instance through this initial launcher; application
state migration or upgrade rollback is not silently performed.

```bash
scripts/bin/winebot-runtime status --name desktop
scripts/bin/winebot-runtime stop --name desktop
scripts/bin/winebot-runtime start --name desktop
```

Each instance is bound to its private control directory. Another directory using
the same instance name is refused before it can replace credentials or write the
existing volumes. Keep that directory in place for the life of the instance;
copying credentials elsewhere does not transfer its ownership.

Stop first attempts Wine quiescence, then terminates the verified containers
through Docker even if Wine does not cooperate. A clean stop removes the
disposable containers/network and retains every external volume. The next start
creates new containers over the same state. The launcher never deletes volumes
or recursively changes ownership of existing user files.

An interrupted start, failed quiescence or uncertain termination blocks automatic
restart and preserves the state for inspection. A failed stop command can
therefore mean the container was terminated but its state has not been admitted
for reuse. Do not remove the control reservations merely to bypass that result;
use a new instance name for a fresh disposable experiment while the retained
state is reconciled. Failed ownership inventory, bind-backed/aliased volumes or
a foreign container using the same state also refuse startup.

## Data and network boundaries

The image holds immutable WineBot code and the empty application mount. Prefix,
home, configuration, user files, retained evidence and shared state each have a
separate external volume. Temporary files live in bounded tmpfs mounts. For a
separately versioned immutable application pack, use the existing
`compose/layered.yml` contract and its digest/volume preflight.

`compose/disposable.yml` publishes only loopback API and viewer ports, drops all
runtime capabilities, enables no-new-privileges and sets 2 CPU equivalents,
3 GiB memory without additional swap, and 512 processes. Its internal Docker
network blocks normal outbound access. A bounded ingress process from the same
image publishes the loopback ports and forwards only API 8000 and viewer 6080
to the Wine service. It receives no state volumes or credentials; only that
process also joins a normal Docker network. Its separate limit is 128 MiB,
0.5 CPU equivalents and 32 processes. This avoids Docker's
[internal-only port publication limitation](https://github.com/moby/moby/discussions/53256)
without giving the Wine workload an external network route.
Applications requiring external services
need an explicitly reviewed network override. The workload receives neither a
Docker socket nor the launcher's host control directory.

The host launcher serializes administration within the Docker daemon and keeps
its ownership and operation reservations outside the workload. These small
reservation containers are never started and mount no data. They survive an
ambiguous operation so another caller cannot silently take over its state.
This is **not** the separately
tracked protected lifecycle authority and does not establish hostile guest,
multi-tenant, hypervisor or physical-device isolation. A Windows workload and
WineBot API currently share a Linux user inside the container. Place hostile
workloads inside the appropriately qualified outer VM/containment layer.

## Human and computer vision presentation

`--visual human` requests Wine 144 DPI and grayscale text smoothing. `--visual cv`
requests 96 DPI with grayscale smoothing. These are launcher settings, not
measurements of the running desktop. Retained `/config/winebot.env` and
`/config/winebot.instance.env` are loaded at startup and can override the initial
Wine configuration. Verify effective registry DPI and X11 dimensions independently
when reproducible geometry matters; changing browser presentation does not change
these retained settings or grant control authority.

The dashboard's **Viewer presentation** setting is separate. Human readable fits
the desktop into available space; Computer vision inspection keeps source pixels
unscaled and suppresses visual motion. Viewer controls and status stay outside
the application pixels. Browser presentation does not change permissions,
recording policy or Wine DPI. The screenshot API returns the actual desktop
pixels, independent of browser scaling.

Keyboard-accessible dashboard controls, drawer focus handling, named buttons,
reduced motion and forced-color rules are tested in the browser. The remote
desktop canvas remains a pixel surface. It does not itself expose Windows
application semantics to a screen reader; native assistive-technology and
application/provider interoperability need their own acceptance evidence.

## Ordinary operator pilot acceptance

Run this checklist only on an admitted exact image and an authorized test
instance. The current PR qualification receipt is not a deployable image.
Use synthetic documents and a rights-cleared application for acceptance.

1. Record the approved source revision, image digest, mode, host and supported
   application. Confirm the instance status and retain the private control
   directory. Keep tokens out of screenshots, URLs and reports.
2. Open the dashboard and use the keyboard to reach the viewer and its
   controls. Verify visible focus, a way to leave the viewer, focus return to
   the invoking control, and understandable connection and error status.
   Check the guest application's keyboard behavior separately. Dashboard
   browser checks alone do not establish guest screen-reader support.
3. Save a synthetic document, close and reopen it, and verify its contents.
   Confirm that read-only observers cannot modify the session. Exercise the
   authorized human takeover and confirm conflicting input is refused.
4. Stop the named instance and check its status. Restart it and reopen the
   document. If stop or restart reports uncertain state, preserve the
   volumes and follow the ownership reconciliation procedure above. Do not
   delete control reservations or volumes to force a restart.
5. For an update, verify a quiesced backup and use a separately admitted
   instance for the new image. Verify restored data and application reopening
   before accepting the update. Retain the prior instance and backup for
   rollback. This launcher does not automatically migrate state.
6. Record pass, fail or not run for each step with the exact source and image
   identity. Submit only consented, redacted feedback and synthetic
   reproductions to the owning DLE. Pause the pilot on data loss, failed
   control arbitration or unexpected exposure.

## WinInspect and reverse engineering consumers

`GET /health/runtime` is a passive `winebot.runtime/1` capability document.
`GET /health/wininspect` reports a normalized provider state without starting a
daemon. Absence, incompatibility, installed tools and observed behavior are
different states. The candidate intentionally does not bundle the incompatible
WinInspect v0.4.4 portable provider (wire 0.3.0). The adapter requires exact wire
**0.4.0**; do not loosen the check to make an old provider appear functional.

When that provider is admitted, `compose/wininspect-provider.yml` is an opt-in
overlay. Set `WINEBOT_WININSPECT_PROVIDER_DIRECTORY` to the verified portable
directory directly containing `wininspectd.exe` and `wininspect.exe`, and use it
with `compose/disposable.yml` and the instrumented image. It mounts the provider
read-only without copying it into a public image. A missing host directory is
rejected, not created. Verify the actual provider package hash before mounting;
the wire handshake establishes compatibility, not package authenticity. The
initial host launcher uses only the default recipe; this provider overlay is an
explicit Compose deployment for the separately qualified integration workcell.

An instrumented deployment with an independently admitted compatible provider
can use `/observation/capabilities`, `/observation/open` and `/observation/poll`.
The observation contract is `winebot.observation/1`, a window-lifecycle subset.
Opaque signed cursors are scoped to the current session and API process;
handover/restart, invalid cursors and provider gaps require reopening. Observing
does not grant actuation authority. Ordinary input continues through existing
session leases and STOP handling.

`API_READONLY_TOKEN` is an optional separate API credential for reads. Mutation
methods are refused before endpoint execution. It is an API role, not OS
isolation from a same-user guest. The deployment launcher generates independent
control and observer tokens.

CRE consumers should preserve body, target, observer, mediator and validator
identity separately and bind records to the source revision and OCI digest.
Do not map this capability document to a full-stack acceptance claim: guest
kernel/hypervisor/device sensors, debugger stepping, memory-write actuators and
transactional checkpoint restore are not connected by this contract. The
instrumented tooling layer is a composition point for those outer systems.

## Candidate qualification and publication

The [open-source tool inventory](open-source-vantage-points.md) records the
available observation and control tools and the additional checks they support.

Public hosted CI builds both final images, exercises actual Wine Notepad input
and persisted save through the API, checks read-only/token/control negatives
and independent Windows input events, then stops and restarts the tracer.
It compares a real noVNC framebuffer with the native Wine screenshot, checks
human/CV presentation, captures only synthetic desktop pixels, and verifies state after abrupt
container replacement. The same tested local objects are scanned. On the PR qualification path only
the bounded qualification JSON is retained publicly; screenshot bytes and SBOMs
remain on the disposable runner. Registry mutation, signing and attestation
publication are suspended until the eight pre-hardware gates and independent
clearance are enforced against exact source and image identities. Raw runtime
logs, private source, credentials and user data are excluded from public
publication.

Previously published development digests passed through the actual launcher on a hosted runner: custom
loopback ports, observer access, stop, saved-name restart, unchanged credentials,
and exact persistent bytes in a newly created container. A second private
control directory must be refused without changing the running instance.
A real failure of Wine quiescence must still terminate the scoped container,
retain its volumes and block restart. This produces
`deployment.json` only after owned fixture cleanup also succeeds.

Read the exact run's `qualification.json`, `publication.json` and
`deployment.json`; a green older
source or a pushed tag alone is insufficient. Candidate publication does not
assert WinInspect provider acceptance, complete reverse engineering coverage,
physical-hardware qualification, protected hostile-actor control, or a stable
release. Those acceptance decisions remain separately evidenced.

## Building an explicitly selected source candidate

Normal use pulls prebuilt images. For a source build, run
`bash scripts/ci/build-wine11-base.sh` before the legacy development Compose
targets. They now require the local `winebot-base:wine11-ci` dependency and
refuse Wine versions below 11. The candidate-image workflow builds its lean
base and both targets itself; it does not depend on the historical Wine 10 base
tag or on a prewarmed prefix.
