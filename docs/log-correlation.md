# Log Correlation — Video + API + Trace + CV

## Current Correlation Layers

WineBot generates four independent data streams during a session.
They share a common session ID and timestamp but are not linked at query time.

| Layer | Source | Container | Storage | Query Method |
|:---|:---|:---|:---|:---|
| **Video** | WineBot Recorder | `video_001.mkv` | Session dir | VLC/MPV player |
| **Annotations** | `python3 -m automation.recorder annotate` | `events_001.jsonl` → `events_001.vtt` | Session dir | Subtitles in video |
| **Input Trace** | `/input/events` API endpoint | `logs/input_events*.jsonl` | Session logs | `GET /input/events?source=&limit=200` |
| **CV Watcher** | `cv-watcher.py` | `watcher.jsonl` | /tmp/winebot_watcher | `cv-analyze.py` |

## The Correlation Gap

**No single query answers: "What was happening at 45 seconds into the video?"**

To answer that today, you need to:
1. Convert video timestamp (45s) to wall clock (video_start + 45s)
2. Find the nearest recording annotation event by `t_rel_ms ≈ 45000`
3. Query input traces for that time window
4. (If CV was running) find the nearest watcher frame

## Proposed: Unified Timeline Index

A single `timeline.jsonl` that merges all four layers by timestamp:

```jsonl
{"t_rel_ms": 45145, "source": "recording", "event": "chapter", "text": "Part 2: AHK Pipe Dialog"}
{"t_rel_ms": 46200, "source": "api", "event": "agent_key", "keys": "Hello", "backend": "ahk", "trace_id": "abc123"}
{"t_rel_ms": 46500, "source": "api", "event": "agent_key", "phase": "complete", "status": "sent"}
{"t_rel_ms": 47100, "source": "cv", "event": "window_appeared", "window": "WineBot Save Dialog"}
{"t_rel_ms": 47300, "source": "cv", "event": "element_found", "label": "Save", "bbox": [100, 80, 100, 30]}
{"t_rel_ms": 47500, "source": "input_trace", "event": "key_down", "vk": "vk41", "trace_id": "abc123"}
{"t_rel_ms": 48100, "source": "recording", "event": "annotation", "text": "FILE SAVED"}
```

This enables queries like:
- "Show me every API call and its trace evidence between 45s-50s"
- "What was on screen when the error appeared at 87s?"
- "Did the Save button appear within 2s of the Ctrl+S API call?"

## Implementation

### Phase 1: Timeline Merge Script

`scripts/diagnostics/merge-timeline.py`:

```bash
python3 scripts/diagnostics/merge-timeline.py --session-dir /sessions/session-abc123
# Output: <session-dir>/analysis/timeline.jsonl
```

Reads all four sources and merges into a single timestamp-sorted JSONL file.

### Phase 2: Timeline Viewer

Add a `GET /sessions/{id}/timeline` API endpoint that returns the merged timeline
for a given time range, filterable by source and event type.

### Phase 3: Video-Annotation Sync

During recording, input trace events and CV watcher frames are time-stamped.
The merge script aligns them to the video via the recording's `start_time_epoch`.

## Current File Inventory Per Session

```
session-2026-06-21-abc123/
├── video_001.mkv                     # Recording video
├── video_001_part001.mkv             # Segment 1
├── video_001_part002.mkv             # Segment 2
├── events_001.jsonl                  # Annotation events (kind=annotation|chapter|recorder_start)
├── events_001.vtt                    # Subtitle track (WebVTT)
├── events_001.ass                    # Subtitle track (ASS)
├── session.json                      # Session manifest (start_time_epoch, resolution, etc.)
├── recording_artifacts_manifest.json # Recording artifact index
├── segment_001.json                  # Segment manifest
├── logs/
│   ├── api.log                       # Uvicorn API log (stdout)
│   ├── explorer.log                  # Desktop supervisor log
│   ├── input_events.jsonl            # XI2 input trace events (x11 layer)
│   ├── input_events_client.jsonl     # noVNC client trace (client layer)
│   ├── input_events_network.jsonl    # VNC proxy trace (network layer)
│   ├── input_events_windows.jsonl    # AHK hook trace (windows layer)
│   ├── input_events_x11_core.jsonl   # xinput test events (x11 core layer)
│   ├── input_trace.log               # Input trace stderr
│   └── diagnostics/
│       └── input_trace_bisect.log    # Diagnostic bisect output
└── analysis/                          # (post-recording, not yet committed)
    ├── timeline.jsonl                # Merged timeline
    ├── elements.jsonl                # CV element detection per frame
    ├── enriched_events.jsonl         # Events + CV position data
    ├── summary.json                  # Analysis summary
    └── frames/                       # Extracted frames from video
```

