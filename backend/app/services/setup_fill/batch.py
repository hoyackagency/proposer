"""Several sources read as one job (path "batch").

What `result_json` of a batch row holds. Every write merges into it and assigns a new dictionary.
- sources: a SourceRead each. `ours` is True from the start for pasted text and for a CSV with our headers.
- sections: the combined findings as SetupSectionRead, filled when the read ends. `hold` is what is known then.
- reads: how many model reads the row counts as.
- decisions: {path: {"state", "automatic", "at", and whatever decide.py keeps to undo}}. "source:2" is a path too.
  Only decide.py writes it. jobs.read puts the three named keys on the field with that path.
- quotes: {path of a price table: {"prices": what a yes put on quotes, [] after a no, "key": its service, "made": what
  taking that back needs}}. A saved decision with "quote" says what it is to be (decide.py).
- about: what decide.py needs once the texts are gone, per source id as a string:
  {"2": {"domain": host of a web address or None, "structured": a block found in an uploaded file,
         "business": [business and legal names the source gives],
         "written_to": {each business name of the read: whether the text is written to it},
         "headed": {the same names: whether the text is a paper headed with it and written to nobody}, "others": [names in
         its text of persons and firms that were not known to be ours
         (strangers.py)], "signed": whether it holds our mail domain, our saved address or our signer,
         "digest": tells the same source again in a later read, "warnings": those of `row.warnings` it caused,
         "given": whether it was given to fill in the setup (fill_in)}}.
  Known names are the workspace, the saved company and signer, the owner, and every business name in the read.
- near: {path: [{"source_id", "value", "names": [names of businesses, or of people, within 500 characters]}]} for the
  fields of business.identity and account.person, one entry for each place where the value stands in a source. A labeled
  sender or a mail domain that is not known to be the business's counts as the name of another business.
- clients: every name of a client that a source gave, whatever was answered to it. No other text may hold them unasked.
- said: {path of a service or project: {"by": what each source says of it, "whole": all of it together, "made": the paths of
  the details that were taken out of it}}. Not there when it is not known, or in a read from before (decide.py).
- again: {path of a service or project one of whose files got a no: {"off": the undo of its service
  that was switched off, "later": its details that are asked after a yes to it}}. Only a yes of a person saves it (decide.py).
- fill_in: the sources were given to fill in the setup, so nearly all of it is saved with no question (by_itself.py). What it
  carries on from a read that was not keeps its question.
- out: the person took out everything that the read had filled in. Nothing of it is saved again without a yes (decide.py),
  and the next read does not carry it on.
- chat: "message" when it was said in the chat, "words" when it is a plain statement of the owner (carry.py).
- own: the ids of the sources of this read, when it carries an earlier one on.
- moved: on an earlier read, the id of the one that carries it on (carry.py). It takes no more decisions.
- work: only while the read runs, removed with the source text (jobs._finish).
  {"windows": [{"page": bool, "parts": [[source id, start, end]]}], "done": [[window, group]] read so far, "found": the
  Findings so far, "known": {"business", "people", "email", "address"}, "site": {source id: {"originals": the colors
  as the site gives them}}, "logo": of one site, "asker": who asked for the read, for what is saved after it, "spent": seconds of reading so far, "started": how much was
  done when the worker last began, "last": True when it may only finish with what is there}.
"""
import base64
import hashlib
import json
import logging
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import PureWindowsPath
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlmodel import select

from app.core import auth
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
    carry,
    combine,
    decide,
    diff,
    extractor,
    facts,
    grounding,
    heading,
    jobs,
    kinds,
    parse,
    people,
    price_lines,
    retention,
    screen,
    sources,
    strangers,
    suggest,
    targets,
    website,
    zero,
)
from app.services.setup_fill.sections import ITEMS, SECTIONS, for_scope
from app.services.setup_fill.visible import visible
from app.services.upload_guard import ParserBusy, read_by

LOG = logging.getLogger(__name__)

ENABLED = True  # what /setup/schema reports. True once start and the decide functions work.
MAX_ITEMS = 10  # files and pasted texts together
MAX_URLS = 3
MAX_BYTES = 25 * 1024 * 1024  # the whole request
MAX_CHARS = 240_000  # read by the model, all sources together
MAX_SERVICES = 60
TAKE_IN_SECONDS = 90  # the web server waits 120 for this route
SITE_SECONDS = 25  # all web addresses together
READ_SECONDS = 20 * 60  # the worker reads one row at a time for every workspace
NEAR = 500  # characters on each side of a value
MAX_PLACES = 100  # looked at for one value in one source
CARRY = timedelta(days=1)  # what an earlier read set up stays on the page this long, and longer while it has open questions

