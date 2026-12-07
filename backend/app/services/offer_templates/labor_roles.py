"""Labor roles: the hourly cost of a person-hour, entered directly or derived from an annual loaded cost."""
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.models.offer_template import LaborRole
from app.schemas.offer_template import LaborRoleCreate, LaborRoleUpdate
from app.services.offer_templates import Refusal
from app.services.pricing.money import round_cents


def effective_hourly_cost(role: LaborRole) -> Decimal | None:
    """The stated hourly cost, else loaded cost over productive hours; None when neither can be worked out."""
    if role.hourly_cost is not None:
        return round_cents(role.hourly_cost)
    if role.annual_loaded_cost is None or role.annual_paid_hours is None or role.productive_utilization is None:
        return None
    productive_hours = role.annual_paid_hours * role.productive_utilization
    if productive_hours <= 0:
        return None
    return round_cents(role.annual_loaded_cost / productive_hours)


def list_roles(session: Session) -> list[LaborRole]:
    return list(session.exec(select(LaborRole).order_by(LaborRole.key)).all())


def get_role(session: Session, role_id: UUID) -> LaborRole:
    role = session.get(LaborRole, role_id)
    if role is None:
        raise Refusal(404, "No such labor role.", "labor_role_not_found")
    return role


def _key_taken() -> Refusal:
    return Refusal(409, "A labor role with this key already exists.", "labor_role_key_taken")


def create_role(session: Session, data: LaborRoleCreate) -> LaborRole:
    if session.exec(select(LaborRole.id).where(LaborRole.key == data.key)).first() is not None:
        raise _key_taken()
    role = LaborRole(**data.model_dump())
    session.add(role)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise _key_taken() from None
    session.refresh(role)
    return role


def update_role(session: Session, role_id: UUID, data: LaborRoleUpdate) -> LaborRole:
    role = get_role(session, role_id)
    for name, value in data.model_dump(exclude_unset=True).items():
        setattr(role, name, value)
    role.updated_at = datetime.now(timezone.utc)
    session.add(role)
    session.commit()
    session.refresh(role)
    return role
