import json

from mycodex import app as app_module
from fastapi.testclient import TestClient


def test_run_history_distinguishes_active_states_from_process_interruption(tmp_path, monkeypatch):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    run_ids = {
        "active": "a" * 32,
        "approval": "b" * 32,
        "interrupted": "c" * 32,
    }
    for label, run_id in run_ids.items():
        (runs_dir / f"{run_id}.json").write_text(
            json.dumps({
                "run_id": run_id,
                "task": label,
                "workspace": str(tmp_path),
                "exit_status": "running",
            }),
            encoding="utf-8",
        )

    active = app_module.RunState(id=run_ids["active"])
    approval = app_module.RunState(id=run_ids["approval"], status="waiting_approval")
    approval.approvals["tool-1"] = app_module.Approval()
    with app_module.runs_lock:
        app_module.runs.update({active.id: active, approval.id: approval})
    monkeypatch.setattr(app_module, "RUNS_DIR", runs_dir)

    try:
        records = {record["task"]: record for record in app_module.list_runs()}
    finally:
        with app_module.runs_lock:
            app_module.runs.pop(active.id, None)
            app_module.runs.pop(approval.id, None)

    assert records["active"]["exit_status"] == "running"
    assert records["approval"]["exit_status"] == "waiting_approval"
    assert records["interrupted"]["exit_status"] == "interrupted"


def test_delete_run_removes_a_saved_terminal_trajectory(tmp_path, monkeypatch):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    run_id = "d" * 32
    path = runs_dir / f"{run_id}.json"
    path.write_text(json.dumps({"run_id": run_id, "exit_status": "project_done"}), encoding="utf-8")
    monkeypatch.setattr(app_module, "RUNS_DIR", runs_dir)

    with TestClient(app_module.app, base_url="http://127.0.0.1") as client:
        deleted = client.delete(f"/api/runs/{run_id}")
        missing = client.get(f"/api/runs/{run_id}")

    assert deleted.status_code == 200
    assert deleted.json() == {
        "deleted": True,
        "deleted_runs": 1,
        "deleted_run_ids": [run_id],
    }
    assert missing.status_code == 404
    assert not path.exists()


def test_delete_run_rejects_an_active_session(tmp_path, monkeypatch):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    run_id = "e" * 32
    path = runs_dir / f"{run_id}.json"
    path.write_text(json.dumps({"run_id": run_id, "exit_status": "running"}), encoding="utf-8")
    state = app_module.RunState(id=run_id)
    monkeypatch.setattr(app_module, "RUNS_DIR", runs_dir)
    with app_module.runs_lock:
        app_module.runs[run_id] = state

    try:
        with TestClient(app_module.app, base_url="http://127.0.0.1") as client:
            response = client.delete(f"/api/runs/{run_id}")
    finally:
        with app_module.runs_lock:
            app_module.runs.pop(run_id, None)

    assert response.status_code == 409
    assert "active run" in response.json()["detail"]
    assert path.is_file()


def test_delete_run_removes_its_resume_chain_and_rejects_active_children(tmp_path, monkeypatch):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    parent_id = "f" * 32
    child_id = "a" * 32
    parent_path = runs_dir / f"{parent_id}.json"
    child_path = runs_dir / f"{child_id}.json"
    parent_path.write_text(json.dumps({
        "run_id": parent_id,
        "exit_status": "call_limit",
        "resumed_by": child_id,
    }), encoding="utf-8")
    child_path.write_text(json.dumps({
        "run_id": child_id,
        "exit_status": "running",
        "parent_run_id": parent_id,
    }), encoding="utf-8")
    state = app_module.RunState(id=child_id)
    monkeypatch.setattr(app_module, "RUNS_DIR", runs_dir)
    with app_module.runs_lock:
        app_module.runs[child_id] = state

    try:
        with TestClient(app_module.app, base_url="http://127.0.0.1") as client:
            active_response = client.delete(f"/api/runs/{parent_id}")
            assert active_response.status_code == 409
            assert parent_path.is_file() and child_path.is_file()

            with state.lock:
                state.done = True
            deleted = client.delete(f"/api/runs/{parent_id}")
    finally:
        with app_module.runs_lock:
            app_module.runs.pop(child_id, None)

    assert deleted.status_code == 200
    assert deleted.json() == {
        "deleted": True,
        "deleted_runs": 2,
        "deleted_run_ids": sorted([parent_id, child_id]),
    }
    assert not parent_path.exists() and not child_path.exists()
