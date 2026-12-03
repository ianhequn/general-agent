from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from sandbox import DockerSandbox


class SandboxTests(unittest.TestCase):
    def test_missing_docker_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            sandbox = DockerSandbox()
            with patch("sandbox.subprocess.Popen", side_effect=FileNotFoundError("docker missing")):
                result = sandbox.run("echo must not run on host", Path(directory), 2)

        self.assertFalse(result["ok"])
        self.assertIn("Install and start Docker Desktop", result["error"])
        self.assertEqual(result["sandbox"], "docker")

    def test_container_defaults_disable_network_and_do_not_pull_images(self):
        process = unittest.mock.MagicMock()
        process.communicate.return_value = ("sandboxed\n", None)
        process.returncode = 0
        process.poll.return_value = 0

        with tempfile.TemporaryDirectory() as directory:
            with patch("sandbox.subprocess.Popen", return_value=process) as popen:
                result = DockerSandbox().run("echo sandboxed", Path(directory), 3)

        command = popen.call_args.args[0]
        self.assertIn("--pull=never", command)
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertIn("--read-only", command)
        self.assertIn("head -c 262144", command[-3])
        self.assertEqual(command[-1], "echo sandboxed")
        self.assertTrue(result["ok"])


if __name__ == "__main__":
    unittest.main()
