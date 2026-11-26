"""One payment-terms default per pricing method, read from the organization's settings; the sentences the writer prints
are generated from those values (Unified Settings step 5, Task 6)."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

import app.services.proposal_writer_service as pws
from app.models import PricingModel, Proposal
from app.schemas.org_settings import FixedPriceTerms, HourlyTerms, MethodPaymentTerms, SubscriptionTerms
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services.commercial import hourly_terms_sentence, org_default_terms, subscription_prompt_sentence
from app.services.defaults_snapshot import changed_fields, current_defaults, stamp_new_proposal
from app.services.engagement import LEGACY_TERMS_SENTENCES, terms_from_pricing_text
from app.services.engine_runs.service import current_commercial
from app.services.settings_store import get_org_settings
from tests.settings_fixtures import (  # noqa: F401
    ACME, HOYACK_SETTINGS, http, make_proposal, owner_client, signed_in, with_commercial, with_internal_pricing,
)

# What the parser read the deleted literals as before this change (tests/test_engagement_terms.py and
# tests/test_payment_terms.py at the base): the hourly sentence is today's deposit and accrual, and the subscription
# sentence before pricing names no fee, so it gives no terms (and no payment table).
EXPECTED_LEGACY_TERMS = {
    LEGACY_TERMS_SENTENCES[0]: PaymentTerms(type="deposit_monthly", advance_percent=20),
    LEGACY_TERMS_SENTENCES[1]: None,
}

# Step 4 stores no payment terms in the snapshot at the seed, for either method (owner ruling Q1: the builder is kept).
SNAPSHOT_TERMS_BEFORE = {"t_and_m": None, "fixed_price": None}

CHANGED_TERMS = MethodPaymentTerms(hourly=HourlyTerms(advance_percent=25, net_days=None),
                                   fixed_price=FixedPriceTerms(deposit_percent=10, net_days=45),
                                   subscription=SubscriptionTerms(net_days=30))


def prop(**kw):
    return SimpleNamespace(**{"payment_terms": None, "upwork_safe": False, "pricing_method": "auto", "notes": None, **kw})


def resolve(method, commercial, constraints="", *, proposal=None):
    return pws.resolve_payment_terms(ProposalWriterRequest(pricing_method=method), proposal or prop(), [], constraints,
                                     commercial)


def test_defaults_per_method_under_hoyack():
    c = HOYACK_SETTINGS.commercial
    assert org_default_terms(c, "t_and_m") == PaymentTerms(type="deposit_monthly", advance_percent=20)
    assert org_default_terms(c, "fixed_price") == PaymentTerms(type="net", advance_percent=20, net_days=30)
    assert org_default_terms(c, "value_pricing") == org_default_terms(c, "license") == org_default_terms(c, "t_and_m")
    assert org_default_terms(c, "subscription") is None


def test_generated_sentences_equal_the_old_literals_under_hoyack():
    c = HOYACK_SETTINGS.commercial
    assert hourly_terms_sentence(c) == LEGACY_TERMS_SENTENCES[0]  # the old PRICING_PAYMENT_TERMS text
    assert subscription_prompt_sentence(c) == LEGACY_TERMS_SENTENCES[1]  # the old SUBSCRIPTION_PROMPT_TERMS text


def test_sentences_follow_the_settings():
    c = HOYACK_SETTINGS.commercial.model_copy(update={"payment_terms": CHANGED_TERMS})
    assert "invoice 25% of the approved project budget up front" in hourly_terms_sentence(c)
    assert "invoices are due within 30 days" in subscription_prompt_sentence(c)
    assert resolve("fixed_price", c).terms == PaymentTerms(type="net", advance_percent=10, net_days=45)
    assert resolve("fixed_price", c, constraints="payment at each milestone").terms.advance_percent == 0  # gate rule kept
    assert resolve("subscription", c).text == subscription_prompt_sentence(c)
    assert resolve("t_and_m", c).text == hourly_terms_sentence(c)


def test_subscription_fee_terms_take_the_subscription_due_days():
    from tests.test_payment_terms import model_sub

    c = HOYACK_SETTINGS.commercial.model_copy(update={"payment_terms": CHANGED_TERMS})
    terms = pws.resolve_payment_terms(ProposalWriterRequest(pricing_method="subscription"), prop(), [], "", c,
                                      cost_model=model_sub()).terms
    assert terms == PaymentTerms(type="monthly_fee", advance_percent=0, net_days=30, monthly_amount=22750, term_months=6)


@pytest.mark.parametrize("sentence", LEGACY_TERMS_SENTENCES)
def test_old_sentences_still_parse_after_a_change(db_session, sentence):
    # with hourly advance changed to 25, the parser still reads an old draft's sentence to the old terms
    changed = with_commercial(db_session, payment_terms=CHANGED_TERMS.model_dump())
    assert hourly_terms_sentence(changed) != LEGACY_TERMS_SENTENCES[0]
    assert terms_from_pricing_text(sentence) == EXPECTED_LEGACY_TERMS[sentence]
    assert terms_from_pricing_text("| x |\n\n" + sentence + "\n\nAdditional work is billed at the rate.") == EXPECTED_LEGACY_TERMS[sentence]


def test_upwork_conversion_runs_once_last():
    # upwork_safe t_and_m proposal -> upwork_hourly; the org default never reaches the text
    c = HOYACK_SETTINGS.commercial.model_copy(update={"payment_terms": CHANGED_TERMS})
    r = resolve("t_and_m", c, proposal=prop(upwork_safe=True))
    assert (r.terms.type, r.source) == ("upwork_hourly", "upwork")
    assert r.text == pws._structured_payment_terms(r.terms)
    assert "25%" not in r.text and "deposit" not in r.text


def test_snapshot_terms_equal_step4_on_day_one(db_session):
    # owner ruling Q1: the builder is unchanged
    assert current_defaults(db_session, None).payment_terms is None  # under Hoyack settings
    today = current_defaults(db_session, None)
    for method, before in SNAPSHOT_TERMS_BEFORE.items():
        proposal = Proposal(client_id=make_proposal(db_session, None).client_id, title=method, pricing_method=method)
        stamp_new_proposal(db_session, proposal)
        assert proposal.defaults_snapshot["payment_terms"] is before
        assert "payment_terms" not in changed_fields(proposal.defaults, today)  # drift reports no "Payment terms" change
    with_commercial(db_session, payment_terms=CHANGED_TERMS.model_copy(
        update={"hourly": HourlyTerms(advance_percent=25, net_days=10)}).model_dump())
    assert current_defaults(db_session, None).payment_terms == PaymentTerms(type="deposit_monthly", advance_percent=25, net_days=10)


def test_engine_commercial_reads_settings(db_session):
    proposal = make_proposal(db_session, None)
    with_internal_pricing(db_session, rate_floor=190, upwork_fee_percent=12)
    commercial = current_commercial(db_session, proposal)
    assert (commercial.rate_floor, commercial.upwork_fee_percent, commercial.advance_percent) == (
        Decimal("190"), Decimal("12"), Decimal("20"))
    # the stored run's parsing defaults never stand in: the service stamps all three values itself
    assert {"rate_floor", "upwork_fee_percent", "advance_percent"} <= commercial.model_fields_set


def test_engine_advance_and_terms_text_follow_what_the_snapshot_records(db_session):
    from app.services.engine_pricing import payment_terms_text

    stamped = make_proposal(db_session, None)
    stamp_new_proposal(db_session, stamped)  # at the seed the snapshot records no terms: the hourly terms at the seed
    db_session.add(stamped)
    db_session.commit()
    unstamped = make_proposal(db_session, None)  # no snapshot: step 4's fallback reads the live hourly terms
    with_commercial(db_session, payment_terms=CHANGED_TERMS.model_dump())
    for method in ("t_and_m", "fixed_price"):
        stamped.pricing_method = unstamped.pricing_method = method
        assert current_commercial(db_session, stamped).advance_percent == Decimal("20")
        assert payment_terms_text(db_session, stamped) == LEGACY_TERMS_SENTENCES[0]  # the deposit row and the text agree
        assert current_commercial(db_session, unstamped).advance_percent == Decimal("25")
        assert payment_terms_text(db_session, unstamped) == hourly_terms_sentence(get_org_settings(db_session, None).commercial)


def test_planning_deposit_follows_fixed_price_deposit(db_session):
    from app.services.planning_writer_service import allowed_amounts, planning_payment_terms
    from app.services.pricing.planning import price_planning_scope
    from app.services.pricing_service import save_planning_pricing
    from tests.test_planning_writer import RULES, saas_scope

    proposal = make_proposal(db_session, None)
    commercial = with_commercial(db_session, payment_terms=HOYACK_SETTINGS.commercial.payment_terms.model_copy(
        update={"fixed_price": FixedPriceTerms(deposit_percent=25, net_days=30)}).model_dump())
    table = price_planning_scope(saas_scope(), 150, rules=RULES)
    sentence = planning_payment_terms(table, hourly_terms_sentence(commercial), commercial)
    assert "invoice 25% of the fixed planning fee ($3,750)" in sentence and "remaining $11,250" in sentence
    assert allowed_amounts(table, commercial) == {15000, 3750, 11250}
    record = save_planning_pricing(db_session, proposal.id, table)
    assert (record.deposit_percentage, record.deposit_amount) == (0.25, 3750)
    assert db_session.get(PricingModel, record.id).deposit_percentage == 0.25


def test_company_profile_view_maps_hourly_terms(owner_client, db_session):
    # GET /company-profile at the seed -> default_payment_terms is None (as today)
    profile = owner_client.get("/api/v1/company-profile").json()
    assert profile["default_payment_terms"] is None
    changed = {**profile, "default_payment_terms": {"type": "deposit_monthly", "advance_percent": 25, "net_days": 10}}
    put = owner_client.put("/api/v1/company-profile", json=changed)
    assert put.status_code == 200, put.text
    assert put.json()["default_payment_terms"] == {**put.json()["default_payment_terms"], "type": "deposit_monthly",
                                                   "advance_percent": 25, "net_days": 10}
    db_session.expire_all()
    assert get_org_settings(db_session, ACME).commercial.payment_terms.hourly == HourlyTerms(advance_percent=25, net_days=10)
    net = {**profile, "default_payment_terms": {"type": "net", "advance_percent": 10, "net_days": 45}}
    refused = owner_client.put("/api/v1/company-profile", json=net)
    assert refused.status_code == 422
    assert refused.json()["detail"] == ("default_payment_terms must be deposit_monthly. "
                                        "Set payment terms by pricing method in Settings.")
    assert get_org_settings(db_session, ACME).commercial.payment_terms.hourly == HourlyTerms(advance_percent=25, net_days=10)


def test_planning_guard_rechecks_a_stored_draft_at_the_deposit_it_states():
    """Fix round 1: an edit, regeneration or revision rest re-checks a stored planning draft against the deposit its
    own pricing sentence states, not today's fixed-price deposit; the live deposit is only for a draft that states none."""
    from app.services.planning_writer_service import (
        UNEXPECTED_PRICE_REASON, planning_payment_terms, render_planning_pricing_markdown, stated_deposit,
    )
    from app.services.pricing.planning import price_planning_scope
    from tests.test_planning_writer import RULES, narrative, saas_scope

    at_20 = HOYACK_SETTINGS.commercial
    at_25 = at_20.model_copy(update={"payment_terms": at_20.payment_terms.model_copy(
        update={"fixed_price": FixedPriceTerms(deposit_percent=25, net_days=30)})})
    table = price_planning_scope(saas_scope(), 150, rules=RULES)
    extra = {"planning_table": table.model_dump()}
    written_at_20 = render_planning_pricing_markdown(table, planning_payment_terms(table, hourly_terms_sentence(at_20), at_20))
    assert stated_deposit(table, written_at_20) == 3000

    # Written at 20% ($3,000 / $12,000); the owner then moved the fixed-price deposit to 25%.
    assert pws._planning_review(narrative(pricing=written_at_20), extra, at_25) == (None, None, {"review_reasons": []})
    # The draft's own split is still the only one allowed: a stray figure, or today's 25% split, is flagged.
    status, error, fields = pws._planning_review(
        narrative(pricing=written_at_20, executive_summary="A $3,750 deposit starts the work."), extra, at_25)
    assert (status, fields) == ("needs_review", {"review_reasons": ["executive_summary: $3,750"]})
    assert error == f"{UNEXPECTED_PRICE_REASON}: executive_summary: $3,750"

    # A draft whose terms the request replaced states no deposit: the live deposit applies, as for a new run.
    custom = render_planning_pricing_markdown(table, "Payment terms: net 30 on delivery.")
    assert stated_deposit(table, custom) is None
    _, _, fields = pws._planning_review(narrative(pricing=custom, executive_summary="Deposit $3,750."), extra, at_25)
    assert fields == {"review_reasons": []}
    # A sentence whose amount does not match its own percent is not trusted either.
    forged = written_at_20.replace("($3,000)", "($4,500)")
    assert stated_deposit(table, forged) is None
