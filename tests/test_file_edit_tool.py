import json
import os
from pathlib import Path

import pytest
from unittest.mock import patch

from mycodex.tools import dispatch_tool


def test_search_files_does_not_read_outside_workspace_through_symlink(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "private.py"
    outside.write_text("workspace-search-canary", encoding="utf-8")
    link = root / "alias.py"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")

    result = dispatch_tool(
        "search_files",
        json.dumps({"query": "workspace-search-canary"}),
        root,
        timeout=1,
    )

    assert result == {"ok": True, "hits": [], "truncated": False}


def test_submit_plan_validates_bounded_non_empty_steps(tmp_path):
    accepted = dispatch_tool(
        "submit_plan",
        json.dumps({"summary": "Fix and verify", "steps": ["Inspect", "Test"]}),
        tmp_path,
        timeout=1,
    )
    rejected = dispatch_tool(
        "submit_plan",
        json.dumps({"summary": " ", "steps": []}),
        tmp_path,
        timeout=1,
    )

    assert accepted == {
        "ok": True,
        "submitted": True,
        "summary": "Fix and verify",
        "steps": ["Inspect", "Test"],
    }
    assert rejected["ok"] is False


def test_read_file_supports_bounded_line_ranges_and_continuation(tmp_path):
    source = tmp_path / "large.py"
    source.write_text("".join(f"line_{number}\n" for number in range(1, 8)), encoding="utf-8")

    first = dispatch_tool(
        "read_file",
        json.dumps({"path": "large.py", "max_lines": 3}),
        tmp_path,
        timeout=1,
    )
    second = dispatch_tool(
        "read_file",
        json.dumps({"path": "large.py", "start_line": first["next_start_line"], "max_lines": 3}),
        tmp_path,
        timeout=1,
    )
    final = dispatch_tool(
        "read_file",
        json.dumps({"path": "large.py", "start_line": second["next_start_line"], "max_lines": 3}),
        tmp_path,
        timeout=1,
    )

    assert first == {
        "ok": True,
        "path": "large.py",
        "content": "    1: line_1\n    2: line_2\n    3: line_3",
        "truncated": True,
        "next_start_line": 4,
    }
    assert "    4: line_4" in second["content"]
    assert second["next_start_line"] == 7
    assert "    7: line_7" in final["content"]
    assert final["truncated"] is False
    assert final["next_start_line"] is None


def test_read_file_rejects_invalid_window_parameters(tmp_path):
    (tmp_path / "source.py").write_text("x\n", encoding="utf-8")
    invalid = [
        {"path": "source.py", "start_line": True},
        {"path": "source.py", "start_line": 0},
        {"path": "source.py", "max_lines": 501},
        {"path": "source.py", "unexpected": "value"},
    ]

    results = [
        dispatch_tool("read_file", json.dumps(arguments), tmp_path, timeout=1)
        for arguments in invalid
    ]

    assert all(result["ok"] is False for result in results)


@pytest.mark.parametrize(
    "tool_name,arguments",
    [
        ("read_file", {"path": "growing.txt"}),
        ("search_files", {"query": "needle", "path": "growing.txt"}),
        ("replace_in_file", {"path": "growing.txt", "old_text": "needle", "new_text": "changed"}),
        ("apply_patch", {"path": "growing.txt", "edits": [{"old_text": "needle", "new_text": "changed"}]}),
    ],
)
def test_file_tools_enforce_size_limit_if_file_grows_after_stat(
    tmp_path, monkeypatch, tool_name, arguments
):
    from mycodex import tools

    source = tmp_path / "growing.txt"
    original_content = b"needle" + b"x" * tools.MAX_FILE_BYTES
    source.write_bytes(original_content)
    original_stat = Path.stat

    def stale_size(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs)
        if path == source:
            values = list(result)
            values[6] = 1
            return os.stat_result(values)
        return result

    monkeypatch.setattr(Path, "stat", stale_size)
    result = dispatch_tool(tool_name, json.dumps(arguments), tmp_path, timeout=1)

    if tool_name == "search_files":
        assert result == {"ok": True, "hits": [], "truncated": False}
    else:
        assert result["ok"] is False
        assert "read limit" in result["error"]
    assert source.read_bytes() == original_content


def test_credential_store_directories_are_blocked_from_file_tools(tmp_path):
    from mycodex.tools import list_files, read_file, search_files, write_file, replace_in_file

    root = tmp_path / "workspace"
    secret_dir = root / "secrets"
    secret_dir.mkdir(parents=True)
    secret_file = secret_dir / "token.txt"
    secret_file.write_text("synthetic-canary", encoding="utf-8")

    read_result = read_file(root, "secrets/token.txt")
    search_result = search_files(root, "synthetic-canary")
    list_result = list_files(root, "secrets")
    root_listing = list_files(root)
    create_result = write_file(root, "secrets/new-token.txt", "new-value")
    edit_result = replace_in_file(root, "secrets/token.txt", "synthetic", "changed")

    assert read_result["ok"] is False
    assert search_result == {"ok": True, "hits": [], "truncated": False}
    assert list_result["ok"] is False
    assert "secrets" not in {entry["name"] for entry in root_listing["entries"]}
    assert create_result["ok"] is False
    assert edit_result["ok"] is False
    assert secret_file.read_text(encoding="utf-8") == "synthetic-canary"
    assert not (secret_dir / "new-token.txt").exists()


def test_list_files_includes_hidden_project_configuration_but_hides_sensitive_entries(tmp_path):
    from mycodex.tools import list_files

    root = tmp_path / "workspace"
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "ci.yml").write_text("name: CI", encoding="utf-8")
    (root / ".gitignore").write_text(".venv/", encoding="utf-8")
    (root / ".env").write_text("API_KEY=synthetic", encoding="utf-8")
    (root / ".aws").mkdir()
    (root / ".ruff_cache").mkdir()

    result = list_files(root)
    names = {entry["name"] for entry in result["entries"]}

    assert result["ok"] is True
    assert {".github", ".gitignore"} <= names
    assert not ({".env", ".aws", ".ruff_cache"} & names)


