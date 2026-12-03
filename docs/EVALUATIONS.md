# MyCodex Evaluations

MyCodex includes a small fixed task set for comparing coding-agent runs. The cases live inside the installed package, so the runner is available from both a source checkout and a wheel installation.

## List cases without making model requests

```powershell
python -m mycodex.eval_runner --list
```

The built-in cases cover arithmetic, zero-denominator behavior, nested configuration merging, and Markdown TOC generation that must handle fenced code and duplicate heading slugs. Each case starts with a failing unittest fixture, protects its tests from modification, and runs verification independently after the Agent finishes. Where an implementation-content check would over-constrain valid solutions, the task's immutable tests are the functional acceptance criteria.

## Run evaluations

Start Docker and make sure the configured sandbox image is already available. Then set a provider API key in the environment and run:

```powershell
python -m mycodex.eval_runner --provider deepseek --output eval-results/deepseek.json
```

Select one or more cases with repeated `--case` arguments. Use `--model`, `--base-url`, `--api-key-env`, `--max-calls`, `--timeout`, and `--sandbox-image` to control a run. `--max-calls` applies separately to each case.

Every real evaluation sends model API requests and may incur charges. It runs only in temporary fixture directories, inside Docker containers with networking disabled; it does not use or modify the user's selected project workspace. The runner checks Docker and the cached image before contacting the provider. Evaluation reports contain aggregate metrics and case outcomes, not conversation messages or API keys. Reports are written atomically when `--output` is supplied; `eval-results/` is ignored by Git.

## Report fields

- Per case: pass/fail, failure reasons, Agent exit status, API calls, tool calls and names, elapsed time, normalized token usage, baseline failure status, independent verification result, implementation checks and protected-test checks.
- Overall: pass count, total cases, success rate, summed calls, elapsed time and token usage.
- Reproduction metadata: report schema version, SHA-256 fingerprint of the packaged MyCodex source, Python implementation/version, operating system/platform/machine, selected case IDs, per-case API-call limit, command timeout, sandbox image, Docker Engine server version, and installed versions of MyCodex plus the OpenAI, Anthropic, Gemini, FastAPI, HTTPX and Uvicorn distributions.

Token usage is provider-reported and may be absent. The runner does not estimate currency cost because model pricing and provider billing change. The source fingerprint identifies the packaged application code used for a run; the report does not identify the provider's model snapshot or capture every transitive dependency version. Compare reports using the same case set, model identifier, and configuration; this small suite is a regression signal, not a comprehensive measure of coding ability. Reports do not include conversation messages or API keys.

## Development tests

The evaluation runner itself is tested with fake model responses and a fake sandbox, so ordinary CI and `pytest` runs do not contact a model provider or require Docker. Real task runs are an explicit user action.
