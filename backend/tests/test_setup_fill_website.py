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
def test_refusals_say_what_happened_and_leave_the_next_step_to_the_panel(member, monkeypatch, db_session, response,
                                                                        message):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    mock(monkeypatch, lambda _: response)
    assert refused(member, URL) == message
    # The Business step's panel reads a website and nothing else. The web app adds its own sentence under a refusal
    # there, naming the controls that panel has, so the server adds none: two would both begin "You can also".
    assert refused(member, URL, "section:business.identity") == message
    assert db_session.exec(select(SetupFill)).all() == []


def test_only_a_warning_beside_a_finished_read_offers_the_card_to_the_company_panel():
    company = ["section:business.identity"]
    said = [value for module in (fetch, website) for name, value in vars(module).items()
            if name.isupper() and isinstance(value, str) and " " in value]
    assert fetch.TURNED_AWAY in said and website.SHORT in said and fetch.REDIRECTED in said
    for sentence in said:
        fitted = website._advice(sentence, company)
        assert fitted == (website.LINKEDIN_COMPANY if sentence == fetch.LINKEDIN else sentence)
        assert fitted.count("You can also") <= 1 and website._advice(sentence, ["master"]) == sentence
    # Nothing is added beside a finished read, so the one warning that names a paste box and an upload says more.
    for sentence in said:
        warned = website._advice(sentence, company, finished=True)
        assert warned == (f"{sentence} You can also fill in the details by hand." if sentence == website.SHORT else
                          website._advice(sentence, company))
    assert website._advice(website.SHORT, ["master"], finished=True) == website.SHORT
    assert website._advice(fetch.TIMED_OUT, ["not a scope"]) == fetch.TIMED_OUT


def test_where_a_site_sends_its_visitors_is_answered_as_a_redirect(member, monkeypatch, db_session):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    monkeypatch.setattr(fetch, "resolve_host", lambda host: [
        "93.184.216.34"] if host in ("brightline.example", "www.facebook.com", "lnkd.in") else [])
    seen = []
    pages = {}

    def reader(request):
        seen.append(request.headers["host"])
        target = pages.get(request.headers["host"])
        return httpx.Response(302, headers={"Location": target}) if target else page(HTML)

    mock(monkeypatch, reader)
    # The person typed a website address. Telling them to enter one would send them in a circle.
    for target in ("https://brightline.example:8443/", "ftp://brightline.example/", "//user@brightline.example/"):
        pages["brightline.example"] = target
        assert refused(member, "brightline.example", IDENTITY) == fetch.REDIRECTED
    assert fetch.REDIRECTED == "This address sends visitors somewhere we can't read. Enter the final page address."
    pages["brightline.example"] = "http://169.254.169.254/"
    assert refused(member, "brightline.example", IDENTITY) == fetch.PRIVATE
    # A domain that only forwards to a social profile is not read as the company, even when that page answers.
    for target, refusal in (("https://www.facebook.com/brightline", website.SOCIAL),
                            ("https://lnkd.in/brightline", website.LINKEDIN_COMPANY)):
        pages["brightline.example"] = target
        seen.clear()
        assert refused(member, "brightline.example", IDENTITY) == refusal
        assert seen == ["brightline.example", target.split("/")[2]]
    assert db_session.exec(select(SetupFill)).all() == []


