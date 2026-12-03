from pathlib import Path, PureWindowsPath
import io
import os
import stat
import subprocess
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mycodex.sandbox import DockerSandbox, docker_bind_mount_spec
import mycodex.sandbox as sandbox_module


class FinishedProcess:
    def __init__(self, output=b"2 passed\n"):
        self.returncode = 0
        self.stdout = io.BytesIO(output)

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode


class SandboxCommandTests(unittest.TestCase):
    def test_mount_spec_keeps_csv_delimiters_inside_workspace_path(self):
        import csv
        import io

        workspace = Path('/tmp/workspace,source=/etc,"quoted"')
        spec = docker_bind_mount_spec(workspace)

        self.assertEqual(
            next(csv.reader(io.StringIO(spec))),
            ["type=bind", f"source={workspace}", "target=/workspace"],
        )

    def test_mount_spec_preserves_windows_drive_path_and_csv_delimiters(self):
        import csv

        workspace = PureWindowsPath('C:/Users/Ada, Research/"my project"')
        spec = docker_bind_mount_spec(workspace)

        self.assertEqual(
            next(csv.reader(io.StringIO(spec))),
            ["type=bind", f"source={workspace}", "target=/workspace"],
        )

    def test_windows_command_does_not_pass_posix_host_user(self):
        with (
            patch("mycodex.sandbox.os", SimpleNamespace(name="nt")),
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", return_value=FinishedProcess()) as popen,
        ):
            result = DockerSandbox().run("echo sandboxed", Path.cwd(), timeout=5)

        command = popen.call_args.args[0]
        self.assertTrue(result["ok"])
        self.assertNotIn("--user", command)

    def test_oversized_command_is_rejected_before_starting_docker(self):
        with patch("mycodex.sandbox.subprocess.Popen") as popen:
            result = DockerSandbox().run("x" * (DockerSandbox.max_command_bytes + 1), Path.cwd(), timeout=5)

        self.assertFalse(result["ok"])
        self.assertIn("64 KiB", result["error"])
        popen.assert_not_called()

    def test_cidfile_uses_private_temp_directory_and_cleans_it_after_run(self):
        captured = {}

        def inspect_cid_directory(command, **_kwargs):
            cid_path = Path(command[command.index("--cidfile") + 1])
            captured["cid_path"] = cid_path
            captured["mode"] = stat.S_IMODE(cid_path.parent.stat().st_mode)
            return FinishedProcess()

        with (
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", side_effect=inspect_cid_directory),
        ):
            result = DockerSandbox().run("echo sandboxed", Path.cwd(), timeout=5)

        self.assertTrue(result["ok"])
        self.assertEqual(captured["cid_path"].name, "container.cid")
        self.assertFalse(captured["cid_path"].parent.exists())
        if os.name != "nt":
            self.assertEqual(captured["mode"], 0o700)

    def test_container_has_default_isolation_flags_and_only_workspace_mount(self):
        workspace = Path.cwd()
        with (
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", return_value=FinishedProcess()) as popen,
        ):
            result = DockerSandbox().run("python -m pytest -q", workspace, timeout=5)

        command = popen.call_args.args[0]
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["sandbox"], "docker")
        self.assertIn("none", command[command.index("--network") + 1])
        self.assertIn("--read-only", command)
        self.assertIn("/tmp:rw,noexec,nosuid,size=256m", command)
        self.assertEqual(command[command.index("--memory") + 1], "1g")
        self.assertEqual(command[command.index("--memory-swap") + 1], "1g")
        self.assertEqual(command[command.index("--pids-limit") + 1], "128")
        self.assertEqual(command[command.index("--cap-drop") + 1], "ALL")
        self.assertEqual(command[command.index("--security-opt") + 1], "no-new-privileges")
        if os.name != "nt":
            self.assertEqual(
                command[command.index("--user") + 1],
                f"{os.getuid()}:{os.getgid()}",
            )
        else:
            self.assertNotIn("--user", command)
        mounts = [command[index + 1] for index, value in enumerate(command[:-1]) if value == "--mount"]
        self.assertEqual(mounts, [f"type=bind,source={workspace.resolve()},target=/workspace"])
        self.assertNotIn("/var/run/docker.sock", " ".join(command))

    def test_missing_docker_executable_fails_closed_before_process_start(self):
        with (
            patch("mycodex.sandbox.find_host_executable", return_value=None),
            patch("mycodex.sandbox.subprocess.Popen") as popen,
        ):
            result = DockerSandbox().run("echo sandboxed", Path.cwd(), timeout=5)

        self.assertFalse(result["ok"])
        self.assertIn("Docker CLI was not found", result["error"])
        popen.assert_not_called()

    def test_docker_run_uses_the_resolved_absolute_executable(self):
        resolved_docker = Path.cwd() / "trusted-bin" / "docker.exe"
        with (
            patch(
                "mycodex.sandbox.find_host_executable",
                return_value=str(resolved_docker),
            ),
            patch(
                "mycodex.sandbox.subprocess.Popen",
                return_value=FinishedProcess(),
            ) as popen,
        ):
            result = DockerSandbox().run("echo sandboxed", Path.cwd(), timeout=5)

        self.assertTrue(result["ok"])
        self.assertEqual(popen.call_args.args[0][0], str(resolved_docker))

    def test_network_is_enabled_only_when_explicitly_configured(self):
        process = FinishedProcess()
        with (
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", return_value=process) as popen,
        ):
            result = DockerSandbox(network_enabled=True).run("true", Path.cwd(), timeout=5)

        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("--network") + 1], "bridge")
        self.assertTrue(result["ok"])

    def test_timeout_kills_named_container(self):
        class BlockingStream:
            def __init__(self, stopped):
                self.stopped = stopped

            def read(self, _size):
                self.stopped.wait(timeout=5)
                return b""

        class HangingProcess:
            def __init__(self):
                self.returncode = None
                self.stopped = threading.Event()
                self.stdout = BlockingStream(self.stopped)

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                if self.returncode is not None:
                    return self.returncode
                if not self.stopped.wait(timeout=timeout):
                    raise subprocess.TimeoutExpired("docker", timeout)
                return self.returncode

            def kill(self):
                self.returncode = -9
                self.stopped.set()

        with (
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", return_value=HangingProcess()),
            patch("mycodex.sandbox.subprocess.run") as docker_rm,
        ):
            result = DockerSandbox().run("sleep 100", Path.cwd(), timeout=1)

        self.assertTrue(result["timed_out"])
        self.assertEqual(docker_rm.call_args.args[0][:3], ["docker", "rm", "--force"])

    def test_cancellation_removes_container_and_returns_cancelled_result(self):
        class RunningProcess:
            def __init__(self):
                self.returncode = None
                self.stdout = io.BytesIO(b"stopped")

            def poll(self):
                return self.returncode

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return self.returncode

        cancel_event = threading.Event()
        cancel_event.set()
        with (
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", return_value=RunningProcess()),
            patch("mycodex.sandbox.subprocess.run") as docker_rm,
        ):
            result = DockerSandbox().run(
                "sleep 100", Path.cwd(), timeout=5, cancel_event=cancel_event
            )

        self.assertTrue(result["cancelled"])
        self.assertEqual(result["output"], "stopped")
        self.assertEqual(docker_rm.call_args.args[0][:3], ["docker", "rm", "--force"])

    def test_keyboard_interrupt_stops_container_and_returns_cancelled_result(self):
        class RunningProcess:
            def __init__(self):
                self.returncode = None
                self.stdout = io.BytesIO(b"partial output")
                self.killed = False
                self.interrupt_once = True

            def poll(self):
                return self.returncode

            def kill(self):
                self.killed = True
                self.returncode = -9

            def wait(self, timeout=None):
                if self.interrupt_once:
                    self.interrupt_once = False
                    raise KeyboardInterrupt
                return self.returncode

        process = RunningProcess()
        with (
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", return_value=process),
            patch("mycodex.sandbox.subprocess.run") as docker_rm,
        ):
            result = DockerSandbox().run("sleep 100", Path.cwd(), timeout=5)

        self.assertTrue(result["cancelled"])
        self.assertEqual(result["output"], "partial output")
        self.assertTrue(process.killed)
        self.assertEqual(docker_rm.call_args.args[0][:3], ["docker", "rm", "--force"])

    def test_output_is_streamed_before_process_exit(self):
        chunks = queue.Queue()
        process_finished = threading.Event()
        streamed = []
        results = []

        class QueueStream:
            def read(self, _size):
                chunk = chunks.get(timeout=2)
                return chunk or b""

        class StreamingProcess:
            def __init__(self):
                self.stdout = QueueStream()
                self.returncode = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                if not process_finished.wait(timeout=timeout):
                    raise subprocess.TimeoutExpired("docker", timeout)
                self.returncode = 0
                return self.returncode

        process = StreamingProcess()
        worker = threading.Thread(target=lambda: results.append(
            DockerSandbox().run(
                "echo live", Path.cwd(), timeout=5, on_output=streamed.append
            )
        ))
        with (
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", return_value=process),
        ):
            worker.start()
            chunks.put(b"first line\n")
            self.assertTrue(_wait_for(lambda: streamed, timeout=2))
            self.assertEqual(streamed, ["first line\n"])
            self.assertTrue(worker.is_alive(), "output should arrive before process exit")
            chunks.put(b"second line\n")
            chunks.put(None)
            process_finished.set()
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]["output"], "first line\nsecond line\n")

    def test_output_stream_and_return_value_are_limited_to_256_kib(self):
        maximum = DockerSandbox.max_output_bytes
        streamed = []
        process = FinishedProcess(b"x" * (maximum + 8192))

        with (
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", return_value=process),
        ):
            result = DockerSandbox().run(
                "emit a large result", Path.cwd(), timeout=5, on_output=streamed.append
            )

        self.assertTrue(result["ok"])
        self.assertEqual(len("".join(streamed).encode("utf-8")), maximum)
        self.assertEqual(
            result["output"],
            "x" * maximum + "\n[output truncated at 256 KiB]",
        )

    def test_invalid_utf8_output_is_replaced_without_failing(self):
        process = FinishedProcess(b"before\xffafter")

        with (
            patch("mycodex.sandbox.find_host_executable", return_value="docker"),
            patch("mycodex.sandbox.subprocess.Popen", return_value=process),
        ):
            result = DockerSandbox().run("emit invalid bytes", Path.cwd(), timeout=5)

        self.assertTrue(result["ok"])
        self.assertEqual(result["output"], "before\ufffdafter")


def _wait_for(predicate, timeout):
    deadline = __import__("time").monotonic() + timeout
    while __import__("time").monotonic() < deadline:
        if predicate():
            return True
        __import__("time").sleep(0.01)
    return bool(predicate())


if __name__ == "__main__":
    unittest.main()