_REST = "If something is missing, paste that part as text."  # what a person can do about it, the same for every reason
TOO_LONG = "It took too long to open. Add it again without the other sources, or paste the text instead."
OUT_OF_TIME = f"The time was up before we were through. {_REST}"
PART_FAILED = f"A part of it did not go through. {_REST}"
NO_TEXT = "We found no text in this file. If it is a scan, paste the text instead."
UNREADABLE = "We could not read this one. Try again, or paste the text instead."
NOT_USED = "We could not use what it says. Add it again without the other sources."
NOT_REACHED = f"We read up to {MAX_CHARS:,} characters at once, and the sources before it used them. Add it again without the others."
IDENTITY_ONLY = "Only your company details could be read from this site."
REFUSED = decide.REFUSED
_COMPANY, _PERSON = "business.identity.", "account.person."
_STAND_IN = "Name Surname"  # a signer's other details are checked beside a name, whether or not one was found
_OPEN = ("queued", "waiting", "running")
# Beside a signer's detail, someone who is named only by a label or by their email address is still someone else.
_LABELED = re.compile(r"\b(?i:attn|attention|contact|dear|prepared for|signed by|cc|name)\b\s*[:,-]?\s*"
                      r"([A-Z][\w'\u2019-]+(?: [A-Z][\w'\u2019.-]*){1,2})")
_MAILBOX = re.compile(r"\b([^\W\d_]{2,})[._-]([^\W\d_]{2,})@", re.IGNORECASE)
# Beside a company detail, a business that is named only by a label or by its mail domain is still another business.
_PARTY = re.compile(r"(?m)\b(?i:from|sender|sent by|on behalf of|company|client|customer|vendor|supplier|provider|contractor|"
                    r"bill to|(?:prepared|submitted|issued) (?:by|for))[ \t]*:[ \t]*"
                    r"([A-Z0-9][\w&'\u2019.-]*(?:[ \t]+[A-Z0-9&][\w&'\u2019.-]*){0,4})")
_SIGNED = re.compile(r"(?m)\b(?i:regards|best wishes|sincerely|yours truly|yours faithfully|thank you|thanks)[ \t]*[,.!]?[ \t]*"
                     r"\n\s*((?:[^\n]{2,60}(?:\n|\Z)){1,3})")
_MAIL_DOMAIN = re.compile(r"@([\w-]+(?:\.[\w-]+)+)")
_CALLED = frozenset(("dear", "attn", "attention", "hi", "hello", "ask", "asks", "asking"))
_TO = _CALLED | {"to", "for"}
_BETWEEN = frozenset(("the", "our", "all", "everyone", "team", "friends", "people", "staff", "colleagues", "at", "of"))  # "Dear friends at Acme"
_SENT = frozenset(("addressed", "prepared", "submitted", "sent", "written", "request", "quote", "quotation", "estimate", "invoice",
                   "bill", "letter", "message", "proposal"))  # to or for
# A line that opens with "To", or a label. A line that goes on with a small "to" is the middle of a sentence.
_LABEL = re.compile(r"(?m)^[^\S\n]*T[Oo]\b([^\n]{0,200})|\b(?i:to|for|client|customer|recipient)[^\S\n]*:([^\n]{0,200})")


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

def start(session, principal, membership_id, *, files, texts, urls, scope, fill_in=False, chat=None) -> SetupFill:
    """Take in every source and queue or finish one row. The route commits. files are UploadFile. `fill_in`: the web
    addresses are the business's own, and what is found is saved when the read ends (by_itself.py)."""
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
        taken.append(_Taken(len(taken) + 1, "url", _host(url), hashlib.sha256(b"url " + url.strip().rstrip("/").encode()).hexdigest()))
        taken[-1].read.ours = fill_in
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
    known = _known(session, principal)
    about = {str(one.read.id): {"domain": one.domain, "structured": one.structured, "business": one.names,
                                "digest": one.digest, "warnings": one.warnings, "given": fill_in} for one in taken}
    # One logo is kept: that of a site known to be ours, or else the first.
    whose = screen.Whose(business=tuple(known["business"]), email=known["email"], about=about)
    logo = min((one for one in taken if one.logo), key=lambda one: not whose.ours(one.read), default=None)
    if logo:
        row.attachment = base64.b64decode(logo.logo["png"], validate=True)
        row.attachment_type = "image/png"
    row.warnings = list(dict.fromkeys(warning for one in taken for warning in one.warnings))
    row.result_json = {
        "sources": [one.read.model_dump(mode="json") for one in taken], "reads": reads,
        "sections": _first_look(session, principal, [item for one in sites for item in one.found], scope, row.warnings)
        if fill_in and windows else [],
        "about": about, **({"fill_in": True} if fill_in else {}), **({"chat": chat} if chat else {}),
        "work": {"windows": windows, "done": [], "found": [item.model_dump(mode="json") for one in taken for item in one.found],
                 "known": known, "site": {str(one.read.id): one.site for one in taken if one.site},
                 "logo": logo and {"from": logo.read.id, **{key: logo.logo.get(key) for key in ("preview", "light", "source")}},
                 "asker": _asker(principal), "spent": 0}}
    if not windows:
        _finish(session, row, {})
        _fill_in(session, row, principal)
    return row


def _asker(principal):
    """Who asked for the read, for what is saved after it. The worker has no signed-in person."""
    person = principal.person
    return {"slug": getattr(principal, "organization_slug", None), "person": person and {
        "person_id": str(person.person_id), "display_name": person.display_name, "email": getattr(person, "email", None)}}


