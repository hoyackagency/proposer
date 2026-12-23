"""Several sources read as one job (path "batch").

What `result_json` of a batch row holds. Every write merges into it and assigns a new dictionary.
- sources: a SourceRead each. `ours` is True from the start for pasted text and for a CSV with our headers.
- sections: the combined findings as SetupSectionRead, filled when the read ends. `hold` is what is known then.
- reads: how many model reads the row counts as.
- decisions: {path: {"state", "automatic", "at", and whatever decide.py keeps to undo}}. "source:2" is a path too.
  Only decide.py writes it. jobs.read puts the three named keys on the field with that path.
- about: what decide.py needs once the texts are gone, per source id as a string:
  {"2": {"domain": host of a web address or None, "structured": a block found in an uploaded file,
         "business": [business and legal names the source gives], "mentions": [known names found in its text]}}.
  Known names are the workspace, the saved company and signer, the owner, and every business name in the read.
- near: {path: [{"source_id", "value", "names": [names of a business, or of a person, within 500 characters of the
  quote in that source]}]} for the fields of business.identity and account.person, one entry per source and value.
- clients: names of clients that were left out of the findings. No other text may hold them unasked.
- work: only while the read runs, removed with the source text (jobs._finish).
  {"windows": [{"page": bool, "parts": [[source id, start, end]]}], "done": [[window, group]] read so far, "found": the
  Findings so far, "known": {"business", "people", "email"}, "site": {source id: {"originals": the colors
  as the site gives them}}, "logo": the first site's, "spent": seconds of reading so far}.
"""
import base64
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import PureWindowsPath
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlmodel import select

from app.core.config import get_settings
from app.models import SetupFill
from app.schemas.setup_fill import (
    SETUP_FORMAT,
    SETUP_VERSION,
    Finding,
    SetupFieldRead,
    SetupSectionRead,
    SourceRead,
)
from app.services import import_service, llm_roles, runtime_resolver
from app.services.settings_store import get_org_settings, review_snapshot
from app.services.setup_fill import (
    combine,
    decide,
    diff,
    extractor,
    grounding,
    jobs,
    parse,
    screen,
    sources,
    suggest,
    targets,
    website,
)
from app.services.setup_fill.sections import ITEMS, SECTIONS, for_scope
from app.services.upload_guard import ParserBusy, read_by

ENABLED = True  # what /setup/schema reports. True once start and the decide functions work.
MAX_ITEMS = 10  # files and pasted texts together
MAX_URLS = 3
MAX_BYTES = 25 * 1024 * 1024  # the whole request
MAX_CHARS = 240_000  # read by the model, all sources together
MAX_SERVICES = 60
TAKE_IN_SECONDS = 90  # the web server waits 120 for this route
SITE_SECONDS = 25  # all web addresses together
READ_SECONDS = 20 * 60  # the worker reads one row at a time for every workspace
NEAR = 500  # characters on each side of a quote

TOO_LONG = "This took too long. Try it on its own."
OUT_OF_TIME = "We ran out of time on this one. Try it on its own."
PART_FAILED = "Some of this could not be read. Try it on its own."
NO_TEXT = "We found no text in this file. If it is a scan, paste the text instead."
UNREADABLE = "We could not read this one. Try again, or paste the text instead."
NOT_REACHED = f"We read up to {MAX_CHARS:,} characters at once, and what came before this one used them. Try it on its own."
IDENTITY_ONLY = "Only your company details could be read from this site."
_COMPANY, _PERSON = "business.identity.", "account.person."
_OPEN = ("queued", "waiting", "running")
# Beside a signer's detail, someone who is named only by a label or by their email address is still someone else.
_LABELED = re.compile(r"\b(?i:attn|attention|contact|dear|prepared for|signed by|cc|name)\b\s*[:,-]?\s*"
                      r"([A-Z][\w'\u2019-]+(?: [A-Z][\w'\u2019.-]*){1,2})")
_MAILBOX = re.compile(r"\b([^\W\d_]{2,})[._-]([^\W\d_]{2,})@", re.IGNORECASE)


