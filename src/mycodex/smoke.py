"""One-request provider smoke check that never executes returned tools."""

import argparse
import json
import sys
from typing import Any, TextIO

from .agent import SYSTEM_PROMPT, query_model, redact_provider_secret
from .providers import PROVIDERS, ProviderConfig, create_client
from .tools import TOOL_SCHEMAS


SMOKE_TASK = (
    "This is a provider connectivity check. Do not inspect or change any project. "
    "Call the finish_task tool exactly once with summary 'provider tool calling works'."
)
EXPECTED_SUMMARY = "provider tool calling works"
TOOL_NAMES = {schema["function"]["name"] for schema in TOOL_SCHEMAS}


def _field(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def validates_tool_call(message: Any) -> bool:
    """Accept only a well-formed finish_task call; never dispatch it."""
    calls = _field(message, "tool_calls", []) or []
    if len(calls) != 1:
        return False
    function = _field(calls[0], "function", {})
    name = _field(function, "name", "")
    raw_arguments = _field(function, "arguments", "")
    if not isinstance(name, str) or name not in TOOL_NAMES or name != "finish_task":
        return False
    try:
        arguments = json.loads(raw_arguments) if isinstance(raw_arguments, str) else raw_arguments
    except (json.JSONDecodeError, TypeError):
        return False
    return (
        isinstance(arguments, dict)
        and set(arguments) == {"summary"}
        and arguments["summary"] == EXPECTED_SUMMARY
    )


def check_provider(
    provider_name: str,
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key_env: str | None = None,
    output: TextIO = sys.stdout,
) -> int:
    client: Any = None
    provider: ProviderConfig | None = PROVIDERS.get(provider_name)
    try:
        client, provider = create_client(provider_name, base_url, api_key_env)
        resolved_model = model or provider.default_model
        if not resolved_model:
            print("A model name is required for this provider.", file=output)
            return 2
        message, usage = query_model(
            client,
            resolved_model,
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": SMOKE_TASK},
            ],
        )
        if not validates_tool_call(message):
            print(
                json.dumps({
                    "ok": False,
                    "provider": provider.name,
                    "model": resolved_model,
                    "error": "The provider did not return the expected finish_task tool call.",
                    "tools_executed": False,
                }, ensure_ascii=False),
                file=output,
            )
            return 2
        print(
            json.dumps({
                "ok": True,
                "provider": provider.name,
                "model": resolved_model,
                "adapter": provider.adapter,
                "tool_call": "finish_task",
                "usage": usage,
                "tools_executed": False,
            }, ensure_ascii=False),
            file=output,
        )
        return 0
    except Exception as exc:
        safe_error = redact_provider_secret(str(exc), provider) if provider else str(exc)
        print(
            json.dumps({
                "ok": False,
                "provider": provider_name,
                "error": safe_error,
                "tools_executed": False,
            }, ensure_ascii=False),
            file=output,
        )
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify one provider API request and its tool-call response without executing tools."
    )
    parser.add_argument("--provider", required=True, help="Provider id, or a custom provider name with --base-url")
    parser.add_argument("--model", help="Model override; defaults to the provider's configured model")
    parser.add_argument("--base-url", help="Override the provider API base URL")
    parser.add_argument("--api-key-env", help="Environment variable name holding the API key")
    args = parser.parse_args(argv)
    return check_provider(
        args.provider,
        model=args.model,
        base_url=args.base_url,
        api_key_env=args.api_key_env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
