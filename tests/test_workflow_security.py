import re
from pathlib import Path
import tomllib


WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
PROJECT = WORKFLOW.parents[2] / "pyproject.toml"


def test_ci_workflow_limits_token_permissions_and_pins_actions():
    source = WORKFLOW.read_text(encoding="utf-8")
    jobs_section = source.split("jobs:", 1)[1]
    assert len(re.findall(r"(?m)^  [a-z][a-z0-9-]*:\s*$", jobs_section)) == 13

    assert re.search(
        r"(?m)^permissions:\r?\n  contents: read\r?\n\r?\njobs:",
        source,
    )

    step_blocks = re.findall(
        r"(?ms)^      - name: (?P<step>.*?)(?=^      - name: |^  [a-z][a-z0-9-]*:\s*$|\Z)",
        source,
    )
    checkout_steps = [
        step for step in step_blocks if step.splitlines()[0] == "Check out repository"
    ]
    assert len(checkout_steps) == 13
    for step in checkout_steps:
        assert re.search(
            r"(?m)^        uses: actions/checkout@[0-9a-f]{40}(?:\s+# .+)?$",
            step,
        )
        assert re.search(r"(?m)^          persist-credentials: false$", step)

    action_refs = re.findall(r"(?m)^\s+uses:\s*(\S+)", source)
    assert action_refs
    for action_ref in action_refs:
        if action_ref.startswith("./"):
            continue
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", action_ref)


def test_declared_openai_minimum_matches_compatibility_job():
    project = tomllib.loads(PROJECT.read_text(encoding="utf-8"))
    openai_requirement = next(
        dependency for dependency in project["project"]["dependencies"]
        if dependency.startswith("openai>=")
    )
    declared_minimum = openai_requirement.removeprefix("openai>=")
    workflow = WORKFLOW.read_text(encoding="utf-8")
    tested_minimum = re.search(r"openai==([0-9]+(?:\.[0-9]+)+)", workflow)

    assert tested_minimum is not None
    assert declared_minimum == tested_minimum.group(1)


def test_wheel_install_job_smokes_the_installed_web_for_both_artifacts():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    linux_job = workflow.split("  wheel-install:", 1)[1].split(
        "  wheel-install-windows:", 1
    )[0]
    smoke_command = ".wheel-venv/bin/python scripts/smoke_installed_web.py"

    assert (WORKFLOW.parents[2] / "scripts" / "smoke_installed_web.py").is_file()
    assert linux_job.count(smoke_command) == 2
    assert "bandit --severity-level medium -q -r src/mycodex scripts" in workflow


def test_windows_wheel_install_job_smokes_wheel_and_sdist_artifacts():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    windows_job = workflow.split("  wheel-install-windows:", 1)[1].split(
        "  wheel-install-macos:", 1
    )[0]

    assert "runs-on: windows-latest" in windows_job
    assert windows_job.count("scripts/smoke_installed_web.py") == 2
    assert ".\\.wheel-venv\\Scripts\\mycodex-web.exe --help" in windows_job


def test_macos_wheel_install_job_smokes_wheel_and_sdist_artifacts():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    macos_job = workflow.split("  wheel-install-macos:", 1)[1].split(
        "  dependency-audit:", 1
    )[0]

    assert "runs-on: macos-latest" in macos_job
    assert macos_job.count("scripts/smoke_installed_web.py") == 2
    assert ".wheel-venv/bin/mycodex-web --help" in macos_job


def test_macos_webkit_job_runs_browser_acceptance():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    browser_job = workflow.split("  browser-webkit-acceptance:", 1)[1].split(
        "  wheel-install:", 1
    )[0]

    assert "runs-on: macos-latest" in browser_job
    assert "npx playwright install webkit" in browser_job
    assert "MYCODEX_BROWSER_ENGINE=webkit npm run test:browser" in browser_job


def test_firefox_job_runs_browser_acceptance():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    browser_job = workflow.split("  browser-firefox-acceptance:", 1)[1].split(
        "  browser-webkit-acceptance:", 1
    )[0]

    assert "runs-on: ubuntu-latest" in browser_job
    assert "npx playwright install --with-deps firefox" in browser_job
    assert "MYCODEX_BROWSER_ENGINE=firefox npm run test:browser" in browser_job
