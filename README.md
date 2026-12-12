# WineBot

## Wine 11 disposable candidates

For the slim prebuilt runtime and instrumented images, source-bound qualification, and deployment on Linux container hosts/VMs/WSL2, start with [Disposable runtime](docs/disposable-runtime.md). These candidates use explicit digests and separate persistent state; their capability report distinguishes unavailable WinInspect/provider and hardware integration from verified runtime behavior. Existing stable releases remain separate.


> **For AI Agents & Automation:** See [AGENTS.md](AGENTS.md) for the API and programmatic control guide.

WineBot is a containerized harness for running Windows GUI applications under Wine in headless or interactive modes. It provides a stable virtual desktop for automation and optional VNC/noVNC access for debugging.

## Control Surfaces

WineBot provides two primary CLI tools for interaction, depending on your role:

| Tool | Purpose | Context |
| :--- | :--- | :--- |
| **`scripts/wb`** | **Developer/Lifecycle Tool**. Build, test, and manage the project infrastructure. | **Host Machine**. Uses Docker/Compose to manage the environment. |
| **`scripts/winebotctl`** | **Operator/Agent Tool**. Control a running WineBot instance via the API. | **Anywhere**. Inside the container, or remotely via the network. |

### 1. Developer Tool (`scripts/wb`)
Use this for project maintenance and verification:
- `./scripts/wb bootstrap`: Verify host dependencies.
- `./scripts/wb lint`: Run containerized linting (Ruff/Mypy).
- `./scripts/wb test`: Run unit and E2E tests.
- `./scripts/wb build [intent]`: Build local images (e.g., `slim`, `dev`, `rel`).
- `./scripts/wb vuln`: Run vulnerability scans.
- `./scripts/wb ctl`: Alias for scripts/winebotctl.

### 2. Operator Tool (`scripts/winebotctl`)
Use this to automate applications:
- `scripts/winebotctl health`: Check API status.
- `scripts/winebotctl screenshot`: Capture the virtual desktop.
- `scripts/winebotctl apps run "/path/to/app.exe"`: Launch a Windows app.
- `scripts/winebotctl input click 100 200`: Perform a mouse click.
- `scripts/winebotctl lifecycle shutdown --yes`: Shutdown the instance.
- `scripts/winebotctl config profile set human-desktop`: Set a profile.

## Configuration

WineBot uses a unified, validated configuration system based on environment variables. 

