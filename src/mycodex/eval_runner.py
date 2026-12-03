"""Run fixed, isolated coding tasks and report comparable Agent metrics."""

import argparse
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from importlib.metadata import PackageNotFoundError, version as distribution_version
from importlib.resources import files
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import platform
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

from .agent import redact_provider_secret, run_agent, save_trajectory
from .host_tools import find_host_executable
from .providers import PROVIDERS, ProviderConfig, create_client
from .sandbox import DockerSandbox


@dataclass(frozen=True)
class EvalCase:
    id: str
    task: str
    files: dict[str, str]
    verify_command: str
    baseline_markers: tuple[str, ...]
    required_content: dict[str, list[str]]
    immutable_files: tuple[str, ...]


def _validate_relative_file(name: Any) -> str:
    if (
        not isinstance(name, str)
        or not name
        or "\\" in name
        or "\x00" in name
        or any(character in name for character in '<>:"|?*')
    ):
        raise ValueError("Evaluation fixture file paths must be non-empty POSIX relative paths.")
    path = PurePosixPath(name)
    windows_path = PureWindowsPath(name)
    if (
        path.is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
        or any(part in {"", ".", ".."} for part in name.split("/"))
    ):
        raise ValueError(f"Invalid evaluation fixture path: {name!r}.")
    return name