def test_sensitive_directory_symlink_cannot_bypass_file_tool_filter(tmp_path):
    from mycodex.tools import read_file, search_files

    root = tmp_path / "workspace"
    secret_dir = root / "credentials"
    secret_dir.mkdir(parents=True)
    (secret_dir / "token.txt").write_text("linked-canary", encoding="utf-8")
    alias = root / "public-data"
    try:
        os.symlink(secret_dir, alias, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")

    read_result = read_file(root, "public-data/token.txt")
    search_result = search_files(root, "linked-canary", "public-data")

    assert read_result["ok"] is False
    assert search_result["ok"] is False


def test_file_tools_reject_hard_link_aliases_to_outside_files(tmp_path):
    from mycodex.tools import apply_patch, read_file, replace_in_file, search_files

    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("external-hardlink-canary", encoding="utf-8")
    alias = root / "notes.txt"
    try:
        os.link(outside, alias)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Hard-link creation is unavailable: {exc}")

    read_result = read_file(root, "notes.txt")
    search_result = search_files(root, "external-hardlink-canary")
    replace_result = replace_in_file(root, "notes.txt", "external-hardlink-canary", "changed")
    patch_result = apply_patch(
        root,
        "notes.txt",
        [{"old_text": "external-hardlink-canary", "new_text": "changed"}],
    )

    assert read_result["ok"] is False
    assert search_result == {"ok": True, "hits": [], "truncated": False}
    assert replace_result["ok"] is False
    assert patch_result["ok"] is False
    assert outside.read_text(encoding="utf-8") == "external-hardlink-canary"


@pytest.mark.parametrize(
    "relative_path",
    [
        ".docker/config.json",
        ".pulumi/credentials.json",
        ".vault-token",
        ".netrc",
        "service-account.json",
        "serviceAccountKey.json",
    ],
)
def test_common_cloud_credential_paths_are_blocked(tmp_path, relative_path):
    from mycodex.tools import read_file

    root = tmp_path / "workspace"
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("synthetic-cloud-credential", encoding="utf-8")

    result = read_file(root, relative_path)

    assert result["ok"] is False


def test_update_plan_validates_progress_items_and_duplicate_ids(tmp_path):
    accepted = dispatch_tool(
        "update_plan",
        json.dumps({"steps": [{"id": 1, "status": "in_progress"}]}),
        tmp_path,
        timeout=1,
    )
    rejected = dispatch_tool(
        "update_plan",
        json.dumps({"steps": [
            {"id": 1, "status": "in_progress"},
            {"id": 1, "status": ["completed"]},
        ]}),
        tmp_path,
        timeout=1,
    )

    assert accepted == {"ok": True, "steps": [{"id": 1, "status": "in_progress"}]}
    assert rejected["ok"] is False


def test_search_files_checks_sensitive_symlink_target_and_allows_internal_link(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / ".env").write_text("token=inside-secret", encoding="utf-8")
    (root / "source.py").write_text("find-me-internal-link", encoding="utf-8")
    try:
        os.symlink(root / ".env", root / "secret-alias.py")
        os.symlink(root / "source.py", root / "source-alias.py")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")

    secret_result = dispatch_tool(
        "search_files",
        json.dumps({"query": "inside-secret"}),
        root,
        timeout=1,
    )
    internal_result = dispatch_tool(
        "search_files",
        json.dumps({"query": "find-me-internal-link"}),
        root,
        timeout=1,
    )

    assert secret_result["hits"] == []
    assert {
        (hit["path"], hit["line"], hit["text"])
        for hit in internal_result["hits"]
    } == {
        ("source.py", 1, "find-me-internal-link"),
        ("source-alias.py", 1, "find-me-internal-link"),
    }


def test_search_files_revalidates_resolved_alias_targets(tmp_path, monkeypatch):
    from mycodex import tools

    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("outside-search-canary", encoding="utf-8")
    secret = root / ".env"
    secret.write_text("inside-search-canary", encoding="utf-8")
    external_alias = root / "external-alias.py"
    sensitive_alias = root / "sensitive-alias.py"
    external_alias.write_text("alias placeholder", encoding="utf-8")
    sensitive_alias.write_text("alias placeholder", encoding="utf-8")
    original_resolve = type(root).resolve
    alias_targets = {
        external_alias: outside,
        sensitive_alias: secret,
    }

    def resolve_with_aliases(path, *args, **kwargs):
        target = alias_targets.get(path)
        if target is not None:
            return original_resolve(target, *args, **kwargs)
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(type(root), "resolve", resolve_with_aliases)

    outside_result = tools.search_files(root, "outside-search-canary")
    secret_result = tools.search_files(root, "inside-search-canary")

    assert outside_result["hits"] == []
    assert secret_result["hits"] == []


def test_replace_in_file_performs_unique_atomic_text_edit(tmp_path):
    source = tmp_path / "app.py"
    source.write_bytes(b"def answer():\r\n    return 41\r\n")
    original_mode = source.stat().st_mode

    result = dispatch_tool(
        "replace_in_file",
        json.dumps({
            "path": "app.py",
            "old_text": "return 41",
            "new_text": "return 42",
        }),
        tmp_path,
        timeout=1,
    )

    assert result["ok"] is True
    assert result["replacements"] == 1
    assert source.read_bytes() == b"def answer():\r\n    return 42\r\n"
    assert source.stat().st_mode == original_mode
    assert len(list(tmp_path.glob(".*.tmp"))) == 0


def test_replace_in_file_flushes_contents_and_syncs_parent_directory(tmp_path):
    source = tmp_path / "app.py"
    source.write_text("value = 1\n", encoding="utf-8")

    with (
        patch("mycodex.tools.os.fsync", wraps=os.fsync) as sync,
        patch("mycodex.tools.fsync_directory") as sync_directory,
    ):
        result = dispatch_tool(
            "replace_in_file",
            json.dumps({"path": "app.py", "old_text": "1", "new_text": "2"}),
            tmp_path,
            timeout=1,
        )

    assert result["ok"] is True
    assert sync.call_count >= 1
    sync_directory.assert_called_once_with(tmp_path)


def test_write_file_creates_new_file_atomically_without_overwriting(tmp_path):
    result = dispatch_tool(
        "write_file",
        json.dumps({"path": "src/new.py", "content": "value = 42\n"}),
        tmp_path,
        timeout=1,
    )

    assert result == {"ok": False, "error": "Parent directory does not exist."}
    (tmp_path / "src").mkdir()
    result = dispatch_tool(
        "write_file",
        json.dumps({"path": "src/new.py", "content": "value = 42\n"}),
        tmp_path,
        timeout=1,
    )
    assert result == {
        "ok": True,
        "path": "src/new.py",
        "bytes_written": len("value = 42\n"),
    }
    target = tmp_path / "src" / "new.py"
    assert target.read_text(encoding="utf-8") == "value = 42\n"

    duplicate = dispatch_tool(
        "write_file",
        json.dumps({"path": "src/new.py", "content": "overwritten"}),
        tmp_path,
        timeout=1,
    )
    assert duplicate["ok"] is False
    assert "never overwrites" in duplicate["error"]
    assert target.read_text(encoding="utf-8") == "value = 42\n"
    assert list((tmp_path / "src").glob(".*.tmp")) == []


def test_write_file_blocks_path_escape_sensitive_names_and_oversized_content(tmp_path):
    outcomes = [
        dispatch_tool(
            "write_file",
            json.dumps({"path": "../escape.py", "content": "no"}),
            tmp_path,
            timeout=1,
        ),
        dispatch_tool(
            "write_file",
            json.dumps({"path": ".env", "content": "API_KEY=secret"}),
            tmp_path,
            timeout=1,
        ),
        dispatch_tool(
            "write_file",
            json.dumps({"path": "large.txt", "content": "x" * 1_000_001}),
            tmp_path,
            timeout=1,
        ),
    ]

    assert all(not result["ok"] for result in outcomes)
    assert not (tmp_path.parent / "escape.py").exists()
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "large.txt").exists()


