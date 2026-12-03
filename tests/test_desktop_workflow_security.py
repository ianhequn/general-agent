import re
from pathlib import Path


WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "desktop.yml"


def test_desktop_build_workflow_is_read_only_and_pins_external_actions():
    source = WORKFLOW.read_text(encoding="utf-8")

    assert re.search(
        r"(?m)^permissions:\r?\n  contents: read\r?\n",
        source,
    )
    assert "windows-latest, macos-latest, ubuntu-latest" in source
    assert "npm audit --audit-level=moderate" in source
    assert "npm run dist" in source
    assert "persist-credentials: false" in source

    action_refs = re.findall(r"(?m)^\s+uses:\s*(\S+)", source)
    assert action_refs
    for action_ref in action_refs:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", action_ref)
