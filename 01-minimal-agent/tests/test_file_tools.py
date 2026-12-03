import json
from pathlib import Path
import tempfile
import unittest

from tools import dispatch_tool


class FileToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name) / "workspace"
        self.workspace.mkdir()
        (self.workspace / "src").mkdir()
        (self.workspace / "src" / "main.py").write_text("alpha = 1\nneedle = alpha\n", encoding="utf-8")
        (self.workspace / ".env").write_text("API_KEY=secret-value\n", encoding="utf-8")
        ignored = self.workspace / "node_modules" / "pkg"
        ignored.mkdir(parents=True)
        (ignored / "hidden.py").write_text("needle = 'hidden'\n", encoding="utf-8")

    def dispatch(self, name, args):
        return dispatch_tool(name, json.dumps(args), self.workspace, timeout=1)

    def test_read_file_returns_numbered_source_lines(self):
        result = self.dispatch("read_file", {"path": "src/main.py"})

        self.assertTrue(result["ok"])
        self.assertIn("1: alpha = 1", result["content"])
        self.assertIn("2: needle = alpha", result["content"])

    def test_file_tools_reject_paths_outside_workspace(self):
        result = self.dispatch("read_file", {"path": "../outside.txt"})

        self.assertFalse(result["ok"])
        self.assertIn("inside the workspace", result["error"])

    def test_credentials_are_not_read_or_searched(self):
        read_result = self.dispatch("read_file", {"path": ".env"})
        search_result = self.dispatch("search_files", {"query": "secret-value"})

        self.assertFalse(read_result["ok"])
        self.assertEqual(search_result["hits"], [])

    def test_version_control_metadata_is_not_readable(self):
        metadata = self.workspace / ".git"
        metadata.mkdir()
        (metadata / "config").write_text("remote secrets", encoding="utf-8")

        result = self.dispatch("read_file", {"path": ".git/config"})

        self.assertFalse(result["ok"])
        self.assertIn("not readable", result["error"])

    def test_search_skips_dependency_directories(self):
        result = self.dispatch("search_files", {"query": "needle", "pattern": "*.py"})

        self.assertEqual(len(result["hits"]), 1)
        self.assertEqual(result["hits"][0]["path"], "src\\main.py" if __import__("os").name == "nt" else "src/main.py")


if __name__ == "__main__":
    unittest.main()