class _Taken:
    """One source while the request takes it in."""

    def __init__(self, number, kind, name, digest=""):
        self.read = SourceRead(id=number, kind=kind, name=name, state="waiting", ours=kind == "paste")
        self.digest, self.text, self.found, self.warnings = digest, "", [], []
        self.domain, self.structured, self.names, self.site, self.logo = None, False, [], None, None
        self.model = False  # the assistant has to read the text

    def fail(self, message):
        self.read.state, self.read.message, self.model = "failed", message, False


# ---- taking in ----

def start(session, principal, membership_id, *, files, texts, urls, scope) -> SetupFill:
    """Take in every source and queue or finish one row. The route commits. files are UploadFile."""
    if not membership_id or not principal:
        raise HTTPException(403, "Sign in to your workspace to start setup.")
    try:
        scope = diff.normalize_scope(scope)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    texts, urls = [text for text in texts if text.strip()], [url for url in urls if url.strip()]
    if not files and not texts and not urls:
        raise HTTPException(422, "Add a file, some text or a web address.")
    if len(files) + len(texts) > MAX_ITEMS:
        raise HTTPException(422, f"Add up to {MAX_ITEMS} files and texts at once.")
    if len(urls) > MAX_URLS:
        raise HTTPException(422, f"Add up to {MAX_URLS} web addresses at once.")
    if sum(file.size or 0 for file in files) + sum(len(text.encode()) for text in texts) > MAX_BYTES:
        raise HTTPException(413, f"Add at most {MAX_BYTES // 1024 // 1024} MB at once.")
    deadline = monotonic() + TAKE_IN_SECONDS

    taken, data = [], {}
    for file in files:
        name = "".join(c for c in PureWindowsPath(file.filename or "").name if c.isprintable())[:200] or "File"
        content = file.file.read(MAX_BYTES + 1)
        taken.append(_Taken(len(taken) + 1, "file", name, hashlib.sha256(content).hexdigest()))
        data[taken[-1].read.id] = content
    for number, text in enumerate(texts, 1):
        content = text.encode("utf-8", errors="replace")
        taken.append(_Taken(len(taken) + 1, "paste", f"Pasted text {number}", hashlib.sha256(content).hexdigest()))
        data[taken[-1].read.id] = content
    for url in urls:
        taken.append(_Taken(len(taken) + 1, "url", _host(url), hashlib.sha256(b"url " + url.strip().encode()).hexdigest()))
        data[taken[-1].read.id] = url
    digest = hashlib.sha256(json.dumps([[one.digest for one in taken], scope]).encode()).hexdigest()
    if same := _being_read(session, principal, membership_id, digest):
        return same

    reader = get_settings().setup_fill_worker_enabled and runtime_resolver.gateway_enabled()
    pages_read = reader and website.model_enabled()
    sites = [one for one in taken if one.read.kind == "url"]
    with ThreadPoolExecutor(max_workers=MAX_URLS, thread_name_prefix="setup-site") as pool:
        until = monotonic() + SITE_SECONDS
        waiting = [pool.submit(_open_site, one, data[one.read.id], scope, until, pages_read) for one in sites]
        with read_by(deadline):
            for one in taken:
                if one.read.kind != "url":
                    _open_text(one, data.pop(one.read.id), scope, deadline, reader)
        for result in waiting:
            result.result()
    windows = _windows(taken)
    reads = len(windows) + len(suggest.kinds(_readable(taken))) if windows else 0
    if windows:
        try:
            left = jobs.reads_left(session, principal)
        except HTTPException as exc:
            # Without a plan, what needs no assistant still works.
            if not any(one.found or one.logo for one in taken):
                raise
            for one in taken:
                if one.model:
                    _without_model(one, exc.detail["message"])
            windows, reads = [], 0
        else:
            if same := _being_read(session, principal, membership_id, digest):
                return same  # sent twice: the lock made this one wait for the other's row
            if reads > left:
                raise _no_room(left - (reads - len(windows)))
    if all(one.read.state == "failed" for one in taken):
        reasons = [{"name": one.read.name, "message": one.read.message} for one in taken]
        said = " ".join(f"{one['name']}: {one['message']}" for one in reasons)
        raise HTTPException(422, {"code": "nothing_read", "message": said if len(reasons) == 1
                                  else "None of this could be read. " + said, "sources": reasons})

    row = jobs.create(session, principal, membership_id, path="batch", source_kind=taken[0].read.kind,
                      source_name=taken[0].read.name if len(taken) == 1 else f"{len(taken)} sources", sha256=digest,
                      chars=sum(len(one.text) for one in taken), scope=scope, status="queued" if windows else "running",
                      source_text=json.dumps([{"id": one.read.id, "kind": one.read.kind, "text": one.text}
                                              for one in taken if one.model]) if windows else None)
    logo = next((one for one in taken if one.logo), None)
    if logo:
        row.attachment = base64.b64decode(logo.logo["png"], validate=True)
        row.attachment_type = "image/png"
    row.warnings = list(dict.fromkeys(warning for one in taken for warning in one.warnings))
    row.result_json = {
        "sources": [one.read.model_dump(mode="json") for one in taken], "sections": [], "reads": reads,
        "about": {str(one.read.id): {"domain": one.domain, "structured": one.structured, "business": one.names, "mentions": []}
                  for one in taken},
        "work": {"windows": windows, "done": [], "found": [item.model_dump(mode="json") for one in taken for item in one.found],
                 "known": _known(session, principal), "site": {str(one.read.id): one.site for one in taken if one.site},
                 "logo": logo and {"from": logo.read.id, **{key: logo.logo.get(key) for key in ("preview", "light", "source")}},
                 "spent": 0}}
    if not windows:
        _finish(session, row, {})
    return row