def test_a_warning_is_shown_once_however_many_links_could_not_be_read(member, monkeypatch):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    links = "".join(f'<a href="/{name}">{name}</a>' for name in ("about", "contact", "work", "services"))
    seen = []

    def reader(request):
        seen.append(request.url.path)
        if request.url.path == "/":
            return page(HTML + links)
        return httpx.Response(404, headers={"Content-Type": "text/html"}, text="Missing")

    mock(monkeypatch, reader)
    response = member.post(ROOT, data={"url": URL, "scope": IDENTITY})
    assert response.status_code == 200 and {"/about", "/contact", "/work", "/services"} <= set(seen)
    assert response.json()["warnings"] == ["Some links could not be read in time. We used the pages available."]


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
    contact = ("<title>Contact</title><address>1 Elm St<br>Salem, OR 97301<br>Phone: (503) 555-0188<br>"
               "+1 503 555 0188</address>")
    pages = {"/": home, "/about": about, "/contact": contact}
    fields = site(member, monkeypatch, pages)
    # The first linked page to give an address supplies it. Here that is a guess from the about page's text.
    guessed = fields["address_lines"]
    assert guessed["proposed"] == ["77 Mill Rd", "Salem OR 97301"]
    assert (guessed["confidence"], guessed["default_accept"]) == ("medium", False)
    assert guessed["evidence"] == "From the text on your site:\n77 Mill Rd\nSalem OR 97301"
    # Nothing is replaced. The home page's own name stands, though a later page states some name as data.
    assert (fields["prepared_by"]["proposed"], fields["prepared_by"]["confidence"]) == ("Brightline", "medium")
    del pages["/about"]
    address = site(member, monkeypatch, pages)["address_lines"]
    # The contact page marks its address up as a street over a city, which is plain to see.
    assert address["proposed"] == ["1 Elm St", "Salem, OR 97301"]
    assert (address["confidence"], address["default_accept"]) == ("medium", True)


def site(member, monkeypatch, pages):
    """Read a site made of these pages. Returns the proposed company details by name."""
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    mock(monkeypatch, lambda request: page(pages.get(request.url.path, "<p>Nothing here.</p>")))
    response = member.post(ROOT, data={"url": URL, "scope": IDENTITY})
    assert response.status_code == 200, response.text
    return {field["path"].rsplit(".", 1)[-1]: field for field in response.json()["sections"][0]["fields"]}


def test_a_linked_page_never_replaces_what_the_home_page_gives(member, monkeypatch):
    links = '<title>Brightline</title><a href="/about">About</a><a href="/work">Work</a>'
    byline = "<title>About</title><article><address>By <a>Rowan Pine</a></address><p>How we print.</p></article>"
    client = ('<title>Work</title><script type="application/ld+json">{"@type":"Organization",'
              '"name":"Lakeside School District","legalName":"Lakeside SD 7J","address":{"streetAddress":"500 Lake Ave",'
              '"addressLocality":"Bend","addressRegion":"OR","postalCode":"97701"}}</script>')
    # A correct guess on the home page is not swapped for something a linked page marks up or states as data.
    guess = site(member, monkeypatch, {"/": links + "<p>77 Mill Rd</p><p>Salem OR 97301</p>", "/about": byline,
                                       "/work": client})["address_lines"]
    assert (guess["proposed"], guess["confidence"], guess["default_accept"]) == (
        ["77 Mill Rd", "Salem OR 97301"], "medium", False)
    marked = site(member, monkeypatch, {"/": links + "<address>77 Mill Rd<br>Salem, OR 97301</address>",
                                        "/work": client})["address_lines"]
    assert (marked["proposed"], marked["confidence"], marked["default_accept"]) == (
        ["77 Mill Rd", "Salem, OR 97301"], "medium", True)


