import json
import math

import pytest
from types import SimpleNamespace

from app.models import Client, Proposal
from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate, ProposalDraft, ProposalWriterRequest
from app.services import llm_tasks
import app.services.proposal_writer_service as pws
from app.services.adversarial import revision
from app.services.commercial import hourly_terms_sentence
from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE as EXECUTIVE_SIGNATURE_BLOCK
from tests.settings_fixtures import HOYACK_SETTINGS

REASON = "The ERP integration is protected scope and needs its own milestone."
def render(cost_model: PricingCostModel, *, method: str) -> str:
    """The Pricing section with the organization's hourly terms at the seed (what the writer passes)."""
    return pws._render_pricing_model_markdown(cost_model, hourly_terms_sentence(HOYACK_SETTINGS.commercial), method=method)


TASK = llm_tasks.TaskSpec("pricing", llm_tasks.Persona(role="r", goal="g", backstory="b"), "d", "o")


def model(split=(35000, 31500), rate=175, **kw) -> PricingCostModel:
    ms = [PricingMilestoneEstimate(milestone=f"M{i}", scope="s", hours=e / rate, estimate=e) for i, e in enumerate(split, 1)]
    hours = sum(m.hours for m in ms)
    return PricingCostModel(billing_rate=rate, recommended_weekly_hours=15, weekly_burn=15 * rate, timeline_weeks=math.ceil(hours / 15),
                            total_hours=hours, total_budget=sum(split), milestones=ms, **kw)


def draft(cost_model=None, summary="Thank you, Pat.") -> ProposalDraft:
    return ProposalDraft(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=[],
                         pricing="p", executive_summary=f"{summary}\n\n{EXECUTIVE_SIGNATURE_BLOCK}",
                         adversarial_estimate_notes=[], pricing_model=cost_model)


def raw_over(**kw) -> str:
    return json.dumps({"billing_rate": 175, "recommended_weekly_hours": 15, "weekly_burn": 2625, "timeline_weeks": 26,
                       "total_hours": 380, "total_budget": 66500, "deferred_items": [], "constraint_rationale": "",
                       "milestones": [{"milestone": "M1", "scope": "s", "tasks": [], "hours": 200, "estimate": 35000, "notes": ""},
                                      {"milestone": "M2", "scope": "s", "tasks": [], "hours": 180, "estimate": 31500, "notes": ""}], **kw})


CHECKS = pws.PricingChecks(target_budget=55000, target_monthly_budget=None, pace=None, start_date=None, blackouts=(), method="fixed_price")


def test_over_budget_prints_the_row_and_the_sentence() -> None:
    text = render(model(client_budget=55000, budget_gap_reason=REASON), method="fixed_price")
    assert "| Your stated budget | $55,000 |" in text
    assert f"This price is $11,500 (21%) above your stated budget of $55,000. {REASON}" in text
    assert text.index("| Estimated timeline |") < text.index("This price is") < text.index("Payment terms:")


def test_under_budget_prints_only_the_row_and_none_prints_neither() -> None:
    under = render(model(client_budget=70000), method="fixed_price")
    assert "| Your stated budget | $70,000 |" in under and "above your stated" not in under
    assert "Your stated" not in render(model(), method="fixed_price")


def test_twenty_five_shape_and_half_up_percent() -> None:
    assert "This price is $2,250 (75%) above your stated budget of $3,000." in render(
        model(split=(5250,), client_budget=3000), method="fixed_price")
    assert "This price is $40 (1%) above your stated budget of $8,000." in render(
        model(split=(8040,), client_budget=8000), method="fixed_price")


def test_monthly_band_row_and_sentences_by_method() -> None:
    band = model(client_monthly_budget=25000, monthly_fee=22750, budget_gap_reason=REASON)
    sub = render(band, method="subscription")
    assert "| Your stated monthly budget | up to $25,000/month |" in sub and "above your stated" not in sub
    over = render(band.model_copy(update={"monthly_fee": 27000}), method="subscription")
    assert f"This monthly fee ($27,000) is above your stated monthly budget of $25,000. {REASON}" in over
    burn = model(client_monthly_budget=10000, budget_gap_reason=REASON)            # 66,500 over 26 weeks: ceil(2557.69 * 52 / 12) = 11084
    assert f"This monthly burn ($11,084) is above your stated monthly budget of $10,000. {REASON}" in \
        render(burn, method="t_and_m")
    fixed = render(burn, method="fixed_price")           # Review Focus 4: no monthly comparison
    assert "| Your stated monthly budget | up to $10,000/month |" in fixed and "monthly burn" not in fixed


