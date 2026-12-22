"""Read public company details inline and queue only requested additional sections."""
import base64
import hashlib
from time import monotonic

import httpx
from fastapi import HTTPException

from app.core.config import get_settings
from app.schemas.setup_fill import SETUP_FORMAT, SETUP_VERSION, SetupFieldRead
from app.services import runtime_resolver
from app.services.settings_store import review_snapshot
from app.services.setup_fill import brand, diff, extractor, fetch, jobs
from app.services.setup_fill.sections import for_scope
from app.services.upload_guard import ParserBusy, run_parse_worker

IDENTITY = "business.identity"
SHORT = "This site shows little text without a browser. Upload a document or paste the text instead."
SVG = "Your logo is an SVG file. Upload it as a PNG in the company card."
LIGHT_LOGO = "Your site's logo is a light version made for dark backgrounds. Upload a dark version in the company card."
LIBRARY = ("/plugins/", "splide", "swiper", "slick", "fontawesome", "font-awesome", "bootstrap")

# The badge on a new value and whether it arrives ticked, by where brand.py read it. The first row is the site's own
# statement: its address, its structured data and the colors it names for a role. The second is plain to see on the
# page. The third is a guess, which a person must choose.
TRUST = {
    **dict.fromkeys(("url", "structured", "named"), ("high", True)),
    **dict.fromkeys(("site_name", "address_element", "copyright", "header"), ("medium", True)),
    **dict.fromkeys(("title", "text", "frequency", "logo", "social", "icon"), ("medium", False)),
}
GUESS = ("medium", False)
# The "Why?" beside a value says where it was found. A value the site states is its own evidence.
FOUND = {"title": "From your page title: ", "text": "From the text on your site:\n"}
COLORS_FOUND = {"named": "Brand colors named in your site's styles",
                "frequency": "Most used colors in your site's styles", "logo": "Main colors in your logo"}
LOGO_FOUND = {
    "structured": "The logo your site lists for search engines",
    "header": "Logo image in your site header",
    "social": "The image your site shows when its link is shared. Check that it is your logo.",
    "icon": "Your site icon (a small square image). Upload your full logo in the company card if you have one.",
}


def model_enabled():
    settings = get_settings()
    return (settings.setup_fill_website_enabled and settings.setup_fill_worker_enabled
            and runtime_resolver.gateway_enabled())


def _parse(data, mode, deadline, origin=None):
    fetch.remaining(deadline)
    request = {"mode": "setup_" + mode, "origin": origin, "deadline": deadline, "max_chars": 100_000}
    result = run_parse_worker(data, request, too_complex=fetch.REFUSED, not_now=fetch.REFUSED)
    fetch.remaining(deadline)
    if result.get("error"):
        raise ValueError(fetch.REFUSED)
    return result


def _linked(base, links, count, kind, deadline, warnings):
    """Limit attempts as well as successful reads. Only a logo may be hosted on a separate CDN.
    Yields each link with what was read from it. An SVG logo is yielded unread, as None."""
    same_host = None if kind == "logo" else base.raw_host
    seen = {str(base)}
    attempts = 0
    for href in links:
        if attempts >= count:
            return
        try:
            target = fetch.normalize_url(str(base.join(href)))
            if (same_host and target.raw_host != same_host) or str(target) in seen:
                continue
            seen.add(str(target))
            attempts += 1
            if kind == "logo" and target.path.lower().endswith(".svg"):
                yield href, None
                continue
            until = min(deadline, monotonic() + fetch.TIMEOUT_SECONDS)
            checked = fetch.check_url(str(target), until)
            data = fetch.fetch_page(checked, until, resource=kind, same_host=same_host)
            if kind == "html":
                if data.truncated:
                    warnings.append("A linked page was large. We read the first 2 MB.")
                yield href, _parse(data.html.encode(), kind, deadline, str(base.copy_with(path="/", query=None)))
            elif kind == "logo" and data.media_type == "image/svg+xml":
                yield href, None
            else:
                yield href, _parse(data.content, kind, deadline)
        except (ValueError, httpx.InvalidURL, ParserBusy):
            if kind == "html" or monotonic() >= deadline:
                warnings.append("Some links could not be read in time. We used the pages available.")
            if monotonic() >= deadline:
                return


def _logo(base, candidates, deadline, warnings):
    """The first of three candidates that prints well on a white page: at least 300 pixels wide, and not a light
    version made for a dark header. A narrower image, then a light one, is kept only when nothing better was read.
    The three tries share the time one try had, so a slow image host cannot use up the whole read."""
    sources = {item["url"]: item["source"] for item in reversed(candidates)}
    until = min(deadline, monotonic() + fetch.TIMEOUT_SECONDS)
    narrow = light = None
    svg = False
    for href, logo in _linked(base, [item["url"] for item in candidates], 3, "logo", until, warnings):
        if logo is None:
            svg = True
            continue
        logo["source"] = sources[href]
        # A tenth of the picture lost on white takes a word out of a wordmark. A cover prints the logo 520 pixels wide.
        if logo["near_white"] >= 0.1:
            light = light or logo
        elif logo["width"] < 300:
            narrow = narrow or logo
        else:
            return logo
    if narrow:
        return narrow
    if light:
        warnings.append(LIGHT_LOGO)
        return {**light, "light": True}
    if svg:
        warnings.append(SVG)
    return {}


def _strength(source):
    confidence, ticked = TRUST.get(source, GUESS)
    return confidence == "high", ticked


