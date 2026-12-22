# ruff: noqa: F401,F811
import base64
import io
from uuid import UUID

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont

from app.core.config import get_settings
from app.models import SetupFill
from app.schemas.org_settings import MIN_CONTRAST_WITH_WHITE, contrast_with_white
from app.services.setup_fill import brand, website
from tests.settings_fixtures import http, signed_in
from tests.test_setup_fill_autofill import ROOT, member
from tests.test_setup_fill_fetch import URL, mock, offline
from tests.test_setup_fill_website import HTML, KADENCE

SETTINGS = "/api/v1/settings"
LOGO = "business.identity.logo"
COLORS = "business.identity.colors"


def image():
    output = io.BytesIO()
    Image.new("RGB", (1800, 900), "#003399").save(output, format="JPEG")
    return output.getvalue()


def drawing(size, paper, *bars):
    """A PNG of colored bars, each placed by fractions of the picture, on a clear or solid background."""
    picture = Image.new("RGBA", size, paper)
    width, height = size
    for (left, top, right, bottom), ink in bars:
        ImageDraw.Draw(picture).rectangle((left * width, top * height, right * width, bottom * height), fill=ink)
    output = io.BytesIO()
    picture.save(output, format="PNG")
    return output.getvalue()


CLEAR = (0, 0, 0, 0)
LEFT, RIGHT = (.05, .2, .45, .8), (.55, .2, .95, .8)
# A wordmark made for a dark header, the same wordmark for a white page, and a small square site icon.
LIGHT = drawing((1052, 200), CLEAR, (LEFT, "#7A3CFF"), (RIGHT, "#FFFFFF"))
DARK = drawing((2400, 460), CLEAR, (LEFT, "#7A3CFF"), (RIGHT, "#101828"))
ICON = drawing((180, 180), CLEAR, ((.1, .1, .9, .9), "#7A3CFF"))
WORDS = "<p>" + "Brightline prints teaching materials for independent schools. " * 5 + "</p>"


def serve(monkeypatch, html, files=None, before=None):
    """Answer the home page and the given paths. Everything else is missing. Returns the paths asked for."""
    seen = []

    def reader(request):
        path = request.url.path
        seen.append(path)
        if before:
            before(path)
        body = html if path == "/" else (files or {}).get(path)
        if body is None:
            return httpx.Response(404, headers={"Content-Type": "text/html"}, text="Not found")
        kind = "image/png" if isinstance(body, bytes) else "text/css" if path.endswith(".css") else "text/html"
        return httpx.Response(200, headers={"Content-Type": kind}, content=body)

    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    mock(monkeypatch, reader)
    return seen


def read(member, db_session=None):
    response = member.post(ROOT, data={"url": URL, "scope": "business.identity"})
    assert response.status_code == 200, response.text
    result = response.json()
    fields = {field["path"]: field for field in result["sections"][0]["fields"]}
    stored = db_session.get(SetupFill, UUID(result["id"])).attachment if db_session else None
    return fields, result["warnings"], stored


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
    # The header image comes first and the small square icon last. A sharing image is usually a photograph.
    found = brand.read_identity(html, URL)
    assert found.logos == [{"url": "/fallback.png", "source": "header"}, {"url": "/icon.svg", "source": "icon"}]
    assert found.logo == "/fallback.png"
    assert brand.read_identity(html.split("<header")[0] + html.split("</header>")[1], URL).logo == "/icon.svg"
    assert brand.read_identity(html.split("<meta")[0], URL).logo == "/fallback.png"
    mock(monkeypatch, lambda _: httpx.Response(200, headers={"Content-Type": "text/html"}, text=html))
    result = member.post(ROOT, data={"url": URL, "scope": "business.identity"}).json()
    assert "Your logo is an SVG file. Upload it as a PNG in the company card." in result["warnings"]
    assert all(f["path"] != LOGO for f in result["sections"][0]["fields"])


