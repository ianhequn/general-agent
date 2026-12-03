# Contributing

MyCodex is developed as both a learning project and a local coding-agent product. Product changes belong in `src/mycodex/`; numbered learning stages are independent snapshots and should not be silently rewritten to match the current product.

## Development setup

Use Python 3.11 or newer:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

Optional provider SDKs are installed only when needed:

```powershell
python -m pip install -e ".[anthropic,gemini]"
```

## Before opening a change

Run the repository tests and check the package entry point:

```powershell
python -m pytest -q
python -m mycodex --help
mycodex-provider-smoke --help
```

To audit the current runtime dependency ranges against the vulnerability database, install `pip-audit` and run:

```powershell
python -m pip install pip-audit
python scripts/audit_dependencies.py
```

Thirteen live sandbox and evaluation-fixture tests require a running Docker Engine and a locally available `python:3.12-slim` image. They intentionally skip when those prerequisites are missing and never pull the image automatically. Passing unit tests does not prove container isolation.

The browser acceptance suite uses a local fake Provider and does not need a Provider API key. Install Node.js/npm and Chromium, then run:

```powershell
npm ci
npx playwright install chromium
npm run test:browser
```

The suite creates and removes its own temporary workspace and run data. It checks the main approval, event-stream, recovery, cancellation, and narrow-screen flows; it does not replace the Python API tests or live Docker isolation tests.

The GitHub Actions matrix runs the test suite on Linux, Windows, and macOS across the configured Python versions. A local green run does not replace the remote matrix result.

When changing a provider adapter, run the fake-client regression tests and `python -m pytest tests/test_provider_wire.py -q`. The wire tests use each installed provider SDK against an in-process fake HTTP transport; they verify serialized request paths and fields plus response parsing, without credentials or network access. Install optional SDKs with `python -m pip install -e ".[anthropic,gemini]"` to cover all three native providers. A real one-request Function Calling check is available through `mycodex-provider-smoke`; it requires the provider's environment variable and may incur API charges. It does not execute the returned tool call.

Keep provider tests on fake clients by default. Do not put API keys, `.env` files, personal workspace paths, or private project contents in commits, test fixtures, screenshots, or issue reports.

## Change expectations

- Keep provider-specific request and response handling inside `src/mycodex/providers.py`.
- Validate all model-supplied tool names, JSON arguments, and workspace paths.
- Add tests for tool success, failure, cancellation, and approval behavior when changing the Agent loop.
- Keep UI changes usable at narrow viewport widths and ensure event recovery does not silently approve an operation.
- Describe any security boundary that remains unverified; do not call a mocked or parameter-only check an isolation test.
