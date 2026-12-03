import json
import tempfile
import unittest
from pathlib import Path

from tools import dispatch_tool


class FakeSandbox:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def run(self, command, workspace, timeout, cancel_event=None):
        self.calls.append((command, workspace, timeout))
        return self.result


class ToolDispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp_directory.name)

    def tearDown(self):
        self.temp_directory.cleanup()

    def dispatch_with(self, sandbox, command="echo hello", timeout=3):
        return dispatch_tool(
            "run_command",
            json.dumps({"command": command}),
            self.workspace,
            timeout,
            sandbox=sandbox,
        )

    def test_run_command_forwards_command_workspace_and_timeout(self):
        expected = {
            "ok": True,
            "output": "tool works",
            "returncode": 0,
            "timed_out": False,
        }
        sandbox = FakeSandbox(expected)

        result = self.dispatch_with(sandbox, "python -c print(42)", timeout=8)

        self.assertIs(result, expected)
        self.assertEqual(sandbox.calls, [("python -c print(42)", self.workspace, 8)])

    def test_run_command_preserves_nonzero_exit_result(self):
        expected = {
            "ok": False,
            "output": "expected failure",
            "returncode": 7,
            "timed_out": False,
        }

        result = self.dispatch_with(FakeSandbox(expected))

        self.assertEqual(result, expected)
        self.assertEqual(result["returncode"], 7)

    def test_run_command_preserves_timeout_result(self):
        expected = {
            "ok": False,
            "output": "partial output",
            "returncode": None,
            "timed_out": True,
        }

        result = self.dispatch_with(FakeSandbox(expected), timeout=1)

        self.assertEqual(result, expected)
        self.assertTrue(result["timed_out"])

    def test_rejects_invalid_json_before_invoking_sandbox(self):
        sandbox = FakeSandbox({"ok": True})

        result = dispatch_tool("run_command", "{not json", self.workspace, 3, sandbox)

        self.assertFalse(result["ok"])
        self.assertIn("Invalid tool arguments JSON", result["error"])
        self.assertEqual(sandbox.calls, [])

    def test_rejects_unknown_tool(self):
        result = dispatch_tool(
            "delete_everything",
            json.dumps({"command": "echo no"}),
            self.workspace,
            3,
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "Unknown tool: delete_everything")

    def test_finish_task_rejects_empty_or_extra_arguments(self):
        empty_result = dispatch_tool(
            "finish_task", json.dumps({"summary": ""}), self.workspace, 3
        )
        extra_result = dispatch_tool(
            "finish_task",
            json.dumps({"summary": "done", "unexpected": True}),
            self.workspace,
            3,
        )

        self.assertFalse(empty_result["ok"])
        self.assertIn("non-empty", empty_result["error"])
        self.assertFalse(extra_result["ok"])
        self.assertIn("exactly one argument", extra_result["error"])


if __name__ == "__main__":
    unittest.main()
