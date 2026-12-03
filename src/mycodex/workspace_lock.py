"""Cross-process exclusive leases for workspace-mutating Agent runs."""

import errno
import hashlib
import os
from pathlib import Path
from typing import Any, Callable


class WorkspaceBusyError(RuntimeError):
    """Another Agent process already owns this workspace."""


class WorkspaceLockError(RuntimeError):
    """The workspace lease could not be established safely."""


def workspace_key(workspace: Path) -> str:
    try:
        resolved = Path(workspace).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkspaceLockError("Workspace path cannot be resolved for locking.") from exc
    if not resolved.is_dir():
        raise WorkspaceLockError("Workspace lock requires an existing directory.")
    return os.path.normcase(str(resolved))


class WorkspaceLease:
    """A non-blocking OS file lock shared by Web and CLI Agent processes."""

    def __init__(self, workspace: Path, lock_dir: Path | None = None) -> None:
        self.key = workspace_key(workspace)
        self.lock_dir = lock_dir or (Path.home() / ".mycodex" / "workspace-locks")
        digest = hashlib.sha256(os.fsencode(self.key)).hexdigest()
        self.path = self.lock_dir / f"{digest}.lock"
        self._file: Any = None

    def acquire(self) -> "WorkspaceLease":
        if self._file is not None:
            return self
        try:
            self.lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.name != "nt":
                os.chmod(self.lock_dir, 0o700)
            descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            if os.name != "nt":
                os.fchmod(descriptor, 0o600)
            stream = os.fdopen(descriptor, "r+b", buffering=0)
        except OSError as exc:
            raise WorkspaceLockError("Could not create the workspace lock file.") from exc

        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0, os.SEEK_END)
                if stream.tell() == 0:
                    stream.write(b"\0")
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            stream.close()
            if (
                exc.errno in {errno.EACCES, errno.EAGAIN}
                or getattr(exc, "winerror", None) in {33, 36}
            ):
                raise WorkspaceBusyError(
                    "An Agent run is already active for this workspace. Cancel it or wait for it to finish."
                ) from exc
            raise WorkspaceLockError("Could not acquire the workspace lock.") from exc

        self._file = stream
        return self

    def release(self) -> None:
        stream = self._file
        if stream is None:
            return
        self._file = None
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()

    def __enter__(self) -> "WorkspaceLease":
        return self.acquire()

    def __exit__(self, *_exc_info: object) -> None:
        self.release()


def workspace_locked(function: Callable[..., Any]) -> Callable[..., Any]:
    """Acquire a lease around public Agent Loop calls unless the caller owns one."""
    from functools import wraps

    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("workspace_lease") is not None:
            return function(*args, **kwargs)
        workspace = kwargs.get("workspace")
        if workspace is None:
            if len(args) < 2:
                raise TypeError("run_agent requires a workspace argument")
            workspace = args[1]
        with WorkspaceLease(Path(workspace)) as lease:
            kwargs["workspace_lease"] = lease
            return function(*args, **kwargs)

    return wrapped
