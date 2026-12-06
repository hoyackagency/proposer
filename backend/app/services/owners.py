"""Who owns a proposal (staging plan 4): the membership whose Hermes runtime writes and reviews it.

The answers come from the shared `core` schema: `core.organization_owner` (spine revision 0020) and
`core.active_membership`. The unit suite has no `core`; tests/conftest.py answers both from tests.settings_fixtures.
"""
from uuid import UUID

from sqlalchemy import text
from sqlmodel import Session


class NoOwner(RuntimeError):
    def __init__(self, organization_id: UUID) -> None:
        super().__init__(f"Organization {organization_id} has no owner membership to own this proposal.")
        self.organization_id = organization_id


def has_core(session: Session) -> bool:
    """Whether owners can be found here: Postgres has `core` (and ck_proposal_owner_required); SQLite has neither."""
    return session.get_bind().dialect.name == "postgresql"


def organization_owner(session: Session, organization_id: UUID) -> UUID | None:
    """The organization's owner membership (its earliest active human owner), or None. None without `core` (SQLite)."""
    if session.get_bind().dialect.name != "postgresql":
        return None
    return session.execute(text("SELECT core.organization_owner(:org)"), {"org": organization_id}).scalar()


def membership_of_person(session: Session, organization_id: UUID, person_id: UUID) -> UUID | None:
    """The person's active membership of the organization, or None. None without `core` (SQLite)."""
    if session.get_bind().dialect.name != "postgresql":
        return None
    from app.services.api_credentials import resolve_membership

    row = resolve_membership(session, organization_id, person_id=person_id)
    return row.id if row is not None else None


def membership_active(session: Session, organization_id: UUID, membership_id: UUID) -> bool:
    """Whether the membership is still an active human membership of the organization. False without `core`."""
    if session.get_bind().dialect.name != "postgresql":
        return False
    from app.services.api_credentials import resolve_membership

    return resolve_membership(session, organization_id, membership_id=membership_id) is not None


def require_owner(session: Session, organization_id: UUID) -> UUID:
    owner = organization_owner(session, organization_id)
    if owner is None:
        raise NoOwner(organization_id)
    return owner