def test_structured_data_on_a_linked_page_is_the_companys_only_when_it_names_the_company(member, monkeypatch):
    links = '<title>Brightline</title><a href="/contact">Contact</a><a href="/work">Work</a>'
    block = ('<script type="application/ld+json">{{"@type":"Organization","name":"{}","legalName":"{}",'
             '"address":{{"streetAddress":"500 Lake Ave","addressLocality":"Bend","addressRegion":"OR",'
             '"postalCode":"97701"}}}}</script>')
    # A case study describes the client. Its details fill what the home page leaves out, but only as a guess.
    fields = site(member, monkeypatch, {"/": links, "/work": block.format("Lakeside School District", "Lakeside SD 7J")})
    for key, proposed in (("address_lines", ["500 Lake Ave", "Bend OR 97701"]), ("legal_name", "Lakeside SD 7J")):
        assert (fields[key]["proposed"], fields[key]["confidence"], fields[key]["default_accept"]) == (
            proposed, "medium", False)
    assert fields["address_lines"]["evidence"] == "From another page of your site:\n500 Lake Ave\nBend OR 97701"
    assert fields["prepared_by"]["proposed"] == "Brightline"
    # The contact page of the same company states its own details.
    own = block.format("Brightline Studio", "Brightline Studio LLC")
    fields = site(member, monkeypatch, {"/": links, "/contact": own})
    for key, proposed in (("address_lines", ["500 Lake Ave", "Bend OR 97701"]), ("legal_name", "Brightline Studio LLC")):
        assert (fields[key]["proposed"], fields[key]["confidence"], fields[key]["default_accept"]) == (
            proposed, "high", True)
    assert brand.same_company("Smith & Lee", "Smith & Lee LLP") and brand.same_company("HOYACK agency", "Hoyack")
    for one, other in (("Brightline", "Lakeside School District"), ("Brightline", ""), ("", ""), ("Co", "Costco")):
        assert not brand.same_company(one, other)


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
        '<address>Brightline<br>410 Harbor Way<br>Salem OR 97301-1234<br>97301-1234<br>Call us: 503.555.0188<br>'
        '<a href="tel:1-800-BRIGHT-1">1-800-BRIGHT-1</a></address>', URL)
    assert marked.identity["address_lines"] == ["410 Harbor Way", "Salem OR 97301-1234"]
    assert marked.sources["address_lines"] == "address_element" and marked.phone == "1-800-BRIGHT-1"
    listed = brand.read_identity(
        '<script type="application/ld+json">{"@type":"Organization","name":"Co","telephone":"503 555 0188",'
        '"address":"One Elm St\\n(503) 555-0188\\nSalem OR 97301"}</script>', URL)
    assert listed.identity["address_lines"] == ["One Elm St", "Salem OR 97301"] and listed.phone == "503 555 0188"
    only = brand.read_identity('<address><a href="tel:5035550188">503-555-0188</a></address>', URL)
    assert "address_lines" not in only.identity


@pytest.mark.parametrize(("line", "expected"), [
    ("P: (503) 555-0188", True), ("F: (503) 555-0199", True), ("Office: 503-555-0188", True),
    ("Toll Free: 1-800-555-0188", True), ("Ph: 503 555 0188", True), ("Phone Number: 503.555.0188", True),
    ("Call us at 503 555 0188", True), ("📞 (503) 555-0188", True), ("(503) 555-0188 | (503) 555-0199", True),
    ("512-967-3270 (office)", True), ("512 967 3270 (office)", True), ("+44 20 7946 0958 (London)", True),
    ("5035550188", True), ("410 Harbor Way Ste 12", False), ("Salem OR 97301-1234", False), ("97301-1234", False),
    ("Suite 1200 10500 Main St", False), ("Unit 12 10500 12th Ave", False), ("PO Box 1234567", False),
    ("Floor 22, 1000 2nd Ave", False), ("12-14 High Street", False), ("London SW1A 1AA", False),
    ("One Elm St, Suite 1200-1250", False), ("2200-2400 Ross Ave", False), ("Mon to Fri 8:00-17:00", False),
])
def test_a_phone_number_is_found_anywhere_in_a_line(line, expected):
    assert brand._phone_in(line) is expected