def test_logo_candidates_in_order():
    def logos(html, base=URL):
        return [(item["source"], item["url"]) for item in brand.read_identity(html, base).logos]

    blank = "data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw=="
    # A lazy-loaded image keeps its address outside src, where a placeholder sits: an empty data: image or a blank
    # file. A srcset gives its largest picture. Four versions of the site's logo are listed at most.
    lazy = (f'<header><img class="custom-logo" src="{blank}" data-src="/a.png">'
            '<img class="custom-logo sticky" src="/blank.gif" data-lazy-src="/b.png">'
            '<img class="custom-logo" data-original="/c.png">'
            f'<img class="custom-logo" src="{blank}" srcset="{blank} 1w, /d-300.png 300w, /d-1200.png 1200w,'
            '/d-600.png 600w"><img class="custom-logo" src="/fifth.png"></header>'
            '<img class="logo" src="/outside-the-header.png">')
    assert logos(lazy) == [("header", "/a.png"), ("header", "/b.png"), ("header", "/c.png"), ("header", "/d-1200.png")]
    assert logos(f'<header><img class="logo" src="{blank}" data-srcset="/x1.png 1x, /x2.png 2x"></header>') == [
        ("header", "/x2.png")]
    assert logos('<header><img alt="Logo" src="/blank.gif" data-srcset="/small.png 300w, /large.png 900w"></header>') == [
        ("header", "/large.png")]
    assert logos('<header><img alt="Logo" src="/logo.png" srcset="/logo-2x.png 2x"></header>') == [("header", "/logo.png")]
    assert logos(f'<header><img class="logo" src="{blank}"><img src="/photo.png" alt="Our team"></header>') == []
    # The same picture is listed once, and only a named logo or a wide wordmark is taken from the sharing image.
    assert logos(KADENCE) == [("header", "/media/wordmark-light.png"),
                              ("header", "https://brightline.example/media/wordmark-dark.png"),
                              ("icon", "/media/icon-180.png")]
    head = '<link rel="apple-touch-icon" href="/icon.png"><meta property="og:image" content="{}">{}'
    sized = '<meta property="og:image:width" content="{}"><meta property="og:image:height" content="{}">'
    assert logos(head.format("/share.jpg", "")) == [("icon", "/icon.png")]
    assert logos(head.format("/media/Brightline-LOGO.png?v=2", "")) == [
        ("social", "/media/Brightline-LOGO.png?v=2"), ("icon", "/icon.png")]
    assert logos(head.format("/share.jpg", sized.format(1200, 630))) == [("icon", "/icon.png")]
    assert logos(head.format("/share.jpg", sized.format(1000, 400))) == [("social", "/share.jpg"), ("icon", "/icon.png")]
    assert logos(head.format("/share.jpg", sized.format("wide", 0))) == [("icon", "/icon.png")]
    stated = ('<script type="application/ld+json">{"@type":"Organization","name":"Co","logo":"/stated.png"}</script>'
              '<header><img class="logo" src="/stated.png"><img class="logo" src="https://[bad/logo.png"></header>')
    assert logos(stated + head.format("/share.jpg", "")) == [
        ("structured", "/stated.png"), ("header", "https://[bad/logo.png"), ("icon", "/icon.png")]


def test_a_later_header_image_is_listed_only_as_another_version_of_the_first():
    def listed(*images):
        return [item["url"] for item in brand.read_identity("<header>" + "".join(images) + "</header>", URL).logos]

    own = '<img class="site-logo" src="/logo.png" alt="Brightline">'
    # The dark version for a sticky header is styled as the same logo, or described in the same words.
    assert listed(own, '<img class="sticky site-logo" src="/dark.png" alt="">') == ["/logo.png", "/dark.png"]
    assert listed(own, '<img src="/logo-dark.png" alt="BRIGHTLINE">') == ["/logo.png", "/logo-dark.png"]
    assert listed('<img class="logo-light" src="/white.png" alt="">', '<img class="logo_dark" src="/dark.png" alt="">',
                  '<img class="footer-logo" src="/other.png" alt="">') == ["/white.png", "/dark.png"]
    # Other companies' logos in the same header are not this company's, whatever they are called.
    for other in ('<img src="/img/client-logos.png" alt="Client logos">', '<img id="logo-strip" src="/strip.png">',
                  '<img class="client-logo" src="/acme.png" alt="Acme">', '<img class="partner" src="/acme-logo.png">'):
        assert listed(own, other, other.replace(".png", "-2.png")) == ["/logo.png"], other
    assert listed('<img src="/logo.png" alt="">', '<img src="/client-logos.png" alt="">') == ["/logo.png"]


