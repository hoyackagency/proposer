"""The organization's document defaults for a new proposal (Settings, Proposals, Documents and Contract).

A creating request that leaves a field out (or sends null) takes the organization's value; a request that sends a value
keeps it, even one equal to the model's column default. The column defaults stay for the database and are not read here.
"""

import json

from sqlmodel import Session

from app.core import auth
from app.models import Proposal
from app.schemas.campaign import CampaignCreate
from app.schemas.offering import OfferingCreate
from app.schemas.org_settings import TYPED_PRICES
from app.services.planning_documents import templates
from app.services.settings_store import get_org_settings, organization_for

CREATION_DEFAULT_FIELDS: tuple[str, ...] = (
    "proposal_template", "document_profile", "bidding_methodology", "pricing_method", "upwork_safe",
    "include_charts", "include_glance", "include_visuals", "hide_scope_limitations", "source_backed", "msa_template",
)


def sent_fields(payload, fields: tuple[str, ...] = CREATION_DEFAULT_FIELDS) -> set[str]:
    """The creation-default fields the request sent with a value (an omitted field or an explicit null is not sent)."""
    return {name for name in fields if name in payload.model_fields_set and getattr(payload, name, None) is not None}


# Resolved when the writer prices, not stored on the row: an omitted method stays "auto", so an attached campaign's or
# offering's method still wins and the organization's applies after them
# (app.services.proposal_writer_service.effective_pricing_method).
RESOLVED_AT_WRITE: frozenset[str] = frozenset({"pricing_method"})


def apply_creation_defaults(session: Session, proposal: Proposal, *, sent: set[str]) -> None:
    """Sets every CREATION_DEFAULT_FIELDS field not in `sent` from the proposal's organization, except those in
    RESOLVED_AT_WRITE. Call it before apply_support_default and stamp_new_proposal, so the snapshot sees the final values.
    A proposal not yet flushed has no organization when the session is scoped, so a missing one resolves to the
    session's."""
    organization_id = organization_for(session, proposal.organization_id)
    settings = get_org_settings(session, organization_id)
    values = settings.document_defaults.model_dump()
    values["msa_template"] = settings.contract.default_msa_template
    for name in CREATION_DEFAULT_FIELDS:
        if name not in sent and name not in RESOLVED_AT_WRITE:
            setattr(proposal, name, values[name])
    # Before the first flush a membership-bound request has only the session flag.
    if ("planning_document_kinds" not in sent and not proposal.planning_document_kinds
            and proposal.membership_id is None and not session.info.get("private_only")):
        kinds, cap = templates.creation_fill(session, organization_id, proposal.document_profile,
                                             proposal.bidding_methodology)
        proposal.planning_document_kinds_json = json.dumps(kinds)
        if proposal.max_block_hours is None:
            proposal.max_block_hours = cap


class MissingCampaignRate(ValueError):
    """The workspace has no commercial rate to inherit for a new campaign or offering."""


def campaign_billing_rate(session: Session, payload: CampaignCreate | OfferingCreate) -> float:
    if "default_billing_rate" in payload.model_fields_set:
        return payload.default_billing_rate
    organization_id = organization_for(session, None)
    if organization_id is None or auth.organization_kind(organization_id) not in ("client", "partner"):
        return payload.default_billing_rate
    settings = get_org_settings(session, organization_id)
    rate = settings.commercial.default_billing_rate
    if rate is None and settings.estimation.default == TYPED_PRICES:
        return 0  # nobody works out a price from it, and no built-in rate stands in for it
    if rate is None:
        raise MissingCampaignRate("Enter a billing rate or set the default billing rate in workspace settings.")
    return rate