def latest(session) -> SetupFill | None:
    """The member's newest batch that did not fail. A finished one too, so that what was set up can be seen again."""
    query = select(SetupFill).where(SetupFill.path == "batch", SetupFill.status != "failed",
                                    SetupFill.membership_id == session.info.get("membership_id"))
    return session.exec(query.order_by(SetupFill.created_at.desc(), SetupFill.id.desc()).limit(1)).first()


def _being_read(session, principal, membership_id, digest):
    return session.exec(select(SetupFill).where(
        SetupFill.organization_id == principal.organization_id, SetupFill.membership_id == membership_id,
        SetupFill.path == "batch", SetupFill.source_sha256 == digest, SetupFill.status.in_(_OPEN)).limit(1)).first()


def _no_room(windows):
    if windows < 1:
        return HTTPException(429, {"code": "setup_fill_limit", "message":
            "You have used today's file reads. Try again tomorrow, or paste a reply from your own AI."})
    return HTTPException(429, {"code": "setup_fill_limit", "message": (
        f"This is more than we can read today. There is room for about {windows * extractor.WINDOW:,} more characters. "
        "Remove something, or try again tomorrow.")})


def _known(session, principal):
    """Who the business and its owner are. The worker has no signed-in person to ask."""
    person, signer = principal.person, get_org_settings(session, principal.organization_id).identity.signature
    people = [getattr(person, "display_name", None), getattr(person, "email", None), signer and signer.name, signer and signer.email]
    return {"business": list(decide.business_names(session, principal.organization_id)),
            "people": [value for value in dict.fromkeys(people) if value and value.strip()],
            "email": getattr(person, "email", None)}


def _sentence(exc):
    return exc.detail["message"] if isinstance(exc.detail, dict) else exc.detail


def _open_text(one, data, scope, deadline, reader):
    """A file or a pasted text: its text, and its findings when it is an answer in our format or our CSV."""
    pasted = one.read.kind == "paste"
    if monotonic() >= deadline:
        return one.fail(TOO_LONG)
    try:
        text, _, _ = sources.text_of("paste.txt" if pasted else one.read.name, data)
        one.text = text = import_service.strip_nul_bytes(text)
        if not text.strip():
            return one.fail(NO_TEXT)
        csv = parse.has_csv_header(text)
        document, _ = (parse.parse_csv if csv else parse.parse_reply)(text.encode("utf-8"))
    except ParserBusy:
        return one.fail(TOO_LONG)
    except HTTPException as exc:
        if isinstance(exc.detail, dict) and exc.detail.get("code") == "no_structured_reply":
            if not reader:
                return one.fail(jobs.NO_READER)
            if not extractor.groups(scope):
                return one.fail("The assistant can't read this section from a document. Paste a reply from your own AI.")
            one.model = True
            return None
        # A child stopped at the deadline says that the file is too complex, which it may not be.
        return one.fail(TOO_LONG if monotonic() >= deadline else _sentence(exc))
    one.structured, one.read.from_ai = not csv and not pasted, not csv
    one.read.ours = csv or pasted
    one.names = _names_of(document)
    one.found = [item for item in _of_document(document, one.read.id) if _in_scope(item, scope)]
    if not one.found:
        return one.fail("This reply has no setup sections in the selected scope.")
    one.read.state = "read"
    return None


