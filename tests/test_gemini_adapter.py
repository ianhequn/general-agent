import json
import builtins
from pathlib import Path
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from mycodex import app as app_module
from mycodex.agent import run_agent
from mycodex.providers import GeminiAdapter, ProviderConfig, create_client
from mycodex.sandbox import DockerSandbox
from mycodex.tools import TOOL_SCHEMAS


class FakeInteractions:
    def __init__(self, responses, usages=None):
        self.responses = list(responses)
        self.usages = list(usages or [None] * len(responses))
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return type("Interaction", (), {
            "steps": self.responses.pop(0),
            "usage": self.usages.pop(0),
        })()


class FakeGeminiClient:
    def __init__(self, responses, usages=None):
        self.interactions = FakeInteractions(responses, usages)


def test_gemini_call_normalizes_and_retains_native_steps():
    native_steps = [
        {"type": "thought", "content": [{"type": "text", "text": "Inspect task"}]},
        {
            "type": "function_call",
            "id": "call-1",
            "name": "read_file",
            "arguments": {"path": "src/main.py"},
        },
    ]
    client = FakeGeminiClient([native_steps])
    adapter = GeminiAdapter(client)

    result = adapter.query_model(
        "gemini-test",
        [
            {"role": "system", "content": "Agent rules"},
            {"role": "user", "content": "Inspect the source"},
        ],
        TOOL_SCHEMAS,
    )

    request = client.interactions.requests[0]
    assert request["store"] is False
    assert request["timeout"] == 120.0
    assert request["system_instruction"] == "Agent rules"
    assert request["input"] == [{
        "type": "user_input",
        "content": [{"type": "text", "text": "Inspect the source"}],
    }]
    assert request["tools"][0]["type"] == "function"
    assert result.tool_calls[0].id == "call-1"
    assert result.tool_calls[0].function.name == "read_file"
    assert result.model_dump()["provider_data"]["gemini_steps"] == native_steps


def test_gemini_usage_is_normalized_from_interaction_totals():
    adapter = GeminiAdapter(FakeGeminiClient(
        [[{"type": "model_output", "content": []}]],
        [{"total_input_tokens": 70, "total_output_tokens": 12, "total_tokens": 82}],
    ))

    result = adapter.query_model("gemini-test", [], TOOL_SCHEMAS)

    assert result.usage == {"input_tokens": 70, "output_tokens": 12, "total_tokens": 82}


def test_gemini_stateless_history_replays_native_steps_and_function_result():
    first_steps = [
        {"type": "thought", "signature": "opaque-signature", "content": []},
        {
            "type": "function_call",
            "id": "call-1",
            "name": "read_file",
            "arguments": {"path": "src/main.py"},
        },
    ]
    client = FakeGeminiClient([first_steps, [{
        "type": "model_output",
        "content": [{"type": "text", "text": "Done"}],
    }]])
    adapter = GeminiAdapter(client)
    first = adapter.query_model(
        "gemini-test",
        [{"role": "user", "content": "Inspect"}],
        TOOL_SCHEMAS,
    )
    history = [
        {"role": "user", "content": "Inspect"},
        first.model_dump(),
        {"role": "tool", "tool_call_id": "call-1", "content": "file contents"},
    ]

    second = adapter.query_model("gemini-test", history, TOOL_SCHEMAS)

    replayed = client.interactions.requests[1]["input"]
    assert replayed[1:3] == [
        first_steps[0],
        first_steps[1],
    ]
    assert replayed[3] == {
        "type": "function_result",
        "name": "read_file",
        "call_id": "call-1",
        "result": [{"type": "text", "text": "file contents"}],
    }
    assert second.content == "Done"


def test_gemini_adapter_completes_agent_loop_without_vendor_sdk(tmp_path):
    response = [{
        "type": "function_call",
        "id": "finish-1",
        "name": "finish_task",
        "arguments": {"summary": "All checks passed"},
    }]
    adapter = GeminiAdapter(FakeGeminiClient([response]))

    result = run_agent(
        task="Finish",
        workspace=tmp_path,
        model="gemini-test",
        provider=ProviderConfig("gemini", "", "GEMINI_API_KEY", adapter="gemini-interactions"),
        max_calls=2,
        timeout=1,
        approval_mode="ask",
        sandbox=DockerSandbox(),
        client=adapter,
    )

    assert result["exit_status"] == "project_done"
    assert result["summary"] == "All checks passed"
    assert result["messages"][2]["provider_data"]["gemini_steps"] == response


