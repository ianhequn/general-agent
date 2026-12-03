"""Exercise provider adapters through their real SDK HTTP serialization."""

import json

import httpx
import pytest
from openai import OpenAI

from mycodex.agent import query_model
from mycodex.providers import (
    AnthropicAdapter,
    GeminiAdapter,
    OpenAIResponsesAdapter,
)
from mycodex.tools import TOOL_SCHEMAS


def _sse(events):
    frames = []
    for event in events:
        name = event.get("type") or event.get("event_type", "message")
        frames.extend((f"event: {name}", f"data: {json.dumps(event)}", ""))
    return ("\n".join(frames) + "\n").encode("utf-8")


def _tool_call(name="finish_task", arguments=None):
    return {
        "type": "function_call",
        "id": "fc_123",
        "call_id": "call_123",
        "name": name,
        "arguments": json.dumps(arguments or {"summary": "done"}),
        "status": "completed",
    }


def test_openai_responses_sdk_wire_contract():
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path == "/v1/responses"
        return httpx.Response(200, json={
            "id": "resp_123",
            "object": "response",
            "created_at": 1,
            "status": "completed",
            "error": None,
            "incomplete_details": None,
            "instructions": None,
            "max_output_tokens": None,
            "model": "gpt-test",
            "output": [_tool_call()],
            "parallel_tool_calls": False,
            "previous_response_id": None,
            "reasoning": {"effort": None, "summary": None},
            "store": False,
            "temperature": None,
            "text": {"format": {"type": "text"}},
            "tool_choice": "auto",
            "tools": [],
            "top_p": None,
            "truncation": "disabled",
            "usage": {"input_tokens": 9, "output_tokens": 4, "total_tokens": 13},
            "metadata": {},
        })

    sdk = OpenAI(
        api_key="test-key",
        base_url="http://provider.test/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        max_retries=0,
    )
    adapter = OpenAIResponsesAdapter(sdk)
    normalized = adapter.query_model(
        "gpt-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS
    )

    request_body = json.loads(requests[0].content)
    assert requests[0].headers["authorization"] == "Bearer test-key"
    assert request_body["store"] is False
    assert request_body["tool_choice"] == "auto"
    assert request_body["tools"][0]["type"] == "function"
    assert normalized.tool_calls[0].id == "call_123"
    assert normalized.tool_calls[0].function.name == "finish_task"
    assert normalized.usage["total_tokens"] == 13
    sdk.close()


def test_openai_responses_sdk_stream_wire_contract():
    requests = []
    completed = {
        "id": "resp_stream_123",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "max_output_tokens": None,
        "model": "gpt-test",
        "output": [{
            "id": "msg_123",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{
                "type": "output_text", "text": "Ready.", "annotations": [], "logprobs": [],
            }],
        }],
        "parallel_tool_calls": False,
        "previous_response_id": None,
        "reasoning": {"effort": None, "summary": None},
        "store": False,
        "temperature": None,
        "text": {"format": {"type": "text"}},
        "tool_choice": "auto",
        "tools": [],
        "top_p": None,
        "truncation": "disabled",
        "usage": {"input_tokens": 9, "output_tokens": 4, "total_tokens": 13},
        "metadata": {},
    }

    def handle(request):
        requests.append(request)
        assert request.url.path == "/v1/responses"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse([
            {
                "type": "response.output_text.delta",
                "content_index": 0,
                "delta": "Ready.",
                "item_id": "msg_123",
                "output_index": 0,
                "sequence_number": 1,
            },
            {"type": "response.completed", "sequence_number": 2, "response": completed},
        ]))

    sdk = OpenAI(
        api_key="test-key",
        base_url="http://provider.test/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        max_retries=0,
    )
    adapter = OpenAIResponsesAdapter(sdk)
    deltas = []
    active_streams = []
    message = adapter.query_model_stream(
        "gpt-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS,
        deltas.append, on_stream_open=active_streams.append,
    )

    assert json.loads(requests[0].content)["stream"] is True
    assert deltas == ["Ready."]
    assert message.content == "Ready."
    assert message.usage["total_tokens"] == 13
    assert callable(active_streams[0].close)
    sdk.close()


