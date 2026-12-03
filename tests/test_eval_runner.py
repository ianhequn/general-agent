import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from mycodex import eval_runner as eval_module
from mycodex.eval_runner import (
    _check_docker_image,
    _validate_relative_file,
    evaluate_case,
    load_eval_cases,
    run_evaluation,
)
from mycodex.providers import NormalizedMessage, ProviderConfig


class SequenceClient:
    def __init__(self, calls):
        self.calls = list(calls)
        self.request_count = 0

    def query_model(self, _model, _messages, _tools):
        self.request_count += 1
        name, arguments = self.calls.pop(0)
        return NormalizedMessage(None, [{
            "id": f"eval-{self.request_count}",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }], usage={"input_tokens": 10, "output_tokens": 5})


class FakeSandbox:
    def __init__(self, *, image, network_enabled):
        assert image == "test-image"
        assert network_enabled is False
        self.calls = []
        self.workspaces = []

    def run(self, command, workspace, _timeout, _cancel_event=None, on_output=None):
        self.calls.append(command)
        self.workspaces.append(workspace)
        if on_output:
            on_output("eval sandbox output\n")
        return {
            "ok": len(self.calls) > 1,
            "output": "AssertionError: fixture failed" if len(self.calls) == 1 else "2 tests passed",
            "returncode": 1 if len(self.calls) == 1 else 0,
            "timed_out": False,
        }


@pytest.mark.parametrize("path", [
    "../outside.py",
    "/outside.py",
    "C:/outside.py",
    "C:outside.py",
    "folder//file.py",
    "./file.py",
    r"folder\file.py",
])
def test_eval_fixture_rejects_paths_outside_portable_relative_format(path):
    with pytest.raises(ValueError):
        _validate_relative_file(path)


def test_eval_fixture_accepts_nested_posix_relative_path():
    assert _validate_relative_file("src/package/module.py") == "src/package/module.py"


def test_eval_docker_preflight_uses_resolved_absolute_executable(monkeypatch, tmp_path):
    resolved_docker = tmp_path / "trusted-bin" / "docker.exe"
    commands = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        output = "29.6.1\n" if command[1] == "info" else ""
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(
        eval_module,
        "find_host_executable",
        lambda name: str(resolved_docker) if name == "docker" else None,
    )
    monkeypatch.setattr(eval_module.subprocess, "run", fake_run)

    assert _check_docker_image("python:3.12-slim") == "29.6.1"

    assert commands == [
        [str(resolved_docker), "info", "--format", "{{.ServerVersion}}"],
        [str(resolved_docker), "image", "inspect", "python:3.12-slim"],
    ]


def fixing_client():
    return SequenceClient([
        ("submit_plan", {"summary": "Fix addition", "steps": ["Fix and verify add"]}),
        ("update_plan", {"steps": [{"id": 1, "status": "in_progress"}]}),
        ("replace_in_file", {
            "path": "calculator.py",
            "old_text": "return left - right",
            "new_text": "return left + right",
        }),
        ("run_command", {"command": "python -m unittest -v"}),
        ("update_plan", {"steps": [{"id": 1, "status": "completed"}]}),
        ("finish_task", {"summary": "Addition fixed and tests passed"}),
    ])


def test_built_in_eval_cases_fail_before_agent_and_are_safe_fixtures():
    cases = load_eval_cases()

    assert [case.id for case in cases] == [
        "calculator-add", "safe-division", "nested-settings-merge", "markdown-toc-fences"
    ]
    assert all(case.verify_command == "python -m unittest -v" for case in cases)
    assert all(case.immutable_files for case in cases)
    nested_case = next(case for case in cases if case.id == "nested-settings-merge")
    assert set(nested_case.files) == {"settings.py", "test_settings.py"}
    assert nested_case.required_content == {}
    assert nested_case.immutable_files == ("test_settings.py",)
    markdown_case = cases[-1]
    assert set(markdown_case.files) == {"markdown_toc.py", "test_markdown_toc.py"}
    assert markdown_case.required_content == {}
    assert markdown_case.immutable_files == ("test_markdown_toc.py",)


