import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

from agent import run_agent
from providers import ProviderConfig


class FakeMessage:
    def __init__(self, calls=None, content=None):
        self.role = "assistant"
        self.content = content
        self.tool_calls = calls or []

    def model_dump(self, exclude_none=True):
        data = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            data["tool_calls"] = [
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
        return data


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
        message = self.messages.pop(0)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeSandbox:
    def __init__(self):
        self.commands = []

    def run(self, command, workspace, timeout, cancel_event=None):
        self.commands.append(command)
        return {"ok": True, "output": "ok", "returncode": 0, "timed_out": False}


class AgentLoopTests(unittest.TestCase):
    def setUp(self):
        self.provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_API_KEY")
        self.workspace = Path(tempfile.mkdtemp())

    def make_client(self, *messages):
        completions = FakeCompletions(messages)
        return SimpleNamespace(chat=SimpleNamespace(completions=completions)), completions

    def run_agent(self, client, sandbox, **kwargs):
        return run_agent(
            task="inspect the project",
            workspace=self.workspace,
            model="fake-model",
            provider=self.provider,
            max_calls=kwargs.pop("max_calls", 5),
            timeout=5,
            approval_mode="ask",
            sandbox=sandbox,
            client=client,
            **kwargs,
        )

    def test_tool_result_is_paired_with_tool_call_id_and_can_finish(self):
        client, completions = self.make_client(
            FakeMessage([tool_call("call-1", "run_command", {"command": "echo ok"})]),
            FakeMessage([tool_call("call-2", "finish_task", {"summary": "done"})]),
        )
        sandbox = FakeSandbox()
        checkpoints = []
        result = self.run_agent(
            client,
            sandbox,
            approval_handler=lambda *_: True,
            checkpoint_handler=lambda value: checkpoints.append(json.loads(json.dumps(value))),
        )

        self.assertEqual(result["exit_status"], "project_done")
        self.assertEqual(result["summary"], "done")
        self.assertEqual(sandbox.commands, ["echo ok"])
        tool_messages = [message for message in result["messages"] if message["role"] == "tool"]
        self.assertEqual([message["tool_call_id"] for message in tool_messages], ["call-1", "call-2"])
        self.assertEqual(len(completions.requests), 2)
        self.assertTrue(checkpoints)

    def test_denied_command_is_not_executed(self):
        client, _ = self.make_client(
            FakeMessage([tool_call("call-1", "run_command", {"command": "danger"})]),
            FakeMessage([tool_call("call-2", "finish_task", {"summary": "stopped"})]),
        )
        sandbox = FakeSandbox()
        result = self.run_agent(client, sandbox, approval_handler=lambda *_: False)

        self.assertEqual(sandbox.commands, [])
        denied = next(message for message in result["messages"] if message["role"] == "tool")
        self.assertIn('"denied": true', denied["content"])

    def test_cancel_before_model_call_makes_no_request(self):
        client, completions = self.make_client()
        import threading
        cancel_event = threading.Event()
        cancel_event.set()

        result = self.run_agent(client, FakeSandbox(), cancel_event=cancel_event)

        self.assertEqual(result["exit_status"], "cancelled")
        self.assertEqual(completions.requests, [])

    def test_cancel_during_model_request_prevents_tool_execution(self):
        import threading
        cancel_event = threading.Event()

        class CancelAfterResponse(FakeCompletions):
            def create(self, **kwargs):
                response = super().create(**kwargs)
                cancel_event.set()
                return response

        completions = CancelAfterResponse([
            FakeMessage([tool_call("call-1", "run_command", {"command": "echo no"})]),
        ])
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        sandbox = FakeSandbox()

        result = self.run_agent(client, sandbox, cancel_event=cancel_event)

        self.assertEqual(result["exit_status"], "cancelled")
        self.assertEqual(sandbox.commands, [])


if __name__ == "__main__":
    unittest.main()
