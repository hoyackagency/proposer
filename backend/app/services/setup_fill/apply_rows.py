"""Apply one explicitly accepted offering or contract through the workspace's own editor services."""
import re
from uuid import UUID

from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import func
from sqlalchemy.exc import DataError, IntegrityError
from sqlmodel import Session, select

from app.core.tenancy import organization_of
from app.models import Campaign, ContractTemplate
from app.schemas.contract import ContractCreate
from app.schemas.offering import OfferingCreate, OfferingUpdate
from app.schemas.setup_fill import ContractDraft, OfferingDraft, SetupFieldRead
from app.services import contract_library, offerings
from app.services.creation_defaults import MissingCampaignRate
from app.services.setup_fill.sections import SECTIONS
from app.services.setup_fill.targets import _offering, plain, together


def _result(field, status, message, **extra):
    return {"path": field.path, "status": status, "message": message, **extra}


def _contains_nul(value):
    if isinstance(value, dict):
        return any(_contains_nul(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_nul(item) for item in value)
    return isinstance(value, str) and "\0" in value


def _contract(session, field, value):
    clean = ContractDraft.model_validate(value).model_dump(exclude_none=True)
    if _contains_nul(clean):
        return _result(field, "refused", "Remove null characters from the contract.")
    data = ContractCreate.model_validate(clean)
    taken = session.exec(select(ContractTemplate.id).where(
        ContractTemplate.archived_at.is_(None), func.lower(ContractTemplate.title) == data.title.lower()
    )).first()
    if taken or field.status == "duplicate":
        return _result(field, "skipped", "This contract was already in the library. Edit it there to change its terms.")
    contract_library.create_contract(session, data)
    return _result(field, "created", "Added to the contract library.")


def _free_key(session, base):
    used = set(session.exec(select(Campaign.offering_key).where(Campaign.offering_key.is_not(None))))
    key = base
    number = 1
    while key in used:
        number += 1
        suffix = f"_{number}"
        key = base[:64 - len(suffix)] + suffix
    return key


def _reviewed_offering(session, field):
    snapshot = field.current
    if not isinstance(snapshot, dict) or not snapshot.get("key"):
        return None
    # Lock and re-read even when this session already has the previously reviewed row cached.
    row = session.exec(select(Campaign).where(
        Campaign.kind == "offering", Campaign.offering_key == snapshot["key"]
    ).with_for_update().execution_options(populate_existing=True)).first()
    if (row and str(row.id) == snapshot.get("id") and row.name == snapshot.get("name")
            and row.updated_at.isoformat() == snapshot.get("updated_at")):
        return row
    return None


def _offer(session, field, value, index, reactivate=False):
    draft = OfferingDraft.model_validate(value).model_dump(exclude_none=True)
    if _contains_nul(draft):
        return _result(field, "refused", "Remove null characters from the offering.")
    name = (draft.get("name") or "").strip()
    if not name:
        return _result(field, "refused", "Give this offering a name.")
    draft["name"] = name
    data = _offering(draft, index)
    duplicate = field.status == "duplicate"
    row = _reviewed_offering(session, field) if duplicate else None
    if duplicate and not row:
        return _result(field, "skipped", "This offering changed since review. Review it again before updating.")
    named = session.exec(select(Campaign).where(Campaign.kind == "offering", func.lower(Campaign.name) == name.lower())).all()
    gone = next((one for one in named if offerings.is_taken_out(one)), None)  # an undo took it out: it comes back as a new one
    if any(one is not gone and not (row and one.id == row.id) for one in named):
        return _result(field, "skipped", "An offering already has this name. Review it before making changes.")
    if row:
        # A setup draft has only the customer-facing subset of a profile. Keep the rest on an accepted update.
        criteria = data.pop("profile").get("match_criteria")
        if criteria is not None:
            profile = offerings.offering_profile(row).model_dump()
            profile["match_criteria"].update(criteria)
            data["profile"] = profile
        if reactivate:
            data["is_active"] = True
        offerings.update_offering(session, row.offering_key, OfferingUpdate.model_validate(data))
        return _result(field, "updated", "Updated the offering.", key=row.offering_key)
    data["profile"]["key"] = gone.offering_key if gone else _free_key(session, data["profile"]["key"])
    created = offerings.create_offering(session, OfferingCreate.model_validate(data), again=True)
    return _result(field, "created", "Created the offering.", key=created.offering_key)


def apply_row(session: Session, organization_id: UUID, section: str, field: SetupFieldRead, value, actor,
              *, reactivate: bool = False) -> dict:
    """The caller authorizes and records the apply. The existing library services commit each successful edit.
    With `reactivate`, saving a service again that was switched off switches it back on."""
    match = re.fullmatch(re.escape(section) + r"\[([0-9]{1,4})\]", field.path)
    if not organization_id or organization_of(session) != organization_id or not match:
        return _result(field, "refused", "Review this row in the correct workspace.")
    # An item read without a required detail is reviewed as invalid. The caller only passes it on once completed.
    if field.status not in {"new_item", "duplicate"} and not field.missing_fields:
        return _result(field, "refused", "Review this row before applying it.")
    try:
        if section == "contracts.library":
            return _contract(session, field, value)
        if section == "services.offerings":
            return _offer(session, field, value, int(match[1]) + 1, reactivate)
        return _result(field, "refused", "Choose an offering or a contract.")
    except MissingCampaignRate:
        return _result(field, "needs_rate", "Set your hourly rate in Services and pricing first.")
    except offerings.DuplicateOfferingKey:
        return _result(field, "skipped", "An offering with this key already exists. Review it again.")
    except RequestValidationError as exc:
        return _result(field, "refused", exc.errors()[0]["msg"])
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
        return _result(field, "refused", together([plain(error, SECTIONS.get(section)) for error in errors], 300))
    except (DataError, IntegrityError):
        session.rollback()
        return _result(field, "refused", "Another change prevented saving this row. Review it again.")
    except (ValueError, LookupError):
        return _result(field, "refused", "Check the offering or contract details and try again.")