| Variable | Default | Description |
| :--- | :--- | :--- |
| `API_TOKEN` | (Random) | Security token for API access. |
| `WINEBOT_LOG_LEVEL` | `INFO` | DEBUG, INFO, WARNING, ERROR, CRITICAL. |
| `WINEBOT_COMMAND_TIMEOUT` | `5` | Subprocess execution limit in seconds. |
| `WINEBOT_SESSION_ROOT` | `/artifacts/sessions` | Path to store session data. |
| `WINEBOT_MAX_DETACHED_PROCESSES` | `500` | Cap for tracked detached subprocess records. |
| `WINEBOT_RESOURCE_MONITOR_INTERVAL_SECONDS` | `5` | Background resource monitor tick interval. |
| `WINEBOT_SESSION_CLEANUP_INTERVAL_SECONDS` | `60` | Session cleanup cadence. |
| `WINEBOT_LOG_FOLLOW_ACQUIRE_TIMEOUT_SECONDS` | `0.05` | Max wait when acquiring a log-follow stream slot. |
| `WINEBOT_SHUTDOWN_GUARD_TTL_SECONDS` | `120` | Duplicate shutdown guard TTL window. |
| `WINEBOT_ALLOW_HEADLESS_HYBRID` | `0` | Explicit override to allow headless `hybrid` control mode. |
| `WINEBOT_INACTIVITY_PAUSE_SECONDS` | `180` | Auto-pause recording when idle (seconds). |
| `WINEBOT_INACTIVITY_PAUSE_SECONDS_HUMAN` | (Unset) | Optional human-specific inactivity threshold override. |
| `WINEBOT_INACTIVITY_PAUSE_SECONDS_AGENT` | (Unset) | Optional agent-specific inactivity threshold override. |
| `WINEBOT_INACTIVITY_RESUME_ACTIVITY_SECONDS` | `10` | Activity recency window for auto-resume. |
| `WINEBOT_INACTIVITY_MIN_PAUSE_SECONDS` | `15` | Minimum paused dwell time before auto-resume. |
| `WINEBOT_INACTIVITY_RESUME_COOLDOWN_SECONDS` | `10` | Cooldown after auto-pause before auto-resume is allowed. |
| `WINEBOT_PERF_METRICS` | `1` | Enable runtime performance metric logging. |
| `WINEBOT_PERF_METRICS_SAMPLE_SECONDS` | `30` | Monitor sample period for perf metric snapshots. |
| `WINEBOT_TELEMETRY` | `1` | Master telemetry toggle. |
| `WINEBOT_TELEMETRY_LEVEL` | `standard` | Telemetry detail mode (`minimal`, `standard`, `debug`). |
| `WINEBOT_TELEMETRY_FEATURES` | (Unset) | Optional allowlist of features (`recording,input,control,automation,lifecycle,health,runtime`). |
| `WINEBOT_TELEMETRY_CAPABILITIES` | (Unset) | Optional allowlist of capabilities (comma-separated). |
| `WINEBOT_TELEMETRY_FEATURE_SETS` | (Unset) | Optional allowlist of feature sets. |
| `WINEBOT_TELEMETRY_SAMPLE_RATE` | `1.0` | Probability of event emission (0.0-1.0). |
| `WINEBOT_TELEMETRY_MAX_EVENTS_PER_MIN` | `600` | Global telemetry emission cap per minute. |
| `WINE_DPI` | `96` | Wine DPI setting for consistent UI layout across sessions. |
| `WINE_KEYBOARD_LAYOUT` | `00000409` | Wine keyboard layout (hex LCID). Default: US English. |
| `WINE_FONT_SMOOTHING` | `grayscale` | Font smoothing mode: `off`, `grayscale` (CV-friendly), or `cleartype` (human-friendly). |
| `WINE_FORCE_FOCUS` | `0` | Aggressive focus assistance for agents. Set to `1` to prevent lost-focus issues. |
| `WINE_WINETRICKS` | (Unset) | Comma-separated list of winetricks components to install at startup (e.g., `vcrun2019,dotnet48`). |

Invalid environment values now fail closed at startup with explicit validation errors.
For full runtime/scalability controls, see `docs/scalability.md`.

## Docker Runtime on This Host

Docker Desktop has been removed from this Windows host. Docker Engine v29.6.1
runs inside WSL2 `Ubuntu`.

From Windows, use explicit WSL commands:

`wsl -d Ubuntu docker <args>`

`wsl -d Ubuntu docker compose <args>`

Do not rely on bare `docker` in PowerShell unless the user's profile has loaded
local proxy functions. Use `docker compose`, not `docker-compose`. See
[docs/DOCKER_ENGINE_ON_WSL2.md](docs/DOCKER_ENGINE_ON_WSL2.md).

## Quickstart

Headless:

`wsl -d Ubuntu docker compose -f compose/docker-compose.yml --profile headless up --build`

