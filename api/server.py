import asyncio
import hmac
import os
import platform
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles

try:
    import uvloop

    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
except ImportError:
    pass

from api.core import runtime_modes
from api.core.broker import broker
from api.core.config_guard import validate_current_environment
from api.core.discovery import discovery_manager
from api.core.handover_recovery import active_handover_operation_id, reconcile_active_handover
from api.core.models import ControlPolicyMode
from api.core.monitor import inactivity_monitor_task
from api.core.operations import (
    TRACKED_ROUTES,
    OperationRequest,
    admit_request,
    complete_operation,
    correlation_id,
    create_operation,
    fail_operation,
    finish_request,
    operation_heartbeat_task,
    operation_step,
    reconcile_operation,
    request_operation,
    restore_operations,
)
from api.core.session_context import reset_current_session_dir, set_current_session_dir
from api.core.versioning import (
    API_VERSION,
    ARTIFACT_SCHEMA_VERSION,
    EVENT_SCHEMA_VERSION,
)
from api.routers import automation, control, cre, health, input, lifecycle, observation, recording
from api.utils.config import config
from api.utils.files import (
    append_lifecycle_event,
    cleanup_old_sessions,
    ensure_user_profile,
    link_wine_user_dir,
    read_session_control_mode,
    read_session_dir,
    session_transaction_fence,
    write_instance_state,
)
from api.utils.logging import logger
from api.utils.process import reap_finished_tracked_processes
from api.utils.session_transaction import await_transaction_worker

NOVNC_CORE_DIR = "/usr/share/novnc/core"
NOVNC_VENDOR_DIR = "/usr/share/novnc/vendor"
_follow_stream_semaphore = asyncio.Semaphore(
    max(1, int(config.WINEBOT_MAX_LOG_FOLLOW_STREAMS))
)


def _load_version():
    try:
        with open("/VERSION") as f:
            return f.read().strip()
    except Exception:
        return "v0.9.0-dev"


VERSION = _load_version()


async def resource_monitor_task():
    """Background task to reap zombies and monitor disk usage."""
    cleanup_counter = 0
    logger.info("Resource monitor task started.")
    monitor_interval = max(1, int(config.WINEBOT_RESOURCE_MONITOR_INTERVAL_SECONDS))
    cleanup_interval = max(1, int(config.WINEBOT_SESSION_CLEANUP_INTERVAL_SECONDS))
    while True:
        # Reap completed detached children under lock.
        reap_finished_tracked_processes()

        # Periodic session cleanup (every 60 seconds)
        cleanup_counter += monitor_interval
        if cleanup_counter >= cleanup_interval:
            cleanup_counter = 0
            try:
                cleanup_old_sessions(
                    max_sessions=config.WINEBOT_MAX_SESSIONS,
                    ttl_days=config.WINEBOT_SESSION_TTL_DAYS,
                )
            except Exception as e:
                logger.error(f"Session cleanup failed: {e}")

        await asyncio.sleep(monitor_interval)


