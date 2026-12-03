"""Bound model context while keeping the complete run transcript auditable."""

from copy import deepcopy
from dataclasses import dataclass
import json
from typing import Any


MAX_CONTEXT_BYTES = 128 * 1024
MAX_CONTEXT_TOOL_RESULT_BYTES = 8 * 1024
MAX_CONTEXT_TOOL_ARGUMENT_BYTES = 8 * 1024
MAX_COMPACTION_SUMMARY_BYTES = 24 * 1024
RECENT_ASSISTANT_TURNS = 6


@dataclass(frozen=True)
class ContextProjection:
    messages: list[dict[str, Any]]
    source_bytes: int
    projected_bytes: int
    removed_messages: int
    removed_assistant_turns: int
    clipped_tool_messages: int
    omitted_large_tool_turns: int
    within_limit: bool

    @property
    def changed(self) -> bool:
        return bool(
            self.removed_messages
            or self.clipped_tool_messages
            or self.omitted_large_tool_turns
        )


def _encoded_size(messages: list[dict[str, Any]]) -> int:
    return len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _clip_value(value: Any, *, string_limit: int, list_limit: int, depth: int = 0) -> Any:
    if depth >= 8:
        return "[nested value omitted from model context]"
    if isinstance(value, str):
        if len(value) <= string_limit:
            return value
        return value[:string_limit] + "…[truncated in model context]"
    if isinstance(value, list):
        clipped = [
            _clip_value(item, string_limit=string_limit, list_limit=list_limit, depth=depth + 1)
            for item in value[:list_limit]
        ]
        if len(value) > list_limit:
            clipped.append(f"[{len(value) - list_limit} more items omitted from model context]")
        return clipped
    if isinstance(value, dict):
        items = list(value.items())
        result = {
            str(key): _clip_value(
                item,
                string_limit=string_limit,
                list_limit=list_limit,
                depth=depth + 1,
            )
            for key, item in items[:64]
        }
        if len(items) > 64:
            result["_context_omitted_keys"] = len(items) - 64
        return result
    return value


