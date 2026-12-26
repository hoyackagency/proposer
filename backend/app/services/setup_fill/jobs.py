"""Persist member-private setup proposals. Callers control the transaction boundary."""
from datetime import UTC, datetime, timedelta
from pathlib import PureWindowsPath

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy import text as sql_text
from sqlmodel import select

from app.core import auth, plan_features
from app.core.config import get_settings
from app.core.tenancy import organization_of
from app.models import Campaign, ContractTemplate, SetupFill
from app.schemas.setup_fill import SetupDecision, SetupFillRead
from app.services import runtime_resolver
from app.services.offerings import is_taken_out
from app.services.settings_store import get_org_settings
from app.services.setup_fill import diff, facts, parse, price_lists, retention, screen, sources, words, zero
from app.services.upload_guard import MAX_UPLOAD_BYTES

SETUP_FILL_MODEL_JOBS_PER_DAY = 40
_SAYS = 60  # characters of one thing a source says
NO_READER = "We can't read documents in this workspace yet. Paste a reply from your own AI, or fill in the fields by hand."
ALSO_PROMISES = ("This also holds a promise or an offer. If you save it, it could go into every proposal. "
                 "Save it only if you always keep it.")


def reads_left(session, principal) -> int:
    """How many model reads the workspace still has today. The quota spans members: it reads only an
    organization-scoped sum, outside member visibility. The lock makes a second request wait for this one's row."""
    org = principal.organization_id
    if not auth.is_internal(org):
        plan = auth.organization_entitlement(org)
        if plan is None or plan.key == plan_features.NO_PLAN:
            raise HTTPException(402, {"code": "plan_required",
                "message": "Choose a plan to let the assistant read your files. You can still paste a reply from your own AI."})
    connection = session.connection()
    if connection.dialect.name == "postgresql":
        connection.execute(sql_text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                           {"key": f"setup-fill-limit-{org}"})
    table = SetupFill.__table__
    # A batch counts its work. Every other row, and one from before batches, is one read.
    used = connection.scalar(select(func.coalesce(func.sum(
        func.coalesce(table.c.result_json["reads"].as_integer(), 1)), 0)).select_from(table).where(
        table.c.organization_id == org, table.c.path.in_(("model", "website", "batch")),
        func.coalesce(table.c.result_json["inline_only"].as_boolean(), False).is_(False),
        table.c.created_at >= datetime.now(UTC) - timedelta(days=1)))
    return max(0, SETUP_FILL_MODEL_JOBS_PER_DAY - used)


def require_model_allowed(session, principal):
    if not reads_left(session, principal):
        raise HTTPException(429, {"code": "setup_fill_limit",
            "message": "You have used today's file reads. Try again tomorrow, or paste a reply from your own AI."})


def create(session, principal, membership_id, *, path, source_kind, source_name, sha256, chars, scope, status,
           source_text=None) -> SetupFill:
    row = SetupFill(organization_id=principal.organization_id, membership_id=membership_id, status=status, path=path,
                    source_kind=source_kind, source_name=source_name, source_sha256=sha256, source_chars=chars,
                    source_text=source_text, scope=scope)
    session.add(row)
    session.flush()
    return row


def _finish(session, row, status):
    row.status = status
    row.finished_at = row.updated_at = datetime.now(UTC)
    row.source_text = None
    if "work" in row.result_json:  # what a batch keeps only while it is read
        row.result_json = {key: value for key, value in row.result_json.items() if key != "work"}
    session.flush()
    return row


def complete(session, row, sections, warnings):
    if row.path != "batch":  # that one asks value by value, in `decide`
        sections = list(sections)
        projects = get_org_settings(session, row.organization_id).writer.past_performance
        diff.ask_about_clients(sections, {entry.client_name for entry in projects})
    row.result_json = {**row.result_json, "sections": [section.model_dump(mode="json") for section in sections]}
    row.warnings = warnings
    row.error = None
    return _finish(session, row, "completed")


def fail(session, row, message):
    retention.discard(row)
    row.error = message[:500]
    return _finish(session, row, "failed")


