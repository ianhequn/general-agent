"""Provider configuration and adapters that normalize model tool calls."""

from dataclasses import dataclass
import json
import math
import os
import re
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit
import uuid

from openai import OpenAI


DEFAULT_API_TIMEOUT_SECONDS = 120.0
SENSITIVE_URL_QUERY_KEYS = {
    "apikey",
    "xapikey",
    "key",
    "accesskey",
    "privatekey",
    "token",
    "apitoken",
    "accesstoken",
    "refreshtoken",
    "bearertoken",
    "authorization",
    "auth",
    "secret",
    "secretkey",
    "clientsecret",
    "password",
    "credential",
    "signature",
    "sig",
    "subscriptionkey",
}
SENSITIVE_URL_QUERY_SUFFIXES = (
    "apikey",
    "accesskey",
    "token",
    "secret",
    "password",
    "credential",
    "signature",
    "authorization",
)


def validate_provider_base_url(base_url: str | None) -> None:
    """Reject URL forms that could persist credentials in a run trajectory."""
    if base_url is None or base_url == "":
        return
    if not isinstance(base_url, str) or len(base_url) > 2048:
        raise ValueError("base_url must be an HTTP(S) URL no longer than 2048 characters.")
    if any(ord(character) < 32 or ord(character) == 127 for character in base_url):
        raise ValueError("base_url must not contain control characters.")
    try:
        parsed = urlsplit(base_url)
        _port = parsed.port  # Force validation of malformed port syntax.
    except ValueError as exc:
        raise ValueError("base_url must be a valid HTTP(S) URL.") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("base_url must be a valid HTTP(S) URL with a host.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(
            "base_url must not contain URL credentials; provide the API key through an environment variable."
        )
    if parsed.fragment:
        raise ValueError("base_url must not contain a fragment.")
    for key, _value in parse_qsl(parsed.query, keep_blank_values=True):
        normalized_key = re.sub(r"[^a-z0-9]", "", key.lower())
        if (
            normalized_key in SENSITIVE_URL_QUERY_KEYS
            or normalized_key.endswith(SENSITIVE_URL_QUERY_SUFFIXES)
        ):
            raise ValueError(
                "base_url must not contain credential query parameters; provide the API key through an environment variable."
            )


def validate_api_key_env(api_key_env: str | None) -> None:
    """Accept portable environment-variable names before looking them up."""
    if api_key_env is None:
        return
    if not isinstance(api_key_env, str) or not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]{0,127}", api_key_env
    ):
        raise ValueError(
            "api_key_env must be a valid environment variable name "
            "(letters, digits, and underscores only)."
        )


def normalize_usage(usage: Any) -> dict[str, int] | None:
    """Map common provider usage shapes to stable, provider-neutral counters."""
    if usage is None:
        return None

    def value(source: Any, *names: str) -> int | None:
        for name in names:
            candidate = source.get(name) if isinstance(source, dict) else getattr(source, name, None)
            if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0:
                return candidate
        return None

    input_details = (
        usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
        if isinstance(usage, dict)
        else getattr(usage, "input_tokens_details", None)
        or getattr(usage, "prompt_tokens_details", None)
    )
    cached_input_tokens = value(usage, "cached_input_tokens", "cached_tokens", "total_cached_tokens")
    if cached_input_tokens is None:
        cached_input_tokens = value(input_details, "cached_tokens")
    cache_read_input_tokens = value(usage, "cache_read_input_tokens")
    cache_creation_input_tokens = value(usage, "cache_creation_input_tokens")
    input_tokens = value(usage, "total_input_tokens")
    if input_tokens is None:
        input_tokens = value(usage, "input_tokens", "prompt_tokens")
        if input_tokens is not None:
            input_tokens += cache_read_input_tokens or 0
            input_tokens += cache_creation_input_tokens or 0
    output_tokens = value(usage, "output_tokens", "completion_tokens", "total_output_tokens")
    total_tokens = value(usage, "total_tokens")
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    normalized = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cached_input_tokens": cached_input_tokens,
        "cache_read_input_tokens": cache_read_input_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
    }
    result = {key: count for key, count in normalized.items() if count is not None}
    return result or None


