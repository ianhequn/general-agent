import json
import logging
import time
from pathlib import Path
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from fastapi.testclient import TestClient

from mycodex import app as app_module
from mycodex.providers import NormalizedMessage, ProviderConfig


class SequenceClient:
    def __init__(self, responses=None):
        self.responses = responses or [
            ("submit_plan", {"summary": "Inspect and verify", "steps": ["Run and verify the requested operation"]}),
            ("update_plan", {"steps": [{"id": 1, "status": "in_progress"}]}),
            ("run_command", {"command": "python -m pytest -q"}),
            ("update_plan", {"steps": [{"id": 1, "status": "completed"}]}),
            ("finish_task", {"summary": "Tests passed"}),
        ]
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **_kwargs):
        name, arguments = self.responses.pop(0)
        call = SimpleNamespace(
            id=f"call-{name}",
            function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
        )
        message = SimpleNamespace(
            role="assistant",
            content=None,
            tool_calls=[call],
            model_dump=lambda **_options: {
                "role": "assistant",
                "tool_calls": [{
                    "id": call.id,
                    "type": "function",
                    "function": {"name": name, "arguments": call.function.arguments},
                }],
            },
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class RecordingSandbox:
    def __init__(self):
        self.commands = []

    def run(self, command, workspace, timeout, cancel_event=None, on_output=None):
        self.commands.append((command, workspace, timeout))
        if on_output:
            on_output("fake sandbox output\n")
        return {"ok": True, "output": "2 passed", "returncode": 0, "timed_out": False}


@pytest.mark.parametrize(
    ("field", "value"),
    [("max_calls", 0), ("max_calls", 101), ("command_timeout_seconds", 0),
     ("command_timeout_seconds", 3601), ("max_calls", True)],
)
def test_web_run_limits_are_bounded_and_strict(tmp_path, field, value):
    kwargs = {
        "task": "Inspect the project",
        "workspace": str(tmp_path),
        "provider": "fake",
        "model": "fake-model",
        field: value,
    }

    with pytest.raises(ValidationError):
        app_module.RunRequest(**kwargs)


def test_web_run_limits_are_persisted_and_passed_to_agent(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"
    captured = {}

    def fake_run_agent(**kwargs):
        captured.update(kwargs)
        return {
            "messages": kwargs["initial_messages"],
            "api_calls": kwargs["initial_api_calls"],
            "tool_calls": 0,
            "usage": {},
            "summary": "complete",
            "exit_status": "project_done",
        }

    request = app_module.RunRequest(
        task="Inspect the project",
        workspace=str(workspace),
        provider="fake",
        model="fake-model",
        max_calls=7,
        command_timeout_seconds=45,
    )
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")

    with patch.object(app_module, "RUNS_DIR", runs_dir), patch.object(
        app_module, "run_agent", side_effect=fake_run_agent
    ):
        state = app_module.launch_run(
            request,
            workspace,
            provider,
            "fake-model",
            object(),
            initial_api_calls=4,
        )
        try:
            wait_for_finish(state)
            record = json.loads(
                (runs_dir / f"{state.id}.json").read_text(encoding="utf-8")
            )
            assert captured["max_calls"] == 11
            assert captured["timeout"] == 45
            assert record["config"]["max_calls"] == 7
            assert record["config"]["command_timeout_seconds"] == 45
        finally:
            app_module.runs.pop(state.id, None)


def test_invalid_project_instructions_do_not_allocate_a_run(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runs_dir = tmp_path / "runs"
    request = app_module.RunRequest(
        task="Inspect the project",
        workspace=str(workspace),
        provider="fake",
        model="fake-model",
    )
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    run_ids_before = set(app_module.runs)

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(
            app_module,
            "build_initial_messages",
            side_effect=ValueError("invalid AGENTS.md"),
        ),
        pytest.raises(ValueError, match="invalid AGENTS.md"),
    ):
        app_module.launch_run(request, workspace, provider, "fake-model", object())

    assert set(app_module.runs) == run_ids_before
    assert not runs_dir.exists()


def wait_for_approval(state, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        plan_ids = {
            event.get("tool_call_id")
            for _, event in tuple(state.event_log)
            if event.get("type") == "plan.requested"
        }
        for approval_id, approval in tuple(state.approvals.items()):
            if approval_id in plan_ids:
                approval.approved = True
                approval.event.set()
                continue
            if approval_id not in {
                event.get("tool_call_id")
                for _, event in tuple(state.event_log)
                if event.get("type") == "approval.requested"
            }:
                continue
            return approval_id
        if state.done:
            break
        time.sleep(0.01)
    raise AssertionError("Run did not request command approval")


def wait_for_approval_event(state, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for _, event in tuple(state.event_log):
            if event.get("type") == "approval.requested":
                return event
        time.sleep(0.01)
    raise AssertionError("Approval event was not emitted")


def wait_for_plan_event(state, timeout=5, expected_count=1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        plan_events = [
            event for _, event in tuple(state.event_log)
            if event.get("type") == "plan.requested"
        ]
        if len(plan_events) >= expected_count:
            return plan_events[expected_count - 1]
        if state.done:
            break
        time.sleep(0.01)
    raise AssertionError("Plan review event was not emitted")


def wait_for_finish(state, timeout=5):
    deadline = time.monotonic() + timeout
    while not state.done and time.monotonic() < deadline:
        time.sleep(0.01)
    assert state.done, "Run worker did not finish in time"


def test_unexpected_worker_error_is_terminal_and_redacted(tmp_path):
    secret = "fake-provider-secret-123"
    runs_dir = tmp_path / "runs"
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    request = app_module.RunRequest(
        task="Trigger internal failure",
        workspace=str(tmp_path),
        provider="fake",
        model="fake-model",
    )

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "run_agent", side_effect=RuntimeError(f"leaked {secret}")),
        patch.dict("os.environ", {"FAKE_KEY": secret}),
    ):
        state = app_module.launch_run(request, tmp_path, provider, "fake-model", object())
        try:
            wait_for_finish(state)
            record = json.loads((runs_dir / f"{state.id}.json").read_text(encoding="utf-8"))

            assert state.result["exit_status"] == "internal_error"
            assert record["exit_status"] == "internal_error"
            assert secret not in record["error"]
            assert "[REDACTED]" in record["error"]
            assert any(
                event.get("type") == "run.error"
                and secret not in event.get("message", "")
                for _, event in state.event_log
            )
        finally:
            app_module.runs.pop(state.id, None)


def test_web_run_persists_project_instructions_before_first_model_request(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text(
        "Always run the focused tests first.", encoding="utf-8"
    )
    runs_dir = tmp_path / "runs"
    request_started = threading.Event()
    release_request = threading.Event()

    class WaitingClient:
        def query_model(self, *_args):
            request_started.set()
            release_request.wait(timeout=5)
            return NormalizedMessage(None, [{
                "id": "finish",
                "function": {
                    "name": "finish_task",
                    "arguments": '{"summary":"done"}',
                },
            }])

    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    request = app_module.RunRequest(
        task="Inspect the project",
        workspace=str(workspace),
        provider="fake",
        model="fake-model",
    )
    state = None
    with patch.object(app_module, "RUNS_DIR", runs_dir):
        try:
            state = app_module.launch_run(
                request, workspace, provider, "fake-model", WaitingClient()
            )
            assert request_started.wait(timeout=5)
            checkpoint = json.loads(
                (runs_dir / f"{state.id}.json").read_text(encoding="utf-8")
            )
            system_message = checkpoint["messages"][0]
            assert system_message["role"] == "system"
            assert "Always run the focused tests first." in system_message["content"]
            assert str(workspace / "AGENTS.md") in system_message["content"]
        finally:
            if state is not None:
                state.cancel_event.set()
                release_request.set()
                wait_for_finish(state)
                app_module.runs.pop(state.id, None)


def test_run_finished_event_waits_until_final_trajectory_is_saved(tmp_path):
    class FailingClient:
        def query_model(self, *_args):
            raise RuntimeError("simulated provider failure")

    final_write_started = threading.Event()
    final_write_finished = threading.Event()
    real_save = app_module.save_trajectory

    def delayed_save(path, trajectory):
        if trajectory.get("exit_status") == "api_error":
            final_write_started.set()
            time.sleep(0.15)
            real_save(path, trajectory)
            final_write_finished.set()
            return
        real_save(path, trajectory)

    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(FailingClient(), provider)),
        patch.object(app_module, "save_trajectory", side_effect=delayed_save),
        patch.object(app_module, "DockerSandbox", return_value=RecordingSandbox()),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Simulate provider failure",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        assert final_write_started.wait(timeout=2)

        deadline = time.monotonic() + 3
        observed_finish = False
        while time.monotonic() < deadline:
            with state.event_condition:
                observed_finish = any(
                    event.get("type") == "run.finished" for _, event in state.event_log
                )
            if observed_finish:
                break
            time.sleep(0.005)

        assert observed_finish
        assert final_write_finished.is_set()
        wait_for_finish(state)
        saved = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
        assert saved["exit_status"] == "api_error"
        app_module.runs.pop(run_id, None)


def test_http_approval_gates_execution_and_agent_can_continue(tmp_path):
    sandbox = RecordingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    client = SequenceClient()
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=sandbox),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Run tests",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        assert response.status_code == 202
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        approval_id = wait_for_approval(state)

        assert state.status == "waiting_approval"
        assert sandbox.commands == []
        approval_response = http.post(
            f"/api/runs/{run_id}/approvals/{approval_id}",
            json={"approved": True},
        )
        assert approval_response.status_code == 200
        wait_for_finish(state)

        assert sandbox.commands[0][0] == "python -m pytest -q"
        assert state.status == "project_done"
        assert state.result["exit_status"] == "project_done"
        record = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
        assert record["messages"][-1]["role"] == "tool"
        assert record["exit_status"] == "project_done"
        app_module.runs.pop(run_id, None)


def test_plan_review_precedes_mutation_and_is_followed_by_operation_approval(tmp_path):
    sandbox = RecordingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    client = SequenceClient([
        ("submit_plan", {"summary": "Run project tests", "steps": ["Inspect files", "Run tests"]}),
        ("update_plan", {"steps": [{"id": 1, "status": "in_progress"}]}),
        ("run_command", {"command": "python -m pytest -q"}),
        ("update_plan", {"steps": [
            {"id": 1, "status": "completed"}, {"id": 2, "status": "in_progress"},
        ]}),
        ("update_plan", {"steps": [{"id": 2, "status": "completed"}]}),
        ("finish_task", {"summary": "Tests passed"}),
    ])
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=sandbox),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Run project tests",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        plan = wait_for_plan_event(state)
        assert plan["summary"] == "Run project tests"
        assert plan["steps"] == ["Inspect files", "Run tests"]
        assert sandbox.commands == []

        approved_plan = http.post(
            f"/api/runs/{run_id}/approvals/{plan['tool_call_id']}",
            json={"approved": True},
        )
        assert approved_plan.status_code == 200
        command_id = wait_for_approval(state)
        assert sandbox.commands == []
        approved_command = http.post(
            f"/api/runs/{run_id}/approvals/{command_id}",
            json={"approved": True},
        )
        assert approved_command.status_code == 200
        wait_for_finish(state)

        assert sandbox.commands[0][0] == "python -m pytest -q"
        streamed = [
            event for _, event in state.event_log
            if event.get("type") == "tool.output"
        ]
        assert streamed and streamed[0]["chunk"] == "fake sandbox output\n"
        trajectory = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
        plan_result = next(
            json.loads(message["content"])
            for message in trajectory["messages"]
            if message.get("role") == "tool" and message.get("tool_call_id") == plan["tool_call_id"]
        )
        assert plan_result["approved"] is True
        assert trajectory["exit_status"] == "project_done"
        progress_events = [event for _, event in state.event_log if event.get("type") == "plan.updated"]
        assert progress_events[-1]["steps"][-1]["status"] == "completed"
        app_module.runs.pop(run_id, None)


def test_server_shutdown_cancels_approved_command_and_persists_checkpoint(tmp_path):
    class BlockingSandbox:
        def __init__(self):
            self.started = threading.Event()
            self.cancelled = threading.Event()
            self.commands = []

        def run(self, command, workspace, timeout, cancel_event=None, on_output=None):
            self.commands.append((command, workspace, timeout))
            if on_output:
                on_output("command started\n")
            self.started.set()
            was_cancelled = cancel_event.wait(timeout=10)
            if was_cancelled:
                self.cancelled.set()
            return {
                "ok": False,
                "output": "stopped during shutdown",
                "returncode": None,
                "timed_out": False,
                "cancelled": was_cancelled,
            }

    sandbox = BlockingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    runs_dir = tmp_path / "runs"
    client = SequenceClient()

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=sandbox),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Stop cleanly when the web server shuts down",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        plan = wait_for_plan_event(state)
        assert http.post(
            f"/api/runs/{run_id}/approvals/{plan['tool_call_id']}",
            json={"approved": True},
        ).status_code == 200
        command_id = wait_for_approval(state)
        assert http.post(
            f"/api/runs/{run_id}/approvals/{command_id}",
            json={"approved": True},
        ).status_code == 200
        assert sandbox.started.wait(timeout=3)

    assert state.done is True
    assert state.result["exit_status"] == "cancelled"
    assert sandbox.cancelled.is_set()
    assert state.worker_thread is not None and not state.worker_thread.is_alive()
    record = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
    assert record["exit_status"] == "cancelled"
    app_module.runs.pop(run_id, None)


