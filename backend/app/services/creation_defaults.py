"""The organization's document defaults for a new proposal (Settings, Proposals, Documents and Contract).

A creating request that leaves a field out (or sends null) takes the organization's value; a request that sends a value
keeps it, even one equal to the model's column default. The column defaults stay for the database and are not read here.
"""

from sqlmodel import Session

from app.models import Proposal
from app.services.settings_store import get_org_settings, organization_for

CREATION_DEFAULT_FIELDS: tuple[str, ...] = (
    "proposal_template", "document_profile", "bidding_methodology", "pricing_method", "upwork_safe",
    "include_charts", "include_glance", "include_visuals", "hide_scope_limitations", "source_backed", "msa_template",
)


def sent_fields(payload, fields: tuple[str, ...] = CREATION_DEFAULT_FIELDS) -> set[str]:
    """The creation-default fields the request sent with a value (an omitted field or an explicit null is not sent)."""
    return {name for name in fields if name in payload.model_fields_set and getattr(payload, name, None) is not None}


def apply_creation_defaults(session: Session, proposal: Proposal, *, sent: set[str]) -> None:
    """Sets every CREATION_DEFAULT_FIELDS field not in `sent` from the proposal's organization. Call it before
    apply_support_default and stamp_new_proposal, so the snapshot sees the final values. A proposal not yet flushed has no
    organization when the session is scoped, so a missing one resolves to the session's."""
    settings = get_org_settings(session, organization_for(session, proposal.organization_id))
    values = settings.document_defaults.model_dump()
    values["msa_template"] = settings.contract.default_msa_template
    for name in CREATION_DEFAULT_FIELDS:
        if name not in sent:
            setattr(proposal, name, values[name])