def _still_owner(session, row):
    """The read took a while. Only an owner sets up a workspace, also when it is saved for them."""
    session.commit()  # the read is kept whatever this says
    try:
        member = auth.resolve_membership(session, row.organization_id, membership_id=row.membership_id)
    except Exception as exc:  # noqa: BLE001 -- the page saves it when it is opened by an owner
        session.rollback()
        LOG.warning("Who asked for a setup read could not be checked (%s).", type(exc).__name__)
        return False
    return member is not None and member.role == "owner"


def _first_look(session, principal, found, scope, warnings):
    """What the website itself says of the company, known before the assistant has read a word. Only shown, while it reads:
    the review at the end takes its place, and saves."""
    try:
        settings, _ = review_snapshot(session, principal.organization_id)
        combined, _ = _combine(found, {key for one in found for key in one.source_ids}, set())
        return [one.model_dump(mode="json") for one in _review(combined, [], scope, settings, [], [], list(warnings), {}, {})]
    except Exception as exc:  # noqa: BLE001 -- the read goes on without it
        LOG.warning("The first look at a website could not be shown (%s).", type(exc).__name__)
        return []


def _fill_in(session, row, principal):
    """Save what was found, so that it is there also when nobody looks on. The read is kept whatever happens here: the
    page asks for the same once more when it is opened."""
    if not row.result_json.get("fill_in"):
        return
    session.commit()
    try:
        decide.save_stated(session, row, principal, own=bool(row.result_json.get("chat")))
    except Exception as exc:  # noqa: BLE001 -- its text can hold what the sources say
        LOG.warning("What a setup read found was not filled in (%s).", type(exc).__name__)


_NEWEST = SetupFill.created_at.desc(), SetupFill.id.desc()


def latest(session) -> SetupFill | None:
    """The member's batch that is being read, or else the one that ended last: it carries the earlier ones on."""
    query = select(SetupFill).where(SetupFill.path == "batch", SetupFill.membership_id == session.info.get("membership_id"))
    return (session.exec(query.where(SetupFill.status.in_(_OPEN)).order_by(*_NEWEST).limit(1)).first()
            or last_read(session))


def last_read(session) -> SetupFill | None:
    """The member's batch that ended last, also while a newer one is being read. What waits for an answer is in it."""
    return session.exec(select(SetupFill).where(
        SetupFill.path == "batch", SetupFill.membership_id == session.info.get("membership_id"),
        SetupFill.status == "completed").order_by(SetupFill.finished_at.desc(), *_NEWEST).limit(1)).first()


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
    person, identity = principal.person, get_org_settings(session, principal.organization_id).identity
    signer = identity.signature
    people = [getattr(person, "display_name", None), getattr(person, "email", None), signer and signer.name, signer and signer.email]
    return {"business": list(decide.business_names(session, principal.organization_id)),
            "people": [value for value in dict.fromkeys(people) if value and value.strip()],
            "email": getattr(person, "email", None), "address": list(identity.address_lines)}


def _sentence(exc):
    return exc.detail["message"] if isinstance(exc.detail, dict) else exc.detail


def _open_text(one, data, scope, deadline, reader):
    """A file or a pasted text: its text, and its findings when it is an answer in our format or our CSV."""
    pasted = one.read.kind == "paste"
    if monotonic() >= deadline:
        return one.fail(TOO_LONG)
    try:
        text, _, _ = sources.text_of("paste.txt" if pasted else one.read.name, data)
        one.text = text = visible(import_service.strip_nul_bytes(text))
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
    document = visible(document)  # JSON can spell out a character that is not in the text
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
    values, text = visible(values), visible(text)
    if website.SHORT in warnings:  # said on the source itself, so that it is clear which site it is about
        one.read.message = website._advice(website.SHORT, scope, finished=True)
    one.warnings = [website._advice(warning, scope, finished=True) for warning in warnings if warning != website.SHORT]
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
        one.read.state = "partly" if one.read.message else "read"
        if text.strip() and _groups(scope, True):
            one.read.state, one.read.message = "partly", one.read.message or IDENTITY_ONLY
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


