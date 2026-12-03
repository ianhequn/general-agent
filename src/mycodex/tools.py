import json
import fnmatch
import itertools
import os
from pathlib import Path
import stat
import tempfile
import threading
from typing import Any, Callable

from .sandbox import DockerSandbox
from .storage import fsync_directory

# 工具调用层
TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "submit_plan",
            "description": "Present a concise implementation plan for user review before making changes or running project commands.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "The intended outcome."},
                    "steps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 12,
                        "description": "Ordered, concrete implementation and verification steps.",
                    },
                },
                "required": ["summary", "steps"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_plan",
            "description": "Update progress for the currently approved plan without changing its steps.",
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer", "minimum": 1},
                                "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                            },
                            "required": ["id", "status"],
                            "additionalProperties": False,
                        },
                        "minItems": 1,
                        "maxItems": 12,
                    },
                },
                "required": ["steps"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files and directories directly inside a workspace directory.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Relative directory path; defaults to the workspace root."}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a bounded line range from a UTF-8 text file inside the workspace. Continue large files using next_start_line.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path inside the workspace."},
                    "start_line": {"type": "integer", "minimum": 1, "default": 1, "description": "1-based first line to read."},
                    "max_lines": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200, "description": "Maximum number of lines to return."},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Search text in workspace files while skipping dependency and build directories.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Text to search for."},
                    "path": {"type": "string", "description": "Relative directory path; defaults to the workspace root."},
                    "pattern": {"type": "string", "description": "Filename glob such as *.py; defaults to all files."},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create a new UTF-8 text file inside the workspace. Existing files are never overwritten.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path for the new file; parent directories must already exist."},
                    "content": {"type": "string", "description": "Complete UTF-8 text content to write."},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_in_file",
            "description": "Replace one exact text occurrence in an existing workspace file. Use this for focused edits; the replacement is rejected unless the old text occurs exactly once.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path inside the workspace."},
                    "old_text": {"type": "string", "description": "Exact existing text to replace; must be unique and non-empty."},
                    "new_text": {"type": "string", "description": "Replacement text."},
                },
                "required": ["path", "old_text", "new_text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_patch",
            "description": "Apply several exact, unique text edits to one workspace file as one atomic change. All old_text values match the same original file; overlapping edits are rejected.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path inside the workspace."},
                    "edits": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 32,
                        "items": {
                            "type": "object",
                            "properties": {
                                "old_text": {"type": "string", "minLength": 1},
                                "new_text": {"type": "string"},
                            },
                            "required": ["old_text", "new_text"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["path", "edits"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a terminal command in the project workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "maxLength": 65536,
                        "description": "The terminal command to execute.",
                    }
                },
                "required": ["command"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish_task",
            "description": "Report that the requested task is complete.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "A short summary of the result.",
                    }
                },
                "required": ["summary"],
                "additionalProperties": False,
            },
        },
    },
]

SKIP_DIRECTORIES = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".cache", ".next",
    "dist", "build", "target",
}
SENSITIVE_NAMES = {
    ".env", ".netrc", ".npmrc", ".pypirc", ".vault-token",
    "id_rsa", "id_ed25519", "credentials",
}
SENSITIVE_DIRECTORIES = {
    ".aws",
    ".azure",
    ".docker",
    ".gnupg",
    ".kube",
    ".pulumi",
    ".ssh",
    ".vault",
    "credential",
    "credentials",
    "secret",
    "secrets",
}
MAX_FILE_BYTES = 1_000_000
MAX_SEARCH_FILES = 5_000
MAX_SEARCH_BYTES = 50_000_000
MAX_PATCH_EDIT_COUNT = 32
MAX_PATCH_BYTES = 256 * 1024


