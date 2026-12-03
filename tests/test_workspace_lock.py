import os
from pathlib import Path
import subprocess
import sys

import pytest

from mycodex.workspace_lock import (
    WorkspaceBusyError,
    WorkspaceLease,
    WorkspaceLockError,
    workspace_key,
)


def _child_try_lock(workspace: Path, lock_dir: Path) -> str:
    code = (
        "from pathlib import Path; import sys; "
        "from mycodex.workspace_lock import WorkspaceBusyError, WorkspaceLease; "
        "p=Path(sys.argv[1]); d=Path(sys.argv[2]); "
        "l=WorkspaceLease(p, d); "
        "\ntry: l.acquire()\n"
        "except WorkspaceBusyError: print('busy')\n"
        "else: print('acquired'); l.release()\n"
    )
    source_root = str(Path(__file__).resolve().parents[1] / "src")
    env = os.environ.copy()
    env["PYTHONPATH"] = source_root + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", code, str(workspace), str(lock_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        env=env,
        check=True,
    )
    return result.stdout.strip()


def test_workspace_lease_is_exclusive_and_reusable_after_release(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    lock_dir = tmp_path / "locks"
    first = WorkspaceLease(workspace, lock_dir).acquire()
    try:
        with pytest.raises(WorkspaceBusyError, match="already active"):
            WorkspaceLease(workspace, lock_dir).acquire()
    finally:
        first.release()

    with WorkspaceLease(workspace, lock_dir):
        assert _child_try_lock(workspace, lock_dir) == "busy"

    assert _child_try_lock(workspace, lock_dir) == "acquired"


def test_workspace_key_resolves_path_aliases(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()

    assert workspace_key(workspace) == workspace_key(workspace / ".")


def test_workspace_key_rejects_missing_or_non_directory_paths(tmp_path):
    with pytest.raises(WorkspaceLockError, match="cannot be resolved"):
        workspace_key(tmp_path / "missing")
    file_path = tmp_path / "file.txt"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(WorkspaceLockError, match="existing directory"):
        workspace_key(file_path)
