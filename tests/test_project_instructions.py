import json

import pytest

from mycodex.agent import SYSTEM_PROMPT, run_agent
from mycodex.project_instructions import (
    MAX_INSTRUCTION_BYTES,
    discover_workspace_instructions,
    load_workspace_instructions,
)
from mycodex.providers import NormalizedMessage, ProviderConfig
from mycodex.sandbox import DockerSandbox


def test_loads_ancestor_instructions_from_outermost_to_workspace(tmp_path):
    parent = tmp_path / "parent"
    workspace = parent / "workspace"
    workspace.mkdir(parents=True)
    (tmp_path / "AGENTS.md").write_text("outer policy", encoding="utf-8")
    (parent / "AGENTS.md").write_text("parent policy", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("workspace policy", encoding="utf-8")

    context = load_workspace_instructions(workspace)

    assert context is not None
    assert context.index("outer policy") < context.index("parent policy")
    assert context.index("parent policy") < context.index("workspace policy")
    assert "system rules" in context
    assert "nearer files take precedence" in context


def test_returns_none_when_no_instructions_exist(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    assert load_workspace_instructions(workspace) is None


def test_rejects_instruction_files_that_exceed_the_total_limit(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_bytes(b"x" * (MAX_INSTRUCTION_BYTES + 1))

    with pytest.raises(ValueError, match="64 KiB"):
        load_workspace_instructions(workspace)


def test_rejects_instruction_symlink_that_points_outside_its_directory(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "private.md"
    external.write_text("outside guidance", encoding="utf-8")
    instruction_link = workspace / "AGENTS.md"
    try:
        instruction_link.symlink_to(external)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks are unavailable: {exc}")

    with pytest.raises(ValueError, match="must not point outside"):
        load_workspace_instructions(workspace)


def test_target_scope_loads_only_instructions_for_that_path(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "src" / "nested").mkdir(parents=True)
    (workspace / "docs").mkdir()
    (workspace / "AGENTS.md").write_text("root", encoding="utf-8")
    (workspace / "src" / "AGENTS.md").write_text("source", encoding="utf-8")
    (workspace / "src" / "nested" / "AGENTS.md").write_text("nested", encoding="utf-8")
    (workspace / "docs" / "AGENTS.md").write_text("docs", encoding="utf-8")

    instructions = discover_workspace_instructions(
        workspace, target_path="src/nested/module.py"
    )

    assert [item.content for item in instructions] == ["root", "source", "nested"]


def test_recursive_discovery_finds_nested_instructions_in_stable_order(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "zeta").mkdir(parents=True)
    (workspace / "alpha").mkdir()
    (workspace / "AGENTS.md").write_text("root", encoding="utf-8")
    (workspace / "zeta" / "AGENTS.md").write_text("zeta", encoding="utf-8")
    (workspace / "alpha" / "AGENTS.md").write_text("alpha", encoding="utf-8")

    instructions = discover_workspace_instructions(workspace, include_nested=True)

    assert [item.content for item in instructions] == ["root", "alpha", "zeta"]


def test_fresh_agent_run_sends_workspace_instructions_to_model(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text(
        "Run unit tests before finishing.", encoding="utf-8"
    )

    class FinishClient:
        messages = None

        def query_model(self, _model, messages, _tools):
            self.messages = messages
            return NormalizedMessage(None, [{
                "id": "finish",
                "function": {
                    "name": "finish_task",
                    "arguments": '{"summary":"done"}',
                },
            }])

    client = FinishClient()
    result = run_agent(
        task="Inspect the project",
        workspace=workspace,
        model="fake",
        provider=ProviderConfig("fake", "", "FAKE_KEY"),
        max_calls=1,
        timeout=1,
        approval_mode="ask",
        sandbox=DockerSandbox(),
        client=client,
    )

    assert result["exit_status"] == "project_done"
    assert client.messages[0]["role"] == "system"
    assert SYSTEM_PROMPT in client.messages[0]["content"]
    assert "Run unit tests before finishing." in client.messages[0]["content"]


def test_nested_file_rules_load_before_approval_and_defer_same_response_batch(tmp_path):
    workspace = tmp_path / "workspace"
    source_dir = workspace / "src"
    source_dir.mkdir(parents=True)
    (source_dir / "AGENTS.md").write_text(
        "Do not edit generated files.", encoding="utf-8"
    )

    class BatchClient:
        def query_model(self, _model, _messages, _tools):
            return NormalizedMessage(None, [
                {
                    "id": "write",
                    "function": {
                        "name": "write_file",
                        "arguments": '{"path":"src/new.py","content":"value = 1\\n"}',
                    },
                },
                {
                    "id": "command",
                    "function": {
                        "name": "run_command",
                        "arguments": '{"command":"echo should-not-run"}',
                    },
                },
            ])

    class MustNotRunSandbox:
        def run(self, *_args, **_kwargs):
            raise AssertionError("A command ran before the instruction-aware retry.")

    approvals = []
    result = run_agent(
        task="Add a source file",
        workspace=workspace,
        model="fake",
        provider=ProviderConfig("fake", "", "FAKE_KEY"),
        max_calls=1,
        timeout=1,
        approval_mode="ask",
        sandbox=MustNotRunSandbox(),
        client=BatchClient(),
        require_plan=False,
        approval_handler=lambda *args: approvals.append(args) or True,
    )

    tool_results = [message for message in result["messages"] if message.get("role") == "tool"]
    first = json.loads(tool_results[-2]["content"])
    second = json.loads(tool_results[-1]["content"])
    assert result["exit_status"] == "call_limit"
    assert first["operation_executed"] is False
    assert str(source_dir / "AGENTS.md") in first["project_instructions_loaded"]
    assert "Do not edit generated files." in result["messages"][0]["content"]
    assert second["operation_executed"] is False
    assert "same model response" in second["error"]
    assert not (source_dir / "new.py").exists()
    assert approvals == []


def test_command_loads_all_nested_rules_before_approval_or_execution(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "pkg").mkdir(parents=True)
    (workspace / "pkg" / "AGENTS.md").write_text(
        "Run package tests before finishing.", encoding="utf-8"
    )

    class CommandClient:
        def query_model(self, _model, _messages, _tools):
            return NormalizedMessage(None, [{
                "id": "command",
                "function": {
                    "name": "run_command",
                    "arguments": '{"command":"pytest"}',
                },
            }])

    class MustNotRunSandbox:
        def run(self, *_args, **_kwargs):
            raise AssertionError("Command ran before nested rules were provided to the model.")

    approvals = []
    result = run_agent(
        task="Check the project",
        workspace=workspace,
        model="fake",
        provider=ProviderConfig("fake", "", "FAKE_KEY"),
        max_calls=1,
        timeout=1,
        approval_mode="ask",
        sandbox=MustNotRunSandbox(),
        client=CommandClient(),
        require_plan=False,
        approval_handler=lambda *args: approvals.append(args) or True,
    )

    tool_result = json.loads(
        next(message["content"] for message in result["messages"] if message.get("role") == "tool")
    )
    assert result["exit_status"] == "call_limit"
    assert tool_result["operation_executed"] is False
    assert str(workspace / "pkg" / "AGENTS.md") in tool_result["project_instructions_loaded"]
    assert "Run package tests before finishing." in result["messages"][0]["content"]
    assert approvals == []


def test_plan_review_waits_until_nested_instructions_reach_the_model(tmp_path):
    workspace = tmp_path / "workspace"
    package_dir = workspace / "pkg"
    package_dir.mkdir(parents=True)
    (package_dir / "AGENTS.md").write_text(
        "Keep the public API backward compatible.", encoding="utf-8"
    )

    class PlanClient:
        def query_model(self, _model, _messages, _tools):
            return NormalizedMessage(None, [{
                "id": "plan",
                "function": {
                    "name": "submit_plan",
                    "arguments": json.dumps({
                        "summary": "Update the package",
                        "steps": ["Inspect and test"],
                    }),
                },
            }])

    reviews = []
    result = run_agent(
        task="Update the package",
        workspace=workspace,
        model="fake",
        provider=ProviderConfig("fake", "", "FAKE_KEY"),
        max_calls=1,
        timeout=1,
        approval_mode="ask",
        sandbox=DockerSandbox(),
        client=PlanClient(),
        require_plan=True,
        plan_review_handler=lambda *args: reviews.append(args) or True,
    )

    tool_result = json.loads(
        next(message["content"] for message in result["messages"] if message.get("role") == "tool")
    )
    assert result["exit_status"] == "call_limit"
    assert tool_result["operation_executed"] is False
    assert str(package_dir / "AGENTS.md") in tool_result["project_instructions_loaded"]
    assert "Keep the public API backward compatible." in result["messages"][0]["content"]
    assert reviews == []
