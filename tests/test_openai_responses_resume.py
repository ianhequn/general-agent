import json
import time

from fastapi.testclient import TestClient

from mycodex import app as app_module
from mycodex.providers import OpenAIResponsesAdapter, ProviderConfig


class FakeResponsesAPI:
    def __init__(self, output):
        self.output = output
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return type("Response", (), {"output": self.output})()


def test_http_resume_replays_openai_native_items_and_finishes(tmp_path, monkeypatch):
    original_run_id = "b" * 32
    native_items = [
        {"type": "reasoning", "id": "rs_resume", "encrypted_content": "opaque"},
        {
            "type": "function_call",
            "id": "fc_read",
            "call_id": "call_read",
            "name": "read_file",
            "arguments": '{"path":"main.py"}',
        },
    ]
    record = {
        "run_id": original_run_id,
        "task": "Inspect the module",
        "workspace": str(tmp_path),
        "provider": "openai",
        "model": "gpt-6.2-sol",
        "api_calls": 1,
        "exit_status": "api_error",
        "config": {
            "provider": "openai",
            "model": "gpt-6.2-sol",
            "base_url": "https://api.openai.com/v1",
            "api_key_env": "OPENAI_API_KEY",
            "sandbox_image": "python:3.12-slim",
            "sandbox_network": False,
        },
        "messages": [
            {"role": "system", "content": "Agent rules"},
            {"role": "user", "content": "Inspect the module"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_read",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path": "main.py"}',
                    },
                }],
                "provider_data": {"openai_items": native_items},
            },
            {"role": "tool", "tool_call_id": "call_read", "content": '{"ok":true}'},
        ],
    }
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    (runs_dir / f"{original_run_id}.json").write_text(
        json.dumps(record), encoding="utf-8"
    )
    finish_item = {
        "type": "function_call",
        "id": "fc_finish",
        "call_id": "call_finish",
        "name": "finish_task",
        "arguments": '{"summary":"Resumed OpenAI Responses run"}',
    }
    client = FakeResponsesAPI([finish_item])
    adapter = OpenAIResponsesAdapter(type("Client", (), {"responses": client})())
    provider = ProviderConfig(
        "openai",
        "https://api.openai.com/v1",
        "OPENAI_API_KEY",
        "gpt-6.2-sol",
        "openai-responses",
    )
    monkeypatch.setattr(app_module, "RUNS_DIR", runs_dir)
    monkeypatch.setattr(app_module, "create_client", lambda *_args, **_kwargs: (adapter, provider))

    with TestClient(app_module.app, base_url="http://127.0.0.1") as http:
        response = http.post(f"/api/runs/{original_run_id}/resume")
        assert response.status_code == 202
        resumed_id = response.json()["run_id"]
        state = app_module.runs[resumed_id]
        deadline = time.monotonic() + 5
        while not state.done and time.monotonic() < deadline:
            time.sleep(0.01)

        try:
            assert state.done
            assert state.result["exit_status"] == "project_done"
            assert state.result["summary"] == "Resumed OpenAI Responses run"
            assert client.requests[0]["input"] == [
                {"role": "system", "content": "Agent rules"},
                {"role": "user", "content": "Inspect the module"},
                *native_items,
                {
                    "type": "function_call_output",
                    "call_id": "call_read",
                    "output": '{"ok":true}',
                },
                {
                    "role": "user",
                    "content": "Continue from the saved conversation. Re-check the current workspace state before acting.",
                },
            ]
            saved = json.loads((runs_dir / f"{resumed_id}.json").read_text(encoding="utf-8"))
            assert saved["exit_status"] == "project_done"
            assert saved["messages"][2]["provider_data"]["openai_items"] == native_items
        finally:
            app_module.runs.pop(resumed_id, None)
