"""Run workspace commands in disposable, resource-limited Docker containers."""

import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from typing import Any
import uuid


class DockerSandbox:
    max_output_bytes = 262_144

    def __init__(
        self,
        image: str = "python:3.12-slim",
        memory: str = "1g",
        cpus: str = "1",
        pids_limit: int = 128,
        network_enabled: bool = False,
    ) -> None:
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
    ) -> dict[str, Any]:
        workspace = workspace.resolve()
        if not workspace.is_dir():
            return self._error("Workspace directory does not exist.")

        container_name = f"mycodex-{uuid.uuid4().hex[:12]}"
        cid_path = Path(tempfile.gettempdir()) / f"{container_name}.cid"
        docker_command = [
            "docker", "run", "--rm",
            "--pull=never",
            "--name", container_name,
            "--cidfile", str(cid_path),
            "--network", "bridge" if self.network_enabled else "none",
            "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
            "--memory", self.memory,
            "--memory-swap", self.memory,
            "--cpus", self.cpus,
            "--pids-limit", str(self.pids_limit),
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--mount", f"type=bind,source={workspace},target=/workspace",
            "--workdir", "/workspace",
            self.image,
            "sh", "-lc",
            'sh -lc "$1" > /tmp/mycodex-command-output 2>&1; status=$?; '
            'head -c 262144 /tmp/mycodex-command-output; '
            'bytes=$(wc -c < /tmp/mycodex-command-output); '
            'if [ "$bytes" -gt 262144 ]; then printf "\\n[output truncated at 256 KiB]"; fi; '
            'exit "$status"',
            "mycodex-command", command,
        ]
        if os.name != "nt" and hasattr(os, "getuid"):
            user_id = f"{os.getuid()}:{os.getgid()}"
            docker_command[2:2] = ["--user", user_id]

        process: subprocess.Popen[str] | None = None
        try:
            process = subprocess.Popen(
                docker_command,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            deadline = time.monotonic() + timeout
            while True:
                if cancel_event and cancel_event.is_set():
                    self._stop_container(container_name)
                    if process.poll() is None:
                        process.kill()
                    output, _ = process.communicate()
                    return {
                        "ok": False,
                        "output": output,
                        "returncode": None,
                        "timed_out": False,
                        "cancelled": True,
                        "sandbox": "docker",
                    }
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(docker_command, timeout)
                try:
                    output, _ = process.communicate(timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            return {
                "ok": process.returncode == 0,
                "output": output,
                "returncode": process.returncode,
                "timed_out": False,
                "sandbox": "docker",
            }
        except subprocess.TimeoutExpired as exc:
            self._stop_container(container_name)
            if process is not None:
                try:
                    output, _ = process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    output, _ = process.communicate()
            else:
                output = exc.stdout or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            return {
                "ok": False,
                "output": output,
                "returncode": None,
                "timed_out": True,
                "sandbox": "docker",
            }
        except OSError as exc:
            return self._error(
                f"Could not start Docker. Install and start Docker Desktop. Details: {exc}"
            )
        finally:
            try:
                cid_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _stop_container(self, name: str) -> None:
        try:
            subprocess.run(
                ["docker", "rm", "--force", name],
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
