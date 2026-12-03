import os
import stat
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from mycodex import app as app_module
from mycodex.providers import ProviderConfig


def test_event_buffer_respects_per_run_byte_budget(monkeypatch):
    monkeypatch.setattr(app_module, "MAX_EVENT_BYTES", 1024)
    monkeypatch.setattr(app_module, "MAX_EVENT_LOG_BYTES", 120)
    state = app_module.RunState(id="1" * 32)

    for index in range(5):
        app_module.append_run_event(state, {
            "type": "tool.finished",
            "index": index,
            "output": "x" * 45,
        })

    assert state.event_bytes <= 120
    assert state.event_bytes == sum(state.event_sizes)
    assert len(state.event_sizes) == len(state.event_log)
    assert state.event_log[0][0] > 1
    assert state.event_log[-1][0] == 5


def test_single_oversized_event_is_compacted():
    state = app_module.RunState(id="2" * 32)

    app_module.append_run_event(state, {
        "type": "assistant.message",
        "content": "very large" * (app_module.MAX_EVENT_BYTES // 2),
    })

    event_id, event = state.event_log[0]
    assert event_id == 1
    assert event["type"] == "event.truncated"
    assert event["original_type"] == "assistant.message"
    assert state.event_bytes < app_module.MAX_EVENT_BYTES


def test_oversized_approval_event_keeps_a_fetchable_pending_approval():
    run_id = "3" * 32
    call_id = "large-write"
    operation = '{"tool":"write_file","arguments":{"path":"large.txt","content":"' + ("x" * app_module.MAX_EVENT_BYTES) + '"}}'
    state = app_module.RunState(id=run_id)
    state.approvals[call_id] = app_module.Approval(
        operation=operation,
        workspace="C:/workspace",
    )
    event_id = app_module.append_run_event(state, {
        "type": "approval.requested",
        "tool_call_id": call_id,
        "operation": operation,
        "workspace": "C:/workspace",
    })
    previous = app_module.runs.get(run_id)
    app_module.runs[run_id] = state
    try:
        with TestClient(app_module.app, base_url="http://127.0.0.1") as http:
            details = http.get(f"/api/runs/{run_id}/approvals/{call_id}")
    finally:
        if previous is None:
            app_module.runs.pop(run_id, None)
        else:
            app_module.runs[run_id] = previous

    stored_event = state.event_log[0][1]
    assert event_id == 1
    assert stored_event["type"] == "approval.requested"
    assert stored_event["operation_ref"] is True
    assert "operation" not in stored_event
    assert state.event_bytes < app_module.MAX_EVENT_BYTES
    assert details.status_code == 200
    assert details.json() == {"operation": operation, "workspace": "C:/workspace"}


def test_completed_run_pruning_keeps_active_state_and_recent_history():
    previous_runs = dict(app_module.runs)
    app_module.runs.clear()
    try:
        app_module.runs.update({
            "oldest": app_module.RunState(id="oldest", done=True),
            "active": app_module.RunState(id="active", done=False),
            "recent": app_module.RunState(id="recent", done=True),
        })
        with app_module.runs_lock, patch.object(
            app_module, "MAX_RETAINED_RUN_STATES", 3
        ):
            app_module._prune_completed_run_states_locked()
            app_module.runs["new"] = app_module.RunState(id="new")

        assert "oldest" not in app_module.runs
        assert "active" in app_module.runs
        assert "recent" in app_module.runs
        assert "new" in app_module.runs
    finally:
        app_module.runs.clear()
        app_module.runs.update(previous_runs)


def test_compact_run_state_does_not_retain_full_trajectory():
    compact = app_module._compact_run_result({
        "exit_status": "project_done",
        "summary": "done",
        "usage": {"total_tokens": 12},
        "api_calls": 2,
        "tool_calls": 3,
        "messages": [{"content": "large transcript"}],
    })

    assert compact == {
        "exit_status": "project_done",
        "summary": "done",
        "usage": {"total_tokens": 12},
        "api_calls": 2,
        "tool_calls": 3,
    }


def test_web_api_rejects_run_when_active_capacity_is_full(tmp_path):
    previous_runs = dict(app_module.runs)
    app_module.runs.clear()
    app_module.runs["active-run"] = app_module.RunState(id="active-run")
    runs_dir = tmp_path / "runs"
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")

    try:
        with (
            patch.object(app_module, "RUNS_DIR", runs_dir),
            patch.object(app_module, "MAX_ACTIVE_RUNS", 1),
            patch.object(app_module, "create_client", return_value=(object(), provider)),
            patch.object(app_module, "DockerSandbox", return_value=object()),
            TestClient(app_module.app, base_url="http://127.0.0.1") as http,
        ):
            response = http.post("/api/runs", json={
                "task": "Should be rejected at capacity",
                "workspace": str(tmp_path),
                "provider": "fake",
                "model": "fake-model",
            })

        assert response.status_code == 429
        assert len(app_module.runs) == 1
        assert not list(runs_dir.glob("*.json"))
    finally:
        app_module.runs.clear()
        app_module.runs.update(previous_runs)


def test_workspace_guard_rejects_alias_of_active_workspace_but_allows_another(tmp_path):
    workspace = tmp_path / "project"
    other_workspace = tmp_path / "other-project"
    workspace.mkdir()
    other_workspace.mkdir()
    previous_runs = dict(app_module.runs)
    app_module.runs.clear()
    app_module.runs["active-run"] = app_module.RunState(
        id="active-run",
        workspace_key=app_module._workspace_key(workspace),
    )

    try:
        with app_module.runs_lock:
            with pytest.raises(app_module.WorkspaceBusyError, match="already active"):
                app_module._raise_if_workspace_active_locked(
                    app_module._workspace_key(workspace / ".")
                )
            app_module._raise_if_workspace_active_locked(
                app_module._workspace_key(other_workspace)
            )
    finally:
        app_module.runs.clear()
        app_module.runs.update(previous_runs)


def test_web_api_rejects_same_workspace_before_creating_provider_client(tmp_path):
    previous_runs = dict(app_module.runs)
    app_module.runs.clear()
    app_module.runs["active-run"] = app_module.RunState(
        id="active-run",
        workspace_key=app_module._workspace_key(tmp_path),
    )
    runs_dir = tmp_path / "runs"

    try:
        with (
            patch.object(app_module, "RUNS_DIR", runs_dir),
            patch.object(
                app_module,
                "create_client",
                side_effect=AssertionError("Provider must not be created for a busy workspace"),
            ),
            TestClient(app_module.app, base_url="http://127.0.0.1") as http,
        ):
            response = http.post("/api/runs", json={
                "task": "Do not start a competing workspace run",
                "workspace": str(tmp_path),
                "provider": "fake",
                "model": "fake-model",
            })

        assert response.status_code == 409
        assert "already active" in response.json()["detail"]
        assert not runs_dir.exists()
    finally:
        app_module.runs.clear()
        app_module.runs.update(previous_runs)


def test_web_api_rejects_workspace_held_by_another_process_before_provider(tmp_path):
    lease_factory = app_module.WorkspaceLease
    workspace = tmp_path / "project"
    workspace.mkdir()
    lease = app_module.WorkspaceLease(workspace, tmp_path / "locks").acquire()
    runs_dir = tmp_path / "runs"
    try:
        with (
            patch.object(app_module, "RUNS_DIR", runs_dir),
            patch.object(
                app_module,
                "WorkspaceLease",
                side_effect=lambda path: lease_factory(path, tmp_path / "locks"),
            ),
            patch.object(
                app_module,
                "create_client",
                side_effect=AssertionError("Provider must not be created for a locked workspace"),
            ),
            TestClient(app_module.app, base_url="http://127.0.0.1") as http,
        ):
            response = http.post("/api/runs", json={
                "task": "Do not start a competing workspace run",
                "workspace": str(workspace),
                "provider": "fake",
                "model": "fake-model",
            })

        assert response.status_code == 409
        assert "already active" in response.json()["detail"]
        assert not runs_dir.exists()
    finally:
        lease.release()


def test_launch_run_rechecks_workspace_guard_under_reservation_lock(tmp_path):
    if os.name != "nt":
        os.chmod(tmp_path, 0o755)
    previous_runs = dict(app_module.runs)
    app_module.runs.clear()
    app_module.runs["active-run"] = app_module.RunState(
        id="active-run",
        workspace_key=app_module._workspace_key(tmp_path),
    )
    runs_dir = tmp_path / "runs"
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    request = app_module.RunRequest(
        task="Do not create a second run for the same workspace",
        workspace=str(tmp_path),
        provider="fake",
        model="fake-model",
    )

    try:
        with patch.object(app_module, "RUNS_DIR", runs_dir):
            with pytest.raises(app_module.WorkspaceBusyError, match="already active"):
                app_module.launch_run(
                    request,
                    tmp_path,
                    provider,
                    "fake-model",
                    object(),
                    initial_messages=[],
                )

        assert not list(runs_dir.glob("*.json"))
        assert set(app_module.runs) == {"active-run"}
        if os.name != "nt":
            assert stat.S_IMODE(runs_dir.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(runs_dir.stat().st_mode) == 0o700
    finally:
        app_module.runs.clear()
        app_module.runs.update(previous_runs)


def test_launch_run_atomically_acquires_cross_process_workspace_lease(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    locks_dir = tmp_path / "locks"
    held = app_module.WorkspaceLease(workspace, locks_dir).acquire()
    runs_dir = tmp_path / "runs"
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    request = app_module.RunRequest(
        task="Do not create a competing run",
        workspace=str(workspace),
        provider="fake",
        model="fake-model",
    )
    lease_factory = app_module.WorkspaceLease
    try:
        with (
            patch.object(app_module, "RUNS_DIR", runs_dir),
            patch.object(
                app_module,
                "WorkspaceLease",
                side_effect=lambda path: lease_factory(path, locks_dir),
            ),
        ):
            with pytest.raises(app_module.WorkspaceBusyError, match="already active"):
                app_module.launch_run(
                    request,
                    workspace,
                    provider,
                    "fake-model",
                    object(),
                    initial_messages=[],
                )

        assert not list(runs_dir.glob("*.json"))
    finally:
        held.release()


def test_web_start_does_not_persist_credential_bearing_provider_url(tmp_path):
    secret = "url-secret-value"
    runs_dir = tmp_path / "runs"
    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Reject a credential-bearing provider URL",
            "workspace": str(tmp_path),
            "provider": "custom",
            "model": "custom-model",
            "base_url": f"https://provider.example/v1?api_key={secret}",
        })

    assert response.status_code == 400
    assert secret not in response.text
    assert not runs_dir.exists()
