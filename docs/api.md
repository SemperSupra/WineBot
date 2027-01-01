# WineBot Internal API

WineBot includes an internal HTTP API to facilitate programmatic control from within the container or (if ports are mapped) from the host.

**Base URL:** `http://localhost:8000`

## Security

### Authentication
To secure the API, set the `API_TOKEN` environment variable. All requests must then include the token in the header:
- **Header:** `X-API-Key: <your-token>`

If `API_TOKEN` is not set, the API is open (not recommended for shared environments).

### Path Safety
Endpoints accepting file paths (`/apps/run`) are restricted to specific directories to prevent traversal attacks. Absolute paths must start with an allowed prefix. "Naked" filenames (no separators) are allowed and assumed to be in the Wine search path.

Allowed prefixes:
- `/apps`
- `/wineprefix`
- `/tmp`
- `/artifacts`
- `/opt/winebot`
- `/usr/bin`

## Unified CLI

Use `scripts/winebotctl` for a single CLI entrypoint to the API.

Examples:
- `scripts/winebotctl health`
- `scripts/winebotctl sessions list`
- `scripts/winebotctl recording start --session-root /artifacts/sessions`
- `scripts/winebotctl api POST /sessions/suspend --json '{"shutdown_wine":true}'`
- `scripts/winebotctl tail`
- `scripts/winebotctl config profile set human-desktop`
- `scripts/winebotctl lifecycle shutdown --yes`
- `scripts/winebotctl input trace start --layer windows`

