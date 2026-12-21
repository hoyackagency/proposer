# ruff: noqa: F401,F811
import base64
import io
from uuid import UUID

import httpx
import pytest
from PIL import Image

from app.core.config import get_settings
from app.models import SetupFill
from app.schemas.org_settings import MIN_CONTRAST_WITH_WHITE, contrast_with_white
from app.services.setup_fill import brand
from tests.settings_fixtures import http, signed_in
from tests.test_setup_fill_autofill import ROOT, member
from tests.test_setup_fill_fetch import URL, mock, offline
from tests.test_setup_fill_website import HTML

SETTINGS = "/api/v1/settings"
LOGO = "business.identity.logo"
COLORS = "business.identity.colors"


def image():
    output = io.BytesIO()
    Image.new("RGB", (1800, 900), "#003399").save(output, format="JPEG")
    return output.getvalue()


@pytest.fixture
def site(monkeypatch, member):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    html = HTML + """
    <meta name="theme-color" content="#3BA3FF">
    <style>:root { --brand-primary: #3BA3FF } p {color:#fff; background:#aaaaaa}</style>
    <link rel="stylesheet" href="https://other.example/ignore.css">
    <link rel="stylesheet" href="/1.css"><link rel="stylesheet" href="/2.css"><link rel="stylesheet" href="/3.css">
    """
    seen = []

    def reader(request):
        path = request.url.path
        seen.append(path)
        if path == "/brand.png":
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=image())
        if path == "/1.css":
            return httpx.Response(200, headers={"Content-Type": "text/css"}, text="a{--accent: #F0209F; color:#1717AB}")
        if path == "/2.css":
            return httpx.Response(200, headers={"Content-Type": "text/css"}, text="a{color:#00DDAA}b{color:#00DDAA}")
        assert path == "/"
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=html)

    mock(monkeypatch, reader)
    response = member.post(ROOT, data={"url": URL, "scope": "business.identity"})
    assert response.status_code == 200, response.text
    assert set(seen) == {"/", "/brand.png", "/1.css", "/2.css"}
    return response.json()


def test_website_colors_and_logo_require_review(member, site, db_session):
    fields = {field["path"]: field for field in site["sections"][0]["fields"]}
    colors = fields[COLORS]
    assert colors["original"] == {"primary": "#3BA3FF", "accent": "#F0209F", "highlight": "#00DDAA"}
    assert colors["proposed"]["primary"] != "#3BA3FF"
    for role, color in colors["proposed"].items():
        assert contrast_with_white(color) >= MIN_CONTRAST_WITH_WHITE[role]
    preview = fields[LOGO]["preview"]
    assert preview.startswith("data:image/png;base64,")
    with Image.open(io.BytesIO(base64.b64decode(preview.partition(",")[2]))) as logo:
        assert logo.width <= 200
    row = db_session.get(SetupFill, UUID(site["id"]))
    assert row.attachment_type == "image/png" and len(row.attachment) < 2_500_000
    with Image.open(io.BytesIO(row.attachment)) as logo:
        assert logo.mode == "RGBA" and logo.width <= 1600
    before = member.get(SETTINGS).json()
    assert not before["settings"]["identity"]["logo_light"]
    response = member.post(f"{ROOT}/{row.id}/apply", json={"accept": [LOGO, COLORS]})
    assert response.status_code == 200, response.text
    group, = response.json()["groups"]
    assert group["status"] == "written"
    after = member.get(SETTINGS).json()
    assert after["version"] == before["version"] + 1
    assert after["settings"]["identity"]["logo_light"]
    assert after["settings"]["identity"]["colors"] == colors["proposed"]
    db_session.refresh(row)
    assert row.attachment is None


def test_accepting_only_colors_does_not_publish_logo(member, site):
    url = f"{ROOT}/{site['id']}/apply"
    assert member.post(url, json={"accept": [LOGO], "edits": {LOGO: "forged"}}).status_code == 422
    assert member.post(url, json={"accept": [COLORS]}).status_code == 200
    assert not member.get(SETTINGS).json()["settings"]["identity"]["logo_light"]


