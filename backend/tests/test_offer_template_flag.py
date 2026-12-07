from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import OfferTemplates, install_refusal_handler
from app.core import auth
from app.core.config import Settings, get_settings
from app.services.offer_templates import Refusal


def test_setting_defaults_off_and_reads_the_environment(monkeypatch):
    assert Settings.model_fields["offer_templates_enabled"].default is False
    monkeypatch.setenv("OFFER_TEMPLATES_ENABLED", "true")
    assert Settings().offer_templates_enabled is True      # a fresh instance: the cached get_settings() is not disturbed

def _probe() -> TestClient:
    api = FastAPI(); auth.install_error_handler(api); install_refusal_handler(api)
    api.get("/x", dependencies=[OfferTemplates])(lambda: {"ok": True})
    @api.get("/stale")
    def stale():
        raise Refusal(409, "Reload.", "stale_revision", current={"revision": 2})
    return TestClient(api)

def test_off_is_404_with_the_code_and_on_passes(monkeypatch):
    client = _probe()
    refused = client.get("/x")
    assert refused.status_code == 404
    assert refused.json() == {"detail": "Offer templates are not enabled.", "code": "offer_templates_disabled"}
    monkeypatch.setattr(get_settings(), "offer_templates_enabled", True)
    assert client.get("/x").json() == {"ok": True}
    assert client.get("/stale").json() == {"detail": "Reload.", "code": "stale_revision", "current": {"revision": 2}}

def test_sign_in_is_asked_before_the_flag(monkeypatch):   # record 9.7; the route guard in tests/test_auth_routes.py expects 401
    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test"); auth.get_auth.cache_clear()
    try:
        assert _probe().get("/x").status_code == 401
    finally:
        auth.get_auth.cache_clear()

@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.override.yml"])
def test_the_setting_reaches_the_backend_container(name):
    path = Path(__file__).resolve().parents[2] / name
    if not path.exists():
        pytest.skip("the test image does not carry this file at the repository root")
    assert "OFFER_TEMPLATES_ENABLED: ${OFFER_TEMPLATES_ENABLED:-false}" in path.read_text()