def read_bounded_file(path: Path, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    """Read at most max_bytes plus one byte, even if the file grows after stat."""
    with path.open("rb") as source:
        content = source.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise ValueError(f"File exceeds the {max_bytes:,} byte read limit.")
    return content


def is_sensitive_file(path: Path) -> bool:
    name = path.name.lower()
    return (
        name in SENSITIVE_NAMES
        or name.startswith(".env.")
        or name.endswith((".pem", ".key", ".p12", ".pfx"))
        or "credential" in name
        or "secret" in name
        or any(marker in name for marker in ("service-account", "service_account", "serviceaccount"))
    )


def resolve_workspace_path(workspace: Path, relative_path: str) -> Path:
    root = workspace.resolve()
    candidate = (root / relative_path).resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError("Path must stay inside the workspace.")
    relative_parts = candidate.relative_to(root).parts
    if any(part in SKIP_DIRECTORIES for part in relative_parts):
        raise ValueError("Dependency, cache, and version-control directories are not readable.")
    return candidate


def is_sensitive_workspace_path(workspace: Path, path: Path) -> bool:
    """Block credential-like files and descendants of conventional secret stores."""
    try:
        relative_parts = path.resolve().relative_to(workspace.resolve()).parts
    except (OSError, RuntimeError, ValueError):
        return True
    return (
        any(part.lower() in SENSITIVE_DIRECTORIES for part in relative_parts)
        or is_sensitive_file(path)
    )


def is_hard_linked_file(path: Path) -> bool:
    """Avoid reading workspace entries that alias the same inode elsewhere."""
    return path.stat().st_nlink > 1


def list_files(workspace: Path, relative_path: str = ".") -> dict[str, Any]:
    try:
        directory = resolve_workspace_path(workspace, relative_path)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    if not directory.is_dir():
        return {"ok": False, "error": "Directory does not exist."}
    if is_sensitive_workspace_path(workspace, directory):
        return {"ok": False, "error": "Credential directories cannot be listed."}
    entries = []
    try:
        sampled_entries = list(itertools.islice(directory.iterdir(), 1_000))
        for item in sorted(sampled_entries, key=lambda entry: (not entry.is_dir(), entry.name.lower())):
            if item.name in SKIP_DIRECTORIES:
                continue
            if is_sensitive_workspace_path(workspace, item):
                continue
            entries.append({"name": item.name, "type": "directory" if item.is_dir() else "file"})
            if len(entries) >= 200:
                break
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "path": str(directory.relative_to(workspace.resolve())),
        "entries": entries,
        "truncated": len(sampled_entries) >= 1_000 or len(entries) >= 200,
    }


def read_file(
    workspace: Path,
    relative_path: str,
    start_line: int = 1,
    max_lines: int = 200,
) -> dict[str, Any]:
    if isinstance(start_line, bool) or not isinstance(start_line, int) or start_line < 1:
        return {"ok": False, "error": "start_line must be a positive integer."}
    if isinstance(max_lines, bool) or not isinstance(max_lines, int) or not 1 <= max_lines <= 500:
        return {"ok": False, "error": "max_lines must be an integer between 1 and 500."}
    try:
        path = resolve_workspace_path(workspace, relative_path)
        if is_sensitive_workspace_path(workspace, path):
            return {"ok": False, "error": "Reading credential-like files is blocked."}
        if not path.is_file():
            return {"ok": False, "error": "File does not exist."}
        file_stat = path.stat()
        if file_stat.st_nlink > 1:
            return {"ok": False, "error": "Files with multiple hard links cannot be read."}
        if file_stat.st_size > MAX_FILE_BYTES:
            return {"ok": False, "error": "File exceeds the 1 MB read limit."}
        file_bytes = read_bounded_file(path)
        if b"\0" in file_bytes[:4096]:
            return {"ok": False, "error": "Binary files cannot be read as text."}
        content = file_bytes.decode("utf-8", errors="replace")
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    lines = content.splitlines()
    selected = lines[start_line - 1:start_line - 1 + max_lines]
    next_start_line = start_line + len(selected) if start_line - 1 + len(selected) < len(lines) else None
    numbered = "\n".join(
        f"{number:>5}: {line}"
        for number, line in enumerate(selected, start_line)
    )
    return {
        "ok": True,
        "path": str(path.relative_to(workspace.resolve())),
        "content": numbered,
        "truncated": next_start_line is not None,
        "next_start_line": next_start_line,
    }


