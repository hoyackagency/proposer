"""Helpers for the offer-template API tests (Part A2). Import the fixtures a test uses by name."""
from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from tests.settings_fixtures import ACME, key, person


@pytest.fixture
def offer_templates_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "offer_templates_enabled", True)


def clients(signed_in, organization_id=ACME) -> SimpleNamespace:
    """Four signed-in callers of one organization: three people and an organization-wide machine key."""
    return SimpleNamespace(viewer=signed_in(person("viewer", organization_id)), member=signed_in(person("member", organization_id)),
                           owner=signed_in(person("owner", organization_id)), key=signed_in(key("member", organization_id)))

JSON = {"content-type": "application/json"}
# Each is a JSON value written into a raw body (the test client cannot encode NaN itself). The last two are exponents a
# Decimal cannot round or hold: a 422 only with the to_decimal and _exact_input of Part A1; a 500 means that code differs.
BAD_JSON_NUMBERS = ("NaN", "Infinity", "-Infinity", "1e400", "0.30000000000000004", '" 10 "', '"1 0"', '"1_000"', '"abc"',
                    '"1e1000000"', '"1e1000000000000000000"')
