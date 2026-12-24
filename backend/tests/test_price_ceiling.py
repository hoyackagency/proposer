"""No amount a client reads is above the whole price, and Regenerate Pricing leaves the letter as it is."""
import re
import time
from types import SimpleNamespace

import pytest

from app.schemas.payment_terms import PaymentTerms
from app.services import engagement
from app.services import proposal_writer_service as pws
from app.services.export_check.checks import check_stray_dollars
from app.services.export_check.model import ExportFacts, ExportText, Section
from tests.test_budget_statement import draft
from tests.test_payment_terms import finalize, prop, resolve, seed, session  # noqa: F401
from tests.test_plan_pace import plan

HOURLY = "Payment terms: Hoyack will invoice 20% of the approved project budget up front as a project deposit. After kickoff, Hoyack will "


def highest(text: str) -> float:
    return max(float(a.replace(",", "")) for a in re.findall(r"\$(\d[\d,]*(?:\.\d+)?)", text))


@pytest.mark.parametrize("asked", [dict(target_monthly_budget=5000), dict(constraints="Monthly cap applies."), dict(discovery="A monthly cap, please.")])
def test_a_short_job_names_no_ceiling(asked):
    answer = resolve("t_and_m", cost_model=plan(), **asked)
    assert answer.terms.monthly_ceiling is None and "will not exceed" not in answer.text


def test_the_walks_job_names_nothing_above_its_price(session):  # noqa: F811
    d = finalize(session, seed(session), plan(), method="t_and_m", target_monthly_budget=5000)
    assert "will not exceed" not in d.pricing and "send one final invoice" in d.pricing
    assert highest(d.pricing.replace("up to $5,000/month", "")) == 3000
    assert "This monthly burn ($3,000) is within your stated monthly budget of $5,000." in d.executive_summary


@pytest.mark.parametrize("hours,ends,ceiling", [
    ((380,), (26,), 6400),     # 1,461.54 a week, not 1,500
    ((60,), (10,), 2600),      # 6 hours a week, not 15
    ((60,), (8.2,), 3200),     # the weeks that are billed, so the invoices always fit under it
    ((60,), (4.5,), 5800),
    ((60,), (4.33,), None),
    ((10,), (1,), None),
])
@pytest.mark.parametrize("advance", [0, 20])
def test_a_longer_job_gets_the_month_its_plan_holds(hours, ends, ceiling, advance):
    model = plan(hours, ends)
    terms = resolve("t_and_m", cost_model=model, target_monthly_budget=9000).terms.model_copy(update={"advance_percent": advance})
    assert terms.monthly_ceiling == ceiling
    invoices = engagement.from_pricing_model(model, terms).invoices
    assert sum(i.amount for i in invoices) == pytest.approx(model.total_budget)
    assert all(i.amount <= (ceiling or model.total_budget) for i in invoices if i.label != "Deposit")


def test_a_ceiling_somebody_set_stays_only_below_the_price():
    high, low = (PaymentTerms(type="deposit_monthly", advance_percent=20, monthly_ceiling=c) for c in (3000, 2500))
    stored = prop(payment_terms=high.model_dump())
    for answer in (resolve("t_and_m", cost_model=plan(), payment_terms=high), resolve("t_and_m", cost_model=plan(), proposal=stored)):
        assert answer.terms.monthly_ceiling is None and "will not exceed" not in answer.text
    assert resolve("t_and_m", cost_model=plan(), payment_terms=low).terms == low


def test_other_ways_to_charge_keep_their_terms():
    fee = plan((260,), (26,), monthly_fee=4333.33, term_months=6)
    answer = resolve("subscription", cost_model=fee, target_monthly_budget=5000)
    assert (answer.terms.type, answer.terms.monthly_amount, answer.terms.term_months) == ("monthly_fee", 4333.33, 6)
    assert resolve("fixed_price", cost_model=plan(), target_monthly_budget=5000).terms.type == "net"
    weekly = resolve("t_and_m", cost_model=plan(), proposal=prop(upwork_safe=True), target_monthly_budget=5000)
    assert weekly.terms.type == "upwork_hourly" and weekly.terms.weekly_hours_limit == 15 and "$" not in weekly.text
    assert resolve("t_and_m", cost_model=plan(rate=0), target_monthly_budget=5000).terms.monthly_ceiling is None


