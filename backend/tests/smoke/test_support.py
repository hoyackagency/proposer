import pytest

from tests.smoke.support import skip_or_fail


def test_skip_or_fail_fails_when_smoke_is_required(monkeypatch) -> None:
    monkeypatch.setenv("REQUIRE_SMOKE", "1")
    with pytest.raises(pytest.fail.Exception, match="REQUIRE_SMOKE is set"):
        skip_or_fail("no browser")


def test_skip_or_fail_skips_otherwise(monkeypatch) -> None:
    monkeypatch.delenv("REQUIRE_SMOKE", raising=False)
    with pytest.raises(pytest.skip.Exception):
        skip_or_fail("no browser")