def _mostly_read(site, tasks, done):
    """Whether the assistant read the start of a website, which is its main pages, for its services and most other things.
    Then nobody has to hear of a later page or one more look at it that did not go through: what is missing shows."""
    started = {}  # group of sections: whether the first window with this site was read
    for (at, number), (group, parts) in sorted(tasks.items()):
        if site in parts and group not in started:
            started[group] = (at, number) in done
    services = [ok for group, ok in started.items() if "services.offerings" in group]
    return bool(started) and all(services) and 2 * sum(started.values()) >= len(started)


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
    work["started"] = len(done)
    row.result_json = {**row.result_json, "work": work}
    if work.get("last"):  # the worker stopped here more than once: end with what there is
        troubled.update((source, PART_FAILED) for key in tasks if key not in done for source in tasks[key][1])
        for source, state in states.items():
            if state["state"] == "waiting" and source not in troubled:
                state["state"] = "partly" if state["message"] else "read"
        tasks = {key: task for key, task in tasks.items() if key in done}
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
                    state["state"] = "partly" if state["message"] else "read"
            work = {**work, "done": sorted(map(list, done)), "spent": spent + monotonic() - began}
            _save(session, row, work=work, sources=list(states.values()))
    if not done and not work["found"] and not work["logo"]:
        jobs.fail(session, row, failure)
        return
    for source, message in troubled.items():
        if states[source]["kind"] == "url" and _mostly_read(source, tasks, done):
            states[source]["state"] = "partly" if states[source]["message"] else "read"
            continue
        read_some = any(source in tasks[key][1] for key in done) or any(source in item["source_ids"] for item in work["found"])
        states[source].update(state="partly" if read_some else "failed", message=message)
    row.result_json = {**row.result_json, "sources": list(states.values())}
    _finish(session, row, texts, profile=profile if done and not work.get("last") else None, deadline=deadline)
    asker = work.get("asker") or {}
    if row.result_json.get("fill_in") and not _still_owner(session, row):
        return
    _fill_in(session, row, SimpleNamespace(organization_id=row.organization_id, organization_slug=asker.get("slug"),
                                           person=asker.get("person") and SimpleNamespace(**asker["person"])))


# ---- putting it together ----

def _finish(session, row, texts, *, profile=None, deadline=None):
    """Check what was found against its sources, combine it, add suggestions, complete the row, and carry on what the
    member's last read left open."""
    stored, warnings = row.result_json, list(row.warnings)
    work, known = stored["work"], stored["work"]["known"]
    plain = {key: item["text"] for key, item in texts.items()}
    clients, refused = set(), _refused(session, row)
    found = [_visible(one) for item in work["found"] if (one := _besides(Finding.model_validate(item), refused))]
    malformed = [one for one in found if _malformed(one)]
    found = [one for one in found if not any(one is other for other in malformed)]
    found = [*(one for one in found if _by_site(one, stored)),
             *grounding.verify([one for one in found if not _by_site(one, stored)], plain, clients)]
    found = [kept for one in found if (kept := extractor.address_only(one, warnings)
                                       if one.path == _COMPANY + "address_lines" and isinstance(one.value, list) else one)]
    every = [SourceRead.model_validate(item) for item in stored["sources"]]
    found = zero.only_said(found, every, plain, row.scope)
    for one in every:
        if one.id in refused:
            one.state, one.message, one.ours = "read", REFUSED, False
    read = [one for one in map(Finding.model_validate, work["found"]) if not _by_site(one, stored)]
    kept, persons = people.without([one for one in found if not _by_site(one, stored)], read, plain, known["business"], known["people"])
    found = [one for one in found if _by_site(one, stored)] + kept
    if any(section.id == "services.offerings" for name in row.scope for section in for_scope(name)):
        found, unpriced = price_lines.add(found, read, {key: text for key, text in plain.items() if key not in refused})
        found = price_lines.with_words(found, plain)
        for one in every:
            if one.id in unpriced:
                one.message = " ".join(filter(None, (one.message, price_lines.message(unpriced[one.id]))))
    found, products = _without_products(found, known, plain)
    about = _about(stored, found, known, plain, {key: [*persons.get(key, ()), *products.get(key, ())] for key in plain})
    whose = screen.Whose(business=tuple(known["business"]), people=tuple(known["people"]), email=known["email"], about=about)
    combined, unused = _combine(_legal_names(found, stored, plain), {one.id for one in every if whose.ours(one)}, clients)
    if any(section.id == facts.FACTS for name in row.scope for section in for_scope(name)):
        combined += facts.missed_promises(combined, {key: text for key, text in plain.items() if key not in refused}, screen.Names(
            ours=(*known["business"], *known["people"], *(name for one in every if whose.ours(one) for name in about.get(str(one.id), {}).get("business", ()))),
            clients=tuple(clients), services=tuple(name for key in plain for name in _services_of(found, key))))
    for one in every:
        if one.id in unused:
            one.state, one.message = "failed", NOT_USED
    settings, version = review_snapshot(session, row.organization_id)
    services, contracts = jobs.saved(session, row.organization_id, {"services": 1, "contracts": 1})
    if profile:
        guesses, warning = suggest.suggest(combined, [text for key, text in texts.items() if key not in refused], profile=profile, scope=row.scope, settings=settings,
                                           offerings=[item.name for item in services], blocked=sorted(clients), deadline=deadline)
        combined += zero.only_said(map(_visible, guesses), (), {}, row.scope)
        if warning:
            warnings.append(warning)
    if _refused(session, row, lock=True) != refused:  # answered in the meantime. From here on, an answer waits.
        return _finish(session, row, texts)
    said = {}
    sections = _review(combined, malformed, row.scope, settings, services, contracts, warnings, work["site"], said)
    if work["logo"] and work["logo"]["from"] in refused:
        row.attachment = row.attachment_type = None  # it must not take the place of the picture of the earlier read
    elif work["logo"]:
        _add_logo(sections, work["logo"], settings, version)
    row.result_json = {**stored, "sources": [one.model_dump(mode="json") for one in every], "about": about,
                       "near": _near(found, known, plain, about), "said": said, "clients": sorted(clients.union(
                           name for one in found if one.path == screen.PROJECTS and isinstance(one.value, dict)
                           and isinstance(name := one.value.get("client_name"), str)))}
    jobs.complete(session, row, sections, list(dict.fromkeys(warnings)))
    _carry_on(session, row)