def _host(url):
    try:
        return urlsplit(website._typed(url)).hostname or "Web address"
    except ValueError:
        return "Web address"


def _open_site(one, url, scope, deadline, pages_read):
    """A web address: company details without the assistant, and its text for the assistant. Runs in its own thread."""
    inline = any(item.id == website.IDENTITY for name in scope for item in for_scope(name))
    warnings = []
    try:
        address = website._typed(url)
        if not get_settings().setup_fill_website_enabled:
            raise ValueError(website.UNAVAILABLE)
        host, (values, evidence, originals, logo, text, found) = website.open_site(address, deadline, inline, warnings)
    except ValueError as exc:
        return one.fail(website._advice(str(exc), scope))
    except ParserBusy:
        return one.fail(TOO_LONG)
    except Exception:  # noqa: BLE001 -- one bad site must not lose the other sources, and its details are never logged
        return one.fail(UNREADABLE)
    one.domain, one.read.name = host, host
    one.warnings = [website._advice(warning, scope, finished=True) for warning in warnings]
    one.model = bool(pages_read and text.strip() and _groups(scope, True))
    if inline and (values.keys() - {"website"} or logo):
        one.names = [values[key] for key in screen.BUSINESS_NAMES if values.get(key)]
        for key, value in values.items():
            confidence, ticked = website.TRUST.get(found.get(key), website.GUESS)
            said = website.FOUND.get(found.get(key), "") + evidence[key]
            one.found.append(Finding(path=_COMPANY + key, value=value, source_ids=[one.read.id], confidence=confidence,
                                     evidence=said, **({} if ticked else {"origin": "guess", "note": said, "hold": "guess"})))
        one.site = {"originals": originals} if originals else None
        one.logo = logo or None
    if not one.found and not one.model:
        return one.fail(website._advice(website.SHORT, scope))
    if one.model:
        one.text = text
    else:
        one.read.state = "read"
        if text.strip() and _groups(scope, True):
            one.read.state, one.read.message = "partly", IDENTITY_ONLY
    return None


def _without_model(one, message):
    one.model, one.text = False, ""
    if one.found or one.logo:
        one.read.state, one.read.message = "partly", message
    else:
        one.fail(message)


def _names_of(document):
    """The business names an answer in our format gives."""
    business = document.get("business")
    identity = business.get("identity") if isinstance(business, dict) else None
    return [identity[key] for key in screen.BUSINESS_NAMES
            if isinstance(identity, dict) and isinstance(identity.get(key), str) and identity[key].strip()]


def _of_document(document, number):
    """An answer in our format as findings. It has no quotes, so nothing is checked: whoever supplied it is trusted or not."""
    for section in SECTIONS.values():
        step = document.get(section.step)
        value = step.get(section.key) if isinstance(step, dict) else None
        if value is None:
            continue
        parts = ([(section.id, item) for item in value] if isinstance(value, list) and isinstance(section.example, list)
                 else [(f"{section.id}.{key}", item) for key, item in value.items()]
                 if isinstance(value, dict) and isinstance(section.example, dict) else [(section.id, value)])
        for path, item in parts:
            if item is not None:
                yield Finding(path=path, value=item, source_ids=[number], confidence="provided")


def _section_of(path):
    return next(item for item in SECTIONS.values() if path == item.id or path.startswith(item.id + "."))


def _in_scope(finding, scope):
    return any(item.id == _section_of(finding.path).id for name in scope for item in for_scope(name))


# ---- what the assistant reads ----

def _groups(scope, page):
    """The sections of each call. A page's text is never asked for company details: that would bring back as stated
    what the website reader marked as a guess."""
    groups = extractor.groups(scope)
    if page:
        groups = [tuple(key for key in group if key != website.IDENTITY) for group in groups]
    return [group for group in groups if group]


def _readable(taken):
    return [{"id": one.read.id, "kind": one.read.kind, "text": one.text} for one in taken if one.model]


