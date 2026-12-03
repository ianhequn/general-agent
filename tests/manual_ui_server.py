"""Loopback-only fake-model server for browser acceptance and manual UI checks."""

import argparse
import json
from pathlib import Path
import time

import uvicorn

from mycodex import app as web_app
from mycodex.providers import NormalizedMessage, ProviderConfig

PULLED_IMAGES = {"python:3.12-slim"}


class FakeClient:
    def __init__(self) -> None:
        self.calls = 0

    def query_model(self, model, _messages, _tools):
        self.calls += 1
        print(f"Fake Provider request: model={model}, call={self.calls}", flush=True)
        if model == "fake-stream":
            if self.calls == 1:
                name = "submit_plan"
                arguments = {
                    "summary": "Run a command and observe its output as it arrives.",
                    "steps": ["Run and verify a streaming command"],
                }
                call_id = "stream-plan"
            elif self.calls in {2, 4}:
                name = "update_plan"
                status = "in_progress" if self.calls == 2 else "completed"
                arguments = {"steps": [{"id": 1, "status": status}]}
                call_id = f"stream-progress-{self.calls}"
            elif self.calls == 3:
                name = "run_command"
                arguments = {"command": "stream-demo"}
                call_id = "stream-command"
            else:
                name = "finish_task"
                arguments = {"summary": "Streaming output was observed."}
                call_id = "stream-finish"
        elif model == "fake-xss":
            if self.calls == 1:
                name = "submit_plan"
                arguments = {
                    "summary": '<img src=x onerror="window.__mycodexXss=1"> plan',
                    "steps": ["Render hostile-looking model text as text"],
                }
                call_id = "xss-plan"
            elif self.calls in {2, 3}:
                name = "update_plan"
                status = "in_progress" if self.calls == 2 else "completed"
                arguments = {"steps": [{"id": 1, "status": status}]}
                call_id = f"xss-progress-{self.calls}"
            else:
                name = "finish_task"
                arguments = {
                    "summary": '<svg onload="window.__mycodexXss=2"> hostile summary',
                }
                call_id = "xss-finish"
        elif model == "fake-resume":
            is_resuming = any(
                message.get("role") == "user"
                and "Continue from the saved conversation" in message.get("content", "")
                for message in _messages
            )
            if is_resuming:
                name = "finish_task"
                arguments = {"summary": "Fake UI session resumed and finished."}
                call_id = "resume-finish"
            elif self.calls == 1:
                name = "list_files"
                arguments = {"path": "."}
                call_id = "resume-inspect"
            else:
                raise RuntimeError("Simulated interruption for the browser resume flow.")
        elif self.calls == 1:
            name = "submit_plan"
            arguments = {
                "summary": "Inspect the task, make the requested change, and verify it.",
                "steps": ["Make and verify the requested change"],
            }
            call_id = "review-plan"
        elif self.calls in {2, 4}:
            name = "update_plan"
            status = "in_progress" if self.calls == 2 else "completed"
            arguments = {"steps": [{"id": 1, "status": status}]}
            call_id = f"plan-progress-{self.calls}"
        elif model == "fake-cancel":
            name = "run_command"
            arguments = {
                "command": "python -c \"from pathlib import Path; Path('cancel-executed').write_text('bad')\""
            }
            call_id = "cancel-command"
        elif model == "fake-diff" and self.calls == 3:
            name = "apply_patch"
            arguments = {
                "path": "approved.txt",
                "edits": [
                    {"old_text": "approval worked", "new_text": "approval changed"},
                    {"old_text": "\n", "new_text": "\nverified\n"},
                ],
            }
            call_id = "change-file"
        elif model == "fake-replace" and self.calls == 3:
            name = "replace_in_file"
            arguments = {
                "path": "approved.txt",
                "old_text": "approval changed",
                "new_text": '<img src=x onerror="window.__mycodexXss=3"> replacement',
            }
            call_id = "replace-file"
        elif model == "fake-invalid-patch" and self.calls == 3:
            name = "apply_patch"
            arguments = {"path": "approved.txt", "edits": [None]}
            call_id = "invalid-patch"
        elif model == "fake-large-write" and self.calls == 3:
            name = "write_file"
            arguments = {"path": "large.txt", "content": "x" * 600_000}
            call_id = "large-write"
        elif model == "fake-large-write-unavailable" and self.calls == 3:
            name = "write_file"
            arguments = {"path": "large-denied.txt", "content": "x" * 600_000}
            call_id = "large-write-unavailable"
        elif self.calls == 3:
            name = "write_file"
            arguments = {"path": "approved.txt", "content": "approval worked\n"}
            call_id = "create-file"
        else:
            name = "finish_task"
            arguments = {"summary": "Fake UI task finished after approval."}
            call_id = "finish-task"
        print(f"Fake Provider tool: model={model}, name={name}, call={self.calls}", flush=True)
        content = (
            "I checked the task and will now propose a plan."
            if model == "fake-approve" and self.calls == 1
            else None
        )
        return NormalizedMessage(content, [{
            "id": call_id,
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }])

    def query_model_stream(self, model, messages, tools, on_text_delta):
        if model == "fake-stream-error":
            self.calls += 1
            on_text_delta("Partial model text before the provider stream fails.")
            time.sleep(0.15)
            raise RuntimeError("Simulated Provider stream interruption.")
        if model == "fake-stream-cancel":
            self.calls += 1
            on_text_delta("Partial model text before cancellation.")
            time.sleep(5)
            on_text_delta(" This late provider chunk must be ignored.")
            return NormalizedMessage(
                "Partial model text before cancellation. This late provider chunk must be ignored.",
                [{
                    "id": "late-plan-after-cancel",
                    "function": {
                        "name": "submit_plan",
                        "arguments": json.dumps({
                            "summary": "This plan must not reach the UI after cancellation.",
                            "steps": ["This must not execute"],
                        }),
                    },
                }],
            )
        message = self.query_model(model, messages, tools)
        if message.content:
            first = message.content[:18]
            remainder = message.content[18:]
            on_text_delta(first)
            if model == "fake-approve" and self.calls == 1:
                time.sleep(0.5)
            if remainder:
                on_text_delta(remainder)
        return message


