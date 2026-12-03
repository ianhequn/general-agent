"""Resolve host executables without searching an untrusted project directory."""

import os
from pathlib import Path


def find_host_executable(name: str, workspace: Path | None = None) -> str | None:
    """Return an absolute executable path from PATH, excluding cwd and workspace.

    Windows process creation can search the current directory when given a bare
    executable name. Filtering PATH and returning an absolute path keeps a repo
    supplied ``git.exe`` or ``docker.exe`` from running on the host.
    """
    blocked_roots = {Path.cwd().resolve()}
    if workspace is not None:
        blocked_roots.add(workspace.resolve())

    def is_blocked(directory: Path) -> bool:
        return any(directory == root or root in directory.parents for root in blocked_roots)

    search_directories: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        raw_entry = entry.strip().strip('"')
        if not raw_entry:
            continue
        directory = Path(raw_entry)
        if not directory.is_absolute():
            continue
        try:
            if is_blocked(Path(os.path.abspath(directory))):
                continue
            resolved = directory.resolve()
        except (OSError, RuntimeError):
            continue
        if not resolved.is_dir() or is_blocked(resolved):
            continue
        search_directories.append(str(resolved))

    if not search_directories:
        return None
    if os.name == "nt":
        extensions = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
        suffixes = [suffix.lower() for suffix in extensions if suffix]
        name_path = Path(name)
        candidates = (
            [name_path.name]
            if name_path.suffix
            else [f"{name}{suffix}" for suffix in suffixes]
        )
    else:
        candidates = [name]

    for directory in search_directories:
        for candidate_name in candidates:
            candidate = Path(directory) / candidate_name
            if not candidate.is_file():
                continue
            if os.name != "nt" and not os.access(candidate, os.X_OK):
                continue
            return str(candidate.resolve())
    return None