The CLI submits each requested operation once; it never replays a local cached response or automatically retries a mutation. Legacy cache-file options are accepted but ignored. An explicit legacy `--idempotent` request without a work ID is refused for generic mutation calls rather than silently making a fresh submission. `--no-idempotent` permits a fresh attempt. Use a fresh `WINEBOT_WORK_ID` for correlation, not deduplication; after an ambiguous reply, reconcile the original operation through read-only queries before any new mutation. See [operation diagnostics](log-correlation.md#operation-diagnostics).

`scripts/winebotctl config apply --yes` validates the local configuration and submits one graceful shutdown request, not a restart or proof of effective remote configuration. Like `lifecycle shutdown`, it requires interactive confirmation, `--yes`, or `WINEBOT_CONFIRM_SHUTDOWN=YES`. Use `--instance` to validate the instance-specific configuration. The successful HTTP response body is printed to stdout; validation and operator diagnostics use stderr. A denied, redirected, unavailable or missing response is not success. After an uncertain response, reconcile lifecycle and operation state without repeating shutdown; restart through the admitted deployment mechanism and verify actual settings separately.


## Versioning and Compatibility

WineBot publishes explicit API and artifact/event schema versions.

- HTTP responses include:
  - `X-WineBot-API-Version`
  - `X-WineBot-Build-Version`
  - `X-WineBot-Artifact-Schema-Version`
  - `X-WineBot-Event-Schema-Version`
- `GET /version` returns the same values as JSON fields.
- `session.json`, `segment_*.json`, and JSONL event streams include `schema_version`.
- Readers default missing `schema_version` to `1.0` for backward compatibility with older artifacts.
- Invalid configuration values fail closed at startup with explicit validation errors.

## Endpoints

### Quick Reference
| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | High‑level health summary |
| GET | `/health/system` | System stats |
| GET | `/health/x11` | X11 status |
| GET | `/health/windows` | X11 window list |
| GET | `/health/wininspect` | WinInspect daemon health and capabilities |
| GET | `/health/wine` | Wine prefix details |
| GET | `/health/tools` | Tool availability |
| GET | `/health/storage` | Storage stats |
| GET | `/health/recording` | Recorder status |
| GET | `/health/invariants` | Runtime invariant validation report |
| GET | `/lifecycle/status` | Lifecycle status for core components |
| GET | `/lifecycle/events` | Recent lifecycle events |
| GET | `/operations` | Operation status, optionally filtered by work ID |
| GET | `/operations/{operation_id}/events` | Correlated phase and heartbeat history |
| POST | `/lifecycle/shutdown` | Gracefully stop the container |
| POST | `/openbox/reconfigure` | Reload Openbox config |
| POST | `/openbox/restart` | Restart Openbox |
| GET | `/sessions` | List session directories |
| POST | `/sessions/suspend` | Suspend a session (keep container alive) |
| POST | `/sessions/resume` | Resume a session directory |
| GET | `/sessions/{session_id}/control` | Current control state for active session |
| POST | `/sessions/{session_id}/control/challenge` | Issue one-time grant challenge token |
| POST | `/sessions/{session_id}/control/grant` | Grant agent control (requires challenge) |
| POST | `/sessions/{session_id}/control/renew` | Renew agent control lease for active session |
| POST | `/sessions/{session_id}/control/mode` | Set session control mode |
| GET | `/control/mode` | Instance/session/effective control modes |
| POST | `/control/mode` | Set instance control mode |
| GET | `/ui` | noVNC + API dashboard UI |
| GET | `/windows` | List visible windows |
| GET | `/wininspect/capabilities` | WinInspect capabilities and health |
| GET | `/wininspect/windows` | WinInspect top-level HWND list |
| GET | `/wininspect/window/{hwnd}` | WinInspect window details |
| GET | `/wininspect/screen` | WinInspect desktop information |
| GET | `/wininspect/pick` | WinInspect HWND lookup at coordinates |
| POST | `/windows/focus` | Focus a window |
| POST | `/input/mouse/click` | Click at coordinates |
| POST | `/apps/run` | Run a Windows app |
| GET | `/screenshot` | Capture screenshot (metadata sidecar + header) |
| POST | `/recording/start` | Start recording session |
| POST | `/recording/pause` | Pause recording session |
| POST | `/recording/resume` | Resume recording session |
| POST | `/recording/stop` | Stop recording session |
| GET | `/recording/perf/summary` | Summarize recording performance metrics |
| POST | `/run/ahk` | Run AutoHotkey script |
| POST | `/run/autoit` | Run AutoIt script |
| POST | `/run/python` | Run Windows Python |
| POST | `/inspect/window` | WinSpy‑style inspection |

### Health & State

#### `GET /health`
High-level health summary (X11, Wine prefix, tools, storage).
- **Response:** `{"status": "ok", "x11": "connected", "wineprefix": "ready", "tools_ok": true, "security_warning": "...", ...}`
- **Security Warning:** Reports if VNC is exposed on a public IP or running without a password.

#### `GET /health/system`
System stats (uptime, load average, CPU count, memory).

#### `GET /health/x11`
X11/display status and active window.

#### `GET /health/windows`
Window list and active window details. When WinInspect is enabled and installed,
the response also includes a `wininspect` object with enriched HWND details.

#### `GET /health/wininspect`
WinInspect daemon state, tool paths, `daemon.health`, `daemon.capabilities`, and
`daemon.status`. This endpoint starts `wininspectd.exe` lazily when available.

#### `GET /health/wine`
Wine prefix status and `wine --version`.

#### `GET /health/tools`
Presence/paths of key tools (`winedbg`, `gdb`, `ffmpeg`, etc).

#### `GET /health/storage`
Disk space and writeability for `/wineprefix`, `/artifacts`, and `/tmp`.

#### `GET /health/recording`
Recorder status and current session info (if any).

#### `GET /health/invariants`
Runtime invariant report for lifecycle/control/config constraints.
- **Response:** `{"ok": true|false, "violations": [{"code":"...", "detail":"..."}]}`

#### `GET /lifecycle/status`
Status for core WineBot components (Xvfb, Openbox, VNC/noVNC, recorder, etc).
- **Response:** includes `session_id`, `session_dir`, `user_dir`, `processes`, and `lifecycle_log`.

#### `GET /lifecycle/events`
Return recent lifecycle events.
- **Parameters:**
  - `limit` (optional): Max events to return (default: 100).
- **Response:** `{"events":[ ... ]}`

#### Operation monitoring

`GET /operations/{operation_id}` returns the current status, phase, progress and `heartbeat_epoch_ms`. `GET /operations/{operation_id}/events` accepts `after` for incremental polling and a `limit` between 1 and 200. The work ID ties the API receipt to launcher and runtime diagnostics. [Operation diagnostics](log-correlation.md#operation-diagnostics)

#### `POST /lifecycle/shutdown`
Gracefully stop the recorder and UI components, shut down Wine, and terminate the container process.
- **Parameters:**
  - `delay` (optional): Seconds to wait before terminating (default: 0.5).
  - `wine_shutdown` (optional): Whether to run `wineboot --shutdown` and `wineserver -k` before exiting (default: true).
  - `power_off` (optional): Immediately terminate the container (unsafe; skips graceful shutdown).
- **Response (graceful):** `{"status":"shutting_down","delay_seconds":0.5,"results":{"recorder":"ok","wine":{...},"components":{...}}}`
- **Response (power_off):** `{"status":"powering_off","delay_seconds":0.5}`
- **Idempotency:** Repeated requests during an in-progress shutdown return
  `{"status":"already_shutting_down","mode":"graceful|power_off"}`.

#### `POST /openbox/reconfigure`
Reload the Openbox configuration.
- **Response:** `{"status":"ok","action":"reconfigure","result":{...}}`

#### `POST /openbox/restart`
Restart the Openbox window manager.
- **Response:** `{"status":"ok","action":"restart","result":{...}}`

#### `GET /sessions`
List session directories in the session root.
- **Parameters:**
  - `root` (optional): Override session root (default: `/artifacts/sessions`).
  - `limit` (optional): Max sessions to return (default: 100).
- **Response:** `{"root":"...","sessions":[...]}`

#### `POST /sessions/suspend`
Suspend a session without terminating the container.
- **Body (JSON):**
  - `session_id` or `session_dir` (optional): Target session (default: current).
  - `session_root` (optional): Session root when using `session_id`.
  - `shutdown_wine` (optional): Stop Wine services (default: true).
  - `stop_recording` (optional): Stop active recording (default: true).
- **Transactional behavior:** If pre-suspend steps fail (e.g., stop recording or Wine shutdown),
  suspend is aborted with `500` and session state is not mutated.
- **Response:** `{"status":"suspended|completed","session_dir":"...","session_id":"...","session_mode":"persistent|oneshot","wine_shutdown":{...}}`

#### `POST /sessions/resume`
Resume an existing session directory.
- **Body (JSON):**
  - `session_id` or `session_dir` (required).
  - `session_root` (optional): Session root when using `session_id`.
  - `restart_wine` (optional): Restart Wine services (default: true).
  - `stop_recording` (optional): Stop active recording before switching (default: true).

#### `POST /sessions/{session_id}/control/renew`
Renew an existing agent-control lease.
- Requires `session_id` to be the currently active session.
- Returns `409` if the target session is not active.

### Dashboard

#### `GET /ui`
Serve the built‑in dashboard (noVNC + API controls). If `API_TOKEN` is set, enter it in the UI to authenticate API requests.
- Includes lifecycle controls (graceful shutdown and power off), component status badges, and an activity log console.

#### `GET /windows`
List currently visible windows.
- **Response:**
  ```json
  {
    "windows": [
      {"id": "0x123456", "title": "Untitled - Notepad"},
      ...
    ]
  }
  ```

### Vision

#### `GET /screenshot`
Capture a screenshot via `/automation/screenshot.sh`.
- **Parameters:**
  - `output_dir` (optional): Override output directory. If omitted, the session screenshots directory is used.
- **Response:** PNG image file.
  - **Headers:** `X-Screenshot-Path` (saved path inside container)
  - **Default storage:** If no session exists, `/tmp` is used.

#### `POST /recording/start`
Start a recording session.
- **Body (optional):**
  ```json
  {
    "session_label": "smoke",
    "session_root": "/artifacts/sessions",
    "display": ":99",
    "resolution": "1920x1080",
    "fps": 30,
    "new_session": false
  }
  ```
- **Response:** `{"status":"started","session_id":"...","session_dir":"...","segment":1,"output_file":"...","events_file":"..."}`
If a session already exists and `new_session` is false, each start creates a new numbered segment in the same session directory.

#### Recording Action Contract
All recording action endpoints (`/recording/start`, `/recording/pause`, `/recording/resume`, `/recording/stop`) return a shared envelope:

```json
{
  "action": "start|pause|resume|stop",
  "status": "legacy_status_string",
  "result": "converged|accepted",
  "converged": true,
  "recording_timeline_id": "timeline-...",
  "session_dir": "/artifacts/sessions/session-...",
  "operation_id": "uuid-when-available",
  "warning": "optional warning text"
}
```

- `status` is preserved for backward compatibility with existing scripts/UI.
- `result` and `converged` are the canonical state-convergence signals:
  - `result=converged` and `converged=true`: target state reached before response.
  - `result=accepted` and `converged=false`: command accepted, convergence still in progress.
- `recording_timeline_id` is stable for the full recording lifecycle and is written to `session.json`, `segment_*.json`, and `recording_artifacts_manifest.json`.

#### Recording Transition Guarantees
| Endpoint | Typical `status` values | Convergence guarantee |
| --- | --- | --- |
| `POST /recording/start` | `started`, `resumed`, `already_recording` | Converged on response |
| `POST /recording/pause` | `paused`, `already_paused`, `idle` | Converged on response |
| `POST /recording/resume` | `resumed`, `already_recording`, `idle`, `resume_requested` | `resume_requested` means accepted, not yet converged |
| `POST /recording/stop` | `stopped`, `already_stopped`, `stop_requested` | `stop_requested` means accepted, not yet converged |

#### Recording Idempotency Examples
Example: repeated pause (safe no-op):
```bash
curl -s -X POST http://localhost:8000/recording/pause -H 'X-API-Key: TOKEN'
curl -s -X POST http://localhost:8000/recording/pause -H 'X-API-Key: TOKEN'
```
Second call may return:
```json
{"action":"pause","status":"already_paused","result":"converged","converged":true}
```

Example: stop accepted but still finalizing:
```bash
curl -s -X POST http://localhost:8000/recording/stop -H 'X-API-Key: TOKEN'
```
Possible response:
```json
{
  "action":"stop",
  "status":"stop_requested",
  "result":"accepted",
  "converged":false,
  "warning":"Recorder stop requested; finalization still in progress."
}
```
Client behavior: treat as success-accepted, then poll `GET /health/recording` until `state=idle`.

#### `POST /recording/pause`
Pause the active recording session.
- **Response:** Contract envelope above. Typical `status`: `paused` or `already_paused`.

#### `POST /recording/resume`
Resume the active recording session.
- **Response:** Contract envelope above. Typical `status`: `resumed`, `already_recording`, `resume_requested`.

#### `POST /recording/stop`
Stop the active recording session.
- **Response:** Contract envelope above. Typical `status`: `stopped`, `already_stopped`, `stop_requested`.

#### `GET /recording/perf/summary`
Summarize metrics from `logs/perf_metrics.jsonl` for a session.
- **Parameters (optional):**
  - `session_id`
  - `session_dir`
  - `session_root` (used with `session_id`)
- **Response:** includes `metrics` keyed by metric name with percentile stats (`count`, `min_ms`, `mean_ms`, `p50_ms`, `p90_ms`, `p95_ms`, `p99_ms`, `max_ms`).

### Control

#### `GET /wininspect/capabilities`
Return WinInspect runtime health and capability flags.
- **Response:** `{"ok": true, "health": {...}, "capabilities": {...}}`.

#### `GET /wininspect/windows`
List top-level Windows HWNDs through WinInspect.
- **Parameters:**
  - `include_info` (optional, default `true`): enrich each HWND with `window.getInfo`.
- **Response:** `{"ok": true, "count": 1, "windows": [...]}`.

#### `GET /wininspect/window/{hwnd}`
Inspect a single HWND through WinInspect.
- **Parameters:**
  - `include_tree` (optional, default `false`): include `window.getTree`.
- **Response:** `{"ok": true, "info": {...}, "tree": {...}}`.

#### `GET /wininspect/screen`
Return WinInspect desktop geometry and DPI information.

#### `GET /wininspect/pick`
Return the HWND at a desktop coordinate.
- **Parameters:** `x`, `y`.
- **Response:** `{"ok": true, "picked": {...}, "info": {...}}`.

#### `POST /windows/focus`
Focus a specific window.
- **Body:** `{"window_id": "0x123456"}`
- **Response:** `{"status": "focused", "id": "..."}`

#### `POST /input/key`
Send keys through an authenticated, policy-admitted control session.

- Explicit `backend: "xdotool"` with a resolved `window_id` uses X11
  directed synthetic events (XSendEvent); some applications ignore them.
  A successful command/HTTP `status: "sent"` is dispatch acknowledgement,
  **not** proof of application receipt or an application state change.
- Without a requested target, xdotool uses the active desktop focus (XTEST).
  Use only when the caller intentionally controls the current focus, on an
  isolated desktop with no concurrent human input. Verify the focus and an
  application-level postcondition; do not automatically retry an ambiguous
  dispatch or silently drop a requested target.
- A supplied title that cannot resolve to an X11 window on the xdotool path
  fails with `xdotool_target_unresolved`; it must not send keys to the
  current focus. The AHK title path remains distinct.
- The Wine 11 directed-key/save acceptance remains a release gate. An
  alternate focused-mode result is a differential, not a waiver or proof
  of atomic focus binding. Keep X11 window IDs distinct from native HWNDs.

#### `POST /input/mouse/click`
Click at specific coordinates.
- **Body:** 
  ```json
  {
    "x": 100, 
    "y": 200, 
    "button": 1, 
    "window_title": "Notepad", 
    "relative": true
  }
  ```
- **Response:** `{"status": "clicked", "trace_id": "...", ...}`
- **Notes:** Supports relative clicking if `window_title` is provided and `relative` is true. Clicks are validated against the current `SCREEN` resolution if not relative.

#### `GET /input/trace/status`
Get input trace status for the active session.
- **Response:** `{"running": true, "pid": 123, "state": "running", "log_path": "...", ...}`

#### `POST /input/trace/start`
Start input tracing (mouse motion, clicks, keypresses).
- **Body (optional):**
  ```json
  {
    "include_raw": false,
    "motion_sample_ms": 0
  }
  ```
- **Response:** `{"status": "started", "pid": 123, "log_path": "..."}`

#### `POST /input/trace/stop`
Stop input tracing.
- **Response:** `{"status": "stopped", "session_dir": "..."}`

#### `GET /input/trace/x11core/status`
Get X11 core input trace status (xinput test).
- **Response:** `{"running": true, "pid": 123, "state": "running", "log_path": "...", ...}`

#### `POST /input/trace/x11core/start`
Start X11 core input tracing.
- **Body (optional):**
  ```json
  {
    "motion_sample_ms": 10
  }
  ```
- **Response:** `{"status": "started", "pid": 123, "log_path": "..."}`

#### `POST /input/trace/x11core/stop`
Stop X11 core input tracing.
- **Response:** `{"status": "stopped", "session_dir": "..."}`

#### `GET /input/trace/client/status`
Get client (noVNC) input trace status.
- **Response:** `{"enabled": true, "log_path": "...", ...}`

#### `POST /input/trace/client/start`
Enable client (noVNC) input trace collection.
- **Response:** `{"status":"enabled","log_path":"..."}`

#### `POST /input/trace/client/stop`
Disable client (noVNC) input trace collection.
- **Response:** `{"status":"disabled","session_dir":"..."}`

#### `POST /input/client/event`
Ingest a client (noVNC UI) input event.
- **Body:** arbitrary JSON fields for the event.
- **Response:** `{"status":"ok"}` (or `{"status":"ignored"}` when disabled).

#### `GET /input/trace/windows/status`
Get Windows-side input trace status.
- **Response:** `{"running": true, "pid": 123, "state": "running", "backend": "hook", "log_path": "...", ...}`

#### `POST /input/trace/windows/start`
Start Windows-side input tracing.
- **Body (optional):**
  ```json
  {
    "motion_sample_ms": 10,
    "debug_keys": ["vk41", "LButton"],
    "debug_keys_csv": "vk41,LButton",
    "debug_sample_ms": 200,
    "backend": "auto"
  }
  ```
- **Notes:** `backend` may be `auto`, `ahk`, or `hook`. `hook` uses the low-level Windows hook observer; `ahk` uses AutoHotkey.
- **Response:** `{"status":"started","pid":123,"log_path":"...","backend":"hook"}`

#### `POST /input/trace/windows/stop`
Stop Windows-side input tracing.
- **Response:** `{"status":"stopped","session_dir":"..."}`

#### `GET /input/trace/network/status`
Get network input trace status (VNC proxy).
- **Response:** `{"running": true, "pid": 123, "state": "enabled", "log_path": "...", ...}`

#### `POST /input/trace/network/start`
Enable network input trace logging (proxy must be running).
- **Response:** `{"status":"enabled","session_dir":"..."}`

#### `POST /input/trace/network/stop`
Disable network input trace logging (proxy must be running).
- **Response:** `{"status":"disabled","session_dir":"..."}`

#### `GET /input/events`
Return recent input trace events.
- **Query params:** `limit` (default 200), `since_epoch_ms` (optional), `source` (`client`, `x11_core`, `windows`, `network`, or default X11 trace file)
- **Response:** `{"events":[...], "log_path":"..."}`
Each event includes `origin` (`user`/`agent`/`unknown`) and `tool` when known.

#### `POST /apps/run`
Run a Windows application.
- **Body:**
  ```json
  {
    "path": "C:/Program Files/App/App.exe",
    "args": "-debug",
    "detach": true
  }
  ```
- **Response (Finished):**
  ```json
  {
    "status": "finished",
    "stdout": "...",
    "stderr": "..."
  }
  ```
- **Response (Failed):**
  ```json
  {
    "status": "failed",
    "exit_code": 1,
    "stdout": "...",
    "stderr": "..."
  }
  ```
- **Response (Detached):** `{"status":"detached","pid":...}`

### Automation

#### `POST /run/ahk`
Run an AutoHotkey script.
- **Body:**
  ```json
  {
    "script": "MsgBox, Hello from API"
  }
  ```
- **Response:** `{"status": "ok", "stdout": "..."}`

#### `POST /run/autoit`
Run an AutoIt v3 script.
- **Body:**
  ```json
  {
    "script": "MsgBox(0, 'Title', 'Hello from API')"
  }
  ```
- **Response:** `{"status": "ok", "stdout": "..."}`

#### `POST /run/python`
Run a Python script using the embedded Windows Python environment (`winpy`).
- **Body:** `{"script": "import sys; print(sys.version)"}`
- **Response:** `{"status": "ok", "stdout": "..."}`

#### `POST /inspect/window`
Inspect a Windows window and its controls through the read-only WinInspect
backend. This endpoint still checks the WineBot Input Broker before inspection.
- **Body (inspect by title or handle):**
  ```json
  {
    "title": "Untitled - Notepad",
    "text": "",
    "handle": "",
    "include_controls": true,
    "max_controls": 200
  }
  ```
- **Body (list windows):**
  ```json
  {
    "list_only": true,
    "include_empty": false
  }
  ```
- **Response:** `{"status": "ok", "backend": "wininspect", "handle": "0x100", "details": {...}}`.

## Usage

To enable the API server, set `ENABLE_API=1` when starting the container. For security, also set `API_TOKEN`.

```bash
ENABLE_API=1 API_TOKEN=mysecret docker compose up
```

You can then interact with it via `curl` or any HTTP client inside the container or mapped host port.

```bash
curl -H "X-API-Key: mysecret" http://localhost:8000/health
```

### Auth-Protected Host Testing
If you expose port 8000 (see `compose/docker-compose.yml`) and set `API_TOKEN`, you can test from the host:

```bash
API_TOKEN=mysecret docker compose -f compose/docker-compose.yml --profile headless up -d
API_TOKEN=mysecret ./scripts/winebotctl health
API_TOKEN=mysecret ./scripts/winebotctl health system
```