## Operation diagnostics

Assign an opaque work ID at the dispatcher. Pass it as `WINEBOT_WORK_ID` to the host launcher and `winebotctl`, or send it as the `X-WineBot-Work-ID` API header. Use 1–96 ASCII letters, digits, dots, underscores or hyphens, beginning with a letter or digit. Keep credentials and user content out of correlation IDs. The API generates an ID when one is absent or invalid. `winebotctl` rejects an invalid explicit ID before contacting the API.

Tracked API calls return `X-Request-ID`, `X-WineBot-Work-ID`, and `X-WineBot-Operation-ID`. Use `GET /operations?work_id=<work-id>` to find the operations, `GET /operations/<operation-id>` for the current phase and heartbeat, and `GET /operations/<operation-id>/events?after=0` for the event history. Advance `after` to the last sequence received. `dropped_events` counts events evicted from the bounded history. A heartbeat reports that the operation is still being observed at its current phase. Progress and terminal outcomes come from the execution or reconciliation steps.

Record the work ID, intended operation kind and runtime before submitting a mutation. For a correlated API request, `winebotctl` makes one HTTP attempt and uses no cached response. If the reply is lost, query the same runtime with `scripts/winebotctl api GET '/operations?work_id=<work-id>'` before deciding how to proceed. Use a uniquely matching operation and its event history to reconcile the outcome. Missing, ambiguous or incomplete evidence leaves the outcome unknown. A work ID alone does not deduplicate requests. Keep subsequent calls read-only while the original outcome is unresolved.

Launcher JSON events go to stderr. On verified Docker start or stop, `runtime_id` identifies the same container as the API operation records. Several launcher calls and API startups can share this container ID. Use the API request and operation IDs for individual attempts. The API also adds correlation IDs to session lifecycle and command telemetry records. The API event journal lives under `/artifacts/operations` by default, with one atomic snapshot per operation. Snapshots contain phase, timing, outcome and correlation fields. A restart marks unfinished work as interrupted, and session handover recovery can append its result to the original operation. Request bodies, raw command output, and exception detail stay out of these snapshots.

An active or paused recorder emits its own capture heartbeats, including for automatic startup recording. `GET /logs/tail?source=recorder_events` reads the session’s recorder event log. The recorder includes the segment and timeline IDs, and carries the work and operation IDs when an API request starts capture.

For a managed recorder, stop and resume operation events include the bound `capture_id` from dispatch onward. Join it to the same field in the recorder event log. Stop reconciles against that capture’s finalization receipt even after another recorder starts in the session. Resume requires the original capture to reach recording. An older PID-only recorder can receive a stop, but its operation cannot confirm finalization without a matching receipt.

| Setting | Default | Effect |
| --- | --- | --- |
| `WINEBOT_LOG_LEVEL` | `WARNING` in the disposable profile | Threshold for runtime API, Uvicorn and recorder logs. |
| `WINEBOT_OPERATION_EVENT_LEVEL` | `standard` | `summary` keeps admission, dispatch, reconciliation and outcomes. `standard` includes phase and heartbeat events. `debug` also mirrors API events to the daemon log at `INFO` and includes launcher reservation detail. |
| `WINEBOT_OPERATION_HEARTBEAT_SECONDS` | `5` | Periodic heartbeat interval from 1 to 3600 seconds. `0` disables periodic ticks while phase changes, completion and reconciliation continue. |
| `WINEBOT_MAX_OPERATION_RECORDS` | `500` | Retention target for operation records. Active operations stay available while running. |
| `WINEBOT_OPERATION_RECORD_TTL_SECONDS` | `86400` | Age limit for terminal records when journal retention is checked at startup or admission of new work. |

Set these options before starting the service. The standard headless and interactive, layered, and disposable Compose profiles accept the log level, operation event level, and heartbeat interval from the shell or the Compose environment file. With no log level specified, standard and layered profiles use the runtime build intent's default. In `summary` mode, the API keeps refreshing live heartbeat timestamps while periodic heartbeat events are omitted from the history.

## Correlation IDs

| ID | Scope | Present In |
|:---|:---|:---|
| `session_id` | Global | All logs, events, traces |
| `trace_id` | Per API input call | API events, input trace, Windows trace |
| `recording_timeline_id` | Per recording session | Recording manifest, events |
| `operation_id` | Per recording action | recording/stop response |