def _bounded_tool_content(content: Any) -> tuple[str, bool]:
    original = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    if len(original.encode("utf-8")) <= MAX_CONTEXT_TOOL_RESULT_BYTES:
        return original, False
    try:
        value = json.loads(original)
    except (json.JSONDecodeError, TypeError):
        value = original

    if isinstance(value, dict):
        value = dict(value)
        value["_context_note"] = (
            "Large fields or list items were omitted from this model request. "
            "The complete result remains in the local trajectory."
        )

    string_limit = 2048
    list_limit = 24
    while True:
        clipped = _clip_value(value, string_limit=string_limit, list_limit=list_limit)
        encoded = json.dumps(clipped, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) <= MAX_CONTEXT_TOOL_RESULT_BYTES:
            return encoded, True
        if string_limit == 64 and list_limit == 1:
            return json.dumps(
                {
                    "_context_note": "Tool result omitted from this model request because it was too large.",
                    "_complete_result_in_trajectory": True,
                },
                ensure_ascii=False,
            ), True
        string_limit = max(64, string_limit // 2)
        list_limit = max(1, list_limit // 2)


def _argument_size(value: Any) -> int:
    if isinstance(value, str):
        return len(value.encode("utf-8", errors="backslashreplace"))
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8", errors="backslashreplace"))


def _large_tool_cycle_indices(messages: list[dict[str, Any]]) -> set[int]:
    """Find complete assistant/tool cycles with oversized arguments, including native copies."""
    result_indices: dict[str, int] = {}
    for index, message in enumerate(messages):
        if message.get("role") == "tool":
            call_id = str(message.get("tool_call_id", ""))
            if call_id:
                result_indices[call_id] = index

    omitted: set[int] = set()
    for index, message in enumerate(messages):
        if message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls", [])
        if not isinstance(calls, list) or not calls:
            continue
        call_ids: set[str] = set()
        oversized = False
        for call in calls:
            if not isinstance(call, dict):
                continue
            call_id = str(call.get("id", ""))
            if call_id:
                call_ids.add(call_id)
            function = call.get("function", {})
            if isinstance(function, dict) and _argument_size(function.get("arguments", "{}")) > MAX_CONTEXT_TOOL_ARGUMENT_BYTES:
                oversized = True

        provider_data = message.get("provider_data")
        if isinstance(provider_data, dict):
            for field, native_call_type, id_field, args_field in (
                ("openai_items", "function_call", "call_id", "arguments"),
                ("gemini_steps", "function_call", "id", "arguments"),
            ):
                native_items = provider_data.get(field)
                if not isinstance(native_items, list):
                    continue
                for item in native_items:
                    if not isinstance(item, dict) or item.get("type") != native_call_type:
                        continue
                    native_id = str(item.get(id_field) or item.get("call_id") or "")
                    if native_id:
                        call_ids.add(native_id)
                    if _argument_size(item.get(args_field, "{}")) > MAX_CONTEXT_TOOL_ARGUMENT_BYTES:
                        oversized = True

        if not oversized or not call_ids or not all(
            call_id in result_indices and result_indices[call_id] > index
            for call_id in call_ids
        ):
            continue
        omitted.add(index)
        omitted.update(result_indices[call_id] for call_id in call_ids)
    return omitted


def _summarize_value(value: Any, limit: int = 1200) -> str:
    if isinstance(value, str):
        rendered = value
    else:
        rendered = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(rendered) > limit:
        return rendered[:limit] + "…[summary truncated]"
    return rendered


def _truncate_utf8(value: str, max_bytes: int) -> str:
    return value.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")


def _summarize_messages(messages: list[dict[str, Any]]) -> str:
    call_names: dict[str, str] = {}
    lines: list[str] = []
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            calls = message.get("tool_calls", [])
            for call in calls if isinstance(calls, list) else []:
                if not isinstance(call, dict):
                    continue
                call_id = str(call.get("id", ""))
                function = call.get("function", {})
                name = function.get("name", "tool") if isinstance(function, dict) else "tool"
                call_names[call_id] = str(name)
                arguments = function.get("arguments") if isinstance(function, dict) else None
                lines.append(f"Earlier tool call {name}: {_summarize_value(arguments, 400)}")
            if message.get("content"):
                lines.append(f"Earlier assistant: {_summarize_value(message['content'])}")
        elif role == "tool":
            name = call_names.get(str(message.get("tool_call_id", "")), "tool")
            content = message.get("content", "")
            try:
                result = json.loads(content) if isinstance(content, str) else content
            except json.JSONDecodeError:
                result = content
            lines.append(f"Earlier {name} result: {_summarize_value(result)}")
        elif role == "user" and message.get("content"):
            lines.append(f"Earlier user context: {_summarize_value(message['content'], 600)}")

    budget = MAX_COMPACTION_SUMMARY_BYTES - 256
    kept: list[str] = []
    used = 0
    for line in reversed(lines):
        line_bytes = len(line.encode("utf-8")) + 1
        if used + line_bytes > budget:
            remaining = budget - used
            if remaining > 64:
                clipped = _truncate_utf8(line, remaining - 64) + "…[older context omitted]"
                kept.append(clipped)
            break
        kept.append(line)
        used += line_bytes
    kept.reverse()
    return "\n".join(kept)


def project_context(
    messages: list[dict[str, Any]],
    *,
    max_context_bytes: int = MAX_CONTEXT_BYTES,
    recent_assistant_turns: int = RECENT_ASSISTANT_TURNS,
) -> ContextProjection:
    """Create a provider-safe bounded view without mutating the saved transcript."""
    source_bytes = _encoded_size(messages)
    large_cycle_indices = _large_tool_cycle_indices(messages) if source_bytes > max_context_bytes else set()
    base_messages = [
        message for index, message in enumerate(messages)
        if index not in large_cycle_indices
    ]
    omitted_large_tool_turns = sum(
        messages[index].get("role") == "assistant"
        for index in large_cycle_indices
    )
    if large_cycle_indices:
        summary = _summarize_messages([
            message for index, message in enumerate(messages)
            if index in large_cycle_indices
        ])
        first_task_index = next(
            (index for index, item in enumerate(base_messages) if item.get("role") == "user"),
            None,
        )
        if first_task_index is not None:
            first_task = deepcopy(base_messages[first_task_index])
            task_content = first_task.get("content") or ""
            first_task["content"] = (
                f"{task_content}\n\n"
                "[Large tool-call arguments and their results were omitted from this model request; "
                "the complete interaction remains in the local trajectory. Re-check the workspace.]\n"
                f"{summary}"
            )
            base_messages[first_task_index] = first_task
    large_cycle_messages = len(large_cycle_indices)
    first_user = next(
        (index for index, item in enumerate(base_messages) if item.get("role") == "user"),
        None,
    )
    assistant_indices = [
        index for index, item in enumerate(base_messages)
        if item.get("role") == "assistant" and first_user is not None and index > first_user
    ]
    keep_turns = min(recent_assistant_turns, len(assistant_indices))
    projection: list[dict[str, Any]] = []
    removed_messages = removed_turns = clipped_tool_messages = projected_bytes = 0

    while True:
        projection = deepcopy(base_messages)
        removed_messages = large_cycle_messages
        removed_turns = omitted_large_tool_turns
        clipped_tool_messages = 0
        if source_bytes > max_context_bytes and first_user is not None and len(assistant_indices) > keep_turns:
            start_index = assistant_indices[-keep_turns]
            history_start = first_user + 1
            old_messages = base_messages[history_start:start_index]
            summary = _summarize_messages(old_messages)
            if summary:
                task_content = projection[first_user].get("content") or ""
                projection[first_user]["content"] = (
                    f"{task_content}\n\n"
                    "[Earlier conversation summary; lossy context. Re-check the current workspace "
                    "before relying on old observations.]\n"
                    f"{summary}"
                )
                removed_messages = len(old_messages)
                removed_turns = sum(item.get("role") == "assistant" for item in old_messages)
                projection = projection[:history_start] + projection[start_index:]

        for message in projection:
            if message.get("role") != "tool":
                continue
            bounded, clipped = _bounded_tool_content(message.get("content", ""))
            if clipped:
                message["content"] = bounded
                clipped_tool_messages += 1

        projected_bytes = _encoded_size(projection)
        if projected_bytes <= max_context_bytes or keep_turns <= 1 or len(assistant_indices) <= 1:
            break
        keep_turns -= 1

    return ContextProjection(
        messages=projection,
        source_bytes=source_bytes,
        projected_bytes=_encoded_size(projection),
        removed_messages=removed_messages,
        removed_assistant_turns=removed_turns,
        clipped_tool_messages=clipped_tool_messages,
        omitted_large_tool_turns=omitted_large_tool_turns,
        within_limit=projected_bytes <= max_context_bytes,
    )
