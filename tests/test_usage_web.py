import json
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from mycodex import app as app_module
from mycodex.providers import NormalizedMessage, ProviderConfig


def test_start_run_rejects_blank_or_invalid_workspace_before_provider_creation(tmp_path):
    runs_dir = tmp_path / "runs"
    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", side_effect=AssertionError("provider must not be created")),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        for workspace, expected_status in (("", 422), ("   ", 422), ("\0", 400)):
            response = http.post("/api/runs", json={
                "task": "Do not start without a workspace",
                "workspace": workspace,
                "provider": "deepseek",
            })
            assert response.status_code == expected_status
        invalid_key_env = http.post("/api/runs", json={
            "task": "Reject malformed credential configuration",
            "workspace": str(tmp_path),
            "provider": "deepseek",
            "api_key_env": "KEY=value",
        })
        assert invalid_key_env.status_code == 422
        blank_task = http.post("/api/runs", json={
            "task": " \t ",
            "workspace": str(tmp_path),
            "provider": "deepseek",
        })
        assert blank_task.status_code == 422

    assert not runs_dir.exists()


class UsageClient:
    def query_model(self, *_args):
        return NormalizedMessage(
            None,
            [{
                "id": "finish-usage",
                "function": {
                    "name": "finish_task",
                    "arguments": '{"summary":"usage captured"}',
                },
            }],
            usage={"input_tokens": 18, "output_tokens": 4, "total_tokens": 22},
        )


def test_web_run_persists_usage_and_emits_live_usage_event(tmp_path):
    runs_dir = tmp_path / "runs"
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(app_module, "create_client", return_value=(UsageClient(), provider)),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post("/api/runs", json={
            "task": "Finish with usage",
            "workspace": str(tmp_path),
            "provider": "fake",
            "model": "fake-model",
        })
        assert response.status_code == 202
        run_id = response.json()["run_id"]
        state = app_module.runs[run_id]
        deadline = time.monotonic() + 5
        while not state.done and time.monotonic() < deadline:
            time.sleep(0.01)
        assert state.done

        trajectory = json.loads((runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))
        event_stream = http.get(f"/api/runs/{run_id}/events")

        assert trajectory["usage"]["reported_requests"] == 1
        assert trajectory["usage"]["input_tokens"] == 18
        assert trajectory["messages"][2]["usage"]["total_tokens"] == 22
        assert '"type": "model.usage"' in event_stream.text
        assert '"input_tokens": 18' in event_stream.text
        assert '"type": "run.finished"' in event_stream.text
        app_module.runs.pop(run_id, None)