def test_openai_compatible_chat_completions_wire_contract():
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={
            "id": "chatcmpl_123",
            "object": "chat.completion",
            "created": 1,
            "model": "compatible-test",
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_123",
                        "type": "function",
                        "function": {
                            "name": "finish_task",
                            "arguments": '{"summary":"done"}',
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {
                "prompt_tokens": 9,
                "completion_tokens": 4,
                "total_tokens": 13,
            },
        })

    sdk = OpenAI(
        api_key="test-key",
        base_url="http://provider.test/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        max_retries=0,
    )
    sdk.chat.completions.create(
        model="compatible-test",
        messages=[{"role": "user", "content": "finish"}],
        tools=TOOL_SCHEMAS,
        tool_choice="auto",
    )

    request_body = json.loads(requests[0].content)
    assert request_body["tool_choice"] == "auto"
    assert request_body["tools"][0]["type"] == "function"
    assert request_body["messages"][0]["role"] == "user"
    sdk.close()


def test_openai_compatible_sdk_stream_wire_contract():
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path == "/v1/chat/completions"
        chunks = [
            {
                "id": "chatcmpl_stream",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "compatible-test",
                "choices": [{"index": 0, "delta": {"content": "Ready."}, "finish_reason": None}],
            },
            {
                "id": "chatcmpl_stream",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "compatible-test",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ]
        content = b"".join(
            f"data: {json.dumps(chunk)}\n\n".encode("utf-8") for chunk in chunks
        ) + b"data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)

    sdk = OpenAI(
        api_key="test-key",
        base_url="http://provider.test/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        max_retries=0,
    )
    deltas = []
    active_streams = []
    message, usage = query_model(
        sdk,
        "compatible-test",
        [{"role": "user", "content": "finish"}],
        on_text_delta=deltas.append,
        on_stream_open=active_streams.append,
    )

    assert json.loads(requests[0].content)["stream"] is True
    assert deltas == ["Ready."]
    assert message.content == "Ready."
    assert message.tool_calls == []
    assert usage is None
    assert callable(active_streams[0].close)
    sdk.close()


def test_anthropic_sdk_wire_contract():
    anthropic = pytest.importorskip("anthropic")
    # New Anthropic SDK releases use httpx2; older releases use httpx.
    try:
        import httpx2 as anthropic_httpx
    except ImportError:
        anthropic_httpx = httpx
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path == "/v1/messages"
        return anthropic_httpx.Response(200, json={
            "id": "msg_123",
            "type": "message",
            "role": "assistant",
            "model": "claude-test",
            "content": [{
                "type": "tool_use",
                "id": "toolu_123",
                "name": "finish_task",
                "input": {"summary": "done"},
            }],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 9, "output_tokens": 4},
        })

    sdk = anthropic.Anthropic(
        api_key="test-key",
        base_url="http://provider.test",
        http_client=anthropic_httpx.Client(
            transport=anthropic_httpx.MockTransport(handle)
        ),
        max_retries=0,
    )
    adapter = AnthropicAdapter(sdk)
    normalized = adapter.query_model(
        "claude-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS
    )

    request_body = json.loads(requests[0].content)
    assert requests[0].headers["anthropic-version"]
    assert request_body["tool_choice"]["type"] == "auto"
    assert request_body["tools"][0]["input_schema"]["type"] == "object"
    assert normalized.tool_calls[0].id == "toolu_123"
    assert normalized.tool_calls[0].function.name == "finish_task"
    sdk.close()


def test_anthropic_sdk_stream_wire_contract():
    anthropic = pytest.importorskip("anthropic")
    try:
        import httpx2 as anthropic_httpx
    except ImportError:
        anthropic_httpx = httpx
    requests = []
    events = [
        {"type": "message_start", "message": {
            "id": "msg_stream", "type": "message", "role": "assistant",
            "model": "claude-test", "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": {"input_tokens": 9, "output_tokens": 1},
        }},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": "Ready."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "id": "toolu_stream", "name": "finish_task", "input": {}}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": '{"summary":"done"}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
         "usage": {"output_tokens": 4}},
        {"type": "message_stop"},
    ]

    def handle(request):
        requests.append(request)
        assert request.url.path == "/v1/messages"
        return anthropic_httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse(events)
        )

    sdk = anthropic.Anthropic(
        api_key="test-key",
        base_url="http://provider.test",
        http_client=anthropic_httpx.Client(
            transport=anthropic_httpx.MockTransport(handle)
        ),
        max_retries=0,
    )
    adapter = AnthropicAdapter(sdk)
    deltas = []
    active_streams = []
    message = adapter.query_model_stream(
        "claude-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS,
        deltas.append, on_stream_open=active_streams.append,
    )

    assert json.loads(requests[0].content)["stream"] is True
    assert deltas == ["Ready."]
    assert message.content == "Ready."
    assert message.tool_calls[0].id == "toolu_stream"
    assert json.loads(message.tool_calls[0].function.arguments) == {"summary": "done"}
    assert message.usage["input_tokens"] == 9
    assert message.usage["output_tokens"] == 4
    assert callable(active_streams[0].close)
    sdk.close()


