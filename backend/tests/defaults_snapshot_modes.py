"""The three states a proposal's defaults can be in when a document is rendered (Unified Settings step 4).

Golden documents must be byte-identical in all of them: before the backfill (`unstamped`, the legacy fallback), after it
(`backfilled`), and after the live defaults changed (`backfilled_then_live_changed`: the stamp, not the live source,
decides what prints).
"""
from app.models import Proposal
from app.schemas.defaults_snapshot import DefaultsSnapshot
from app.schemas.payment_terms import PaymentTerms
from app.services import company_profile, defaults_snapshot, msa_fields

MODES = ("unstamped", "backfilled", "backfilled_then_live_changed")

CHANGED_PAYMENT_TERMS = PaymentTerms(type="deposit_monthly", advance_percent=50, net_days=45)
CHANGED_MSA = {"governing_law_state": "Ohio", "initial_term_months": "six (6)"}


def _clear_snapshot(session, proposal: Proposal) -> None:
    """Make the proposal unstamped, as one created before the deploy."""
    proposal.defaults_snapshot = None
    session.add(proposal)
    session.commit()
    session.refresh(proposal)


def apply_mode(session, proposal: Proposal, mode: str, monkeypatch) -> None:
    """Put the proposal (and, for the last mode, the live sources) into the mode's state. Idempotent per call."""
    assert mode in MODES, mode
    _clear_snapshot(session, proposal)
    if mode == "unstamped":
        return
    defaults_snapshot.backfill(session)
    session.refresh(proposal)
    assert proposal.defaults is not None
    if mode == "backfilled":
        return

    assert proposal.defaults.payment_terms != CHANGED_PAYMENT_TERMS  # the stamp must differ from the live change below
    profile = company_profile.get_profile(session, proposal.organization_id)
    company_profile.save_profile(
        session, profile.model_copy(update={"default_payment_terms": CHANGED_PAYMENT_TERMS}),
        organization_id=proposal.organization_id)
    for key, value in CHANGED_MSA.items():
        monkeypatch.setitem(msa_fields.DEFAULTS, key, value)

    def changed_defaults(_session, organization_id) -> DefaultsSnapshot:
        stamped = original(_session, organization_id)
        msa = stamped.msa_fields.model_copy(update={"governing_law_state": "Ohio", "initial_term_months": 6})
        return stamped.model_copy(update={"payment_terms": CHANGED_PAYMENT_TERMS, "msa_fields": msa})

    original = defaults_snapshot.current_defaults
    monkeypatch.setattr(defaults_snapshot, "current_defaults", changed_defaults)
    session.refresh(proposal)
