"""Signed Sales-Funnel-Hub briefs, their idempotent proposal writes, and room status."""

import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import Campaign, Client, GeneratedDocument, Proposal, SalesFunnelHandoff, WriteJob
from app.services import (catalog, defaults_snapshot, generation_usage, offering_binding, offerings, owners,
                          proposal_contracts, write_jobs)
from app.services.commercial import (BillingRateMissing, apply_support_default, earliest_open_day, own_validity,
                                     resolve_billing_rate, validity_sentence)
from app.services.creation_defaults import apply_creation_defaults
from app.services.estimates.store import workspace_types_prices
from app.services.settings_store import get_org_settings
from app.services.adversarial.service import IN_PROGRESS, delivery_guard
from app.services.document_service import generate_markdown
from app.services.preview_cache import preview_html
from app.services import file_store
from app.services.document_storage import resolve
from app.services.export_check.model import ExportBlocked
from app.services.offers import OfferRefused, export_guard
from app.services.proposal_writer_service import lock_proposal_drafts

LOGGER = logging.getLogger(__name__)
MAX_HANDOFF_BYTES = 300 * 1024
MAX_SIGNATURE_AGE_SECONDS = 300
MAX_IDEMPOTENCY_KEY_LENGTH = 255
ROOM_ERROR = "The proposal needs attention from your sales representative before it can be shared."


class SalesFunnelRejected(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class IntegrationModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="allow")


def validate_idempotency_key(value: str) -> None:
    if not re.fullmatch(rf"[!-~]{{1,{MAX_IDEMPOTENCY_KEY_LENGTH}}}", value):
        raise SalesFunnelRejected(400, "Invalid Idempotency-Key")


class BriefAnswer(IntegrationModel):
    question: str
    answer: str
    selected_label: str | None = None


class BriefSection(IntegrationModel):
    title: str
    answers: list[BriefAnswer] = Field(default_factory=list)


class DiscoveryBrief(IntegrationModel):
    source_system: Literal["sales-funnel-hub"]
    source_id: UUID
    organization_id: UUID
    # The core.people id of whoever made the Sales-Funnel-Hub link (briefVersion 2, staging plan 4); their membership
    # owns the proposal. Absent from older briefs.
    handed_off_by: UUID | None = None
    offering_id: UUID | None = None
    submission_revision: int = Field(ge=1)
    status: Literal["submitted"]
    prospect_name: str | None = None
    label: str | None = None
    sections: list[BriefSection] = Field(default_factory=list)
    content_hash: str


def handoff_signing_key(master: str, organization_id: UUID) -> str:
    context = f"sfh-proposer:v1:{organization_id}".encode("ascii")
    return hmac.new(master.encode("utf-8"), context, hashlib.sha256).hexdigest()


def verify_signature(
    raw: bytes,
    timestamp: str,
    signature: str,
    secret: str | None,
    *,
    method: str,
    target: str,
    organization_id: UUID,
    idempotency_key: str = "",
    now: int | None = None,
) -> None:
    if not secret or len(raw) > MAX_HANDOFF_BYTES:
        raise SalesFunnelRejected(
            503 if not secret else 401,
            "Sales-Funnel-Hub integration is not configured" if not secret else "Invalid handoff",
        )
    if not re.fullmatch(r"[0-9]{1,12}", timestamp):
        raise SalesFunnelRejected(401, "Invalid handoff timestamp")
    current = int(time.time()) if now is None else now
    if abs(current - int(timestamp)) > MAX_SIGNATURE_AGE_SECONDS:
        raise SalesFunnelRejected(401, "Expired handoff")
    if not re.fullmatch(r"sha256=[a-f0-9]{64}", signature):
        raise SalesFunnelRejected(401, "Invalid handoff signature")
    material = (
        f"v1\n{timestamp}\n{method}\n{target}\n{organization_id}\n{idempotency_key}\n".encode()
        + raw
    )
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), material, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise SalesFunnelRejected(401, "Invalid handoff signature")