def test_an_old_draft_no_longer_prints_a_ceiling_above_the_price():
    model = plan().model_copy(update={"payment_terms": PaymentTerms(type="deposit_monthly", advance_percent=20, monthly_ceiling=6500)})
    old = f"{HOURLY}send one final invoice when the work ends, based on time accrued. The final invoice will not exceed $6,500.\n\nMore."
    assert engagement.with_plan_pace(old, model) == old.replace(" The final invoice will not exceed $6,500.", "")
    stored = draft(model).model_copy(update={"pricing": old})
    profile = SimpleNamespace(default_payment_terms=None)
    proposal = prop(payment_terms=None, payment_terms_snapshot=None)
    assert engagement.resolve_schedule_terms(proposal, profile, stored).monthly_ceiling is None
    long = plan((120,), (12,))
    kept = f"{HOURLY}invoice monthly based on time accrued. Monthly invoices will not exceed $6,500."
    assert engagement.with_plan_pace(kept, long) == kept


def test_a_faster_week_never_costs_more_than_the_job():
    from datetime import date

    from app.schemas.proposal_writer import FasterOption

    option = FasterOption(weekly_hours=40, weeks=1, end_date=date(2027, 1, 8), meets=date(2027, 1, 8))
    assert "40 hrs/week ($3,000/week)" in pws._calendar_rows(plan(faster_option=option))[-1]
    option = option.model_copy(update={"weekly_hours": 20, "weeks": 2})
    assert "20 hrs/week ($2,000/week)" in pws._calendar_rows(plan(faster_option=option))[-1]


# --- Regenerate Pricing and the letter ---------------------------------------------------------------------------------

REWORDED = "This total project cost ($3,000) is within your stated monthly budget of $5,000."
OWN = "This monthly burn ($3,000) is within your stated monthly budget of $5,000."


def budgeted(rate=100, monthly=5000, **over):
    return plan(rate=rate, client_monthly_budget=monthly, pricing_method="t_and_m", **over)


def regenerated(letter, before, after):
    return pws.keep_letter(draft(after).model_copy(update={"executive_summary": letter}), before).executive_summary


@pytest.mark.parametrize("before,after", [(budgeted(0), budgeted()), (budgeted(), budgeted(110)), (budgeted(), budgeted(0)),
                                          (budgeted(), budgeted(monthly=2000)), (None, budgeted())])
def test_a_reworded_budget_sentence_is_left_alone(before, after):
    letter = f"Thank you, Pat.\n\n{REWORDED}\n\nThe next step is a call."
    assert regenerated(letter, before, after) == letter


def test_the_apps_own_sentence_follows_the_price_where_it_stands():
    letter = "Thank you, Pat. {} The next step is a call.\n\nDana"
    assert regenerated(letter.format(OWN), budgeted(), budgeted()) == letter.format(OWN)
    assert regenerated(letter.format(OWN), budgeted(), budgeted(110)) == letter.format(OWN.replace("3,000", "3,300"))
    over = budgeted(200, budget_gap_reason="The records import is protected scope.")
    said = "This monthly burn ($6,000) is above your stated monthly budget of $5,000. The records import is protected scope."
    assert regenerated(letter.format(OWN), budgeted(), over) == letter.format(said)
    assert regenerated(letter.format(said), over, over) == letter.format(said)
    assert regenerated(letter.format(said), over, budgeted()) == letter.format(OWN)


PROTECTED, UNCUT = "The records import is protected scope.", "Moving the old records cannot be cut."
ABOVE = "This monthly burn ($6,000) is above your stated monthly budget of $5,000."


@pytest.mark.parametrize("said", [f"{ABOVE} Bringing the old records over is part of the core work.", ABOVE, f"{ABOVE} {PROTECTED}"])
def test_a_reason_somebody_reworded_or_took_out_is_left_alone(said):
    letter, over = f"Thank you, Pat.\n\n{said}\n\nCall me.", budgeted(200, budget_gap_reason=PROTECTED)
    assert regenerated(letter, over, over) == letter
    # Another reason takes the place of the earlier one, and is not set beside words of somebody else.
    assert regenerated(letter, over, budgeted(200, budget_gap_reason=UNCUT)) == letter.replace(PROTECTED, UNCUT)


