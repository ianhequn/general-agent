import os

import pytest


@pytest.fixture(autouse=True)
def isolate_git_environment_overrides(monkeypatch):
    """Keep temporary Git repositories independent of runner-injected config."""
    for name in tuple(os.environ):
        if name.startswith("GIT_CONFIG_"):
            monkeypatch.delenv(name, raising=False)