class FakeSandbox:
    def __init__(self, **_settings):
        pass

    def run(self, command, _workspace, _timeout, cancel_event=None, on_output=None):
        if cancel_event and cancel_event.is_set():
            return {
                "ok": False,
                "output": "",
                "returncode": None,
                "timed_out": False,
                "cancelled": True,
                "sandbox": "fake",
            }
        if command == "stream-demo":
            output = "first live chunk\nsecond live chunk\n"
            if on_output:
                on_output("first live chunk\n")
                time.sleep(0.6)
                on_output("second live chunk\n")
            return {
                "ok": True,
                "output": output,
                "returncode": 0,
                "timed_out": False,
                "sandbox": "fake",
            }
        return {
            "ok": True,
            "output": "",
            "returncode": 0,
            "timed_out": False,
            "sandbox": "fake",
        }


class DelayedPullStream:
    def __init__(self):
        self.chunks = iter((b"Pulling image manifest\n", b"Downloading layer 1/1\n"))

    def read(self, _size):
        try:
            chunk = next(self.chunks)
        except StopIteration:
            return b""
        time.sleep(1.2)
        return chunk

    def close(self):
        pass


class FakePullProcess:
    def __init__(self):
        self.stdout = DelayedPullStream()
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9


def fake_docker_run(command, **_kwargs):
    from types import SimpleNamespace

    is_info = command[1] == "info"
    image_available = command[-1] in PULLED_IMAGES
    return SimpleNamespace(
        returncode=0 if is_info or image_available else 1,
        stdout="29.6.1" if is_info else "",
    )


def fake_docker_popen(command, **_kwargs):
    PULLED_IMAGES.add(command[-1])
    return FakePullProcess()


def fake_create_client(provider_name, base_url=None, api_key_env=None):
    provider = ProviderConfig(
        provider_name,
        base_url or "https://example.invalid/v1",
        api_key_env or "FAKE_KEY",
        "fake-model",
    )
    return FakeClient(), provider


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--runs-dir", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")

    web_app.RUNS_DIR = args.runs_dir.resolve()
    web_app.create_client = fake_create_client
    web_app.DockerSandbox = FakeSandbox
    web_app.DOCKER_RUN = fake_docker_run
    web_app.DOCKER_POPEN = fake_docker_popen
    host_executable_resolver = web_app.find_host_executable
    web_app.find_host_executable = lambda name, workspace=None: (
        "docker" if name == "docker" else host_executable_resolver(name, workspace)
    )
    uvicorn.run(web_app.app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