def test_both_overages_carry_one_reason_after_the_last() -> None:
    both = model(client_budget=55000, client_monthly_budget=10000, budget_gap_reason=REASON)
    assert pws.budget_statement(both, "t_and_m") == ("This price is $11,500 (21%) above your stated budget of $55,000. "
                                                     f"This monthly burn ($11,084) is above your stated monthly budget of $10,000. {REASON}")


def test_budget_equal_is_not_over() -> None:   # Review Focus 4
    exact = model(client_budget=66500, budget_gap_reason=REASON)
    assert not pws.budget_over(exact, "fixed_price")
    assert "above your stated" not in render(exact, method="fixed_price")


def test_zero_budget_prints_no_row() -> None:   # Review Focus 4
    out = pws._finalize_client_facing_draft(draft(model()), None, ProposalWriterRequest(target_budget=0, pricing_method="fixed_price"), commercial=HOYACK_SETTINGS.commercial)
    assert out.pricing_model.client_budget is None and "Your stated budget" not in out.pricing
    assert "Your stated budget" not in render(model(client_budget=0), method="fixed_price")


def test_no_correction_is_asked_for_a_price_above_the_budget(monkeypatch) -> None:
    """17-54: told that its price was over the client's budget, the model shrank the hours to fit. It is never told."""
    calls = []
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda profile, task, outputs, reply, message, *, timeout:
                        calls.append(message) or raw_over(budget_gap_reason=REASON))
    cost, _ = pws._validated_pricing("proposal-pricing", TASK, {"pricing": raw_over(budget_gap_reason="")}, timeout=5, checks=CHECKS)
    assert not [message for message in calls if pws.BUDGET_GAP_PROBLEM in message] and cost.budget_gap_reason == ""


def test_blank_gap_reason_after_correction(monkeypatch) -> None:   # Review Focus 4
    calls = []
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda profile, task, outputs, reply, message, *, timeout:
                        calls.append(message) or raw_over(budget_gap_reason=""))
    cost, _ = pws._validated_pricing("proposal-pricing", TASK, {"pricing": raw_over(budget_gap_reason="")}, timeout=5, checks=CHECKS)
    assert not calls and cost.budget_gap_reason == ""  # 17-54: no correction is asked; the firm's own sentence says the gap
    text = render(cost.model_copy(update={"client_budget": 55000}), method="fixed_price")
    assert "This price is $11,500 (21%) above your stated budget of $55,000.\n" in text


def test_no_checks_keeps_todays_behaviour() -> None:
    assert pws._unpriced_figures(json.loads(raw_over(budget_gap_reason=""))) == []


def test_finalize_names_the_budget_in_pricing_and_the_executive_summary() -> None:
    out = pws._finalize_client_facing_draft(draft(model(budget_gap_reason=REASON)), None,
                                            ProposalWriterRequest(target_budget=55000, pricing_method="fixed_price"),
                                            billing_rate=175, commercial=HOYACK_SETTINGS.commercial)
    assert (out.pricing_model.client_budget, out.pricing_model.pricing_method, out.pricing_model.budget_gap_reason) == (55000, "fixed_price", REASON)
    sentence = f"This price is $11,500 (21%) above your stated budget of $55,000. {REASON}"
    assert sentence in out.pricing
    # _strengthen_executive_summary may add its partner and next-step paragraphs first; the statement sits just above the signature.
    assert out.executive_summary.endswith(f"\n\n{sentence}\n\n{EXECUTIVE_SIGNATURE_BLOCK}")
    assert pws.ensure_budget_statement(out) == out