def _windows(taken):
    """Cut what goes to the assistant to its limits, in the order added, and lay it end to end in windows. Pages have
    windows of their own, so a page cannot affect how the person's own material is read."""
    left = MAX_CHARS
    for one in taken:
        if not one.model:
            continue
        room = min(extractor.MAX_SOURCE, left)
        if not room:
            _without_model(one, NOT_REACHED)
            continue
        if len(one.text) > room:
            one.read.state, one.read.message = "partly", f"Only the first {room:,} characters were read."
            one.text = one.text[:room]
        left -= len(one.text)
    result = []
    for page in (False, True):
        room = 0
        for one in taken:
            if not one.model or (one.read.kind == "url") != page:
                continue
            at = 0
            while True:
                if room <= 2 * extractor._OVERLAP:  # too little for a part that starts with the overlap
                    result.append({"page": page, "parts": []})
                    room = extractor.WINDOW
                end = min(at + room, len(one.text))
                result[-1]["parts"].append([one.read.id, at, end])
                room -= end - at
                if end == len(one.text):
                    break
                at = end - extractor._OVERLAP
    return result


def _call(binding, group, parts, profile, deadline):
    """One call, in a pool thread. After the deadline none starts. A reply that is not valid is asked for once more, so
    each of the two gets half of the time left."""
    limit = min(get_settings().setup_fill_call_timeout_seconds, (deadline - monotonic()) / 2)
    if limit < 1:
        raise TimeoutError
    with runtime_resolver.bound(binding):
        return extractor.read_window(group, parts, profile, limit)


def _save(session, row, *, work, **more):
    row.result_json = {**row.result_json, **more, "work": work}
    row.updated_at = datetime.now(UTC)
    session.commit()


def read(session, row, failure):
    """Read what is not read yet, one call per window and group of sections, then combine and finish. The worker calls
    it, inside the member's runtime binding. Only this thread touches the session."""
    began = monotonic()
    work = dict(row.result_json["work"])
    spent, deadline = work["spent"], began + READ_SECONDS - work["spent"]
    texts = {item["id"]: item for item in json.loads(row.source_text)}
    profile = llm_roles.profile_for("setup", session=session)
    if profile != "setup-extractor":
        raise ValueError("Unexpected extraction profile")
    tasks = {(at, number): (group, {key: texts[key]["text"][start:end] for key, start, end in window["parts"]})
             for at, window in enumerate(work["windows"]) for number, group in enumerate(_groups(row.scope, window["page"]))}
    done, troubled = {tuple(key) for key in work["done"]}, {}
    states = {item["id"]: dict(item) for item in row.result_json["sources"]}
    session.commit()
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="setup-window") as pool:
        binding = runtime_resolver.current_binding()
        pending = {pool.submit(_call, binding, *tasks[key], profile, deadline): key for key in tasks if key not in done}
        for result in as_completed(pending):
            key = pending.pop(result)
            try:
                found = result.result()
            except Exception:  # noqa: BLE001 -- errors can hold the source text: never log or store their details
                late = monotonic() >= deadline - 2
                troubled.update(dict.fromkeys(tasks[key][1], OUT_OF_TIME if late else PART_FAILED))
            else:
                done.add(key)
                work["found"] = [*work["found"], *(item.model_dump(mode="json") for item in found)]
            open_sources = {source for other in pending.values() for source in tasks[other][1]}
            for source, state in states.items():
                if state["state"] == "waiting" and source in texts and source not in open_sources and source not in troubled:
                    state["state"] = "read"
            work = {**work, "done": sorted(map(list, done)), "spent": spent + monotonic() - began}
            _save(session, row, work=work, sources=list(states.values()))
    if tasks and not done and not work["found"] and not work["logo"]:
        jobs.fail(session, row, failure)
        return
    for source, message in troubled.items():
        read_some = any(source in tasks[key][1] for key in done) or any(source in item["source_ids"] for item in work["found"])
        states[source].update(state="partly" if read_some else "failed", message=message)
    row.result_json = {**row.result_json, "sources": list(states.values())}
    _finish(session, row, texts, profile=profile if done else None, deadline=deadline)


# ---- putting it together ----

