"""Final review concrete regression boundaries; no live model calls."""
import json
from datetime import date
from types import SimpleNamespace
from uuid import uuid4
import pytest
from app.schemas.proposal_writer import PricingCostModel, ProposalWriterRequest
from app.services import proposal_writer_service as pws
from app.services.engagement import from_pricing_model
from app.services.charts.data import milestone_spec
from tests.test_budget_statement import draft, model, TASK
from tests.layout.test_kit_accept import DRAFT_RAW, EXEC, KEEP_ALIVE, accept_on, kit
from app.services.layout.kit import ChartCandidate
from tests.settings_fixtures import HOYACK_SETTINGS


@pytest.mark.parametrize(
    "source,claim,accepted",
    [
        (
            "We do not refund deposits. We review delivery and approve the pilot at kickoff.",
            "We refund deposits",
            False,
        ),
        (
            "We do not refund deposits. We review delivery and approve the pilot at kickoff.",
            "We do not refund deposits",
            True,
        ),
        (
            "We refund deposits only if the pilot fails. We review delivery at kickoff.",
            "We refund deposits",
            False,
        ),
        (
            "We refund deposits only if the pilot fails. We review delivery at kickoff.",
            "We refund deposits only if the pilot fails",
            True,
        ),
        (
            "You refund deposits and we review delivery at kickoff. The pilot starts.",
            "We refund deposits",
            False,
        ),
    ],
)
def test_i1_clause_licence(source, claim, accepted):
    raw = {**DRAFT_RAW, "executive_summary": source}
    candidate = ChartCandidate(
        section=EXEC,
        kind="commitments",
        source_quotes=[source],
        rows=[
            dict(what=claim, by_when="at kickoff", milestone="pilot"),
            dict(what="We review delivery", by_when="at kickoff", milestone="pilot"),
        ],
    )
    kept, declines = accept_on(
        raw, kit(candidates=[candidate], pull_lines=[KEEP_ALIVE])
    )
    assert bool(kept.candidates) is accepted, declines


@pytest.mark.parametrize(
    "old,new,old_reason,new_reason",
    [
        (12000, 9000, "Old protected scope.", ""),
        (9000, 12000, "", "New scope needs review."),
        (12000, 14000, "Old protected scope.", "New scope needs review."),
    ],
)
def test_i2_real_regeneration(
    db_session, monkeypatch, old, new, old_reason, new_reason
):
    from tests.test_exhibits_writer import seed, FAKE_LLM

    prop = seed(db_session)
    current = pws.ensure_budget_statement(
        draft(
            model(
                split=(old,),
                rate=100,
                client_budget=10000,
                pricing_method="fixed_price",
                budget_gap_reason=old_reason,
            ),
            "Keep this unrelated sentence.",
        )
    )
    monkeypatch.setattr(
        pws,
        "_run_pricing_modeler",
        lambda *a, **k: model(split=(new,), rate=100, budget_gap_reason=new_reason),
    )
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *a, **k: FAKE_LLM)
    run = pws._regenerate_pricing_section(
        db_session,
        prop.id,
        current,
        SimpleNamespace(id=uuid4(), input_json="{}"),
        ProposalWriterRequest(target_budget=10000, pricing_method="fixed_price"),
        "Plan it again.",
    )
    result = json.loads(run.output_json)
    expected = pws.budget_statement(
        PricingCostModel.model_validate(result["pricing_model"]),
        "fixed_price",
        within=True,
    )
    assert expected in result["executive_summary"]
    assert "Keep this unrelated sentence." in result["executive_summary"]
    if old_reason:
        assert old_reason not in result["executive_summary"]
    assert result["executive_summary"].count("This price is") == 1


def reviewer_model():
    return PricingCostModel(
        billing_rate=100,
        recommended_weekly_hours=40,
        weekly_burn=4000,
        total_hours=180,
        total_budget=18000,
        timeline_weeks=12,
        milestones=[
            dict(
                milestone=n, scope=n, hours=90, estimate=9000, start_week=s, end_week=e
            )
            for n, s, e in [("Discovery", 0, 6), ("Pilot", 6, 12)]
        ],
    )


@pytest.mark.parametrize("corrected", [False, True])
def test_i3_accepted_pricing_is_normalized(monkeypatch, corrected):
    raw = reviewer_model().model_dump_json()
    calls = []
    monkeypatch.setattr(
        pws.llm_tasks, "follow_up", lambda *a, **k: calls.append(1) or raw
    )
    checks = pws.PricingChecks(None, None, 15, None, (), "fixed_price")
    cost, text = pws._validated_pricing(
        "p", TASK, {"pricing": "{}" if corrected else raw}, timeout=1, checks=checks
    )
    assert len(calls) == int(corrected)
    assert (
        cost.recommended_weekly_hours
        == json.loads(text)["recommended_weekly_hours"]
        == 15
    )
    assert cost.weekly_burn == 1500 and cost.total_budget == 18000