def api_timeout_seconds() -> float:
    raw_value = os.getenv("MYCODEX_API_TIMEOUT_SECONDS", str(DEFAULT_API_TIMEOUT_SECONDS))
    try:
        value = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError("MYCODEX_API_TIMEOUT_SECONDS must be between 1 and 3600 seconds.") from exc
    if not math.isfinite(value) or not 1 <= value <= 3600:
        raise ValueError("MYCODEX_API_TIMEOUT_SECONDS must be between 1 and 3600 seconds.")
    return value


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    api_key_env: str
    default_model: str = ""
    adapter: str = "openai-compatible"


PROVIDERS = {
    "openai": ProviderConfig(
        "openai", "https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-6.2-sol", "openai-responses"
    ),
    "deepseek": ProviderConfig(
        "deepseek", "https://api.deepseek.com", "DEEPSEEK_API_KEY", "deepseek-flash"
    ),
    "openrouter": ProviderConfig(
        "openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"
    ),
    "siliconflow": ProviderConfig(
        "siliconflow", "https://api.siliconflow.cn/v1", "SILICONFLOW_API_KEY"
    ),
    "ollama": ProviderConfig(
        "ollama", "http://localhost:11434/v1", "OLLAMA_API_KEY", "qwen3"
    ),
    "anthropic": ProviderConfig(
        "anthropic", "", "ANTHROPIC_API_KEY", adapter="anthropic-messages"
    ),
    "gemini": ProviderConfig(
        "gemini", "", "GEMINI_API_KEY", "gemini-3.8-flash", "gemini-interactions"
    ),
}


class NormalizedMessage:
    """Small OpenAI-shaped message used at the Agent Core boundary."""

    def __init__(
        self,
        content: str | None,
        tool_calls: list[dict[str, Any]],
        provider_data: dict[str, Any] | None = None,
        usage: dict[str, int] | None = None,
    ):
        self.role = "assistant"
        self.content = content
        self.tool_calls = [
            SimpleNamespace(
                id=call["id"],
                function=SimpleNamespace(
                    name=call["function"]["name"],
                    arguments=call["function"]["arguments"],
                ),
            )
            for call in tool_calls
        ]
        self.provider_data = provider_data
        self.usage = usage

    def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {"role": self.role}
        if self.content is not None or not exclude_none:
            result["content"] = self.content
        if self.tool_calls:
            result["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in self.tool_calls
            ]
        if self.provider_data is not None:
            result["provider_data"] = self.provider_data
        return result


