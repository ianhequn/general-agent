import json
from importlib import metadata
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener
import unittest
from unittest.mock import patch

from mycodex import __version__
from mycodex.agent import main, run_agent, save_trajectory
from mycodex.providers import ProviderConfig
from mycodex.sandbox import DockerSandbox
from mycodex.storage import ensure_private_directory
from mycodex.tools import dispatch_tool


class FakeMessage:
    def __init__(self, name, arguments):
        self.role = "assistant"
        self.content = None
        self.tool_calls = [
            type(
                "ToolCall",
                (),
                {
                    "id": "call-1",
                    "function": type(
                        "Function",
                        (),
                        {"name": name, "arguments": json.dumps(arguments)},
                    )(),
                },
            )()
        ]

    def model_dump(self, exclude_none=True):
        call = self.tool_calls[0]
        return {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
            ],
        }


class FakeClient:
    def __init__(self):
        self.chat = type(
            "Chat",
            (),
            {
                "completions": type(
                    "Completions",
                    (),
                    {
                        "create": lambda _self, **kwargs: type(
                            "Response",
                            (),
                            {
                                "choices": [
                                    type(
                                        "Choice",
                                        (),
                                        {"message": FakeMessage("finish_task", {"summary": "packaged"})},
                                    )()
                                ]
                            },
                        )()
                    },
                )()
            },
        )()


class SequenceClient:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.chat = type(
            "Chat",
            (),
            {
                "completions": type(
                    "Completions",
                    (),
                    {
                        "create": lambda _self, **_kwargs: type(
                            "Response",
                            (),
                            {"choices": [type("Choice", (), {"message": next(self.messages)})()]},
                        )()
                    },
                )()
            },
        )()


