"""Template library and per-organization activation. Tenancy scopes the session to one organization, so the
activation queries filter by commercial template only (ruling RA2-2)."""
from datetime import datetime, timezone

from sqlmodel import Session, select

from app.models.offer_template import OfferingTemplateActivation
from app.offer_templates.contracts import OfferTemplate
from app.offer_templates.registry import UnknownTemplate, get_template
from app.services.offer_templates import Refusal


def template_or_refuse(key: str) -> OfferTemplate:
    try:
        return get_template(key)
    except UnknownTemplate:
        raise Refusal(404, f"Unknown commercial template: {key}.", "unknown_commercial_template") from None


def _activation(session: Session, commercial_template: str) -> OfferingTemplateActivation | None:
    return session.exec(select(OfferingTemplateActivation).where(
        OfferingTemplateActivation.commercial_template == commercial_template)).first()


def is_enabled(session: Session, commercial_template: str) -> bool:
    """No row means disabled (record 9.5)."""
    row = _activation(session, commercial_template)
    return row is not None and row.enabled


def set_activation(session: Session, commercial_template: str, enabled: bool) -> OfferingTemplateActivation:
    row = _activation(session, commercial_template)
    if row is None:
        row = OfferingTemplateActivation(commercial_template=commercial_template, enabled=enabled)
    else:
        row.enabled = enabled
        row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def require_enabled(session: Session, commercial_template: str) -> None:
    if not is_enabled(session, commercial_template):
        raise Refusal(409, f"The {commercial_template} template is not enabled for this organization.",
                      "commercial_template_disabled")
