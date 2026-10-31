"""Upwork hourly payment terms: time-and-materials work on an Upwork-safe proposal is billed weekly through an Upwork
hourly contract, with no advance and no escrow. Fixed-price and engine-priced Upwork work keeps milestone escrow."""

from types import SimpleNamespace

import pytest

from app.schemas.company_profile import CompanyProfile
from app.schemas.payment_terms import PaymentTerms
from app.services import proposal_writer_service as pws
from app.services.charts import data as chart_data
from app.services.engagement import _payment_table, from_pricing_model, terms_from_pricing_text
from app.services.export_check.facts import resolve_terms
from app.services.export_check.model import ExportFacts
from app.services.export_check.runner import run
from tests.test_export_check_checks import doc, ids
from tests.test_payment_terms import model_380, prop, resolve

HOURLY_15 = ("Payment terms: Hoyack bills the hours worked each week through an Upwork hourly contract, with a weekly "
             "limit of 15 hours. There is no advance payment and no escrow.")
HOURLY = "Payment terms: Hoyack bills the hours worked each week through an Upwork hourly contract. There is no advance payment and no escrow."


def hourly(**over) -> PaymentTerms:
    return PaymentTerms(type="upwork_hourly", **over)


# --- the schema ------------------------------------------------------------------------------------------------------

def test_hourly_terms_never_carry_an_advance_or_net_days():
    terms = PaymentTerms(type="upwork_hourly", advance_percent=20, net_days=30)
    assert (terms.advance_percent, terms.net_days) == (0, None)


def test_weekly_limit_is_stored_only_when_set():
    assert "weekly_hours_limit" not in hourly().model_dump()
    assert hourly(weekly_hours_limit=15).model_dump()["weekly_hours_limit"] == 15
    assert "weekly_hours_limit" not in PaymentTerms(type="net", net_days=30).model_dump()


# --- the Pricing sentence and reading it back ----------------------------------------------------------------------------

def test_sentence_states_weekly_billing_the_limit_and_no_advance_or_escrow():
    assert pws._structured_payment_terms(hourly(weekly_hours_limit=15)) == HOURLY_15
    assert pws._structured_payment_terms(hourly()) == HOURLY
    assert pws._structured_payment_terms(hourly(review_days=5)) == HOURLY + " The client has 5 business days to review each delivery."


@pytest.mark.parametrize("terms", [hourly(), hourly(weekly_hours_limit=15), hourly(weekly_hours_limit=40, review_days=5)])
def test_sentence_reads_back_to_the_same_terms(terms):
    assert terms_from_pricing_text(pws._structured_payment_terms(terms)) == terms


# --- which Upwork terms a proposal gets ------------------------------------------------------------------------------------

def test_upwork_safe_time_and_materials_bills_weekly_with_the_model_pace_as_limit():
    r = resolve("t_and_m", proposal=prop(upwork_safe=True), cost_model=model_380())
    assert (r.terms, r.text, r.source) == (hourly(weekly_hours_limit=15), HOURLY_15, "upwork")
    assert resolve(None, proposal=prop(upwork_safe=True), cost_model=model_380()).terms.type == "upwork_hourly"  # auto is T&M


def test_upwork_safe_time_and_materials_before_pricing_has_no_limit():
    assert resolve("t_and_m", proposal=prop(upwork_safe=True)).terms == hourly()


def test_upwork_safe_fixed_price_keeps_milestone_escrow():
    r = resolve("fixed_price", proposal=prop(upwork_safe=True), cost_model=model_380())
    assert (r.terms.type, r.terms.advance_percent) == ("upwork_escrow", 20)


def test_non_upwork_terms_on_a_time_and_materials_upwork_proposal_become_hourly():
    stored = {"type": "deposit_monthly", "advance_percent": 20, "net_days": 30, "review_days": 5}
    r = resolve("t_and_m", proposal=prop(upwork_safe=True, payment_terms=stored), cost_model=model_380())
    assert r.terms == hourly(weekly_hours_limit=15, review_days=5)
    asked = PaymentTerms(type="net", advance_percent=10, net_days=45)
    assert resolve("t_and_m", proposal=prop(upwork_safe=True), payment_terms=asked).terms == hourly()


def test_explicit_upwork_escrow_is_kept_on_time_and_materials():
    stored = {"type": "upwork_escrow", "advance_percent": 25, "review_days": 5}
    r = resolve("t_and_m", proposal=prop(upwork_safe=True, payment_terms=stored), cost_model=model_380())
    assert r.terms == PaymentTerms.model_validate(stored)
    r = resolve("t_and_m", proposal=prop(upwork_safe=True), constraints="20% advance per milestone, the rest in Upwork escrow.")
    assert r.terms.type == "upwork_escrow" and r.terms.advance_percent == 20


