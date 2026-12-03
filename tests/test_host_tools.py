import os
from pathlib import Path

from mycodex.host_tools import find_host_executable


def _make_executable(directory: Path, name: str) -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    executable = directory / f"{name}{suffix}"
    executable.write_text("test executable", encoding="utf-8")
    if os.name != "nt":
        executable.chmod(0o700)
    return executable


def test_resolver_skips_workspace_and_current_directory(monkeypatch, tmp_path):
    workspace = tmp_path / "project"
    trusted_bin = tmp_path / "trusted-bin"
    workspace.mkdir()
    trusted_bin.mkdir()
    project_executable = _make_executable(workspace, "docker")
    trusted_executable = _make_executable(trusted_bin, "docker")
    monkeypatch.chdir(workspace)
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join((str(workspace), str(trusted_bin))),
    )

    resolved = find_host_executable("docker", workspace)

    assert resolved == str(trusted_executable.resolve())
    assert resolved != str(project_executable.resolve())


def test_resolver_does_not_execute_workspace_binary_when_no_trusted_copy_exists(
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "project"
    workspace.mkdir()
    executable = _make_executable(workspace, "git")
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("PATH", str(workspace))

    assert find_host_executable("git", workspace) is None
    assert executable.is_file()
