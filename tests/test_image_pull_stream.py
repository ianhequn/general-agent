import io
import json
import threading
from unittest.mock import patch

from fastapi.testclient import TestClient

from mycodex import app as app_module


class FakePullProcess:
    def __init__(self, output: bytes, returncode: int = 0):
        self.stdout = io.BytesIO(output)
        self._result = returncode
        self.returncode = None
        self.completed = False
        self.killed = False

    def wait(self, timeout=None):
        self.returncode = self._result
        self.completed = True
        return self.returncode

    def poll(self):
        return self.returncode if self.completed else None

    def kill(self):
        self.killed = True
        self.returncode = -9
        self._result = -9
        self.completed = True


class BlockingPullStream:
    def __init__(self):
        self.closed = threading.Event()

    def read(self, _size):
        self.closed.wait(timeout=2)
        return b""

    def close(self):
        self.closed.set()


class BlockingPullProcess(FakePullProcess):
    def __init__(self):
        super().__init__(b"")
        self.stdout = BlockingPullStream()


class DisconnectPullStream:
    def __init__(self):
        self.closed = threading.Event()
        self.read_count = 0

    def read(self, _size):
        self.read_count += 1
        if self.read_count == 1:
            return b"first progress chunk\n"
        self.closed.wait(timeout=2)
        return b""

    def close(self):
        self.closed.set()


class DisconnectPullProcess(FakePullProcess):
    def __init__(self):
        super().__init__(b"")
        self.stdout = DisconnectPullStream()

    def kill(self):
        super().kill()
        self.stdout.close()


def _events(response_text: str) -> list[dict]:
    return [
        json.loads(frame.removeprefix("data: "))
        for frame in response_text.split("\n\n")
        if frame.startswith("data: ")
    ]


def test_image_pull_fails_closed_when_docker_cli_is_not_trusted_or_available():
    with (
        patch.object(app_module, "find_host_executable", return_value=None),
        patch.object(app_module, "DOCKER_POPEN") as popen,
    ):
        events = list(app_module.image_pull_events("python:3.12-slim"))

    assert events == [{
        "type": "image.pull.finished",
        "ok": False,
        "error": "Docker CLI was not found outside the current directory. Install Docker Desktop and add Docker to PATH.",
    }]
    popen.assert_not_called()


def test_image_pull_streams_progress_then_reports_success():
    process = FakePullProcess("layer one\nlayer two\n".encode())
    with (
        patch.object(app_module, "find_host_executable", return_value="docker"),
        patch.object(app_module, "DOCKER_POPEN", return_value=process) as popen,
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post(
            "/api/sandbox/images/pull",
            json={"image": "python:3.12-slim"},
        )

    events = _events(response.text)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert [event["type"] for event in events] == [
        "image.pull.output",
        "image.pull.finished",
    ]
    assert events[0]["chunk"] == "layer one\nlayer two\n"
    assert events[-1]["ok"] is True
    assert events[-1]["image"] == "python:3.12-slim"
    popen.assert_called_once_with(
        ["docker", "pull", "python:3.12-slim"],
        bufsize=0,
        stdout=app_module.subprocess.PIPE,
        stderr=app_module.subprocess.STDOUT,
    )


def test_image_pull_failure_is_reported_in_stream():
    process = FakePullProcess(b"denied: authentication required\n", returncode=1)
    with (
        patch.object(app_module, "find_host_executable", return_value="docker"),
        patch.object(app_module, "DOCKER_POPEN", return_value=process),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post(
            "/api/sandbox/images/pull",
            json={"image": "registry.example/team/image:latest"},
        )

    events = _events(response.text)
    assert events[-1]["type"] == "image.pull.finished"
    assert events[-1]["ok"] is False
    assert events[-1]["returncode"] == 1
    assert "authentication required" in "".join(
        event.get("chunk", "") for event in events
    )


def test_image_pull_stream_bounds_total_output():
    process = FakePullProcess(b"x" * (app_module.MAX_IMAGE_PULL_OUTPUT_BYTES + 8192))
    with (
        patch.object(app_module, "find_host_executable", return_value="docker"),
        patch.object(app_module, "DOCKER_POPEN", return_value=process),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post(
            "/api/sandbox/images/pull",
            json={"image": "python:3.12-slim"},
        )

    events = _events(response.text)
    output = "".join(event.get("chunk", "") for event in events)
    assert len(output) == app_module.MAX_IMAGE_PULL_OUTPUT_BYTES
    assert events[-1]["truncated"] is True
    assert events[-1]["ok"] is True


def test_image_pull_timeout_kills_docker_process():
    process = BlockingPullProcess()
    with (
        patch.object(app_module, "find_host_executable", return_value="docker"),
        patch.object(app_module, "IMAGE_PULL_TIMEOUT_SECONDS", 0.05),
        patch.object(app_module, "DOCKER_POPEN", return_value=process),
        TestClient(app_module.app, base_url="http://127.0.0.1") as http,
    ):
        response = http.post(
            "/api/sandbox/images/pull",
            json={"image": "python:3.12-slim"},
        )

    events = _events(response.text)
    assert events[-1]["type"] == "image.pull.finished"
    assert events[-1]["ok"] is False
    assert "timed out" in events[-1]["error"]
    assert process.killed


def test_closing_image_pull_stream_kills_process_and_reader_thread():
    process = DisconnectPullProcess()
    with (
        patch.object(app_module, "find_host_executable", return_value="docker"),
        patch.object(app_module, "DOCKER_POPEN", return_value=process),
    ):
        events = app_module.image_pull_events("python:3.12-slim")
        assert next(events) == {
            "type": "image.pull.output",
            "chunk": "first progress chunk\n",
        }
        events.close()

    assert process.killed
    assert process.stdout.closed.is_set()


def test_only_one_image_pull_runs_at_a_time_and_lock_is_released():
    process = DisconnectPullProcess()
    next_process = FakePullProcess(b"third pull\n")
    with patch.object(
        app_module, "find_host_executable", return_value="docker"
    ), patch.object(
        app_module,
        "DOCKER_POPEN",
        side_effect=[process, next_process],
    ) as popen:
        first = app_module.image_pull_events("python:first")
        assert next(first)["type"] == "image.pull.output"

        second_events = list(app_module.image_pull_events("python:second"))
        assert second_events == [{
            "type": "image.pull.finished",
            "ok": False,
            "error": "Another sandbox image pull is already in progress.",
        }]
        first.close()

        next_events = list(app_module.image_pull_events("python:third"))

    assert process.killed
    assert len(next_events) == 2
    assert next_events[-1]["type"] == "image.pull.finished"
    assert popen.call_count == 2