def test_srcset_is_split_by_hand_and_a_header_full_of_images_is_bounded(monkeypatch):
    from time import perf_counter

    assert brand._largest("/a.png 1x, /b.png 2.5x,/c.png 2x") == "/b.png"
    # A comma inside an address is not the end of an entry, and a data: picture is never the answer.
    assert brand._largest("/w_300,h_60/a.png 300w, data:image/png;base64,AAAA 900w, /plain.png") == "/w_300,h_60/a.png"
    for nothing in (None, "", "," * 9000, "/a.png", "/a.png nanw, /b.png infx, /c.png -2x, /d.png 1e3w"):
        assert brand._largest(nothing) == ""
    assert brand._largest("/a.png 1x, " + "x" * 2000 + ", /z.png 9x") == "/a.png"
    # A page of two megabytes that is all header images with long lists costs no more than twenty short reads.
    hostile = '<img class="logo" srcset="' + "," * 8000 + '">'
    asked = []
    original = brand._image
    monkeypatch.setattr(brand, "_image", lambda fields: asked.append(fields) or original(fields))
    started = perf_counter()
    read = brand.read_identity("<header>" + hostile * 250 + '<img class="logo" src="/late.png"></header>', URL)
    assert len(asked) == 20 and read.logos == [] and perf_counter() - started < 5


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
    originals, adjusted, how = brand.palette([], data["palette"])
    assert originals["primary"] == adjusted["primary"] and set(how.values()) == {"logo"}
    assert (data["width"], data["height"], data["near_white"]) == (1600, 800, 0.0)
    assert len(data["palette"]) == len(set(data["palette"]))
    assert brand.css_colors("body{color:#aaa; background:#000000}a{--brand-primary:#abc}")["named"] == [
        ["primary", "#AABBCC"]]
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
                             {"legal_name": "Sample"}, {}, {}, {"preview": "png"}, {})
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


def test_stated_values_stay_ticked_and_guessed_colors_wait_for_a_choice(site):
    fields = {field["path"]: field for field in site["sections"][0]["fields"]}
    logo, colors = fields[LOGO], fields[COLORS]
    # The site names this logo in its structured data.
    assert (logo["confidence"], logo["default_accept"]) == ("high", True)
    assert logo["evidence"] == "The logo your site lists for search engines"
    # It states two of its colors. The third is only its most used one, and the three are accepted together.
    assert (colors["confidence"], colors["default_accept"], colors["status"]) == ("medium", False, "empty")
    assert colors["evidence"] == ("Your site's browser theme color: #3BA3FF. Brand colors named in your site's styles: "
                                  "#F0209F. Most used colors in your site's styles: #00DDAA")


def test_colors_the_site_names_for_every_role_arrive_ticked(member, monkeypatch):
    named = ('<meta name="theme-color" content="#0055AA"><style>:root{--ink:#7a1f5c;--color-accent:var(--ink);'
             '--highlight-color:#e4572e} a{color:#00aa55}b{color:#00aa55}</style>')
    serve(monkeypatch, "<title>Brightline</title>" + named + WORDS)
    fields, warnings, _ = read(member)
    colors = fields[COLORS]
    assert colors["original"] == {"primary": "#0055AA", "accent": "#7A1F5C", "highlight": "#E4572E"}
    assert (colors["confidence"], colors["default_accept"]) == ("high", True) and warnings == []
    assert colors["evidence"] == ("Your site's browser theme color: #0055AA. "
                                  "Brand colors named in your site's styles: #7A1F5C, #E4572E")
    # With no style to read, the logo's own colors are a guess like any other.
    serve(monkeypatch, "<title>Brightline</title>" + header("/logo.png") + WORDS,
          {"/logo.png": drawing((800, 200), CLEAR, (LEFT, "#7A3CFF"))})
    colors = read(member)[0][COLORS]
    assert colors["original"]["primary"] == "#7A3CFF"
    assert (colors["confidence"], colors["default_accept"]) == ("medium", False)
    assert colors["evidence"].startswith("Main colors in your logo: #7A3CFF")


def test_one_color_meant_for_browsers_is_not_a_stated_set_of_brand_colors(member, monkeypatch):
    # Styles on another host and an SVG logo leave nothing but the tags a page gives to browsers.
    rest = ('<link rel="stylesheet" href="https://cdn.example/site.css"><title>Brightline</title>'
            '<header><img class="logo" src="/logo.svg"></header>' + WORDS)
    tile = '<meta name="msapplication-TileColor" content="#da532c">'
    for tags, color, found in ((tile + '<meta name="theme-color" content="#ffffff">', "#DA532C",
                                "A color your site gives to browsers"),
                               (tile + '<meta name="theme-color" content="#0055AA">', "#0055AA",
                                "Your site's browser theme color")):
        serve(monkeypatch, tags + rest)
        colors = read(member)[0][COLORS]
        assert colors["original"] == {"primary": color} and colors["evidence"] == f"{found}: {color}"
        assert (colors["confidence"], colors["default_accept"]) == ("medium", False)
    # The tile color is the icon tool's default more often than a brand color, so any other color comes before it.
    serve(monkeypatch, tile + "<style>a{color:#00aa55}</style>" + rest)
    assert read(member)[0][COLORS]["original"] == {"primary": "#00AA55"}
    # Two named roles are not three. The set is ticked only when the site states every color in it.
    serve(monkeypatch, "<style>:root{--brand-primary:#0055aa;--color-accent:#7a1f5c}</style>" + rest)
    colors = read(member)[0][COLORS]
    assert colors["original"] == {"primary": "#0055AA", "accent": "#7A1F5C"}
    assert (colors["confidence"], colors["default_accept"]) == ("medium", False)