def _finish(session, row, texts, *, profile=None, deadline=None):
    """Check what was found against its sources, combine it, add suggestions, and complete the row."""
    stored, warnings = row.result_json, list(row.warnings)
    work, known = stored["work"], stored["work"]["known"]
    plain = {key: item["text"] for key, item in texts.items()}
    clients = set()
    found = [Finding.model_validate(item) for item in work["found"]]
    found = [*(one for one in found if _by_site(one, stored)),
             *grounding.verify([one for one in found if not _by_site(one, stored)], plain, clients)]
    found = [kept for one in found if (kept := extractor.address_only(one, warnings)
                                       if one.path == _COMPANY + "address_lines" and isinstance(one.value, list) else one)]
    about = _about(stored, found, known, plain)
    every = [SourceRead.model_validate(item) for item in stored["sources"]]
    whose = screen.Whose(business=tuple(known["business"]), people=tuple(known["people"]), email=known["email"], about=about)
    combined = combine.combine(found, ours={one.id for one in every if whose.ours(one)}, dropped=clients)
    settings, version = review_snapshot(session, row.organization_id)
    services, contracts = jobs.saved(session, row.organization_id, {"services": 1, "contracts": 1})
    if profile:
        guesses, warning = suggest.suggest(combined, list(texts.values()), profile=profile, scope=row.scope, settings=settings,
                                           offerings=[item.name for item in services], blocked=sorted(clients), deadline=deadline)
        combined += guesses
        if warning:
            warnings.append(warning)
    sections = _review(combined, row.scope, settings, services, contracts, warnings, work["site"])
    if work["logo"]:
        _add_logo(sections, work["logo"], settings, version)
    row.result_json = {**stored, "about": about, "near": _near(found, known, plain, about), "clients": sorted(clients)}
    jobs.complete(session, row, sections, list(dict.fromkeys(warnings)))


def _by_site(finding, stored):
    """What the website reader found. It has checked it already, and says itself how sure it is."""
    return finding.path.startswith(_COMPANY) and finding.confidence != "provided" and any(
        item["id"] in finding.source_ids and item["kind"] == "url" for item in stored["sources"])


def _about(stored, found, known, plain):
    about = {key: dict(value) for key, value in stored["about"].items()}
    for one in found:
        if one.path.removeprefix(_COMPANY) in screen.BUSINESS_NAMES and one.origin == "stated" and isinstance(one.value, str):
            for source in one.source_ids:
                names = about[str(source)]["business"]
                about[str(source)]["business"] = list(dict.fromkeys([*names, one.value]))
    names = dict.fromkeys([*known["business"], *(name for item in about.values() for name in item["business"]),
                           *(name for name in known["people"] if "@" not in name)])
    for source, text in plain.items():
        about[str(source)]["mentions"] = [name for name in names if diff.names_client(name, text)]
    return about


def _around(quote, text):
    """The text within NEAR characters of a quote, or nothing when the quote is not there."""
    match = re.search(r"\s+".join(map(re.escape, quote.split())), text, re.IGNORECASE) if quote and quote.strip() else None
    if match:
        return text[max(0, match.start() - NEAR):match.end() + NEAR]
    text, quote = grounding.normalize(text), grounding.normalize(quote or "")
    at = text.find(quote) if quote else -1
    return text[max(0, at - NEAR):at + len(quote) + NEAR] if at >= 0 else ""


def _near(found, known, plain, about):
    """The names beside each detail of the company and the signer. decide.py asks them whose detail it is."""
    companies = dict.fromkeys([*known["business"], *(name for item in about.values() for name in item["business"])])
    signers = [one for one in found if one.path == _PERSON + "full_name" and isinstance(one.value, str)]
    people = dict.fromkeys([*known["people"], *(one.value for one in signers)])
    result = {}
    for one in found:
        person = one.path.startswith(_PERSON)
        if not person and not one.path.startswith(_COMPANY):
            continue
        for source in one.source_ids:
            if source in plain:
                beside = _around(one.evidence, plain[source])
                names = [name for name in (people if person else companies)
                         if (name.casefold() in beside.casefold() if "@" in name else diff.names_client(name, beside))]
                if person:
                    named = [match[1] for match in _LABELED.finditer(beside)]
                    named += [f"{match[1]} {match[2]}" for match in _MAILBOX.finditer(beside)]
                    names += [name for name in named if not any(diff.names_client(company, name) for company in companies)]
            else:  # an answer in our format is about one business and one person
                names = ([other.value for other in signers if source in other.source_ids] if person
                         else about[str(source)]["business"])
            result.setdefault(one.path, []).append({"source_id": source, "value": one.value, "names": list(dict.fromkeys(names))})
    return result