def search_files(
    workspace: Path,
    query: str,
    relative_path: str = ".",
    pattern: str = "*",
) -> dict[str, Any]:
    if not query:
        return {"ok": False, "error": "query must not be empty."}
    try:
        base = resolve_workspace_path(workspace, relative_path)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    if not base.exists():
        return {"ok": False, "error": "Search path does not exist."}
    if is_sensitive_workspace_path(workspace, base):
        return {"ok": False, "error": "Credential directories cannot be searched."}

    hits = []
    scanned_files = 0
    scanned_bytes = 0
    root = workspace.resolve()
    walker = [(base.parent, [], [base.name])] if base.is_file() else os.walk(base)
    for current, directories, filenames in walker:
        directories[:] = [
            name for name in directories
            if name not in SKIP_DIRECTORIES and not name.startswith(".")
        ]
        for filename in filenames:
            if not fnmatch.fnmatch(filename, pattern):
                continue
            file_path = Path(current) / filename
            try:
                relative_file = file_path.relative_to(root).as_posix()
                resolved_file = resolve_workspace_path(workspace, relative_file)
                if (
                    is_sensitive_workspace_path(workspace, file_path)
                    or is_sensitive_workspace_path(workspace, resolved_file)
                ):
                    continue
                file_stat = resolved_file.stat()
                if file_stat.st_nlink > 1:
                    continue
                file_size = file_stat.st_size
                if file_size > MAX_FILE_BYTES:
                    continue
                scanned_files += 1
                scanned_bytes += file_size
                if scanned_files > MAX_SEARCH_FILES or scanned_bytes > MAX_SEARCH_BYTES:
                    return {"ok": True, "hits": hits, "truncated": True}
                file_bytes = read_bounded_file(resolved_file)
                if b"\0" in file_bytes[:4096]:
                    continue
                content = file_bytes.decode("utf-8", errors="replace")
                for line_number, line in enumerate(content.splitlines(), 1):
                    if query in line:
                        hits.append({
                            "path": relative_file,
                            "line": line_number,
                            "text": line.rstrip()[:500],
                        })
                        if len(hits) >= 100:
                            return {"ok": True, "hits": hits, "truncated": True}
            except (OSError, ValueError):
                continue
    return {"ok": True, "hits": hits, "truncated": False}


