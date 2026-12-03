"""Smoke-test the installed MyCodex Web entry point without external APIs."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


def _request(opener, url: str, timeout: float = 3.0) -> tuple[bytes, dict[str, str]]:
    with opener.open(url, timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError(f"GET {url} returned HTTP {response.status}.")
        headers = {name.lower(): value for name, value in response.headers.items()}
        return response.read(), headers


def main() -> int:
    entry_name = "mycodex-web.exe" if os.name == "nt" else "mycodex-web"
    entry_point = Path(sys.executable).with_name(entry_name)
    if not entry_point.is_file():
        raise RuntimeError(f"Installed Web entry point was not found: {entry_point.name}")
    help_result = subprocess.run(
        [str(entry_point), "--help"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if help_result.returncode != 0:
        raise RuntimeError(
            "Installed Web entry point --help failed:\n"
            f"{help_result.stdout}\n{help_result.stderr}"
        )

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    opener = build_opener(ProxyHandler({}))
    sentinel = "mycodex-wheel-smoke-secret-sentinel"
    environment = os.environ.copy()
    environment["DEEPSEEK_API_KEY"] = sentinel
    with tempfile.TemporaryDirectory(prefix="mycodex-installed-web-") as temporary_directory:
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from mycodex.app import main; raise SystemExit(main())",
                "--port",
                str(port),
            ],
            cwd=temporary_directory,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        log_output = bytearray()

        def capture_output() -> None:
            assert process.stdout is not None
            for chunk in iter(lambda: process.stdout.read(4096), b""):
                log_output.extend(chunk)
                if len(log_output) > 65_536:
                    del log_output[:-65_536]

        output_reader = threading.Thread(target=capture_output, daemon=True)
        output_reader.start()
        base_url = f"http://127.0.0.1:{port}"
        try:
            for _attempt in range(100):
                if process.poll() is not None:
                    output_reader.join(timeout=1)
                    details = log_output.decode("utf-8", errors="replace")
                    raise RuntimeError(f"Web process exited with {process.returncode}:\n{details}")
                try:
                    html, headers = _request(opener, base_url, timeout=1.0)
                    break
                except (OSError, URLError, TimeoutError):
                    time.sleep(0.1)
            else:
                details = log_output.decode("utf-8", errors="replace")
                raise RuntimeError(f"Web process did not become ready:\n{details}")

            if b'id="advancedSettings"' not in html:
                raise RuntimeError("Installed home page is missing the advanced settings control.")
            if not headers.get("content-security-policy"):
                raise RuntimeError("Installed home page is missing its Content-Security-Policy header.")

            script, _ = _request(opener, f"{base_url}/static/app.js")
            if len(script) < 100:
                raise RuntimeError("Installed JavaScript asset is empty or incomplete.")

            providers_payload, _ = _request(opener, f"{base_url}/api/providers")
            providers = json.loads(providers_payload)
            provider_ids = {provider.get("id") for provider in providers if isinstance(provider, dict)}
            if not {"openai", "deepseek", "anthropic", "gemini"} <= provider_ids:
                raise RuntimeError("Installed provider endpoint is missing a built-in provider.")
            if sentinel.encode("ascii") in providers_payload:
                raise RuntimeError("Provider endpoint exposed an API key value.")

            health_payload, _ = _request(opener, f"{base_url}/api/health", timeout=10.0)
            health = json.loads(health_payload)
            if not isinstance(health.get("docker_available"), bool):
                raise RuntimeError("Installed health endpoint returned an invalid Docker status.")
            print("Installed Web entry point smoke passed (home, CSP, JS, providers, health).")
            return 0
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            output_reader.join(timeout=5)
            if process.stdout is not None:
                process.stdout.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Installed Web smoke failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