def test_a_month_that_costs_the_whole_budget_is_within_it():
    """$15,000 over 13 weeks. The week's cost is rounded to $1,153.85, and that times 52 / 12 is a dollar too much."""
    for pace in (15, 11.54):  # the most hours of a week, and the pace of the plan itself
        model = plan(hours=(75, 75), ends=(6, 13), pace=pace, client_monthly_budget=5000, pricing_method="t_and_m")
        assert pws.monthly_figure(model, "t_and_m") == 5000 and not pws.budget_over(model, "t_and_m")
        assert pws.budget_statement(model, "t_and_m", within=True) == "This monthly burn ($5,000) is within your stated monthly budget of $5,000."


def test_a_letter_somebody_took_the_sentence_out_of_stays_without_it():
    assert regenerated("Thank you, Pat.", budgeted(), budgeted(110)) == "Thank you, Pat."


def test_the_sentence_goes_with_the_prices_and_comes_back_with_them():
    letter = f"Thank you, Pat.\n\n{OWN}"
    without = regenerated(letter, budgeted(), budgeted(0))
    assert without == "Thank you, Pat."
    assert regenerated(without, budgeted(0), budgeted()) == letter


def test_regenerate_pricing_writes_only_pricing(db_session, monkeypatch):
    """The walk: prices off, prices on again, with a letter whose budget sentence the review had worded anew."""
    from uuid import uuid4

    from app.schemas.proposal_writer import ProposalDraft, ProposalWriterRequest
    from tests.test_exhibits_writer import FAKE_LLM, seed as seeded

    proposal = seeded(db_session)
    letter = f"Thank you, Pat.\n\n{REWORDED}"
    current = draft(budgeted()).model_copy(update={"executive_summary": letter})
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *a, **k: FAKE_LLM)
    monkeypatch.setattr(pws, "newest_draft_run", lambda session, proposal_id, latest: latest)
    for rate in (0, 100):
        monkeypatch.setattr(pws, "_run_pricing_modeler", lambda *a, rate=rate, **k: plan(rate=rate))
        run = pws._regenerate_pricing_section(
            db_session, proposal.id, current, SimpleNamespace(id=uuid4(), input_json="{}"),
            ProposalWriterRequest(target_monthly_budget=5000, pricing_method="t_and_m", billing_rate_override=rate), None)
        after = ProposalDraft.model_validate_json(run.output_json)
        same = {"pricing", "pricing_model", "engine_run_id"}
        assert after.model_dump(exclude=same) == current.model_dump(exclude=same)
        assert "will not exceed" not in after.pricing
        current = after
    assert current.pricing_model.total_budget == 3000 and "| Total estimated budget | $3,000 |" in current.pricing


# --- The export check --------------------------------------------------------------------------------------------------

def stray(sentence, **facts):
    known = dict(client_monthly_budget=5000, pricing_total=3000) | facts
    text = ExportText(sections=[Section("Executive Summary", "Executive Summary", f"Thank you, Pat. {sentence} Call me.")])
    return check_stray_dollars(text, ExportFacts(format="pdf", **known))


def test_the_check_does_not_warn_about_the_apps_own_sentence_in_any_wording():
    for said in (OWN, REWORDED, "This price is $500 (20%) above your stated budget of $2,500.",
                 "At $3,000, the project stays within your stated monthly budget of $5,000."):
        assert not stray(said, client_budget=2500)
    assert stray("The project costs $3,000.")
    assert stray("This total project cost ($4,000) is within your stated monthly budget of $5,000.")
    assert stray("This price covers a $900 scanner. The rest is within your stated monthly budget of $5,000.")


def test_long_odd_texts_stay_fast():
    model = budgeted()
    for odd in ("This price " * 9000, "$3,000 " * 14000, "Monthly invoices will not exceed $" * 3000, "Monthly invoices will not exceed $" + "1," * 50000,
                "This monthly burn ($" + "1" * 100000, "your stated monthly budget of $" * 3300):
        started = time.monotonic()
        stray(odd)
        engagement.with_plan_pace(odd, model)
        regenerated(odd, model, budgeted(110))
        assert time.monotonic() - started < 3