def test_within_budget_summary_names_the_figure_once() -> None:
    within = draft(model(client_budget=70000, pricing_method="fixed_price"))
    assert "This price is within your stated budget of $70,000." in pws.ensure_budget_statement(within).executive_summary
    named = draft(model(client_budget=70000, pricing_method="fixed_price"), summary="Your $70,000 budget covers it.")
    assert pws.ensure_budget_statement(named) == named
    band = draft(model(client_monthly_budget=25000, pricing_method="fixed_price"))
    assert "Your stated monthly budget is up to $25,000/month." in pws.ensure_budget_statement(band).executive_summary


def test_revision_conclude_restores_a_dropped_statement() -> None:
    """The review worker (worker.py:774) and the answers pass (answers.py:553) call revision.conclude directly, so the
    restore lives there; finalize inherits it. The real conclude runs with no audit (request None)."""
    from app.schemas.adversarial import MasterRevision
    from tests.test_adversarial import _live_prepared
    kept = pws._finalize_client_facing_draft(draft(model(budget_gap_reason=REASON)), None,
                                             ProposalWriterRequest(target_budget=55000, pricing_method="fixed_price"),
                                            billing_rate=175, commercial=HOYACK_SETTINGS.commercial)
    prepared = _live_prepared()
    prepared.raw = kept.model_dump(mode="json")
    candidate = {**prepared.raw, "executive_summary": f"Revised.\n\n{EXECUTIVE_SIGNATURE_BLOCK}"}
    screened = revision.Screened(revision=MasterRevision(summary="s", edits=[]), candidate=candidate, applied=[], dropped=[])
    result = revision.conclude(prepared, screened, None, None)
    summary = result.candidate["executive_summary"]
    assert summary.startswith("Revised.") and summary.endswith(EXECUTIVE_SIGNATURE_BLOCK)
    assert "This price is $11,500 (21%) above your stated budget of $55,000." in summary
    assert result.record["changed"] is result.changed is True
    gov = revision.Screened(revision=MasterRevision(summary="s", edits=[]), candidate={**candidate, "template_key": "gov"},
                            applied=[], dropped=[])
    prepared.raw = {**prepared.raw, "template_key": "gov"}
    assert "above your stated" not in revision.conclude(prepared, gov, None, None).candidate["executive_summary"]

RC3 = {"target_monthly_budget": 25000, "start_date": "2027-01-04", "target_date": "2027-04-01", "target_milestone": "Gate 2",
       "blackouts": [{"start": "2026-12-20", "end": "2027-01-02", "label": "Freeze"}], "weekly_hours": 20,
       "engagement_term": {"initial_months": 6, "then": "month_to_month"}, "short_bid": False}


def test_write_from_input_passes_the_new_fields(db_session, monkeypatch) -> None:
    import app.api.routes.agents as routes
    from fastapi.testclient import TestClient
    from app.api.deps import get_session
    from app.main import app
    client = Client(company_name="Acme"); db_session.add(client); db_session.commit()
    proposal = Proposal(client_id=client.id, title="t"); db_session.add(proposal); db_session.commit()
    seen = []
    monkeypatch.setattr(routes, "run_proposal_writer", lambda session, pid, request: seen.append(request) or (_ for _ in ()).throw(ValueError("stop")))
    app.dependency_overrides[get_session] = lambda: db_session
    try:
        TestClient(app).post(f"/api/v1/proposals/{proposal.id}/agents/write-from-input", json={"input_text": "n", **RC3})
    finally:
        app.dependency_overrides.clear()
    assert pws._rc3_request_fields(seen[0]) == RC3


def test_stored_runs_and_derived_runs_keep_the_new_fields() -> None:
    from uuid import UUID
    from app.models import AgentRun
    run = AgentRun(proposal_id=UUID(int=1), agent_name="proposal_writer", input_json=json.dumps({"target_budget": 55000, **RC3}), output_json="{}")
    request = pws._writer_request_from_run(run)
    assert pws._rc3_request_fields(request) == RC3 and request.target_budget == 55000
    assert pws._inherited_request_fields(run) == {"target_budget": 55000, **RC3}
    bare = AgentRun(proposal_id=UUID(int=1), agent_name="proposal_writer", input_json="{}", output_json="{}")
    assert pws._inherited_request_fields(bare) == {}                  # today's payloads unchanged


