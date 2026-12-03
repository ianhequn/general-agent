"""Small durability helpers shared by trajectory and workspace writes."""

import os
from pathlib import Path


def fsync_directory(path: Path) -> bool:
    """Best-effort persistence of a directory entry after atomic create/replace."""
    if os.name == "nt":
        return False
    try:
        directory_fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return False
    try:
        os.fsync(directory_fd)
        return True
    except OSError:
        return False
    finally:
        os.close(directory_fd)


def ensure_private_directory(path: Path) -> None:
    """Create an application-managed directory with owner-only POSIX access."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(path, 0o700)
