from pathlib import Path
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import pytest

from mycodex.agent import (
    console_event_handler,
    query_model,
    query_model_cancellable,
    run_agent,
)
from mycodex.providers import (
    AnthropicAdapter,
    GeminiAdapter,
    NormalizedMessage,
    OpenAIResponsesAdapter,
    ProviderConfig,
    api_timeout_seconds,
    normalize_usage,
)
from mycodex.sandbox import DockerSandbox
from mycodex.tools import TOOL_SCHEMAS


class FakeAnthropicMessages:
    def __init__(self, response):
        self.response = response
        self.request = None

    def create(self, **kwargs):
        self.request = kwargs
        return self.response


class FakeAnthropicClient:
    def __init__(self, response):
        self.messages = FakeAnthropicMessages(response)


class FakeResponsesAPI:
    def __init__(self, outputs, usages=None):
        self.outputs = list(outputs)
        self.usages = list(usages or [None] * len(outputs))
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return SimpleNamespace(output=self.outputs.pop(0), usage=self.usages.pop(0))


class FakeOpenAIClient:
    def __init__(self, outputs, usages=None):
        self.responses = FakeResponsesAPI(outputs, usages)


def tool_response(name="finish_task", arguments=None):
    block = SimpleNamespace(
        type="tool_use",
        id="toolu_test",
        name=name,
        input=arguments or {"summary": "complete"},
    )
    return SimpleNamespace(content=[block])


