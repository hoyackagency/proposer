"""Payment, quote and MSA readers take their bottom layer from the proposal's defaults snapshot (spec 7.5)."""
import json
import logging
from decimal import Decimal
from types import SimpleNamespace

from sqlmodel import Session

from app.models import Proposal
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import EngagementTerm
from app.schemas.quote import QuoteTerms
from app.services import msa_fields, quote
from app.services.company_profile import get_profile, save_profile
from app.services.defaults_snapshot import current_defaults
from app.services.engine_runs.service import current_commercial
from app.services.export_check.facts import resolve_terms
from app.services.msa_fields import msa_values_and_gaps
from app.services.settings_store import get_org_settings
from tests.identity_fixtures import with_contract
from tests.settings_fixtures import make_proposal

TODAYS_MSA_VALUES = {
    "effective_date": "the date of the last signature below",
    "sow_date": "the Effective Date",
    "governing_law_state": "Texas",
    "forum_location": "Bexar County, Texas",
    "initial_term_months": "twelve (12)",
    "renewal_term_months": "twelve (12)",
    "termination_notice_days": "thirty (30)",
    "transition_assistance_days": "thirty (30)",
    "early_termination_payment_days": "thirty (30)",
    "strategic_extension_months": "six (6)",
    "material_transition_percent": "25",
    "hoyack_project_manager": "Brandon Cross",
    "development_price_definition": "the total fees paid and payable under all Statements of Work issued under this Agreement",
    "hoyack_content_definition": (
        "the Development Tools and any other software, data, materials or content that Hoyack owns or licenses "
        "independently of this Agreement and provides in connection with the Services"
    ),
    "client_content_definition": "all data, content, materials, trademarks and information that Client or its agents provide to Hoyack in connection with this Agreement",
}


def stamped_proposal(session: Session, payment: PaymentTerms | None = None, msa: dict | None = None,
                     organization_id=None) -> Proposal:
    """A committed proposal whose snapshot is today's defaults with the given payment terms and MSA values merged in."""
    proposal = make_proposal(session, organization_id)
    snapshot = current_defaults(session, organization_id).model_dump(mode="json")
    if payment is not None:
        snapshot["payment_terms"] = payment.model_dump(mode="json")
    if msa:
        snapshot["msa_fields"] = {**snapshot["msa_fields"], **msa}
    proposal.defaults_snapshot = snapshot
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal


def draft_with_term(months: int, then: str = "renew"):
    """A draft whose pricing model carries an engagement term (all `effective_terms` reads of a draft)."""
    return SimpleNamespace(pricing_model=SimpleNamespace(engagement_term=EngagementTerm(initial_months=months, then=then)))


def test_export_reads_the_snapshot_not_the_live_defaults(db_session, monkeypatch):
    p = stamped_proposal(db_session, payment=PaymentTerms(type="deposit_monthly", advance_percent=20))
    save_profile(db_session, get_profile(db_session, None).model_copy(update={
        "default_payment_terms": PaymentTerms(type="deposit_monthly", advance_percent=50, net_days=45)}))
    contract = get_org_settings(db_session, None).contract
    with_contract(db_session, None, msa_field_defaults={**contract.msa_field_defaults.model_dump(),
                                                        "governing_law_state": "Ohio"})
    assert resolve_terms(p, get_profile(db_session, None), None).advance_percent == 20
    assert quote.effective_terms(p, None) == QuoteTerms()                       # the snapshot's 12 / renew / labor_only
    assert msa_values_and_gaps(p, None, None)[0]["governing_law_state"] == "Texas"
    assert current_commercial(db_session, p).advance_percent == Decimal("20")


def test_the_snapshot_quote_terms_are_the_bottom_layer(db_session):
    p = stamped_proposal(db_session)
    snapshot = dict(p.defaults_snapshot)
    snapshot["quote_terms"] = QuoteTerms(term_months=6, renewal="end").model_dump(mode="json")
    p.defaults_snapshot = snapshot
    assert quote.effective_terms(p, None) == QuoteTerms(term_months=6, renewal="end")


def test_higher_layers_still_win_over_the_snapshot(db_session):
    p = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=20, net_days=30))
    p.payment_terms_json = PaymentTerms(type="net", advance_percent=10, net_days=15).model_dump_json()
    p.msa_fields_json = json.dumps({"governing_law_state": "Delaware"})
    assert resolve_terms(p, get_profile(db_session, None), None).advance_percent == 10
    assert msa_values_and_gaps(p, None, None)[0]["governing_law_state"] == "Delaware"
    assert quote.effective_terms(p, draft_with_term(24)) == QuoteTerms(term_months=24, renewal="renew")
    assert current_commercial(db_session, p).advance_percent == Decimal("10")


def test_upwork_conversion_runs_last_and_never_touches_the_snapshot(db_session):
    p = stamped_proposal(db_session, payment=PaymentTerms(type="deposit_monthly", advance_percent=20))
    p.upwork_safe = True
    assert resolve_terms(p, get_profile(db_session, None), None).type == "upwork_escrow"
    assert p.defaults_snapshot["payment_terms"]["type"] == "deposit_monthly"
    p.upwork_safe = False
    assert resolve_terms(p, get_profile(db_session, None), None).type == "deposit_monthly"


def test_msa_snapshot_numbers_print_with_todays_wording(db_session):
    p = stamped_proposal(db_session, msa={"initial_term_months": 24, "termination_notice_days": 45})
    values = msa_values_and_gaps(p, None, None)[0]
    assert values["initial_term_months"] == "twenty-four (24)" and values["termination_notice_days"] == "forty-five (45)"
    assert "commitment_package" not in p.defaults_snapshot["msa_fields"]


def test_a_stamped_proposal_with_todays_defaults_resolves_as_today(db_session):
    p = stamped_proposal(db_session)
    profile = get_profile(db_session, None)
    assert resolve_terms(p, profile, None) == profile.default_payment_terms
    assert quote.effective_terms(p, None) == QuoteTerms()
    assert msa_values_and_gaps(p, None, None) == msa_values_and_gaps(make_proposal(db_session, None), None, None)


def test_a_null_snapshot_resolves_as_today_and_warns(db_session, caplog):
    p = make_proposal(db_session, None)                                                # defaults_snapshot None
    with caplog.at_level(logging.WARNING, logger="app.services.defaults_snapshot"):
        assert resolve_terms(p, get_profile(db_session, None), None) == get_profile(db_session, None).default_payment_terms
        assert msa_values_and_gaps(p, None, None)[0]["initial_term_months"] == "twelve (12)"
        assert quote.effective_terms(p, None) == QuoteTerms()
        assert current_commercial(db_session, p).advance_percent == Decimal("20")       # no default: today's 20
    assert p.defaults_snapshot is None
    assert f"proposal {p.id} has no defaults_snapshot; run python -m scripts.defaults_snapshot_backfill" in caplog.text


def test_msa_without_a_proposal_prints_the_legacy_defaults_without_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="app.services.defaults_snapshot"):
        values = msa_values_and_gaps(None, None, None)[0]
    assert {key: values[key] for key in TODAYS_MSA_VALUES} == TODAYS_MSA_VALUES
    assert "defaults_snapshot" not in caplog.text