def test_context_and_audit_print_the_set_fields() -> None:
    lines = pws._request_fact_lines(ProposalWriterRequest.model_validate(RC3))
    assert lines == ["Target monthly budget: 25000.0", "Requested start date: 2027-01-04",
                     "Client target date: 2027-04-01 (for: Gate 2)", "Blackout windows: Freeze 2026-12-20 to 2027-01-02",
                     "Owner-set weekly pace: 20 hours/week", "Engagement term: 6 months, then month_to_month",
                     "Short bid requested: no"]
    assert pws._request_fact_lines(ProposalWriterRequest()) == []


@pytest.mark.parametrize("total, monthly, expected_total, expected_monthly", [
    (55000, 25000, "This price is $11,500 (21%) above your stated budget of $55,000.",
     "This monthly burn ($11,084) is within your stated monthly budget of $25,000."),
    (70000, 10000, "This price is within your stated budget of $70,000.",
     "This monthly burn ($11,084) is above your stated monthly budget of $10,000."),
])
def test_mixed_budgets_restore_each_figure_and_gap_reason(total, monthly, expected_total, expected_monthly):
    from app.schemas.adversarial import MasterRevision
    from tests.test_adversarial import _live_prepared
    m = model(client_budget=total, client_monthly_budget=monthly, pricing_method="t_and_m", budget_gap_reason=REASON)
    out = pws.ensure_budget_statement(draft(m))
    assert expected_total in out.executive_summary and expected_monthly in out.executive_summary
    assert REASON in out.executive_summary
    assert pws.ensure_budget_statement(out) == out
    # A reviewer can keep the overage but drop the other budget and its reason.
    over = expected_total if total == 55000 else expected_monthly
    prepared = _live_prepared()
    prepared.raw = out.model_dump(mode="json")
    candidate = {**prepared.raw, "executive_summary": f"Revised. {over}\n\n{EXECUTIVE_SIGNATURE_BLOCK}"}
    screened = revision.Screened(revision=MasterRevision(summary="s", edits=[]), candidate=candidate, applied=[], dropped=[])
    result = revision.conclude(prepared, screened, None, None)
    summary = result.candidate["executive_summary"]
    assert expected_total in summary and expected_monthly in summary and REASON in summary
    assert summary.count(over) == 1 and summary.endswith(EXECUTIVE_SIGNATURE_BLOCK)
    assert result.changed and result.record["changed"]


def test_fixed_price_mixed_budget_restores_monthly_band():
    m = model(client_budget=55000, client_monthly_budget=25000, pricing_method="fixed_price", budget_gap_reason=REASON)
    over = pws.budget_statement(m, "fixed_price")
    out = pws.ensure_budget_statement(draft(m, summary=over))
    assert "Your stated monthly budget is up to $25,000/month." in out.executive_summary
    assert out.executive_summary.count(REASON) == 1


def test_normalization_keeps_optional_model_and_milestone_fields():
    from datetime import date
    from app.schemas.payment_terms import PaymentTerms
    m = model(client_budget=55000, monthly_fee=20000, pricing_method="subscription", budget_gap_reason=REASON,
              start_date=date(2027, 1, 4), payment_terms=PaymentTerms(type="net"))
    m.milestones[0] = m.milestones[0].model_copy(update={"start_week": 0, "end_week": 5, "blackout_safe": True})
    out = pws._normalize_pricing_model(m, 175, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    assert out.monthly_fee == 20000 and out.start_date == m.start_date and out.payment_terms == m.payment_terms
    assert (out.milestones[0].start_week, out.milestones[0].end_week, out.milestones[0].blackout_safe) == (0, 5, True)


@pytest.mark.parametrize("method, fields", [("subscription", {"monthly_fee": 13300, "term_months": 5}), ("t_and_m", {})])
def test_monthly_overage_requests_one_reason_correction(monkeypatch, method, fields):
    from dataclasses import replace
    checks = replace(CHECKS, target_budget=None, target_monthly_budget=10000, method=method)
    calls = []
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda *a, **k: calls.append(a) or raw_over(budget_gap_reason=REASON, **fields))
    cost, _ = pws._validated_pricing("proposal-pricing", TASK, {"pricing": raw_over(**fields)}, timeout=5, checks=checks)
    assert not calls and cost.budget_gap_reason != REASON  # 17-54: the model is never told it is over a budget