class OpenAIResponsesAdapter:
    """Translate canonical Agent history to stateless OpenAI Responses API items."""

    def __init__(self, client: Any):
        self.client = client

    def query_model(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
    ) -> NormalizedMessage:
        return self._query_model(model, messages, tool_schemas, on_text_delta=None)

    def query_model_stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
        on_text_delta: Callable[[str], None],
        on_stream_open: Callable[[Any], None] | None = None,
    ) -> NormalizedMessage:
        return self._query_model(
            model,
            messages,
            tool_schemas,
            on_text_delta=on_text_delta,
            on_stream_open=on_stream_open,
        )

    def _query_model(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
        on_text_delta: Callable[[str], None] | None,
        on_stream_open: Callable[[Any], None] | None = None,
    ) -> NormalizedMessage:
        tools = [
            {
                "type": "function",
                "name": tool["function"]["name"],
                "description": tool["function"].get("description", ""),
                "parameters": tool["function"]["parameters"],
                "strict": False,
            }
            for tool in tool_schemas
        ]
        request = dict(
            model=model,
            input=self._history_to_input(messages),
            tools=tools,
            tool_choice="auto",
            store=False,
        )
        if on_text_delta is None:
            response = self.client.responses.create(**request)
        else:
            stream = self.client.responses.create(**request, stream=True)
            if self._value(stream, "output") is not None:
                # Injected clients may ignore stream=True and return a normal
                # Responses API object, which can expose iteration differently
                # across SDK versions.
                response = stream
            else:
                try:
                    stream_iterator = iter(stream)
                except TypeError:
                    # Keep lightweight injected clients useful when they return
                    # a completed response instead of implementing the SDK stream.
                    response = stream
                else:
                    if on_stream_open is not None:
                        on_stream_open(stream)
                    response = None
                    for event in stream_iterator:
                        event_type = self._value(event, "type")
                        if event_type == "response.output_text.delta":
                            delta = self._value(event, "delta")
                            if isinstance(delta, str) and delta:
                                on_text_delta(delta)
                        elif event_type == "response.completed":
                            response = self._value(event, "response")
                        elif event_type in {"response.failed", "error"}:
                            error = self._value(event, "error")
                            message = self._value(error, "message") or "The Responses stream failed."
                            raise RuntimeError(str(message))
            if response is None:
                raise RuntimeError("The Responses stream ended without a completed response.")
        raw_items = [self._item_to_dict(item) for item in (self._value(response, "output") or [])]
        tool_calls: list[dict[str, Any]] = []
        text_parts: list[str] = []
        for item in raw_items:
            if item.get("type") == "function_call":
                arguments = item.get("arguments", "{}")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                tool_calls.append({
                    "id": item.get("call_id") or item.get("id") or str(uuid.uuid4()),
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": arguments,
                    },
                })
            elif item.get("type") == "message":
                for content in item.get("content", []):
                    if content.get("type") in {"output_text", "text"} and content.get("text"):
                        text_parts.append(str(content["text"]))

        return NormalizedMessage(
            "\n".join(text_parts) or None,
            tool_calls,
            provider_data={"openai_items": raw_items},
            usage=normalize_usage(self._value(response, "usage")),
        )

    @classmethod
    def _history_to_input(cls, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        input_items: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            if role == "tool":
                input_items.append({
                    "type": "function_call_output",
                    "call_id": str(message.get("tool_call_id", "")),
                    "output": str(message.get("content") or ""),
                })
                continue

            if role == "assistant":
                provider_data = message.get("provider_data") or {}
                raw_items = provider_data.get("openai_items")
                if isinstance(raw_items, list):
                    input_items.extend(raw_items)
                    continue
                for call in message.get("tool_calls", []):
                    function = call.get("function", {})
                    input_items.append({
                        "type": "function_call",
                        "call_id": call.get("id", ""),
                        "name": function.get("name", ""),
                        "arguments": function.get("arguments", "{}"),
                    })
                if message.get("tool_calls"):
                    continue

            if role in {"system", "developer", "user", "assistant"} and message.get("content") is not None:
                input_items.append({"role": role, "content": message["content"]})
        return input_items

    @staticmethod
    def _value(value: Any, key: str) -> Any:
        if isinstance(value, dict):
            return value.get(key)
        return getattr(value, key, None)

    @classmethod
    def _item_to_dict(cls, item: Any) -> dict[str, Any]:
        if isinstance(item, dict):
            return item
        if hasattr(item, "model_dump"):
            return item.model_dump(mode="json", exclude_none=True)
        if hasattr(item, "dict"):
            return item.dict(exclude_none=True)
        if hasattr(item, "__dict__"):
            return {key: value for key, value in vars(item).items() if value is not None}
        raise TypeError(f"Cannot serialize OpenAI response item: {type(item).__name__}")


class AnthropicAdapter:
    """Translate the Agent's canonical history to/from Anthropic Messages."""

    def __init__(self, client: Any, request_timeout: float = DEFAULT_API_TIMEOUT_SECONDS):
        self.client = client
        self.request_timeout = request_timeout

    def query_model(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
    ) -> NormalizedMessage:
        return self._query_model(model, messages, tool_schemas, on_text_delta=None)

    def query_model_stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
        on_text_delta: Callable[[str], None],
        on_stream_open: Callable[[Any], None] | None = None,
    ) -> NormalizedMessage:
        return self._query_model(
            model,
            messages,
            tool_schemas,
            on_text_delta=on_text_delta,
            on_stream_open=on_stream_open,
        )

    def _query_model(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
        on_text_delta: Callable[[str], None] | None,
        on_stream_open: Callable[[Any], None] | None = None,
    ) -> NormalizedMessage:
        system_text = "\n\n".join(
            str(message.get("content") or "")
            for message in messages
            if message.get("role") == "system"
        )
        api_messages = self._messages_to_anthropic(messages)
        api_tools = [
            {
                "name": tool["function"]["name"],
                "description": tool["function"].get("description", ""),
                "input_schema": tool["function"]["parameters"],
            }
            for tool in tool_schemas
        ]
        request = dict(
            model=model,
            max_tokens=8192,
            system=system_text,
            messages=api_messages,
            tools=api_tools,
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
            timeout=self.request_timeout,
        )
        if on_text_delta is None or not callable(getattr(self.client.messages, "stream", None)):
            response = self.client.messages.create(**request)
        else:
            with self.client.messages.stream(**request) as stream:
                if on_stream_open is not None:
                    on_stream_open(stream)
                for text in stream.text_stream:
                    if text:
                        on_text_delta(text)
                response = stream.get_final_message()
        text_blocks: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for block in response.content:
            if block.type == "text":
                text_blocks.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(
                    {
                        "id": block.id,
                        "type": "function",
                        "function": {
                            "name": block.name,
                            "arguments": json.dumps(block.input, ensure_ascii=False),
                        },
                    }
                )
        return NormalizedMessage(
            "\n".join(text_blocks) or None,
            tool_calls,
            usage=normalize_usage(getattr(response, "usage", None)),
        )

    @staticmethod
    def _messages_to_anthropic(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        converted: list[dict[str, Any]] = []
        index = 0
        while index < len(messages):
            message = messages[index]
            role = message.get("role")
            if role == "system":
                index += 1
                continue
            if role == "tool":
                results: list[dict[str, Any]] = []
                while index < len(messages) and messages[index].get("role") == "tool":
                    tool_message = messages[index]
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_message.get("tool_call_id", ""),
                            "content": str(tool_message.get("content") or ""),
                        }
                    )
                    index += 1
                converted.append({"role": "user", "content": results})
                continue
            if role == "assistant" and message.get("tool_calls"):
                blocks: list[dict[str, Any]] = []
                text = message.get("content")
                if text:
                    blocks.append({"type": "text", "text": str(text)})
                for call in message["tool_calls"]:
                    function = call.get("function", {})
                    try:
                        arguments = json.loads(function.get("arguments", "{}"))
                    except (json.JSONDecodeError, TypeError):
                        arguments = {}
                    if not isinstance(arguments, dict):
                        arguments = {}
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": call.get("id", str(uuid.uuid4())),
                            "name": function.get("name", ""),
                            "input": arguments,
                        }
                    )
                converted.append({"role": "assistant", "content": blocks})
                index += 1
                continue
            if role in {"user", "assistant"}:
                converted.append(
                    {"role": role, "content": message.get("content") or ""}
                )
            index += 1
        return converted