def test_gemini_api_key_is_checked_before_optional_sdk_import():
    with patch.dict("os.environ", {"GEMINI_API_KEY": ""}):
        try:
            create_client("gemini")
        except ValueError as exc:
            assert "GEMINI_API_KEY" in str(exc)
        else:
            raise AssertionError("Missing API key should be rejected")


def test_missing_gemini_sdk_has_an_install_hint():
    original_import = builtins.__import__

    def import_without_gemini(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "google" and "genai" in fromlist:
            raise ImportError("simulated missing google.genai")
        return original_import(name, globals, locals, fromlist, level)

    with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}), patch(
        "builtins.__import__", side_effect=import_without_gemini
    ):
        try:
            create_client("gemini")
        except ValueError as exc:
            assert "pip install 'mycodex-agent[gemini]'" in str(exc)
        else:
            raise AssertionError("Missing optional Gemini SDK should be rejected")


def test_gemini_client_disables_sdk_retries():
    genai = pytest.importorskip("google.genai")
    with (
        patch.dict("os.environ", {
            "GEMINI_API_KEY": "test-key",
            "MYCODEX_API_TIMEOUT_SECONDS": "7.5",
        }),
        patch.object(genai, "Client") as client_factory,
    ):
        client, _provider = create_client("gemini")

    retry_options = client_factory.call_args.kwargs["http_options"].retry_options
    assert retry_options.attempts == 1
    assert client.request_timeout == 7.5


def test_resumed_gemini_run_replays_saved_native_steps(tmp_path):
    run_id = "a" * 32
    native_steps = [
        {"type": "thought", "signature": "resume-signature", "content": []},
        {
            "type": "function_call",
            "id": "read-1",
            "name": "read_file",
            "arguments": {"path": "main.py"},
        },
    ]
    record = {
        "run_id": run_id,
        "task": "Inspect source",
        "workspace": str(tmp_path),
        "provider": "gemini",
        "model": "gemini-test",
        "api_calls": 1,
        "exit_status": "api_error",
        "config": {"provider": "gemini", "model": "gemini-test"},
        "messages": [
            {"role": "system", "content": "Agent rules"},
            {"role": "user", "content": "Inspect source"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "read-1",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path": "main.py"}',
                    },
                }],
                "provider_data": {"gemini_steps": native_steps},
            },
            {"role": "tool", "tool_call_id": "read-1", "content": "source"},
        ],
    }
    response = [{
        "type": "function_call",
        "id": "finish-1",
        "name": "finish_task",
        "arguments": {"summary": "Resumed successfully"},
    }]
    adapter = GeminiAdapter(FakeGeminiClient([response]))
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    (runs_dir / f"{run_id}.json").write_text(json.dumps(record), encoding="utf-8")

    with (
        patch.object(app_module, "RUNS_DIR", runs_dir),
        patch.object(
            app_module,
            "create_client",
            return_value=(adapter, ProviderConfig("gemini", "", "GEMINI_API_KEY", adapter="gemini-interactions")),
        ),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        resumed = http.post(f"/api/runs/{run_id}/resume")
        assert resumed.status_code == 202
        resumed_id = resumed.json()["run_id"]
        state = app_module.runs[resumed_id]
        deadline = time.monotonic() + 5
        while not state.done and time.monotonic() < deadline:
            time.sleep(0.01)

        assert state.done
        request_steps = adapter.client.interactions.requests[0]["input"]
        assert request_steps[1:3] == native_steps
        assert request_steps[3] == {
            "type": "function_result",
            "name": "read_file",
            "call_id": "read-1",
            "result": [{"type": "text", "text": "source"}],
        }
        assert request_steps[4]["type"] == "user_input"
        assert state.result["exit_status"] == "project_done"
        assert state.result["summary"] == "Resumed successfully"
        saved_child = json.loads(
            (runs_dir / f"{resumed_id}.json").read_text(encoding="utf-8")
        )
        assert saved_child["messages"][2]["provider_data"]["gemini_steps"] == native_steps
        assert "messages" not in state.result
        app_module.runs.pop(resumed_id, None)
