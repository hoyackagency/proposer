"""Durable callback inbox: bind a verified event to its submission and commit it. Never fetches or imports."""

import hashlib
from typing import Literal
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.models.conch import ConchEventInbox, ConchSubmission
from app.schemas.conch import ConchEvent
from app.services.conch_signature import CallbackRejected


def resolve_binding(session: Session, service_id: str, job_id: str, external_id: UUID) -> tuple[str, UUID | None]:
    """(state, submission_id) from the persisted job mapping only; the payload's external_id never attaches evidence."""
    submission = session.exec(
        select(ConchSubmission).where(ConchSubmission.service_id == service_id, ConchSubmission.job_id == job_id)
    ).first()
    if submission is None:
        return "unbound", None
    if submission.proposal_ref != external_id:
        raise CallbackRejected(409, "event does not belong to the proposal bound to this job")
    if submission.proposal_id is None:
        return "ignored", submission.id
    return "pending", submission.id


def record_event(session: Session, *, service_id: str, raw: bytes, event: ConchEvent) -> Literal["stored", "duplicate"]:
    state, submission_id = resolve_binding(session, service_id, str(event.job_id), event.external_id)
    digest = hashlib.sha256(raw).hexdigest()
    row = ConchEventInbox(
        service_id=service_id, event_id=str(event.event_id), event_type=event.event, job_id=str(event.job_id),
        attempt=event.attempt, payload=raw.decode("utf-8"), payload_sha256=digest,
        submission_id=submission_id, state=state,
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        existing = session.exec(
            select(ConchEventInbox).where(
                ConchEventInbox.service_id == service_id, ConchEventInbox.event_id == str(event.event_id)
            )
        ).first()
        if existing is None:
            raise
        if existing.payload_sha256 == digest:
            return "duplicate"
        raise CallbackRejected(409, "conflicting payload for event id") from None
    return "stored"
