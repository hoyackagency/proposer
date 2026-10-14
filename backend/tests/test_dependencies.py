"""The Docker image installs `pip install -e .` with no extras, so a runtime import must be a runtime dependency."""

import re
import tomllib
from pathlib import Path


def test_httpx_is_a_runtime_dependency() -> None:
    """hermes_client, the Comfy client and the Fireflies client import httpx; it used to be a dev-only extra."""
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    assert any(re.match(r"httpx\b", requirement) for requirement in project["dependencies"])