def _ended_before(row):
    return select(SetupFill).where(
        SetupFill.organization_id == row.organization_id, SetupFill.membership_id == row.membership_id,
        SetupFill.path == "batch", SetupFill.status == "completed", SetupFill.id != row.id,
    ).order_by(SetupFill.finished_at.desc(), SetupFill.id.desc()).limit(1).execution_options(populate_existing=True)


def _refused(session, row, lock=False):
    """The ids of the sources that the person has said are not about the business when they were read before. What they
    say is in the earlier read, for the day the person changes their mind."""
    ended = _ended_before(row)
    old = session.exec(ended.with_for_update() if lock else ended).first()  # no lock before the suggestions: they take a while
    if old is None or old.result_json.get("moved"):
        return set()
    no = carry.refused(old.result_json)
    return {int(key) for key, about in row.result_json["about"].items() if about.get("digest") in no}


def _besides(one, refused):
    """A finding without the sources that were refused, or None when no other one gives it."""
    left = [key for key in one.source_ids if key not in refused]
    return one if left == one.source_ids else one.model_copy(update={"source_ids": left}) if left else None


def _carry_on(session, row):
    """The lock makes this wait for a decision on the earlier read, and a later decision find that it has moved."""
    old = session.exec(_ended_before(row).with_for_update()).first()
    if old is None or old.result_json.get("moved"):
        return
    ended = old.finished_at if old.finished_at.tzinfo else old.finished_at.replace(tzinfo=UTC)  # SQLite drops it
    before = old.result_json
    if before.get("out"):  # all of it was taken out: the same words read again are new
        return
    again = carry.read_again(row.result_json, before)
    if not (again or carry.is_open(before) or carry.refused(before) or datetime.now(UTC) - ended < CARRY):
        return
    picture = old.attachment if not retention.expired(old) else None
    decided = retention.LOGO in before.get("decisions", {})
    same = bool(picture) and picture == row.attachment
    try:
        result = carry.merge(row.result_json, before, logo="same" if same else "kept" if picture or decided else None,
                             words=row.result_json.get("chat") == "words")
    except Exception as exc:  # noqa: BLE001 -- what was read now must not be lost. The earlier read stays as it is.
        LOG.warning("An earlier setup read could not be carried on (%s).", type(exc).__name__)
        return
    old_warnings = [text for text in old.warnings if not any(text in before["about"][key].get("warnings", ()) for key in again)]
    row.warnings = list(dict.fromkeys([*row.warnings, *old_warnings]))
    row.result_json = result
    if picture and not row.attachment and not decided:
        row.attachment, row.attachment_type = picture, old.attachment_type
    old.attachment = old.attachment_type = None
    old.result_json = {**before, "moved": str(row.id)}
    old.updated_at = datetime.now(UTC)
    session.flush()


def _visible(finding):
    return finding.model_copy(update={"value": visible(finding.value), "evidence": visible(finding.evidence)})


def _malformed(finding):
    """Whether a value of a ready answer has a shape that cannot be compared with others. The assistant's own answers
    were checked when they came in."""
    if finding.confidence != "provided":
        return False
    section = _section_of(finding.path)
    key = finding.path[len(section.id) + 1:]
    if isinstance(finding.value, dict) and "sold_as" in finding.value:
        return True  # only the assistant answers this
    shape = section.shape
    return not parse.fits(finding.value, shape.get(key, finding.value) if key and isinstance(section.example, dict) else shape)


def _combine(found, ours, clients):
    """The combined findings, and the sources that had to be left out. What one source says can never lose the others."""
    named = set(clients)
    found = kinds.one_kind(found)
    try:
        combined = combine.combine(found, ours=ours, dropped=named)
    except Exception as exc:  # noqa: BLE001 -- its text can hold what the sources say
        LOG.warning("Setup sources could not be combined (%s). Combining them one at a time.", type(exc).__name__)
    else:
        clients |= named
        return combined, set()
    good, alone, unused = [], [], set()
    for source in sorted({key for one in found for key in one.source_ids}):
        part = [one for one in found if source in one.source_ids]
        try:
            alone += [one.model_copy(update={"similar": []}) for one in combine.combine(part, ours=ours, dropped=clients)]
            good += [one for one in part if not any(one is other for other in good)]
        except Exception:  # noqa: BLE001
            unused.add(source)
    try:
        return combine.combine(good, ours=ours, dropped=clients), unused
    except Exception:  # noqa: BLE001
        return alone, unused