def test_a_library_stylesheet_does_not_name_the_brand_colors(member, monkeypatch):
    # Bootstrap 4 calls its own blue --primary on every site that links it.
    roles = ":root{--primary:#0d6efd;--accent:#6610f2;--highlight:#ffc107}" + "a{color:#b3261e}" * 3
    for path in ("/assets/vendor/bootstrap/css/bootstrap.min.css", "/wp-content/plugins/kit/kit.css",
                 "/wp-includes/css/dist/block-library/style.min.css"):
        serve(monkeypatch, f'<title>Brightline</title><link rel="stylesheet" href="{path}">' + WORDS, {path: roles})
        colors = read(member)[0][COLORS]
        # The file's colors still count among the most used ones. They are a guess, led by the site's own red.
        assert colors["original"]["primary"] == "#B3261E", path
        assert (colors["confidence"], colors["default_accept"]) == ("medium", False), path
        assert colors["evidence"].startswith("Most used colors in your site's styles: #B3261E"), path
    # The same names in the site's own stylesheet, or in the page, are the site's. A library is known by the path
    # of its file, not by the name of the site that serves it.
    assert not website._library("https://jquery-bootstrap.example/assets/site.css")
    assert website._library("//brightline.example/js/jquery-ui/theme.css") and website._library("/vendor/x.css")
    for html, files in (('<link rel="stylesheet" href="/assets/site.css">', {"/assets/site.css": roles}),
                        (f"<style>{roles}</style>", {})):
        serve(monkeypatch, "<title>Brightline</title>" + html + WORDS, files)
        colors = read(member)[0][COLORS]
        assert colors["original"] == {"primary": "#0D6EFD", "accent": "#6610F2", "highlight": "#FFC107"}
        assert (colors["confidence"], colors["default_accept"]) == ("high", True)


def test_a_bundled_library_names_no_role_wherever_it_sits():
    # One file built from Bootstrap, Material, WooCommerce and the site's own rules. Its path says nothing.
    bundle = (":root{--bs-primary:#0d6efd;--bs-primary-text-emphasis:#052c65;--bs-highlight-bg:#fff3cd;"
              "--mdc-theme-primary:#6200ee;--wc-primary:#7f54b3;--wc-highlight:#77a464;--el-color-primary:#409eff;"
              "--ion-color-primary:#3880ff;--md-sys-color-primary:#6750a4}"
              # A shade scale and the color of text on a role are not the role.
              ":root{--color-primary-50:#eff6ff;--primary-900:#1e3a8a;--brand-primary-600:#2563eb;--accent2:#00ff99;"
              "--on-primary:#ffeedd;--color-on-brand:#ffddee;--primary-hover:#004488;--highlight-alt:#aa5500;"
              "--accent-text:#221100}" + ".btn{background:#b3261e}" * 4)
    colors = brand.css_colors(bundle)
    assert colors["named"] == []
    originals, _, how = brand.palette([colors], [])
    assert originals["primary"] == "#B3261E" and set(how.values()) == {"frequency"}
    own = brand.css_colors(":root{--button-primary:#0055aa;--color-accent:#7a1f5c;--highlight-color:#e4572e;"
                           "--brand-primary-color:#112233}")
    assert own["named"] == [["primary", "#0055AA"], ["accent", "#7A1F5C"], ["highlight", "#E4572E"],
                            ["primary", "#112233"]]


