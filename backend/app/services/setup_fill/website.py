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
    """Limit attempts as well as successful reads. Only a logo may be hosted on a separate CDN."""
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
                warnings.append(SVG)
                return
            until = min(deadline, monotonic() + fetch.TIMEOUT_SECONDS)
            checked = fetch.check_url(str(target), until)
            data = fetch.fetch_page(checked, until, resource=kind, same_host=same_host)
            if kind == "html":
                if data.truncated:
                    warnings.append("A linked page was large. We read the first 2 MB.")
                yield _parse(data.html.encode(), kind, deadline, str(base.copy_with(path="/", query=None)))
            elif kind == "logo" and data.media_type == "image/svg+xml":
                warnings.append(SVG)
            else:
                yield _parse(data.content, kind, deadline)
        except (ValueError, httpx.InvalidURL, ParserBusy):
            if kind == "html" or monotonic() >= deadline:
                warnings.append("Some links could not be read in time. We used the pages available.")
            if monotonic() >= deadline:
                return


def read_site(page, deadline, include_brand, warnings):
    base = httpx.URL(page.url)
    origin = str(base.copy_with(path="/", query=None, fragment=None))
    home = _parse(page.html.encode(), "html", deadline, origin)
    if page.truncated:
        warnings.append("This page was large. We read the first 2 MB.")
    # Optional requests leave time for validation and saving a review.
    optional = deadline - 1
    logo = {}
    if include_brand and home["logo"]:
        logo = next(_linked(base, [home["logo"]], 1, "logo", optional, warnings), {})
    styles = [home["colors"]]
    if include_brand:
        styles.extend(_linked(base, home["stylesheets"], 2, "css", optional, warnings))
    pages = [home, *_linked(base, home["links"], 4, "html", optional, warnings)]
    values, evidence = {}, {}
    for data in pages:
        for key, value in data["identity"].items():
            if key not in values:
                values[key] = value
                evidence[key] = data["evidence"][key]
    text = "\n\n".join(data["text"] for data in pages).strip()
    if len(text) < 200:
        warnings.append(SHORT)
    originals, colors = brand.palette(styles, logo.get("palette", []))
    if colors:
        values["colors"] = colors
        evidence["colors"] = ", ".join(originals.values())
    return values, evidence, originals, logo, text


def _review(session, principal, scope, identity, evidence, originals, logo):
    settings, version = review_snapshot(session, principal.organization_id)
    doc = {"format": SETUP_FORMAT, "version": SETUP_VERSION, "business": {"identity": identity}}
    sections = diff.propose(doc, scope, settings)
    for field in sections[0].fields:
        field.confidence = "high"
        key = field.path.rsplit(".", 1)[-1]
        field.evidence = evidence.get(key)
        if key == "colors":
            field.original = originals
    if logo:
        existing = settings.identity.logo_light
        sections[0].fields.append(SetupFieldRead(
            path="business.identity.logo", label="Company logo", proposed="Company logo",
            current={"logo_light": existing, "version": version},
            preview="data:image/png;base64," + logo["preview"], confidence="high", evidence="Website logo",
            status="differs" if existing else "empty", default_accept=not existing))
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
        identity, evidence, originals, logo, text = read_site(page, deadline, inline, warnings)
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
    sections = _review(session, principal, scope, identity, evidence, originals, logo) if inline else []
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
