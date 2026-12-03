import json
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from mycodex import diagnostics


def test_diagnostics_report_ready_provider_without_revealing_key(monkeypatch):
    monkeypatch.setattr(diagnostics, "_module_available", lambda _module: True)
    monkeypatch.setattr(diagnostics, "_docker_status", lambda image: {
        "cli_available": True,
        "daemon_available": True,
        "version": "test-version",
        "image": image,
        "image_available": True,
    })
    monkeypatch.setattr(diagnostics, "_ollama_available", lambda: False)
    secret = "never-print-this-provider-secret"

    report = diagnostics.collect_diagnostics(environ={"OPENAI_API_KEY": secret})
    rendered = diagnostics._human_report(report)

    assert report["ok"] is True
    assert report["model_requests_made"] == 0
    assert report["images_pulled"] == 0
    assert "OPENAI_API_KEY is set (credential not validated)" in rendered
    assert secret not in rendered
    assert secret not in json.dumps(report)


def test_diagnostics_reports_missing_provider_environment_without_values(monkeypatch):
    monkeypatch.setattr(diagnostics, "_module_available", lambda _module: True)
    monkeypatch.setattr(diagnostics, "_docker_status", lambda _image: {
        "cli_available": False,
        "daemon_available": False,
        "version": None,
        "image": None,
        "image_available": False,
    })
    monkeypatch.setattr(diagnostics, "_ollama_available", lambda: False)

    report = diagnostics.collect_diagnostics(environ={})
    rendered = diagnostics._human_report(report)

    assert report["ok"] is False
    assert "set DEEPSEEK_API_KEY" in rendered
    assert "OLLAMA_API_KEY" not in rendered
    assert "API key values are never displayed" in rendered


def test_ollama_readiness_requires_local_server_but_not_an_api_key(monkeypatch):
    monkeypatch.setattr(diagnostics, "_module_available", lambda _module: True)
    monkeypatch.setattr(diagnostics, "_ollama_available", lambda: True)
    monkeypatch.setattr(diagnostics, "_docker_status", lambda image: {
        "cli_available": True,
        "daemon_available": True,
        "version": "test-version",
        "image": image,
        "image_available": True,
    })

    report = diagnostics.collect_diagnostics(environ={})

    ollama = next(provider for provider in report["providers"] if provider["id"] == "ollama")
    assert ollama["credential_required"] is False
    assert ollama["ready"] is True
    assert report["ok"] is True


def test_json_mode_is_machine_readable_and_uses_readiness_exit_code(monkeypatch):
    expected = {
        "ok": False,
        "python": {"supported": True},
        "docker": {},
        "providers": [],
        "model_requests_made": 0,
        "images_pulled": 0,
        "api_key_values_included": False,
    }
    output = StringIO()
    monkeypatch.setattr(diagnostics, "collect_diagnostics", lambda _image: expected)
    monkeypatch.setattr("sys.stdout", output)

    assert diagnostics.main(["--json"]) == 1
    assert json.loads(output.getvalue()) == expected


def test_docker_status_fails_closed_when_cli_is_missing(monkeypatch):
    monkeypatch.setattr(diagnostics, "find_host_executable", lambda _name: None)
    with patch.object(diagnostics.subprocess, "run", side_effect=AssertionError("must not run")):
        status = diagnostics._docker_status("python:3.12-slim")

    assert status == {
        "cli_available": False,
        "daemon_available": False,
        "version": None,
        "image": "python:3.12-slim",
        "image_available": False,
    }


def test_docker_status_rejects_bad_image_without_invoking_docker(monkeypatch):
    monkeypatch.setattr(diagnostics, "find_host_executable", lambda _name: "docker")
    with patch.object(diagnostics.subprocess, "run", side_effect=AssertionError("must not run")):
        status = diagnostics._docker_status("--privileged")

    assert status["cli_available"] is True
    assert status["daemon_available"] is False
    assert status["image_available"] is False
    assert "valid image reference" in status["error"]


def test_docker_status_reports_daemon_version_and_cached_image(monkeypatch):
    commands = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        if command[1] == "info":
            return SimpleNamespace(returncode=0, stdout="29.6.1\n")
        return SimpleNamespace(returncode=0, stdout="[]")

    monkeypatch.setattr(diagnostics, "find_host_executable", lambda _name: "trusted-docker")
    monkeypatch.setattr(diagnostics.subprocess, "run", fake_run)

    status = diagnostics._docker_status("python:3.12-slim")

    assert status["daemon_available"] is True
    assert status["image_available"] is True
    assert status["version"] == "29.6.1"
    assert [command[1] for command in commands] == ["info", "image"]


def test_docker_status_handles_timeout_without_leaking_exception(monkeypatch):
    from subprocess import TimeoutExpired

    monkeypatch.setattr(diagnostics, "find_host_executable", lambda _name: "trusted-docker")
    monkeypatch.setattr(
        diagnostics.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutExpired("docker", 3)),
    )

    status = diagnostics._docker_status("python:3.12-slim")

    assert status["cli_available"] is True
    assert status["daemon_available"] is False
    assert status["image_available"] is False


def test_human_mode_prints_setup_guidance_and_returns_not_ready(monkeypatch, capsys):
    report = {
        "ok": False,
        "python": {"supported": True, "version": "3.12.3", "minimum": "3.11"},
        "docker": {
            "cli_available": False,
            "daemon_available": False,
            "version": None,
            "image": "python:3.12-slim",
            "image_available": False,
        },
        "providers": [{
            "id": "deepseek",
            "ready": False,
            "sdk_available": False,
            "sdk_module": "openai",
            "credential_required": True,
            "credential_configured": False,
            "api_key_env": "DEEPSEEK_API_KEY",
            "local_server_available": None,
        }],
        "model_requests_made": 0,
        "images_pulled": 0,
        "api_key_values_included": False,
    }
    monkeypatch.setattr(diagnostics, "collect_diagnostics", lambda _image: report)

    assert diagnostics.main([]) == 1
    output = capsys.readouterr().out
    assert "Docker CLI not found" in output
    assert "install SDK module openai" in output
    assert "set DEEPSEEK_API_KEY" in output
    assert "No model API requests were made" in output