def test_server_shutdown_resolves_pending_plan_review_as_cancelled(tmp_path):
    sandbox = RecordingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(SequenceClient(), provider)),
        patch.object(app_module, "DockerSandbox", return_value=sandbox),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Stop while the plan is waiting for review",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        wait_for_plan_event(state)

    assert state.done is True
    assert state.result["exit_status"] == "cancelled"
    assert sandbox.commands == []
    record = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
    assert record["exit_status"] == "cancelled"
    app_module.runs.pop(run_id, None)


def test_server_shutdown_logs_workers_that_exceed_cleanup_deadline(caplog):
    run_id = "a" * 32
    with (
        patch.object(app_module, "cancel_active_runs", return_value=[run_id]),
        caplog.at_level(logging.ERROR, logger=app_module.__name__),
        TestClient(app_module.app, base_url="http://127.0.0.1"),
    ):
        pass

    assert "Agent workers exceeded the shutdown deadline" in caplog.text
    assert run_id in caplog.text
    assert "task" not in caplog.text.lower()


def test_denied_plan_blocks_completion_until_a_new_plan_is_approved(tmp_path):
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    client = SequenceClient([
        ("submit_plan", {"summary": "First plan", "steps": ["Inspect"]}),
        ("finish_task", {"summary": "Must not finish without an approved plan"}),
        ("submit_plan", {"summary": "Revised plan", "steps": ["Inspect", "Verify"]}),
        ("update_plan", {"steps": [{"id": 1, "status": "in_progress"}]}),
        ("update_plan", {"steps": [
            {"id": 1, "status": "completed"}, {"id": 2, "status": "in_progress"},
        ]}),
        ("update_plan", {"steps": [{"id": 2, "status": "completed"}]}),
        ("finish_task", {"summary": "Finished after plan approval"}),
    ])
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=RecordingSandbox()),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Complete only after plan approval",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        first_plan = wait_for_plan_event(state)
        denied = http.post(
            f"/api/runs/{run_id}/approvals/{first_plan['tool_call_id']}",
            json={"approved": False},
        )
        assert denied.status_code == 200

        second_plan = wait_for_plan_event(state, expected_count=2)
        assert second_plan["summary"] == "Revised plan"
        approved = http.post(
            f"/api/runs/{run_id}/approvals/{second_plan['tool_call_id']}",
            json={"approved": True},
        )
        assert approved.status_code == 200
        wait_for_finish(state)

        assert state.result["exit_status"] == "project_done"
        assert state.result["summary"] == "Finished after plan approval"
        run_record = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
        assert run_record["api_calls"] == 7
        app_module.runs.pop(run_id, None)


