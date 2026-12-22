# ruff: noqa: F811 -- pytest fixtures
from pathlib import Path

import httpx
import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.models import SetupFill
from app.services.setup_fill import brand, fetch, website
from tests.settings_fixtures import http, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import ROOT, member  # noqa: F401
from tests.test_setup_fill_fetch import BLOCKED_URLS, URL, mock, offline  # noqa: F401
from tests.test_setup_fill_worker import enabled  # noqa: F401

HTML = (Path(__file__).parent / "fixtures/setup_fill/site/index.html").read_text()
# A reduced theme-built page: a name as its only structured data, lazy-loaded header logos, a palette held in
# variables, and its address, phone and footer as plain text.
KADENCE = (Path(__file__).parent / "fixtures/setup_fill/site/kadence.html").read_text()
IDENTITY = "business.identity"


def page(text):
    return httpx.Response(200, headers={"Content-Type": "text/html"}, text=text)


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


def refused(client, url, scope=None):
    response = client.post(ROOT, data={"url": url, "scope": scope} if scope else {"url": url})
    assert response.status_code == 422, response.text
    return response.json()["detail"]


def test_sign_in_and_social_addresses_get_guidance_before_any_request(member, monkeypatch, db_session):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    mock(monkeypatch, lambda _: pytest.fail("No request allowed"))
    monkeypatch.setattr(fetch, "resolve_host", lambda _: pytest.fail("Refuse before DNS"))
    # With or without a scheme, and through LinkedIn's own short links.
    for url in ("linkedin.com/in/example", "www.linkedin.com/in/example", "LinkedIn.com/company/brightline",
                "https://lnkd.in/abc", "lnkd.in/abc", "ftp://linkedin.com/in/example"):
        for scope in (None, "section:account.person", "step:account"):
            assert refused(member, url, scope) == fetch.LINKEDIN
        # The company panel has no upload or paste control, and a company page is not a profile.
        for scope in ("section:business.identity", "step:business", "services"):
            company = refused(member, url, scope)
            assert company == website.LINKEDIN_COMPANY
            assert "PDF" not in company and "type your details in the card below" in company
    for url in ("facebook.com/brightline", "https://www.facebook.com/brightline", "instagram.com/brightline",
                "https://x.com/brightline", "twitter.com/brightline", "https://www.tiktok.com/@brightline",
                "youtube.com/@brightline", "m.youtube.com/watch"):
        assert refused(member, url, IDENTITY) == website.SOCIAL
    assert "fill in the details by hand" in website.SOCIAL
    assert db_session.exec(select(SetupFill)).all() == []


def test_typed_addresses_are_completed_or_refused_in_plain_words(member, monkeypatch, db_session):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    seen = []

    def reader(request):
        seen.append(str(request.url.copy_with(host=request.headers["host"])))
        return page(HTML)

    mock(monkeypatch, reader)
    for typed in ("brightline.example", "  Brightline.Example/  ", "brightline.example:443", URL):
        seen.clear()
        response = member.post(ROOT, data={"url": typed, "scope": IDENTITY})
        assert response.status_code == 200, response.text
        assert seen[0] == URL
        fields = {field["path"]: field for field in response.json()["sections"][0]["fields"]}
        assert fields["business.identity.website"]["proposed"] == URL
    seen.clear()
    # A host that only looks like another site's name is read as the site it is.
    assert member.post(ROOT, data={"url": "netflix.com.brightline.example", "scope": IDENTITY}).status_code == 422
    assert refused(member, "https://brightline.example:8443/", IDENTITY) == website.PORT
    assert refused(member, "brightline.example:8443", IDENTITY) == website.PORT
    for typed in ("brightline", "not a website", "http//brightline.example", "ftp://brightline.example/",
                  "mailto:office@brightline.example", "https://brightline.example:port/"):
        assert refused(member, typed, IDENTITY) == "Enter a website address, such as yourcompany.com."
    assert seen == []


@pytest.mark.parametrize(("response", "message"), [
    (httpx.Response(403, headers={"Content-Type": "text/html"}, text="Forbidden"), fetch.TURNED_AWAY),
    (httpx.Response(404, headers={"Content-Type": "text/html"}, text="Missing"), fetch.NOT_FOUND),
    (httpx.Response(500, headers={"Content-Type": "text/html"}, text="Error"), fetch.PROBLEM),
    (httpx.Response(200, headers={"Content-Type": "application/pdf"}, content=b"%PDF-1.7"), fetch.FILE),
])
def test_refusals_say_what_happened_and_never_strand_the_company_panel(member, monkeypatch, db_session, response,
                                                                       message):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    mock(monkeypatch, lambda _: response)
    assert refused(member, URL) == message
    # The Business step's panel reads a website and nothing else, so paste and upload advice also offers the card.
    alone = refused(member, URL, "section:business.identity")
    if "aste" in message or "pload" in message:
        assert alone == f"{message} You can also fill in the details by hand."
    else:
        assert alone == message
    assert db_session.exec(select(SetupFill)).all() == []


