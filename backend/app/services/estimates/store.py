"""How a proposal's prices are made, and the low and high a person typed for its hours (17-14 sections 5.2, 5.6, 11.1).

Each answer is a new row in the saved-estimates table with model_type "method_estimate"; rows are never updated and the
newest counts. They hold no price: every other reader of that table asks for prices() and never sees them.

"typed": the person types the prices as quote items, and the app sizes and prices nothing. "suggested": by the hour, as
a proposal with no answer. With no row of its own a proposal with its own hourly rate is by the hour, and any other
follows its workspace (`estimation.default` in the settings). A formal bid prices each item it lists and a marketplace
proposal needs an hourly rate, so neither is ever "typed".
"""

import json
from datetime import date, datetime, timezone
from typing import Literal

from sqlalchemy.orm import object_session
from sqlmodel import Session, select

from app.models import PricingModel, Proposal
from app.schemas.org_settings import TYPED_PRICES

MODEL_TYPE = "method_estimate"
TYPED_PRICE_TYPE = "typed_prices"  # the saved price of a draft whose prices are typed: its own total is 0

Mode = Literal["typed", "suggested", "method"]
ModeLevel = Literal["proposal", "workspace"]


def prices(statement):
    """A select of saved estimates without the rows that hold only an answer. Use it wherever a price is read."""
    return statement.where(PricingModel.model_type != MODEL_TYPE)


def newest_price(session: Session, proposal_id) -> PricingModel | None:
    return session.exec(prices(select(PricingModel).where(PricingModel.proposal_id == proposal_id))
                        .order_by(PricingModel.created_at.desc())).first()


def newest(session: Session, proposal_id, until: datetime | None = None) -> dict:
    """The inputs of the newest answer, or of the one that counted at `until`; empty when there is none."""
    row = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal_id,
                                                  PricingModel.model_type == MODEL_TYPE,
                                                  *([] if until is None else [PricingModel.created_at <= until]))
                       .order_by(PricingModel.created_at.desc(), PricingModel.id.desc())).first()
    stored = json.loads(row.value_inputs_json or "{}") if row is not None else {}
    return stored if isinstance(stored, dict) else {}


def add(session: Session, proposal: Proposal, *, mode: Mode | None, ranges: dict | None, parts: list | None = None,
        show_comparison: bool = False, back: bool = False) -> PricingModel:
    """A new answer; the caller commits. `mode` None: nobody chose, and the proposal goes on following its workspace.
    `back`: a person chose just that, after an answer of its own. A typed start date goes along with every new answer."""
    return _row(session, proposal, {"v": 1, "mode": mode, "ranges": ranges} | ({"parts": parts, "show_comparison": show_comparison} if parts else {})
                | ({"back": True} if back else {}) | {key: value for key, value in newest(session, proposal.id).items() if key == START})


START = "start_date"  # the day a person typed for the start of the work, as YYYY-MM-DD


def start_date(session: Session | None, proposal: Proposal | None) -> date | None:
    """The day a person typed for the start of the work; None: nobody did, and weeks print."""
    session = session or (object_session(proposal) if proposal is not None else None)
    if session is None or proposal is None:
        return None
    try:
        return date.fromisoformat(newest(session, proposal.id)[START])
    except (KeyError, TypeError, ValueError):
        return None


def set_start_date(session: Session, proposal: Proposal, day: date | None) -> PricingModel:
    """The newest answer again with another start date, or with none; the caller commits."""
    kept = {key: value for key, value in newest(session, proposal.id).items() if key != START}
    return _row(session, proposal, ({"v": 1, "mode": None, "ranges": None} | kept) | ({START: day.isoformat()} if day else {}))


def _row(session: Session, proposal: Proposal, inputs: dict) -> PricingModel:
    now = datetime.now(timezone.utc)
    row = PricingModel(proposal_id=proposal.id, model_type=MODEL_TYPE, hourly_rate=0, deposit_percentage=0,
                       value_inputs_json=json.dumps(inputs), created_at=now, updated_at=now)
    session.add(row)
    return row


def can_type_prices(proposal: Proposal) -> bool:
    from app.services.commercial import is_marketplace  # deferred: commercial imports this module

    return proposal.proposal_template != "gov" and not is_marketplace(proposal) and not proposal.engine_offer_json


def typed_at(proposal: Proposal | None, session: Session | None = None) -> ModeLevel | None:
    """Where "I type the prices" was chosen for this proposal, or None when its prices are not typed."""
    session = session or (object_session(proposal) if proposal is not None else None)
    if proposal is None or session is None or not can_type_prices(proposal):
        return None
    mode = newest(session, proposal.id).get("mode")
    if mode is not None:
        return "proposal" if mode == "typed" else None
    if proposal.billing_rate_override is not None:
        return None
    return "workspace" if workspace_types_prices(session, proposal) else None


def types_prices(proposal: Proposal | None, session: Session | None = None) -> bool:
    return typed_at(proposal, session) is not None


def workspace_types_prices(session: Session, scope=None) -> bool:
    """`scope`: a proposal, an organization id or None, as get_org_settings takes it."""
    from app.services.settings_store import get_org_settings

    return get_org_settings(session, scope).estimation.default == TYPED_PRICES