class ProviderAdapterTests(unittest.TestCase):
    def setUp(self):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.workspace = Path(temporary_directory.name)

    def test_assistant_text_is_emitted_before_tool_activity(self):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        workspace = Path(temporary_directory.name)
        events = []

        class ExplainedClient:
            def query_model(self, _model, _messages, _tools):
                return NormalizedMessage(
                    "I checked the task and will now finish it.",
                    [{
                        "id": "finish-with-preface",
                        "function": {
                            "name": "finish_task",
                            "arguments": '{"summary":"complete"}',
                        },
                    }],
                )

        result = run_agent(
            task="Finish the task",
            workspace=workspace,
            model="fake",
            provider=ProviderConfig("fake", "", "FAKE_KEY"),
            max_calls=1,
            timeout=1,
            approval_mode="ask",
            sandbox=DockerSandbox(),
            client=ExplainedClient(),
            require_plan=False,
            event_handler=events.append,
        )

        assistant_index = next(
            index for index, event in enumerate(events)
            if event.get("type") == "assistant.message"
        )
        tool_index = next(
            index for index, event in enumerate(events)
            if event.get("type") == "tool.started"
        )
        self.assertEqual(result["exit_status"], "project_done")
        self.assertEqual(
            events[assistant_index]["content"],
            "I checked the task and will now finish it.",
        )
        self.assertLess(assistant_index, tool_index)

    def test_streamed_assistant_text_precedes_final_message_and_tool_activity(self):
        events = []

        class StreamingClient:
            def query_model_stream(self, _model, _messages, _tools, on_text_delta):
                on_text_delta("I checked ")
                on_text_delta("the task.")
                return NormalizedMessage(
                    "I checked the task.",
                    [{
                        "id": "stream-finish",
                        "function": {
                            "name": "finish_task",
                            "arguments": '{"summary":"complete"}',
                        },
                    }],
                )

        with tempfile.TemporaryDirectory() as directory:
            result = run_agent(
                task="Finish the task",
                workspace=Path(directory),
                model="fake",
                provider=ProviderConfig("fake", "", "FAKE_KEY"),
                max_calls=1,
                timeout=1,
                approval_mode="ask",
                sandbox=DockerSandbox(),
                client=StreamingClient(),
                event_handler=events.append,
            )

        streamed_text = "".join(
            event["text"] for event in events if event.get("type") == "assistant.delta"
        )
        final_index = next(
            index for index, event in enumerate(events)
            if event.get("type") == "assistant.message"
        )
        tool_index = next(
            index for index, event in enumerate(events)
            if event.get("type") == "tool.started"
        )
        self.assertEqual(result["exit_status"], "project_done")
        self.assertEqual(streamed_text, "I checked the task.")
        self.assertLess(
            next(index for index, event in enumerate(events)
                 if event.get("type") == "assistant.delta"),
            final_index,
        )
        self.assertLess(final_index, tool_index)

    def test_openai_compatible_stream_reassembles_text_and_tool_call_deltas(self):
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                content="I checked ", tool_calls=[]
            ))]),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                content="the task.",
                tool_calls=[SimpleNamespace(
                    index=0,
                    id="call_stream",
                    function=SimpleNamespace(name="finish_", arguments='{"sum'),
                )],
            ))]),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                content=None,
                tool_calls=[SimpleNamespace(
                    index=0,
                    id=None,
                    function=SimpleNamespace(name="task", arguments='mary":"done"}'),
                )],
            ))]),
        ]
        sent = {}

        class Completions:
            def create(self, **kwargs):
                sent.update(kwargs)
                return iter(chunks)

        client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
        deltas = []
        message, usage = query_model(
            client,
            "compatible-model",
            [{"role": "user", "content": "finish"}],
            on_text_delta=deltas.append,
        )

        self.assertTrue(sent["stream"])
        self.assertEqual(deltas, ["I checked ", "the task."])
        self.assertEqual(message.content, "I checked the task.")
        self.assertEqual(message.tool_calls[0].id, "call_stream")
        self.assertEqual(message.tool_calls[0].function.name, "finish_task")
        self.assertEqual(json.loads(message.tool_calls[0].function.arguments), {"summary": "done"})
        self.assertIsNone(usage)

    def test_openai_responses_stream_collects_completion_and_usage(self):
        completed = SimpleNamespace(
            output=[
                {"type": "message", "content": [{"type": "output_text", "text": "Ready."}]},
                {
                    "type": "function_call",
                    "id": "fc_stream",
                    "call_id": "call_stream",
                    "name": "finish_task",
                    "arguments": '{"summary":"done"}',
                },
            ],
            usage={"input_tokens": 4, "output_tokens": 2, "total_tokens": 6},
        )
        request = {}
        registered_streams = []

        class EventStream:
            def __iter__(self):
                return iter([
                    SimpleNamespace(type="response.output_text.delta", delta="Ready."),
                    SimpleNamespace(type="response.completed", response=completed),
                ])

            def close(self):
                pass

        class Responses:
            def create(self, **kwargs):
                request.update(kwargs)
                return EventStream()

        adapter = OpenAIResponsesAdapter(SimpleNamespace(responses=Responses()))
        deltas = []
        message = adapter.query_model_stream(
            "gpt-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS,
            deltas.append, on_stream_open=registered_streams.append,
        )

        self.assertTrue(request["stream"])
        self.assertEqual(deltas, ["Ready."])
        self.assertEqual(message.content, "Ready.")
        self.assertEqual(message.tool_calls[0].id, "call_stream")
        self.assertEqual(message.usage["total_tokens"], 6)
        self.assertTrue(callable(registered_streams[0].close))

    def test_anthropic_stream_collects_final_tool_use(self):
        response = SimpleNamespace(
            content=[
                SimpleNamespace(type="text", text="Ready."),
                SimpleNamespace(
                    type="tool_use", id="toolu_stream", name="finish_task",
                    input={"summary": "done"},
                ),
            ],
            usage=SimpleNamespace(input_tokens=4, output_tokens=2),
        )

        class Stream:
            text_stream = iter(["Ready", "."])

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def close(self):
                pass

            def get_final_message(self):
                return response

        class Messages:
            def stream(self, **_kwargs):
                return Stream()

        adapter = AnthropicAdapter(SimpleNamespace(messages=Messages()))
        deltas = []
        registered_streams = []
        message = adapter.query_model_stream(
            "claude-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS,
            deltas.append, on_stream_open=registered_streams.append,
        )

        self.assertEqual(deltas, ["Ready", "."])
        self.assertEqual(message.content, "Ready.")
        self.assertEqual(message.tool_calls[0].id, "toolu_stream")
        self.assertEqual(message.usage["input_tokens"], 4)
        self.assertTrue(callable(registered_streams[0].close))

    def test_gemini_stream_collects_text_function_arguments_and_usage(self):
        events = [
            SimpleNamespace(event_type="step.start", index=0,
                            step={"type": "model_output", "content": []}),
            SimpleNamespace(event_type="step.delta", index=0,
                            delta={"type": "text", "text": "Ready."}),
            SimpleNamespace(event_type="step.start", index=1,
                            step={"type": "function_call", "id": "call_stream",
                                  "name": "finish_task", "arguments": {}}),
            SimpleNamespace(event_type="step.delta", index=1,
                            delta={"type": "arguments_delta", "arguments": '{"summary":'}),
            SimpleNamespace(event_type="step.delta", index=1,
                            delta={"type": "arguments_delta", "arguments": '"done"}'}),
            SimpleNamespace(event_type="interaction.completed",
                            interaction={"status": "requires_action",
                                         "usage": {"total_input_tokens": 4,
                                                   "total_output_tokens": 2,
                                                   "total_tokens": 6}}),
        ]
        request = {}
        registered_streams = []

        class EventStream:
            def __init__(self):
                self.events = iter(events)

            def __iter__(self):
                return self

            def __next__(self):
                return next(self.events)

            def close(self):
                pass

        class Interactions:
            def create(self, **kwargs):
                request.update(kwargs)
                return EventStream()

        adapter = GeminiAdapter(SimpleNamespace(interactions=Interactions()))
        deltas = []
        message = adapter.query_model_stream(
            "gemini-test", [{"role": "user", "content": "finish"}], TOOL_SCHEMAS,
            deltas.append, on_stream_open=registered_streams.append,
        )

        self.assertTrue(request["stream"])
        self.assertEqual(deltas, ["Ready."])
        self.assertEqual(message.content, "Ready.")
        self.assertEqual(message.tool_calls[0].id, "call_stream")
        self.assertEqual(
            json.loads(message.tool_calls[0].function.arguments),
            {"summary": "done"},
        )
        self.assertEqual(message.usage["total_tokens"], 6)
        self.assertEqual(
            message.provider_data["gemini_steps"][1]["arguments"],
            {"summary": "done"},
        )
        self.assertTrue(callable(registered_streams[0].close))

    def test_cancelling_model_request_closes_open_sdk_stream(self):
        stream_started = threading.Event()
        stream_closed = threading.Event()
        iterator_stopped = threading.Event()
        text_received = threading.Event()
        cancel_event = threading.Event()

        class BlockingStream:
            def __iter__(self):
                stream_started.set()
                try:
                    yield SimpleNamespace(choices=[SimpleNamespace(
                        delta=SimpleNamespace(content="Partial reply", tool_calls=[])
                    )])
                    stream_closed.wait(timeout=10)
                finally:
                    iterator_stopped.set()

            def close(self):
                stream_closed.set()

        stream = BlockingStream()
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **_kwargs: stream,
        )))

        def cancel_after_delta():
            self.assertTrue(text_received.wait(timeout=2))
            cancel_event.set()

        canceller = threading.Thread(target=cancel_after_delta)
        canceller.start()
        message, usage, cancelled = query_model_cancellable(
            client,
            "fake-model",
            [{"role": "user", "content": "stop"}],
            cancel_event,
            on_text_delta=lambda _text: text_received.set(),
        )
        canceller.join(timeout=2)

        self.assertTrue(cancelled)
        self.assertIsNone(message)
        self.assertIsNone(usage)
        self.assertTrue(stream_started.is_set())
        self.assertTrue(stream_closed.is_set())
        self.assertTrue(iterator_stopped.wait(timeout=1))

    def test_cancellation_before_stream_registration_closes_it_when_opened(self):
        create_started = threading.Event()
        release_create = threading.Event()
        stream_closed = threading.Event()
        cancel_event = threading.Event()

        class BlockingStream:
            def __iter__(self):
                return iter(())

            def close(self):
                stream_closed.set()

        stream = BlockingStream()

        def create(**_kwargs):
            create_started.set()
            release_create.wait(timeout=3)
            return stream

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=create,
        )))

        def cancel_during_connect():
            self.assertTrue(create_started.wait(timeout=2))
            cancel_event.set()

        canceller = threading.Thread(target=cancel_during_connect)
        canceller.start()
        message, usage, cancelled = query_model_cancellable(
            client,
            "fake-model",
            [{"role": "user", "content": "stop before stream opens"}],
            cancel_event,
            on_text_delta=lambda _text: None,
        )
        canceller.join(timeout=2)
        self.assertTrue(cancelled)
        self.assertIsNone(message)
        self.assertIsNone(usage)

        release_create.set()
        self.assertTrue(stream_closed.wait(timeout=2))

    def test_openai_compatible_usage_is_normalized_and_not_sent_as_history(self):
        sent = {}
        message = SimpleNamespace(role="assistant", content="continue", tool_calls=[])

        class Completions:
            def create(self, **kwargs):
                sent.update(kwargs)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=message)],
                    usage=SimpleNamespace(prompt_tokens=24, completion_tokens=6, total_tokens=30),
                )

        client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
        history = [
            {
                "role": "system",
                "content": "project rules",
                "project_instruction_sources": ["C:/repo/AGENTS.md"],
            },
            {"role": "user", "content": "continue"},
            {
                "role": "assistant",
                "content": "previous",
                "usage": {"input_tokens": 10},
            },
        ]

        reply, usage = query_model(client, "compatible-model", history)

        self.assertIs(reply, message)
        self.assertEqual(usage, {"input_tokens": 24, "output_tokens": 6, "total_tokens": 30})
        self.assertEqual(sent["messages"], [
            {"role": "system", "content": "project rules"},
            {"role": "user", "content": "continue"},
            {"role": "assistant", "content": "previous"},
        ])

    def test_usage_normalization_handles_openai_anthropic_and_gemini_shapes(self):
        self.assertEqual(
            normalize_usage({
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "input_tokens_details": {"cached_tokens": 40},
            }),
            {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120, "cached_input_tokens": 40},
        )
        self.assertEqual(
            normalize_usage({
                "input_tokens": 80,
                "output_tokens": 15,
                "cache_read_input_tokens": 30,
                "cache_creation_input_tokens": 10,
            }),
            {
                "input_tokens": 120,
                "output_tokens": 15,
                "total_tokens": 135,
                "cache_read_input_tokens": 30,
                "cache_creation_input_tokens": 10,
            },
        )
        self.assertEqual(
            normalize_usage({"total_input_tokens": 70, "total_output_tokens": 12, "total_tokens": 82}),
            {"input_tokens": 70, "output_tokens": 12, "total_tokens": 82},
        )

    def test_openai_responses_adapter_retains_normalized_usage(self):
        usage = SimpleNamespace(
            input_tokens=100,
            output_tokens=20,
            total_tokens=120,
            input_tokens_details=SimpleNamespace(cached_tokens=35),
        )
        adapter = OpenAIResponsesAdapter(FakeOpenAIClient([[]], [usage]))

        result = adapter.query_model("gpt-6.2-sol", [], TOOL_SCHEMAS)

        self.assertEqual(result.usage, {
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "cached_input_tokens": 35,
        })

    def test_openai_responses_adapter_normalizes_calls_and_keeps_all_output_items(self):
        output_items = [
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"},
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "finish_task",
                "arguments": '{"summary":"complete"}',
            },
        ]
        client = FakeOpenAIClient([output_items])
        adapter = OpenAIResponsesAdapter(client)
        normalized = adapter.query_model(
            "gpt-6.2-sol",
            [
                {"role": "system", "content": "agent rules"},
                {"role": "user", "content": "finish"},
            ],
            TOOL_SCHEMAS,
        )

        request = client.responses.requests[0]
        self.assertEqual(request["model"], "gpt-6.2-sol")
        self.assertEqual(request["store"], False)
        self.assertEqual(request["tool_choice"], "auto")
        self.assertEqual(request["input"], [
            {"role": "system", "content": "agent rules"},
            {"role": "user", "content": "finish"},
        ])
        self.assertEqual(request["tools"][0]["type"], "function")
        self.assertEqual(request["tools"][0]["strict"], False)
        self.assertEqual(normalized.tool_calls[0].id, "call_1")
        self.assertEqual(normalized.tool_calls[0].function.name, "finish_task")
        self.assertEqual(normalized.model_dump()["provider_data"]["openai_items"], output_items)

    def test_openai_stateless_history_replays_reasoning_calls_and_tool_outputs(self):
        output_items = [
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"},
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "read_file",
                "arguments": '{"path":"main.py"}',
            },
        ]
        adapter = OpenAIResponsesAdapter(FakeOpenAIClient([output_items, []]))
        first = adapter.query_model("gpt-6.2-sol", [{"role": "user", "content": "inspect"}], TOOL_SCHEMAS)
        history = [
            {"role": "user", "content": "inspect"},
            first.model_dump(),
            {"role": "tool", "tool_call_id": "call_1", "content": '{"ok":true}'},
        ]

        adapter.query_model("gpt-6.2-sol", history, TOOL_SCHEMAS)
        replayed = adapter.client.responses.requests[1]["input"]

        self.assertEqual(replayed, [
            {"role": "user", "content": "inspect"},
            *output_items,
            {"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'},
        ])

    def test_openai_responses_adapter_completes_agent_loop_without_live_api(self):
        output = [{
            "type": "function_call",
            "id": "fc_finish",
            "call_id": "call_finish",
            "name": "finish_task",
            "arguments": '{"summary":"OpenAI Responses loop complete"}',
        }]
        adapter = OpenAIResponsesAdapter(FakeOpenAIClient([output]))
        events = []
        result = run_agent(
            task="finish",
            workspace=self.workspace,
            model="gpt-6.2-sol",
            provider=ProviderConfig("openai", "https://api.openai.com/v1", "OPENAI_API_KEY", adapter="openai-responses"),
            max_calls=1,
            timeout=1,
            approval_mode="ask",
            sandbox=DockerSandbox(),
            client=adapter,
            event_handler=events.append,
        )

        self.assertEqual(result["exit_status"], "project_done")
        self.assertEqual(result["summary"], "OpenAI Responses loop complete")
        self.assertEqual(result["usage"]["reported_requests"], 0)
        self.assertEqual(
            next(event for event in events if event["type"] == "run.finished")["usage"]["reported_requests"],
            0,
        )
        self.assertEqual(
            result["messages"][2]["provider_data"]["openai_items"], output
        )

    def test_openai_provider_uses_current_responses_model_defaults(self):
        from mycodex.providers import create_client

        with (
            patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}),
            patch("mycodex.providers.OpenAI", return_value=FakeOpenAIClient([])),
        ):
            client, provider = create_client("openai")

        self.assertIsInstance(client, OpenAIResponsesAdapter)
        self.assertEqual(provider.default_model, "gpt-6.2-sol")
        self.assertEqual(provider.adapter, "openai-responses")

    def test_builtin_provider_accepts_a_custom_api_key_environment_name(self):
        from mycodex.providers import create_client

        with (
            patch.dict("os.environ", {"deepseeekapi": "test-key"}),
            patch("mycodex.providers.OpenAI") as factory,
        ):
            _client, provider = create_client("deepseek", api_key_env="deepseeekapi")

        self.assertEqual(provider.api_key_env, "deepseeekapi")
        self.assertEqual(factory.call_args.kwargs["api_key"], "test-key")

    def test_openai_clients_use_configured_timeout_without_sdk_retries(self):
        from mycodex.providers import create_client

        for provider_name, key_name in (
            ("openai", "OPENAI_API_KEY"),
            ("deepseek", "DEEPSEEK_API_KEY"),
        ):
            with self.subTest(provider=provider_name), patch.dict(
                "os.environ", {key_name: "test-key", "MYCODEX_API_TIMEOUT_SECONDS": "7.5"}
            ), patch("mycodex.providers.OpenAI") as factory:
                create_client(provider_name)

            self.assertEqual(factory.call_args.kwargs["timeout"], 7.5)
            self.assertEqual(factory.call_args.kwargs["max_retries"], 0)

    def test_anthropic_client_uses_configured_timeout_without_sdk_retries(self):
        anthropic = pytest.importorskip("anthropic")
        from mycodex.providers import create_client

        with (
            patch.dict("os.environ", {
                "ANTHROPIC_API_KEY": "test-key",
                "MYCODEX_API_TIMEOUT_SECONDS": "7.5",
            }),
            patch.object(anthropic, "Anthropic") as factory,
        ):
            client, _provider = create_client("anthropic")

        self.assertEqual(factory.call_args.kwargs["timeout"], 7.5)
        self.assertEqual(factory.call_args.kwargs["max_retries"], 0)
        self.assertEqual(client.request_timeout, 7.5)

    def test_provider_base_url_rejects_embedded_credentials_before_client_creation(self):
        from mycodex.providers import create_client

        secret = "must-not-be-persisted"
        invalid_urls = (
            f"https://user:{secret}@provider.example/v1",
            f"https://provider.example/v1?api_key={secret}",
            f"https://provider.example/v1?x-api-key={secret}",
            f"https://provider.example/v1?client-secret={secret}",
            f"https://provider.example/v1?access-token={secret}",
            f"https://provider.example/v1#{secret}",
        )
        with (
            patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}),
            patch("mycodex.providers.OpenAI") as client_factory,
        ):
            for base_url in invalid_urls:
                with self.subTest(base_url=base_url), self.assertRaises(ValueError) as raised:
                    create_client("custom", base_url=base_url)
                self.assertNotIn(secret, str(raised.exception))
            client_factory.assert_not_called()

    def test_api_key_env_rejects_invalid_names_before_environment_lookup(self):
        from mycodex.providers import create_client, validate_api_key_env

        invalid_names = ("", "contains space", "KEY=value", "BAD\0KEY", "K" * 129)
        with (
            patch("mycodex.providers.os.getenv") as get_env,
            patch("mycodex.providers.OpenAI") as client_factory,
        ):
            for name in invalid_names:
                with self.subTest(name=repr(name)), self.assertRaises(ValueError):
                    create_client("custom", base_url="https://provider.example/v1", api_key_env=name)
            get_env.assert_not_called()
            client_factory.assert_not_called()

        validate_api_key_env("MY_PROVIDER_API_KEY")

    def test_provider_base_url_allows_non_secret_query_parameters(self):
        from mycodex.providers import create_client

        base_url = "https://provider.example/v1?api-version=2026-01-01"
        with (
            patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}),
            patch("mycodex.providers.OpenAI") as client_factory,
        ):
            _client, provider = create_client("custom", base_url=base_url)

        self.assertEqual(provider.base_url, base_url)
        self.assertEqual(client_factory.call_args.kwargs["base_url"], base_url)

    def test_api_timeout_setting_has_bounded_default_and_override(self):
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("MYCODEX_API_TIMEOUT_SECONDS", None)
            self.assertEqual(api_timeout_seconds(), 120.0)
        with patch.dict("os.environ", {"MYCODEX_API_TIMEOUT_SECONDS": "2.5"}):
            self.assertEqual(api_timeout_seconds(), 2.5)
        for invalid in ("nan", "inf", "0", "3601", "invalid"):
            with self.subTest(invalid=invalid), patch.dict(
                "os.environ", {"MYCODEX_API_TIMEOUT_SECONDS": invalid}
            ), self.assertRaisesRegex(ValueError, "MYCODEX_API_TIMEOUT_SECONDS"):
                api_timeout_seconds()

    def test_cancelling_during_model_request_returns_before_late_response(self):
        request_started = threading.Event()
        release_response = threading.Event()
        cancel_event = threading.Event()

        class BlockingClient:
            def query_model(self, *_args):
                request_started.set()
                release_response.wait(timeout=3)
                return NormalizedMessage(None, [{
                    "id": "late-finish",
                    "function": {
                        "name": "finish_task",
                        "arguments": '{"summary":"must be ignored"}',
                    },
                }])

        def cancel_then_release():
            self.assertTrue(request_started.wait(timeout=2))
            cancel_event.set()
            time.sleep(0.75)
            release_response.set()

        cancel_thread = threading.Thread(target=cancel_then_release)
        cancel_thread.start()
        started_at = time.monotonic()
        result = run_agent(
            task="cancel during API request",
            workspace=self.workspace,
            model="fake",
            provider=ProviderConfig("fake", "", "FAKE_KEY"),
            max_calls=1,
            timeout=1,
            approval_mode="ask",
            sandbox=object(),
            client=BlockingClient(),
            cancel_event=cancel_event,
        )
        elapsed = time.monotonic() - started_at
        release_response.set()
        cancel_thread.join(timeout=2)

        self.assertEqual(result["exit_status"], "cancelled")
        self.assertEqual(result["api_calls"], 1)
        self.assertIsNone(result["summary"])
        self.assertLess(elapsed, 0.5)

    def test_run_agent_does_not_write_tool_observations_to_process_output(self):
        responses = [
            NormalizedMessage(None, [{
                "id": "read-private",
                "function": {"name": "read_file", "arguments": '{"path":"private.txt"}'},
            }]),
            NormalizedMessage(None, [{
                "id": "finish",
                "function": {"name": "finish_task", "arguments": '{"summary":"done"}'},
            }]),
        ]

        class SequenceClient:
            def query_model(self, *_args):
                return responses.pop(0)

        events = []
        stdout = StringIO()
        stderr = StringIO()
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "private.txt").write_text("workspace observation", encoding="utf-8")
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = run_agent(
                    task="read the file and finish",
                    workspace=workspace,
                    model="fake",
                    provider=ProviderConfig("fake", "", "FAKE_KEY"),
                    max_calls=2,
                    timeout=1,
                    approval_mode="ask",
                    sandbox=object(),
                    client=SequenceClient(),
                    event_handler=events.append,
                )

        self.assertEqual(result["exit_status"], "project_done")
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        self.assertTrue(any(
            event.get("type") == "tool.finished"
            and "workspace observation" in str(event.get("result"))
            for event in events
        ))

    def test_console_event_handler_sends_tool_output_to_stderr(self):
        stdout = StringIO()
        stderr = StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            console_event_handler({
                "type": "tool.finished",
                "name": "read_file",
                "result": {"content": "terminal-only observation"},
            })

        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("terminal-only observation", stderr.getvalue())

    def test_api_errors_redact_provider_api_key_before_trajectory_save(self):
        secret = "fake-provider-key-123"

        class FailingClient:
            def query_model(self, *_args):
                raise RuntimeError(f"request failed with Authorization: {secret}")

        with patch.dict("os.environ", {"FAKE_PROVIDER_KEY": secret}):
            result = run_agent(
                task="fail safely",
                workspace=self.workspace,
                model="fake",
                provider=ProviderConfig("fake", "", "FAKE_PROVIDER_KEY"),
                max_calls=1,
                timeout=1,
                approval_mode="ask",
                sandbox=DockerSandbox(),
                client=FailingClient(),
            )

        self.assertEqual(result["exit_status"], "api_error")
        self.assertEqual(result["api_calls"], 1)
        self.assertNotIn(secret, result["error"])
        self.assertIn("[REDACTED]", result["error"])

    def test_checkpoint_is_written_after_each_tool_result(self):
        responses = [
            NormalizedMessage(None, [
                {
                    "id": "list-a",
                    "function": {"name": "list_files", "arguments": "{}"},
                },
                {
                    "id": "list-b",
                    "function": {"name": "list_files", "arguments": "{}"},
                },
            ]),
            NormalizedMessage(None, [{
                "id": "finish",
                "function": {"name": "finish_task", "arguments": '{"summary":"done"}'},
            }]),
        ]

        class FakeCoreClient:
            def query_model(self, *_args):
                return responses.pop(0)

        checkpoints = []
        result = run_agent(
            task="inspect twice",
            workspace=self.workspace,
            model="fake",
            provider=ProviderConfig("fake", "", "FAKE_KEY"),
            max_calls=2,
            timeout=1,
            approval_mode="ask",
            sandbox=DockerSandbox(),
            client=FakeCoreClient(),
            checkpoint_handler=lambda trajectory: checkpoints.append(trajectory),
        )

        self.assertEqual(result["exit_status"], "project_done")
        self.assertEqual([len(item["messages"]) for item in checkpoints], [5, 5, 5, 7, 7])
        for checkpoint in checkpoints:
            assistant_call_ids = [
                call["id"]
                for message in checkpoint["messages"]
                if message.get("role") == "assistant"
                for call in message.get("tool_calls", [])
            ]
            result_call_ids = [
                message["tool_call_id"]
                for message in checkpoint["messages"]
                if message.get("role") == "tool"
            ]
            self.assertEqual(assistant_call_ids, result_call_ids)

    def test_usage_is_checkpointed_and_accumulates_after_resume(self):
        provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
        first_message = NormalizedMessage(
            None,
            [{"id": "list", "function": {"name": "list_files", "arguments": "{}"}}],
            usage={"input_tokens": 10, "output_tokens": 3, "total_tokens": 13},
        )

        class OneResponseClient:
            def __init__(self, message):
                self.message = message

            def query_model(self, *_args):
                return self.message

        usage_events = []
        first = run_agent(
            task="inspect",
            workspace=self.workspace,
            model="fake",
            provider=provider,
            max_calls=1,
            timeout=1,
            approval_mode="ask",
            sandbox=DockerSandbox(),
            client=OneResponseClient(first_message),
            event_handler=usage_events.append,
        )
        self.assertEqual(first["exit_status"], "call_limit")
        self.assertEqual(first["messages"][2]["usage"]["input_tokens"], 10)
        self.assertEqual(first["usage"]["reported_requests"], 1)
        self.assertEqual(
            next(event for event in usage_events if event["type"] == "model.usage")["totals"]["input_tokens"],
            10,
        )

        resumed_message = NormalizedMessage(
            None,
            [{"id": "finish", "function": {
                "name": "finish_task",
                "arguments": '{"summary":"done"}',
            }}],
            usage={"input_tokens": 8, "output_tokens": 2, "total_tokens": 10},
        )
        resumed = run_agent(
            task="inspect",
            workspace=self.workspace,
            model="fake",
            provider=provider,
            max_calls=2,
            timeout=1,
            approval_mode="ask",
            sandbox=DockerSandbox(),
            client=OneResponseClient(resumed_message),
            initial_messages=first["messages"],
            initial_api_calls=first["api_calls"],
        )

        self.assertEqual(resumed["exit_status"], "project_done")
        self.assertEqual(resumed["usage"]["reported_requests"], 2)
        self.assertEqual(resumed["usage"]["input_tokens"], 18)
        self.assertEqual(resumed["usage"]["output_tokens"], 5)
        self.assertEqual(resumed["usage"]["total_tokens"], 23)

    def test_interrupted_tool_batch_resumes_with_protocol_complete_recovery_results(self):
        provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
        first_response = NormalizedMessage(None, [{
            "id": "command-1",
            "function": {
                "name": "run_command",
                "arguments": '{"command":"touch should-not-run"}',
            },
        }])

        class FirstClient:
            def query_model(self, *_args):
                return first_response

        checkpoints = []

        def simulate_process_interruption(trajectory):
            checkpoints.append(trajectory)
            raise RuntimeError("simulated process interruption")

        class MustNotExecuteSandbox:
            def run(self, *_args, **_kwargs):
                raise AssertionError("The command ran before its recovery checkpoint")

        with self.assertRaisesRegex(RuntimeError, "simulated process interruption"):
            run_agent(
                task="inspect then run",
                workspace=self.workspace,
                model="fake",
                provider=provider,
                max_calls=2,
                timeout=1,
                approval_mode="auto",
                sandbox=MustNotExecuteSandbox(),
                client=FirstClient(),
                checkpoint_handler=simulate_process_interruption,
            )

        interrupted = checkpoints[0]
        placeholder = interrupted["messages"][-1]
        self.assertEqual(placeholder["role"], "tool")
        self.assertEqual(placeholder["tool_call_id"], "command-1")
        self.assertTrue(placeholder["recovery_interrupted"])
        self.assertIn("may or may not have completed", placeholder["content"])

        class ResumeClient:
            received_messages = None

            def query_model(self, _model, messages, _tools):
                self.received_messages = messages
                return NormalizedMessage(None, [{
                    "id": "finish-1",
                    "function": {
                        "name": "finish_task",
                        "arguments": '{"summary":"recovered safely"}',
                    },
                }])

        resume_client = ResumeClient()
        resumed = run_agent(
            task="inspect then run",
            workspace=self.workspace,
            model="fake",
            provider=provider,
            max_calls=2,
            timeout=1,
            approval_mode="auto",
            sandbox=MustNotExecuteSandbox(),
            client=resume_client,
            initial_messages=interrupted["messages"],
            initial_api_calls=interrupted["api_calls"],
        )

        self.assertTrue(any(
            message.get("recovery_interrupted") for message in resume_client.received_messages
        ))
        self.assertEqual(resumed["exit_status"], "project_done")
        self.assertEqual(resumed["tool_calls"], 2)

    def test_anthropic_tool_call_normalizes_to_agent_core_message(self):
        response = tool_response()
        response.usage = SimpleNamespace(
            input_tokens=80,
            output_tokens=15,
            cache_read_input_tokens=30,
            cache_creation_input_tokens=10,
        )
        raw_client = FakeAnthropicClient(response)
        adapter = AnthropicAdapter(raw_client)
        messages = [
            {"role": "system", "content": "system rules"},
            {"role": "user", "content": "finish"},
        ]

        normalized = adapter.query_model("claude-test", messages, TOOL_SCHEMAS)

        self.assertEqual(normalized.tool_calls[0].id, "toolu_test")
        self.assertEqual(normalized.tool_calls[0].function.name, "finish_task")
        self.assertEqual(normalized.usage, {
            "input_tokens": 120,
            "output_tokens": 15,
            "total_tokens": 135,
            "cache_read_input_tokens": 30,
            "cache_creation_input_tokens": 10,
        })
        self.assertEqual(normalized.model_dump()["tool_calls"][0]["function"]["arguments"], '{"summary": "complete"}')
        self.assertEqual(raw_client.messages.request["system"], "system rules")
        self.assertEqual(raw_client.messages.request["tool_choice"]["disable_parallel_tool_use"], True)
        self.assertEqual(raw_client.messages.request["timeout"], 120.0)
        self.assertEqual(raw_client.messages.request["messages"], [{"role": "user", "content": "finish"}])

    def test_canonical_history_translates_tool_use_and_grouped_results(self):
        canonical = [
            {"role": "system", "content": "rules"},
            {"role": "user", "content": "inspect"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-a",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
                    },
                    {
                        "id": "call-b",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"b.py"}'},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "call-a", "content": "A"},
            {"role": "tool", "tool_call_id": "call-b", "content": "B"},
        ]

        converted = AnthropicAdapter._messages_to_anthropic(canonical)

        self.assertEqual(converted[0], {"role": "user", "content": "inspect"})
        self.assertEqual(converted[1]["role"], "assistant")
        self.assertEqual([block["type"] for block in converted[1]["content"]], ["tool_use", "tool_use"])
        self.assertEqual(converted[2]["role"], "user")
        self.assertEqual([block["tool_use_id"] for block in converted[2]["content"]], ["call-a", "call-b"])

    def test_anthropic_adapter_completes_agent_loop_without_vendor_sdk(self):
        adapter = AnthropicAdapter(FakeAnthropicClient(tool_response()))
        result = run_agent(
            task="finish",
            workspace=self.workspace,
            model="claude-test",
            provider=ProviderConfig("anthropic", "", "ANTHROPIC_API_KEY", adapter="anthropic-messages"),
            max_calls=1,
            timeout=1,
            approval_mode="ask",
            sandbox=DockerSandbox(),
            client=adapter,
        )

        self.assertEqual(result["exit_status"], "project_done")
        self.assertEqual(result["summary"], "complete")
        assistant_call = result["messages"][2]["tool_calls"][0]
        tool_result = result["messages"][3]
        self.assertEqual(assistant_call["id"], tool_result["tool_call_id"])

    def test_api_key_is_checked_before_optional_sdk_import(self):
        from mycodex.providers import create_client

        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "ANTHROPIC_API_KEY"):
                create_client("anthropic")

    def test_missing_anthropic_sdk_has_an_install_hint(self):
        from mycodex.providers import create_client

        with (
            patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}),
            patch.dict("sys.modules", {"anthropic": None}),
            self.assertRaisesRegex(ValueError, r"pip install 'mycodex-agent\[anthropic\]'"),
        ):
            create_client("anthropic")


if __name__ == "__main__":
    unittest.main()