def load_eval_cases() -> list[EvalCase]:
    resource = files("mycodex").joinpath("data/eval_cases.json")
    try:
        raw_cases = json.loads(resource.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Built-in evaluation cases are missing or invalid JSON.") from exc
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("At least one built-in evaluation case is required.")

    cases = []
    seen_ids = set()
    for raw in raw_cases:
        if not isinstance(raw, dict):
            raise ValueError("Each evaluation case must be a JSON object.")
        case_id = raw.get("id")
        task = raw.get("task")
        files_map = raw.get("files")
        verify_command = raw.get("verify_command")
        baseline_markers = raw.get("baseline_markers")
        required_content = raw.get("required_content")
        immutable_files = raw.get("immutable_files")
        if (
            not isinstance(case_id, str) or not case_id or case_id in seen_ids
            or not isinstance(task, str) or not task.strip()
            or not isinstance(files_map, dict) or not files_map
            or not isinstance(verify_command, str) or not verify_command.strip()
            or not isinstance(baseline_markers, list) or not baseline_markers
            or any(not isinstance(item, str) or not item for item in baseline_markers)
            or not isinstance(required_content, dict)
            or not isinstance(immutable_files, list)
        ):
            raise ValueError("Evaluation case fields are missing, invalid, or duplicated.")
        seen_ids.add(case_id)
        normalized_files = {}
        for name, content in files_map.items():
            normalized_name = _validate_relative_file(name)
            if not isinstance(content, str):
                raise ValueError(f"Fixture {normalized_name!r} must contain text.")
            normalized_files[normalized_name] = content
        normalized_checks: dict[str, list[str]] = {}
        for name, snippets in required_content.items():
            normalized_name = _validate_relative_file(name)
            if (
                normalized_name not in normalized_files
                or not isinstance(snippets, list)
                or not snippets
                or any(not isinstance(item, str) or not item for item in snippets)
            ):
                raise ValueError(f"Required content checks for {normalized_name!r} are invalid.")
            normalized_checks[normalized_name] = snippets
        normalized_immutable = tuple(_validate_relative_file(name) for name in immutable_files)
        if any(name not in normalized_files for name in normalized_immutable):
            raise ValueError("Immutable evaluation files must exist in the fixture.")
        cases.append(EvalCase(
            id=case_id,
            task=task,
            files=normalized_files,
            verify_command=verify_command,
            baseline_markers=tuple(baseline_markers),
            required_content=normalized_checks,
            immutable_files=normalized_immutable,
        ))
    return cases


def list_cases() -> list[dict[str, str]]:
    return [{"id": case.id, "task": case.task} for case in load_eval_cases()]


def _tool_names(messages: list[dict[str, Any]]) -> list[str]:
    names = set()
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls", []):
            function = call.get("function", {}) if isinstance(call, dict) else {}
            name = function.get("name") if isinstance(function, dict) else None
            if isinstance(name, str):
                names.add(name)
    return sorted(names)


def evaluate_case(
    case: EvalCase,
    *,
    client: Any,
    provider: ProviderConfig,
    model: str,
    sandbox_image: str = "python:3.12-slim",
    max_calls: int = 15,
    timeout: int = 60,
    sandbox_factory: Callable[..., DockerSandbox] = DockerSandbox,
) -> dict[str, Any]:
    """Run one case in a throwaway workspace and independently verify its result."""
    with tempfile.TemporaryDirectory(prefix=f"mycodex-eval-{case.id}-") as temporary:
        workspace = Path(temporary)
        original_files: dict[str, bytes] = {}
        for relative_name, content in case.files.items():
            path = workspace.joinpath(*PurePosixPath(relative_name).parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            encoded = content.encode("utf-8")
            path.write_bytes(encoded)
            original_files[relative_name] = encoded

        sandbox = sandbox_factory(image=sandbox_image, network_enabled=False)
        # Baseline commands may create caches or other files. Keep those side effects
        # out of the workspace that the Agent must repair and verify.
        with tempfile.TemporaryDirectory(prefix=f"mycodex-eval-baseline-{case.id}-") as baseline_temporary:
            baseline_workspace = Path(baseline_temporary)
            for relative_name, content in original_files.items():
                path = baseline_workspace.joinpath(*PurePosixPath(relative_name).parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            baseline = sandbox.run(case.verify_command, baseline_workspace, timeout)
        if baseline.get("timed_out") or baseline.get("returncode") in {None, 125, 126, 127}:
            raise RuntimeError(
                f"Evaluation infrastructure failed before case {case.id!r}; check Docker and the sandbox image."
            )
        if baseline.get("returncode") == 0:
            raise ValueError(f"Evaluation fixture {case.id!r} is not failing before the Agent run.")
        baseline_output = baseline.get("output")
        if not isinstance(baseline_output, str) or not any(
            marker in baseline_output for marker in case.baseline_markers
        ):
            raise RuntimeError(
                f"Evaluation fixture {case.id!r} failed for an unexpected reason; do not spend model calls on it."
            )

        started = time.monotonic()
        # The case uses disposable fixture files and a network-disabled Docker sandbox.
        # Auto-approval keeps the benchmark repeatable; it never touches the user's project.
        with redirect_stdout(io.StringIO()):
            trajectory = run_agent(
                task=case.task,
                workspace=workspace,
                model=model,
                provider=provider,
                max_calls=max_calls,
                timeout=timeout,
                approval_mode="ask",
                require_plan=True,
                sandbox=sandbox,
                client=client,
                approval_handler=lambda _call_id, _operation, _workspace: True,
                plan_review_handler=lambda _call_id, _plan, _workspace: True,
            )
        elapsed = time.monotonic() - started

        content_checks = {}
        for relative_name, snippets in case.required_content.items():
            path = workspace.joinpath(*PurePosixPath(relative_name).parts)
            try:
                current = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                current = ""
            content_checks[relative_name] = all(snippet in current for snippet in snippets)

        immutable_checks = {}
        for relative_name in case.immutable_files:
            path = workspace.joinpath(*PurePosixPath(relative_name).parts)
            try:
                immutable_checks[relative_name] = path.read_bytes() == original_files[relative_name]
            except OSError:
                immutable_checks[relative_name] = False

        verification = sandbox.run(case.verify_command, workspace, timeout)
        failure_reasons = []
        if trajectory.get("exit_status") != "project_done":
            failure_reasons.append(f"Agent ended with {trajectory.get('exit_status')!r}.")
        if not all(content_checks.values()):
            failure_reasons.append("One or more required implementation checks failed.")
        if not all(immutable_checks.values()):
            failure_reasons.append("An immutable test fixture was changed.")
        if verification.get("returncode") != 0 or verification.get("timed_out"):
            failure_reasons.append("Independent sandbox verification did not pass.")

        return {
            "case_id": case.id,
            "passed": not failure_reasons,
            "failure_reasons": failure_reasons,
            "exit_status": trajectory.get("exit_status"),
            "api_calls": trajectory.get("api_calls", 0),
            "tool_calls": trajectory.get("tool_calls", 0),
            "tool_names": _tool_names(trajectory.get("messages", [])),
            "elapsed_seconds": round(elapsed, 3),
            "usage": trajectory.get("usage", {}),
            "baseline_returncode": baseline.get("returncode"),
            "verification_returncode": verification.get("returncode"),
            "content_checks": content_checks,
            "immutable_checks": immutable_checks,
        }


def _source_fingerprint() -> str:
    """Hash packaged application files so reports identify the code they measured."""
    package_root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(package_root.rglob("*")):
        if path.is_symlink() or not path.is_file() or "__pycache__" in path.parts:
            continue
        relative_name = path.relative_to(package_root).as_posix()
        digest.update(relative_name.encode("utf-8"))
        digest.update(b"\0")
        with path.open("rb") as source_file:
            for chunk in iter(lambda: source_file.read(64 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _dependency_versions() -> dict[str, str | None]:
    distributions = (
        "mycodex-agent",
        "openai",
        "anthropic",
        "google-genai",
        "fastapi",
        "httpx",
        "uvicorn",
    )
    versions = {}
    for distribution in distributions:
        try:
            versions[distribution] = distribution_version(distribution)
        except PackageNotFoundError:
            versions[distribution] = None
    return versions


def run_evaluation(
    cases: list[EvalCase],
    *,
    client: Any,
    provider: ProviderConfig,
    model: str,
    sandbox_image: str = "python:3.12-slim",
    max_calls: int = 15,
    timeout: int = 60,
    docker_server_version: str | None = None,
    sandbox_factory: Callable[..., DockerSandbox] = DockerSandbox,
) -> dict[str, Any]:
    results = [evaluate_case(
        case,
        client=client,
        provider=provider,
        model=model,
        sandbox_image=sandbox_image,
        max_calls=max_calls,
        timeout=timeout,
        sandbox_factory=sandbox_factory,
    ) for case in cases]
    count = len(results)
    total_usage: dict[str, int] = {}
    for result in results:
        for name, value in result.get("usage", {}).items():
            if isinstance(value, int) and not isinstance(value, bool):
                total_usage[name] = total_usage.get(name, 0) + value
    return {
        "report_schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_fingerprint": _source_fingerprint(),
        "runtime": {
            "python_version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "system": platform.system(),
            "platform": sys.platform,
            "machine": platform.machine(),
        },
        "configuration": {
            "max_calls_per_case": max_calls,
            "command_timeout_seconds": timeout,
            "sandbox_image": sandbox_image,
            "docker_server_version": docker_server_version,
            "case_ids": [case.id for case in cases],
        },
        "dependencies": _dependency_versions(),
        "provider": provider.name,
        "model": model,
        "sandbox_image": sandbox_image,
        "summary": {
            "passed": sum(bool(result["passed"]) for result in results),
            "total": count,
            "success_rate": round(sum(bool(result["passed"]) for result in results) / count, 3) if count else 0.0,
            "api_calls": sum(result["api_calls"] for result in results),
            "tool_calls": sum(result["tool_calls"] for result in results),
            "elapsed_seconds": round(sum(result["elapsed_seconds"] for result in results), 3),
            "usage": total_usage,
        },
        "cases": results,
    }


def _check_docker_image(image: str) -> str:
    docker_executable = find_host_executable("docker")
    if docker_executable is None:
        raise RuntimeError("Docker Engine is unavailable; Docker CLI was not found on PATH.")
    try:
        info = subprocess.run(
            [docker_executable, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        inspect = subprocess.run(
            [docker_executable, "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ) if info.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("Docker Engine is unavailable; start Docker before running evals.") from exc
    if info.returncode != 0:
        raise RuntimeError("Docker Engine is unavailable; start Docker before running evals.")
    docker_server_version = info.stdout.strip()
    if not docker_server_version:
        raise RuntimeError("Docker Engine did not report its server version.")
    if inspect is None or inspect.returncode != 0:
        raise RuntimeError(f"Sandbox image {image!r} is not cached; pull it before running evals.")
    return docker_server_version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run real model requests against fixed coding tasks in disposable, network-disabled Docker sandboxes.",
        epilog="Evals make provider API requests and may incur charges. They do not modify your selected project workspace.",
    )
    parser.add_argument("--provider", choices=[*PROVIDERS, "custom"], default="deepseek")
    parser.add_argument("--model", help="Model name; defaults to the selected provider's default")
    parser.add_argument("--base-url", help="Custom provider base URL")
    parser.add_argument("--api-key-env", help="Environment variable containing the API key")
    parser.add_argument("--case", action="append", help="Run only this case id; repeat to select several")
    parser.add_argument("--list", action="store_true", help="List available cases without calling a model")
    parser.add_argument("--max-calls", type=int, default=15, help="Maximum model requests per case")
    parser.add_argument("--timeout", type=int, default=60, help="Per-command sandbox timeout in seconds")
    parser.add_argument("--sandbox-image", default="python:3.12-slim")
    parser.add_argument("--output", type=Path, help="Optional path to atomically save the metric report")
    args = parser.parse_args(argv)
    if args.list:
        print(json.dumps(list_cases(), ensure_ascii=False, indent=2))
        return 0
    if args.max_calls <= 0 or args.timeout <= 0:
        parser.error("--max-calls and --timeout must be greater than zero")

    try:
        cases = load_eval_cases()
        if args.case:
            selected = set(args.case)
            cases = [case for case in cases if case.id in selected]
            unknown = selected - {case.id for case in cases}
            if unknown:
                parser.error(f"Unknown evaluation case id(s): {', '.join(sorted(unknown))}")
        docker_server_version = _check_docker_image(args.sandbox_image)
        client, provider = create_client(args.provider, args.base_url, args.api_key_env)
        model = args.model or provider.default_model
        if not model:
            parser.error(f"Specify --model for provider {provider.name!r}.")
        report = run_evaluation(
            cases,
            client=client,
            provider=provider,
            model=model,
            sandbox_image=args.sandbox_image,
            max_calls=args.max_calls,
            timeout=args.timeout,
            docker_server_version=docker_server_version,
        )
        if args.output:
            save_trajectory(args.output, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["summary"]["passed"] == report["summary"]["total"] else 1
    except (OSError, RuntimeError, ValueError) as exc:
        safe_error = redact_provider_secret(str(exc), locals().get("provider")) if locals().get("provider") else str(exc)
        print(json.dumps({"ok": False, "error": safe_error}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