async def _prepare_runtime():
    validation_errors = validate_current_environment() + runtime_modes.validation_errors()
    if validation_errors:
        joined = "; ".join(validation_errors)
        raise RuntimeError(f"Configuration admission rejected: {joined}")

    await operation_step("initialize_runtime", 20, event="dispatched")
    write_instance_state("running", reason="api_lifespan_start")
    session_dir = read_session_dir()
    append_lifecycle_event(
        session_dir, "api_started", "API server started", source="api"
    )

    # Ensure wine user link is active
    if session_dir and os.path.isdir(session_dir):
        user_dir = os.path.join(session_dir, "user")
        os.makedirs(user_dir, exist_ok=True)
        ensure_user_profile(user_dir)
        link_wine_user_dir(user_dir)
        interactive = os.getenv("MODE", "headless") == "interactive"
        session_control_mode = ControlPolicyMode(read_session_control_mode(session_dir))
        validation_errors = validate_current_environment(session_control_mode.value)
        if validation_errors:
            joined = "; ".join(validation_errors)
            raise RuntimeError(f"Configuration admission rejected: {joined}")
        await broker.update_session(
            os.path.basename(session_dir),
            interactive,
            session_control_mode=session_control_mode,
        )
        # Reconcile a pending handover before readiness or new input grants.
        profile_link = os.path.join(
            os.getenv("WINEPREFIX", "/wineprefix"), "drive_c", "users", "winebot"
        )
        await operation_step("reconcile_handover", 60, event="reconciliation_started")
        interrupted_id = active_handover_operation_id(session_dir)
        await reconcile_operation(interrupted_id, "reconciliation_started")
        try:
            await await_transaction_worker(reconcile_active_handover, session_dir, profile_link)
        except Exception:
            await reconcile_operation(interrupted_id, "reconciliation_failed")
            raise
        await reconcile_operation(interrupted_id, "reconciled")

    # Start Discovery
    try:
        session_id = os.path.basename(session_dir) if session_dir else "none"
        discovery_manager.start(session_id)
    except Exception as e:
        logger.warning(f"Discovery initialization failed: {e}")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await restore_operations()
    startup_request_id = str(uuid.uuid4())
    startup = OperationRequest(
        "instance_start", startup_request_id,
        correlation_id(os.getenv("WINEBOT_STARTUP_WORK_ID")) or startup_request_id,
    )
    startup_token = request_operation.set(startup)
    operation_monitor = asyncio.create_task(operation_heartbeat_task())
    try:
        await admit_request(read_session_dir())
        startup_id = await create_operation(startup.kind)
        with session_transaction_fence() as acquired:
            if not acquired:
                raise RuntimeError("Session transaction busy during startup")
            await _prepare_runtime()
        await operation_step("runtime_ready", 95, event="reconciled")
        await complete_operation(startup_id)
    except BaseException:
        if startup.operation_id:
            await fail_operation(startup.operation_id, error="Runtime startup failed")
        operation_monitor.cancel()
        await asyncio.gather(operation_monitor, return_exceptions=True)
        raise
    finally:
        request_operation.reset(startup_token)

    # Start background monitor
    monitor = asyncio.create_task(resource_monitor_task())
    inactivity_monitor = asyncio.create_task(inactivity_monitor_task())

    try:
        yield
    finally:
        write_instance_state("stopping", reason="api_lifespan_stop")
        monitor.cancel()
        inactivity_monitor.cancel()
        operation_monitor.cancel()
        await asyncio.gather(monitor, inactivity_monitor, operation_monitor, return_exceptions=True)
        discovery_manager.stop()
        session_dir = read_session_dir()
        append_lifecycle_event(
            session_dir, "api_stopped", "API server stopping", source="api"
        )


app = FastAPI(
    title="WineBot API",
    description="Internal API for controlling WineBot",
    lifespan=lifespan,
    # Preserve the existing local evidence boundary after the framework upgrade.
    # Ambient OpenTelemetry providers must not receive URLs, credentials, bodies
    # or exception details from WineBot without a separately admitted exporter.
    telemetry={
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
        "auto_configure": False,
    },
)