def _by_site(finding, stored):
    """What the website reader found. It has checked it already, and says itself how sure it is."""
    return finding.path.startswith(_COMPANY) and finding.confidence != "provided" and any(
        item["id"] in finding.source_ids and item["kind"] == "url" for item in stored["sources"])


def _without_products(found, known, plain):
    """In a paper headed with a known name of the business, something it sells is no other name of it. The findings
    without those names, and the names per source: one can also be the name of a stranger that was taken for a service."""
    gone = {}
    for source, text in plain.items():
        if any(heading.headed(known["business"], text).values()):
            given = [one.value for one in found if one.path in screen.NAMES_OF_BUSINESS and one.source_ids == [source] and isinstance(one.value, str)]
            services = _services_of(found, source)
            gone[source] = heading.products(given, known["business"], services, text)
    return [one for one in found if one.path not in screen.NAMES_OF_BUSINESS or len(one.source_ids) != 1
            or not isinstance(one.value, str) or one.value not in gone.get(one.source_ids[0], ())], gone


def _legal_names(found, stored, plain):
    """The findings with a legal name only where a text gives one (strangers.legal_name). The assistant gives the trading
    name for it too: that one is kept as the name of the business when its source gives no other. A source that gives
    another full name as the legal one does not give the trading name for it as well."""
    result, named = [], {key for one in found if one.path == _COMPANY + "prepared_by" for key in one.source_ids}
    given = {key for one in found if one.path == _COMPANY + "legal_name" and isinstance(one.value, str) for key in one.source_ids
             if key in plain and strangers.legal_name(one.value, plain[key])}
    for one in found:
        if (one.path.removeprefix(_COMPANY) not in screen.BUSINESS_NAMES or not isinstance(one.value, str) or _by_site(one, stored)
                or not plain.keys() >= set(one.source_ids)):
            result.append(one)
            continue
        legal = next((name for key in one.source_ids if (name := strangers.legal_name(one.value, plain[key]))), None)
        if one.path == _COMPANY + "prepared_by":
            result.append(one)
        elif not legal and not named.issuperset(one.source_ids):
            result.append(one.model_copy(update={"path": _COMPANY + "prepared_by"}))
        if legal and (one.path == _COMPANY + "legal_name" or not given.issuperset(one.source_ids)):
            result.append(one.model_copy(update={"path": _COMPANY + "legal_name", "value": legal}))
    return result


def _services_of(found, source):
    return [one.value["name"] for one in found if one.path == screen.SERVICES and source in one.source_ids
            and isinstance(one.value, dict) and isinstance(one.value.get("name"), str)]


def _about(stored, found, known, plain, left_out):
    """What decide.py needs of each source. `left_out` are names it gave as the business's that are not offered. They stay
    as names of others: a stranger's paper that names us does not become ours because its own name was left out."""
    about = {key: dict(value) for key, value in stored["about"].items()}
    for one in found:
        if one.path.removeprefix(_COMPANY) in screen.BUSINESS_NAMES and one.origin == "stated" and isinstance(one.value, str):
            for source in one.source_ids:
                names = about[str(source)]["business"]
                about[str(source)]["business"] = list(dict.fromkeys([*names, one.value]))
    businesses = list(dict.fromkeys([*known["business"], *(name for item in about.values() for name in item["business"])]))
    for source, text in plain.items():
        about[str(source)]["written_to"] = _written_to(businesses, text)
        about[str(source)]["headed"] = heading.headed(businesses, text)
        about[str(source)]["job"] = facts.for_a_job(text)
        ours, street = partial(_own_domain, known=known), known.get("address", [])
        people_known = [name for name in known["people"] if "@" not in name]
        written = [line for one in found if one.path == _COMPANY + "address_lines" and source in one.source_ids
                   and isinstance(one.value, list) for line in one.value if isinstance(line, str)]
        about[str(source)]["others"] = list(dict.fromkeys([*left_out.get(source, ()), *strangers.names(
            text, [*known["business"], *people_known, *street, *written], _services_of(found, source), ours)]))
        about[str(source)]["signed"] = strangers.signed(
            text, [name for name in people_known if not any(screen._is(own, name) for own in known["business"])], street,
            partial(_own_domain, known=known, whole=True))
    return about


def _written_to(names, text):
    """{name: whether the text is written to that business}. One place is enough: "Dear Acme", "Finch asks the Acme team",
    a line "To Acme", "Quote for Acme". So is a text that names it only after "to" or "for". Worked out for every name of
    the read, because the text is gone when the owner says which of them is theirs."""
    # hello@acme.example greets nobody
    found, text = dict.fromkeys(names, False), "\n".join(" ".join(word for word in line.split() if "@" not in word) for line in text.splitlines())
    for umlauts in (False, True):  # as diff.names_client does
        words, places = diff._words(text, umlauts), {}
        for at, word in enumerate(words):
            places.setdefault(word, []).append(at)
        labels = [diff._words(match[1] or match[2] or "", umlauts) for match in _LABEL.finditer(text)]
        for name in found:
            if core := diff._known_by(name, umlauts):
                found[name] = found[name] or _calls(core, words, places.get(core[0], ()), labels)
    return found