def test_logo_sources_and_svg_advice(member, monkeypatch):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    html = ('<title>Brightline</title><header><img class="logo" src="/fallback.png"></header>'
            '<meta property="og:image" content="/social.jpg"><link rel="apple-touch-icon" href="/icon.svg">')
    assert brand.read_identity(html, URL).logo == "/icon.svg"
    assert brand.read_identity(html.split("<link")[0], URL).logo == "/social.jpg"
    assert brand.read_identity(html.split("<meta")[0], URL).logo == "/fallback.png"
    mock(monkeypatch, lambda _: httpx.Response(200, headers={"Content-Type": "text/html"}, text=html))
    result = member.post(ROOT, data={"url": URL, "scope": "business.identity"}).json()
    assert "Your logo is an SVG file. Upload it as a PNG in the company card." in result["warnings"]
    assert all(f["path"] != LOGO for f in result["sections"][0]["fields"])


def test_guarded_extras_keep_same_host_across_redirects_and_enforce_type_caps(monkeypatch):
    from time import monotonic

    from app.services.setup_fill import fetch

    for kind, media, limit in [("css", "text/css", fetch.MAX_CSS), ("logo", "image/png", fetch.MAX_LOGO)]:
        def too_long(_, media=media, limit=limit):
            return httpx.Response(200, headers={"content-type": media}, content=b"x" * (limit + 1))
        mock(monkeypatch, too_long)
        with pytest.raises(ValueError):
            fetch.fetch_page(fetch.check_url(URL), monotonic() + 20, resource=kind)
    calls = []

    def redirect(request):
        calls.append(request.url.path)
        return httpx.Response(302, headers={"location": "https://8.8.8.8/external"})

    mock(monkeypatch, redirect)
    with pytest.raises(ValueError):
        fetch.fetch_page(fetch.check_url(URL), monotonic() + 20, resource="css", same_host=b"brightline.example")
    assert calls == ["/"]


def test_image_limits_and_palette_fallback():
    from time import monotonic

    from app.services.setup_fill import website

    data = website._parse(image(), "logo", monotonic() + 10)
    originals, adjusted = brand.palette([], data["palette"])
    assert originals["primary"] == adjusted["primary"]
    assert brand.css_colors("body{color:#aaa; background:#000000}a{--brand-primary:#abc}")["named"] == {
        "primary": "#AABBCC"}
    assert brand.css_colors("body{color:#aaa; background:#000000}")["counts"] == {}
    # Synthetic compressed image exceeds the pixel guard before decoding.
    with Image.new("1", (8000, 5001)) as oversized:
        buf = io.BytesIO()
        oversized.save(buf, format="PNG")
    with pytest.raises(ValueError):
        website._parse(buf.getvalue(), "logo", monotonic() + 10)


def test_site_logo_can_never_replace_more_recent_settings(member, site):
    before = member.get(SETTINGS).json()
    identity = {**before["settings"]["identity"], "footer": "New footer"}
    assert member.patch(SETTINGS + "/identity", json=identity, headers={"If-Match": str(before["version"])}).is_success
    result = member.post(f"{ROOT}/{site['id']}/apply", json={"accept": [LOGO]}).json()
    assert result["groups"][0]["fields"][0]["status"] == "changed_since_review"
    assert not member.get(SETTINGS).json()["settings"]["identity"]["logo_light"]