def test_i4_rounded_derived_deadline():
    cost = pws._normalize_pricing_model(
        model(split=(7500, 5000), rate=100), 100, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours
    )
    assert from_pricing_model(cost, None).phases[-1].end == 9
    option = pws.faster_option(cost, start=date(2026, 1, 5), target_date=date(2026, 3, 3), target_milestone=None, pace=15,
                               max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert option is not None and option.weekly_hours == 16
    accelerated = pws._normalize_pricing_model(cost, 100, pace=option.weekly_hours, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    assert from_pricing_model(accelerated, None).phases[-1].end == option.weeks == 8



@pytest.mark.parametrize(
    "target,late", [(None, True), ("missing", True), ("Pilot", False)]
)
def test_i4_unordered_phases(target, late):
    cost = reviewer_model().model_copy(
        update={
            "total_hours": 225,
            "total_budget": 22500,
            "timeline_weeks": 20,
            "recommended_weekly_hours": 15,
            "milestones": [
                reviewer_model()
                .milestones[0]
                .model_copy(
                    update={
                        "milestone": n,
                        "hours": 75,
                        "estimate": 7500,
                        "start_week": s,
                        "end_week": e,
                    }
                )
                for n, s, e in [
                    ("Long rollout", 15, 20),
                    ("Discovery", 0, 5),
                    ("Pilot", 5, 10),
                ]
            ],
        }
    )
    option = pws.faster_option(
        cost,
        start=date(2026, 1, 5),
        target_date=date(2026, 3, 27),
        target_milestone=target,
        pace=15,
        max_pace=HOYACK_SETTINGS.commercial.max_pace_hours,
    )
    assert (option is not None) is late
    spec = milestone_spec(from_pricing_model(cost, None))
    assert spec["points"][0]["label"] == "Discovery"
    assert spec["points"][-1]["label"] == "Long rollout" and spec["points"][-1]["key"]


@pytest.mark.parametrize(
    "monthly,corrected", [(False, False), (False, True), (True, False), (True, True)]
)
def test_i3_actual_writer_prior_matches_final(
    db_session, monkeypatch, monthly, corrected
):
    from app.models import Client
    from tests.test_exhibits_writer import seed, FAKE_LLM, FIXED_SETTINGS, writer_draft

    prop = seed(db_session)
    client = db_session.get(Client, prop.client_id)
    client.billing_rate = 100
    db_session.add(client)
    db_session.commit()
    monkeypatch.setattr(pws, "_active_agent_settings", lambda *a: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *a, **k: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda *a: None)
    raw = reviewer_model()
    if monthly:
        raw = raw.model_copy(
            update={
                "monthly_fee": 9999,
                "term_months": 3,
                "total_budget": 29997,
                "milestones": [
                    m.model_copy(
                        update={"estimate": 1, "start_week": None, "end_week": None}
                    )
                    for m in raw.milestones
                ],
            }
        )
    request = ProposalWriterRequest(
        pricing_method="subscription" if monthly else "fixed_price",
        start_date=date(2026, 1, 5),
        target_date=date(2026, 3, 1),
    )
    seen = []
    retries = []
    monkeypatch.setattr(
        pws.llm_tasks,
        "follow_up",
        lambda *a, **k: retries.append(1) or raw.model_dump_json(),
    )

    def run(profile, tasks, *, prior=None, **kw):
        if tasks[0].name == "writer":
            accepted = PricingCostModel.model_validate_json(prior["pricing"])
            seen.append(accepted)
            narrative = f"Delivery runs at {accepted.recommended_weekly_hours:g} hours/week (${accepted.weekly_burn:,.0f}/week)."
            return {
                "writer": writer_draft()
                .model_copy(update={"executive_summary": narrative})
                .model_dump_json()
            }
        return {
            "estimate": "Planning facts.",
            "pricing": "{}" if corrected else raw.model_dump_json(),
        }

    monkeypatch.setattr(pws.llm_tasks, "run_sequence", run)
    result = pws._run_writer_tasks(
        prop, client, [], None, request, session=db_session, today=date(2026, 1, 1)
    )
    final = pws._finalize_client_facing_draft(
        result,
        client,
        request,
        proposal=prop,
        session=db_session,
        today=date(2026, 1, 1),
    )
    assert len(retries) == int(corrected)
    accepted = seen[0]
    assert accepted == final.pricing_model
    assert accepted.total_budget == 18000
    assert accepted.recommended_weekly_hours == (13.85 if monthly else 15)
    assert accepted.weekly_burn == (1385 if monthly else 1500)
    assert (
        f"{accepted.recommended_weekly_hours:g} hours/week" in final.executive_summary
    )
    assert from_pricing_model(accepted, accepted.payment_terms) == from_pricing_model(
        final.pricing_model, final.pricing_model.payment_terms
    )
    if monthly:
        assert accepted.monthly_fee == accepted.payment_terms.monthly_amount == 6000


def test_i2_mixed_ceilings_reconcile_independently():
    old = model(
        split=(12000,),
        rate=100,
        client_budget=10000,
        client_monthly_budget=5000,
        pricing_method="subscription",
        monthly_fee=4000,
        term_months=3,
        budget_gap_reason="Old protected scope.",
    )
    previous = pws.ensure_budget_statement(
        draft(old, "Unrelated $10,000 historical example.")
    )
    new = old.model_copy(
        update={
            "total_budget": 9000,
            "monthly_fee": 6000,
            "budget_gap_reason": "New monthly scope.",
        }
    )
    result = pws.ensure_budget_statement(
        previous.model_copy(update={"pricing_model": new}), previous=old
    )
    assert (
        "This price is within your stated budget of $10,000."
        in result.executive_summary
    )
    assert (
        "This monthly fee ($6,000) is above your stated monthly budget of $5,000."
        in result.executive_summary
    )
    assert "Old protected scope." not in result.executive_summary
    assert "New monthly scope." in result.executive_summary
    assert "Unrelated $10,000 historical example." in result.executive_summary


@pytest.mark.parametrize("surface", ["title", "cell", "pull"])
def test_i1_visible_claim_conditions_and_guard(surface):
    from app.services.layout.kit import PullLine
    from app.services.layout.repair import _guard_figure_text
    from app.services.layout.registry import REGISTRY

    source = "We do not refund deposits. We review delivery and approve the pilot at kickoff."
    raw = {**DRAFT_RAW, "executive_summary": source}
    candidate = ChartCandidate(
        section=EXEC,
        kind="commitments",
        source_quotes=[source],
        rows=[
            dict(
                what="We do not refund deposits",
                by_when="at kickoff",
                milestone="pilot",
            ),
            dict(what="We review delivery", by_when="at kickoff", milestone="pilot"),
        ],
    )
    if surface == "title":
        candidate.title = "We refund deposits"
    if surface == "cell":
        candidate.rows[0]["what"] = "We refund deposits"
    lines = [KEEP_ALIVE] + (
        [PullLine(section=EXEC, text="We refund deposits.")]
        if surface == "pull"
        else []
    )
    kept, declines = accept_on(
        raw, kit(candidates=[] if surface == "pull" else [candidate], pull_lines=lines)
    )
    assert declines and not kept.candidates
    if surface != "pull":
        assert _guard_figure_text(
            candidate, REGISTRY["commitments"], None, EXEC, source
        )


@pytest.mark.parametrize(
    "claim", ["We approve the pilot.", "We approve the pilot if delivery fails."]
)
def test_i1_noncommercial_condition_is_preserved(claim):
    from app.services.layout.kit import PullLine

    source = (
        "We approve the pilot only if delivery passes. Delivery fails require review."
    )
    kept, declines = accept_on(
        {**DRAFT_RAW, "executive_summary": source},
        kit(pull_lines=[KEEP_ALIVE, PullLine(section=EXEC, text=claim)]),
    )
    assert declines and len(kept.pull_lines) == 1


@pytest.mark.parametrize(
    "claim,accepted",
    [
        ("We review delivery.", False),
        ("You review delivery.", True),
        ("We approve the pilot.", True),
    ],
)
def test_i1_noncommercial_actor_remains_with_its_clause(claim, accepted):
    from app.services.layout.kit import PullLine

    source = "You review delivery and we approve the pilot."
    kept, declines = accept_on(
        {**DRAFT_RAW, "executive_summary": source},
        kit(pull_lines=[KEEP_ALIVE, PullLine(section=EXEC, text=claim)]),
    )
    assert (len(kept.pull_lines) == 2) is accepted, declines

@pytest.mark.parametrize('source,claim', [
    ('We do not refund deposits or fees. We review delivery at kickoff for the pilot.', 'We refund deposits not fees'),
    ('We refund deposits if you approve the pilot. We review delivery at kickoff.', 'We refund deposits if we approve the pilot'),
    ('We refund deposits if the pilot fails and you approve. We review delivery at kickoff.', 'We refund deposits if the pilot fails'),
    ('We refund deposits upon approval. We review delivery at kickoff for the pilot.', 'We refund deposits'),
])
def test_i1_condition_order_and_actor_cannot_be_recombined(source, claim):
    candidate = ChartCandidate(section=EXEC,kind='commitments',source_quotes=[source],rows=[dict(what=claim,by_when='at kickoff',milestone='pilot'),dict(what='We review delivery',by_when='at kickoff',milestone='pilot')])
    kept, declines = accept_on({**DRAFT_RAW,'executive_summary':source},kit(candidates=[candidate],pull_lines=[KEEP_ALIVE]))
    assert not kept.candidates and declines