def _calls(core, words, places, labels):
    size, before = len(core), []
    for line in labels:
        first = next((at for at, word in enumerate(line[:6]) if word not in _BETWEEN), 0)
        if any(line[at:at + size] == core for at in range(first + 1)):
            return True
    for at in (at for at in places if words[at:at + size] == core):
        at = next((back for back in range(at - 1, max(at - 6, -1), -1) if words[back] not in _BETWEEN), None)
        before.append(None if at is None or words[at] == "to" and at and words[at - 1] == "welcome" else words[at])
        if before[-1] in _CALLED or before[-1] in _TO and at and words[at - 1] in _SENT:
            return True
    return bool(before) and all(word in _TO for word in before)


def _spots(path, value):
    """What to look for to find where a value stands: its text, the street of an address, or each phone number."""
    if path.endswith(".address_lines") and isinstance(value, list):
        lines = [line for line in value if isinstance(line, str) and line.strip()]
        return [next((line for line in lines if re.search(r"\d", line)), lines[0])] if lines else []
    if path.endswith(".phones") and isinstance(value, list):
        return [str(line.get("number") or "") for line in value]
    if isinstance(value, dict):
        return [item for item in value.values() if isinstance(item, str)]
    return [value] if isinstance(value, str) else []


def _found(path, spot, text):
    spot = unicodedata.normalize("NFKC", spot)
    if path.endswith(".phones"):
        pattern = r"(?<!\d)" + r"\D{0,3}".join(re.findall(r"\d", spot)) + r"(?!\d)" if re.search(r"\d", spot) else None
    elif path.endswith((".website", ".scheduling_url")):
        pattern = r"(?<![\w-])" + re.escape(grounding.web_address(spot)) + r"(?![\w-])"
    else:
        pattern = r"(?<!\w)" + r"\s+".join(map(re.escape, spot.split())) + r"(?!\w)" if spot.strip() else None
    return [match.span() for match in re.finditer(pattern, text, re.IGNORECASE)] if pattern else []


def _beside(one, text):
    """The text within NEAR characters of each place where a value stands. A value that is not there as it is written
    here stands where its quote does. Nothing when neither is there."""
    text = unicodedata.normalize("NFKC", text)
    places = [place for spot in _spots(one.path, one.value) for place in _found(one.path, spot, text)]
    quoted = _found("", one.evidence or "", text)
    if one.path == _PERSON + "title":  # a word like Director stands beside other people as well
        places = [(at, end) for at, end in places if any(start <= at and end <= stop for start, stop in quoted)] or places
    if places or quoted:
        return [text[max(0, start - NEAR):end + NEAR] for start, end in (places or quoted)[:MAX_PLACES]]
    text, quote = grounding.normalize(text), grounding.normalize(one.evidence or "")
    at = text.find(quote) if quote else -1
    return [text[max(0, at - NEAR):at + len(quote) + NEAR]] if at >= 0 else []


def _own_domain(domain, known, whole=False):
    """Whether a mail domain says nothing against the business: a public mail host, the owner's, or its name written
    together, also only the beginning of it. With `whole` nothing is left out of the name: that says the domain is ours."""
    domain = domain.casefold().rstrip(".")
    owner = (known["email"] or "").rpartition("@")[2].casefold()
    if domain in screen.MAIL_HOSTS or owner and (domain == owner or domain.endswith("." + owner)):
        return True
    label = max((re.sub(r"[\W_]", "", part) for part in domain.split(".")[:-1]), key=len)
    names = ["".join(combine._core(combine._name_words(name))) for name in known["business"]]
    return len(label) >= 3 and any(name == label if whole else name.startswith(label) for name in names)


def _near(found, known, plain, about):
    """The names beside each detail of the company and the signer. decide.py asks them whose detail it is."""
    given = [one.value for one in found if one.path.removeprefix(_COMPANY) in screen.BUSINESS_NAMES and isinstance(one.value, str)]
    clients = [one.value["client_name"] for one in found if one.path == screen.PROJECTS and isinstance(one.value, dict)
               and isinstance(one.value.get("client_name"), str)]
    companies = dict.fromkeys([*known["business"], *(name for item in about.values() for name in item["business"]), *given, *clients])
    signers = [one for one in found if one.path == _PERSON + "full_name" and isinstance(one.value, str)]
    people = dict.fromkeys([*known["people"], *(one.value for one in signers)])
    result = {}

    def note(one, source, names):
        entry = {"source_id": source, "value": one.value, "names": list(dict.fromkeys(names))}
        if entry not in result.setdefault(one.path, []):
            result[one.path].append(entry)

    for one in found:
        person = one.path.startswith(_PERSON)
        if not person and not one.path.startswith(_COMPANY):
            continue
        for source in one.source_ids:
            if source not in plain:  # an answer in our format is about one business and one person
                note(one, source, [other.value for other in signers if source in other.source_ids] if person
                     else about[str(source)]["business"])
            for beside in _beside(one, plain[source]) if source in plain else ():
                names = [name for name in (people if person else companies)
                         if (name.casefold() in beside.casefold() if "@" in name else diff.names_client(name, beside))]
                if person:
                    named = [match[1] for match in _LABELED.finditer(beside)]
                    named += [f"{match[1]} {match[2]}" for match in _MAILBOX.finditer(beside)]
                    names += [name for name in named if not any(diff.names_client(company, name) for company in companies)]
                else:
                    named = [match[1] for match in _PARTY.finditer(beside)]
                    names += [name for name in named if not any(diff.names_client(own, name) for own in (*companies, *people))]
                    names += [match[1].split("\n")[0].strip() for match in _SIGNED.finditer(beside)
                              if not any(diff.names_client(own, match[1]) for own in (*known["business"], *known["people"]))]
                    names += [domain for domain in _MAIL_DOMAIN.findall(beside) if not _own_domain(domain, known)]
                note(one, source, names)
    return result


