import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from agent import run_agent
from providers import ProviderConfig


class FakeMessage:
    def __init__(self, calls):
        self.role = "assistant"
        self.content = None
        self.tool_calls = calls

    def model_dump(self, exclude_none=True):
        return {
            "role": self.role,
            "content": self.content,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in self.tool_calls
            ],
        }


def tool_call(call_id, name, arguments):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


class FakeCompletions:
    def __init__(self, messages):
        self.messages = list(messages)
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=self.messages.pop(0))]
        )


class FakeSandbox:
    def __init__(self):
        self.commands = []

    def run(self, command, workspace, timeout, cancel_event=None):
        self.commands.append((command, workspace, timeout))
        return {"ok": True, "output": "42", "returncode": 0, "timed_out": False}


class AgentLoopTests(unittest.TestCase):
    def setUp(self):
        self.provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
        self.temp_directory = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp_directory.name)

    def tearDown(self):
        self.temp_directory.cleanup()

    def run_agent(self, completions, sandbox, *, max_calls=5):
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        return run_agent(
            task="run a test",
            workspace=self.workspace,
            model="fake-model",
            provider=self.provider,
            max_calls=max_calls,
            timeout=3,
            approval_mode="auto",
            sandbox=sandbox,
            client=client,
        )

    def test_executes_tool_and_returns_result_with_matching_id(self):
        completions = FakeCompletions([
            FakeMessage([tool_call("call_1", "run_command", {
                "command": "python -c print(42)",
            })]),
            FakeMessage([tool_call("call_2", "finish_task", {
                "summary": "test passed",
            })]),
        ])
        sandbox = FakeSandbox()

        result = self.run_agent(completions, sandbox)

        self.assertEqual(result["exit_status"], "project_done")
        self.assertEqual(result["summary"], "test passed")
        self.assertEqual(len(sandbox.commands), 1)
        tool_results = [message for message in result["messages"] if message["role"] == "tool"]
        self.assertEqual(tool_results[0]["tool_call_id"], "call_1")
        self.assertIn('"returncode": 0', tool_results[0]["content"])

    def test_returns_call_limit_without_an_extra_model_request(self):
        completions = FakeCompletions([
            FakeMessage([tool_call("call_1", "run_command", {"command": "echo hello"})]),
        ])

        result = self.run_agent(completions, FakeSandbox(), max_calls=1)

        self.assertEqual(result["exit_status"], "call_limit")
        self.assertEqual(len(completions.requests), 1)


if __name__ == "__main__":
    unittest.main()
