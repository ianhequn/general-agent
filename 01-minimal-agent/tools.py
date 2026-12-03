import json
import fnmatch
import itertools
import os
from pathlib import Path
import threading
from typing import Any

from sandbox import DockerSandbox

#工具调用层 
TOOL_SCHEMAS = [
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
            "description": "Read a UTF-8 text file inside the workspace, with line numbers.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Relative file path inside the workspace."}},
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
            "name": "run_command",
            "description": "Run a terminal command in the project workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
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
    ".pytest_cache", "dist", "build", "target",
}
SENSITIVE_NAMES = {".env", ".npmrc", ".pypirc", "id_rsa", "id_ed25519", "credentials"}
MAX_FILE_BYTES = 1_000_000
MAX_SEARCH_FILES = 5_000
MAX_SEARCH_BYTES = 50_000_000


def is_sensitive_file(path: Path) -> bool:
    name = path.name.lower()
    return (
        name in SENSITIVE_NAMES
        or name.startswith(".env.")
        or name.endswith((".pem", ".key", ".p12", ".pfx"))
        or "credential" in name
        or "secret" in name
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


def list_files(workspace: Path, relative_path: str = ".") -> dict[str, Any]:
    try:
        directory = resolve_workspace_path(workspace, relative_path)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    if not directory.is_dir():
        return {"ok": False, "error": "Directory does not exist."}
    entries = []
    try:
        sampled_entries = list(itertools.islice(directory.iterdir(), 1_000))
        for item in sorted(sampled_entries, key=lambda entry: (not entry.is_dir(), entry.name.lower())):
            if item.name in SKIP_DIRECTORIES or item.name.startswith("."):
                continue
            if is_sensitive_file(item):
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


def read_file(workspace: Path, relative_path: str) -> dict[str, Any]:
    try:
        path = resolve_workspace_path(workspace, relative_path)
        if is_sensitive_file(path):
            return {"ok": False, "error": "Reading credential-like files is blocked."}
        if not path.is_file():
            return {"ok": False, "error": "File does not exist."}
        if path.stat().st_size > MAX_FILE_BYTES:
            return {"ok": False, "error": "File exceeds the 1 MB read limit."}
        if b"\0" in path.read_bytes()[:4096]:
            return {"ok": False, "error": "Binary files cannot be read as text."}
        content = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    numbered = "\n".join(f"{number:>5}: {line}" for number, line in enumerate(content.splitlines(), 1))
    return {"ok": True, "path": str(path.relative_to(workspace.resolve())), "content": numbered}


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

    hits = []
    scanned_files = 0
    scanned_bytes = 0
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
            if is_sensitive_file(file_path):
                continue
            try:
                file_size = file_path.stat().st_size
                if file_size > MAX_FILE_BYTES:
                    continue
                scanned_files += 1
                scanned_bytes += file_size
                if scanned_files > MAX_SEARCH_FILES or scanned_bytes > MAX_SEARCH_BYTES:
                    return {"ok": True, "hits": hits, "truncated": True}
                with file_path.open("rb") as binary_source:
                    if b"\0" in binary_source.read(4096):
                        continue
                with file_path.open("r", encoding="utf-8", errors="replace") as source:
                    for line_number, line in enumerate(source, 1):
                        if query in line:
                            hits.append({
                                "path": str(file_path.relative_to(workspace.resolve())),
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

    return (sandbox or DockerSandbox()).run(command, workspace, timeout, cancel_event)


def dispatch_tool(
    name: str,
    arguments_json: str,
    workspace: Path,
    timeout: int,
    sandbox: DockerSandbox | None = None,
    cancel_event: threading.Event | None = None,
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

    if name == "read_file":
        if set(arguments) != {"path"} or not isinstance(arguments["path"], str):
            return {"ok": False, "error": "read_file requires exactly one string argument: path."}
        return read_file(workspace, arguments["path"])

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
        return run_command(command, workspace, timeout, sandbox, cancel_event)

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