class GeminiAdapter:
    """Translate canonical Agent history to Gemini Interactions API steps."""

    def __init__(self, client: Any, request_timeout: float = DEFAULT_API_TIMEOUT_SECONDS):
        self.client = client
        self.request_timeout = request_timeout

    def query_model(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
    ) -> NormalizedMessage:
        return self._query_model(model, messages, tool_schemas, on_text_delta=None)

    def query_model_stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
        on_text_delta: Callable[[str], None],
        on_stream_open: Callable[[Any], None] | None = None,
    ) -> NormalizedMessage:
        return self._query_model(
            model,
            messages,
            tool_schemas,
            on_text_delta=on_text_delta,
            on_stream_open=on_stream_open,
        )

    def _query_model(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
        on_text_delta: Callable[[str], None] | None,
        on_stream_open: Callable[[Any], None] | None = None,
    ) -> NormalizedMessage:
        input_steps: list[dict[str, Any]] = []
        system_text: list[str] = []

        for message in messages:
            role = message.get("role")
            if role == "system":
                text = str(message.get("content") or "")
                if text:
                    system_text.append(text)
            elif role == "user":
                input_steps.append({
                    "type": "user_input",
                    "content": [{"type": "text", "text": str(message.get("content") or "")}],
                })
            elif role == "assistant":
                provider_data = message.get("provider_data") or {}
                raw_steps = provider_data.get("gemini_steps")
                if isinstance(raw_steps, list):
                    # Gemini stateless mode requires replaying every native model step verbatim.
                    input_steps.extend(raw_steps)
                else:
                    for call in message.get("tool_calls", []):
                        function = call.get("function", {})
                        try:
                            arguments = json.loads(function.get("arguments", "{}"))
                        except (json.JSONDecodeError, TypeError):
                            arguments = {}
                        input_steps.append({
                            "type": "function_call",
                            "id": call.get("id", ""),
                            "name": function.get("name", ""),
                            "arguments": arguments if isinstance(arguments, dict) else {},
                        })
                    if message.get("content"):
                        input_steps.append({
                            "type": "model_output",
                            "content": [{"type": "text", "text": str(message["content"])}],
                        })
            elif role == "tool":
                call_id = str(message.get("tool_call_id", ""))
                name = self._find_call_name(messages, call_id)
                input_steps.append({
                    "type": "function_result",
                    "name": name,
                    "call_id": call_id,
                    "result": [{"type": "text", "text": str(message.get("content") or "")}],
                })

        tools = [
            {
                "type": "function",
                "name": item["function"]["name"],
                "description": item["function"].get("description", ""),
                "parameters": item["function"]["parameters"],
            }
            for item in tool_schemas
        ]
        request: dict[str, Any] = {
            "model": model,
            "store": False,
            "input": input_steps,
            "tools": tools,
            "timeout": self.request_timeout,
        }
        if system_text:
            request["system_instruction"] = "\n\n".join(system_text)

        if on_text_delta is None:
            response = self.client.interactions.create(**request)
            raw_steps = [self._step_to_dict(step) for step in response.steps]
            usage = self._value(response, "usage")
        else:
            stream = self.client.interactions.create(**request, stream=True)
            try:
                stream_iterator = iter(stream)
            except TypeError:
                response = stream
                raw_steps = [self._step_to_dict(step) for step in response.steps]
                usage = self._value(response, "usage")
            else:
                if on_stream_open is not None:
                    on_stream_open(stream)
                steps: dict[int, dict[str, Any]] = {}
                usage = None
                interaction_status = None
                for event in stream_iterator:
                    event_type = self._value(event, "event_type")
                    if event_type == "error":
                        error = self._value(event, "error")
                        message = self._value(error, "message") or "The Gemini interaction stream failed."
                        raise RuntimeError(str(message))
                    index = self._value(event, "index")
                    if event_type == "step.start":
                        if not isinstance(index, int):
                            continue
                        step = self._value(event, "step")
                        steps[index] = self._step_to_dict(step)
                    elif event_type == "step.delta":
                        if not isinstance(index, int):
                            continue
                        step = steps.get(index)
                        delta = self._value(event, "delta")
                        if step is None:
                            continue
                        delta_type = self._value(delta, "type")
                        if step.get("type") == "model_output" and delta_type == "text":
                            text = self._value(delta, "text")
                            if isinstance(text, str) and text:
                                on_text_delta(text)
                            content = step.setdefault("content", [])
                            if not content:
                                content.append({"type": "text", "text": ""})
                            content[0]["text"] = str(content[0].get("text", "")) + str(text or "")
                        elif step.get("type") == "function_call" and delta_type == "arguments_delta":
                            step["_arguments_delta"] = str(step.get("_arguments_delta", "")) + str(
                                self._value(delta, "arguments") or ""
                            )
                    elif event_type == "interaction.completed":
                        interaction = self._value(event, "interaction")
                        usage = self._value(interaction, "usage")
                        interaction_status = self._value(interaction, "status")
                if interaction_status not in {"completed", "requires_action", "incomplete"}:
                    raise RuntimeError("The Gemini interaction stream ended without a successful completion.")
                raw_steps = [steps[index] for index in sorted(steps)]
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for step in raw_steps:
            step_type = self._value(step, "type")
            if step_type == "function_call":
                name = str(self._value(step, "name") or "")
                call_id = str(self._value(step, "id") or self._value(step, "call_id") or uuid.uuid4())
                arguments_delta = self._value(step, "_arguments_delta")
                arguments = (
                    arguments_delta
                    if isinstance(arguments_delta, str) and arguments_delta
                    else self._value(step, "arguments") or {}
                )
                if not isinstance(arguments, dict):
                    try:
                        arguments = json.loads(arguments)
                    except (json.JSONDecodeError, TypeError):
                        arguments = {}
                if not isinstance(arguments, dict):
                    arguments = {}
                if isinstance(step, dict):
                    step.pop("_arguments_delta", None)
                    step["arguments"] = arguments
                tool_calls.append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                })
            elif step_type in {"model_output", "text"}:
                text_parts.extend(self._text_from_step(step))

        return NormalizedMessage(
            "\n".join(text_parts) or None,
            tool_calls,
            provider_data={"gemini_steps": raw_steps},
            usage=normalize_usage(usage),
        )

    @staticmethod
    def _value(value: Any, key: str) -> Any:
        if isinstance(value, dict):
            return value.get(key)
        return getattr(value, key, None)

    @classmethod
    def _step_to_dict(cls, step: Any) -> dict[str, Any]:
        if isinstance(step, dict):
            return step
        if hasattr(step, "model_dump"):
            return step.model_dump(mode="json", exclude_none=True)
        if hasattr(step, "dict"):
            return step.dict(exclude_none=True)
        if hasattr(step, "__dict__"):
            return {key: value for key, value in vars(step).items() if value is not None}
        raise TypeError(f"Cannot serialize Gemini response step: {type(step).__name__}")

    @classmethod
    def _text_from_step(cls, step: Any) -> list[str]:
        content = cls._value(step, "content") or []
        return [
            str(text)
            for item in content
            if cls._value(item, "type") == "text"
            if (text := cls._value(item, "text"))
        ]

    @classmethod
    def _find_call_name(cls, messages: list[dict[str, Any]], call_id: str) -> str:
        for message in messages:
            if message.get("role") == "assistant":
                for call in message.get("tool_calls", []):
                    if call.get("id") == call_id:
                        return str(call.get("function", {}).get("name", ""))
        return ""


