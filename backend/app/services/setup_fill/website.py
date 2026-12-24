"""Read public company details inline and queue only requested additional sections."""
import base64
import hashlib
import re
from time import monotonic
from urllib.parse import urlsplit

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
PERSON = "account.person"
SHORT = ("This site needs a browser to show its text, so we found very little. "
         "Paste the text or upload a document instead.")
SVG = "Your logo is an SVG file. Upload it as a PNG in the company card."
LIGHT_LOGO = "Your site's logo is a light version made for dark backgrounds. Upload a dark version in the company card."
UNAVAILABLE = "Website reading is unavailable. Paste your company details instead."
PORT = "Use a standard website address without a port number."
SOCIAL = ("That is a social profile, not your own website. Enter your company's website address, "
          "or fill in the details by hand.")
LINKEDIN_COMPANY = ("LinkedIn only shows pages to signed-in members, so we can't read this address. "
                    "Enter your company's own website instead, or type your details in the card below.")
BY_HAND = "You can also fill in the details by hand."
SIGN_IN_HOSTS = ("linkedin.com", "lnkd.in")
SOCIAL_HOSTS = ("facebook.com", "instagram.com", "x.com", "twitter.com", "tiktok.com", "youtube.com")
LIBRARY = ("/plugins/", "/wp-includes/", "/vendor/", "/node_modules/", "splide", "swiper", "slick", "fontawesome",
           "font-awesome", "bootstrap", "tailwind", "bulma", "materialize", "uikit", "jquery")
_BARE = re.compile(r"(?:[^\W_]+(?:-+[^\W_]+)*\.)+(?:[^\W\d_]{2,}|xn--[a-z0-9-]+)\.?(?::\d{1,5})?(?:[/?#]\S*)?",
                   re.IGNORECASE)

# The badge on a new value and whether it arrives ticked, by where brand.py read it. The first row is the site's own
# statement: its address, its structured data and the colors it names for a role. The second is plain to see on the
# page. The third is a guess, which a person must choose.
TRUST = {
    **dict.fromkeys(("url", "structured", "named"), ("high", True)),
    **dict.fromkeys(("site_name", "address_element", "copyright", "header"), ("medium", True)),
    **dict.fromkeys(("title", "text", "linked", "frequency", "logo", "social", "icon"), ("medium", False)),
}
GUESS = ("medium", False)
# The "Why?" beside a value says where it was found. A value the site states is its own evidence.
FOUND = {"title": "From your page title: ", "text": "From the text on your site:\n",
         "linked": "From another page of your site:\n"}
COLORS_FOUND = {"theme": "Your site's browser theme color", "named": "Brand colors named in your site's styles",
                "frequency": "Most used colors in your site's styles", "logo": "Main colors in your logo",
                "tile": "A color your site gives to browsers"}
# The site's own logo: the one it names as data, and the one in its header in whichever version.
OWN_LOGO = ("structured", "header")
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
    """The first of three candidates that prints well on a white page: not a light version made for a dark header,
    and at least 300 pixels wide when the site has its own logo in more than one file. A narrow version of the site's
    own logo still comes before a sharing image or an icon, which are guesses and are then not fetched. A light one
    is kept only when nothing else was read. The three tries share the time one try had, so a slow image host cannot
    use up the whole read."""
    sources = {item["url"]: item["source"] for item in reversed(candidates)}
    until = min(deadline, monotonic() + fetch.TIMEOUT_SECONDS)
    narrow = light = None
    svg = False

    def wanted():
        for item in candidates:
            if narrow and item["source"] not in OWN_LOGO:
                return
            yield item["url"]

    for href, logo in _linked(base, wanted(), 3, "logo", until, warnings):
        if logo is None:
            svg = True
            continue
        # A lazy-loading placeholder or a tracking pixel is no logo, whatever it is called.
        if max(logo["width"], logo["height"]) < 48 or min(logo["width"], logo["height"]) < 16:
            continue
        logo["source"] = sources[href]
        # A tenth of the picture lost on white takes a word out of a wordmark. A cover prints the logo 520 pixels wide.
        if logo["near_white"] >= 0.1:
            light = light or logo
        elif logo["width"] < 300 and logo["source"] in OWN_LOGO:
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


def _library(href):
    """Whether a stylesheet is a plugin's or a library's, by its path. The site's own name is not looked at."""
    path = re.sub(r"^(?:https?:)?//[^/]*", "", href.lower())
    return any(mark in path for mark in LIBRARY)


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
        # Theme and site styles hold the brand. A plugin's or a library's hold only their own defaults, so they are
        # read last, and a role one of them names (Bootstrap's --primary) is not a color this site named.
        for href, data in _linked(base, sorted(home["stylesheets"], key=_library), 2, "css", optional, warnings):
            styles.append({**data, "named": []} if _library(href) else data)
    pages = [home, *(data for _, data in _linked(base, home["links"], 4, "html", optional, warnings))]
    values, evidence, sources = {}, {}, {}
    for data in pages:
        # A linked page's structured data may describe someone else, such as a client in a case study. It is the
        # company's own statement only when it names the company the home page names.
        named = data["identity"].get("prepared_by") if data["sources"].get("prepared_by") == "structured" else ""
        own = data is home or brand.same_company(named, home["identity"].get("prepared_by"))
        for key, value in data["identity"].items():
            # The first page to give a value keeps it: a linked page only fills what the home page leaves out.
            if key not in values:
                source = data["sources"][key]
                values[key], evidence[key] = value, data["evidence"][key]
                sources[key] = source if own or source != "structured" else "linked"
    text = "\n\n".join(data["text"] for data in pages).strip()
    if len(text) < 200:
        warnings.append(SHORT)
    originals, colors, how = brand.palette(styles, logo.get("palette", []))
    if colors:
        values["colors"] = colors
        evidence["colors"] = ". ".join(
            f"{words}: {', '.join(color for role, color in originals.items() if how[role] == kind)}"
            for kind, words in COLORS_FOUND.items() if kind in how.values())
        # The three are accepted together, so the set is the site's own statement only when the site states all
        # three. One guessed color, or a single color from a tag meant for browsers, makes it a guess.
        stated = len(originals) == 3 and set(how.values()) <= {"theme", "named"}
        sources["colors"] = "named" if stated else "logo" if "logo" in how.values() else "frequency"
    return values, evidence, originals, logo, text, sources