def test_nested_settings_eval_accepts_reference_fix(tmp_path):
    case = next(case for case in load_eval_cases() if case.id == "nested-settings-merge")
    for name, content in case.files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")

    baseline = subprocess.run(
        [sys.executable, "-m", "unittest", "-v"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert baseline.returncode != 0
    assert any(marker in baseline.stdout + baseline.stderr for marker in case.baseline_markers)

    implementation = tmp_path / "settings.py"
    source = implementation.read_text(encoding="utf-8")
    buggy_lines = "    result.update(user_settings)\n    return result\n"
    reference_lines = (
        "    result.update(user_settings)\n"
        "    if isinstance(user_settings.get(\"editor\"), dict):\n"
        "        result[\"editor\"] = {**DEFAULTS[\"editor\"], **user_settings[\"editor\"]}\n"
        "    return result\n"
    )
    assert source.count(buggy_lines) == 1
    implementation.write_text(source.replace(buggy_lines, reference_lines), encoding="utf-8")

    fixed = subprocess.run(
        [sys.executable, "-m", "unittest", "-v"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert fixed.returncode == 0, fixed.stdout + fixed.stderr


def test_markdown_toc_eval_accepts_reference_fix(tmp_path):
    case = next(case for case in load_eval_cases() if case.id == "markdown-toc-fences")
    for name, content in case.files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")

    baseline = subprocess.run(
        [sys.executable, "-m", "unittest", "-v"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert baseline.returncode != 0
    assert any(marker in baseline.stdout + baseline.stderr for marker in case.baseline_markers)

    reference_implementation = '''import re


def generate_toc(markdown):
    entries = []
    used_slugs = {}
    fence = None

    for line in markdown.splitlines():
        if fence is not None:
            closing = re.match(r"^ {0,3}(`+|~+)\\s*$", line)
            if (
                closing
                and closing.group(1)[0] == fence[0]
                and len(closing.group(1)) >= len(fence)
            ):
                fence = None
            continue

        opening = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if opening:
            fence = opening.group(1)
            continue

        heading = re.match(r"^ {0,3}(#{1,6})[ \\t]+(.+?)\\s*#*\\s*$", line)
        if not heading:
            continue

        level = len(heading.group(1))
        title = heading.group(2).strip()
        base_slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        duplicate_index = used_slugs.get(base_slug, 0)
        used_slugs[base_slug] = duplicate_index + 1
        slug = base_slug if duplicate_index == 0 else f"{base_slug}-{duplicate_index}"
        entries.append("  " * (level - 1) + f"- [{title}](#{slug})")

    return "\\n".join(entries)
'''
    (tmp_path / "markdown_toc.py").write_text(reference_implementation, encoding="utf-8")

    fixed = subprocess.run(
        [sys.executable, "-m", "unittest", "-v"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert fixed.returncode == 0, fixed.stdout + fixed.stderr


def test_eval_measures_agent_and_independently_verifies_fix(tmp_path):
    case = load_eval_cases()[0]
    client = fixing_client()
    sandboxes = []

    def sandbox_factory(**kwargs):
        sandbox = FakeSandbox(**kwargs)
        sandboxes.append(sandbox)
        return sandbox

    report = run_evaluation(
        [case],
        client=client,
        provider=ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY"),
        model="fake-model",
        sandbox_image="test-image",
        max_calls=10,
        timeout=9,
        docker_server_version="29.6.1",
        sandbox_factory=sandbox_factory,
    )

    assert report["report_schema_version"] == 1
    fingerprint = report["source_fingerprint"]
    assert len(fingerprint) == 64
    assert all(character in "0123456789abcdef" for character in fingerprint)
    assert report["runtime"]["python_version"]
    assert report["runtime"]["system"]
    assert report["configuration"] == {
        "max_calls_per_case": 10,
        "command_timeout_seconds": 9,
        "sandbox_image": "test-image",
        "docker_server_version": "29.6.1",
        "case_ids": [case.id],
    }
    assert set(report["dependencies"]) == {
        "mycodex-agent", "openai", "anthropic", "google-genai", "fastapi", "httpx", "uvicorn"
    }
    assert all(version is None or isinstance(version, str) for version in report["dependencies"].values())
    serialized_report = json.dumps(report)
    assert "FAKE_KEY" not in serialized_report
    assert '"messages"' not in serialized_report
    assert report["summary"]["passed"] == 1
    assert report["summary"]["total"] == 1
    assert report["summary"]["success_rate"] == 1.0
    assert report["summary"]["api_calls"] == 6
    assert report["summary"]["usage"] == {
        "reported_requests": 6,
        "input_tokens": 60,
        "output_tokens": 30,
        "total_tokens": 90,
        "cached_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    case_result = report["cases"][0]
    assert case_result["passed"] is True
    assert case_result["tool_names"] == [
        "finish_task", "replace_in_file", "run_command", "submit_plan", "update_plan"
    ]
    assert case_result["verification_returncode"] == 0
    assert len(sandboxes) == 1
    assert len(sandboxes[0].calls) == 3
    assert sandboxes[0].workspaces[0] != sandboxes[0].workspaces[1]
    assert sandboxes[0].workspaces[1] == sandboxes[0].workspaces[2]


def test_eval_rejects_a_fixture_that_already_passes_without_spending_model_calls():
    case = load_eval_cases()[0]
    client = fixing_client()

    class PassingBaseline(FakeSandbox):
        def run(self, command, workspace, timeout, _cancel_event=None, on_output=None):
            result = super().run(command, workspace, timeout, _cancel_event, on_output)
            return {**result, "ok": True, "returncode": 0}

    with pytest.raises(ValueError, match="not failing before the Agent run"):
        evaluate_case(
            case,
            client=client,
            provider=ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY"),
            model="fake-model",
            sandbox_image="test-image",
            sandbox_factory=PassingBaseline,
        )
    assert client.request_count == 0


@pytest.mark.parametrize("result", [
    {"ok": False, "output": "docker timed out", "returncode": None, "timed_out": True},
    {"ok": False, "output": "docker CLI missing", "returncode": 127, "timed_out": False},
    {"ok": False, "output": "unexpected test failure", "returncode": 1, "timed_out": False},
])
def test_eval_rejects_unusable_baseline_before_model_requests(result):
    case = load_eval_cases()[0]
    client = fixing_client()

    class InvalidBaseline(FakeSandbox):
        def run(self, _command, _workspace, _timeout, _cancel_event=None, on_output=None):
            return result

    with pytest.raises(RuntimeError, match="Evaluation infrastructure failed|unexpected reason"):
        evaluate_case(
            case,
            client=client,
            provider=ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY"),
            model="fake-model",
            sandbox_image="test-image",
            sandbox_factory=InvalidBaseline,
        )
    assert client.request_count == 0


def test_eval_cli_list_is_offline_and_does_not_create_provider(monkeypatch, capsys):
    def unexpected_call(*_args, **_kwargs):
        raise AssertionError("--list must not access Docker or a model provider")

    monkeypatch.setattr(eval_module, "_check_docker_image", unexpected_call)
    monkeypatch.setattr(eval_module, "create_client", unexpected_call)

    assert eval_module.main(["--list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [case["id"] for case in listed] == [
        "calculator-add", "safe-division", "nested-settings-merge", "markdown-toc-fences"
    ]


def test_eval_cli_reports_preflight_errors_as_json_without_model_requests(monkeypatch, capsys):
    def docker_missing(_image):
        raise RuntimeError("Docker Engine is unavailable")

    def unexpected_provider(*_args, **_kwargs):
        raise AssertionError("Provider must not be created after failed preflight")

    monkeypatch.setattr(eval_module, "_check_docker_image", docker_missing)
    monkeypatch.setattr(eval_module, "create_client", unexpected_provider)

    assert eval_module.main([]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"ok": False, "error": "Docker Engine is unavailable"}


def test_eval_cli_saves_report_and_returns_failure_status(monkeypatch, tmp_path, capsys):
    provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
    report = {
        "provider": "fake",
        "model": "fake-model",
        "summary": {"passed": 0, "total": 1},
        "cases": [{"case_id": "calculator-add", "passed": False}],
    }
    monkeypatch.setattr(eval_module, "_check_docker_image", lambda _image: "29.6.1")
    monkeypatch.setattr(eval_module, "create_client", lambda *_args: (object(), provider))
    run_kwargs = {}

    def fake_run_evaluation(*_args, **kwargs):
        run_kwargs.update(kwargs)
        return report

    monkeypatch.setattr(eval_module, "run_evaluation", fake_run_evaluation)
    output = tmp_path / "eval-report.json"

    status = eval_module.main([
        "--provider", "custom", "--model", "fake-model",
        "--case", "calculator-add", "--output", str(output),
    ])

    assert status == 1
    assert run_kwargs["docker_server_version"] == "29.6.1"
    assert json.loads(output.read_text(encoding="utf-8")) == report
    assert json.loads(capsys.readouterr().out) == report


def test_run_evaluation_empty_selection_has_zero_success_rate():
    report = run_evaluation(
        [],
        client=object(),
        provider=ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY"),
        model="fake-model",
        sandbox_factory=FakeSandbox,
    )

    assert report["summary"]["total"] == 0
    assert report["summary"]["success_rate"] == 0.0