def test_every_sentence_that_names_another_control_offers_the_card_to_the_company_panel():
    said = [value for module in (fetch, website) for name, value in vars(module).items()
            if name.isupper() and isinstance(value, str) and " " in value]
    assert fetch.TURNED_AWAY in said and website.SHORT in said
    for sentence in said:
        fitted = website._advice(sentence, ["section:business.identity"])
        # The company card itself takes a logo upload, and an address is pasted into the field the panel does have.
        elsewhere = (("aste" in sentence or "pload" in sentence) and "company card" not in sentence
                     and "page address" not in sentence)
        if elsewhere and sentence != fetch.LINKEDIN:
            assert "by hand" in fitted, sentence
        assert website._advice(sentence, ["master"]) == sentence
    assert website._advice(fetch.LINKEDIN, ["section:business.identity"]) == website.LINKEDIN_COMPANY
    assert website._advice(fetch.TIMED_OUT, ["not a scope"]) == fetch.TIMED_OUT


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
        values, trust = {}, {}
        for field in section["fields"]:
            assert field["evidence"] and field["status"] == "empty"
            values[field["path"].split(".")[-1]] = field["proposed"]
            trust[field["path"].split(".")[-1]] = (field["confidence"], field["default_accept"])
        assert values["prepared_by"] == "Brightline Studio" and values["legal_name"] == "Brightline Studio LLC"
        # The phone is the signer's to give. It is never a line of the company address.
        assert values["address_lines"] == ["One Elm St", "Salem OR 97301", "US"]
        assert values["footer"] == "© 2026 Brightline Studio" and values["website"] == URL
        # What the site states as structured data arrives ticked as high. Its copyright line is plain to see: medium.
        stated = dict.fromkeys(("website", "prepared_by", "legal_name", "address_lines"), ("high", True))
        assert trust == {**stated, "footer": ("medium", True)}
        assert "sensitive" not in result.text and "do-not-fetch" not in result.text
    assert member.get("/api/v1/settings").json() == before


def test_visible_text_and_fallbacks():
    read = brand.read_identity(HTML, URL)
    assert "Welcome" in read.text and "do-not-fetch" not in read.text and "background" not in read.text
    assert read.logo == "/brand.png" and read.email == "office@brightline.example"
    assert read.same_as == ["https://social.example/brightline"]
    assert read.phone == "+1 503 555 0188" and read.logos == [{"url": "/brand.png", "source": "structured"}]
    assert read.sources == {"website": "url", "prepared_by": "structured", "legal_name": "structured",
                            "footer": "copyright", "address_lines": "structured"}
    fallback = brand.read_identity('<meta property="og:site_name" content="Printshop"><a href="tel:123">Call</a>', URL)
    assert fallback.identity["prepared_by"] == "Printshop" and fallback.sources["prepared_by"] == "site_name"
    assert "address_lines" not in fallback.identity and fallback.phone == "123"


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
    assert response.json()["warnings"] == [website.SHORT + " You can also fill in the details by hand."]
    assert website.SHORT == ("This site needs a browser to show its text, so we found very little. "
                             "Paste the text or upload a document instead.")
    name, = (field for field in response.json()["sections"][0]["fields"] if field["path"].endswith("prepared_by"))
    assert (name["proposed"], name["confidence"], name["default_accept"]) == ("Co", "medium", False)
    assert name["evidence"] == "From your page title: Co"


def test_only_queued_website_jobs_use_the_model_quota(enabled, monkeypatch):
    from app.services.setup_fill import jobs

    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    monkeypatch.setattr(jobs, "SETUP_FILL_MODEL_JOBS_PER_DAY", 1)
    mock(monkeypatch, lambda _: httpx.Response(200, headers={"Content-Type": "text/html"}, text="<title>Co</title>Short"))
    assert enabled.post(ROOT, data={"url": URL, "scope": "business.identity"}).status_code == 200
    assert enabled.post(ROOT, data={"url": URL, "scope": "master"}).status_code == 202
    assert enabled.post(ROOT, data={"url": URL, "scope": "master"}).status_code == 429
    assert enabled.post(ROOT, data={"url": URL, "scope": "business.identity"}).status_code == 200