def run_command(
    command: str,
    workspace: Path,
    timeout: int,
    sandbox: DockerSandbox | None = None,
    cancel_event: threading.Event | None = None,
    on_output: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run one shell command inside the configured isolated executor."""
    if not command.strip():
        return {
            "ok": False,
            "output": "",
            "returncode": None,
            "timed_out": False,
            "error": "command must not be empty",
        }

    if timeout <= 0:
        return {
            "ok": False,
            "output": "",
            "returncode": None,
            "timed_out": False,
            "error": "timeout must be greater than zero",
        }

    return (sandbox or DockerSandbox()).run(
        command,
        workspace,
        timeout,
        cancel_event,
        on_output=on_output,
    )


def write_file(workspace: Path, relative_path: str, content: str) -> dict[str, Any]:
    """Atomically create a new UTF-8 text file without replacing an existing path."""
    if not relative_path.strip():
        return {"ok": False, "error": "path must not be empty."}

    try:
        encoded_content = content.encode("utf-8")
        if len(encoded_content) > MAX_FILE_BYTES:
            return {"ok": False, "error": "File exceeds the 1 MB write limit."}
        workspace_root = workspace.resolve()
        requested_path = workspace_root / relative_path
        if requested_path.exists() or requested_path.is_symlink():
            return {"ok": False, "error": "File already exists; write_file never overwrites."}
        path = resolve_workspace_path(workspace_root, relative_path)
        if is_sensitive_workspace_path(workspace_root, path):
            return {"ok": False, "error": "Writing credential-like files is blocked."}
        if not path.parent.is_dir():
            return {"ok": False, "error": "Parent directory does not exist."}
    except (OSError, UnicodeEncodeError, ValueError) as exc:
        return {"ok": False, "error": f"Invalid file path or UTF-8 content: {exc}"}

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(encoded_content)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        # Linking is atomic and fails if another process created the destination meanwhile.
        os.link(temp_path, path)
        fsync_directory(path.parent)
    except OSError as exc:
        return {"ok": False, "error": f"Could not create file atomically: {exc}"}
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return {
        "ok": True,
        "path": path.relative_to(workspace_root).as_posix(),
        "bytes_written": len(encoded_content),
    }


def replace_in_file(
    workspace: Path,
    relative_path: str,
    old_text: str,
    new_text: str,
) -> dict[str, Any]:
    """Atomically replace one unique text span in an existing workspace file."""
    if not old_text:
        return {"ok": False, "error": "old_text must not be empty."}
    try:
        replacement_sizes = len(old_text.encode("utf-8")), len(new_text.encode("utf-8"))
    except UnicodeEncodeError:
        return {"ok": False, "error": "Replacement text must contain valid UTF-8 characters."}
    if any(size > MAX_FILE_BYTES for size in replacement_sizes):
        return {"ok": False, "error": "Replacement text exceeds the 1 MB limit."}
    try:
        path = resolve_workspace_path(workspace, relative_path)
        if is_sensitive_workspace_path(workspace, path):
            return {"ok": False, "error": "Editing credential-like files is blocked."}
        if not path.is_file():
            return {"ok": False, "error": "File does not exist."}
        if is_hard_linked_file(path):
            return {"ok": False, "error": "Files with multiple hard links cannot be edited."}
        original_bytes = read_bounded_file(path)
        if b"\0" in original_bytes[:4096]:
            return {"ok": False, "error": "Binary files cannot be edited as text."}
        original_text = original_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}

    first_match = original_text.find(old_text)
    if first_match < 0:
        occurrences = 0
    else:
        occurrences = 2 if original_text.find(old_text, first_match + 1) >= 0 else 1
    if occurrences != 1:
        return {
            "ok": False,
            "error": f"old_text must occur exactly once; found {occurrences} occurrences.",
        }
    updated_bytes = original_text.replace(old_text, new_text, 1).encode("utf-8")
    if len(updated_bytes) > MAX_FILE_BYTES:
        return {"ok": False, "error": "Updated file would exceed the 1 MB edit limit."}

    temp_path: Path | None = None
    try:
        file_mode = stat.S_IMODE(path.stat().st_mode)
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(updated_bytes)
            temp_file.flush()
            os.chmod(temp_path, file_mode)
            os.fsync(temp_file.fileno())
        os.replace(temp_path, path)
        fsync_directory(path.parent)
    except OSError as exc:
        return {"ok": False, "error": f"Could not atomically update file: {exc}"}
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return {
        "ok": True,
        "path": str(path.relative_to(workspace.resolve())),
        "replacements": 1,
        "bytes_written": len(updated_bytes),
    }


def apply_patch(
    workspace: Path,
    relative_path: str,
    edits: list[dict[str, str]],
) -> dict[str, Any]:
    """Apply a bounded set of disjoint exact edits atomically to one file."""
    if not relative_path.strip():
        return {"ok": False, "error": "path must not be empty."}
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_PATCH_EDIT_COUNT:
        return {"ok": False, "error": f"edits must contain 1 to {MAX_PATCH_EDIT_COUNT} items."}

    prepared: list[tuple[str, str]] = []
    try:
        patch_bytes = len(relative_path.encode("utf-8"))
    except UnicodeEncodeError:
        return {"ok": False, "error": "path must contain valid UTF-8 characters."}
    for index, edit in enumerate(edits):
        if not isinstance(edit, dict) or set(edit) != {"old_text", "new_text"}:
            return {"ok": False, "error": f"edit {index + 1} must contain only old_text and new_text."}
        old_text, new_text = edit["old_text"], edit["new_text"]
        if not isinstance(old_text, str) or not isinstance(new_text, str) or not old_text:
            return {"ok": False, "error": f"edit {index + 1} requires non-empty old_text and string new_text."}
        if old_text == new_text:
            return {"ok": False, "error": f"edit {index + 1} does not change its matched text."}
        try:
            patch_bytes += len(old_text.encode("utf-8")) + len(new_text.encode("utf-8"))
        except UnicodeEncodeError:
            return {"ok": False, "error": f"edit {index + 1} must contain valid UTF-8 characters."}
        if patch_bytes > MAX_PATCH_BYTES:
            return {"ok": False, "error": "Patch exceeds the 256 KiB limit."}
        prepared.append((old_text, new_text))

    try:
        path = resolve_workspace_path(workspace, relative_path)
        if is_sensitive_workspace_path(workspace, path):
            return {"ok": False, "error": "Editing credential-like files is blocked."}
        if not path.is_file():
            return {"ok": False, "error": "File does not exist."}
        if is_hard_linked_file(path):
            return {"ok": False, "error": "Files with multiple hard links cannot be edited."}
        original_bytes = read_bounded_file(path)
        if b"\0" in original_bytes[:4096]:
            return {"ok": False, "error": "Binary files cannot be edited as text."}
        original_text = original_bytes.decode("utf-8")
        file_mode = stat.S_IMODE(path.stat().st_mode)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}

    located: list[tuple[int, int, str]] = []
    for index, (old_text, new_text) in enumerate(prepared, 1):
        start = original_text.find(old_text)
        if start < 0 or original_text.find(old_text, start + 1) >= 0:
            occurrences = 0 if start < 0 else 2
            return {
                "ok": False,
                "error": f"edit {index} old_text must occur exactly once in the original file; found {occurrences} occurrences.",
            }
        located.append((start, start + len(old_text), new_text))

    ordered = sorted(located, key=lambda item: item[0])
    for previous, current in zip(ordered, ordered[1:]):
        if current[0] < previous[1]:
            return {"ok": False, "error": "Patch edits overlap in the original file."}

    updated_text = original_text
    for start, end, new_text in reversed(ordered):
        updated_text = updated_text[:start] + new_text + updated_text[end:]
    try:
        updated_bytes = updated_text.encode("utf-8")
    except UnicodeEncodeError:
        return {"ok": False, "error": "Patch result must contain valid UTF-8 characters."}
    if len(updated_bytes) > MAX_FILE_BYTES:
        return {"ok": False, "error": "Updated file would exceed the 1 MB edit limit."}

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(updated_bytes)
            temp_file.flush()
            os.chmod(temp_path, file_mode)
            os.fsync(temp_file.fileno())
        os.replace(temp_path, path)
        fsync_directory(path.parent)
    except OSError as exc:
        return {"ok": False, "error": f"Could not atomically apply patch: {exc}"}
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return {
        "ok": True,
        "path": str(path.relative_to(workspace.resolve())),
        "edits_applied": len(edits),
        "bytes_written": len(updated_bytes),
    }


def dispatch_tool(
    name: str,
    arguments_json: str,
    workspace: Path,
    timeout: int,
    sandbox: DockerSandbox | None = None,
    cancel_event: threading.Event | None = None,
    on_output: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Validate a model tool call and dispatch it to the local implementation."""
    try:
        arguments = json.loads(arguments_json)
    except (json.JSONDecodeError, TypeError) as exc:
        return {"ok": False, "error": f"Invalid tool arguments JSON: {exc}"}

    if not isinstance(arguments, dict):
        return {"ok": False, "error": "Tool arguments must be a JSON object."}

    if name == "list_files":
        if set(arguments) - {"path"}:
            return {"ok": False, "error": "list_files accepts only the path argument."}
        path = arguments.get("path", ".")
        if not isinstance(path, str):
            return {"ok": False, "error": "path must be a string."}
        return list_files(workspace, path)

    if name == "submit_plan":
        if set(arguments) != {"summary", "steps"}:
            return {"ok": False, "error": "submit_plan requires summary and steps."}
        summary = arguments["summary"]
        steps = arguments["steps"]
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 2_000:
            return {"ok": False, "error": "summary must be a non-empty string of at most 2000 characters."}
        if (
            not isinstance(steps, list)
            or not 1 <= len(steps) <= 12
            or any(not isinstance(step, str) or not step.strip() or len(step) > 1_000 for step in steps)
        ):
            return {"ok": False, "error": "steps must contain 1 to 12 non-empty strings of at most 1000 characters each."}
        return {"ok": True, "submitted": True, "summary": summary.strip(), "steps": [step.strip() for step in steps]}

    if name == "update_plan":
        if set(arguments) != {"steps"}:
            return {"ok": False, "error": "update_plan requires exactly one argument: steps."}
        updates = arguments["steps"]
        if not isinstance(updates, list) or not 1 <= len(updates) <= 12:
            return {"ok": False, "error": "steps must contain 1 to 12 progress updates."}
        normalized = []
        seen_ids = set()
        for update in updates:
            if (
                not isinstance(update, dict)
                or set(update) != {"id", "status"}
                or not isinstance(update["id"], int)
                or isinstance(update["id"], bool)
                or update["id"] < 1
                or not isinstance(update["status"], str)
                or update["status"] not in {"pending", "in_progress", "completed"}
                or update["id"] in seen_ids
            ):
                return {"ok": False, "error": "Each update needs a unique positive integer id and a valid status."}
            seen_ids.add(update["id"])
            normalized.append({"id": update["id"], "status": update["status"]})
        return {"ok": True, "steps": normalized}

    if name == "read_file":
        if set(arguments) - {"path", "start_line", "max_lines"} or "path" not in arguments:
            return {"ok": False, "error": "read_file requires path and optionally start_line and max_lines."}
        if not isinstance(arguments["path"], str):
            return {"ok": False, "error": "path must be a string."}
        start_line = arguments.get("start_line", 1)
        max_lines = arguments.get("max_lines", 200)
        if isinstance(start_line, bool) or not isinstance(start_line, int):
            return {"ok": False, "error": "start_line must be an integer."}
        if isinstance(max_lines, bool) or not isinstance(max_lines, int):
            return {"ok": False, "error": "max_lines must be an integer."}
        return read_file(workspace, arguments["path"], start_line, max_lines)

    if name == "search_files":
        if set(arguments) - {"query", "path", "pattern"} or "query" not in arguments:
            return {"ok": False, "error": "search_files requires query and optionally path and pattern."}
        if any(not isinstance(arguments[key], str) for key in arguments):
            return {"ok": False, "error": "search_files arguments must be strings."}
        return search_files(
            workspace,
            arguments["query"],
            arguments.get("path", "."),
            arguments.get("pattern", "*"),
        )

    if name == "run_command":
        if set(arguments) != {"command"}:
            return {
                "ok": False,
                "error": "run_command requires exactly one argument: command",
            }
        command = arguments["command"]
        if not isinstance(command, str) or not command.strip():
            return {"ok": False, "error": "command must be a non-empty string."}
        try:
            command_bytes = len(command.encode("utf-8"))
        except UnicodeEncodeError:
            return {"ok": False, "error": "command must contain valid UTF-8 text."}
        if command_bytes > DockerSandbox.max_command_bytes:
            return {"ok": False, "error": "command exceeds the 64 KiB limit."}
        return run_command(command, workspace, timeout, sandbox, cancel_event, on_output)

    if name == "write_file":
        if set(arguments) != {"path", "content"}:
            return {"ok": False, "error": "write_file requires path and content."}
        if not isinstance(arguments["path"], str) or not isinstance(arguments["content"], str):
            return {"ok": False, "error": "write_file path and content must be strings."}
        return write_file(workspace, arguments["path"], arguments["content"])

    if name == "replace_in_file":
        if set(arguments) != {"path", "old_text", "new_text"}:
            return {"ok": False, "error": "replace_in_file requires path, old_text, and new_text."}
        if any(not isinstance(arguments[key], str) for key in arguments):
            return {"ok": False, "error": "replace_in_file arguments must be strings."}
        return replace_in_file(
            workspace,
            arguments["path"],
            arguments["old_text"],
            arguments["new_text"],
        )

    if name == "apply_patch":
        if set(arguments) != {"path", "edits"} or not isinstance(arguments.get("path"), str):
            return {"ok": False, "error": "apply_patch requires path and edits."}
        if not isinstance(arguments.get("edits"), list):
            return {"ok": False, "error": "apply_patch edits must be an array."}
        return apply_patch(workspace, arguments["path"], arguments["edits"])

    if name == "finish_task":
        if set(arguments) != {"summary"}:
            return {
                "ok": False,
                "error": "finish_task requires exactly one argument: summary",
            }
        summary = arguments["summary"]
        if not isinstance(summary, str) or not summary.strip():
            return {"ok": False, "error": "summary must be a non-empty string."}
        return {"ok": True, "finished": True, "summary": summary.strip()}

    return {"ok": False, "error": f"Unknown tool: {name}"}
