"""Local web API and event stream for the coding-agent workbench."""

import asyncio
import argparse
import codecs
import importlib.util
from contextlib import asynccontextmanager
from collections import deque
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .agent import (
    aggregate_usage,
    build_initial_messages,
    count_tool_calls,
    redact_provider_secret,
    run_agent,
    save_trajectory,
)
from .providers import PROVIDERS, ProviderConfig, create_client
from .host_tools import find_host_executable
from .sandbox import DockerSandbox
from .storage import ensure_private_directory
from .workspace_lock import WorkspaceBusyError, WorkspaceLease, WorkspaceLockError


WEB_DIR = Path(__file__).parent / "web"
RUNS_DIR = Path.home() / ".mycodex" / "runs"
MAX_ACTIVE_RUNS = 4
MAX_RETAINED_RUN_STATES = 25
MAX_EVENTS_PER_RUN = 500
MAX_EVENT_BYTES = 524_288
MAX_EVENT_LOG_BYTES = 2_097_152
MAX_IMAGE_PULL_OUTPUT_BYTES = 262_144
IMAGE_PULL_TIMEOUT_SECONDS = 300
IMAGE_PULL_LOCK = threading.Lock()
DOCKER_POPEN = subprocess.Popen
DOCKER_RUN = subprocess.run
APPROVAL_TIMEOUT_SECONDS = 600.0
logger = logging.getLogger(__name__)
CSP_POLICY = (
    "default-src 'none'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; "
    "form-action 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'"
)


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    try:
        yield
    finally:
        remaining = await asyncio.to_thread(cancel_active_runs)
        if remaining:
            logger.error(
                "Agent workers exceeded the shutdown deadline; run IDs: %s",
                ", ".join(remaining),
            )