def test_an_address_on_a_linked_page_is_used_when_the_home_page_states_none(member, monkeypatch):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    home = ('<title>Brightline</title><a href="tel:+15035550188">Call (503) 555-0188</a>'
            '<a href="/about">About</a><a href="/contact">Contact</a>')
    about = ('<title>About</title><p>We print for schools.</p><p>77 Mill Rd,</p><p>Salem OR 97301</p>'
             '<script type="application/ld+json">{"@type":"Organization","name":"A school we print for"}</script>')
    contact = ("<title>Contact</title><address>One Elm St<br>Salem, OR 97301<br>Phone: (503) 555-0188<br>"
               "+1 503 555 0188</address>")
    pages = {"/": home, "/about": about, "/contact": contact}
    mock(monkeypatch, lambda request: page(pages[request.url.path]))
    fields = {field["path"]: field for field in
              member.post(ROOT, data={"url": URL, "scope": IDENTITY}).json()["sections"][0]["fields"]}
    address = fields["business.identity.address_lines"]
    # The contact page marks its address up. That beats the guess from the about page's text, which came first.
    assert address["proposed"] == ["One Elm St", "Salem, OR 97301"]
    assert (address["confidence"], address["default_accept"]) == ("medium", True)
    # Nothing else is replaced. The home page's own name stands, though a later page states some name as data.
    assert fields["business.identity.prepared_by"]["proposed"] == "Brightline"
    assert fields["business.identity.prepared_by"]["confidence"] == "medium"
    del pages["/contact"]
    mock(monkeypatch, lambda request: page(pages.get(request.url.path, "<p>Nothing here.</p>")))
    guessed = next(field for field in member.post(ROOT, data={"url": URL, "scope": IDENTITY}).json()["sections"][0]["fields"]
                   if field["path"] == "business.identity.address_lines")
    assert guessed["proposed"] == ["77 Mill Rd", "Salem OR 97301"]
    assert (guessed["confidence"], guessed["default_accept"]) == ("medium", False)
    assert guessed["evidence"] == "From the text on your site:\n77 Mill Rd\nSalem OR 97301"


@pytest.mark.parametrize(("text", "expected"), [
    ("5129673270", True), ("(512) 967-3270", True), ("+1 503 555 0188", True), ("512.967.3270 x12", True),
    ("Tel: (512) 967-3270", True), ("Phone 512-967-3270 ext. 4", True), ("Fax: +1 503 555 0199", True),
    ("78205", False), ("78205-1234", False), ("221", False), ("100-0001", False), ("118 Broadway Ste 221", False),
    ("Salem OR 97301", False), ("PO Box 1234567", False), ("", False), ("5" * 16, False), ("5" * 5000, False),
])
def test_phone_like(text, expected):
    assert brand.phone_like(text) is expected


def test_phone_is_never_an_address_line():
    read = brand.read_identity(KADENCE, URL)
    assert read.identity["address_lines"] == ["410 Harbor Way Ste 12", "Salem OR 97301"]
    assert read.sources["address_lines"] == "text"
    # The link holds 5035550188. The number as the site shows it is kept, and proposed nowhere.
    assert read.phone == "(503) 555-0188"
    assert "5035550188" not in str(read.identity) and "555-0188" not in str(read.identity)
    marked = brand.read_identity(
        '<address>Brightline<br>One Elm St<br>Salem OR 97301-1234<br>97301-1234<br>Call us: 503.555.0188<br>'
        '<a href="tel:1-800-BRIGHT-1">1-800-BRIGHT-1</a></address>', URL)
    assert marked.identity["address_lines"] == ["Brightline", "One Elm St", "Salem OR 97301-1234", "97301-1234"]
    assert marked.sources["address_lines"] == "address_element" and marked.phone == "1-800-BRIGHT-1"
    listed = brand.read_identity(
        '<script type="application/ld+json">{"@type":"Organization","name":"Co","telephone":"503 555 0188",'
        '"address":"One Elm St\\n(503) 555-0188\\nSalem OR 97301"}</script>', URL)
    assert listed.identity["address_lines"] == ["One Elm St", "Salem OR 97301"] and listed.phone == "503 555 0188"
    only = brand.read_identity('<address><a href="tel:5035550188">503-555-0188</a></address>', URL)
    assert "address_lines" not in only.identity