def create_client(
    provider_name: str,
    base_url: str | None = None,
    api_key_env: str | None = None,
) -> tuple[Any, ProviderConfig]:
    validate_provider_base_url(base_url)
    validate_api_key_env(api_key_env)
    provider = PROVIDERS.get(provider_name)
    if provider is None:
        if not base_url:
            raise ValueError(
                f"Unknown provider '{provider_name}'. Provide --base-url for a custom provider."
            )
        provider = ProviderConfig(
            name=provider_name,
            base_url=base_url,
            api_key_env=api_key_env or "OPENAI_API_KEY",
        )

    resolved_key_env = api_key_env or provider.api_key_env
    api_key = os.getenv(resolved_key_env)
    if not api_key and provider_name != "ollama":
        raise ValueError(f"Set {resolved_key_env} before starting the agent.")
    request_timeout = api_timeout_seconds()

    if provider.adapter == "anthropic-messages":
        try:
            from anthropic import Anthropic
        except ImportError as exc:
            raise ValueError(
                "Anthropic support is optional. Install with: pip install 'mycodex-agent[anthropic]'"
            ) from exc
        client = Anthropic(api_key=api_key, timeout=request_timeout, max_retries=0)
        client = AnthropicAdapter(client, request_timeout=request_timeout)
    elif provider.adapter == "gemini-interactions":
        try:
            from google import genai
        except ImportError as exc:
            raise ValueError(
                "Gemini support is optional. Install with: pip install 'mycodex-agent[gemini]'"
            ) from exc
        client = GeminiAdapter(
            genai.Client(
                api_key=api_key,
                http_options=genai.types.HttpOptions(
                    retry_options=genai.types.HttpRetryOptions(attempts=1)
                ),
            ),
            request_timeout=request_timeout,
        )
    else:
        client = OpenAI(
            api_key=api_key or "ollama",
            base_url=base_url or provider.base_url,
            timeout=request_timeout,
            max_retries=0,
        )
        if provider.adapter == "openai-responses":
            client = OpenAIResponsesAdapter(client)

    resolved_provider = ProviderConfig(
        name=provider.name,
        base_url=base_url or provider.base_url,
        api_key_env=resolved_key_env,
        default_model=provider.default_model,
        adapter=provider.adapter,
    )
    return client, resolved_provider
