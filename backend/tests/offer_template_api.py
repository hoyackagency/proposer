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
