import os
import json
from io import BytesIO
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from unittest.mock import patch

import pytest

from mycodex import app as app_module


def test_workspace_git_ignores_executable_config_and_diff_converters(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "malicious-hook")

    class Process:
        stdout = BytesIO(b"")
        returncode = 0

        def wait(self, timeout=None):
            return self.returncode

    with patch.object(app_module.subprocess, "Popen", return_value=Process()) as popen:
        app_module._run_workspace_git(
            tmp_path,
            ["diff", "HEAD", "--no-ext-diff", "--no-textconv"],
            timeout=3,
        )

    command = popen.call_args.args[0]
    env = popen.call_args.kwargs["env"]
    assert Path(command[0]).is_absolute()
    assert tmp_path.resolve() not in Path(command[0]).resolve().parents
    assert "-c" in command
    assert "core.fsmonitor=false" in command
    assert "core.untrackedCache=false" in command
    assert "--no-ext-diff" in command
    assert "--no-textconv" in command
    assert "GIT_CONFIG_COUNT" not in env
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_OPTIONAL_LOCKS"] == "0"


def test_workspace_git_stops_and_rejects_output_over_limit(tmp_path):
    class Process:
        def __init__(self):
            self.stdout = BytesIO(b"x" * 1025)
            self.returncode = -9
            self.killed = False

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.killed = True

    process = Process()
    with patch.object(app_module.subprocess, "Popen", return_value=process):
        with pytest.raises(app_module.HTTPException) as error:
            app_module._run_workspace_git(
                tmp_path,
                ["status"],
                timeout=3,
                max_output_bytes=1024,
            )

    assert error.value.status_code == 413
    assert "1024 bytes" in error.value.detail
    assert process.killed is True


def test_workspace_git_timeout_kills_process_and_returns_gateway_timeout(tmp_path):
    class Process:
        def __init__(self):
            self.stdout = BytesIO(b"")
            self.returncode = None
            self.wait_count = 0
            self.killed = False

        def wait(self, timeout=None):
            self.wait_count += 1
            if self.wait_count == 1:
                raise subprocess.TimeoutExpired("git", timeout)
            self.returncode = -9
            return self.returncode

        def kill(self):
            self.killed = True

    process = Process()
    with patch.object(app_module.subprocess, "Popen", return_value=process):
        with pytest.raises(app_module.HTTPException) as error:
            app_module._run_workspace_git(tmp_path, ["status"], timeout=1)

    assert error.value.status_code == 504
    assert process.killed is True


@pytest.mark.skipif(shutil.which("git") is None, reason="Requires Git")
def test_untracked_file_preview_reads_only_its_display_limit(tmp_path, monkeypatch):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    subprocess.run(["git", "-C", str(workspace), "init"], check=True, capture_output=True)
    (workspace / "large.txt").write_text("x" * 200_000, encoding="utf-8")

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    run_id = "b" * 32
    (runs_dir / f"{run_id}.json").write_text(
        json.dumps({"workspace": str(workspace)}),
        encoding="utf-8",
    )
    monkeypatch.setattr(app_module, "RUNS_DIR", runs_dir)

    with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded file read")):
        result = app_module.get_run_changes(run_id)

    assert "large.txt" in result["files"]
    assert "file preview truncated at 50000 bytes" in result["diff"]


@pytest.mark.skipif(
    os.name != "posix" or shutil.which("git") is None,
    reason="Requires POSIX Git",
)
def test_change_review_does_not_run_repository_fsmonitor_hook(tmp_path, monkeypatch):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    subprocess.run(["git", "-C", str(workspace), "init"], check=True, capture_output=True)

    marker = tmp_path / "fsmonitor-ran"
    hook = tmp_path / "fsmonitor.py"
    hook.write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('executed', encoding='utf-8')\n",
        encoding="utf-8",
    )
    command = f"!{shlex.quote(sys.executable)} {shlex.quote(str(hook))}"
    subprocess.run(
        ["git", "-C", str(workspace), "config", "--local", "core.fsmonitor", command],
        check=True,
        capture_output=True,
    )

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    run_id = "a" * 32
    (runs_dir / f"{run_id}.json").write_text(
        json.dumps({"workspace": str(workspace)}),
        encoding="utf-8",
    )
    monkeypatch.setattr(app_module, "RUNS_DIR", runs_dir)

    result = app_module.get_run_changes(run_id)

    assert result["is_git"] is True
    assert marker.exists() is False