@pytest.mark.parametrize(("body", "expected"), [
    ("<p>77 Mill Rd,</p><p>Salem OR 97301</p>", ["77 Mill Rd", "Salem OR 97301"]),
    ("<p>77 Mill Rd</p><p>Salem, OR 97301-0042</p>", ["77 Mill Rd", "Salem, OR 97301-0042"]),
    # The same office in the page and again in its mobile footer is still one reading.
    ("<p>77 Mill Rd,</p><p>Salem OR 97301</p><p>Hours</p><p>77 Mill Rd</p><p>Salem OR 97301,</p>",
     ["77 Mill Rd", "Salem OR 97301"]),
    # Two offices, a city with no street above it, and text that only resembles an address give nothing.
    ("<p>77 Mill Rd</p><p>Salem OR 97301</p><p>9 Dock St</p><p>Astoria OR 97103</p>", None),
    ("<p>77 Mill Rd</p><p>Salem OR 97301</p><p>Also in</p><p>Astoria OR 97103</p>", None),
    ("<p>77 Mill Rd</p><p>Salem OR 97301</p><p>78 Mill Rd</p><p>Salem OR 97301</p>", None),
    ("<p>Find us in</p><p>Salem OR 97301</p>", None),
    ("<p>(503) 555-0188</p><p>Salem OR 97301</p>", None),
    ("<p>77 Mill Rd</p><p>Salem ZZ 97301</p>", None),
    ("<p>77 Mill Rd, Salem OR 97301</p>", None),
    ("<p>77 Mill Rd</p><p>Salem OR 97301 is where we began</p>", None),
])
def test_address_fallback_needs_one_unambiguous_match(body, expected):
    assert brand.read_identity(body, URL).identity.get("address_lines") == expected


@pytest.mark.parametrize(("line", "expected"), [
    ("© 2026 | Hoyack | All Rights Reserved |", "© 2026 | Hoyack | All Rights Reserved"),
    ("© 2025 | Hoyack | All Rights Reserved | Site Designed by Texas Web Design |",
     "© 2025 | Hoyack | All Rights Reserved"),
    ("|  © 2026   ·  Brightline  ·  Powered by Shopify  · ", "© 2026 · Brightline"),
    ("© 2026 Brightline Studio • Website by Example Agency • Salem", "© 2026 Brightline Studio • Salem"),
    ("© 2026 Brightline Studio", "© 2026 Brightline Studio"),
    ("© 2026 Brightline Studio. All rights reserved. —", "© 2026 Brightline Studio. All rights reserved."),
    ("© 2026 Brightline Studio. Site design by Example Agency", ""),
    ("© | | · •", ""), ("©", ""),
])
def test_footer_is_trimmed(line, expected):
    assert brand._footer(line) == expected


def test_footer_comes_from_the_first_copyright_line_with_words_of_the_site():
    assert brand.read_identity(KADENCE, URL).identity["footer"] == "© 2026 | Brightline Marine | All Rights Reserved"
    credited = "<p>© 2026 Built by Example Agency</p><p>© 2026 | Brightline | <a href='/privacy'>Privacy</a></p>"
    assert brand.read_identity(credited, URL).identity["footer"] == "© 2026 | Brightline"
    assert "footer" not in brand.read_identity("<p>© 2026 Built by Example Agency</p>", URL).identity


@pytest.mark.parametrize(("title", "host", "expected"), [
    ("Secure Software Development for Operations Teams | Hoyack", "hoyack.com", "Hoyack"),
    ("Brightline - Home", "www.brightline.example", "Brightline"),
    ("Home | Smith & Lee LLP", "smithlee-law.example", "Smith & Lee LLP"),
    ("Smith & Lee: Attorneys at law in Salem", "smithandlee.example", "Smith & Lee"),
    ("Print for schools — Brightline Studio · Salem", "brightline-studio.example", "Brightline Studio"),
    ("Shop | Brightline", "shop.brightline.example", "Brightline"),
    ("Brightline", "brightline.example", "Brightline"),
    ("Well-known print-shop", "other.example", "Well-known print-shop"),
    ("", "brightline.example", ""), (" |  -  | : ", "brightline.example", ""),
    ("★ | Brightline", "other.example", "Brightline"),
])
def test_site_name_from_a_page_title(title, host, expected):
    assert brand._site_name(title, host) == expected