def read_site(page, deadline, include_brand, warnings):
    base = httpx.URL(page.url)
    origin = str(base.copy_with(path="/", query=None, fragment=None))
    home = _parse(page.html.encode(), "html", deadline, origin)
    if page.truncated:
        warnings.append("This page was large. We read the first 2 MB.")
    # Optional requests leave time for validation and saving a review.
    optional = deadline - 1
    logo = _logo(base, home["logos"], optional, warnings) if include_brand else {}
    styles = [home["colors"]]
    if include_brand:
        # Theme and site styles hold the brand. A plugin's or a library's hold only their own defaults.
        ranked = sorted(home["stylesheets"], key=lambda href: any(mark in href.lower() for mark in LIBRARY))
        styles.extend(data for _, data in _linked(base, ranked, 2, "css", optional, warnings))
    pages = [home, *(data for _, data in _linked(base, home["links"], 4, "html", optional, warnings))]
    values, evidence, sources = {}, {}, {}
    for data in pages:
        for key, value in data["identity"].items():
            source = data["sources"][key]
            # The first page to give a value keeps it. Only an address is replaced, by one a later page states more
            # plainly: a contact page often marks up the address that an earlier page shows as loose text.
            if key not in values or (key == "address_lines" and _strength(source) > _strength(sources[key])):
                values[key], evidence[key], sources[key] = value, data["evidence"][key], source
    text = "\n\n".join(data["text"] for data in pages).strip()
    if len(text) < 200:
        warnings.append(SHORT)
    originals, colors, how = brand.palette(styles, logo.get("palette", []))
    if colors:
        values["colors"] = colors
        evidence["colors"] = ". ".join(
            f"{words}: {', '.join(color for role, color in originals.items() if how[role] == kind)}"
            for kind, words in COLORS_FOUND.items() if kind in how.values())
        # One guessed color makes the whole set a guess: the three are accepted together.
        sources["colors"] = next(kind for kind in ("logo", "frequency", "named") if kind in how.values())
    return values, evidence, originals, logo, text, sources


def _review(session, principal, scope, identity, evidence, originals, logo, sources):
    settings, version = review_snapshot(session, principal.organization_id)
    doc = {"format": SETUP_FORMAT, "version": SETUP_VERSION, "business": {"identity": identity}}
    sections = diff.propose(doc, scope, settings)
    for field in sections[0].fields:
        key = field.path.rsplit(".", 1)[-1]
        if key in evidence:
            field.evidence = FOUND.get(sources.get(key), "") + evidence[key]
        if key == "colors":
            field.original = originals
        if field.status != "invalid":
            # A row that cannot be used keeps what the review gave it. A guess never arrives ticked.
            field.confidence, ticked = TRUST.get(sources.get(key), GUESS)
            field.default_accept = field.default_accept and ticked
    if logo:
        existing = settings.identity.logo_light
        confidence, ticked = GUESS if logo.get("light") else TRUST.get(logo.get("source"), GUESS)
        sections[0].fields.append(SetupFieldRead(
            path="business.identity.logo", label="Company logo", proposed="Company logo",
            current={"logo_light": existing, "version": version},
            preview="data:image/png;base64," + logo["preview"], confidence=confidence,
            evidence=LOGO_FOUND.get(logo.get("source"), "Website logo"),
            status="differs" if existing else "empty", default_accept=not existing and ticked))
    return sections


def start(session, principal, membership_id, url, scope):
    if not principal or not membership_id:
        raise HTTPException(403, "Sign in to your workspace to start setup.")
    deadline = monotonic() + 25
    warnings = []
    try:
        if not get_settings().setup_fill_website_enabled:
            fetch.normalize_url(url.strip())
            raise ValueError("Website reading is unavailable. Paste your company details instead.")
        scope = diff.normalize_scope(scope)
        selected = {item.id for name in scope for item in for_scope(name)}
        inline = IDENTITY in selected
        wider = any(key != IDENTITY for group in extractor.groups(scope) for key in group)
        queue = wider and model_enabled()
        if not inline and not queue:
            raise ValueError("Choose company details to read your website.")
        page_deadline = monotonic() + fetch.TIMEOUT_SECONDS
        checked = fetch.check_url(url.strip(), page_deadline)
        page = fetch.fetch_page(checked, page_deadline)
        identity, evidence, originals, logo, text, sources = read_site(page, deadline, inline, warnings)
        if not identity.keys() - {"website"} and not logo and not (queue and text):
            raise ValueError(SHORT)
        if selected != {IDENTITY} and (not queue or not text):
            warnings.append("Only your company details could be read from this site.")
            queue = False
        if not inline and not queue:
            raise ValueError(SHORT)
        fetch.remaining(deadline)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None

    if queue:
        jobs.require_model_allowed(session, principal)
    sections = _review(session, principal, scope, identity, evidence, originals, logo, sources) if inline else []
    row = jobs.create(session, principal, membership_id, path="website", source_kind="url", source_name=None,
                      sha256=hashlib.sha256(text.encode()).hexdigest(), chars=len(text), scope=scope,
                      source_text=text[:extractor.MAX_SOURCE] if queue else None, status="queued" if queue else "running")
    if logo:
        row.attachment = base64.b64decode(logo["png"], validate=True)
        row.attachment_type = "image/png"
    if queue:
        row.result_json = {"sections": [item.model_dump(mode="json") for item in sections]}
        row.warnings = warnings
        return row
    jobs.complete(session, row, sections, warnings)
    # This marker survives apply, unlike transient source_text and the worker status.
    row.result_json = {**row.result_json, "inline_only": True}
    return row
