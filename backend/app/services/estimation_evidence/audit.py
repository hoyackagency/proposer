"""Append-only audit trail for estimation entities. Never updates a row."""

from uuid import UUID

from sqlmodel import Session

from app.estimation.canonical import canonical_json
from app.models.estimation_evidence import EstimateAuditEvent


def record_event(session: Session, proposal_id: UUID, entity: str, entity_id, action: str, channel: str,
                 detail: dict) -> EstimateAuditEvent:
    """Add one event and flush; the caller's commit makes it durable together with the change it records.

    ``actor_verified`` is always False in Phase 1 (no verified identity yet)."""
    event = EstimateAuditEvent(proposal_id=proposal_id, entity=entity, entity_id=str(entity_id), action=action,
                               channel=channel, actor_verified=False, detail_json=canonical_json(detail))
    session.add(event)
    session.flush()
    return event
