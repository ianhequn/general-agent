"""Run workspace commands in disposable, resource-limited Docker containers."""

import csv
import codecs
import io
import os
from pathlib import Path
import math
import queue
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
import uuid

from .host_tools import find_host_executable

CONTAINER_TMPFS = "/tmp:rw,noexec,nosuid,size=256m"  # nosec B108


def docker_bind_mount_spec(source: Path, target: str = "/workspace") -> str:
    """CSV-encode Docker mount fields so path delimiters stay inside the source."""
    encoded = io.StringIO(newline="")
    csv.writer(encoded, lineterminator="").writerow([
        "type=bind",
        f"source={source}",
        f"target={target}",
    ])
    return encoded.getvalue()


class DockerSandbox:
    max_output_bytes = 262_144
    max_command_bytes = 65_536

    def __init__(
        self,
        image: str = "python:3.12-slim",
        memory: str = "1g",
        cpus: str = "1",
        pids_limit: int = 128,
        network_enabled: bool = False,
    ) -> None:
        if not isinstance(image, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}", image
        ):
            raise ValueError("sandbox image must be a valid image reference")
        if not isinstance(memory, str) or not re.fullmatch(
            r"[1-9][0-9]*(?:[bBkKmMgG])?", memory
        ):
            raise ValueError("sandbox memory must be a positive Docker memory limit")
        try:
            cpu_limit = float(cpus)
        except (TypeError, ValueError) as exc:
            raise ValueError("sandbox CPU limit must be a positive finite number") from exc
        if not math.isfinite(cpu_limit) or cpu_limit <= 0:
            raise ValueError("sandbox CPU limit must be a positive finite number")
        if isinstance(pids_limit, bool) or not isinstance(pids_limit, int) or pids_limit <= 0:
            raise ValueError("sandbox PID limit must be a positive integer")
        if not isinstance(network_enabled, bool):
            raise ValueError("network_enabled must be a boolean")

        self.image = image
        self.memory = memory
        self.cpus = cpus
        self.pids_limit = pids_limit
        self.network_enabled = network_enabled

    def run(
        self,
        command: str,
        workspace: Path,
        timeout: int,
        cancel_event: threading.Event | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(command, str):
            return self._error("Command must be a string.")
        try:
            command_bytes = len(command.encode("utf-8"))
        except UnicodeEncodeError:
            return self._error("Command must contain valid UTF-8 text.")
        if command_bytes > self.max_command_bytes:
            return self._error("Command exceeds the 64 KiB limit.")

        workspace = workspace.resolve()
        if not workspace.is_dir():
            return self._error("Workspace directory does not exist.")
        docker_executable = find_host_executable("docker", workspace)
        if docker_executable is None:
            return self._error("Docker CLI was not found outside the workspace. Install Docker Desktop and add Docker to PATH.")

        container_name = f"mycodex-{uuid.uuid4().hex[:12]}"
        try:
            cid_directory = tempfile.TemporaryDirectory(
                prefix=f"{container_name}-",
                ignore_cleanup_errors=True,
            )
        except OSError as exc:
            return self._error(f"Could not create Docker metadata directory. Details: {exc}")
        cid_path = Path(cid_directory.name) / "container.cid"
        docker_command = [
            docker_executable, "run", "--rm",
            "--pull=never",
            "--name", container_name,
            "--cidfile", str(cid_path),
            "--network", "bridge" if self.network_enabled else "none",
            "--read-only",
            "--tmpfs", CONTAINER_TMPFS,
            "--memory", self.memory,
            "--memory-swap", self.memory,
            "--cpus", self.cpus,
            "--pids-limit", str(self.pids_limit),
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--mount", docker_bind_mount_spec(workspace),
            "--workdir", "/workspace",
            self.image,
            "sh", "-lc",
            'exec sh -lc "$1"',
            "mycodex-command", command,
        ]
        if os.name != "nt" and hasattr(os, "getuid"):
            user_id = f"{os.getuid()}:{os.getgid()}"
            docker_command[2:2] = ["--user", user_id]

        process: subprocess.Popen[bytes] | None = None
        output_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=32)
        reader: threading.Thread | None = None
        captured = bytearray()
        truncated = False
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        decoder_finished = False

        def publish(text: str) -> None:
            if text and on_output:
                try:
                    on_output(text)
                except Exception:
                    # UI/CLI event handlers must not prevent command cleanup.
                    pass

        def consume(chunk: bytes) -> None:
            nonlocal truncated
            remaining = self.max_output_bytes - len(captured)
            visible = chunk[:max(0, remaining)]
            captured.extend(visible)
            if len(visible) < len(chunk):
                truncated = True
            publish(decoder.decode(visible, final=False))

        def finish_output() -> str:
            nonlocal decoder_finished
            if not decoder_finished:
                publish(decoder.decode(b"", final=True))
                decoder_finished = True
            output = captured.decode("utf-8", errors="replace")
            if truncated:
                output += "\n[output truncated at 256 KiB]"
            return output

        def drain_after_stop() -> None:
            if reader is None:
                return
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    chunk = output_queue.get(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
                except queue.Empty:
                    if not reader.is_alive():
                        break
                    continue
                if chunk is None:
                    break
                consume(chunk)
            reader.join(timeout=0.1)

        try:
            process = subprocess.Popen(
                docker_command,
                bufsize=0,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )

            def read_output() -> None:
                try:
                    assert process is not None and process.stdout is not None
                    while chunk := process.stdout.read(8192):
                        output_queue.put(chunk)
                except OSError:
                    pass
                finally:
                    output_queue.put(None)

            reader = threading.Thread(target=read_output, name=f"{container_name}-output", daemon=True)
            reader.start()
            deadline = time.monotonic() + timeout
            while True:
                if cancel_event and cancel_event.is_set():
                    self._stop_container(container_name, docker_executable)
                    if process.poll() is None:
                        process.kill()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    drain_after_stop()
                    return {
                        "ok": False,
                        "output": finish_output(),
                        "returncode": None,
                        "timed_out": False,
                        "cancelled": True,
                        "sandbox": "docker",
                    }
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(docker_command, timeout)
                try:
                    chunk = output_queue.get(timeout=min(0.1, remaining))
                except queue.Empty:
                    continue
                if chunk is None:
                    process.wait(timeout=remaining)
                    break
                consume(chunk)
            return {
                "ok": process.returncode == 0,
                "output": finish_output(),
                "returncode": process.returncode,
                "timed_out": False,
                "sandbox": "docker",
            }
        except subprocess.TimeoutExpired as exc:
            self._stop_container(container_name, docker_executable)
            if process is not None:
                if process.poll() is None:
                    process.kill()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                drain_after_stop()
            else:
                partial = exc.stdout or b""
                if isinstance(partial, str):
                    partial = partial.encode("utf-8", errors="replace")
                consume(partial)
            return {
                "ok": False,
                "output": finish_output(),
                "returncode": None,
                "timed_out": True,
                "sandbox": "docker",
            }
        except KeyboardInterrupt:
            # A terminal interrupt can bypass the normal cancel_event path. Stop
            # both the container and its local docker CLI before returning so the
            # caller can checkpoint a normal cancelled result.
            self._stop_container(container_name, docker_executable)
            if process is not None:
                try:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        process.kill()
                        process.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                drain_after_stop()
            return {
                "ok": False,
                "output": finish_output(),
                "returncode": None,
                "timed_out": False,
                "cancelled": True,
                "sandbox": "docker",
            }
        except OSError as exc:
            return self._error(
                f"Could not start Docker. Install and start Docker Desktop. Details: {exc}"
            )
        finally:
            cid_directory.cleanup()

    def _stop_container(self, name: str, docker_executable: str | None = None) -> None:
        executable = docker_executable or find_host_executable("docker")
        if executable is None:
            return
        try:
            subprocess.run(
                [executable, "rm", "--force", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    @staticmethod
    def _error(message: str) -> dict[str, Any]:
        return {
            "ok": False,
            "output": "",
            "returncode": None,
            "timed_out": False,
            "error": message,
            "sandbox": "docker",
        }
