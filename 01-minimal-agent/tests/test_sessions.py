import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import app
from pydantic import ValidationError


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.original_runs_dir = app.RUNS_DIR
        app.RUNS_DIR = self.root / "runs"
        self.addCleanup(setattr, app, "RUNS_DIR", self.original_runs_dir)

    def test_run_changes_includes_tracked_and_safe_untracked_text_files(self):
        workspace = self.root / "project"
        workspace.mkdir()
        subprocess.run(["git", "init", str(workspace)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(workspace), "config", "user.email", "agent@example.test"], check=True)
        subprocess.run(["git", "-C", str(workspace), "config", "user.name", "Agent Test"], check=True)
        tracked = workspace / "tracked.txt"
        tracked.write_text("before\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(workspace), "add", "tracked.txt"], check=True)
        subprocess.run(["git", "-C", str(workspace), "commit", "-m", "init"], check=True, capture_output=True)
        tracked.write_text("after\n", encoding="utf-8")
        (workspace / "new.txt").write_text("added\n", encoding="utf-8")

        app.RUNS_DIR.mkdir(parents=True)
        run_id = "a" * 32
        (app.RUNS_DIR / f"{run_id}.json").write_text(json.dumps({
            "run_id": run_id,
            "workspace": str(workspace),
        }), encoding="utf-8")

        changes = app.get_run_changes(run_id)

        self.assertTrue(changes["is_git"])
        self.assertTrue(any(name.endswith("tracked.txt") for name in changes["files"]))
        self.assertTrue(any(name.endswith("new.txt") for name in changes["files"]))
        self.assertIn("-before", changes["diff"])
        self.assertIn("+added", changes["diff"])

    def test_resume_rejects_completed_session(self):
        app.RUNS_DIR.mkdir(parents=True)
        run_id = "b" * 32
        (app.RUNS_DIR / f"{run_id}.json").write_text(json.dumps({
            "run_id": run_id,
            "exit_status": "project_done",
        }), encoding="utf-8")

        with self.assertRaises(app.HTTPException) as error:
            app.resume_run(run_id)
        self.assertEqual(error.exception.status_code, 409)

    def test_container_image_fields_reject_cli_option_injection(self):
        with self.assertRaises(ValidationError):
            app.RunRequest(task="task", workspace=str(self.root), sandbox_image="--privileged")
        with self.assertRaises(ValidationError):
            app.ImageRequest(image="--volume=/host:/host")

    def test_resume_starts_new_run_from_saved_messages(self):
        app.RUNS_DIR.mkdir(parents=True)
        run_id = "c" * 32
        saved_messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "continue this"},
            {"role": "assistant", "content": "checking"},
        ]
        config = {
            "workspace": str(self.root),
            "provider": "fake",
            "model": "fake-model",
            "base_url": "https://example.invalid/v1",
            "api_key_env": "FAKE_API_KEY",
            "sandbox_image": "python:3.12-slim",
            "sandbox_network": False,
        }
        (app.RUNS_DIR / f"{run_id}.json").write_text(json.dumps({
            "run_id": run_id,
            "task": "continue this",
            "workspace": str(self.root),
            "model": "fake-model",
            "api_calls": 3,
            "exit_status": "call_limit",
            "messages": saved_messages,
            "config": config,
        }), encoding="utf-8")
        fake_provider = app.ProviderConfig("fake", config["base_url"], config["api_key_env"])

        with patch("app.create_client", return_value=(object(), fake_provider)), patch(
            "app.launch_run", return_value=SimpleNamespace(id="d" * 32)
        ) as launch:
            response = app.resume_run(run_id)

        self.assertEqual(response["run_id"], "d" * 32)
        args = launch.call_args
        self.assertEqual(args.kwargs["initial_api_calls"], 3)
        self.assertEqual(args.kwargs["parent_run_id"], run_id)
        self.assertEqual(args.kwargs["initial_messages"][-1]["role"], "user")


if __name__ == "__main__":
    unittest.main()