def get(session, fill_id) -> SetupFill:
    org = organization_of(session)
    member = session.info.get("membership_id")
    if org and member:
        row = session.exec(select(SetupFill).where(SetupFill.id == fill_id, SetupFill.organization_id == org,
                                                   SetupFill.membership_id == member)).first()
        if row:
            return row
    raise HTTPException(404, "Setup fill not found.")


def _words(value):
    if isinstance(value, dict):
        value = value.get("name") or value.get("title")
    elif isinstance(value, list):
        value = ", ".join(one if isinstance(one, str) else f"{one['milestone']}: ${one['estimate']:,.2f}".removesuffix(".00")
                          for one in value if isinstance(one, str) or isinstance(one, dict) and isinstance(one.get("milestone"), str)
                          and type(one.get("estimate")) in (int, float) and one["estimate"])
    return " ".join(value.split()) if isinstance(value, str) else ""


def _proof(review, stored):
    """A source that is not about the business, or not known to be, is not named beside one that is, and nothing is said of
    it but what its own question shows."""
    decided, about = stored.get("decisions", {}), stored.get("about", {})
    refused = {one.id for one in review.sources if decided.get(f"source:{one.id}", {}).get("state") == "skipped"}
    out = refused | set(stored.get("waiting", ())) | {one.id for one in review.sources if one.asks}
    unsaid = {text for key in out for text in about.get(str(key), {}).get("warnings", ())}
    review.warnings = [text for text in review.warnings if text not in unsaid - {
        text for key, one in about.items() if int(key) not in out for text in one.get("warnings", ())}]
    fields = [field for section in review.sections for field in section.fields]
    for source in review.sources:
        if source.asks:
            parts = [(_words(one["value"]), field.label) for field in fields for one in (
                stored.get("aside", {}).get(field.path, {}).get("options") or [side.model_dump() for side in field.options]
                or [{"value": field.proposed, "source_ids": field.source_ids}]) if source.id in one["source_ids"]]
            said = [text for text, _ in parts if text] or [label for _, label in parts]
            source.says = [text if len(text) <= _SAYS else text[:_SAYS].rsplit(" ", 1)[0] + "\u2026" for text in dict.fromkeys(said)][:3]
    for field in fields:
        for one in (field, *field.options):
            one.source_ids = [key for key in one.source_ids if key not in out] or one.source_ids


def read(row: SetupFill) -> SetupFillRead:
    public = row.model_dump(include=set(SetupFillRead.model_fields))
    review = SetupFillRead.model_validate({**public, "sections": row.result_json.get("sections", []),
                                           "sources": row.result_json.get("sources", []),
                                           "own_sources": row.result_json.get("own")})
    # Only these. What is kept to undo a value stays here.
    decisions = {path: SetupDecision.model_validate({**{key: made[key] for key in ("state", "automatic", "at") if key in made},
                                                     "later": made.get("by") == "all"})
                 for path, made in row.result_json.get("decisions", {}).items()}
    for section in review.sections if decisions else ():
        for field in section.fields:
            field.decision = decisions.get(field.path)
    if row.path == "batch":
        review.filled_in = sum(made["state"] == "saved" and bool(made.get("automatic")) for made in row.result_json.get("decisions", {}).values())
        _proof(review, row.result_json)
    for section in review.sections:
        for field in section.fields:
            field.sources_disagree = any(not set(one.source_ids) & set(other.source_ids) for one in field.options
                                         for other in field.options if one.source_ids and other.source_ids) if field.options else None
            if field.hold == "price" and field.decision is None and screen.also_promises(field.path, field.proposed):
                field.note = " ".join(filter(None, (field.note, ALSO_PROMISES)))  # a value waits for one reason only
            if row.path == "batch" and field.decision is None and field.hold:
                field.words = words.of(field.path, field.proposed)
                for one in field.options:
                    one.words = words.of(field.path, one.value)
                if field.status == "differs":
                    field.saved_words = words.of(field.path, words.like(field.current, field.proposed))
            if row.path == "batch":  # what is safe is saved by itself: the rest is a question, or waits for the rate
                field.own_yes = (field.decision is None or field.decision.state != "saved") and not (
                    field.decision is None and field.hold == "rate_needed" and section.id == "services.offerings")
            else:
                field.own_yes = field.own_yes or diff.own_yes(section.id, field.path, field.proposed)
        if row.path == "batch" and section.id == facts.FACTS:  # the promise that costs most is the first one to decide on
            section.fields.sort(key=lambda field: -facts.strength(field.proposed) if field.hold == "commitment" and field.decision is None else 0)
    if retention.expired(row):
        for section in review.sections:
            for field in section.fields:
                if field.path == retention.LOGO:
                    field.preview = None
                    field.status = "invalid"
                    field.default_accept = False
                    field.invalid_reason = retention.EXPIRED
    if row.path == "batch" and row.status == "completed":
        review.price_questions = price_lists.questions(review)
    return review