def open_site(address, deadline, include_brand, warnings):
    """Read a site from an address `_typed` has completed: the host that answered, and what read_site says. It needs
    no database, so several sites can be read at once."""
    page_deadline = monotonic() + fetch.TIMEOUT_SECONDS
    checked = fetch.check_url(address, page_deadline)
    page = fetch.fetch_page(checked, page_deadline)
    # A company's own address can send its visitors on to its social profile, which is not its website either.
    host = urlsplit(page.url).hostname or ""
    _own_site(host)
    return host, read_site(page, deadline, include_brand, warnings)


def logo_field(logo, settings, version):
    """The logo as a field of the review, and whether the site itself says that it is the logo."""
    existing = settings.identity.logo_light
    confidence, ticked = GUESS if logo.get("light") else TRUST.get(logo.get("source"), GUESS)
    return SetupFieldRead(
        path="business.identity.logo", label="Company logo", proposed="Company logo",
        current={"logo_light": existing, "version": version},
        preview="data:image/png;base64," + logo["preview"], confidence=confidence,
        evidence=LOGO_FOUND.get(logo.get("source"), "Website logo"),
        status="differs" if existing else "empty", default_accept=not existing and ticked), ticked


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
        sections[0].fields.append(logo_field(logo, settings, version)[0])
    return sections


def _typed(text):
    """The address as a person typed it, ready for the guard in fetch. A bare yourcompany.com gets https://, and a
    site that needs a sign-in is answered before any request. Nothing here makes an address safe to read: check_url
    decides that, and still refuses a private, numeric or unknown host."""
    text = text.strip()
    if "://" not in text and len(text) <= 2048 and _BARE.fullmatch(text):
        text = "https://" + text
    try:
        parts = urlsplit(text if "://" in text else "//" + text)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        raise ValueError(fetch.INVALID) from None
    _own_site(host)
    if parts.scheme in ("http", "https") and port not in (None, 80, 443):
        raise ValueError(PORT)
    return text


def _own_site(host):
    """Refuse a host that is a sign-in wall or a social network, not a company's own site."""
    host = host.rstrip(".").lower()
    for hosts, refusal in ((SIGN_IN_HOSTS, fetch.LINKEDIN), (SOCIAL_HOSTS, SOCIAL)):
        if any(host == name or host.endswith("." + name) for name in hosts):
            raise ValueError(refusal)


def _advice(message, scope, finished=False):
    """Fit a sentence to the panel that asked. A panel without the signer has no use for profile advice. The
    company-only panel has no paste or upload control. Under a refusal the web app says where to go instead, so the
    refusal is left as it is. Beside a finished read nothing is added, so there the warning that names those controls
    also says the details can be typed."""
    try:
        selected = {item.id for name in diff.normalize_scope(scope) for item in for_scope(name)}
    except ValueError:
        return message
    if message == fetch.LINKEDIN and PERSON not in selected:
        return LINKEDIN_COMPANY
    if finished and message == SHORT and selected == {IDENTITY}:
        return f"{message} {BY_HAND}"
    return message


def start(session, principal, membership_id, url, scope):
    if not principal or not membership_id:
        raise HTTPException(403, "Sign in to your workspace to start setup.")
    deadline = monotonic() + 25
    warnings = []
    asked = scope
    try:
        address = _typed(url)
        if not get_settings().setup_fill_website_enabled:
            fetch.normalize_url(address)
            raise ValueError(UNAVAILABLE)
        scope = diff.normalize_scope(scope)
        selected = {item.id for name in scope for item in for_scope(name)}
        inline = IDENTITY in selected
        wider = any(key != IDENTITY for group in extractor.groups(scope) for key in group)
        queue = wider and model_enabled()
        if not inline and not queue:
            raise ValueError("Choose company details to read your website.")
        _, (identity, evidence, originals, logo, text, sources) = open_site(address, deadline, inline, warnings)
        if not identity.keys() - {"website"} and not logo and not (queue and text):
            raise ValueError(SHORT)
        if selected != {IDENTITY} and (not queue or not text):
            warnings.append("Only your company details could be read from this site.")
            queue = False
        if not inline and not queue:
            raise ValueError(SHORT)
        fetch.remaining(deadline)
    except ValueError as exc:
        raise HTTPException(422, _advice(str(exc), asked)) from None

    if queue:
        jobs.require_model_allowed(session, principal)
    # Each linked page that could not be read says so. Once is enough.
    warnings = list(dict.fromkeys(_advice(warning, scope, finished=True) for warning in warnings))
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