def parse_brief(raw: bytes) -> DiscoveryBrief:
    try:
        value = json.loads(raw)
        brief = DiscoveryBrief.model_validate(value)
    except ValueError:
        raise SalesFunnelRejected(400, "Invalid discovery brief") from None
    hashed = dict(value)
    hashed.pop("contentHash", None)
    hashed.pop("updatedAt", None)
    canonical = json.dumps(hashed, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    expected = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(expected, brief.content_hash):
        raise SalesFunnelRejected(400, "Discovery brief content hash does not match")
    return brief


def writer_input(brief: DiscoveryBrief) -> str:
    name = brief.prospect_name or brief.label or "Unnamed prospect"
    lines = [
        f"# Sales Discovery Brief: {name}",
        "",
        f"Source: {brief.source_system}/{brief.source_id}",
        f"Submission revision: {brief.submission_revision}",
    ]
    for section in brief.sections:
        lines.extend(["", f"## {section.title}"])
        for answer in section.answers:
            lines.extend(["", f"### {answer.question}", "", answer.answer or "Not answered"])
            if answer.selected_label:
                lines.extend(["", f"Selected option: {answer.selected_label}"])
    return "\n".join(lines) + "\n"


def status_path(handoff: SalesFunnelHandoff) -> str:
    return f"{get_settings().api_v1_prefix}/integrations/sales-funnel-hub/handoffs/{handoff.id}"


def active_offering(session: Session, organization_id: UUID, offering_id: UUID) -> Campaign:
    offering = session.exec(select(Campaign).where(
        Campaign.id == offering_id,
        Campaign.organization_id == organization_id,
        Campaign.kind == offerings.OFFERING_KIND,
        Campaign.is_active.is_(True),
    )).first()
    if offering is None:
        raise SalesFunnelRejected(404, "Offering not available in this workspace")
    return offering


def receipt(handoff: SalesFunnelHandoff) -> dict:
    return {
        "handoffId": str(handoff.id),
        "proposalId": str(handoff.proposal_id),
        "writeJobId": str(handoff.write_job_id),
        "statusPath": status_path(handoff),
    }


def receive(session: Session, raw: bytes, idempotency_key: str, brief: DiscoveryBrief) -> SalesFunnelHandoff:
    existing = session.exec(
        select(SalesFunnelHandoff).where(
            SalesFunnelHandoff.organization_id == str(brief.organization_id),
            SalesFunnelHandoff.idempotency_key == idempotency_key,
        )
    ).first()
    if existing is not None:
        if existing.brief_json.encode("utf-8") != raw:
            raise SalesFunnelRejected(409, "Idempotency key was already used for a different brief")
        return existing
    duplicate = session.exec(
        select(SalesFunnelHandoff).where(
            SalesFunnelHandoff.organization_id == str(brief.organization_id),
            SalesFunnelHandoff.source_id == str(brief.source_id),
            SalesFunnelHandoff.submission_revision == brief.submission_revision,
        )
    ).first()
    if duplicate is not None:
        raise SalesFunnelRejected(409, "This discovery revision was already received")
    offering = active_offering(session, brief.organization_id, brief.offering_id) if brief.offering_id else None
    # Before anything is made: a handoff is a new proposal, and one the organization's plan has no room for creates no
    # client, no proposal and no job, and Sales-Funnel-Hub is told why (402).
    try:
        generation_usage.check_organization(session, brief.organization_id)
    except generation_usage.GenerationLimitReached as exc:
        session.rollback()
        LOGGER.warning("sales_funnel.handoff_refused organization=%s source_id=%s reason=%s limit_kind=%s",
                       brief.organization_id, brief.source_id, exc.detail()["code"], exc.limit_kind)
        raise SalesFunnelRejected(402, str(exc)) from exc

    # Before anything is made: a handed-off proposal is shared in the organization (membership_id stays NULL) and owned
    # by the person who made the link while they are still a member, else by the organization's owner (alembic 0032).
    owner = None
    if brief.handed_off_by is not None:
        owner = owners.membership_of_person(session, brief.organization_id, brief.handed_off_by)
    if owner is None:
        owner = owners.organization_owner(session, brief.organization_id)
    if owner is None:
        session.rollback()
        LOGGER.warning("sales_funnel.handoff_refused organization=%s source_id=%s reason=no_owner",
                       brief.organization_id, brief.source_id)
        raise SalesFunnelRejected(422, "The organization has no owner membership to own this proposal")

    previous = session.exec(
        select(SalesFunnelHandoff)
        .where(
            SalesFunnelHandoff.organization_id == str(brief.organization_id),
            SalesFunnelHandoff.source_id == str(brief.source_id),
        )
        .order_by(SalesFunnelHandoff.created_at.desc())
    ).first()
    client = None
    if previous is not None:
        previous_proposal = session.get(Proposal, previous.proposal_id)
        client = session.get(Client, previous_proposal.client_id) if previous_proposal else None
        if client is not None and client.organization_id is None:
            # From this organization's handoff before sign-in (alembic 0021): it is theirs, and a proposal must be of
            # its client's organization.
            client.organization_id = brief.organization_id
        elif client is not None and client.organization_id != brief.organization_id:
            client = None
    if client is None:
        name = (brief.prospect_name or brief.label or "Unnamed prospect").strip()
        client = Client(
            company_name=name,
            contact_name=brief.prospect_name,
            source="sales-funnel-hub",
            source_id=str(brief.source_id),
            # The signed organization (app/core/tenancy.py): its signed-in people see what the handoff made.
            organization_id=brief.organization_id,
        )
        session.add(client)
        session.flush()

    # Before the proposal and its job: with no billing rate for this prospect (no client rate and no workspace
    # default, as in a new client workspace) the draft would fail at once while the prospect is told it is being
    # prepared. Refuse instead, so Sales-Funnel-Hub shows the owner a failed delivery and retries it; the same delivery
    # is accepted once the owner sets a rate. No rate is invented here.
    # A workspace whose owner types the prices needs none: its draft waits for them, and says so.
    try:
        if not workspace_types_prices(session, brief.organization_id):
            resolve_billing_rate(get_org_settings(session, brief.organization_id).commercial, client, None)
    except BillingRateMissing as exc:
        session.rollback()
        LOGGER.warning("sales_funnel.handoff_refused organization=%s source_id=%s reason=billing_rate_missing",
                       brief.organization_id, brief.source_id)
        raise SalesFunnelRejected(422, str(exc)) from exc

    name = brief.prospect_name or brief.label or "Prospect"
    proposal = Proposal(
        client_id=client.id,
        title=f"{name} — Sales Proposal",
        input_mode="sales-funnel-hub",
        organization_id=brief.organization_id,
        owner_membership_id=owner,
        notes=f"Sales-Funnel-Hub intake {brief.source_id}, revision {brief.submission_revision}",
    )
    apply_creation_defaults(session, proposal, sent=set())
    # The matched offering's default contracts, else the workspace's (this session is not scoped: every library query
    # filters by the brief's organization explicitly).
    contracts = proposal_contracts.creation_contracts(
        session, brief.organization_id, sent_contract_ids=None, sent_msa_template=None, offering=offering)
    proposal_contracts.apply_mirror(proposal, contracts)
    apply_support_default(session, proposal, sent=False)
    if offering is not None:
        offering_binding.apply_new_offering(session, proposal, offering)
    defaults_snapshot.stamp_new_proposal(session, proposal)
    session.add(proposal)
    session.flush()
    proposal_contracts.seed_contracts(session, proposal, contracts)
    if offering is not None and proposal.proposal_template == "default":
        catalog.apply_offering_items(session, proposal, offering)  # the service's price items, as on the web
    try:
        job = write_jobs.enqueue(
            session,
            proposal.id,
            "write_from_input",
            {"input_text": writer_input(brief), "force_llm": True},
            commit=False,
        )
        session.flush()
        handoff = SalesFunnelHandoff(
            idempotency_key=idempotency_key,
            source_id=str(brief.source_id),
            organization_id=str(brief.organization_id),
            submission_revision=brief.submission_revision,
            proposal_id=proposal.id,
            write_job_id=job.id,
            brief_json=raw.decode("utf-8"),
        )
        session.add(handoff)
        session.commit()
        session.refresh(handoff)
        return handoff
    except IntegrityError:
        session.rollback()
        existing = session.exec(
            select(SalesFunnelHandoff).where(
                SalesFunnelHandoff.organization_id == str(brief.organization_id),
                SalesFunnelHandoff.idempotency_key == idempotency_key,
            )
        ).first()
        if existing is not None and existing.brief_json.encode("utf-8") == raw:
            return existing
        raise SalesFunnelRejected(409, "This discovery revision was already received") from None


_STATED_DATE = re.compile(r"This proposal is valid until [A-Z][a-z]+ \d{1,2}, \d{4}\.")


def _states_another_date(markdown: str, document: GeneratedDocument, proposal: Proposal) -> bool:
    """Whether a saved file names an expiration date the proposal no longer has, or none where it now has one. Only a
    file older than the proposal's last change counts, so a file is written again once and not at every question."""
    def utc(moment: datetime) -> datetime:
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)

    stated = _STATED_DATE.search(markdown)
    return ((stated.group(0) if stated else "") != (validity_sentence(proposal) or "")
            and utc(document.created_at) < utc(proposal.updated_at))


