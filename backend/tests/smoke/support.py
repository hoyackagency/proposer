"""Skip-or-fail for the browser smoke: skipping is for the host fast loop; the Docker gate sets REQUIRE_SMOKE=1."""

import os

import pytest


def skip_or_fail(reason: str):
    if os.environ.get("REQUIRE_SMOKE"):
        pytest.fail(f"{reason} (REQUIRE_SMOKE is set)", pytrace=False)
    pytest.skip(reason)
