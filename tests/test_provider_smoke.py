import io
import json
from unittest.mock import patch

from mycodex.providers import NormalizedMessage, ProviderConfig
from mycodex.smoke import EXPECTED_SUMMARY, check_provider, validates_tool_call


def message_for(name: str, arguments: str):
    return NormalizedMessage(None, [{
        "id": "smoke-call",
        "function": {"name": name, "arguments": arguments},
    }])


def test_smoke_accepts_expected_tool_call_without_executing_it():
    message = message_for("finish_task", json.dumps({"summary": EXPECTED_SUMMARY}))

    assert validates_tool_call(message)


def test_smoke_rejects_unknown_tool_and_invalid_json():
    assert not validates_tool_call(message_for("run_shell", "{}"))
    assert not validates_tool_call(message_for("finish_task", "{"))


def test_smoke_rejects_wrong_summary():
    assert not validates_tool_call(message_for("finish_task", '{"summary":"provider check passed"}'))
    assert not validates_tool_call(message_for("finish_task", '{"summary":" "}'))


def test_smoke_rejects_unexpected_tool_arguments():
    arguments = json.dumps({"summary": EXPECTED_SUMMARY, "extra": "unexpected"})

    assert not validates_tool_call(message_for("finish_task", arguments))


def test_smoke_rejects_multiple_tool_calls():
    one_call = message_for("finish_task", json.dumps({"summary": EXPECTED_SUMMARY}))
    one_call.tool_calls.append(one_call.tool_calls[0])

    assert not validates_tool_call(one_call)


def test_check_provider_reports_success_and_never_dispatches_tool():
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY", "fake-model")
    output = io.StringIO()
    message = message_for("finish_task", json.dumps({"summary": EXPECTED_SUMMARY}))
    query = patch("mycodex.smoke.query_model", return_value=(message, {"input_tokens": 3}))
    factory = patch("mycodex.smoke.create_client", return_value=(object(), provider))

    with factory, query:
        result = check_provider("fake", output=output)

    record = json.loads(output.getvalue())
    assert result == 0
    assert record["ok"] is True
    assert record["tools_executed"] is False
    assert record["usage"] == {"input_tokens": 3}


def test_check_provider_redacts_api_secret_from_errors(monkeypatch):
    secret = "smoke-secret-should-not-leak"
    monkeypatch.setenv("FAKE_KEY", secret)
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY", "fake-model")
    output = io.StringIO()
    factory = patch("mycodex.smoke.create_client", return_value=(object(), provider))
    query = patch("mycodex.smoke.query_model", side_effect=RuntimeError(f"request failed: {secret}"))

    with factory, query:
        result = check_provider("fake", output=output)

    assert result == 1
    assert secret not in output.getvalue()
    assert "[REDACTED]" in output.getvalue()


def test_check_provider_missing_credentials_fails_before_query():
    output = io.StringIO()
    factory = patch("mycodex.smoke.create_client", side_effect=ValueError("Set MISSING_KEY before starting."))
    query = patch("mycodex.smoke.query_model")

    with factory, query as model_query:
        result = check_provider("fake", output=output)

    assert result == 1
    assert "MISSING_KEY" in output.getvalue()
    model_query.assert_not_called()


def test_check_provider_requires_model_for_custom_provider():
    provider = ProviderConfig("custom", "https://example.invalid/v1", "FAKE_KEY")
    output = io.StringIO()
    factory = patch("mycodex.smoke.create_client", return_value=(object(), provider))
    query = patch("mycodex.smoke.query_model")

    with factory, query as model_query:
        result = check_provider("custom", output=output)

    assert result == 2
    assert "model name is required" in output.getvalue()
    model_query.assert_not_called()
