"""Local web API and event stream for the coding-agent workbench."""

import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path
import queue
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agent import SYSTEM_PROMPT, run_agent, save_trajectory
from providers import PROVIDERS, ProviderConfig, create_client
from sandbox import DockerSandbox


WEB_DIR = Path(__file__).parent / "web"
RUNS_DIR = Path.home() / ".mycodex" / "runs"
app = FastAPI(title="MyCodex", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.middleware("http")
async def restrict_to_local_browser(request: Request, call_next):
    host = request.headers.get("host", "").split(":", 1)[0].strip("[]").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return JSONResponse(status_code=403, content={"detail": "Local connections only."})

    origin = request.headers.get("origin")
    if origin:
        from urllib.parse import urlsplit

        origin_host = (urlsplit(origin).hostname or "").lower()
        if origin_host not in {"127.0.0.1", "localhost", "::1"}:
            return JSONResponse(status_code=403, content={"detail": "Cross-origin requests are not allowed."})
    return await call_next(request)


class RunRequest(BaseModel):
    task: str = Field(min_length=1, max_length=20_000)
    workspace: str
    provider: str = "deepseek"
    model: str = ""
    base_url: str | None = None
    api_key_env: str | None = None
    sandbox_image: str = Field(default="python:3.12-slim", pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
    sandbox_network: bool = False


class ApprovalRequest(BaseModel):
    approved: bool


class ImageRequest(BaseModel):
    image: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")


@dataclass
class Approval:
    event: threading.Event = field(default_factory=threading.Event)
    approved: bool = False


@dataclass
class RunState:
    id: str
    events: queue.Queue[dict[str, Any]] = field(default_factory=queue.Queue)
    approvals: dict[str, Approval] = field(default_factory=dict)
    done: bool = False
    result: dict[str, Any] | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    sandbox: DockerSandbox | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


runs: dict[str, RunState] = {}
runs_lock = threading.Lock()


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
    sandbox = DockerSandbox(
        image=request.sandbox_image,
        network_enabled=request.sandbox_network,
    )
    state = RunState(id=uuid.uuid4().hex, sandbox=sandbox)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    with runs_lock:
        runs[state.id] = state

    config = request.model_dump(exclude={"task"})
    created_at = datetime.now(timezone.utc).isoformat()
    starting_messages = initial_messages or [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": request.task},
    ]
    save_trajectory(RUNS_DIR / f"{state.id}.json", {
        "run_id": state.id,
        "parent_run_id": parent_run_id,
        "task": request.task,
        "workspace": str(workspace),
        "provider": provider.name,
        "model": model,
        "messages": starting_messages,
        "api_calls": initial_api_calls,
        "tool_calls": 0,
        "exit_status": "running",
        "created_at": created_at,
        "config": config,
    })

    def emit(event: dict[str, Any]) -> None:
        state.events.put(event)

    def persist(trajectory: dict[str, Any]) -> None:
        save_trajectory(RUNS_DIR / f"{state.id}.json", {
            **trajectory,
            "run_id": state.id,
            "parent_run_id": parent_run_id,
            "created_at": created_at,
            "config": config,
        })

    def approve(tool_call_id: str, command: str, project: Path) -> bool:
        approval = Approval()
        with state.lock:
            state.approvals[tool_call_id] = approval
        emit({
            "type": "approval.requested",
            "tool_call_id": tool_call_id,
            "command": command,
            "workspace": str(project),
        })
        approval.event.wait(timeout=600)
        with state.lock:
            state.approvals.pop(tool_call_id, None)
        return approval.approved

    def worker() -> None:
        try:
            result = run_agent(
                task=request.task,
                workspace=workspace,
                model=model,
                provider=provider,
                max_calls=initial_api_calls + 20,
                timeout=120,
                approval_mode="ask",
                sandbox=sandbox,
                client=client,
                approval_handler=approve,
                event_handler=emit,
                initial_messages=initial_messages,
                initial_api_calls=initial_api_calls,
                cancel_event=state.cancel_event,
                checkpoint_handler=persist,
            )
            persist(result)
            state.result = result
        except Exception as exc:
            emit({"type": "run.error", "message": str(exc)})
        finally:
            state.done = True
            emit({"type": "stream.closed"})

    threading.Thread(target=worker, name=f"mycodex-{state.id}", daemon=True).start()
    return state


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/providers")
def providers() -> list[dict[str, str]]:
    return [
        {"id": name, "name": name.title(), "default_model": config.default_model}
        for name, config in PROVIDERS.items()
    ]


@app.get("/api/health")
def health() -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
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
            image_check = subprocess.run(
                ["docker", "image", "inspect", "python:3.12-slim"],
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
        "default_image_available": image_available,
    }


@app.post("/api/sandbox/images/pull")
def pull_sandbox_image(request: ImageRequest) -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["docker", "pull", request.image],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="Image pull timed out.") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Docker is not installed or unavailable.") from exc
    if result.returncode:
        raise HTTPException(status_code=502, detail=(result.stderr or result.stdout)[-2000:])
    return {"ok": True, "image": request.image, "output": result.stdout[-2000:]}


@app.get("/api/runs")
def list_runs() -> list[dict[str, Any]]:
    if not RUNS_DIR.exists():
        return []
    records = []
    for path in sorted(RUNS_DIR.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            records.append({
                "run_id": record.get("run_id", path.stem),
                "parent_run_id": record.get("parent_run_id"),
                "task": record.get("task", ""),
                "workspace": record.get("workspace", ""),
                "provider": record.get("provider", ""),
                "model": record.get("model", ""),
                "exit_status": record.get("exit_status") or "interrupted",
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
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="Saved run could not be read.") from exc


@app.get("/api/runs/{run_id}/changes")
def get_run_changes(run_id: str) -> dict[str, Any]:
    record = get_run(run_id)
    workspace = Path(record.get("workspace", "")).resolve()
    git_root = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
        check=False,
    )
    if git_root.returncode != 0:
        return {"is_git": False, "files": [], "diff": ""}

    status = subprocess.run(
        ["git", "-C", str(workspace), "status", "--short", "--untracked-files=all"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
    )
    diff = subprocess.run(
        ["git", "-C", str(workspace), "diff", "HEAD", "--no-ext-diff", "--no-color", "--unified=3"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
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
            raw = candidate.read_bytes()
        except OSError:
            continue
        if b"\0" in raw:
            continue
        content = raw[:50_000].decode("utf-8", errors="replace")
        header = f"diff --git a/{relative_path} b/{relative_path}\nnew file\n--- /dev/null\n+++ b/{relative_path}\n"
        patch_parts.append(header + "".join(f"+{line}\n" for line in content.splitlines()))
    return {
        "is_git": True,
        "files": files,
        "diff": "\n".join(patch_parts)[:600_000],
    }


@app.post("/api/runs", status_code=202)
def start_run(request: RunRequest) -> dict[str, str]:
    workspace = Path(request.workspace).expanduser().resolve()
    if not workspace.is_dir():
        raise HTTPException(status_code=400, detail="Workspace directory does not exist.")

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

    state = launch_run(request, workspace, provider, model, client)
    return {"run_id": state.id}


@app.post("/api/runs/{run_id}/resume", status_code=202)
def resume_run(run_id: str) -> dict[str, str]:
    if len(run_id) != 32 or any(char not in "0123456789abcdef" for char in run_id):
        raise HTTPException(status_code=404, detail="Saved run not found.")
    with runs_lock:
        active_state = runs.get(run_id)
    if active_state is not None and not active_state.done:
        return {"run_id": run_id, "parent_run_id": run_id}
    record_path = RUNS_DIR / f"{run_id}.json"
    if not record_path.is_file():
        raise HTTPException(status_code=404, detail="Saved run not found.")
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="Saved run could not be read.") from exc
    if record.get("exit_status") == "project_done":
        raise HTTPException(status_code=409, detail="Completed runs cannot be resumed.")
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
    return {"run_id": state.id, "parent_run_id": run_id}


@app.post("/api/runs/{run_id}/cancel")
def cancel_run(run_id: str) -> dict[str, bool]:
    with runs_lock:
        state = runs.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    state.cancel_event.set()
    with state.lock:
        for approval in state.approvals.values():
            approval.approved = False
            approval.event.set()
    return {"accepted": True}


@app.get("/api/runs/{run_id}/events")
async def run_events(run_id: str) -> StreamingResponse:
    with runs_lock:
        state = runs.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Run not found.")

    async def stream():
        while True:
            try:
                event = await asyncio.to_thread(state.events.get, True, 15)
            except queue.Empty:
                yield ": keep-alive\n\n"
                if state.done:
                    break
                continue
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            if event.get("type") == "stream.closed":
                break

    return StreamingResponse(stream(), media_type="text/event-stream")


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
        approval.approved = request.approved
        approval.event.set()
    return {"accepted": True}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8765)
