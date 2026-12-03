"""Offline checks for local MyCodex runtime prerequisites."""

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from typing import Any
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from .host_tools import find_host_executable
from .providers import PROVIDERS


DEFAULT_SANDBOX_IMAGE = "python:3.12-slim"
OPTIONAL_PROVIDER_MODULES = {
    "anthropic-messages": "anthropic",
    "gemini-interactions": "google.genai",
}


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _ollama_available() -> bool:
    """Probe only the fixed loopback Ollama endpoint; never use a proxy."""
    try:
        response = build_opener(ProxyHandler({})).open(
            "http://127.0.0.1:11434/api/tags",
            timeout=2,
        )
        with response:
            return response.status == 200
    except (OSError, URLError, TimeoutError):
        return False


def _docker_status(image: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}", image):
        return {
            "cli_available": find_host_executable("docker") is not None,
            "daemon_available": False,
            "version": None,
            "image": image,
            "image_available": False,
            "error": "Sandbox image must be a valid image reference.",
        }

    executable = find_host_executable("docker")
    if executable is None:
        return {
            "cli_available": False,
            "daemon_available": False,
            "version": None,
            "image": image,
            "image_available": False,
        }

    try:
        daemon = subprocess.run(
            [executable, "info", "--format", "{{.ServerVersion}}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {
            "cli_available": True,
            "daemon_available": False,
            "version": None,
            "image": image,
            "image_available": False,
        }

    version = daemon.stdout.strip() if daemon.returncode == 0 else None
    image_available = False
    if version:
        try:
            inspected = subprocess.run(
                [executable, "image", "inspect", image],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            image_available = inspected.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            image_available = False

    return {
        "cli_available": True,
        "daemon_available": version is not None,
        "version": version,
        "image": image,
        "image_available": image_available,
    }


def collect_diagnostics(
    image: str = DEFAULT_SANDBOX_IMAGE,
    *,
    environ: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Check local prerequisites without making provider API requests."""
    environment = os.environ if environ is None else environ
    providers = []
    for config in PROVIDERS.values():
        credential_required = config.name != "ollama"
        credential_configured = bool(environment.get(config.api_key_env))
        sdk_module = OPTIONAL_PROVIDER_MODULES.get(config.adapter, "openai")
        sdk_available = _module_available(sdk_module)
        local_server_available = _ollama_available() if config.name == "ollama" else None
        ready = sdk_available and (
            (credential_configured if credential_required else bool(local_server_available))
        )
        providers.append({
            "id": config.name,
            "model": config.default_model or None,
            "api_key_env": config.api_key_env,
            "credential_required": credential_required,
            "credential_configured": credential_configured,
            "sdk_module": sdk_module,
            "sdk_available": sdk_available,
            "local_server_available": local_server_available,
            "ready": ready,
        })

    docker = _docker_status(image)
    python_supported = sys.version_info >= (3, 11)
    ready_provider = any(provider["ready"] for provider in providers)
    ready = python_supported and ready_provider and docker["daemon_available"] and docker["image_available"]
    return {
        "ok": ready,
        "python": {
            "version": ".".join(str(part) for part in sys.version_info[:3]),
            "supported": python_supported,
            "minimum": "3.11",
        },
        "docker": docker,
        "providers": providers,
        "model_requests_made": 0,
        "images_pulled": 0,
        "api_key_values_included": False,
    }


def _human_report(report: dict[str, Any]) -> str:
    lines = ["MyCodex local environment check"]
    python_info = report["python"]
    lines.append(
        f"[{ 'OK' if python_info['supported'] else 'FAIL' }] Python {python_info['version']} "
        f"(minimum {python_info['minimum']})"
    )

    docker = report["docker"]
    if docker.get("error"):
        lines.append(f"[FAIL] {docker['error']}")
    elif not docker["cli_available"]:
        lines.append("[FAIL] Docker CLI not found on PATH")
    elif not docker["daemon_available"]:
        lines.append("[FAIL] Docker daemon is not reachable")
    else:
        lines.append(f"[ OK ] Docker Engine {docker['version']}")
    if docker["daemon_available"]:
        state = "cached" if docker["image_available"] else "not cached"
        lines.append(f"[{' OK ' if docker['image_available'] else 'FAIL'}] Sandbox image {docker['image']}: {state}")

    for provider in report["providers"]:
        if provider["ready"]:
            if provider["credential_required"]:
                lines.append(
                    f"[ OK ] Provider {provider['id']}: SDK installed and "
                    f"{provider['api_key_env']} is set (credential not validated)"
                )
            else:
                lines.append(f"[ OK ] Provider {provider['id']}: local server is reachable")
            continue
        problems = []
        if not provider["sdk_available"]:
            problems.append(f"install SDK module {provider['sdk_module']}")
        if provider["credential_required"] and not provider["credential_configured"]:
            problems.append(f"set {provider['api_key_env']}")
        if provider["id"] == "ollama" and not provider["local_server_available"]:
            problems.append("start Ollama at 127.0.0.1:11434")
        lines.append(f"[ .. ] Provider {provider['id']}: " + "; ".join(problems))

    lines.append(
        "[ OK ] Ready to start a sandboxed run" if report["ok"]
        else "[FAIL] Not ready: configure one Provider and make Docker plus the sandbox image available"
    )
    lines.append("No model API requests were made; API key values are never displayed.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check local MyCodex prerequisites without calling model APIs or pulling images."
    )
    parser.add_argument("--image", default=DEFAULT_SANDBOX_IMAGE, help="Sandbox image to inspect (never pulled)")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    args = parser.parse_args(argv)

    report = collect_diagnostics(args.image)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else _human_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
