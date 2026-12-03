from fastapi.testclient import TestClient

from mycodex import app as app_module


def test_event_cursor_clamps_future_and_negative_cursors():
    assert app_module._event_cursor("999", 0, 4) == 4
    assert app_module._event_cursor(None, 999, 4) == 4
    assert app_module._event_cursor("-2", 0, 4) == 0
    assert app_module._event_cursor("invalid", 2, 4) == 2


def test_sse_replays_events_after_last_event_id():
    run_id = "b" * 32
    state = app_module.RunState(id=run_id, done=True)
    state.event_log.extend([
        (1, {"type": "run.started"}),
        (2, {"type": "approval.requested", "tool_call_id": "edit-1"}),
        (3, {"type": "stream.closed"}),
    ])
    state.next_event_id = 4
    app_module.runs[run_id] = state

    try:
        with TestClient(app_module.app, base_url="http://127.0.0.1") as http:
            response = http.get(
                f"/api/runs/{run_id}/events",
                headers={"Last-Event-ID": "1"},
            )

        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-accel-buffering"] == "no"
        assert "id: 1\ndata:" not in response.text
        assert "id: 2\ndata: {\"type\": \"approval.requested\"" in response.text
        assert "id: 3\ndata: {\"type\": \"stream.closed\"}" in response.text
    finally:
        app_module.runs.pop(run_id, None)


def test_sse_reports_when_requested_cursor_predates_retained_log():
    run_id = "c" * 32
    state = app_module.RunState(id=run_id, done=True)
    state.event_log.extend((index, {"type": "tool.finished", "index": index}) for index in range(3, 503))
    state.next_event_id = 503
    app_module.runs[run_id] = state

    try:
        with TestClient(app_module.app, base_url="http://127.0.0.1") as http:
            response = http.get(f"/api/runs/{run_id}/events?after=0")

        assert response.status_code == 200
        assert '"type": "stream.gap"' in response.text
        assert "id: 3\ndata:" in response.text
        assert "id: 502\ndata:" in response.text
    finally:
        app_module.runs.pop(run_id, None)


def test_resuming_active_run_replays_from_pending_approval():
    run_id = "d" * 32
    state = app_module.RunState(id=run_id)
    state.approvals["tool-1"] = app_module.Approval()
    state.event_log.extend([
        (1, {"type": "run.started"}),
        (2, {"type": "approval.requested", "tool_call_id": "tool-1"}),
    ])
    state.next_event_id = 3
    app_module.runs[run_id] = state

    try:
        with TestClient(app_module.app, base_url="http://127.0.0.1") as http:
            response = http.post(f"/api/runs/{run_id}/resume")

        assert response.status_code == 202
        assert response.json()["run_id"] == run_id
        assert response.json()["last_event_id"] == "1"
    finally:
        app_module.runs.pop(run_id, None)


def test_approval_endpoint_rejects_repeated_decisions():
    run_id = "e" * 32
    approval = app_module.Approval()
    approval.approved = True
    approval.event.set()
    state = app_module.RunState(id=run_id)
    state.approvals["tool-2"] = approval
    app_module.runs[run_id] = state

    try:
        with TestClient(app_module.app, base_url="http://127.0.0.1") as http:
            response = http.post(
                f"/api/runs/{run_id}/approvals/tool-2",
                json={"approved": False},
            )

        assert response.status_code == 409
        assert approval.approved is True
    finally:
        app_module.runs.pop(run_id, None)
