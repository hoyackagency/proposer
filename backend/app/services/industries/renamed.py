"""One kind of work was split in two: "Consulting and professional services" is now "Business consulting", and IT consulting
and integration has a template of its own. A workspace that had saved the old one is asked once which of the two it meant.

Nothing is stored for the question. It is open while the saved kind is that one and the history of the settings has no
choice of a kind since the day the new ones came. Any choice answers it, also the same one again."""

from __future__ import annotations

from datetime import datetime, time, timezone
from uuid import UUID

from sqlmodel import Session, select

from app.core import auth
from app.models import SettingsEvent
from app.schemas.org_settings import OrgSettings
from app.services.industries.content import CONTENT

SPLIT = "consulting"
FIELD = "document_defaults.document_profile"
QUESTION = "Business consulting, or IT consulting and integration?"
NOTE = "Your kind of work was split in two. Choose yours once in Settings, Proposals."


def asked_again(session: Session, organization_id: UUID | None, settings: OrgSettings) -> bool:
    if settings.document_defaults.document_profile != SPLIT or organization_id is None or auth.is_internal(organization_id):
        return False
    since = datetime.combine(CONTENT.applies_from, time.min, timezone.utc)
    changes = session.exec(select(SettingsEvent.changes).where(SettingsEvent.organization_id == organization_id,
                                                               SettingsEvent.at >= since)).all()
    return not any(change["field"] == FIELD for event in changes for change in event)


def same_again() -> list[dict]:
    """What the history keeps of a person who was asked and saved the same kind: the answer."""
    return [{"field": FIELD, "old": SPLIT, "new": SPLIT}]