def _unusable(section, key, value, settings):
    """Why one part of a section cannot be used, looked at by itself, or None."""
    part = {key: value} if key else [value]
    issues = targets.validate_against({"format": SETUP_FORMAT, "version": SETUP_VERSION, section.step: {section.key: part}},
                                      settings).get(section.id)
    return issues and targets.together(issues.problems)


def _review(combined, scope, settings, services, contracts, warnings, site):
    """The combined findings as the sections of a review, through the same checks as a pasted answer."""
    document, by_path, places, refused = {"format": SETUP_FORMAT, "version": SETUP_VERSION}, {}, {}, []
    for at, one in enumerate(combined):
        if not _in_scope(one, scope):
            continue
        section = _section_of(one.path)
        key = one.path[len(section.id) + 1:] or None
        items = key is None and isinstance(section.example, list)
        # One value that cannot be used must not take its neighbors with it. Services and the like are checked one by one.
        if (key or items and section.id not in ("services.offerings", "experience.past_performance", "contracts.library")) and (
                why := _unusable(section, key, one.value, settings)):
            refused.append((section, key, one, why))
            continue
        step = document.setdefault(section.step, {})
        if items:
            path = f"{section.id}[{len(step.setdefault(section.key, []))}]"
            step[section.key].append(one.value)
        elif key is None:
            path, step[section.key] = section.id, one.value
        else:
            path = one.path
            if step.setdefault(section.key, {}).setdefault(key, one.value) is not one.value:
                continue  # answered already
        by_path[path], places[at] = one, path
    sections = diff.propose(document, scope, settings, services, contracts, warnings=warnings,
                            limits={"services.offerings": MAX_SERVICES})
    for section, key, one, why in refused:
        group = next((item for item in sections if item.id == section.id), None)
        if group is None:
            group = SetupSectionRead(id=section.id, step=section.step, title=section.title, state="invalid")
            sections.append(group)
        path = one.path if key else f"{section.id}[{sum(field.path.startswith(section.id + '[') for field in group.fields) + 500}]"
        label = targets.label(section, key) if key else ITEMS[section.id][0]
        group.fields.append(SetupFieldRead(path=path, label=label, status="invalid", confidence="provided",
                                           proposed=diff._cut(one.value), invalid_reason=why))
        by_path[path] = one
    sections.sort(key=lambda item: list(SECTIONS).index(item.id))
    for section in sections:
        for field in section.fields:
            one = by_path.get(field.path)
            if one is None:  # the parts of a section do not fit together
                parts = [item for item in combined if _section_of(item.path).id == section.id]
                field.source_ids = sorted({key for item in parts for key in item.source_ids})
                continue
            field.confidence, field.evidence, field.origin, field.hold = one.confidence, one.evidence, one.origin, one.hold
            field.source_ids, field.basis, field.options = one.source_ids, one.basis, one.options
            field.similar = [places[other] for other in one.similar if other in places]
            field.note = " ".join(dict.fromkeys(filter(None, (field.note, one.note)))) or None
            field.default_accept = field.default_accept and one.origin == "stated"
            if field.path == _COMPANY + "colors":
                field.original = next((site[str(key)]["originals"] for key in one.source_ids if str(key) in site), None)
    return sections


def _add_logo(sections, logo, settings, version):
    field, sure = website.logo_field(logo, settings, version)
    field.source_ids = [logo["from"]]
    if not sure:
        field.origin, field.hold, field.note, field.default_accept = "guess", "guess", field.evidence, False
    group = next((item for item in sections if item.id == website.IDENTITY), None)
    if group is None:
        section = SECTIONS[website.IDENTITY]
        group = SetupSectionRead(id=section.id, step=section.step, title=section.title, state="ready")
        sections.append(group)
        sections.sort(key=lambda item: list(SECTIONS).index(item.id))
    group.fields.append(field)
