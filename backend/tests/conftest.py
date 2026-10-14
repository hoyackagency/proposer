"""Test-session setup shared by every test module."""

import pytest

from app.core.config import get_settings


@pytest.fixture(scope="session", autouse=True)
def no_background_workers_and_no_comfy_key():
    """A test that starts the app (`with TestClient(app)`) must never start a real worker or hold the .env Comfy key.

    The attributes are set on the cached settings object, the one app.main reads, and put back afterwards. Environment
    variables are left alone, so tests that build Settings(_env_file=None) still see the code defaults.
    """
    settings = get_settings()
    names = ("visuals_worker_enabled", "adversarial_worker_enabled", "comfy_cloud_api_key")
    saved = {name: getattr(settings, name) for name in names}
    settings.visuals_worker_enabled = False
    settings.adversarial_worker_enabled = False
    settings.comfy_cloud_api_key = None
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(settings, name, value)