def test_an_address_element_is_proposed_only_when_it_reads_as_one_address(member, monkeypatch):
    def block(html):
        read = brand.read_identity(html, URL)
        return read.identity.get("address_lines"), read.sources.get("address_lines")

    contact = ("<strong>Phone:</strong> <a href='tel:5035550188'>(503) 555-0188</a><br><strong>Email:</strong> "
               "<a href='mailto:office@brightline.example'>office@brightline.example</a>")
    # A street line over a city line is the site's own statement of its address. The name above it, a label left
    # dangling, an email, a phone number and whatever follows the city are not lines of it.
    assert block(f"<address>Brightline Studio<br>Visit us:<br>410 Harbor Way,<br>Ste 12<br>{contact}<br>"
                 "Salem, OR 97301<br>Mon to Fri 8 to 5<br>brightline.example</address>") == (
        ["410 Harbor Way", "Ste 12", "Salem, OR 97301"], "address_element")
    for phone in ("P: (503) 555-0188", "Office: 503-555-0188", "Toll Free: 1-800-555-0188", "Call us at 503 555 0188",
                  "📞 (503) 555-0188", "(503) 555-0188 | (503) 555-0199", "512-967-3270 (office)"):
        assert block(f"<address>410 Harbor Way<br>{phone}<br>Salem, OR 97301<br>{phone}</address>") == (
            ["410 Harbor Way", "Salem, OR 97301"], "address_element"), phone
    # Each part of a line may sit in an element of its own, as it does where a site marks its address up as data.
    spans = ('<address itemscope><span itemprop="streetAddress">410 Harbor Way</span>{}<span>Salem</span>, <span>OR'
             '</span> <span>97301</span><div>Call <a href="tel:1-800-BRIGHT-1">1-800-BRIGHT-1</a> or <b>write</b></div>'
             "</address>")
    assert block(spans.format("<br>")) == (["410 Harbor Way", "Salem, OR 97301"], "address_element")
    assert block(spans.format(" ")) == (["410 Harbor Way Salem, OR 97301"], "text")
    # Anything else in the element is a guess: no street number, a post box, another country's format.
    assert block(f"<address>One Elm St<br>Salem, OR 97301<br>{contact}</address>") == (
        ["One Elm St", "Salem, OR 97301"], "text")
    assert block("<address>PO Box 12<br>Salem OR 97301</address>") == (["PO Box 12", "Salem OR 97301"], "text")
    assert block("<address>12 High Street<br>London SW1A 1AA<br>T: 020 7946 0958</address>")[1] == "text"
    assert block("<address>410 Harbor Way<br>Salem ZZ 97301</address>")[1] == "text"
    # An author's name, with a date or without, a name with no number in it, and contact details alone are not an
    # address.
    for other in ("<article><address>By <a>Rowan Pine</a></address></article>", "<address>Brightline, Salem</address>",
                  "<address>Written by <a>Rowan Pine</a> on <time>21 December 2026</time></address>",
                  "<address>Call <a href='tel:1-800-BRIGHT-1'>1-800-BRIGHT-1</a> from 8 to 5</address>",
                  f"<address>{contact}</address>"):
        assert block(other) == (None, None), other
    office = "<address>410 Harbor Way<br>Salem, OR 97301</address>"
    # Two offices are never merged, and neither is chosen. The same office twice, or beside a byline, is one office.
    assert block(office + "<address>9 Dock St<br>Astoria, OR 97103</address>") == (None, None)
    assert block(office + "<p>Hours</p><address>410 Harbor Way,<br>Salem, OR 97301</address>"
                 "<address>By Rowan Pine</address>") == (["410 Harbor Way", "Salem, OR 97301"], "address_element")
    assert block(office * 9 + "<address>9 Dock St<br>Astoria, OR 97103</address>") == (None, None)
    assert block(office * 9)[1] == "address_element"
    # A street and city in loose text are a cleaner guess than a block that does not read as an address.
    assert block("<address>Dock 4<br>Harbor Building</address><p>77 Mill Rd</p><p>Salem OR 97301</p>") == (
        ["77 Mill Rd", "Salem OR 97301"], "text")
    # Only the plain statement arrives ticked.
    for html, ticked in ((office, True), ("<address>One Elm St<br>Salem, OR 97301</address>", False)):
        address = site(member, monkeypatch, {"/": "<title>Brightline</title>" + html})["address_lines"]
        assert (address["confidence"], address["default_accept"]) == ("medium", ticked)
    assert site(member, monkeypatch, {"/": "<title>Brightline</title><address>One Elm St<br>Salem, OR 97301</address>"})[
        "address_lines"]["evidence"] == "From the text on your site:\nOne Elm St\nSalem, OR 97301"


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
    ("<p>512 967 3270 (office)</p><p>Salem OR 97301</p>", None),
    ("<p>77 Mill Rd · office@brightline.example</p><p>Salem OR 97301</p>", None),
    ("<p>2026 © Brightline</p><p>Salem OR 97301</p>", None), ("<p>24/7 Phone:</p><p>Salem OR 97301</p>", None),
    ("<p>100 1st Ave N</p><p>Salem OR 97301</p>", ["100 1st Ave N", "Salem OR 97301"]),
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
    # A credit is cut from where it starts. What the owner says before it, in the same sentence or not, stays.
    ("© 2026 Brightline Studio. Site design by Example Agency", "© 2026 Brightline Studio."),
    ("© 2026 Acme Corp. All rights reserved. Website by XYZ Agency.", "© 2026 Acme Corp. All rights reserved."),
    ("Copyright © 2019–2026 Brightline – Web design & development by Example Agency", "Copyright © 2019–2026 Brightline"),
    ("© 2026 | Brightline | Designed and built by Example Agency | Privacy", "© 2026 | Brightline | Privacy"),
    ("© 2026 Brightline. Proudly powered by WordPress", "© 2026 Brightline."),
    ("© 2026 Brightline - Theme by Example Themes", "© 2026 Brightline"),
    # A company's own name can hold the words of a credit.
    ("© 2026 | Austin Website Design Co | All Rights Reserved", "© 2026 | Austin Website Design Co | All Rights Reserved"),
    ("© 2026 Built By Design LLC. All rights reserved.", "© 2026 Built By Design LLC. All rights reserved."),
    ("© 2026 | Made by Hand Co | All Rights Reserved", "© 2026 | Made by Hand Co | All Rights Reserved"),
    ("© 2026 | Brightline | Made by Hand Co | All Rights Reserved", "© 2026 | Brightline | All Rights Reserved"),
    # A line that names nobody is not a footer.
    ("© 2026 Built by Example Agency", ""), ("© 2026", ""), ("Copyright (c) 2019-2026. All rights reserved.", ""),
    ("© 2026 | All Rights Reserved", ""), ("© | | · •", ""), ("©", ""),
])
def test_footer_is_trimmed(line, expected):
    assert brand._footer(line) == expected