def test_explicit_hourly_on_fixed_price_is_kept():
    r = resolve("fixed_price", proposal=prop(upwork_safe=True), payment_terms=hourly(weekly_hours_limit=10))
    assert r.terms == hourly(weekly_hours_limit=10)


def test_hourly_without_a_limit_takes_the_model_pace():
    r = resolve("t_and_m", proposal=prop(upwork_safe=True), payment_terms=hourly(), cost_model=model_380(recommended_weekly_hours=12.5))
    assert r.terms == hourly(weekly_hours_limit=13)


def test_not_upwork_safe_time_and_materials_is_unchanged():
    assert resolve("t_and_m").terms == PaymentTerms(type="deposit_monthly", advance_percent=20)


def test_early_request_terms_follow_the_method():
    proposal = prop(upwork_safe=True, pricing_method="t_and_m", campaign_ids_json="[]")
    request = pws.ProposalWriterRequest(payment_terms=PaymentTerms(type="deposit_monthly"))
    assert pws._resolve_payment_terms(request, proposal) == hourly()
    proposal.pricing_method = "fixed_price"
    assert pws._resolve_payment_terms(request, proposal).type == "upwork_escrow"


# --- export facts (what an export is checked against, and what the engine path prints) --------------------------------------

def draft(method="t_and_m", terms=None, engine_run_id=None):
    model = SimpleNamespace(pricing_method=method, payment_terms=terms)
    return SimpleNamespace(pricing_model=model, pricing="", engine_run_id=engine_run_id)


def test_facts_follow_the_drafts_pricing_method():
    proposal = prop(upwork_safe=True, payment_terms={"type": "deposit_monthly", "advance_percent": 20})
    assert resolve_terms(proposal, CompanyProfile(), draft()).type == "upwork_hourly"
    assert resolve_terms(proposal, CompanyProfile(), draft("fixed_price")).type == "upwork_escrow"
    unset = prop(upwork_safe=True)
    assert resolve_terms(unset, CompanyProfile(), draft(terms=hourly(weekly_hours_limit=15))) == hourly(weekly_hours_limit=15)


def test_facts_keep_escrow_where_billing_is_by_milestone():
    proposal = prop(upwork_safe=True, payment_terms={"type": "deposit_monthly", "advance_percent": 20})
    assert resolve_terms(proposal, CompanyProfile()).type == "upwork_escrow"  # engine and Gov engine paths pass no draft
    assert resolve_terms(proposal, CompanyProfile(), draft(engine_run_id="run-1")).type == "upwork_escrow"
    legacy = SimpleNamespace(pricing_model=None, pricing="", engine_run_id=None)
    assert resolve_terms(proposal, CompanyProfile(), legacy).type == "upwork_escrow"


# --- the schedule, the payment table and the chart -------------------------------------------------------------------------

def schedule(weeks=26, limit=15):
    return from_pricing_model(model_380(timeline_weeks=weeks), hourly(weekly_hours_limit=limit))


def test_schedule_bills_every_week_with_no_advance():
    s = schedule()
    assert [i.label for i in s.invoices] == [f"Week {n}" for n in range(1, 27)]
    assert [i.week for i in s.invoices] == list(range(1, 27))
    assert s.invoices[-1].cumulative == 66500 and sum(round(i.amount * 100) for i in s.invoices) == 6650000
    assert max(i.amount for i in s.invoices) - min(i.amount for i in s.invoices) <= 0.01


def test_a_part_week_finishes_the_plan():
    ms = [m.model_copy(update={"start_week": a, "end_week": b})
          for m, (a, b) in zip(model_380().milestones, [(0, 1.5), (1.5, 3), (3, 5), (5, 6.5)])]
    s = from_pricing_model(model_380(milestones=ms), hourly(weekly_hours_limit=15))
    assert [i.week for i in s.invoices] == [1, 2, 3, 4, 5, 6, 6.5]
    assert s.invoices[-1].amount == pytest.approx(s.invoices[0].amount / 2, abs=0.01)


def test_payment_table_lists_weeks_and_collapses_them():
    full = _payment_table(schedule(weeks=4), collapse=False).splitlines()
    assert full[2] == "| Week 1 | Weekly billing | $16,625 | $16,625 |"
    assert len(full) == 2 + 4
    collapsed = _payment_table(schedule(), collapse=True).splitlines()
    assert collapsed[2].startswith("| Week 1 | Weekly billing |")
    assert collapsed[3] == "| … | 24 more weekly billings | $61,384.62 | $63,942.31 |"
    assert collapsed[4].startswith("| Week 26 | Weekly billing |") and len(collapsed) == 5


