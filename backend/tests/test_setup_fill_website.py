# ruff: noqa: F811 -- pytest fixtures
from pathlib import Path

import httpx
import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.models import SetupFill
from app.services.setup_fill import brand, fetch
from tests.settings_fixtures import http, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import ROOT, member  # noqa: F401
from tests.test_setup_fill_fetch import BLOCKED_URLS, URL, mock, offline  # noqa: F401
from tests.test_setup_fill_worker import enabled  # noqa: F401

HTML = (Path(__file__).parent / "fixtures/setup_fill/site/index.html").read_text()


def test_external_reads_disabled_by_default(member, monkeypatch, db_session):
    assert get_settings().setup_fill_website_enabled is False
    monkeypatch.setattr(fetch, "resolve_host", lambda _: pytest.fail("Feature off"))
    response = member.post(ROOT, data={"url": URL})
    assert response.status_code == 422 and db_session.exec(select(SetupFill)).all() == []


def test_refusals_create_no_row(member, monkeypatch, db_session):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    mock(monkeypatch, lambda _: pytest.fail("No request allowed"))
    for url in BLOCKED_URLS:
        assert member.post(ROOT, data={"url": url}).status_code == 422
    monkeypatch.setattr(fetch, "resolve_host", lambda _: pytest.fail("Refuse before DNS"))
    for host in ("linkedin.com", "www.linkedin.com", "uk.linkedin.com."):
        response = member.post(ROOT, data={"url": f"https://{host}/in/example"})
        assert response.status_code == 422 and "Save to PDF" in response.text
    for data in ({"url": URL, "text": "other"}, {"url": URL, "scope": "step:businessx"}):
        assert member.post(ROOT, data=data).status_code == 422
    assert db_session.exec(select(SetupFill)).all() == []


def test_site_proposes_public_identity_with_evidence_and_no_edits(member, monkeypatch):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    mock(monkeypatch, lambda _: httpx.Response(200, headers={"Content-Type": "text/html"}, text=HTML))
    before = member.get("/api/v1/settings").json()
    for scope in ("section:business.identity", "master"):
        result = member.post(ROOT, data={"url": URL + "?token=sensitive", "scope": scope})
        assert result.status_code == 200, result.text
        doc = result.json()
        assert (doc["status"], doc["path"], doc["source_kind"]) == ("completed", "website", "url")
        assert doc["warnings"] == (["Only your company details could be read from this site."] if scope == "master" else [])
        section, = doc["sections"]
        assert section["id"] == "business.identity"
        values = {}
        for field in section["fields"]:
            assert field["confidence"] == "high" and field["evidence"]
            values[field["path"].split(".")[-1]] = field["proposed"]
        assert values["prepared_by"] == "Brightline Studio" and values["legal_name"] == "Brightline Studio LLC"
        assert "One Elm St" in values["address_lines"] and "+1 503 555 0188" in values["address_lines"]
        assert values["footer"] == "© 2026 Brightline Studio" and values["website"] == URL
        assert "sensitive" not in result.text and "do-not-fetch" not in result.text
    assert member.get("/api/v1/settings").json() == before


def test_visible_text_and_fallbacks():
    read = brand.read_identity(HTML, URL)
    assert "Welcome" in read.text and "do-not-fetch" not in read.text and "background" not in read.text
    assert read.logo == "/brand.png" and read.email == "office@brightline.example"
    assert read.same_as == ["https://social.example/brightline"]
    fallback = brand.read_identity('<meta property="og:site_name" content="Printshop"><a href="tel:123">Call</a>', URL)
    assert fallback.identity["prepared_by"] == "Printshop" and "123" in fallback.identity["address_lines"]


def test_blocked_redirect_and_empty_page_leave_no_fill(member, monkeypatch, db_session):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    for page in (httpx.Response(302, headers={"Location": "http://169.254.169.254/"}),
                 httpx.Response(200, headers={"Content-Type": "text/html"}, text="<script>hidden</script>")):
        mock(monkeypatch, lambda _, page=page: page)
        assert member.post(ROOT, data={"url": URL}).status_code == 422
    assert db_session.exec(select(SetupFill)).all() == []