def test_footer_comes_from_the_first_copyright_line_with_words_of_the_site():
    assert brand.read_identity(KADENCE, URL).identity["footer"] == "© 2026 | Brightline Marine | All Rights Reserved"
    credited = "<p>© 2026 Built by Example Agency</p><p>© 2026 | Brightline | <a href='/privacy'>Privacy</a></p>"
    assert brand.read_identity(credited, URL).identity["footer"] == "© 2026 | Brightline"
    assert "footer" not in brand.read_identity("<p>© 2026 Built by Example Agency</p>", URL).identity
    # When the footer element holds a copyright line, no line from elsewhere on the page stands in for it.
    quoted = "<p>“We ♥ Brightline” © 2019 Jane Doe Photography</p>"

    def footer(inside):
        return brand.read_identity(f"{quoted}<footer>{inside}</footer>", URL).identity.get("footer")

    assert footer("<p>© 2026 Built by Example Agency</p><p>© 2026 Brightline</p>") == "© 2026 Brightline"
    assert brand.read_identity("<p>© Jane Doe</p>" * 40 + "<footer>© 2026 Brightline</footer>", URL).identity[
        "footer"] == "© 2026 Brightline"
    # A year or an owner in an element of its own is still part of the line, which is read on until it names its
    # owner and no further: not into the credit, the phone number or the next paragraph.
    assert footer("<p>&copy; <span>2026</span> Brightline</p><p>Privacy</p>") == "© 2026 Brightline"
    assert footer('<div>Copyright © 2026 <span class="site-title">Brightline</span> | Powered by <a href="https://'
                  'theme.example">Example Theme</a></div>') == "Copyright © 2026 Brightline"
    assert footer("&copy; <script>document.write(new Date().getFullYear())</script> Brightline. All rights reserved."
                  ) == "© Brightline. All rights reserved."
    assert footer("<div>© 2026 Brightline <strong>Call us:</strong> (503) 555-0188</div>") == "© 2026 Brightline"
    # A link straight after the year is as often "Privacy" as it is the owner, so it is not read as the owner. Nor is
    # the next block.
    for unnamed in ("&copy; 2026 <a>Brightline</a>. All rights reserved.", '© 2026 | <a href="/privacy">Privacy</a>',
                    "<p>© 2026</p><p>Brightline</p>", "<p>© 2026<br>Brightline</p>"):
        assert footer(unnamed) is None, unnamed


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

    # Types beyond Organization, and any other business that names itself and gives an address or a phone number.
    firm = structured('{"@context":"https://schema.org","@type":"LegalService","name":"Smith & Lee LLP",'
                      '"telephone":"+1 503 555 0100"}')
    assert firm.identity["prepared_by"] == "Smith & Lee LLP" and firm.sources["prepared_by"] == "structured"
    assert firm.phone == "+1 503 555 0100" and "address_lines" not in firm.identity
    graph = ('[{"@type":"WebSite","name":"elm.example","sameAs":["https://x.example"]},'
             '{"@type":"Plumber","name":"Elm Dental","telephone":"+1 503 555 0100"}]')
    for item in ('{"@type":"Dentist","name":"Elm Dental","address":{"streetAddress":"One Elm St"}}',
                 '{"@type":["Thing","https://schema.org/Corporation"],"name":"Elm Dental"}',
                 '{"@type":"SteakHouse","name":"Elm Dental","telephone":"+1 503 555 0100"}',
                 '{"@type":"Thing","name":"Elm Dental","legalName":"Elm Dental PC"}', graph):
        assert structured(item).identity["prepared_by"] == "Elm Dental"
    # A person, a page or a bare name is not the company. Neither is a home for sale, an event, a book, a post, a
    # brand the company stocks, a service it offers, a sight or a help desk, whatever each one lists. The title's
    # guess stands, marked as a guess, and none of their details is proposed.
    place = '"address":{"streetAddress":"412 Oak St","addressLocality":"Salem","addressRegion":"OR","postalCode":"97301"}'
    for item in ('{"@type":"Person","name":"Rowan Pine","sameAs":["https://social.example/rowan"],"telephone":"1"}',
                 '{"@type":"WebSite","name":"smithlee.example","sameAs":["https://social.example/s"]}',
                 '{"@type":"Dentist","name":"Elm Dental"}', '{"@type":"Product","name":"Brace","logo":"/b.png"}',
                 '{"@type":"Dentist","name":"Elm Dental","sameAs":["https://social.example/elm"],"logo":"/elm.png"}',
                 '{"@type":"SingleFamilyResidence","name":"412 Oak St, 3 bed 2 bath",%s}' % place,
                 '{"@type":"House","name":"412 Oak St","legalName":"Lot 7",%s}' % place,
                 '{"@type":"GatedResidenceCommunity","name":"Oak Park",%s}' % place,
                 '{"@type":"TouristAttraction","name":"Silver Falls",%s}' % place,
                 '{"@type":"MusicEvent","name":"Summer Jam 2026","sameAs":["https://x.example"],"telephone":"1"}',
                 '{"@type":"Book","name":"Print for schools","sameAs":["https://x.example"]}',
                 '{"@type":"BlogPosting","name":"Ten poster ideas","sameAs":["https://x.example"]}',
                 '{"@type":"Brand","name":"Kohler","logo":"/kohler.png"}',
                 '{"@type":"Service","name":"Roof repair","logo":"/roof.png","telephone":"+1 503 555 0100"}',
                 '{"@type":"ContactPoint","name":"Customer service","telephone":"+1 503 555 0100"}',
                 '{"name":"Elm Dental","telephone":"+1 503 555 0100"}',
                 '{"name":"", "telephone":"+1 503 555 0100"}', "[1, null]", "not json"):
        read = structured(item)
        assert read.identity["prepared_by"] == "Smith & Lee" and read.sources["prepared_by"] == "title", item
        assert "address_lines" not in read.identity and read.logos == [], item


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