@app.middleware("http")
async def add_security_and_version_headers(request: Request, call_next):
    request_id = str(uuid.uuid4())
    active_session_dir = read_session_dir()
    session_token = set_current_session_dir(active_session_dir)
    if active_session_dir and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            broker_state = broker.get_state()
            broker_session_id = (
                broker_state.session_id if hasattr(broker_state, "session_id") else None
            )
            active_session_id = os.path.basename(active_session_dir)
            if broker_session_id != active_session_id:
                interactive = os.getenv("MODE", "headless") == "interactive"
                try:
                    session_control_mode = ControlPolicyMode(
                        read_session_control_mode(active_session_dir)
                    )
                except Exception:
                    session_control_mode = ControlPolicyMode.HYBRID
                await broker.update_session(
                    active_session_id,
                    interactive,
                    session_control_mode=session_control_mode,
                )
        except Exception:
            # Keep request path resilient; control state will self-heal on next request.
            pass
    # Phase 1: Version Negotiation
    min_version = request.headers.get("X-WineBot-Min-Version")
    if min_version:
        try:
            if float(min_version) > float(API_VERSION):
                from fastapi.responses import JSONResponse
                reset_current_session_dir(session_token)
                return JSONResponse(
                    status_code=426,
                    headers={"X-Request-ID": request_id},
                    content={
                        "detail": "Upgrade Required",
                        "current_api_version": API_VERSION,
                        "required_min_version": min_version
                    }
                )
        except ValueError:
            pass

    kind = TRACKED_ROUTES.get(request.url.path) if request.method == "POST" else None
    # Accept an external work correlation key without using it for authorization.
    work_id = correlation_id(request.headers.get("X-WineBot-Work-ID")) or request_id
    operation = OperationRequest(kind, request_id, work_id) if kind else None
    operation_token = request_operation.set(operation)
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
    finally:
        try:
            await finish_request(operation, status_code)
        finally:
            request_operation.reset(operation_token)
            reset_current_session_dir(session_token)
    # Version Headers
    response.headers["X-WineBot-API-Version"] = API_VERSION
    response.headers["X-WineBot-Build-Version"] = VERSION
    response.headers["X-WineBot-Artifact-Schema-Version"] = ARTIFACT_SCHEMA_VERSION
    response.headers["X-WineBot-Event-Schema-Version"] = EVENT_SCHEMA_VERSION

    # Request ID — UUID for every response (required by conformance contracts)
    response.headers["X-Request-ID"] = request_id
    if operation and operation.operation_id:
        response.headers["X-WineBot-Operation-ID"] = operation.operation_id
        response.headers["X-WineBot-Work-ID"] = operation.work_id

    # Security Hardening Headers
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

    # Content Security Policy (Optimized for noVNC requirement of WebSockets)
    # Allow self, but also allow data: for icons/images and blob: for noVNC worker
    csp = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self' ws: wss:; "
        "worker-src 'self' blob:; "
        "frame-ancestors 'none';"
    )
    response.headers["Content-Security-Policy"] = csp

    return response


if os.path.isdir(NOVNC_CORE_DIR):
    app.mount("/ui/core", StaticFiles(directory=NOVNC_CORE_DIR), name="novnc-core")
if os.path.isdir(NOVNC_VENDOR_DIR):
    app.mount(
        "/ui/vendor", StaticFiles(directory=NOVNC_VENDOR_DIR), name="novnc-vendor"
    )

# Security
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


async def verify_token_logic(request: Request, api_key: str = Security(api_key_header)):
    path = request.url.path
    if path == "/" or path.startswith("/ui"):
        return api_key

    expected_token = (os.getenv("API_TOKEN") or config.API_TOKEN or "").strip()
    readonly_token = (os.getenv("API_READONLY_TOKEN") or "").strip()
    provided_token = (api_key or "").strip()
    if expected_token or readonly_token:
        # A read-only credential never becomes a writer when API_TOKEN is absent.
        # If the same credential is mistakenly configured for both roles, the
        # less privileged role wins rather than silently widening its authority.
        if readonly_token and hmac.compare_digest(provided_token.encode("utf-8"), readonly_token.encode("utf-8")):
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                raise HTTPException(status_code=403, detail="Read-only API token cannot mutate")
        elif not expected_token or not provided_token or not hmac.compare_digest(provided_token.encode("utf-8"), expected_token.encode("utf-8")):
            raise HTTPException(status_code=401, detail="Invalid or missing API Token")
    if request_operation.get() is not None:
        await admit_request(read_session_dir())
    if runtime_modes.requires_instrumentation(path, request.method) and not runtime_modes.instrumented():
        raise HTTPException(status_code=409, detail="Instrumentation requires WINEBOT_RUNTIME_MODE=instrumented")
    return api_key


app.router.dependencies.append(Depends(verify_token_logic))

# Include Routers
app.include_router(health.router)
app.include_router(cre.router)
app.include_router(lifecycle.router)
app.include_router(input.router)
app.include_router(recording.router)
app.include_router(control.router)
app.include_router(control.instance_router)
app.include_router(automation.router)
app.include_router(observation.router)