app = FastAPI(title="MyCodex", docs_url=None, redoc_url=None, lifespan=app_lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.middleware("http")
async def restrict_to_local_browser(request: Request, call_next):
    host_header = request.headers.get("host", "")
    try:
        request_host = urlsplit(f"//{host_header}")
        host = (request_host.hostname or "").lower()
        request_port = request_host.port
    except ValueError:
        return JSONResponse(status_code=403, content={"detail": "Local connections only."})
    if (
        host not in {"127.0.0.1", "localhost", "::1"}
        or request_host.username is not None
        or request_host.password is not None
        or request_host.path
        or request_host.query
        or request_host.fragment
    ):
        return JSONResponse(status_code=403, content={"detail": "Local connections only."})

    origin = request.headers.get("origin")
    if origin:
        try:
            origin_url = urlsplit(origin)
            origin_host = (origin_url.hostname or "").lower()
            origin_port = origin_url.port
        except ValueError:
            return JSONResponse(status_code=403, content={"detail": "Cross-origin requests are not allowed."})
        request_scheme = request.url.scheme.lower()
        origin_scheme = origin_url.scheme.lower()
        default_ports = {"http": 80, "https": 443}
        effective_request_port = request_port or default_ports.get(request_scheme)
        effective_origin_port = origin_port or default_ports.get(origin_scheme)
        if (
            origin_host != host
            or origin_scheme != request_scheme
            or effective_origin_port != effective_request_port
            or origin_url.username is not None
            or origin_url.password is not None
            or origin_url.path not in {"", "/"}
            or origin_url.query
            or origin_url.fragment
        ):
            return JSONResponse(status_code=403, content={"detail": "Cross-origin requests are not allowed."})
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = CSP_POLICY
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


class RunRequest(BaseModel):
    task: str = Field(min_length=1, max_length=20_000)
    workspace: str = Field(min_length=1, max_length=4096)
    provider: str = "deepseek"
    model: str = ""
    base_url: str | None = None
    api_key_env: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
    )
    sandbox_image: str = Field(default="python:3.12-slim", pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
    sandbox_network: bool = False
    max_calls: int = Field(default=20, strict=True, ge=1, le=100)
    command_timeout_seconds: int = Field(default=120, strict=True, ge=1, le=3600)

    @field_validator("task")
    @classmethod
    def task_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("task must not be blank")
        return value

    @field_validator("workspace")
    @classmethod
    def workspace_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("workspace must not be blank")
        return value


class ApprovalRequest(BaseModel):
    approved: bool


class ImageRequest(BaseModel):
    image: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")


@dataclass
class Approval:
    event: threading.Event = field(default_factory=threading.Event)
    approved: bool = False
    operation: str = ""
    workspace: str = ""


@dataclass
class RunState:
    id: str
    parent_run_id: str | None = None
    workspace_key: str | None = None
    event_log: deque[tuple[int, dict[str, Any]]] = field(
        default_factory=lambda: deque(maxlen=MAX_EVENTS_PER_RUN)
    )
    event_sizes: deque[int] = field(default_factory=deque)
    event_bytes: int = 0
    next_event_id: int = 1
    event_condition: threading.Condition = field(default_factory=threading.Condition)
    approvals: dict[str, Approval] = field(default_factory=dict)
    status: str = "running"
    done: bool = False
    result: dict[str, Any] | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    sandbox: DockerSandbox | None = None
    workspace_lease: WorkspaceLease | None = None
    worker_thread: threading.Thread | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


class RunCapacityError(RuntimeError):
    pass


runs: dict[str, RunState] = {}
runs_lock = threading.Lock()
resume_lock = threading.Lock()
trajectory_io_lock = threading.RLock()


def cancel_run_state(state: RunState) -> None:
    state.cancel_event.set()
    with state.lock:
        for approval in state.approvals.values():
            approval.approved = False
            approval.event.set()


def cancel_active_runs(join_timeout: float = 15.0) -> list[str]:
    with runs_lock:
        active_states = [
            state for state in runs.values()
            if not state.done and state.worker_thread is not None and state.worker_thread.is_alive()
        ]
    for state in active_states:
        cancel_run_state(state)

    monotonic_deadline = time.monotonic() + join_timeout
    remaining = []
    for state in active_states:
        worker = state.worker_thread
        if worker is None or not worker.is_alive():
            continue
        time_left = max(0.0, monotonic_deadline - time.monotonic())
        worker.join(timeout=time_left)
        if worker.is_alive():
            remaining.append(state.id)
    return remaining


def _wait_for_approval_decision(
    state: RunState,
    approval: Approval,
    timeout: float | None = None,
) -> bool:
    if timeout is None:
        timeout = APPROVAL_TIMEOUT_SECONDS
    deadline = time.monotonic() + timeout
    while True:
        if state.cancel_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return approval.event.is_set()
        if approval.event.wait(timeout=min(0.1, remaining)):
            return True


def _event_size(event: dict[str, Any]) -> int:
    return len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def append_run_event(state: RunState, event: dict[str, Any]) -> int:
    if _event_size(event) > MAX_EVENT_BYTES:
        if event.get("type") == "approval.requested":
            compact_event = {
                "type": "approval.requested",
                "tool_call_id": str(event.get("tool_call_id", ""))[:256],
                "workspace": str(event.get("workspace", ""))[:4096],
                "operation_ref": True,
            }
        else:
            compact_event = {
                "type": "event.truncated",
                "original_type": str(event.get("type", "unknown"))[:128],
                "message": "Event exceeded the in-memory stream limit; full details remain in the saved run.",
            }
            for field_name in ("tool_call_id", "name", "call", "exit_status"):
                value = event.get(field_name)
                if isinstance(value, str):
                    compact_event[field_name] = value[:256]
                elif isinstance(value, int):
                    compact_event[field_name] = value
        event = compact_event
    size = _event_size(event)

    with state.event_condition:
        while state.event_log and (
            len(state.event_log) >= MAX_EVENTS_PER_RUN
            or state.event_bytes + size > MAX_EVENT_LOG_BYTES
        ):
            _old_id, old_event = state.event_log.popleft()
            old_size = (
                state.event_sizes.popleft()
                if state.event_sizes
                else _event_size(old_event)
            )
            state.event_bytes = max(0, state.event_bytes - old_size)
        event_id = state.next_event_id
        state.next_event_id += 1
        state.event_log.append((event_id, event))
        state.event_sizes.append(size)
        state.event_bytes += size
        state.event_condition.notify_all()
        return event_id


def _prune_completed_run_states_locked() -> None:
    excess = len(runs) + 1 - MAX_RETAINED_RUN_STATES
    if excess <= 0:
        return
    for run_id, state in list(runs.items()):
        if state.done:
            runs.pop(run_id, None)
            excess -= 1
            if excess <= 0:
                break


def _compact_run_result(trajectory: dict[str, Any]) -> dict[str, Any]:
    fields = ("exit_status", "summary", "usage", "api_calls", "tool_calls", "error")
    compact = {key: trajectory[key] for key in fields if key in trajectory}
    for field_name, max_chars in (("summary", 16_000), ("error", 8_000)):
        value = compact.get(field_name)
        if isinstance(value, str) and len(value) > max_chars:
            compact[field_name] = value[:max_chars] + "…[truncated]"
    return compact


def _workspace_key(workspace: Path) -> str:
    """Return a canonical key so aliases of the same workspace share a lock."""
    from .workspace_lock import workspace_key

    return workspace_key(workspace)


def _raise_if_workspace_active_locked(workspace_key: str) -> None:
    for existing in runs.values():
        if not existing.done and existing.workspace_key == workspace_key:
            raise WorkspaceBusyError(
                "An Agent run is already active for this workspace. Cancel it or wait for it to finish."
            )


def _ensure_workspace_available(workspace_key: str) -> None:
    with runs_lock:
        _raise_if_workspace_active_locked(workspace_key)
    lease = WorkspaceLease(Path(workspace_key))
    lease.acquire()
    lease.release()


def write_run_trajectory(path: Path, trajectory: dict[str, Any]) -> None:
    with trajectory_io_lock:
        save_trajectory(path, trajectory)


def read_run_trajectory(path: Path) -> dict[str, Any]:
    with trajectory_io_lock:
        return json.loads(path.read_text(encoding="utf-8"))


def launch_run(
    request: RunRequest,
    workspace: Path,
    provider: ProviderConfig,
    model: str,
    client: Any,
    *,
    initial_messages: list[dict[str, Any]] | None = None,
    initial_api_calls: int = 0,
    parent_run_id: str | None = None,
) -> RunState:
    starting_messages = (
        initial_messages
        if initial_messages is not None
        else build_initial_messages(request.task, workspace)
    )
    sandbox = DockerSandbox(
        image=request.sandbox_image,
        network_enabled=request.sandbox_network,
    )
    workspace_key = _workspace_key(workspace)
    state = RunState(
        id=uuid.uuid4().hex,
        parent_run_id=parent_run_id,
        workspace_key=workspace_key,
        sandbox=sandbox,
    )
    ensure_private_directory(RUNS_DIR.parent)
    ensure_private_directory(RUNS_DIR)
    with runs_lock:
        active_runs = sum(not existing.done for existing in runs.values())
        if active_runs >= MAX_ACTIVE_RUNS:
            raise RunCapacityError(
                f"At most {MAX_ACTIVE_RUNS} Agent runs may be active at once."
            )
        _raise_if_workspace_active_locked(workspace_key)
        lease = WorkspaceLease(workspace)
        lease.acquire()
        state.workspace_lease = lease
        _prune_completed_run_states_locked()
        runs[state.id] = state

    config = request.model_dump(exclude={"task"})
    created_at = datetime.now(timezone.utc).isoformat()
    try:
        write_run_trajectory(RUNS_DIR / f"{state.id}.json", {
            "run_id": state.id,
            "parent_run_id": parent_run_id,
            "task": request.task,
            "workspace": str(workspace),
            "provider": provider.name,
            "model": model,
            "messages": starting_messages,
            "api_calls": initial_api_calls,
            "tool_calls": count_tool_calls(starting_messages),
            "usage": aggregate_usage(starting_messages),
            "exit_status": "running",
            "created_at": created_at,
            "config": config,
        })
    except Exception:
        with runs_lock:
            runs.pop(state.id, None)
        if state.workspace_lease is not None:
            state.workspace_lease.release()
        raise

    deferred_finish_events: list[dict[str, Any]] = []

    def publish(event: dict[str, Any]) -> None:
        append_run_event(state, event)

    def emit(event: dict[str, Any]) -> None:
        if event.get("type") == "run.finished":
            deferred_finish_events.append(event)
            return
        publish(event)

    def persist(trajectory: dict[str, Any]) -> None:
        write_run_trajectory(RUNS_DIR / f"{state.id}.json", {
            **trajectory,
            "run_id": state.id,
            "parent_run_id": parent_run_id,
            "created_at": created_at,
            "config": config,
        })

    def approve(tool_call_id: str, operation: str, project: Path) -> bool:
        approval = Approval(operation=operation, workspace=str(project))
        with state.lock:
            if state.cancel_event.is_set():
                return False
            state.approvals[tool_call_id] = approval
            state.status = "waiting_approval"
        emit({
            "type": "approval.requested",
            "tool_call_id": tool_call_id,
            "operation": operation,
            "workspace": str(project),
        })
        resolved = _wait_for_approval_decision(state, approval)
        with state.lock:
            # A decision can arrive just as the timed wait expires.
            resolved = resolved or approval.event.is_set()
            state.approvals.pop(tool_call_id, None)
            if not state.done:
                state.status = "running"
        if not resolved and not state.cancel_event.is_set():
            emit({"type": "approval.expired", "tool_call_id": tool_call_id})
            return False
        return approval.approved

    def review_plan(tool_call_id: str, plan: dict[str, Any], project: Path) -> bool:
        approval = Approval()
        with state.lock:
            if state.cancel_event.is_set():
                return False
            state.approvals[tool_call_id] = approval
            state.status = "waiting_approval"
        emit({
            "type": "plan.requested",
            "tool_call_id": tool_call_id,
            "summary": plan["summary"],
            "steps": plan["steps"],
            "workspace": str(project),
        })
        resolved = _wait_for_approval_decision(state, approval)
        with state.lock:
            resolved = resolved or approval.event.is_set()
            state.approvals.pop(tool_call_id, None)
            if not state.done:
                state.status = "running"
        if not resolved and not state.cancel_event.is_set():
            emit({"type": "approval.expired", "tool_call_id": tool_call_id})
            return False
        return approval.approved

    def worker() -> None:
        try:
            result = run_agent(
                task=request.task,
                workspace=workspace,
                model=model,
                provider=provider,
                max_calls=initial_api_calls + request.max_calls,
                timeout=request.command_timeout_seconds,
                approval_mode="ask",
                require_plan=True,
                sandbox=sandbox,
                client=client,
                approval_handler=approve,
                plan_review_handler=review_plan,
                event_handler=emit,
                initial_messages=starting_messages,
                initial_api_calls=initial_api_calls,
                cancel_event=state.cancel_event,
                checkpoint_handler=persist,
                workspace_lease=state.workspace_lease,
            )
            persist(result)
            with state.lock:
                state.result = _compact_run_result(result)
                state.status = result.get("exit_status") or "running"
            for event in deferred_finish_events:
                publish(event)
        except Exception as exc:
            error = redact_provider_secret(str(exc), provider)
            trajectory_path = RUNS_DIR / f"{state.id}.json"
            try:
                trajectory = read_run_trajectory(trajectory_path)
            except (OSError, json.JSONDecodeError):
                trajectory = {
                    "run_id": state.id,
                    "parent_run_id": parent_run_id,
                    "task": request.task,
                    "workspace": str(workspace),
                    "provider": provider.name,
                    "model": model,
                    "messages": starting_messages,
                    "api_calls": initial_api_calls,
                    "tool_calls": count_tool_calls(starting_messages),
                    "usage": aggregate_usage(starting_messages),
                    "created_at": created_at,
                    "config": config,
                }
            failure = {
                **trajectory,
                "exit_status": "internal_error",
                "summary": None,
                "error": error,
            }
            with state.lock:
                state.result = _compact_run_result(failure)
                state.status = "internal_error"
            try:
                persist(failure)
            except OSError:
                # Keep the terminal state available in memory even if disk persistence fails.
                pass
            publish({"type": "run.error", "message": error, "usage": failure.get("usage")})
        finally:
            publish({"type": "stream.closed"})
            with state.lock:
                if state.result and state.result.get("exit_status"):
                    state.status = state.result["exit_status"]
                state.done = True
            with state.event_condition:
                state.event_condition.notify_all()
            if state.workspace_lease is not None:
                state.workspace_lease.release()

    state.worker_thread = threading.Thread(
        target=worker,
        name=f"mycodex-{state.id}",
        daemon=True,
    )
    try:
        state.worker_thread.start()
    except Exception:
        with runs_lock:
            runs.pop(state.id, None)
        state.workspace_lease.release()
        raise
    return state


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/providers")
def providers() -> list[dict[str, Any]]:
    display_names = {
        "openai": "OpenAI",
        "deepseek": "DeepSeek",
        "openrouter": "OpenRouter",
        "siliconflow": "SiliconFlow",
        "ollama": "Ollama",
        "anthropic": "Anthropic",
        "gemini": "Gemini",
    }
    optional_sdk_modules = {
        "anthropic-messages": "anthropic",
        "gemini-interactions": "google.genai",
    }
    items = []
    for name, config in PROVIDERS.items():
        sdk_module = optional_sdk_modules.get(config.adapter, "openai")
        try:
            sdk_available = importlib.util.find_spec(sdk_module) is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            sdk_available = False
        credential_required = name != "ollama"
        items.append({
            "id": name,
            "name": display_names.get(name, name),
            "default_model": config.default_model,
            "api_key_env": config.api_key_env,
            "credential_required": credential_required,
            "credential_configured": (
                bool(os.environ.get(config.api_key_env)) if credential_required else None
            ),
            "sdk_module": sdk_module,
            "sdk_available": sdk_available,
        })
    return items


@app.get("/api/health")
def health(
    image: str = Query(
        default="python:3.12-slim",
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$",
    ),
) -> dict[str, Any]:
    docker_executable = find_host_executable("docker")
    if docker_executable is None:
        return {"docker_available": False, "docker_version": None}
    try:
        result = DOCKER_RUN(
            [docker_executable, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"docker_available": False, "docker_version": None}
    version = result.stdout.strip() if result.returncode == 0 else None
    image_available = False
    if version:
        try:
            image_check = DOCKER_RUN(
                [docker_executable, "image", "inspect", image],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            image_available = image_check.returncode == 0
        except subprocess.TimeoutExpired:
            image_available = False
    return {
        "docker_available": version is not None,
        "docker_version": version,
        "image": image,
        "image_available": image_available,
    }


def image_pull_events(image: str):
    docker_executable = find_host_executable("docker")
    if docker_executable is None:
        yield {
            "type": "image.pull.finished",
            "ok": False,
            "error": "Docker CLI was not found outside the current directory. Install Docker Desktop and add Docker to PATH.",
        }
        return
    if not IMAGE_PULL_LOCK.acquire(blocking=False):
        yield {
            "type": "image.pull.finished",
            "ok": False,
            "error": "Another sandbox image pull is already in progress.",
        }
        return

    output_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=32)
    stop_reader = threading.Event()
    process: subprocess.Popen[bytes] | None = None
    captured = bytearray()
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    truncated = False
    deadline = time.monotonic() + IMAGE_PULL_TIMEOUT_SECONDS
    reader: threading.Thread | None = None

    try:
        process = DOCKER_POPEN(
            [docker_executable, "pull", image],
            bufsize=0,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

        def read_output() -> None:
            try:
                assert process is not None and process.stdout is not None
                while not stop_reader.is_set():
                    chunk = process.stdout.read(8192)
                    if not chunk:
                        break
                    while not stop_reader.is_set():
                        try:
                            output_queue.put(chunk, timeout=0.1)
                            break
                        except queue.Full:
                            continue
            except OSError:
                pass
            finally:
                while not stop_reader.is_set():
                    try:
                        output_queue.put(None, timeout=0.1)
                        break
                    except queue.Full:
                        continue

        reader = threading.Thread(target=read_output, name="mycodex-image-pull-output", daemon=True)
        reader.start()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                process.kill()
                process.wait()
                yield {
                    "type": "image.pull.finished",
                    "ok": False,
                    "error": f"Image pull timed out after {IMAGE_PULL_TIMEOUT_SECONDS} seconds.",
                }
                return
            try:
                chunk = output_queue.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if chunk is None:
                returncode = process.wait(timeout=max(0.1, deadline - time.monotonic()))
                trailing_text = decoder.decode(b"", final=True)
                if trailing_text:
                    yield {"type": "image.pull.output", "chunk": trailing_text}
                yield {
                    "type": "image.pull.finished",
                    "ok": returncode == 0,
                    "image": image,
                    "returncode": returncode,
                    "truncated": truncated,
                    **({"error": "Docker could not pull the image."} if returncode else {}),
                }
                return

            available = MAX_IMAGE_PULL_OUTPUT_BYTES - len(captured)
            visible = chunk[:max(0, available)]
            captured.extend(visible)
            if len(visible) < len(chunk):
                truncated = True
            text = decoder.decode(visible, final=False)
            if text:
                yield {"type": "image.pull.output", "chunk": text}
    except OSError:
        yield {
            "type": "image.pull.finished",
            "ok": False,
            "error": "Docker is not installed or unavailable.",
        }
    except subprocess.TimeoutExpired:
        if process is not None:
            process.kill()
            process.wait()
        yield {
            "type": "image.pull.finished",
            "ok": False,
            "error": f"Image pull timed out after {IMAGE_PULL_TIMEOUT_SECONDS} seconds.",
        }
    finally:
        stop_reader.set()
        try:
            if process is not None and process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process is not None and process.stdout is not None:
                try:
                    process.stdout.close()
                except OSError:
                    pass
        finally:
            if reader is not None:
                reader.join(timeout=1)
            IMAGE_PULL_LOCK.release()


@app.post("/api/sandbox/images/pull")
def pull_sandbox_image(request: ImageRequest) -> StreamingResponse:
    def event_stream():
        for event in image_pull_events(request.image):
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/runs")
def list_runs() -> list[dict[str, Any]]:
    if not RUNS_DIR.exists():
        return []
    records = []
    def modified_time(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0

    for path in sorted(RUNS_DIR.glob("*.json"), key=modified_time, reverse=True):
        try:
            record = read_run_trajectory(path)
            run_id = record.get("run_id", path.stem)
            with runs_lock:
                state = runs.get(run_id)
            if state is not None:
                with state.lock:
                    exit_status = state.status if not state.done else (
                        state.result.get("exit_status") if state.result else state.status
                    )
            else:
                exit_status = record.get("exit_status")
                if exit_status in {None, "running", "waiting_approval"}:
                    exit_status = "interrupted"
            records.append({
                "run_id": run_id,
                "parent_run_id": record.get("parent_run_id"),
                "task": record.get("task", ""),
                "workspace": record.get("workspace", ""),
                "provider": record.get("provider", ""),
                "model": record.get("model", ""),
                "exit_status": exit_status or "interrupted",
                "created_at": record.get("created_at", ""),
            })
        except (OSError, json.JSONDecodeError):
            continue
    return records[:100]


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    if len(run_id) != 32 or any(char not in "0123456789abcdef" for char in run_id):
        raise HTTPException(status_code=404, detail="Saved run not found.")
    path = RUNS_DIR / f"{run_id}.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Saved run not found.")
    try:
        return read_run_trajectory(path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Saved run not found.") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="Saved run could not be read.") from exc


@app.delete("/api/runs/{run_id}")
def delete_run(run_id: str) -> dict[str, Any]:
    if len(run_id) != 32 or any(char not in "0123456789abcdef" for char in run_id):
        raise HTTPException(status_code=404, detail="Saved run not found.")

    with resume_lock:
        with runs_lock:
            with trajectory_io_lock:
                paths: dict[str, Path] = {}
                links: dict[str, set[str]] = {}
                target_path = RUNS_DIR / f"{run_id}.json"
                if target_path.is_file():
                    paths[run_id] = target_path
                    links[run_id] = set()
                candidates = RUNS_DIR.glob("*.json") if RUNS_DIR.exists() else ()
                for candidate in candidates:
                    candidate_id = candidate.stem
                    if len(candidate_id) != 32 or any(
                        char not in "0123456789abcdef" for char in candidate_id
                    ):
                        continue
                    try:
                        record = read_run_trajectory(candidate)
                    except (OSError, json.JSONDecodeError):
                        continue
                    paths[candidate_id] = candidate
                    links.setdefault(candidate_id, set())
                    for related_id in (record.get("parent_run_id"), record.get("resumed_by")):
                        if (
                            isinstance(related_id, str)
                            and len(related_id) == 32
                            and all(char in "0123456789abcdef" for char in related_id)
                        ):
                            links[candidate_id].add(related_id)
                            links.setdefault(related_id, set()).add(candidate_id)

                if run_id not in paths:
                    raise HTTPException(status_code=404, detail="Saved run not found.")
                run_ids = {run_id}
                pending = [run_id]
                while pending:
                    for related_id in links.get(pending.pop(), ()):
                        if related_id not in run_ids:
                            run_ids.add(related_id)
                            pending.append(related_id)

                for related_id in run_ids:
                    state = runs.get(related_id)
                    if state is not None:
                        with state.lock:
                            if not state.done:
                                raise HTTPException(
                                    status_code=409,
                                    detail=(
                                        "This session has an active run. Cancel it and wait "
                                        "for every continued run to stop before deleting the session."
                                    ),
                                )

                existing_paths = [paths[related_id] for related_id in run_ids if related_id in paths]
                try:
                    for related_path in existing_paths:
                        related_path.unlink()
                except OSError as exc:
                    raise HTTPException(
                        status_code=500,
                        detail="The session records could not be fully deleted.",
                    ) from exc
                for related_id in run_ids:
                    runs.pop(related_id, None)
    deleted_run_ids = sorted(related_id for related_id in run_ids if related_id in paths)
    return {
        "deleted": True,
        "deleted_runs": len(deleted_run_ids),
        "deleted_run_ids": deleted_run_ids,
    }


MAX_GIT_INSPECTION_BYTES = 1_500_000
MAX_UNTRACKED_DIFF_FILE_BYTES = 50_000


def _run_workspace_git(
    workspace: Path,
    arguments: list[str],
    timeout: int,
    max_output_bytes: int = MAX_GIT_INSPECTION_BYTES,
) -> subprocess.CompletedProcess[str]:
    """Run read-only Git inspection without honoring executable repository config."""
    git_executable = find_host_executable("git", workspace)
    if git_executable is None:
        raise HTTPException(status_code=503, detail="Git is unavailable for workspace review.")
    env = os.environ.copy()
    for key in tuple(env):
        if key == "GIT_CONFIG_COUNT" or key == "GIT_CONFIG_PARAMETERS" or key.startswith("GIT_CONFIG_KEY_") or key.startswith("GIT_CONFIG_VALUE_"):
            env.pop(key, None)
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PAGER": "cat",
        "GIT_TERMINAL_PROMPT": "0",
    })
    command = [
        git_executable,
        "-c", "core.fsmonitor=false",
        "-c", "core.untrackedCache=false",
        "-C", str(workspace),
        *arguments,
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
        )
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Git is unavailable for workspace review.") from exc

    captured = bytearray()
    output_exceeded = threading.Event()

    def read_output() -> None:
        assert process.stdout is not None
        while True:
            chunk = process.stdout.read(min(8192, max_output_bytes + 1 - len(captured)))
            if not chunk:
                return
            captured.extend(chunk)
            if len(captured) > max_output_bytes:
                output_exceeded.set()
                try:
                    process.kill()
                except OSError:
                    pass
                return

    reader = threading.Thread(target=read_output, name="mycodex-git-output", daemon=True)
    reader.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        process.wait()
    reader.join(timeout=2)
    if reader.is_alive():
        process.kill()
        reader.join(timeout=2)
    if timed_out:
        raise HTTPException(status_code=504, detail="Workspace Git inspection timed out.")
    if output_exceeded.is_set():
        limit_label = (
            f"{max_output_bytes / 1_000_000:g} MB"
            if max_output_bytes >= 100_000
            else f"{max_output_bytes} bytes"
        )
        raise HTTPException(
            status_code=413,
            detail=f"Workspace Git output exceeded the {limit_label} review limit.",
        )
    return subprocess.CompletedProcess(
        command,
        process.returncode,
        stdout=captured.decode("utf-8", errors="replace"),
        stderr=None,
    )


@app.get("/api/runs/{run_id}/changes")
def get_run_changes(run_id: str) -> dict[str, Any]:
    record = get_run(run_id)
    workspace = Path(record.get("workspace", "")).resolve()
    git_root = _run_workspace_git(
        workspace, ["rev-parse", "--show-toplevel"], timeout=5, max_output_bytes=64_000
    )
    if git_root.returncode != 0:
        return {"is_git": False, "files": [], "diff": ""}

    status = _run_workspace_git(
        workspace,
        ["status", "--short", "--untracked-files=all"],
        timeout=10,
        max_output_bytes=1_000_000,
    )
    diff = _run_workspace_git(
        workspace,
        ["diff", "HEAD", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=3"],
        timeout=15,
        max_output_bytes=1_500_000,
    )
    status_lines = [line for line in status.stdout.splitlines() if line.strip()]
    files = [line[3:] for line in status_lines[:100]]
    untracked_files = [line[3:] for line in status_lines if line.startswith("?? ")][:100]
    patch_parts = [diff.stdout[:400_000]]
    for relative_path in untracked_files:
        original_candidate = workspace / relative_path
        candidate = original_candidate.resolve()
        if original_candidate.is_symlink() or workspace not in candidate.parents or not candidate.is_file():
            continue
        try:
            with candidate.open("rb") as source:
                raw = source.read(MAX_UNTRACKED_DIFF_FILE_BYTES + 1)
        except OSError:
            continue
        if b"\0" in raw:
            continue
        truncated = len(raw) > MAX_UNTRACKED_DIFF_FILE_BYTES
        content = raw[:MAX_UNTRACKED_DIFF_FILE_BYTES].decode("utf-8", errors="replace")
        header = f"diff --git a/{relative_path} b/{relative_path}\nnew file\n--- /dev/null\n+++ b/{relative_path}\n"
        patch_parts.append(header + "".join(f"+{line}\n" for line in content.splitlines()))
        if truncated:
            patch_parts.append(f"+[file preview truncated at {MAX_UNTRACKED_DIFF_FILE_BYTES} bytes]\n")
    return {
        "is_git": True,
        "files": files,
        "diff": "\n".join(patch_parts)[:600_000],
    }


@app.post("/api/runs", status_code=202)
def start_run(request: RunRequest) -> dict[str, str]:
    try:
        workspace = Path(request.workspace).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=400,
            detail="Workspace path is invalid or cannot be resolved.",
        ) from exc
    if not workspace.is_dir():
        raise HTTPException(status_code=400, detail="Workspace directory does not exist.")

    try:
        _ensure_workspace_available(_workspace_key(workspace))
    except WorkspaceBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorkspaceLockError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    try:
        client, provider = create_client(
            request.provider,
            base_url=request.base_url,
            api_key_env=request.api_key_env,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    model = request.model or provider.default_model
    if not model:
        raise HTTPException(status_code=400, detail="Model name is required for this provider.")

    try:
        state = launch_run(request, workspace, provider, model, client)
    except RunCapacityError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except WorkspaceBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorkspaceLockError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"run_id": state.id}


@app.post("/api/runs/{run_id}/resume", status_code=202)
def resume_run(run_id: str) -> dict[str, str]:
    if len(run_id) != 32 or any(char not in "0123456789abcdef" for char in run_id):
        raise HTTPException(status_code=404, detail="Saved run not found.")
    with resume_lock:
        return _resume_run_locked(run_id)


def _resume_run_locked(run_id: str) -> dict[str, str]:
    with runs_lock:
        active_state = runs.get(run_id)
        active_child = next((
            state for state in runs.values()
            if state.parent_run_id == run_id and not state.done
        ), None)
    state_to_reconnect = (
        active_state if active_state is not None and not active_state.done
        else active_child
    )
    if state_to_reconnect is not None:
        with state_to_reconnect.event_condition:
            pending_ids = [
                event_id
                for event_id, event in state_to_reconnect.event_log
                if event.get("type") == "approval.requested"
                and (approval := state_to_reconnect.approvals.get(event.get("tool_call_id"))) is not None
                and not approval.event.is_set()
            ]
            replay_after = min(pending_ids) - 1 if pending_ids else state_to_reconnect.next_event_id - 1
        return {
            "run_id": state_to_reconnect.id,
            "parent_run_id": state_to_reconnect.parent_run_id or run_id,
            "last_event_id": str(replay_after),
        }
    record_path = RUNS_DIR / f"{run_id}.json"
    if not record_path.is_file():
        raise HTTPException(status_code=404, detail="Saved run not found.")
    try:
        record = read_run_trajectory(record_path)
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="Saved run could not be read.") from exc
    if record.get("exit_status") == "project_done":
        raise HTTPException(status_code=409, detail="Completed runs cannot be resumed.")
    existing_child_id = record.get("resumed_by")
    if not existing_child_id:
        for child_path in RUNS_DIR.glob("*.json"):
            if child_path == record_path:
                continue
            try:
                child_record = read_run_trajectory(child_path)
            except (OSError, json.JSONDecodeError):
                continue
            if child_record.get("parent_run_id") == run_id:
                existing_child_id = child_record.get("run_id", child_path.stem)
                break
    if existing_child_id:
        raise HTTPException(
            status_code=409,
            detail=f"This run was already resumed as {existing_child_id}; resume that run instead.",
        )
    messages = record.get("messages")
    config = record.get("config")
    if not isinstance(messages, list) or not isinstance(config, dict):
        raise HTTPException(status_code=409, detail="Run has no resumable checkpoint.")

    try:
        client, provider = create_client(
            config.get("provider", record.get("provider", "deepseek")),
            base_url=config.get("base_url"),
            api_key_env=config.get("api_key_env"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    task = record.get("task", "")
    workspace = Path(record.get("workspace", "")).expanduser().resolve()
    if not task or not workspace.is_dir():
        raise HTTPException(status_code=409, detail="Task or workspace is no longer available.")
    request = RunRequest(task=task, **{**config, "workspace": str(workspace)})
    messages = [*messages, {
        "role": "user",
        "content": "Continue from the saved conversation. Re-check the current workspace state before acting.",
    }]
    try:
        state = launch_run(
            request,
            workspace,
            provider,
            record.get("model", ""),
            client,
            initial_messages=messages,
            initial_api_calls=record.get("api_calls", 0),
            parent_run_id=run_id,
        )
    except RunCapacityError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except WorkspaceBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    write_run_trajectory(record_path, {**record, "resumed_by": state.id})
    return {"run_id": state.id, "parent_run_id": run_id, "last_event_id": "0"}


@app.post("/api/runs/{run_id}/cancel")
def cancel_run(run_id: str) -> dict[str, bool]:
    with runs_lock:
        state = runs.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    cancel_run_state(state)
    return {"accepted": True}


def _event_cursor(header_value: str | None, query_value: int, latest_id: int) -> int:
    try:
        requested = int(header_value) if header_value is not None else query_value
    except ValueError:
        requested = query_value
    return min(max(0, requested), max(0, latest_id))


@app.get("/api/runs/{run_id}/events")
async def run_events(run_id: str, request: Request, after: int = 0) -> StreamingResponse:
    with runs_lock:
        state = runs.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Run not found.")

    header_cursor = request.headers.get("last-event-id")
    with state.event_condition:
        cursor = _event_cursor(header_cursor, after, state.next_event_id - 1)

    def wait_for_events(last_seen: int) -> tuple[list[tuple[int, dict[str, Any]]], bool, int]:
        with state.event_condition:
            state.event_condition.wait_for(
                lambda: state.next_event_id - 1 > last_seen or state.done,
                timeout=15,
            )
            return list(state.event_log), state.done, state.next_event_id - 1

    async def stream():
        nonlocal cursor
        while True:
            entries, done, latest_id = await asyncio.to_thread(wait_for_events, cursor)
            if entries and cursor < entries[0][0] - 1:
                cursor = entries[0][0] - 1
                gap = {"type": "stream.gap", "resume_from": entries[0][0]}
                yield f"id: {cursor}\ndata: {json.dumps(gap, ensure_ascii=False)}\n\n"

            pending = [(event_id, event) for event_id, event in entries if event_id > cursor]
            for event_id, event in pending:
                cursor = event_id
                yield f"id: {event_id}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                if event.get("type") == "stream.closed":
                    return

            if done and cursor >= latest_id:
                return
            if not pending:
                yield ": keep-alive\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/runs/{run_id}/approvals/{tool_call_id}")
def resolve_approval(
    run_id: str,
    tool_call_id: str,
    request: ApprovalRequest,
) -> dict[str, bool]:
    with runs_lock:
        state = runs.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    with state.lock:
        approval = state.approvals.get(tool_call_id)
        if approval is None:
            raise HTTPException(status_code=404, detail="Approval request is no longer pending.")
        if approval.event.is_set():
            raise HTTPException(status_code=409, detail="Approval request has already been resolved.")
        approval.approved = request.approved
        approval.event.set()
    return {"accepted": True}


@app.get("/api/runs/{run_id}/approvals/{tool_call_id}")
def get_approval_details(run_id: str, tool_call_id: str) -> dict[str, str]:
    with runs_lock:
        state = runs.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    with state.lock:
        approval = state.approvals.get(tool_call_id)
        if approval is None:
            raise HTTPException(status_code=404, detail="Approval request is no longer pending.")
        return {"operation": approval.operation, "workspace": approval.workspace}


def main() -> int:
    import uvicorn

    parser = argparse.ArgumentParser(description="Run the local MyCodex web workbench")
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP port (default: 8765)")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    uvicorn.run(app, host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