def test_theme_built_site_proposes_its_real_logo_colors_and_address(member, monkeypatch, db_session):
    theme = "/wp-content/themes/harbor/global.min.css"
    seen = serve(monkeypatch, KADENCE, {
        "/media/wordmark-light.png": LIGHT, "/media/wordmark-dark.png": DARK, "/media/icon-180.png": ICON,
        # The theme's own stylesheet uses the palette that only the page defines.
        theme: ".entry a{color:var(--global-palette2, #2B6CB0)}.entry li{color:var(--global-palette2, #2B6CB0)}",
        "/wp-content/plugins/blocks/splide.min.css": ".splide__arrow{background:#ccc;fill:#000}",
        "/wp-content/plugins/blocks/rows.css": ".row{color:#3182CE}" * 40,
        "/services/": "<p>Rope, rigging and safety gear.</p>", "/about/": "<p>On the dock since 1987.</p>"})
    fields, warnings, stored = read(member, db_session)
    assert warnings == []
    # The light wordmark is passed over for the dark one and the icon is never needed. Two stylesheets are read, as
    # before, and the theme's now comes ahead of the plugins' that the page links first.
    assert seen == ["/", "/media/wordmark-light.png", "/media/wordmark-dark.png", theme,
                    "/wp-content/plugins/blocks/splide.min.css", "/services/", "/about/"]
    trust = {path.rsplit(".", 1)[-1]: (field["proposed"], field["confidence"], field["default_accept"])
             for path, field in fields.items()}
    colors = trust.pop("colors")
    assert trust == {
        "website": (URL, "high", True),
        "prepared_by": ("Brightline Marine", "high", True),
        "footer": ("© 2026 | Brightline Marine | All Rights Reserved", "medium", True),
        "address_lines": (["410 Harbor Way Ste 12", "Salem OR 97301"], "medium", False),
        "logo": ("Company logo", "medium", True),
    }
    assert fields[LOGO]["evidence"] == "Logo image in your site header"
    with Image.open(io.BytesIO(stored)) as logo:
        assert logo.size == (1600, 307)
    # The theme names its highlight through a variable, which settles that role. The other two are its most used
    # colors as they render: never the fallbacks inside var() or the presets WordPress ships.
    assert fields[COLORS]["original"] == {"primary": "#7A3CFF", "accent": "#E4572E", "highlight": "#0B8A6A"}
    assert colors[1:] == ("medium", False)
    assert fields[COLORS]["evidence"] == ("Brand colors named in your site's styles: #0B8A6A. "
                                          "Most used colors in your site's styles: #7A3CFF, #E4572E")
    for role, color in colors[0].items():
        assert contrast_with_white(color) >= MIN_CONTRAST_WITH_WHITE[role]
    assert fields["business.identity.address_lines"]["evidence"].startswith("From the text on your site:\n410 Harbor")


def header(*images):
    return "<title>Brightline</title><header>" + "".join(f'<img class="logo" src="{src}">' for src in images) \
        + "</header>" + WORDS


def test_site_icon_is_the_last_resort_and_arrives_unticked(member, monkeypatch, db_session):
    icon = '<link rel="apple-touch-icon" href="/icon.png">'
    serve(monkeypatch, icon + WORDS, {"/icon.png": ICON})
    fields, warnings, stored = read(member, db_session)
    assert warnings == [] and (fields[LOGO]["confidence"], fields[LOGO]["default_accept"]) == ("medium", False)
    assert fields[LOGO]["evidence"] == ("Your site icon (a small square image). "
                                        "Upload your full logo in the company card if you have one.")
    # A header logo too narrow to print well still beats the icon, and a wide one beats both.
    seen = serve(monkeypatch, icon + header("/small.png", "/wide.png"), {
        "/icon.png": ICON, "/small.png": drawing((200, 60), CLEAR, (LEFT, "#101828")),
        "/wide.png": drawing((800, 200), CLEAR, (LEFT, "#101828"))})
    fields, warnings, stored = read(member, db_session)
    assert seen[:3] == ["/", "/small.png", "/wide.png"] and "/icon.png" not in seen and warnings == []
    assert Image.open(io.BytesIO(stored)).size == (800, 200)
    assert (fields[LOGO]["confidence"], fields[LOGO]["default_accept"]) == ("medium", True)
    serve(monkeypatch, icon + header("/small.png"),
          {"/icon.png": ICON, "/small.png": drawing((200, 60), CLEAR, (LEFT, "#101828"))})
    fields, warnings, stored = read(member, db_session)
    assert Image.open(io.BytesIO(stored)).size == (200, 60)
    assert fields[LOGO]["evidence"] == "Logo image in your site header"