def _unusable(section, key, value, settings):
    """Why one part of a section cannot be used, looked at by itself, or None."""
    part = {key: value} if key else [value] if isinstance(section.example, list) else value
    if section.id + "." == _PERSON and key and key != "full_name":
        part["full_name"] = _STAND_IN  # a missing name is not this detail's fault. decide.py asks for it.
    issues = targets.validate_against({"format": SETUP_FORMAT, "version": SETUP_VERSION, section.step: {section.key: part}},
                                      settings).get(section.id)
    return issues and targets.together(issues.problems)


def _review(combined, malformed, scope, settings, services, contracts, warnings, site, said):
    """The combined findings as the sections of a review, through the same checks as a pasted answer. `malformed` ones
    are only shown, with the reason why they cannot be used. `said` is given what each source says of an item."""
    document, by_path, places, refused = {"format": SETUP_FORMAT, "version": SETUP_VERSION}, {}, {}, []
    for at, one in enumerate(combined):
        if not _in_scope(one, scope):
            continue
        section = _section_of(one.path)
        key = one.path[len(section.id) + 1:] or None
        items = key is None and isinstance(section.example, list)
        if one.path == kinds.KIND and kinds.known(one.value) is None:
            refused.append((section, key, one, kinds.NOT_YET))
            continue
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
    for one in malformed:
        section = _section_of(one.path)
        key = one.path[len(section.id) + 1:] or None
        if _in_scope(one, scope):
            refused.append((section, key, one, _unusable(section, key, one.value, settings) or "This is not in the expected form."))
    signer = document.get("account", {}).get("person")
    nameless = bool(signer) and "full_name" not in signer and settings.identity.signature is None
    if nameless:
        signer["full_name"] = _STAND_IN
    sections = diff.propose(document, scope, settings, services, contracts, warnings=warnings,
                            limits={"services.offerings": MAX_SERVICES})
    if nameless:
        group = next(item for item in sections if item.id + "." == _PERSON)
        group.fields = [field for field in group.fields if field.path != _PERSON + "full_name"]
    for section, key, one, why in refused:
        group = next((item for item in sections if item.id == section.id), None)
        if group is None:
            group = SetupSectionRead(id=section.id, step=section.step, title=section.title, state="invalid")
            sections.append(group)
        listed = key is None and section.id in ITEMS
        path = f"{section.id}[{sum(field.path.startswith(section.id + '[') for field in group.fields) + 500}]" if listed else one.path
        if path in by_path:
            continue  # another source gave one that can be used
        label = ITEMS[section.id][0] if listed else targets.label(section, key)
        group.fields.append(SetupFieldRead(path=path, label=label, status="invalid", confidence="provided",
                                           proposed=diff._cut(one.value), invalid_reason=why))
        by_path[path] = one
    sections.sort(key=lambda item: list(SECTIONS).index(item.id))
    for section in sections:
        for field in section.fields:
            one = by_path.get(field.path)
            if one is None and field.path == kinds.METHOD and kinds.KIND in by_path:
                field.source_ids = by_path[kinds.KIND].source_ids  # it comes with the kind of work
                continue
            if one is None:  # the parts of a section do not fit together
                parts = [item for item in combined if _section_of(item.path).id == section.id]
                field.source_ids = sorted({key for item in parts for key in item.source_ids})
                continue
            field.confidence, field.evidence, field.origin, field.hold = one.confidence, one.evidence, one.origin, one.hold
            field.source_ids, field.basis, field.options = one.source_ids, one.basis, one.options
            field.similar = [places[other] for other in one.similar if other in places]
            field.note = " ".join(dict.fromkeys(filter(None, (field.note, one.note)))) or None
            field.default_accept = field.default_accept and one.origin == "stated"
            if section.id in (screen.SERVICES, screen.PROJECTS) and one.origin == "stated" and (
                    one.said or len(one.source_ids) == 1 and not one.options) and (field.status != "invalid" or field.missing_fields):
                whole = {"value": field.proposed, "source_ids": one.source_ids, "evidence": one.evidence, "confidence": one.confidence}
                said[field.path] = {"by": one.said or [whole], "whole": whole, "made": []}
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