def test_plan_progress_cannot_skip_a_pending_step(tmp_path):
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    client = SequenceClient([
        ("submit_plan", {"summary": "One-step plan", "steps": ["Inspect and report"]}),
        ("update_plan", {"steps": [{"id": 1, "status": "completed"}]}),
        ("update_plan", {"steps": [{"id": 1, "status": "in_progress"}]}),
        ("update_plan", {"steps": [{"id": 1, "status": "completed"}]}),
        ("finish_task", {"summary": "Plan completed"}),
    ])
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=RecordingSandbox()),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Report project state",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        plan = wait_for_plan_event(state)
        assert http.post(
            f"/api/runs/{run_id}/approvals/{plan['tool_call_id']}",
            json={"approved": True},
        ).status_code == 200
        wait_for_finish(state)

        record = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
        plan_tool_results = [
            json.loads(message["content"])
            for message in record["messages"]
            if message.get("role") == "tool"
            and any(
                call.get("id") == message.get("tool_call_id")
                and call.get("function", {}).get("name") == "update_plan"
                for assistant in record["messages"] if assistant.get("role") == "assistant"
                for call in assistant.get("tool_calls", [])
            )
        ]
        assert plan_tool_results[0]["ok"] is False
        assert "transition" in plan_tool_results[0]["error"]
        assert record["exit_status"] == "project_done"
        assert state.result["summary"] == "Plan completed"
        app_module.runs.pop(run_id, None)