def test_the_sites_own_header_logo_is_not_outdone_by_a_wider_image(member, monkeypatch, db_session):
    head = ('<link rel="apple-touch-icon" href="/icon.png"><meta property="og:image" content="/share-logo.png">'
            "<title>Brightline</title>")
    own = drawing((220, 60), CLEAR, (LEFT, "#101828"))
    strip = drawing((1200, 120), CLEAR, (LEFT, "#B3261E"), (RIGHT, "#0D6EFD"))
    files = {"/logo.png": own, "/img/client-logos.png": strip, "/share-logo.png": strip, "/icon.png": ICON}
    seen = serve(monkeypatch, head + '<header><img class="site-logo" src="/logo.png" alt="Brightline">'
                 '<img src="/img/client-logos.png" alt="Client logos"></header>' + WORDS, files)
    fields, warnings, stored = read(member, db_session)
    # The strip of client logos is wider, and so is the sharing image. Neither is this company's logo in its header,
    # so neither is fetched to outdo it, and the colors proposed are not theirs.
    assert [path for path in seen if path != "/"] == ["/logo.png"] and warnings == []
    assert Image.open(io.BytesIO(stored)).size == (220, 60)
    assert (fields[LOGO]["confidence"], fields[LOGO]["default_accept"]) == ("medium", True)
    assert fields[LOGO]["evidence"] == "Logo image in your site header"
    assert fields[COLORS]["evidence"].startswith("Main colors in your logo: ")
    # Every shade is the dark ink of the company's own logo, not the red or the blue of the strip.
    assert all(max(bytes.fromhex(color[1:])) < 0x40 for color in fields[COLORS]["original"].values())
    # The logo the site names as data is its own too, however small. A guess does not replace it.
    stated = '<script type="application/ld+json">{"@type":"Organization","name":"Co","logo":"/logo.png"}</script>'
    seen = serve(monkeypatch, head + stated + WORDS, files)
    fields, _, stored = read(member, db_session)
    assert [path for path in seen if path != "/"] == ["/logo.png"] and Image.open(io.BytesIO(stored)).size == (220, 60)
    assert (fields[LOGO]["confidence"], fields[LOGO]["default_accept"]) == ("high", True)


def test_a_lazy_loading_placeholder_is_never_the_logo(member, monkeypatch, db_session):
    icon = '<link rel="apple-touch-icon" href="/icon.png"><title>Brightline</title>'
    files = {"/blank.png": drawing((1, 1), CLEAR), "/logo.png": drawing((800, 200), CLEAR, (LEFT, "#101828")),
             "/favicon-32.png": drawing((32, 32), CLEAR, ((0, 0, 1, 1), "#7A3CFF")), "/icon.png": ICON}
    # The real address is in the lazy attribute. The blank file in src is not asked for.
    seen = serve(monkeypatch, icon + '<header><img class="logo lazy" src="/blank.png" data-src="/logo.png"></header>'
                 + WORDS, files)
    fields, warnings, stored = read(member, db_session)
    assert [path for path in seen if path != "/"] == ["/logo.png"] and Image.open(io.BytesIO(stored)).size == (800, 200)
    assert fields[LOGO]["default_accept"] and warnings == []
    # A page that gives only a placeholder, or a picture too small to print, falls back on its icon, as a guess.
    for small in ("/blank.png", "/favicon-32.png"):
        seen = serve(monkeypatch, icon + header(small), files)
        fields, warnings, stored = read(member, db_session)
        assert [path for path in seen if path != "/"] == [small, "/icon.png"] and warnings == []
        assert Image.open(io.BytesIO(stored)).size == (180, 180)
        assert not fields[LOGO]["default_accept"] and fields[LOGO]["evidence"].startswith("Your site icon")
    serve(monkeypatch, "<title>Brightline</title>" + header("/blank.png"), files)
    assert LOGO not in read(member, db_session)[0]


def test_light_logo_is_used_only_when_nothing_else_is_left(member, monkeypatch, db_session):
    advice = "Your site's logo is a light version made for dark backgrounds. Upload a dark version in the company card."
    serve(monkeypatch, header("/light.png"), {"/light.png": LIGHT})
    fields, warnings, stored = read(member, db_session)
    assert warnings == [advice] and Image.open(io.BytesIO(stored)).size == (1052, 200)
    assert (fields[LOGO]["confidence"], fields[LOGO]["default_accept"]) == ("medium", False)
    # With the square icon to fall back on, the light version is left out and nothing needs saying.
    serve(monkeypatch, '<link rel="apple-touch-icon" href="/icon.png">' + header("/light.png"),
          {"/light.png": LIGHT, "/icon.png": ICON})
    fields, warnings, stored = read(member, db_session)
    assert warnings == [] and Image.open(io.BytesIO(stored)).size == (180, 180)
    assert fields[LOGO]["evidence"].startswith("Your site icon")