def saved(session, org, document):
    """The services and contracts already saved, as far as a document has any to compare with them."""
    # The library's list_contracts adopts files on first use. A review must make no library writes.
    offerings = contracts = ()
    if "services" in document:
        offerings = [one for one in session.exec(select(Campaign).where(Campaign.organization_id == org, Campaign.kind == "offering"))
                     if not is_taken_out(one)]
    if "contracts" in document:
        contracts = session.exec(select(ContractTemplate.id, ContractTemplate.title, ContractTemplate.version,
                                        ContractTemplate.updated_at).where(
            ContractTemplate.organization_id == org, ContractTemplate.archived_at.is_(None))).all()
    return offerings, contracts


def start(session, principal, membership_id, *, text=None, file=None, scope=None) -> SetupFill:
    if not membership_id or not principal:
        raise HTTPException(403, "Sign in to your workspace to start setup.")
    if (text is None) == (file is None):
        raise HTTPException(422, "Paste a reply or upload one file.")
    try:
        scope = diff.normalize_scope(scope)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    name = None
    if file is not None:
        path = PureWindowsPath(file.filename or "")
        name = "".join(c for c in path.name if c.isprintable())[:200]
        text, digest, chars = sources.text_of(path.name, file.file.read(MAX_UPLOAD_BYTES + 1))
    else:
        text, digest, chars = sources.text_of("paste.txt", text.encode("utf-8"))
    csv = (file is not None and path.suffix.lower() == ".csv") or parse.has_csv_header(text)
    reader = parse.parse_csv if csv else parse.parse_reply
    try:
        document, _ = reader(text.encode("utf-8"))
    except HTTPException as exc:
        if csv or not isinstance(exc.detail, dict) or exc.detail.get("code") != "no_structured_reply":
            raise
        if not get_settings().setup_fill_worker_enabled or not runtime_resolver.gateway_enabled():
            if file is None:
                raise
            # Nobody expects a résumé or a brochure to hold a setup block. Say what this workspace can do instead.
            raise HTTPException(422, {"code": "no_structured_reply", "message": NO_READER}) from None
        from app.services.setup_fill import extractor
        if not text.strip() or "\0" in text or not extractor.groups(scope):
            raise HTTPException(422, "Choose a supported section and supply text for the assistant to read.") from None
        require_model_allowed(session, principal)
        return create(session, principal, membership_id, path="model", source_kind="file" if name else "paste",
                      source_name=name, sha256=digest, chars=chars, scope=scope, status="queued",
                      source_text=text[:extractor.MAX_SOURCE])
    settings = get_org_settings(session, principal.organization_id)
    offerings, contracts = saved(session, principal.organization_id, document)
    warnings = []
    if name:
        document, zeros = zero.left_out(document)
        warnings += [zero.LEFT_OUT] if zeros else []
    sections = diff.propose(document, scope, settings, offerings, contracts, warnings=warnings, csv=csv)
    if not sections:
        raise HTTPException(422, "This reply has no setup sections in the selected scope.")
    row = create(session, principal, membership_id, path="csv" if csv else "structured",
                 source_kind="file" if name else "paste",
                 source_name=name, sha256=digest, chars=chars, scope=scope, status="running")
    return complete(session, row, sections, warnings)