def _states_another_offer(session: Session, markdown: str, document: GeneratedDocument, proposal: Proposal) -> bool:
    """Whether a saved file states another offer, or another accepted price, than the proposal has now: the room shows
    the file beside the page, and both must state the same amounts."""
    from app.services import quote
    from app.services.quote_view import bound_latest_draft

    printed = _OFFER_TABLE in markdown or "\nAccepted " in markdown
    if not printed and not quote.has_offer(proposal):
        return False
    created = document.created_at if document.created_at.tzinfo else document.created_at.replace(tzinfo=timezone.utc)
    changed = proposal.updated_at if proposal.updated_at.tzinfo else proposal.updated_at.replace(tzinfo=timezone.utc)
    return created < changed and quote.quote_markdown(proposal, bound_latest_draft(session, proposal)) not in markdown


_OFFER_TABLE = "| Offer | Applies to | You save |"


class _DraftBeingWritten(Exception):
    """An owner-answer pass began writing the draft while the room's file waited for the draft lock: the room asks again."""


def _current_markdown(session: Session, proposal_id: UUID) -> GeneratedDocument | None:
    return session.exec(
        select(GeneratedDocument)
        .where(
            GeneratedDocument.proposal_id == proposal_id,
            GeneratedDocument.format == "md",
            GeneratedDocument.superseded_by.is_(None),
        )
        .order_by(GeneratedDocument.created_at.desc())
    ).first()