def test_replace_in_file_refuses_ambiguous_and_empty_matches(tmp_path):
    source = tmp_path / "app.py"
    source.write_text("value = 1\nvalue = 1\n", encoding="utf-8")
    before = source.read_bytes()

    duplicate = dispatch_tool(
        "replace_in_file",
        json.dumps({"path": "app.py", "old_text": "value = 1", "new_text": "value = 2"}),
        tmp_path,
        timeout=1,
    )
    empty = dispatch_tool(
        "replace_in_file",
        json.dumps({"path": "app.py", "old_text": "", "new_text": "changed"}),
        tmp_path,
        timeout=1,
    )

    assert duplicate["ok"] is False
    assert "exactly once" in duplicate["error"]
    assert empty["ok"] is False
    assert source.read_bytes() == before

    invalid_unicode = dispatch_tool(
        "replace_in_file",
        json.dumps({"path": "app.py", "old_text": "value", "new_text": "\ud800"}),
        tmp_path,
        timeout=1,
    )
    assert invalid_unicode["ok"] is False
    assert "valid UTF-8" in invalid_unicode["error"]
    assert source.read_bytes() == before

    source.write_text("aaa", encoding="utf-8")
    overlapping = dispatch_tool(
        "replace_in_file",
        json.dumps({"path": "app.py", "old_text": "aa", "new_text": "b"}),
        tmp_path,
        timeout=1,
    )
    assert overlapping["ok"] is False
    assert "found 2" in overlapping["error"]
    assert source.read_text(encoding="utf-8") == "aaa"


def test_replace_in_file_blocks_escape_and_secret_files(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 1", encoding="utf-8")
    secret = root / ".env"
    secret.write_text("API_KEY=hidden", encoding="utf-8")

    escape = dispatch_tool(
        "replace_in_file",
        json.dumps({"path": "../outside.py", "old_text": "1", "new_text": "2"}),
        root,
        timeout=1,
    )
    blocked_secret = dispatch_tool(
        "replace_in_file",
        json.dumps({"path": ".env", "old_text": "hidden", "new_text": "changed"}),
        root,
        timeout=1,
    )

    assert escape["ok"] is False
    assert blocked_secret["ok"] is False
    assert outside.read_text(encoding="utf-8") == "secret = 1"
    assert secret.read_text(encoding="utf-8") == "API_KEY=hidden"