def test_denied_approval_never_runs_command(tmp_path):
    sandbox = RecordingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    client = SequenceClient()
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=sandbox),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Run tests",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        approval_id = wait_for_approval(state)
        denied = http.post(
            f"/api/runs/{run_id}/approvals/{approval_id}",
            json={"approved": False},
        )
        assert denied.status_code == 200
        wait_for_finish(state)

        assert sandbox.commands == []
        assert state.result["exit_status"] == "project_done"
        assert json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))["messages"][-1]["content"]
        app_module.runs.pop(run_id, None)


def test_expired_approval_emits_event_and_never_runs_command(tmp_path):
    created = 0

    class ExpiredEvent:
        def __init__(self, resolved):
            self.resolved = resolved

        def wait(self, timeout=None):
            return self.resolved

        def is_set(self):
            return self.resolved

        def set(self):
            self.resolved = True

    class ExpiredApproval:
        def __init__(self, operation="", workspace=""):
            nonlocal created
            created += 1
            self.event = ExpiredEvent(created == 1)
            self.approved = created == 1
            self.operation = operation
            self.workspace = workspace

    sandbox = RecordingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(SequenceClient(), provider)),
        patch.object(app_module, "DockerSandbox", return_value=sandbox),
        patch.object(app_module, "Approval", ExpiredApproval),
        patch.object(app_module, "APPROVAL_TIMEOUT_SECONDS", 0.01),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Expire an approval",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        wait_for_finish(state)

        events = [event for _, event in state.event_log]
        assert any(
            event.get("type") == "approval.expired"
            and event.get("tool_call_id") == "call-run_command"
            for event in events
        )
        assert sandbox.commands == []
        assert state.result["exit_status"] == "project_done"
        app_module.runs.pop(run_id, None)