def _saved_markdown(session: Session, handoff: SalesFunnelHandoff, proposal: Proposal,
                    replacing: GeneratedDocument | None = None) -> GeneratedDocument:
    """The saved file for the room, made under the draft lock as the export route makes one: the automatic review's end
    waits for it, then sees the file and keeps its changes for a press. Nothing read before the lock is used after it:
    the proposal and its lines are read again (the caller's `proposal` is that same row, now current), whose it is and
    whether its draft is being written are asked again, and a file another question saved meanwhile is the room's file.
    `replacing`: the file this one is to stand in for, so that only a newer one counts as saved meanwhile."""
    proposal_id = proposal.id
    lock_proposal_drafts(session, proposal_id)
    proposal = session.get(Proposal, proposal_id, populate_existing=True)
    if (proposal is None or str(proposal.organization_id) != str(handoff.organization_id)
            or proposal.membership_id is not None):
        raise SalesFunnelRejected(404, "Handoff not found")
    session.expire(proposal, ["quote_lines"])
    try:
        delivery_guard(session, proposal_id)
    except ValueError as exc:
        if str(exc) == IN_PROGRESS:
            raise _DraftBeingWritten from exc
        raise
    current = _current_markdown(session, proposal_id)
    if current is not None and (replacing is None or current.id != replacing.id):
        return current
    return generate_markdown(session, proposal_id)


def generation_status(session: Session, handoff: SalesFunnelHandoff) -> dict:
    job = session.get(WriteJob, handoff.write_job_id)
    proposal = session.get(Proposal, handoff.proposal_id)
    if (job is None or proposal is None or job.proposal_id != proposal.id
            or str(proposal.organization_id) != str(handoff.organization_id) or proposal.membership_id is not None):
        raise SalesFunnelRejected(404, "Handoff not found")
    base = {**receipt(handoff), "title": proposal.title}
    if job.status in {"queued", "running"}:
        return {**base, "status": "generating", "error": None}
    if job.status != "completed":
        return {**base, "status": "failed", "error": ROOM_ERROR}
    try:
        delivery_guard(session, proposal.id)
    except ValueError as exc:
        if str(exc) == IN_PROGRESS:
            return {**base, "status": "generating", "error": None}
        raise

    try:
        if not own_validity(proposal):  # a saved file must not outlive the date it states
            export_guard(proposal, open_day=earliest_open_day(session, proposal), session=session)
        markdown_document = _current_markdown(session, proposal.id)
        if markdown_document is None:
            markdown_document = _saved_markdown(session, handoff, proposal)
        markdown_path = resolve(markdown_document.storage_key, proposal)
        if not file_store.materialize(markdown_path):
            return {**base, "status": "failed", "error": ROOM_ERROR}
        markdown = markdown_path.read_text(encoding="utf-8")
        if _states_another_date(markdown, markdown_document, proposal) or _states_another_offer(session, markdown, markdown_document, proposal):  # the page below states the date it has now
            markdown_path = resolve(_saved_markdown(session, handoff, proposal, markdown_document).storage_key, proposal)
            markdown = markdown_path.read_text(encoding="utf-8")
        html, _etag, _state = preview_html(session, proposal.id, "url")  # the cached preview, URL fonts (FB-32)
        documents = session.exec(
            select(GeneratedDocument)
            .where(
                GeneratedDocument.proposal_id == proposal.id,
                GeneratedDocument.superseded_by.is_(None),
            )
            .order_by(GeneratedDocument.created_at)
        ).all()
    except _DraftBeingWritten:
        return {**base, "status": "generating", "error": None}
    except (ExportBlocked, OfferRefused):
        # A person can clear this in the app. "failed" would make the room stop asking for good, so it keeps waiting.
        LOGGER.warning("sales_funnel.export_waits proposal_id=%s", proposal.id)
        return {**base, "status": "generating", "error": None}
    except (OSError, RuntimeError, ValueError):
        LOGGER.exception("sales_funnel.render_failed proposal_id=%s", proposal.id)
        return {**base, "status": "failed", "error": ROOM_ERROR}
    return {
        **base,
        "status": "ready",
        "markdown": markdown,
        "html": html,
        "documents": [
            {
                "id": str(document.id),
                "filename": document.filename,
                "format": document.format,
                "documentType": document.document_type,
                "createdAt": document.created_at.isoformat(),
            }
            for document in documents
        ],
        "error": None,
    }