> **Note:** Headless mode uses Xvfb for display — **2D rendering only**.
> There is no hardware-accelerated OpenGL, Direct3D, or Vulkan support.
> Applications requiring 3D/GL rendering will not work. See
> [`docs/known-limitations.md`](docs/known-limitations.md#22-no-hardware-acceleration-in-headless-mode).

Interactive (VNC + noVNC):

`wsl -d Ubuntu docker compose -f compose/docker-compose.yml --profile interactive up --build`

Named defaults (recommended):

`./scripts/wb profile list`

`./scripts/wb profile up assisted-desktop --build`

`./scripts/wb profile up unattended-runner --build`

See [docs/default-profiles.md](docs/default-profiles.md) for profile definitions.

## Demo

A comprehensive input pipeline demo is available in [demo/](demo/):

```bash
docker compose -f compose/docker-compose.yml --profile interactive up -d
bash demo/scripts/input-pipeline-demo.sh
```

The demo exercises every input type (mouse, keyboard text, named keys, modifier chords,
arrow keys) and capability (file create/edit/delete, registry operations, programmatic
batch script execution) end-to-end with recording and subtitles.

See [demo/README.md](demo/README.md) for details.

Feature/capability commit mapping:

See [docs/feature-capability-commit-map.md](docs/feature-capability-commit-map.md).
Auto-generate a draft from recent commit subjects:
`./scripts/wb feature-map 200`

Daily status / handoff:

See latest status note: [archive/status/STATUS-2026-03-12.md](archive/status/STATUS-2026-03-12.md)

Status history: [archive/status/](archive/status/)

Test capability coverage matrix:

See [docs/test-capability-matrix.md](docs/test-capability-matrix.md).

Standards and conformance coverage:

See [docs/conformance.md](docs/conformance.md).

Invariant registry and enforcement model:

See [docs/invariants.md](docs/invariants.md).

Generate release/CI trust evidence bundle:

`scripts/ci/generate-trust-pack.sh artifacts/trust-pack`

## Build Intents

`BUILD_INTENT` controls packaged capabilities and defaults independently from compose profiles:

- profiles select runtime UX (`headless`/`interactive`)
- build intent selects image intent (`dev`/`test`/`slim`/`rel`/`rel-runner`)

Examples:

`BUILD_INTENT=dev docker compose -f compose/docker-compose.yml --profile interactive up --build`

`BUILD_INTENT=slim docker compose -f compose/docker-compose.yml --profile headless up --build`

`slim` is a lightweight image that skips the 1.4GB pre-warmed prefix template, ideal for CI and rapid logic verification.

`BUILD_INTENT=rel docker compose -f compose/docker-compose.yml --profile headless up --build`

`BUILD_INTENT=rel-runner docker compose -f compose/docker-compose.yml --profile headless up --build`

`rel-runner` is automation-only: no VNC/noVNC interactive stack is available. Use CLI/API-driven execution and diagnostics.

Local images are named by version+intent:

`winebot:${WINEBOT_IMAGE_VERSION:-local}-${BUILD_INTENT}`

Base runtime can be pinned independently:

`BASE_IMAGE=ghcr.io/<owner>/winebot-base:<base-version>`

CI/release builds read repository variable `WINEBOT_BASE_IMAGE` (fallback is `ghcr.io/sempersupra/winebot-base:base-2026-05-04`).

In `rel` and `rel-runner`, default logging is capped (`WARN`). Enable bounded support mode for triage:

`WINEBOT_SUPPORT_MODE=1 WINEBOT_SUPPORT_MODE_MINUTES=60 BUILD_INTENT=rel docker compose -f compose/docker-compose.yml --profile headless up --build`

Generate a local support bundle:

`scripts/winebotctl diag bundle --max-mb 200`

## Simplified Usage (v0.4+)

The updated entrypoint allows running commands directly with automatic Xvfb management and host user mapping.

**Run a command (pass-through):**
```bash
# Runs 'make' inside the container as the current host user
docker run --rm -v $(pwd):/work -w /work -e HOST_UID=$(id -u) winebot make
```

**Run a Windows executable:**
```bash
docker run --rm -v $(pwd):/work -w /work -e HOST_UID=$(id -u) winebot wine myapp.exe
```

**Interactive Shell:**
```bash
docker run --rm -it -e HOST_UID=$(id -u) winebot bash
```

## Run a Windows app (Compose)

1. Put your executable in `./apps`.
2. Set `APP_EXE` to the path inside the container (defaults to `cmd.exe` if unset).

Example:

`APP_EXE=/apps/MyApp.exe docker compose -f compose/docker-compose.yml --profile interactive up --build`

You can also set:

- `APP_ARGS` for optional arguments
- `WORKDIR` for a specific working directory
- `APP_NAME` to label the noVNC URL

## Install then run (recommended)

Install into the persistent Wine prefix:

`scripts/install-app.sh apps/MyInstaller.exe`

Run the installed app (use the Unix path to avoid backslash escaping):

`scripts/run-app.sh "/wineprefix/drive_c/Program Files/MyApp/MyApp.exe"`

List installed executables in the prefix:

`scripts/list-installed-apps.sh --pattern "MyApp"`

Run in the background:

`scripts/run-app.sh "/wineprefix/drive_c/Program Files/MyApp/MyApp.exe" --detach`

See `docs/installing-apps.md` for more options.

## Connect to the desktop

- VNC client: `localhost:5900`
- Browser (noVNC): `http://localhost:6080`

Change the default VNC password in `compose/docker-compose.yml`.

## Sessions and artifacts

Every WineBot start creates a new session under `/artifacts/sessions/session-<YYYY-MM-DD>-<unix>-<rand>/`. The session path is exported as `WINEBOT_SESSION_DIR`.

To resume an existing session on startup, set one of:
- `WINEBOT_SESSION_DIR=/artifacts/sessions/<session-id>`
- `WINEBOT_SESSION_ID=<session-id>` (uses `WINEBOT_SESSION_ROOT`)

Common locations inside the session directory:
- `screenshots/` for screenshots captured via API or scripts
- `logs/` for API/entrypoint/automation logs
- `scripts/` for API-generated scripts (AHK/AutoIt/Python)
- `user/` for app inputs/outputs (Wine user home; override with `WINEBOT_USER_DIR`)

Auto-open the dashboard (noVNC + API controls) or a VNC viewer (host helper):

`scripts/run-app.sh "/wineprefix/drive_c/Program Files/MyApp/MyApp.exe" --view novnc`

This forces interactive mode and opens the dashboard (`/ui`) with the embedded noVNC canvas. If a VNC password is set, it is passed via the URL to avoid prompts (consider the security tradeoff).

Explicit example with password:

`scripts/run-app.sh "/wineprefix/drive_c/Program Files/MyApp/MyApp.exe" --view novnc --novnc-password "winebot"`

To avoid embedding the password in the URL:

`scripts/run-app.sh "/wineprefix/drive_c/Program Files/MyApp/MyApp.exe" --view novnc --no-password-url`

If you prefer a VNC client:

`scripts/run-app.sh "/wineprefix/drive_c/Program Files/MyApp/MyApp.exe" --view vnc --vnc-password "winebot"`

Dashboard (noVNC + API controls):

`http://localhost:8000/ui` (enter `API_TOKEN` in the panel if configured)

## Unified CLI (API-first)

Use `scripts/winebotctl` to access the full API from the host or container. It supports idempotent mode and a generic API passthrough.

Examples:

`scripts/winebotctl health`

`scripts/winebotctl sessions list`

`scripts/winebotctl recording start --session-root /artifacts/sessions`

`scripts/winebotctl api POST /sessions/suspend --json '{"shutdown_wine":true}'`

Profile and config helpers:

`scripts/winebotctl config profile list`

`scripts/winebotctl config profile set human-desktop`

`scripts/winebotctl config validate`

`scripts/winebotctl config apply`

`scripts/winebotctl perf summary`

## Recording API Quick Reference

Recording action endpoints share a common response contract:
- `action`: `start|pause|resume|stop`
- `status`: legacy compatibility status string
- `result`: `converged|accepted`
- `converged`: boolean convergence signal

Common `status` values:
- `POST /recording/start`: `started`, `resumed`, `already_recording`
- `POST /recording/pause`: `paused`, `already_paused`, `idle`
- `POST /recording/resume`: `resumed`, `already_recording`, `resume_requested`
- `POST /recording/stop`: `stopped`, `already_stopped`, `stop_requested`

When `result=accepted` and `converged=false` (for example `stop_requested`), the action was accepted and is still converging; poll `GET /health/recording` until the target state is reached.

See:
- [docs/api.md](docs/api.md) (Recording Action Contract, transition guarantees, idempotency examples)
- [docs/recording.md](docs/recording.md) (recording behavior and runtime knobs)

## Take a screenshot (headless)

`docker compose -f compose/docker-compose.yml --profile headless exec --user winebot winebot ./automation/screenshot.sh`

If a session is active, the image is saved under `/artifacts/sessions/<session-id>/screenshots/` inside the container. A JSON sidecar with metadata is written next to it (`.png.json`). You can also specify a custom path or directory as an argument.

## Debug with winedbg

Run an app under winedbg's gdb proxy (port 2345):

`ENABLE_WINEDBG=1 WINEDBG_MODE=gdb WINEDBG_PORT=2345 WINEDBG_NO_START=1 APP_EXE=/apps/MyApp.exe docker compose -f compose/docker-compose.yml --profile interactive up --build`

Then connect from the host:

`gdb -ex "target remote localhost:2345"`

See [docs/debugging.md](docs/debugging.md) for scripted commands and additional tooling.

## Recording & Annotations

WineBot can record your session to video with automatically generated subtitles and positional overlays.

- **Enable recording:** Pass `--record` to `scripts/run-app.sh`.
- **Add annotations:** Use `scripts/annotate.sh` inside the container to add text or positional overlays during runtime.
- **Toggle visibility:** Subtitles and overlays are stored as separate tracks in the MKV file and can be toggled ON/OFF in players like VLC.

See [docs/recording.md](docs/recording.md) for details.

## Headless Tools & Helpers

WineBot provides helpers to simplify headless interaction:

- **X11 Inspection:** `/automation/x11.sh` (list windows, focus, search)
- **Robust Screenshots:** `/automation/screenshot.sh` (auto-detects X11 env)
- **Automation runners:** `scripts/winebotctl run ahk|autoit|python`
- **Window inspection:** `scripts/winebotctl inspect window` or `/inspect/window`
- **Internal API:** HTTP API for programmatic control (see `docs/api.md`).

See [docs/debugging.md](docs/debugging.md) for details.

## Performance & Reliability

Best practices and a low-resource compose override are documented in [docs/performance.md](docs/performance.md).
A detailed [Build Performance & Resource Utilization Report](docs/build-performance-and-resource-utilization.md) is also available.

## Run the sample CV automation

`docker compose -f compose/docker-compose.yml --profile headless exec --user winebot winebot python3 automation/find_and_click.py --template automation/assets/example_button.png`

## Run the Notepad automation

`docker compose -f compose/docker-compose.yml --profile interactive exec --user winebot winebot-interactive python3 automation/notepad_create_and_verify.py --text "Hello from WineBot" --output /tmp/notepad_test.txt --launch`

## Windows Automation Tools

WineBot includes pre-installed Windows automation tools running under Wine:

- **AutoIt v3** (`autoit`)
- **AutoHotkey v1.1** (`ahk`)
- **Python 3.13** (`winpy`)

See [docs/windows-automation-tools.md](docs/windows-automation-tools.md) for usage.
Note: pywinauto is not part of the active toolchain in this release; revisit as Wine UIA support matures.

Run the tool smoke tests:

`docker compose -f compose/docker-compose.yml --profile headless exec --user winebot winebot ./tests/run_smoke_tests.sh`

Expected smoke artifact: `/tmp/smoke_test.png`

## Smoke test

`scripts/smoke-test.sh`

Variants:

- `scripts/smoke-test.sh --full`
- `scripts/smoke-test.sh --include-interactive`
- `scripts/smoke-test.sh --include-debug`
- `scripts/smoke-test.sh --include-debug-proxy`
- `scripts/smoke-test.sh --full --cleanup`

## Releases & GHCR — publication held

The active qualification target is pinned Wine 11+ in separate runtime and instrumented modes. Registry publication and release promotion are held; do not invoke the Release or Base Image publishing workflows, push or retag candidate images, or change consumer pins. Existing GHCR development objects and release/base tag conventions are historical, not current hardware or release authorization.

For qualification, use the existing read-only `Wine 11 Disposable Candidate Images` workflow on the exact candidate source and review both mode receipts. These are local runner image IDs, not registry digests or independent security clearance. See [Disposable Wine 11 runtime images](docs/disposable-runtime.md) for mode selection, offline qualification, and the historical deployment boundary.

A successful qualification run does not authorize publication. Publication requires explicit admission through the owning release, hardware, security and evidence-custody gates.

## Documentation

- `docs/architecture.md`
- `docs/automation.md`
- `docs/api.md`
- `policy/visual-style-and-ux-policy.md`
- `docs/debugging.md`
- `docs/build-intents.md`
- `docs/feature-capability-commit-map.md`
- `docs/feature-capability-commit-map.auto.md` (generated draft)
- `docs/installing-apps.md`
- `docs/testing.md`
- `docs/troubleshooting.md`

## License

**PolyForm Noncommercial 1.0.0** with Additional Terms for Government Use.

[![REUSE status](https://api.reuse.software/badge/github.com/SemperSupra/WineBot)](https://api.reuse.software/info/github.com/SemperSupra/WineBot)

- **Non-commercial use** — Free for everyone (education, research, personal, hobby, charitable, non-profit).
- **Commercial use** — ANY commercial use by ANY person or organization requires a [commercial license](LICENSE.commercial).
- **Government use** — Requires a [commercial license](LICENSE.commercial). Government is NOT exempt under this license.

See [LICENSE](LICENSE) for the full license terms and [NOTICE](NOTICE) for third-party attributions.

**Commercial license inquiries:** See [docs/licensing.md](docs/licensing.md) or email `mark.e.deyoung@gmail.com` with subject "WineBot Commercial License".