def test_gemini_sdk_wire_contract():
    genai = pytest.importorskip("google.genai")
    from google.genai.types import HttpOptions

    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path.endswith("/interactions")
        return httpx.Response(200, json={
            "id": "interaction_123",
            "object": "interaction",
            "status": "completed",
            "model": "gemini-test",
            "steps": [{
                "type": "function_call",
                "id": "call_123",
                "name": "finish_task",
                "arguments": {"summary": "done"},
            }],
            "usage": {"total_input_tokens": 9, "total_output_tokens": 4, "total_tokens": 13},
        })

    transport = httpx.MockTransport(handle)
    http_client = httpx.Client(transport=transport)
    sdk = genai.Client(
        api_key="test-key",
        http_options=HttpOptions(
            base_url="http://provider.test",
            httpx_client=http_client,
            api_version="v1beta",
        ),
    )
    adapter = GeminiAdapter(sdk)
    normalized = adapter.query_model(
        "gemini-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS
    )

    request_body = json.loads(requests[0].content)
    assert request_body["store"] is False
    assert request_body["tools"][0]["type"] == "function"
    assert normalized.tool_calls[0].id == "call_123"
    assert normalized.tool_calls[0].function.name == "finish_task"
    sdk.close()


def test_gemini_sdk_stream_wire_contract():
    genai = pytest.importorskip("google.genai")
    from google.genai.types import HttpOptions

    requests = []
    events = [
        {"event_type": "interaction.created", "interaction": {"id": "int_stream", "status": "in_progress"}},
        {"event_type": "step.start", "index": 0,
         "step": {"type": "model_output", "id": "step_text", "content": []}},
        {"event_type": "step.delta", "index": 0,
         "delta": {"type": "text", "text": "Ready."}},
        {"event_type": "step.start", "index": 1,
         "step": {"type": "function_call", "id": "call_stream", "name": "finish_task", "arguments": {}}},
        {"event_type": "step.delta", "index": 1,
         "delta": {"type": "arguments_delta", "arguments": '{"summary":"done"}'}},
        {"event_type": "interaction.completed", "interaction": {
            "id": "int_stream", "status": "requires_action", "model": "gemini-test",
            "steps": [
                {"type": "model_output", "id": "step_text", "content": [{"type": "text", "text": "Ready."}]},
                {"type": "function_call", "id": "call_stream", "name": "finish_task", "arguments": {"summary": "done"}},
            ],
            "usage": {"total_input_tokens": 9, "total_output_tokens": 4, "total_tokens": 13},
        }},
    ]

    def handle(request):
        requests.append(request)
        assert request.url.path.endswith("/interactions")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse(events))

    sdk = genai.Client(
        api_key="test-key",
        http_options=HttpOptions(
            base_url="http://provider.test",
            httpx_client=httpx.Client(transport=httpx.MockTransport(handle)),
            api_version="v1beta",
        ),
    )
    adapter = GeminiAdapter(sdk)
    deltas = []
    active_streams = []
    message = adapter.query_model_stream(
        "gemini-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS,
        deltas.append, on_stream_open=active_streams.append,
    )

    request_body = json.loads(requests[0].content)
    assert request_body["stream"] is True
    assert request_body["store"] is False
    assert deltas == ["Ready."]
    assert message.content == "Ready."
    assert message.tool_calls[0].id == "call_stream"
    assert json.loads(message.tool_calls[0].function.arguments) == {"summary": "done"}
    assert message.usage["total_tokens"] == 13
    assert callable(active_streams[0].close)
    sdk.close()


def test_gemini_transient_http_error_is_not_retried():
    genai = pytest.importorskip("google.genai")
    from google.genai.types import HttpOptions, HttpRetryOptions

    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(503, json={
            "error": {"code": 503, "message": "temporary outage", "status": "UNAVAILABLE"}
        })

    sdk = genai.Client(
        api_key="test-key",
        http_options=HttpOptions(
            base_url="http://provider.test",
            api_version="v1beta",
            httpx_client=httpx.Client(transport=httpx.MockTransport(handle)),
            retry_options=HttpRetryOptions(attempts=1),
        ),
    )
    adapter = GeminiAdapter(sdk)
    with pytest.raises(Exception):
        adapter.query_model(
            "gemini-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS
        )

    assert len(requests) == 1
    sdk.close()