def test_company_name_sources():
    titled = brand.read_identity("<title>Secure software for operations teams | Brightline</title>", URL)
    assert titled.identity["prepared_by"] == "Brightline" and titled.sources["prepared_by"] == "title"
    assert titled.evidence["prepared_by"] == "Secure software for operations teams | Brightline"

    def structured(item):
        return brand.read_identity('<title>Smith &amp; Lee | Attorneys at law</title><script type="application/ld+json">'
                                   + item + "</script>", URL)

    # Types beyond Organization, and any other business that names itself and says how to reach it.
    firm = structured('{"@context":"https://schema.org","@type":"LegalService","name":"Smith & Lee LLP",'
                      '"telephone":"+1 503 555 0100"}')
    assert firm.identity["prepared_by"] == "Smith & Lee LLP" and firm.sources["prepared_by"] == "structured"
    assert firm.phone == "+1 503 555 0100" and "address_lines" not in firm.identity
    graph = ('[{"@type":"WebSite","name":"elm.example","sameAs":["https://x.example"]},'
             '{"@type":"Plumber","name":"Elm Dental","sameAs":["https://social.example/elm"]}]')
    for item in ('{"@type":"Dentist","name":"Elm Dental","address":{"streetAddress":"One Elm St"}}',
                 '{"@type":["Thing","https://schema.org/Corporation"],"name":"Elm Dental"}', graph):
        assert structured(item).identity["prepared_by"] == "Elm Dental"
    # A person, a page or a bare name is not the company. The title's guess stands, marked as a guess.
    for item in ('{"@type":"Person","name":"Rowan Pine","sameAs":["https://social.example/rowan"],"telephone":"1"}',
                 '{"@type":"WebSite","name":"smithlee.example","sameAs":["https://social.example/s"]}',
                 '{"@type":"Dentist","name":"Elm Dental"}', '{"@type":"Product","name":"Brace","logo":"/b.png"}',
                 '{"name":"", "telephone":"+1 503 555 0100"}', "[1, null]", "not json"):
        read = structured(item)
        assert read.identity["prepared_by"] == "Smith & Lee" and read.sources["prepared_by"] == "title"


def test_review_marks_each_value_by_where_it_was_read(db_session):
    from types import SimpleNamespace

    from tests.settings_fixtures import CLIENT_ORG

    def review(identity, sources, logo=None):
        fields = website._review(db_session, SimpleNamespace(organization_id=CLIENT_ORG), [IDENTITY], identity,
                                 {key: "seen" for key in identity}, {}, logo or {}, sources)[0].fields
        return {field.path.rsplit(".", 1)[-1]: field for field in fields}

    values = {"prepared_by": "Brightline", "legal_name": "Brightline LLC", "footer": "© Brightline",
              "address_lines": ["One Elm St"], "website": URL}
    for source, trust in website.TRUST.items():
        for field in review(values, dict.fromkeys(values, source)).values():
            assert (field.confidence, field.default_accept) == trust and field.status == "empty"
    # A source this code does not know is treated as a guess.
    assert {(field.confidence, field.default_accept) for field in review(values, {}).values()} == {("medium", False)}
    for source, evidence in website.LOGO_FOUND.items():
        logo = review(values, {}, {"preview": "png", "source": source})["logo"]
        assert (logo.confidence, logo.default_accept, logo.evidence) == (*website.TRUST[source], evidence)
    light = review(values, {}, {"preview": "png", "source": "structured", "light": True})["logo"]
    assert (light.confidence, light.default_accept) == ("medium", False)
    # A value that cannot be used keeps what the review said about it: no confidence badge of ours, and no tick.
    invalid, = review({**values, "colors": {"primary": "#FFFFFF", "accent": "#146045", "highlight": "#B36D21"}},
                      dict.fromkeys((*values, "colors"), "structured")).values()
    assert (invalid.status, invalid.confidence, invalid.default_accept) == ("invalid", "provided", False)
    assert invalid.invalid_reason


def test_saved_values_are_never_ticked_whatever_the_source(member, monkeypatch):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    before = member.get("/api/v1/settings").json()
    identity = {**before["settings"]["identity"], "legal_name": "Old Company LLC", "website": URL}
    assert member.patch("/api/v1/settings/identity", json=identity,
                        headers={"If-Match": str(before["version"])}).is_success
    mock(monkeypatch, lambda _: page(HTML))
    fields = {field["path"].rsplit(".", 1)[-1]: field for field in
              member.post(ROOT, data={"url": URL, "scope": IDENTITY}).json()["sections"][0]["fields"]}
    assert (fields["legal_name"]["status"], fields["legal_name"]["confidence"]) == ("differs", "high")
    assert not fields["legal_name"]["default_accept"] and not fields["website"]["default_accept"]
    assert fields["website"]["status"] == "same" and fields["prepared_by"]["default_accept"]