def test_near_white_rule_only_applies_to_a_transparent_image(member, monkeypatch, db_session):
    from time import monotonic

    def lost(picture):
        return website._parse(picture, "logo", monotonic() + 10)["near_white"]

    assert lost(LIGHT) == 0.5 and lost(DARK) == lost(ICON) == 0
    assert lost(drawing((1052, 200), CLEAR, (LEFT, "#FFFFFF"), (RIGHT, "#F4F4F4"))) == 1
    white = (255, 255, 255, 255)
    card = ((0, .1, 1, .9), "#FFFFFF"), ((.1, 0, .9, 1), "#FFFFFF")
    # These all print well on a white page: dark lettering on a white background, on a white card with clear
    # corners or inside a white outline, and white lettering on a solid badge.
    fine = [drawing((1052, 200), white, (LEFT, "#7A3CFF"), (RIGHT, "#101828")),
            drawing((1052, 200), CLEAR, *card, ((.3, .3, .7, .7), "#101828")),
            drawing((1052, 200), CLEAR, ((.2, .2, .8, .8), "#FFFFFF"), ((.25, .3, .75, .7), "#101828")),
            drawing((600, 600), "#7A3CFF", ((.2, .4, .8, .6), "#FFFFFF")),
            drawing((600, 600), CLEAR, ((.1, .1, .9, .9), "#7A3CFF"), ((.3, .4, .7, .6), "#FFFFFF"))]
    for picture in fine:
        assert lost(picture) == 0
        serve(monkeypatch, header("/logo.png"), {"/logo.png": picture})
        fields, warnings, _ = read(member, db_session)
        assert warnings == [] and fields[LOGO]["default_accept"]


def test_dark_lettering_with_a_thin_white_outline_is_not_a_light_logo(member, monkeypatch, db_session):
    from time import monotonic

    def wordmark(ink, stroke, edge, size=(1000, 200), font=120):
        picture = Image.new("RGBA", size, CLEAR)
        ImageDraw.Draw(picture).text((40, 20), "Brightline", font=ImageFont.load_default(size=font), fill=ink,
                                     stroke_width=stroke, stroke_fill=edge)
        output = io.BytesIO()
        picture.save(output, format="PNG")
        return output.getvalue()

    def lost(picture):
        return website._parse(picture, "logo", monotonic() + 10)["near_white"]

    # On the small preview these outlines are about a pixel wide and broken in places. The lettering prints well.
    # A logo counts as light from a tenth lost. The letters are drawn by the imaging library's own font, so the
    # figures are held to a margin and not to the last digit.
    for stroke in (2, 3, 4, 6, 10):
        assert lost(wordmark("#101828", stroke, "#FFFFFF")) < 0.03, stroke
    assert lost(wordmark("#101828", 12, "#FFFFFF", (2400, 480), 300)) < 0.03
    serve(monkeypatch, '<link rel="apple-touch-icon" href="/icon.png">' + header("/logo.png"),
          {"/logo.png": wordmark("#101828", 6, "#FFFFFF"), "/icon.png": ICON})
    fields, warnings, stored = read(member, db_session)
    assert warnings == [] and Image.open(io.BytesIO(stored)).size == (1000, 200) and fields[LOGO]["default_accept"]
    # White lettering is still lost, alone or beside a colored mark.
    assert lost(wordmark("#FFFFFF", 0, None)) > 0.9
    marked = Image.open(io.BytesIO(wordmark("#FFFFFF", 0, None)))
    ImageDraw.Draw(marked).rectangle((0, 150, 60, 199), fill="#7A3CFF")
    output = io.BytesIO()
    marked.save(output, format="PNG")
    assert lost(output.getvalue()) > 0.4


def test_the_logo_tries_share_one_time_budget(member, monkeypatch, db_session):
    from time import monotonic

    from app.services.setup_fill import fetch

    clock = [monotonic()]
    monkeypatch.setattr(fetch, "monotonic", lambda: clock[0])
    monkeypatch.setattr(website, "monotonic", lambda: clock[0])

    def slow(path):
        clock[0] += 11 if path == "/1.png" else 0

    wide = drawing((800, 200), CLEAR, (LEFT, "#101828"))
    seen = serve(monkeypatch, header("/1.png", "/2.png"), {"/1.png": wide, "/2.png": wide}, slow)
    fields, warnings, _ = read(member, db_session)
    # The first image took longer than one try may. The second is not given a try of its own on top of that.
    assert seen == ["/", "/1.png"] and LOGO not in fields
    assert warnings == ["Some links could not be read in time. We used the pages available."]