@app.get("/version")
def get_version():
    return {
        "version": VERSION,
        "api_version": API_VERSION,
        "artifact_schema_version": ARTIFACT_SCHEMA_VERSION,
        "event_schema_version": EVENT_SCHEMA_VERSION,
        "os": "Linux",
        "hostname": platform.node(),
        "winbot_version": VERSION,
    }


@app.get("/handshake")
def handshake():
    """Initial handshake for agents to negotiate versions and capabilities."""
    return {
        "status": "ready",
        "build_version": VERSION,
        "api_version": API_VERSION,
        "schema_versions": {
            "artifact": ARTIFACT_SCHEMA_VERSION,
            "event": EVENT_SCHEMA_VERSION,
        },
        "capabilities": [
            "inactivity_monitor",
            "atomic_shutdown",
            "efficient_tail_read"
        ]
    }


@app.get("/")
@app.get("/ui/")
@app.get("/ui")
def dashboard():
    UI_DIR = os.path.join(os.path.dirname(__file__), "ui")
    UI_INDEX = os.path.join(UI_DIR, "index.html")
    if not os.path.exists(UI_INDEX):
        raise HTTPException(status_code=404, detail="Dashboard not available")

    headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    }
    return FileResponse(UI_INDEX, media_type="text/html", headers=headers)


@app.get("/logs/tail")
async def tail_logs(
    source: str = "api",
    lines: int = 50,
    follow: bool = False,
    session_id: str | None = None
):
    """Tail specific log sources (api, recorder, ahk, x11)."""
    from api.utils.files import read_session_dir, resolve_session_dir
    if lines < 1:
        raise HTTPException(status_code=400, detail="lines must be >= 1")
    if lines > config.WINEBOT_MAX_LOG_TAIL_LINES:
        raise HTTPException(
            status_code=400,
            detail=f"lines must be <= {config.WINEBOT_MAX_LOG_TAIL_LINES}",
        )

    # Logic to map source to file path
    target_dir = resolve_session_dir(session_id, None, None) if session_id else read_session_dir()
    if not target_dir:
        raise HTTPException(status_code=404, detail="Session not found")

    log_map = {
        "api": os.path.join(target_dir, "logs", "api.log"),
        "recorder": os.path.join(target_dir, "logs", "recorder.log"),
        "recorder_events": os.path.join(target_dir, "logs", "recorder-events.jsonl"),
        "ahk": os.path.join(target_dir, "logs", "ahk_trace.log"),
        "x11": os.path.join(target_dir, "logs", "input_trace.log"),
        "lifecycle": os.path.join(target_dir, "logs", "lifecycle.jsonl")
    }

    path = log_map.get(source)
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Log source '{source}' not found")

    if not follow:
        from api.utils.files import read_committed_lifecycle_lines, read_file_tail_lines

        reader = read_committed_lifecycle_lines if source == "lifecycle" else read_file_tail_lines
        content = reader(path, lines)
        return {"source": source, "lines": content}

    try:
        await asyncio.wait_for(
            _follow_stream_semaphore.acquire(),
            timeout=max(0.001, float(config.WINEBOT_LOG_FOLLOW_ACQUIRE_TIMEOUT_SECONDS)),
        )
    except TimeoutError:
        raise HTTPException(
            status_code=429,
            detail=(
                "Too many active log follow streams. "
                f"Try again later (max={config.WINEBOT_MAX_LOG_FOLLOW_STREAMS})."
            ),
        )

    async def log_generator():
        from api.utils.files import follow_file, follow_lifecycle_file

        idle_timeout = max(1, int(config.WINEBOT_LOG_FOLLOW_IDLE_TIMEOUT_SECONDS))
        stream = follow_lifecycle_file(path) if source == "lifecycle" else follow_file(path)
        try:
            while True:
                try:
                    line = await asyncio.wait_for(stream.__anext__(), timeout=idle_timeout)
                except TimeoutError:
                    break
                except StopAsyncIteration:
                    break
                yield f"{line}\n"
        finally:
            await stream.aclose()
            _follow_stream_semaphore.release()

    return StreamingResponse(log_generator(), media_type="text/plain")