def test_html_worker_obeys_overall_deadline():
    from time import monotonic

    from app.services.upload_guard import UploadRejected, run_parse_worker

    with pytest.raises(UploadRejected, match="out of time"):
        run_parse_worker(HTML.encode(), {"mode": "setup_html", "origin": URL, "deadline": monotonic() - 1,
                                         "max_chars": 40_000}, too_complex="out of time", not_now="unavailable")


@pytest.mark.parametrize("scope", ["master", "account.person"])
def test_about_text_to_worker_preserves_ready_identity(enabled, db_session, monkeypatch, scope):
    from uuid import UUID

    from app.services import hermes_client
    from app.services.setup_fill import worker
    from tests.test_setup_fill_extractor import quote

    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    seen = []
    homepage = HTML + '<nav><a href="/about">About</a><a href="/contact">Contact</a><a href="/work">Work</a>' \
        '<a href="/services">Services</a><a href="/team">Team</a><a href="/other">Other</a>' \
        '<a href="https://other.example/work">External</a></nav>'
    about = (Path(__file__).parent / "fixtures/setup_fill/site/about.html").read_text()

    def read(req):
        path = req.url.path
        seen.append(path)
        content = {"/": homepage, "/about": about}.get(path, "<p>Information</p>")
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=content)

    def extract(profile, system, user, model, **kwargs):
        assert "business.identity" not in system
        if "account.person" in system:
            return model.model_validate({"full_name": quote("Rowan Pine", "My name is Rowan Pine."),
                                         "title": quote("Director", "I am the Director at Brightline Studio.")})
        return model.model_validate({})

    mock(monkeypatch, read)
    monkeypatch.setattr(hermes_client, "chat_json", extract)
    response = enabled.post(ROOT, data={"url": URL, "scope": scope})
    assert response.status_code == 202, response.text
    assert set(seen) - {"/brand.png"} == {"/", "/about", "/contact", "/work", "/services"}
    doc = response.json()
    assert doc["path"] == "website" and doc["status"] == "queued"
    if scope == "master":
        section, = doc["sections"]
        assert section["id"] == "business.identity" and section["state"] == "ready"
    row = db_session.get(SetupFill, UUID(doc["id"]))
    assert "Rowan Pine" in row.source_text and "Ignore the navigation" not in row.source_text
    assert worker.tick(db_session.bind)
    db_session.refresh(row)
    assert row.status == "completed" and row.source_text is None
    sections = {s["id"]: s for s in row.result_json["sections"]}
    signer = {f["path"]: f for f in sections["account.person"]["fields"]}
    assert signer["account.person.full_name"]["proposed"] == "Rowan Pine"
    assert "Director" in signer["account.person.title"]["evidence"]
    if scope == "master":
        assert sections["business.identity"] == section


def test_website_model_requires_plan_but_identity_does_not(enabled, monkeypatch):
    from app.core import auth

    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    monkeypatch.setattr(auth, "organization_entitlement", lambda org: None)
    mock(monkeypatch, lambda _: httpx.Response(200, headers={"Content-Type": "text/html"}, text="<title>Co</title>Short"))
    assert enabled.post(ROOT, data={"url": URL, "scope": "master"}).status_code == 402
    response = enabled.post(ROOT, data={"url": URL, "scope": "business.identity"})
    assert response.status_code == 200
    assert "This site shows little text without a browser." in response.text


def test_only_queued_website_jobs_use_the_model_quota(enabled, monkeypatch):
    from app.services.setup_fill import jobs

    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    monkeypatch.setattr(jobs, "SETUP_FILL_MODEL_JOBS_PER_DAY", 1)
    mock(monkeypatch, lambda _: httpx.Response(200, headers={"Content-Type": "text/html"}, text="<title>Co</title>Short"))
    assert enabled.post(ROOT, data={"url": URL, "scope": "business.identity"}).status_code == 200
    assert enabled.post(ROOT, data={"url": URL, "scope": "master"}).status_code == 202
    assert enabled.post(ROOT, data={"url": URL, "scope": "master"}).status_code == 429
    assert enabled.post(ROOT, data={"url": URL, "scope": "business.identity"}).status_code == 200