def test_logo_reads_are_bounded_and_an_unreadable_logo_gives_advice_only_when_none_is_found(member, monkeypatch, db_session):
    stated = '<script type="application/ld+json">{"@type":"Organization","name":"Co","logo":"/stated.svg"}</script>'
    seen = serve(monkeypatch, stated + header("/wide.png"), {"/wide.png": drawing((800, 200), CLEAR, (LEFT, "#101828"))})
    fields, warnings, _ = read(member, db_session)
    # An SVG is never requested. Its advice would only confuse beside a logo that was found.
    assert "/stated.svg" not in seen and warnings == [] and fields[LOGO]["evidence"] == "Logo image in your site header"
    seen = serve(monkeypatch, stated + '<link rel="apple-touch-icon" href="/icon.png">'
                 + header("/1.png", "/2.png", "/3.png"), {"/icon.png": ICON})
    fields, warnings, _ = read(member, db_session)
    assert [path for path in seen if path != "/"] == ["/1.png", "/2.png"]
    assert LOGO not in fields and warnings == ["Your logo is an SVG file. Upload it as a PNG in the company card."]


def test_palette_resolves_variables_and_ignores_fallbacks():
    colors = brand.read_identity(KADENCE, URL).colors
    # Neither a var() fallback, nor a WordPress preset, nor a nested fallback variable is counted.
    for never in ("#2B6CB0", "#3182CE", "#F7FAFC", "#CF2E2E", "#F78DA7", "#007CBA", "vivid-red:", "wp-admin"):
        assert never not in str(colors["counts"]) + str(colors["defined"]) + str(colors["named"])
    assert colors["used"]["--global-palette2"] == 7 and colors["used"]["--global-palette1"] == 4
    assert colors["named"] == [["highlight", "--global-palette1"]]
    originals, adjusted, how = brand.palette([colors], [])
    assert originals == {"primary": "#7A3CFF", "accent": "#E4572E", "highlight": "#0B8A6A"}
    assert how == {"primary": "frequency", "accent": "frequency", "highlight": "named"}
    assert list(originals) == list(adjusted) == ["primary", "accent", "highlight"]


def test_a_stylesheets_variables_take_their_colors_from_the_page():
    # A theme's stylesheet uses a palette that only the page defines. Read alone, it knows none of those colors.
    page = brand.css_colors(":root{--ink:#123456}")
    sheet = brand.css_colors("a{color:var(--ink)}" * 5 + "b{color:#abcdef}")
    for sources in ([page, sheet], [sheet, page]):
        originals, _, how = brand.palette(sources, [])
        assert originals == {"primary": "#123456", "accent": "#ABCDEF"} and set(how.values()) == {"frequency"}
    assert brand.palette([sheet], [])[0] == {"primary": "#ABCDEF"}


def test_variables_resolve_across_the_page_and_its_stylesheets():
    page = brand.css_colors(":root{--ink:#123456;--brand-accent:var(--ink)} b{color:#abcdef}")
    sheet = brand.css_colors("a{color:var(--ink, #FF0000)}" * 5 + "i{color:var( --missing , #00FF00 )}" * 9
                             + ":root{--button-highlight:var(--ink)}")
    assert sheet["counts"] == {} and sheet["used"] == {"--missing": 9, "--ink": 6}
    for sources in ([page, sheet], [sheet, page]):
        originals, _, how = brand.palette(sources, ["#FF00FF"])
        # --ink is named for two roles, so its eight uses fill no third one. A color is never chosen twice.
        assert originals == {"primary": "#ABCDEF", "accent": "#123456", "highlight": "#123456"}
        assert how == {"primary": "frequency", "accent": "named", "highlight": "named"}
    # The first claim that leads to a color wins its role, and the theme color comes before any stylesheet.
    claims = brand.css_colors(":root{--primary-text:var(--white);--white:#fff;--primary:#0055ff;--primary-2:#aa0000}")
    assert brand.palette([claims], [])[0]["primary"] == "#0055FF"
    assert brand.palette([brand.css_colors("", "#3BA3FF"), claims], [])[0]["primary"] == "#3BA3FF"
    only = brand.palette([brand.css_colors("a{color:#111199}b{color:#119}")], ["#FF00FF"])
    assert only[0] == {"primary": "#111199"} and only[2] == {"primary": "frequency"}
    # Variables that lead nowhere, lead in a circle or never close are left out without harm.
    loop = brand.css_colors(":root{--a:var(--b);--b:var(--a);--accent:var(--a)} p{color:var(--a)} q{color:var(--c, #123456")
    assert brand.palette([loop], []) == ({}, {}, {})
    assert brand.palette([{"named": [], "counts": {"#111199": 1}}], [])[0] == {"primary": "#111199"}