def test_chart_groups_weekly_billing_by_month():
    spec = chart_data.investment_spec(schedule())
    assert [p["label"] for p in spec["points"]] == [f"Month {n}" for n in range(1, 7)]
    assert [p["when_label"] for p in spec["points"]] == ["Weeks 1–4", "Weeks 5–8", "Weeks 9–13", "Weeks 14–17", "Weeks 18–21", "Weeks 22–26"]
    assert [p["share"] for p in spec["points"]] == [16, 16, 19, 15, 15, 19]
    assert spec["points"][0]["trigger"] == "4 weekly billings"
    assert sum(round(p["amount"] * 100) for p in spec["points"]) == 6650000 and spec["points"][-1]["cumulative"] == 66500
    assert sum(p["share"] for p in spec["points"]) == 100
    assert spec["caption"] == chart_data.WEEKLY_INVESTMENT_CAPTION
    assert spec["title"] == "26 weekly billings over 6 months; the largest month is 19% of the fee"


# --- the export check -------------------------------------------------------------------------------------------------------

def facts(upwork_safe=True):
    return ExportFacts(format="pdf", upwork_safe=upwork_safe, payment_terms=hourly(weekly_hours_limit=15))


@pytest.mark.parametrize("upwork_safe", [True, False])
def test_the_hourly_sentence_passes_its_own_check(upwork_safe):
    assert ids(run(doc(("Pricing", HOURLY_15)), facts(upwork_safe))) == []


@pytest.mark.parametrize("wrong", [
    "100% of each milestone price is funded in Upwork escrow before the milestone starts.",
    "A 20% advance is paid through Upwork before work begins.",
    "Invoices are payable net 30.",
    "Payment is made by wire transfer.",
])
def test_milestone_escrow_advance_and_off_platform_wording_contradict_hourly(wrong):
    assert ids(run(doc(("Pricing", HOURLY_15 + " " + wrong)), facts())) == ["payment_conflict"]


# --- the policy -------------------------------------------------------------------------------------------------------------

def test_default_upwork_policy_names_both_upwork_payment_types():
    from app.services.company_profile import DEFAULT_PROFILE, UPWORK_PAYMENT_POLICY

    assert UPWORK_PAYMENT_POLICY in DEFAULT_PROFILE.policies
    assert "billed weekly through an Upwork hourly contract with no advance and no escrow" in UPWORK_PAYMENT_POLICY
    assert "milestone escrow" in UPWORK_PAYMENT_POLICY and "never ask for payment outside Upwork" in UPWORK_PAYMENT_POLICY
    assert not any("all payments run through Upwork milestone escrow" in p for p in DEFAULT_PROFILE.policies)


def test_migration_0008_rewords_the_stored_policy_only_where_unedited():
    import importlib.util
    import json
    from pathlib import Path

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel, create_engine, select

    from app.models import AgentConfig
    from app.services.company_profile import UPWORK_PAYMENT_POLICY

    path = Path(__file__).parents[1] / "alembic" / "versions" / "0008_upwork_hourly_policy.py"
    spec = importlib.util.spec_from_file_location("m0008", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.NEW == UPWORK_PAYMENT_POLICY and migration.down_revision == "0007"

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    stored = {"policies": ["No warranty.", migration.OLD, "No margins."], "past_performance": []}
    with Session(engine) as db:
        db.add(AgentConfig(name="Company profile", agent_key="company_profile", settings_json=json.dumps(stored)))
        db.add(AgentConfig(name="Writer", agent_key="writer", settings_json=json.dumps({"policies": [migration.OLD]})))
        db.commit()

    def migrate(step):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            step()

    def policies(key):
        with Session(engine) as db:
            return json.loads(db.exec(select(AgentConfig).where(AgentConfig.agent_key == key)).one().settings_json)["policies"]

    migrate(migration.upgrade)
    assert policies("company_profile") == ["No warranty.", UPWORK_PAYMENT_POLICY, "No margins."]
    assert policies("writer") == [migration.OLD]  # only the company profile row
    migrate(migration.upgrade)  # idempotent
    assert policies("company_profile") == ["No warranty.", UPWORK_PAYMENT_POLICY, "No margins."]
    migrate(migration.downgrade)
    assert policies("company_profile") == stored["policies"]
