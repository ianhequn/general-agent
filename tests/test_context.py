import json
from pathlib import Path

from mycodex.agent import run_agent
from mycodex.context import MAX_CONTEXT_TOOL_RESULT_BYTES, project_context
from mycodex.providers import NormalizedMessage, ProviderConfig
from mycodex.sandbox import DockerSandbox


def make_history(turns=10, result_chars=20_000, tools_per_turn=1):
    messages = [
        {"role": "system", "content": "System rules stay intact."},
        {"role": "user", "content": "Original task stays intact."},
    ]
    for index in range(turns):
        calls = []
        for tool_index in range(tools_per_turn):
            call_id = f"call-{index}-{tool_index}"
            calls.append({
                "id": call_id,
                "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": f"file-{index}-{tool_index}.py"})},
            })
        messages.append({"role": "assistant", "content": None, "tool_calls": calls})
        messages.extend({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": json.dumps({"ok": True, "path": call["function"]["arguments"], "content": "x" * result_chars}),
            } for call in calls)
    return messages


def test_context_projection_summarizes_old_turns_and_keeps_complete_recent_tool_cycles():
    source = make_history()
    original = json.dumps(source, ensure_ascii=False)
    projected = project_context(source)

    assert projected.changed
    assert projected.removed_assistant_turns == 4
    assert projected.removed_messages == 8
    assert projected.projected_bytes < projected.source_bytes
    assert source == json.loads(original)  # projection never mutates the saved transcript
    assert projected.messages[0]["content"] == "System rules stay intact."
    task = projected.messages[1]["content"]
    assert task.startswith("Original task stays intact.")
    assert "Earlier conversation summary" in task
    assert "file-3-0.py" in task

    assistant_call_ids = {
        call["id"]
        for message in projected.messages
        if message.get("role") == "assistant"
        for call in message.get("tool_calls", [])
    }
    tool_call_ids = {
        message["tool_call_id"]
        for message in projected.messages
        if message.get("role") == "tool"
    }
    assert assistant_call_ids == tool_call_ids == {f"call-{index}-0" for index in range(4, 10)}
    assert all(
        len(message["content"].encode("utf-8")) <= MAX_CONTEXT_TOOL_RESULT_BYTES
        for message in projected.messages
        if message.get("role") == "tool"
    )


def test_context_projection_clips_large_tool_results_as_valid_json():
    source = make_history(turns=1, result_chars=100_000)
    projected = project_context(source)

    assert projected.clipped_tool_messages == 1
    result = json.loads(next(item["content"] for item in projected.messages if item["role"] == "tool"))
    assert result["ok"] is True
    assert "_context_note" in result
    assert len(source[-1]["content"]) > len(projected.messages[-1]["content"])


def test_context_projection_omits_large_tool_call_cycle_and_native_duplicate():
    arguments = json.dumps({"path": "large.txt", "content": "x" * 100_000})
    source = [
        {"role": "system", "content": "Keep system rules."},
        {"role": "user", "content": "Create large.txt."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "write-1",
                "type": "function",
                "function": {"name": "write_file", "arguments": arguments},
            }],
            "provider_data": {"openai_items": [{
                "type": "function_call",
                "call_id": "write-1",
                "name": "write_file",
                "arguments": arguments,
            }]},
        },
        {"role": "tool", "tool_call_id": "write-1", "content": '{"ok":true,"path":"large.txt","bytes_written":100000}'},
    ]
    original = json.loads(json.dumps(source))

    projected = project_context(source)

    assert projected.within_limit
    assert projected.omitted_large_tool_turns == 1
    assert projected.removed_messages == 2
    assert projected.removed_assistant_turns == 1
    assert all(message.get("role") != "tool" for message in projected.messages)
    assert all(message.get("role") != "assistant" or not message.get("tool_calls") for message in projected.messages)
    assert "large.txt" in projected.messages[1]["content"]
    assert "Re-check the workspace" in projected.messages[1]["content"]
    assert source == original


def test_context_projection_reports_when_fixed_prompt_cannot_fit():
    projected = project_context(
        [
            {"role": "system", "content": "rule " * 30_000},
            {"role": "user", "content": "small task"},
        ]
    )

    assert not projected.within_limit
    assert projected.projected_bytes > 128 * 1024


def test_context_projection_drops_more_complete_turns_to_fit_the_budget():
    projected = project_context(make_history(turns=10, tools_per_turn=16))

    assert projected.within_limit
    assert projected.removed_assistant_turns > 4
    assistant_ids = {
        call["id"]
        for message in projected.messages
        if message.get("role") == "assistant"
        for call in message.get("tool_calls", [])
    }
    tool_ids = {
        message["tool_call_id"]
        for message in projected.messages
        if message.get("role") == "tool"
    }
    assert assistant_ids == tool_ids


def test_agent_uses_compacted_provider_view_but_keeps_full_trajectory(tmp_path):
    class FakeClient:
        received_messages = None

        def query_model(self, _model, messages, _tools):
            self.received_messages = messages
            return NormalizedMessage(
                None,
                [{
                    "id": "finish-call",
                    "function": {"name": "finish_task", "arguments": '{"summary":"done"}'},
                }],
            )

    client = FakeClient()
    source = make_history()
    events = []
    result = run_agent(
        task="Original task stays intact.",
        workspace=tmp_path,
        model="fake-model",
        provider=ProviderConfig("test", "http://127.0.0.1", "TEST_API_KEY"),
        max_calls=1,
        timeout=1,
        approval_mode="auto",
        sandbox=DockerSandbox(),
        client=client,
        initial_messages=source,
        event_handler=events.append,
    )

    assert result["exit_status"] == "project_done"
    assert result["context_compactions"] == 1
    assert client.received_messages is not None
    assert "Earlier conversation summary" in client.received_messages[1]["content"]
    assert any(
        message.get("tool_call_id") == "call-0-0"
        for message in result["messages"]
        if message.get("role") == "tool"
    )
    compact_event = next(event for event in events if event["type"] == "context.compacted")
    assert compact_event["removed_assistant_turns"] == 4


def test_agent_stops_before_provider_request_when_fixed_context_exceeds_limit(tmp_path):
    class UnexpectedClient:
        def query_model(self, *_args):
            raise AssertionError("Provider must not receive an oversized fixed context")

    result = run_agent(
        task="small task",
        workspace=tmp_path,
        model="fake-model",
        provider=ProviderConfig("test", "http://127.0.0.1", "TEST_API_KEY"),
        max_calls=1,
        timeout=1,
        approval_mode="auto",
        sandbox=DockerSandbox(),
        client=UnexpectedClient(),
        initial_messages=[
            {"role": "system", "content": "rule " * 30_000},
            {"role": "user", "content": "small task"},
        ],
    )

    assert result["exit_status"] == "context_limit"
    assert result["api_calls"] == 0
    assert "128 KiB" in result["error"]