def test_rolled_back_apply_preserves_previous_logo(member, site, db_session, monkeypatch, tmp_path):

    from sqlalchemy.orm.attributes import flag_modified

    from app.services import file_store, settings_store
    from app.services.setup_fill import apply
    from tests.settings_fixtures import CLIENT_ORG, OLIVE

    monkeypatch.setattr(get_settings(), "client_assets_dir", tmp_path)
    files = {}
    monkeypatch.setattr(file_store, "publish", lambda path: files.update({path: path.read_bytes()}))
    monkeypatch.setattr(file_store, "discard", lambda path: files.pop(path, None))
    # Save a previous PNG and review the new candidate against that exact settings version.
    previous = io.BytesIO()
    Image.new("RGB", (2, 2), "#FFC100").save(previous, "PNG")
    saved = settings_store.store_logo(db_session, organization_id=CLIENT_ORG, variant="light",
                                      content=previous.getvalue(), suffix=".png", actor=OLIVE, expected_version=1)
    old = tmp_path / saved.settings["identity"]["logo_light"]
    row = db_session.get(SetupFill, UUID(site["id"]))
    fields = row.result_json["sections"][0]["fields"]
    logo = next(field for field in fields if field["path"] == LOGO)
    logo["current"] = {"logo_light": old.relative_to(tmp_path).as_posix(), "version": saved.version}
    flag_modified(row, "result_json")
    db_session.commit()
    original = apply._save

    def failed(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result.groups[0].status == "written"
        raise RuntimeError("Simulated failure after storing a logo")

    with monkeypatch.context() as patch:
        patch.setattr(apply, "_save", failed)
        with pytest.raises(RuntimeError, match="Simulated failure"):
            apply.apply(db_session, row, [LOGO], {}, OLIVE)
    db_session.rollback()
    assert old.read_bytes() == previous.getvalue()
    assert files == {old: previous.getvalue()}
    assert row.applied_at is None and row.attachment
    assert apply.apply(db_session, row, [LOGO], {}, OLIVE).groups[0].status == "written"
    new = tmp_path / settings_store.get_org_settings(db_session, CLIENT_ORG).identity.logo_light
    assert new != old and not old.exists()
    assert files == {new: new.read_bytes()}


def test_logo_review_cannot_mix_a_previous_image_and_the_next_version(db_session, monkeypatch):
    from types import SimpleNamespace

    from app.services import settings_store
    from app.services.setup_fill import website
    from tests.settings_fixtures import CLIENT_ORG

    values = settings_store.NEUTRAL_SETTINGS.model_dump(mode="json")
    first = SimpleNamespace(settings=values, version=1)
    later = SimpleNamespace(settings={**values, "identity": {**values["identity"], "logo_light": "manual.png"}}, version=2)
    reads = iter([first, later])
    monkeypatch.setattr(settings_store, "_row", lambda *_: next(reads))
    review = website._review(db_session, SimpleNamespace(organization_id=CLIENT_ORG), ["business.identity"],
                             {"legal_name": "Sample"}, {}, {}, {"preview": "png"})
    logo = next(item for item in review[0].fields if item.path == LOGO)
    assert logo.current == {"logo_light": values["identity"]["logo_light"], "version": 1}
    assert next(reads) is later


def test_expired_logo_cannot_be_applied_even_before_cleanup(member, site, db_session):
    from datetime import UTC, datetime, timedelta

    from app.services.setup_fill import retention

    row = db_session.get(SetupFill, UUID(site["id"]))
    assert retention.sweep(db_session) == 0
    row.finished_at = datetime.now(UTC) - timedelta(days=8)
    db_session.commit()
    url = f"{ROOT}/{row.id}"
    fields = {field["path"]: field for field in member.get(url).json()["sections"][0]["fields"]}
    assert fields[LOGO]["preview"] is None and fields[LOGO]["status"] == "invalid"
    assert fields[LOGO]["invalid_reason"] == retention.EXPIRED
    assert member.post(f"{url}/apply", json={"accept": [LOGO]}).status_code == 409
    db_session.expire_all()
    assert retention.sweep(db_session) == 1
    assert retention.sweep(db_session) == 0
    db_session.refresh(row)
    assert row.attachment is None and row.attachment_type is None
    assert "data:image" not in str(row.result_json)
    assert member.post(f"{url}/apply", json={"accept": [COLORS]}).status_code == 200


def test_running_logo_survives_cleanup_until_job_failure(site, db_session):
    from app.services.setup_fill import jobs, retention

    row = db_session.get(SetupFill, UUID(site["id"]))
    row.status = "running"
    db_session.commit()
    assert retention.sweep(db_session) == 0
    assert row.attachment
    jobs.fail(db_session, row, "Interrupted")
    db_session.refresh(row)
    assert row.attachment is None and row.attachment_type is None
    assert "data:image" not in str(row.result_json)
