import json
import os
from unittest.mock import patch

from mycodex.agent import run_agent
from mycodex.providers import NormalizedMessage, ProviderConfig
from mycodex.tools import dispatch_tool


def call_patch(workspace, edits, path="app.py"):
    return dispatch_tool(
        "apply_patch",
        json.dumps({"path": path, "edits": edits}),
        workspace,
        timeout=1,
    )


def test_apply_patch_applies_multiple_exact_edits_atomically_and_preserves_mode(tmp_path):
    source = tmp_path / "app.py"
    source.write_bytes(b"left = 1\r\nright = 2\r\n")
    original_mode = source.stat().st_mode

    result = call_patch(tmp_path, [
        {"old_text": "left = 1", "new_text": "left = 10"},
        {"old_text": "right = 2", "new_text": "right = 20"},
    ])

    assert result == {
        "ok": True,
        "path": "app.py",
        "edits_applied": 2,
        "bytes_written": len(b"left = 10\r\nright = 20\r\n"),
    }
    assert source.read_bytes() == b"left = 10\r\nright = 20\r\n"
    assert source.stat().st_mode == original_mode
    assert not list(tmp_path.glob(".*.tmp"))


def test_apply_patch_validates_every_edit_before_writing(tmp_path):
    source = tmp_path / "app.py"
    source.write_text("beta beta abcdef\n", encoding="utf-8")
    original = source.read_bytes()

    missing = call_patch(tmp_path, [
        {"old_text": "alpha", "new_text": "A"},
        {"old_text": "missing", "new_text": "M"},
    ])
    ambiguous = call_patch(tmp_path, [
        {"old_text": "beta", "new_text": "B"},
    ])
    overlap = call_patch(tmp_path, [
        {"old_text": "abcde", "new_text": "A"},
        {"old_text": "cdef", "new_text": "B"},
    ])

    assert not missing["ok"] and "found 0" in missing["error"]
    assert not ambiguous["ok"] and "found 2" in ambiguous["error"]
    assert not overlap["ok"] and "overlap" in overlap["error"]
    assert source.read_bytes() == original


def test_apply_patch_rejects_invalid_arguments_and_protected_paths(tmp_path):
    source = tmp_path / "app.py"
    source.write_text("value = 1\n", encoding="utf-8")
    outside = tmp_path.parent / "outside.py"
    outside.write_text("value = 1\n", encoding="utf-8")
    secret = tmp_path / ".env"
    secret.write_text("KEY=value\n", encoding="utf-8")

    empty = call_patch(tmp_path, [])
    malformed = call_patch(tmp_path, [{"old_text": "value", "new_text": "changed", "extra": True}])
    escape = call_patch(tmp_path, [{"old_text": "value", "new_text": "changed"}], "../outside.py")
    credential = call_patch(tmp_path, [{"old_text": "KEY", "new_text": "OTHER"}], ".env")
    invalid_unicode = call_patch(tmp_path, [{"old_text": "value", "new_text": "\ud800"}])

    assert all(not result["ok"] for result in (empty, malformed, escape, credential, invalid_unicode))
    assert source.read_text(encoding="utf-8") == "value = 1\n"
    assert outside.read_text(encoding="utf-8") == "value = 1\n"
    assert secret.read_text(encoding="utf-8") == "KEY=value\n"


def test_apply_patch_enforces_patch_limits_and_utf8_paths(tmp_path):
    source = tmp_path / "app.py"
    source.write_text("value = 1\n", encoding="utf-8")
    too_many = call_patch(tmp_path, [
        {"old_text": str(index), "new_text": str(index + 1)} for index in range(33)
    ])
    too_large = call_patch(tmp_path, [{"old_text": "value", "new_text": "x" * (256 * 1024)}])
    invalid_path = call_patch(
        tmp_path,
        [{"old_text": "value", "new_text": "changed"}],
        "bad\ud800.py",
    )

    assert not too_many["ok"] and "1 to 32" in too_many["error"]
    assert not too_large["ok"] and "256 KiB" in too_large["error"]
    assert not invalid_path["ok"] and "valid UTF-8" in invalid_path["error"]
    assert source.read_text(encoding="utf-8") == "value = 1\n"


def test_apply_patch_fsyncs_file_and_parent_directory(tmp_path):
    source = tmp_path / "app.py"
    source.write_text("value = 1\n", encoding="utf-8")

    with (
        patch("mycodex.tools.os.fsync", wraps=os.fsync) as sync,
        patch("mycodex.tools.fsync_directory") as sync_directory,
    ):
        result = call_patch(tmp_path, [{"old_text": "1", "new_text": "2"}])

    assert result["ok"] is True
    assert sync.call_count >= 1
    sync_directory.assert_called_once_with(tmp_path)


def test_agent_requests_approval_before_applying_patch(tmp_path):
    source = tmp_path / "app.py"
    source.write_text("value = 1\n", encoding="utf-8")

    class PatchClient:
        def query_model(self, _model, _messages, _tools):
            return NormalizedMessage(None, [{
                "id": "patch-call",
                "function": {
                    "name": "apply_patch",
                    "arguments": json.dumps({
                        "path": "app.py",
                        "edits": [{"old_text": "1", "new_text": "2"}],
                    }),
                },
            }])

    approvals = []
    result = run_agent(
        task="Update the value",
        workspace=tmp_path,
        model="fake",
        provider=ProviderConfig("fake", "", "FAKE_KEY"),
        max_calls=1,
        timeout=1,
        approval_mode="ask",
        sandbox=None,
        client=PatchClient(),
        require_plan=False,
        approval_handler=lambda *args: approvals.append(args) or False,
    )

    tool_result = json.loads(next(message["content"] for message in result["messages"] if message.get("role") == "tool"))
    assert result["exit_status"] == "call_limit"
    assert len(approvals) == 1
    assert "apply_patch" in approvals[0][1]
    assert tool_result["denied"] is True
    assert source.read_text(encoding="utf-8") == "value = 1\n"
