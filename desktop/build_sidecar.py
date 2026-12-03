from __future__ import annotations

import subprocess
import os
import venv
from pathlib import Path


DESKTOP_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = DESKTOP_DIR.parent
BUILD_ENV = DESKTOP_DIR / ".build-venv"
BUILD_PYTHON = BUILD_ENV / (
    Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
)


def run(*args: str) -> None:
    subprocess.run(args, cwd=DESKTOP_DIR, check=True)


def main() -> int:
    if not BUILD_PYTHON.exists():
        venv.EnvBuilder(with_pip=True).create(BUILD_ENV)

    run(
        str(BUILD_PYTHON),
        "-m",
        "pip",
        "install",
        "--editable",
        f"{REPOSITORY_ROOT}[anthropic,gemini]",
        "--requirement",
        str(DESKTOP_DIR / "build-requirements.txt"),
    )
    run(
        str(BUILD_PYTHON),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name",
        "mycodex-backend",
        "--paths",
        str(REPOSITORY_ROOT / "src"),
        "--collect-all",
        "mycodex",
        "--hidden-import",
        "anthropic",
        "--hidden-import",
        "google.genai",
        "--distpath",
        str(DESKTOP_DIR / "backend-dist"),
        "--workpath",
        str(DESKTOP_DIR / "backend-build"),
        str(DESKTOP_DIR / "backend_entry.py"),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
