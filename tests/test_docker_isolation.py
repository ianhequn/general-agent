"""Live Docker checks; never pull images or start Docker implicitly."""

import json
import os
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from mycodex.sandbox import DockerSandbox
import mycodex.sandbox as sandbox_module
import mycodex.eval_runner as eval_runner_module
from mycodex.eval_runner import _check_docker_image, load_eval_cases, run_evaluation
from mycodex.providers import NormalizedMessage, ProviderConfig


def _docker_fixture_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        daemon = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            timeout=3,
            check=False,
        )
        image = subprocess.run(
            ["docker", "image", "inspect", "python:3.12-slim"],
            capture_output=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return daemon.returncode == 0 and image.returncode == 0


pytestmark = pytest.mark.skipif(
    not _docker_fixture_ready(),
    reason="Requires a running Docker Engine and a pre-pulled python:3.12-slim image.",
)


class _FixAdditionClient:
    def __init__(self):
        self.request_count = 0
        self.calls = [
            ("submit_plan", {"summary": "Fix addition", "steps": ["Correct add and verify"]}),
            ("update_plan", {"steps": [{"id": 1, "status": "in_progress"}]}),
            ("replace_in_file", {
                "path": "calculator.py",
                "old_text": "return left - right",
                "new_text": "return left + right",
            }),
            ("run_command", {"command": "python -m unittest -v"}),
            ("update_plan", {"steps": [{"id": 1, "status": "completed"}]}),
            ("finish_task", {"summary": "Addition fixed and tests passed"}),
        ]

    def query_model(self, _model, _messages, _tools):
        self.request_count += 1
        name, arguments = self.calls.pop(0)
        return NormalizedMessage(
            None,
            [{
                "id": f"docker-eval-{self.request_count}",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }],
            usage={"input_tokens": 10, "output_tokens": 5},
        )


@pytest.mark.parametrize("case", load_eval_cases(), ids=lambda case: case.id)
def test_eval_fixture_baseline_fails_for_the_expected_reason(tmp_path, case):
    """Catch stale eval fixtures before they can waste real model requests."""
    workspace = tmp_path / case.id
    workspace.mkdir()
    for relative_name, content in case.files.items():
        path = workspace.joinpath(*relative_name.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    result = DockerSandbox(network_enabled=False).run(
        case.verify_command,
        workspace,
        timeout=15,
    )

    assert result["timed_out"] is False, result
    assert result["returncode"] not in {None, 0, 125, 126, 127}, result
    assert any(marker in result["output"] for marker in case.baseline_markers), result


def test_eval_agent_fixes_fixture_and_docker_verifies_result_without_provider_api(monkeypatch):
    case = next(case for case in load_eval_cases() if case.id == "calculator-add")
    client = _FixAdditionClient()
    docker_version = _check_docker_image("python:3.12-slim")
    sandbox_results = []
    original_run = DockerSandbox.run
    trajectories = []
    original_agent = eval_runner_module.run_agent

    def record_sandbox_result(self, command, workspace, timeout, cancel_event=None, on_output=None):
        result = original_run(self, command, workspace, timeout, cancel_event, on_output)
        sandbox_results.append({"command": command, **result})
        return result

    def record_agent_result(*args, **kwargs):
        trajectory = original_agent(*args, **kwargs)
        trajectories.append(trajectory)
        return trajectory

    monkeypatch.setattr(DockerSandbox, "run", record_sandbox_result)
    monkeypatch.setattr(eval_runner_module, "run_agent", record_agent_result)

    report = run_evaluation(
        [case],
        client=client,
        provider=ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY"),
        model="deterministic-fake",
        max_calls=10,
        timeout=15,
        docker_server_version=docker_version,
    )

    assert client.request_count == 6
    if report["summary"]["passed"] != 1:
        tool_results = [
            {"tool_call_id": message.get("tool_call_id"), "content": message.get("content")}
            for trajectory in trajectories
            for message in trajectory.get("messages", [])
            if message.get("role") == "tool"
        ]
        print(json.dumps({"sandbox_results": sandbox_results, "tool_results": tool_results}, indent=2))
    assert report["summary"]["passed"] == 1, {
        "case": report["cases"][0],
        "sandbox_results": sandbox_results,
    }
    assert report["summary"]["total"] == 1
    assert report["summary"]["success_rate"] == 1.0
    assert report["summary"]["api_calls"] == 6
    assert report["configuration"]["docker_server_version"] == docker_version
    assert report["cases"][0]["verification_returncode"] == 0
    assert report["cases"][0]["immutable_checks"] == {"test_calculator.py": True}


def test_container_can_write_workspace_but_cannot_see_host_sibling(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "visible.txt").write_text("workspace-marker", encoding="utf-8")
    (tmp_path / "host-secret.txt").write_text("host-only-marker", encoding="utf-8")
    command = (
        "test \"$(cat /workspace/visible.txt)\" = workspace-marker && "
        "if grep -q host-only-marker /workspace/../host-secret.txt 2>/dev/null; "
        "then exit 41; fi && echo container-write > /workspace/created.txt"
    )

    result = DockerSandbox().run(command, workspace, timeout=10)

    assert result["ok"] is True, result
    assert (workspace / "created.txt").read_text(encoding="utf-8").strip() == "container-write"


@pytest.mark.skipif(os.name == "nt", reason="This live ownership assertion requires POSIX host IDs.")
def test_container_runs_as_host_uid_and_gid_and_preserves_workspace_ownership(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = DockerSandbox().run(
        "id -u && id -g && touch /workspace/owner-marker",
        workspace,
        timeout=10,
    )

    assert result["ok"] is True, result
    assert result["output"].splitlines()[-2:] == [str(os.getuid()), str(os.getgid())]
    marker = workspace / "owner-marker"
    assert marker.stat().st_uid == os.getuid()
    assert marker.stat().st_gid == os.getgid()


def test_container_root_filesystem_is_read_only(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = DockerSandbox().run("touch /outside-workspace-marker", workspace, timeout=10)

    assert result["returncode"] != 0
    assert not (workspace / "outside-workspace-marker").exists()


def test_workspace_path_comma_cannot_inject_host_mount(tmp_path):
    (tmp_path / "workspace").mkdir()
    workspace = tmp_path / "workspace,source=/etc"
    workspace.mkdir(parents=True)

    result = DockerSandbox().run(
        "if [ -f /workspace/passwd ]; then echo HOST_ETC_VISIBLE; exit 42; fi; "
        "touch /workspace/inside-marker && echo WORKSPACE_ONLY",
        workspace,
        timeout=10,
    )

    assert result["ok"] is True, result
    assert "WORKSPACE_ONLY" in result["output"]
    assert "HOST_ETC_VISIBLE" not in result["output"]
    assert (workspace / "inside-marker").exists()


def test_default_container_has_no_network_access(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    command = (
        "python -c 'import socket,sys; s=socket.socket(); s.settimeout(2); "
        "sys.exit(45 if s.connect_ex((\"1.1.1.1\",53)) == 0 else 0)'"
    )

    result = DockerSandbox().run(command, workspace, timeout=10)

    assert result["ok"] is True, result


def _capture_container_name(monkeypatch):
    original_popen = sandbox_module.subprocess.Popen
    captured = {}

    def tracked_popen(command, *args, **kwargs):
        captured["name"] = command[command.index("--name") + 1]
        return original_popen(command, *args, **kwargs)

    monkeypatch.setattr(
        sandbox_module,
        "subprocess",
        SimpleNamespace(
            Popen=tracked_popen,
            PIPE=subprocess.PIPE,
            STDOUT=subprocess.STDOUT,
            DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
            run=subprocess.run,
        ),
    )
    return captured


def _assert_container_removed(name):
    inspected = subprocess.run(
        ["docker", "container", "inspect", name],
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert inspected.returncode != 0, inspected.stdout + inspected.stderr


def test_live_container_uses_expected_security_and_resource_limits(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    captured = _capture_container_name(monkeypatch)
    cancel_event = threading.Event()
    results = []
    worker = threading.Thread(
        target=lambda: results.append(
            DockerSandbox(network_enabled=False).run(
                "touch /workspace/started-marker && sleep 30",
                workspace,
                timeout=20,
                cancel_event=cancel_event,
            )
        ),
        daemon=True,
    )
    worker.start()
    deadline = time.monotonic() + 10

    try:
        while not (workspace / "started-marker").exists() and worker.is_alive():
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert (workspace / "started-marker").exists(), "Container command never started."

        inspected = subprocess.run(
            ["docker", "inspect", captured["name"]],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert inspected.returncode == 0, inspected.stdout + inspected.stderr
        container = json.loads(inspected.stdout)[0]
        host_config = container["HostConfig"]
        bind_mounts = [
            mount for mount in container.get("Mounts", [])
            if mount.get("Type") == "bind"
        ]

        assert host_config["NetworkMode"] == "none"
        assert host_config["ReadonlyRootfs"] is True
        assert host_config["CapDrop"] == ["ALL"]
        assert "no-new-privileges" in host_config["SecurityOpt"]
        assert len(bind_mounts) == 1, bind_mounts
        workspace_mount = bind_mounts[0]
        assert workspace_mount["Destination"] == "/workspace", workspace_mount
        assert os.path.normcase(os.path.realpath(workspace_mount["Source"])) == os.path.normcase(
            os.path.realpath(workspace)
        ), workspace_mount
        assert workspace_mount["RW"] is True, workspace_mount
        assert host_config["Memory"] == 1024 ** 3
        if host_config["MemorySwap"] == -1:
            daemon_info = subprocess.run(
                ["docker", "info"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            assert "No swap limit support" in daemon_info.stdout + daemon_info.stderr
        else:
            assert host_config["MemorySwap"] == host_config["Memory"]
        assert host_config["NanoCpus"] == 1_000_000_000
        assert host_config["PidsLimit"] == 128
    finally:
        cancel_event.set()
        worker.join(timeout=10)
        if "name" in captured:
            DockerSandbox()._stop_container(captured["name"])
        worker.join(timeout=10)

    assert not worker.is_alive(), "Inspected Docker command did not stop after cancellation."
    assert results and results[0]["cancelled"] is True, results
    _assert_container_removed(captured["name"])


def test_live_command_timeout_kills_and_removes_container(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    captured = _capture_container_name(monkeypatch)

    result = DockerSandbox().run(
        "touch /workspace/started-marker && sleep 30",
        workspace,
        timeout=3,
    )

    assert result["timed_out"] is True, result
    assert (workspace / "started-marker").exists()
    _assert_container_removed(captured["name"])


def test_live_cancellation_kills_and_removes_container(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    captured = _capture_container_name(monkeypatch)
    cancel_event = threading.Event()
    results = []
    worker = threading.Thread(
        target=lambda: results.append(
            DockerSandbox().run(
                "touch /workspace/started-marker && sleep 30",
                workspace,
                timeout=20,
                cancel_event=cancel_event,
            )
        ),
        daemon=True,
    )
    worker.start()
    deadline = time.monotonic() + 10
    while not (workspace / "started-marker").exists() and worker.is_alive():
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)

    try:
        assert (workspace / "started-marker").exists(), "Container command never started."
        cancel_event.set()
        worker.join(timeout=10)
        assert not worker.is_alive(), "Cancelled Docker command did not return promptly."
        assert results[0]["cancelled"] is True, results
        _assert_container_removed(captured["name"])
    finally:
        cancel_event.set()
        if "name" in captured:
            DockerSandbox()._stop_container(captured["name"])
        worker.join(timeout=10)

