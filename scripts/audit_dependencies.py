"""Audit runtime requirements declared in pyproject.toml with pip-audit."""

import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib


def main() -> int:
    if importlib.util.find_spec("pip_audit") is None:
        print("pip-audit is not installed; run: python -m pip install pip-audit", file=sys.stderr)
        return 2

    project_root = Path(__file__).resolve().parent.parent
    project = tomllib.loads((project_root / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = project.get("project", {}).get("dependencies")
    if not isinstance(requirements, list) or not all(isinstance(item, str) for item in requirements):
        print("pyproject.toml must declare project.dependencies as a string list.", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="mycodex-dependency-audit-") as temporary_directory:
        requirement_file = Path(temporary_directory) / "runtime-requirements.txt"
        requirement_file.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "pip_audit", "--requirement", str(requirement_file)],
            cwd=project_root,
            check=False,
        )
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