def test_new_file_creation_waits_for_http_approval(tmp_path):
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    client = SequenceClient([
        ("submit_plan", {"summary": "Create a module", "steps": ["Add the requested file"]}),
        ("update_plan", {"steps": [{"id": 1, "status": "in_progress"}]}),
        ("write_file", {"path": "new_module.py", "content": "answer = 42\n"}),
        ("update_plan", {"steps": [{"id": 1, "status": "completed"}]}),
        ("finish_task", {"summary": "Created module"}),
    ])
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=RecordingSandbox()),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Create a module",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        assert response.status_code == 202
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        approval_id = wait_for_approval(state)
        assert not (tmp_path / "new_module.py").exists()

        approval = http.post(
            f"/api/runs/{run_id}/approvals/{approval_id}",
            json={"approved": True},
        )
        assert approval.status_code == 200
        wait_for_finish(state)

        assert (tmp_path / "new_module.py").read_text(encoding="utf-8") == "answer = 42\n"
        assert state.result["exit_status"] == "project_done"
        app_module.runs.pop(run_id, None)


def test_file_edit_is_shown_and_approved_before_workspace_changes(tmp_path):
    source = tmp_path / "app.py"
    source.write_text("value = 1\n", encoding="utf-8")
    sandbox = RecordingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    client = SequenceClient([
        ("submit_plan", {"summary": "Edit and verify", "steps": ["Inspect the target", "Apply the edit"]}),
        ("update_plan", {"steps": [{"id": 1, "status": "in_progress"}]}),
        ("replace_in_file", {
            "path": "app.py",
            "old_text": "value = 1",
            "new_text": "value = 2",
        }),
        ("update_plan", {"steps": [
            {"id": 1, "status": "completed"}, {"id": 2, "status": "in_progress"},
        ]}),
        ("update_plan", {"steps": [{"id": 2, "status": "completed"}]}),
        ("finish_task", {"summary": "Updated app.py"}),
    ])
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=sandbox),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Update the value",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        approval_id = wait_for_approval(state)
        approval_event = wait_for_approval_event(state)

        assert source.read_text(encoding="utf-8") == "value = 1\n"
        assert '"old_text": "value = 1"' in approval_event["operation"]
        assert '"new_text": "value = 2"' in approval_event["operation"]
        assert http.post(
            f"/api/runs/{run_id}/approvals/{approval_id}",
            json={"approved": True},
        ).status_code == 200
        wait_for_finish(state)

        assert source.read_text(encoding="utf-8") == "value = 2\n"
        assert sandbox.commands == []
        assert state.result["exit_status"] == "project_done"
        app_module.runs.pop(run_id, None)


