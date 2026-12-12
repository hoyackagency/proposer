import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import design_tokens
from app.services.document_service import render_preview_html
from tests.visual_fixtures import place_all, visual_db  # noqa: F401


@pytest.fixture
def http():
    return TestClient(app)


def test_font_is_served_with_a_long_cache(http) -> None:
    response = http.get("/api/v1/assets/fonts/OpenSans-Regular.ttf")
    assert response.status_code == 200
    assert response.headers["content-type"] == "font/ttf"
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert response.content == (design_tokens.FONTS_DIR / "OpenSans-Regular.ttf").read_bytes()


@pytest.mark.parametrize("name", ["Nope.ttf", "..%2Flogo-light.png", "../logo-light.png", "%2e%2e%2fOpenSans-Regular.ttf", "opensans-regular.ttf"])
def test_anything_off_the_whitelist_is_404(http, name) -> None:
    assert http.get(f"/api/v1/assets/fonts/{name}").status_code == 404


def test_every_whitelisted_font_is_served(http) -> None:
    for file in design_tokens.FONT_FILES.values():
        assert http.get(f"/api/v1/assets/fonts/{file}").status_code == 200


def test_preview_frame_can_load_only_public_fonts(http) -> None:
    # A sandboxed srcDoc has an opaque origin even when the parent serves /api.
    headers = {"Origin": "null"}
    for file in design_tokens.FONT_FILES.values():
        response = http.get(f"/api/v1/assets/fonts/{file}", headers=headers)
        assert response.headers.get("access-control-allow-origin") == "*"
    missing = http.get("/api/v1/assets/fonts/missing.ttf", headers=headers)
    assert missing.status_code == 404 and "access-control-allow-origin" not in missing.headers


def test_preview_stays_under_the_gateway_cap(visual_db) -> None:
    place_all(visual_db.session, visual_db.proposal)
    assert len(render_preview_html(visual_db.session, visual_db.proposal.id)) < 900_000