class PackageSmokeTests(unittest.TestCase):
    def test_saved_trajectory_flushes_contents_before_returning(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "durable-run.json"
            with patch("mycodex.agent.os.fsync", wraps=os.fsync) as sync:
                save_trajectory(path, {"exit_status": "call_limit"})

            expected_syncs = 1 if os.name == "nt" else 2
            self.assertGreaterEqual(sync.call_count, expected_syncs)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["exit_status"], "call_limit")

    def test_saved_trajectory_is_owner_only_on_posix(self):
        if os.name == "nt":
            self.skipTest("POSIX file permission bits are not meaningful on Windows.")

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "private-run.json"
            save_trajectory(path, {"messages": [{"role": "user", "content": "private"}]})

            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_application_managed_run_directories_are_owner_only_on_posix(self):
        if os.name == "nt":
            self.skipTest("POSIX directory permission bits are not meaningful on Windows.")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / ".mycodex"
            runs = root / "runs"
            root.mkdir()
            runs.mkdir()
            os.chmod(root, 0o755)
            os.chmod(runs, 0o755)
            new_runs = Path(temp_dir) / ".mycodex-new" / "runs"
            previous_umask = os.umask(0)
            try:
                ensure_private_directory(root)
                ensure_private_directory(runs)
                ensure_private_directory(new_runs.parent)
                ensure_private_directory(new_runs)
            finally:
                os.umask(previous_umask)

            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(runs.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(new_runs.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(new_runs.stat().st_mode), 0o700)

    def test_cli_rejects_blank_task_before_provider_creation(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp_dir:
            argv = ["mycodex", "--task", " \t ", "--workspace", temp_dir]
            with (
                patch.object(sys, "argv", argv),
                patch("mycodex.agent.create_client") as create_client,
                self.assertRaisesRegex(SystemExit, "--task must contain non-whitespace text"),
            ):
                main()

        create_client.assert_not_called()

    def test_cli_fails_clearly_without_api_key_and_writes_no_trajectory(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp_dir:
            if os.name != "nt":
                os.chmod(temp_dir, 0o755)
            workspace = Path(temp_dir) / "project"
            workspace.mkdir()
            trajectory = Path(temp_dir) / "trajectory.json"
            argv = [
                "mycodex",
                "--task",
                "inspect project",
                "--workspace",
                str(workspace),
                "--trajectory",
                str(trajectory),
            ]

            with (
                patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}),
                patch.object(sys, "argv", argv),
                self.assertRaisesRegex(SystemExit, "DEEPSEEK_API_KEY"),
            ):
                main()

            self.assertFalse(trajectory.exists())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(Path(temp_dir).stat().st_mode), 0o755)

    def test_cli_refuses_locked_workspace_before_provider_or_trajectory_write(self):
        from mycodex.workspace_lock import WorkspaceLease

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "project"
            workspace.mkdir()
            lock_dir = Path(temp_dir) / "locks"
            trajectory = Path(temp_dir) / "existing.json"
            trajectory.write_text('{"keep": true}', encoding="utf-8")
            held_lease = WorkspaceLease(workspace, lock_dir).acquire()
            argv = [
                "mycodex", "--task", "inspect", "--workspace", str(workspace),
                "--trajectory", str(trajectory),
            ]
            try:
                with (
                    patch("mycodex.agent.WorkspaceLease", side_effect=lambda path: WorkspaceLease(path, lock_dir)),
                    patch("mycodex.agent.create_client") as create_client,
                    patch.object(sys, "argv", argv),
                    self.assertRaisesRegex(SystemExit, "already active"),
                ):
                    main()
                create_client.assert_not_called()
                self.assertEqual(trajectory.read_text(encoding="utf-8"), '{"keep": true}')
            finally:
                held_lease.release()

    def test_cli_keyboard_interrupt_saves_cancelled_checkpoint_and_returns_130(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            trajectory = workspace / "trajectory.json"
            provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
            argv = [
                "mycodex", "--task", "inspect", "--workspace", str(workspace),
                "--trajectory", str(trajectory), "--model", "fake-model",
            ]
            with (
                patch("mycodex.agent.create_client", return_value=(object(), provider)),
                patch("mycodex.agent.run_agent", side_effect=KeyboardInterrupt),
                patch.object(sys, "argv", argv),
            ):
                self.assertEqual(main(), 130)

            saved = json.loads(trajectory.read_text(encoding="utf-8"))
            self.assertEqual(saved["exit_status"], "cancelled")
            self.assertIn("inspect workspace state", saved["error"])
            self.assertEqual(saved["task"], "inspect")
            self.assertEqual(saved["messages"][-1], {"role": "user", "content": "inspect"})

    def test_cli_checkpoints_each_tool_result_and_resumes_saved_run(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            trajectory = workspace / "trajectory.json"
            client = SequenceClient([
                FakeMessage("list_files", {"path": "."}),
                FakeMessage("finish_task", {"summary": "resumed and finished"}),
            ])
            provider = ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY")
            create_client = patch("mycodex.agent.create_client", return_value=(client, provider))
            with create_client, patch.object(sys, "argv", [
                "mycodex", "--task", "inspect", "--workspace", str(workspace),
                "--trajectory", str(trajectory), "--model", "fake-model", "--max-calls", "1", "--approval-mode", "auto",
            ]):
                self.assertEqual(main(), 1)

            saved = json.loads(trajectory.read_text(encoding="utf-8"))
            self.assertEqual(saved["exit_status"], "call_limit")
            self.assertEqual(saved["api_calls"], 1)
            self.assertTrue(any(message.get("role") == "tool" for message in saved["messages"]))

            with create_client, patch.object(sys, "argv", [
                "mycodex", "--resume", str(trajectory), "--workspace", str(workspace),
                "--model", "fake-model", "--max-calls", "3", "--approval-mode", "auto",
            ]):
                self.assertEqual(main(), 0)

            saved = json.loads(trajectory.read_text(encoding="utf-8"))
            self.assertEqual(saved["exit_status"], "project_done")
            self.assertEqual(saved["api_calls"], 2)
            self.assertEqual(saved["summary"], "resumed and finished")

    def test_distribution_exposes_version_and_entry_points(self):
        distribution = metadata.distribution("mycodex-agent")
        self.assertEqual(__version__, distribution.version)
        self.assertEqual(distribution.metadata.get("Description-Content-Type"), "text/markdown")
        project_urls = distribution.metadata.get_all("Project-URL", [])
        self.assertIn("Homepage, https://github.com/ianhequn/general-agent", project_urls)
        self.assertIn("Repository, https://github.com/ianhequn/general-agent", project_urls)
        self.assertTrue(distribution.metadata.get_payload().strip())
        scripts = {entry.name for entry in distribution.entry_points if entry.group == "console_scripts"}
        self.assertIn("mycodex", scripts)
        self.assertIn("mycodex-web", scripts)
        self.assertIn("mycodex-provider-smoke", scripts)
        self.assertIn("mycodex-eval", scripts)
        self.assertIn("mycodex-doctor", scripts)

    def test_web_ui_is_in_the_installed_package(self):
        from mycodex.app import WEB_DIR

        self.assertTrue((Path(WEB_DIR) / "index.html").is_file())
        self.assertTrue((Path(WEB_DIR) / "app.js").is_file())
        html = (Path(WEB_DIR) / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="maxCalls"', html)
        self.assertIn('id="commandTimeout"', html)

    def test_local_web_app_serves_ui_and_health(self):
        from fastapi.testclient import TestClient
        from mycodex.app import app

        client = TestClient(app, base_url="http://127.0.0.1")
        home = client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("script-src 'self'", home.headers["content-security-policy"])
        self.assertNotIn("unsafe-inline", home.headers["content-security-policy"].split("script-src ", 1)[1].split(";", 1)[0])
        self.assertEqual(home.headers["x-content-type-options"], "nosniff")
        self.assertIn('src="/static/app.js"', home.text)
        self.assertEqual(client.get("/static/app.js").status_code, 200)
        self.assertEqual(client.get("/api/health").status_code, 200)
        with patch.dict(os.environ, {"OPENAI_API_KEY": "provider-secret-marker"}, clear=True):
            provider_payload = client.get("/api/providers").json()
        providers = {item["id"]: item for item in provider_payload}
        self.assertEqual(providers["openai"]["name"], "OpenAI")
        self.assertEqual(providers["deepseek"]["name"], "DeepSeek")
        self.assertEqual(providers["openrouter"]["name"], "OpenRouter")
        self.assertEqual(providers["siliconflow"]["name"], "SiliconFlow")
        self.assertEqual(providers["openai"]["default_model"], "gpt-6.2-sol")
        self.assertEqual(providers["deepseek"]["default_model"], "deepseek-flash")
        self.assertEqual(providers["gemini"]["default_model"], "gemini-3.8-flash")
        self.assertTrue(providers["openai"]["credential_configured"])
        self.assertTrue(providers["openai"]["credential_required"])
        self.assertFalse(providers["deepseek"]["credential_configured"])
        self.assertFalse(providers["ollama"]["credential_required"])
        self.assertIsNone(providers["ollama"]["credential_configured"])
        self.assertTrue(providers["openai"]["sdk_available"])
        self.assertNotIn("provider-secret-marker", json.dumps(provider_payload))

    def test_local_web_app_rejects_foreign_host_and_origin(self):
        from fastapi.testclient import TestClient
        from mycodex.app import app

        client = TestClient(app, base_url="http://127.0.0.1:8899")
        foreign_host = client.get("/", headers={"host": "attacker.example"})
        foreign_origin = client.get(
            "/", headers={"origin": "https://attacker.example"}
        )
        local_other_port = client.get(
            "/", headers={"origin": "http://127.0.0.1:8900"}
        )
        local_other_host = client.get(
            "/", headers={"origin": "http://localhost:8899"}
        )
        local_other_scheme = client.get(
            "/", headers={"origin": "https://127.0.0.1:8899"}
        )
        malformed_origin = client.get(
            "/", headers={"origin": "http://127.0.0.1:invalid"}
        )
        credential_origin = client.get(
            "/", headers={"origin": "http://user@127.0.0.1:8899"}
        )
        same_origin = client.get(
            "/", headers={"origin": "http://127.0.0.1:8899"}
        )

        self.assertEqual(foreign_host.status_code, 403)
        self.assertEqual(foreign_origin.status_code, 403)
        self.assertEqual(local_other_port.status_code, 403)
        self.assertEqual(local_other_host.status_code, 403)
        self.assertEqual(local_other_scheme.status_code, 403)
        self.assertEqual(malformed_origin.status_code, 403)
        self.assertEqual(credential_origin.status_code, 403)
        self.assertEqual(same_origin.status_code, 200)

    def test_health_endpoint_rejects_invalid_sandbox_image_reference(self):
        from fastapi.testclient import TestClient
        from mycodex.app import app

        client = TestClient(app, base_url="http://127.0.0.1")
        response = client.get("/api/health?image=--privileged")

        self.assertEqual(response.status_code, 422)

    def test_health_endpoint_checks_the_selected_sandbox_image(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from fastapi.testclient import TestClient
        from mycodex.app import app

        commands = []

        def fake_run(command, **_kwargs):
            commands.append(command)
            return SimpleNamespace(
                returncode=0,
                stdout="27.1" if command[1] == "info" else "",
            )

        with (
            patch("mycodex.app.find_host_executable", return_value="docker"),
            patch("mycodex.app.DOCKER_RUN", side_effect=fake_run),
        ):
            client = TestClient(app, base_url="http://127.0.0.1")
            response = client.get("/api/health?image=registry.example/team/agent:latest")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["image"], "registry.example/team/agent:latest")
        self.assertTrue(response.json()["image_available"])
        self.assertEqual(
            commands[1],
            ["docker", "image", "inspect", "registry.example/team/agent:latest"],
        )

    def test_web_entrypoint_starts_real_loopback_server(self):
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]

        process = subprocess.Popen(
            [sys.executable, "-m", "mycodex.app", "--port", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 8
            response = None
            last_error = None
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    with build_opener(ProxyHandler({})).open(
                        f"http://127.0.0.1:{port}/api/providers", timeout=1
                    ) as result:
                        response = result.read()
                    break
                except OSError as exc:
                    last_error = exc
                    time.sleep(0.05)
            if response is None:
                process.terminate()
                output, _ = process.communicate(timeout=5)
                self.fail(
                    f"Web server did not become ready ({last_error}). Server output:\n{output}"
                )
            self.assertIn(b'"gemini"', response)
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def test_installed_agent_runs_a_fake_model_turn(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            result = run_agent(
                task="finish",
                workspace=Path(temp_dir),
                model="fake",
                provider=ProviderConfig("fake", "https://example.invalid/v1", "FAKE_KEY"),
                max_calls=1,
                timeout=1,
                approval_mode="ask",
                sandbox=object(),
                client=FakeClient(),
            )
        self.assertEqual(result["exit_status"], "project_done")
        self.assertEqual(result["summary"], "packaged")

    def test_tool_dispatch_is_available_from_product_package(self):
        result = dispatch_tool("unknown_tool", {}, Path.cwd(), object(), 1)
        self.assertFalse(result["ok"])

    def test_tool_dispatch_rejects_oversized_command_before_sandbox(self):
        from unittest.mock import Mock

        sandbox = Mock()
        result = dispatch_tool(
            "run_command",
            json.dumps({"command": "x" * (DockerSandbox.max_command_bytes + 1)}),
            Path.cwd(),
            1,
            sandbox=sandbox,
        )

        self.assertFalse(result["ok"])
        self.assertIn("64 KiB", result["error"])
        sandbox.run.assert_not_called()

    def test_sandbox_rejects_cli_option_injection_and_invalid_limits(self):
        for kwargs in (
            {"image": "--privileged"},
            {"memory": "--memory-swap=4g"},
            {"cpus": "inf"},
            {"pids_limit": 0},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                DockerSandbox(**kwargs)


if __name__ == "__main__":
    unittest.main()