def test_cancel_while_waiting_for_approval_unblocks_without_execution(tmp_path):
    sandbox = RecordingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    client = SequenceClient()
    runs_dir = tmp_path / "runs"

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=sandbox),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Run tests",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        wait_for_approval(state)

        cancelled = http.post(f"/api/runs/{run_id}/cancel")
        assert cancelled.status_code == 200
        wait_for_finish(state)

        assert sandbox.commands == []
        assert state.result["exit_status"] == "cancelled"
        app_module.runs.pop(run_id, None)


def test_duplicate_resume_reconnects_to_existing_child_run(tmp_path):
    original_run_id = "f" * 32
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    record = {
        "run_id": original_run_id,
        "task": "Run tests and finish",
        "workspace": str(tmp_path),
        "provider": "fake",
        "model": "fake-model",
        "messages": [
            {"role": "system", "content": "Agent rules"},
            {"role": "user", "content": "Run tests and finish"},
        ],
        "api_calls": 1,
        "exit_status": "api_error",
        "config": {
            "provider": "fake",
            "model": "fake-model",
            "workspace": str(tmp_path),
            "base_url": None,
            "api_key_env": None,
            "sandbox_image": "python:3.12-slim",
            "sandbox_network": False,
        },
    }
    (runs_dir / f"{original_run_id}.json").write_text(
        json.dumps(record), encoding="utf-8"
    )
    client = SequenceClient()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    factory_started = threading.Event()
    release_factory = threading.Event()
    factory_calls = []

    def delayed_client_factory(*_args, **_kwargs):
        factory_calls.append(True)
        factory_started.set()
        assert release_factory.wait(timeout=5)
        return client, provider

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", side_effect=delayed_client_factory),
        patch.object(app_module, "DockerSandbox", return_value=RecordingSandbox()),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(
                http.post, f"/api/runs/{original_run_id}/resume"
            )
            assert factory_started.wait(timeout=2)
            duplicate_future = executor.submit(
                http.post, f"/api/runs/{original_run_id}/resume"
            )
            time.sleep(0.05)
            release_factory.set()
            first = first_future.result(timeout=5)
            duplicate = duplicate_future.result(timeout=5)

        assert first.status_code == 202
        child_run_id = first.json()["run_id"]
        child_state = app_module.runs[child_run_id]
        approval_id = wait_for_approval(child_state)

        assert duplicate.status_code == 202
        assert duplicate.json()["run_id"] == child_run_id
        assert len(factory_calls) == 1
        assert child_state.parent_run_id == original_run_id
        assert sum(
            state.parent_run_id == original_run_id for state in app_module.runs.values()
        ) == 1
        assert http.post(
            f"/api/runs/{child_run_id}/approvals/{approval_id}",
            json={"approved": True},
        ).status_code == 200
        wait_for_finish(child_state)
        assert child_state.result["exit_status"] == "project_done"

        repeated_after_completion = http.post(
            f"/api/runs/{original_run_id}/resume"
        )
        assert repeated_after_completion.status_code == 409
        assert child_run_id in repeated_after_completion.json()["detail"]
        saved_parent = json.loads(
            (runs_dir / f"{original_run_id}.json").read_text(encoding="utf-8")
        )
        assert saved_parent["resumed_by"] == child_run_id
        saved_parent.pop("resumed_by")
        (runs_dir / f"{original_run_id}.json").write_text(
            json.dumps(saved_parent), encoding="utf-8"
        )
        app_module.runs.pop(child_run_id, None)
        recovered_after_restart = http.post(
            f"/api/runs/{original_run_id}/resume"
        )
        assert recovered_after_restart.status_code == 409
        assert child_run_id in recovered_after_restart.json()["detail"]



