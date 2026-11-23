"""Builds the defaults a proposal is stamped with (spec 7.5) from today's sources.

Payment terms come from the organization's profile, quote terms from `QuoteTerms()` and the MSA part from today's
literals; the settings version is the one the profile was read at. Later steps switch the sources to `OrgSettings`.

The readers below give the payment, quote and MSA resolvers their bottom layer from the stored snapshot. A proposal
with no snapshot (created before the deploy and not yet backfilled) resolves exactly as today, with a warning.
"""
import logging
from uuid import UUID

from sqlmodel import Session

from app.models import Proposal
from app.schemas.defaults_snapshot import DefaultsSnapshot, MsaFieldDefaults
from app.schemas.payment_terms import PaymentTerms
from app.schemas.quote import QuoteTerms
from app.services import settings_store
from app.services.company_profile import get_profile

logger = logging.getLogger(__name__)

LEGACY_MSA_DEFAULTS = MsaFieldDefaults(
    effective_date="the date of the last signature below",
    sow_date="the Effective Date",
    governing_law_state="Texas",
    forum_location="Bexar County, Texas",
    initial_term_months=12,
    renewal_term_months=12,
    termination_notice_days=30,
    transition_assistance_days=30,
    early_termination_payment_days=30,
    strategic_extension_months=6,
    material_transition_percent=25,
    hoyack_project_manager="Brandon Cross",
    development_price_definition="the total fees paid and payable under all Statements of Work issued under this Agreement",
    hoyack_content_definition=(
        "the Development Tools and any other software, data, materials or content that Hoyack owns or licenses "
        "independently of this Agreement and provides in connection with the Services"
    ),
    client_content_definition="all data, content, materials, trademarks and information that Client or its agents provide to Hoyack in connection with this Agreement",
)


def settings_version(session: Session, organization_id: UUID | None) -> int:
    """The organization's settings version: the only call into the store's versions."""
    return settings_store.current_version(session, organization_id)


def current_defaults(session: Session, organization_id: UUID | None) -> DefaultsSnapshot:
    """The defaults that apply today to a proposal of the organization. It never writes."""
    return DefaultsSnapshot(
        settings_version=settings_version(session, organization_id),
        payment_terms=get_profile(session, organization_id).default_payment_terms,
        quote_terms=QuoteTerms(),
        msa_fields=LEGACY_MSA_DEFAULTS,
    )


def stamp_new_proposal(session: Session, proposal: Proposal) -> None:
    """Stamp a proposal that is about to be added with the defaults that apply today. A snapshot already present is kept.

    A proposal not yet flushed has no organization when the session is scoped (the before-flush hook assigns the
    session's), so a missing one resolves to the session's, as `organization_for` does for None. The whole dict is
    assigned: the JSON column is not mutable in place.
    """
    if proposal.defaults_snapshot is None:
        organization_id = settings_store.organization_for(session, proposal.organization_id)
        proposal.defaults_snapshot = current_defaults(session, organization_id).model_dump(mode="json")


def _snapshot(proposal: Proposal) -> DefaultsSnapshot | None:
    """The proposal's snapshot; None, with a warning, when the column is null (the legacy fallback the readers take)."""
    snapshot = proposal.defaults
    if snapshot is None:
        logger.warning("proposal %s has no defaults_snapshot; run python -m scripts.defaults_snapshot_backfill", proposal.id)
    return snapshot


def snapshot_payment_terms(proposal: Proposal, fallback: PaymentTerms | None) -> PaymentTerms | None:
    """The snapshot's payment terms (before the Upwork conversion); `fallback` only when the proposal has no snapshot."""
    snapshot = _snapshot(proposal)
    return fallback if snapshot is None else snapshot.payment_terms


def snapshot_quote_terms(proposal: Proposal) -> QuoteTerms:
    """The snapshot's quote terms, else today's `QuoteTerms()`."""
    snapshot = _snapshot(proposal)
    return QuoteTerms() if snapshot is None else snapshot.quote_terms


def snapshot_msa_defaults(proposal: Proposal | None) -> MsaFieldDefaults:
    """The snapshot's MSA defaults, else today's literals. No proposal (a bare template fill) has no snapshot to read."""
    snapshot = _snapshot(proposal) if proposal is not None else None
    return LEGACY_MSA_DEFAULTS if snapshot is None else snapshot.msa_fields