def test_soft_first_reply_survives_an_unusable_correction(monkeypatch):
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda *a, **k: "not JSON")
    cost, text = pws._validated_pricing("proposal-pricing", TASK, {"pricing": raw_over()}, timeout=5, checks=CHECKS)
    assert cost.total_budget == 66500 and json.loads(text)["total_budget"] == 66500


def test_request_fields_reach_persisted_payload_and_context(db_session):
    from app.services.company_profile import get_profile
    get_profile(db_session)
    client = Client(company_name="Acme", billing_rate=175)
    db_session.add(client); db_session.commit()
    proposal = Proposal(client_id=client.id, title="Request facts", pricing_method="fixed_price")
    db_session.add(proposal); db_session.commit()
    request = ProposalWriterRequest.model_validate({"target_budget": 55000, **RC3})
    context = pws._proposal_context(proposal, client, [], None, request, session=db_session)
    audit = revision.audit_offer(proposal, client, None, request, HOYACK_SETTINGS.commercial)
    for line, kept_out in zip(pws._request_fact_lines(request), pws._request_fact_lines(request, budget_kept_out=True)):
        assert kept_out in context and line in audit  # the writer reads no budget (17-54); the auditor, who sets no price, does
    assert "55000" not in context and "25000" not in context
    assert pws._pricing_checks(request, proposal).method == "fixed_price"
    run = pws._create_running_writer_run(db_session, proposal, client, [], None, request)
    data = json.loads(run.input_json)
    assert all(data[k] == v for k, v in RC3.items())


def test_equal_valued_budgets_are_still_named_independently():
    m = model(client_budget=25000, client_monthly_budget=25000, monthly_fee=22750,
              pricing_method="subscription", budget_gap_reason=REASON)
    over = pws.budget_statement(m, "subscription")
    out = pws.ensure_budget_statement(draft(m, summary=over))
    assert "This monthly fee ($22,750) is within your stated monthly budget of $25,000." in out.executive_summary


@pytest.mark.parametrize("split, monthly_fee, summary, restored", [
    ((20000,), 22750, "Your total budget is $25,000.",
     "This monthly fee ($22,750) is within your stated monthly budget of $25,000."),
    ((35000, 31500), 22750, "Our price is above your total budget of $25,000.",
     "This monthly fee ($22,750) is within your stated monthly budget of $25,000."),
    ((20000,), 22750, "Your monthly budget is $25,000.",
     "This price is within your stated budget of $25,000."),
    ((20000,), 27000, "Our monthly fee is above your monthly budget of $25,000.",
     "This price is within your stated budget of $25,000."),
])
@pytest.mark.parametrize("through_revision", [False, True], ids=["finalize", "revision-removal"])
def test_noncanonical_equal_budget_mentions_do_not_name_the_other_budget(
    split, monthly_fee, summary, restored, through_revision,
):
    m = model(split=split, client_budget=25000, client_monthly_budget=25000, monthly_fee=monthly_fee,
              pricing_method="subscription", budget_gap_reason=REASON)
    candidate = draft(m, summary=f"Revised. {summary}")
    if through_revision:
        from app.schemas.adversarial import MasterRevision
        from tests.test_adversarial import _live_prepared
        prepared = _live_prepared()
        prepared.raw = pws.ensure_budget_statement(draft(m)).model_dump(mode="json")
        screened = revision.Screened(revision=MasterRevision(summary="s", edits=[]),
                                     candidate=candidate.model_dump(mode="json"), applied=[], dropped=[])
        result = revision.conclude(prepared, screened, None, None)
        assert result.changed and result.record["changed"]
        out = ProposalDraft.model_validate(result.candidate)
    else:
        out = pws.ensure_budget_statement(candidate)
    assert restored in out.executive_summary
    assert summary in out.executive_summary
    assert out.executive_summary.endswith(EXECUTIVE_SIGNATURE_BLOCK)
    if pws.budget_over(m, "subscription"):
        assert REASON in out.executive_summary
    assert pws.ensure_budget_statement(out) == out