def test_resume_after_interrupted_approval_does_not_repeat_mutating_tool(tmp_path):
    original_run_id = "a" * 32
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    interrupted_result = json.dumps({
        "ok": False,
        "interrupted": True,
        "error": "The operation may or may not have completed; inspect before retrying.",
    })
    record = {
        "run_id": original_run_id,
        "task": "Run a project command",
        "workspace": str(tmp_path),
        "provider": "fake",
        "model": "fake-model",
        "messages": [
            {"role": "system", "content": "Agent rules"},
            {"role": "user", "content": "Run a project command"},
            {"role": "assistant", "tool_calls": [{
                "id": "cmd-1",
                "type": "function",
                "function": {
                    "name": "run_command",
                    "arguments": '{"command":"touch must-not-repeat"}',
                },
            }]},
            {
                "role": "tool",
                "tool_call_id": "cmd-1",
                "content": interrupted_result,
                "recovery_interrupted": True,
            },
        ],
        "api_calls": 1,
        "exit_status": "running",
        "config": {
            "provider": "fake",
            "model": "fake-model",
            "workspace": str(tmp_path),
            "base_url": None,
            "api_key_env": None,
            "sandbox_image": "python:3.12-slim",
            "sandbox_network": False,
        },
    }
    (runs_dir / f"{original_run_id}.json").write_text(
        json.dumps(record), encoding="utf-8"
    )

    class FinishClient:
        received_messages = None
        calls = 0

        def query_model(self, _model, messages, _tools):
            self.received_messages = messages
            self.calls += 1
            if self.calls == 1:
                return NormalizedMessage(None, [{
                    "id": "resume-plan",
                    "function": {
                        "name": "submit_plan",
                        "arguments": json.dumps({
                            "summary": "Inspect current state and finish safely",
                            "steps": ["Inspect the interrupted operation and report the recovered state"],
                        }),
                    },
                }])
            if self.calls in {2, 3}:
                status = "in_progress" if self.calls == 2 else "completed"
                return NormalizedMessage(None, [{
                    "id": f"resume-progress-{self.calls}",
                    "function": {
                        "name": "update_plan",
                        "arguments": json.dumps({"steps": [{"id": 1, "status": status}]}),
                    },
                }])
            return NormalizedMessage(None, [{
                "id": "finish-1",
                "function": {
                    "name": "finish_task",
                    "arguments": '{"summary":"Recovered without repeating command"}',
                },
            }])

    client = FinishClient()
    sandbox = RecordingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(client, provider)),
        patch.object(app_module, "DockerSandbox", return_value=sandbox),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post(f"/api/runs/{original_run_id}/resume")
        assert response.status_code == 202
        child_run_id = response.json()["run_id"]
        child_state = app_module.runs[child_run_id]
        plan = wait_for_plan_event(child_state)
        assert http.post(
            f"/api/runs/{child_run_id}/approvals/{plan['tool_call_id']}",
            json={"approved": True},
        ).status_code == 200
        wait_for_finish(child_state)

        assert child_state.result["exit_status"] == "project_done"
        assert sandbox.commands == []
        assert any(
            message.get("recovery_interrupted")
            and message.get("tool_call_id") == "cmd-1"
            for message in client.received_messages
        )
        assert any(
            message.get("role") == "user"
            and "Continue from the saved conversation" in message.get("content", "")
            for message in client.received_messages
        )

        app_module.runs.pop(child_run_id, None)


def test_http_cancel_interrupts_wait_for_slow_model_response(tmp_path):
    request_started = threading.Event()
    release_response = threading.Event()

    class SlowModelClient:
        def query_model(self, *_args):
            request_started.set()
            release_response.wait(timeout=5)
            return NormalizedMessage(None, [{
                "id": "late-finish",
                "function": {
                    "name": "finish_task",
                    "arguments": '{"summary":"late response"}',
                },
            }])

    sandbox = RecordingSandbox()
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    runs_dir = tmp_path / "runs"

    try:
        with (
            patch.object(app_module, "RUNS_DIR", runs_dir),
            patch.object(app_module, "create_client", return_value=(SlowModelClient(), provider)),
            patch.object(app_module, "DockerSandbox", return_value=sandbox),
            TestClient(app_module.app, base_url="http://127.0.0.1") as http,
        ):
            response = http.post("/api/runs", json={
                "task": "Cancel slow model",
                "workspace": str(tmp_path),
                "provider": "fake",
                "model": "fake-model",
            })
            run_id = response.json()["run_id"]
            state = app_module.runs[run_id]
            assert request_started.wait(timeout=2)
            started_at = time.monotonic()

            cancelled = http.post(f"/api/runs/{run_id}/cancel")
            assert cancelled.status_code == 200
            wait_for_finish(state)

            assert time.monotonic() - started_at < 1
            assert state.result["exit_status"] == "cancelled"
            assert state.result["summary"] is None
            assert sandbox.commands == []
            app_module.runs.pop(run_id, None)
    finally:
        release_response.set()
