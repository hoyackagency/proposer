from app.models import Campaign
from app.schemas.thunderstaff import ThunderstaffDraft
from app.services.pricing.roi import compute_roi
from app.services.pricing.thunderstaff import compute_pricing
from app.services.variants import registry
from app.services.variants.thunderstaff import CONNECTOR_TAXONOMY, render_pricing_section


def _canonical_pricing():
    return compute_pricing(
        connector_count=15, complexity="medium", term_months=24,
        build_cost=1875, setup_fee=750,
    )


def test_thunderstaff_variant_has_isolated_agent_key() -> None:
    ts = registry.get_variant("thunderstaff_subscription")
    hoyack = registry.get_variant("hoyack_consultative")
    assert ts.agent_key == "thunderstaff_writer"
    assert hoyack.agent_key == "proposal_writer"
    assert ts.agent_key != hoyack.agent_key


def test_thunderstaff_variant_uses_its_own_draft_model() -> None:
    ts = registry.get_variant("thunderstaff_subscription")
    assert ts.draft_model is ThunderstaffDraft


def test_campaign_selects_thunderstaff_variant() -> None:
    campaign = Campaign(name="Thunderstaff Subscription", variant="thunderstaff_subscription")
    assert registry.variant_for_campaigns([campaign]).key == "thunderstaff_subscription"


def test_hoyack_campaign_still_wins_default() -> None:
    assert registry.variant_for_campaigns([Campaign(name="AI Automation")]).key == "hoyack_consultative"


def test_taxonomy_has_eight_categories_and_omits_legacy_slot_weights() -> None:
    assert len(CONNECTOR_TAXONOMY) == 8
    for category in CONNECTOR_TAXONOMY:
        assert category["items"]
        for item in category["items"]:
            assert set(item) == {"id", "label", "tip"}, item


def test_rendered_pricing_contains_computed_figures() -> None:
    md = render_pricing_section(_canonical_pricing(), None)
    assert "$1,953.73" in md
    assert "$750.00" in md
    assert "$47,639.52" in md
    assert "$2,084.00" in md


def test_rendered_pricing_carries_no_legacy_engine_artifacts() -> None:
    md = render_pricing_section(_canonical_pricing(), None)
    # $1,000-per-slot build value and the 15% management rate belong to
    # quote-core.ts, which is not the pricing authority here.
    assert "$1,000" not in md
    assert "15%" not in md
    assert "$15,000" not in md


def test_rendered_pricing_shows_all_three_terms() -> None:
    md = render_pricing_section(_canonical_pricing(), None)
    for label in ("12 months", "24 months", "36 months"):
        assert label in md


def test_roi_section_omitted_with_visible_note_when_inputs_missing() -> None:
    md = render_pricing_section(_canonical_pricing(), None)
    assert "Return on Investment" in md
    assert "discovery" in md.lower()
    # No invented numbers in the omission note.
    assert "payback" not in md.lower().split("return on investment")[1]


def test_roi_section_rendered_when_inputs_present() -> None:
    pricing = _canonical_pricing()
    roi = compute_roi(
        basis="salary", rate=65000, employees=3, wasted_hrs_per_day=2.0,
        monthly_cost=pricing.monthly_shown, setup_fee=pricing.setup_fee,
    )
    md = render_pricing_section(pricing, roi)
    assert "$4,875.60" in md
    assert "$2,921.87" in md


def test_writing_rules_forbid_the_model_from_writing_money() -> None:
    ts = registry.get_variant("thunderstaff_subscription")
    rules = ts.render_writing_rules("PAYMENT TERMS HERE", "SIGNATURE HERE")
    lowered = rules.lower()
    assert "do not write" in lowered or "never write" in lowered
    assert "dollar" in lowered
    assert "SIGNATURE HERE" in rules


def _qa(key: str, answer: str):
    from uuid import uuid4
    from app.models import QARecord
    return QARecord(proposal_id=uuid4(), section="roi", question_key=key,
                    question=key, answer=answer)


def test_build_draft_computes_pricing_and_leaves_no_model_written_figures() -> None:
    from app.schemas.thunderstaff import ThunderstaffConnector
    from app.services.thunderstaff_writer_service import (
        ThunderstaffWriterOutput, build_draft, campaign_defaults,
    )

    output = ThunderstaffWriterOutput(
        connectors=[
            ThunderstaffConnector(label=f"c{i}", category="Business Apps", complexity="medium")
            for i in range(15)
        ],
        overview_objectives="o", issues_you_face="i",
        solutions_that_define_success="s", scope_limitations=["x"],
        executive_summary="e",
    )
    draft = build_draft(output, campaign_defaults([]), [])
    assert draft.subscription_pricing is not None
    assert draft.subscription_pricing.connector_count == 15
    assert draft.subscription_pricing.monthly_shown == 1953.73
    assert "$1,953.73" in draft.pricing
    assert draft.roi is None


def test_roi_built_from_discovery_when_all_four_inputs_present() -> None:
    from app.services.thunderstaff_writer_service import roi_from_discovery
    roi = roi_from_discovery(
        [_qa("roi_employees", "3"), _qa("roi_pay_basis", "salary"),
         _qa("roi_rate", "$65,000"), _qa("roi_wasted_hours", "2.0")],
        monthly_cost=1953.73, setup_fee=750,
    )
    assert roi is not None
    assert roi.monthly_savings == 4875.60


def test_roi_is_none_when_any_discovery_input_missing() -> None:
    from app.services.thunderstaff_writer_service import roi_from_discovery
    partial = [_qa("roi_employees", "3"), _qa("roi_pay_basis", "salary"),
               _qa("roi_rate", "65000")]
    assert roi_from_discovery(partial, monthly_cost=1953.73, setup_fee=750) is None


def test_campaign_defaults_override_module_defaults() -> None:
    import json
    from app.models import Campaign
    from app.services.thunderstaff_writer_service import campaign_defaults
    campaign = Campaign(
        name="TS", variant="thunderstaff_subscription",
        thunderstaff_defaults_json=json.dumps({"setup_fee": 1500, "default_term_months": 36}),
    )
    defaults = campaign_defaults([campaign])
    assert defaults["setup_fee"] == 1500
    assert defaults["default_term_months"] == 36
    assert defaults["build_cost"] == 1875


def test_malformed_campaign_defaults_json_falls_back_safely() -> None:
    from app.models import Campaign
    from app.services.thunderstaff_writer_service import DEFAULTS, campaign_defaults
    assert campaign_defaults([Campaign(name="TS", thunderstaff_defaults_json="{not json")]) == DEFAULTS


def test_thunderstaff_draft_satisfies_the_shared_draft_reader_contract() -> None:
    """document_service and the section editor load runs via ProposalDraft.

    That call returns None on any validation failure, which renders an empty
    document with no error surfaced. A Thunderstaff draft must validate.
    """
    from app.schemas.proposal_writer import ProposalDraft
    from app.schemas.thunderstaff import ThunderstaffConnector
    from app.services.thunderstaff_writer_service import (
        ThunderstaffWriterOutput, build_draft, campaign_defaults,
    )

    output = ThunderstaffWriterOutput(
        connectors=[ThunderstaffConnector(label="c", category="Business Apps", complexity="medium")],
        overview_objectives="o", issues_you_face="i",
        solutions_that_define_success="s", scope_limitations=["x"],
        executive_summary="e",
    )
    draft = build_draft(output, campaign_defaults([]), [])
    reread = ProposalDraft.model_validate_json(draft.model_dump_json())
    assert reread.pricing == draft.pricing
    assert reread.executive_summary == "e"
    assert reread.scope_limitations == ["x"]


def test_complexity_mix_counts_each_connectors_own_tier() -> None:
    from app.schemas.thunderstaff import ThunderstaffConnector
    from app.services.thunderstaff_writer_service import complexity_mix
    connectors = (
        [ThunderstaffConnector(label=f"h{i}", category="c", complexity="high") for i in range(6)]
        + [ThunderstaffConnector(label=f"m{i}", category="c", complexity="Medium") for i in range(6)]
        + [ThunderstaffConnector(label=f"l{i}", category="c", complexity=" low ") for i in range(3)]
    )
    assert complexity_mix(connectors) == {"high": 6, "medium": 6, "low": 3}


def test_unrecognized_complexity_falls_back_rather_than_dropping_a_connector() -> None:
    """Dropping it would silently undercount and underprice the deal."""
    from app.schemas.thunderstaff import ThunderstaffConnector
    from app.services.thunderstaff_writer_service import complexity_mix
    connectors = [
        ThunderstaffConnector(label="a", category="c", complexity="extreme"),
        ThunderstaffConnector(label="b", category="c", complexity="high"),
    ]
    mix = complexity_mix(connectors, fallback="medium")
    assert sum(mix.values()) == 2
    assert mix == {"medium": 1, "high": 1}


def test_build_draft_prices_the_reference_scope_correctly() -> None:
    from app.schemas.thunderstaff import ThunderstaffConnector
    from app.services.thunderstaff_writer_service import (
        ThunderstaffWriterOutput, build_draft, campaign_defaults,
    )
    connectors = (
        [ThunderstaffConnector(label=f"h{i}", category="c", complexity="high") for i in range(6)]
        + [ThunderstaffConnector(label=f"m{i}", category="c", complexity="medium") for i in range(6)]
        + [ThunderstaffConnector(label=f"l{i}", category="c", complexity="low") for i in range(3)]
    )
    output = ThunderstaffWriterOutput(
        connectors=connectors, overview_objectives="o", issues_you_face="i",
        solutions_that_define_success="s", scope_limitations=["x"], executive_summary="e",
    )
    draft = build_draft(output, campaign_defaults([]), [])
    assert draft.subscription_pricing.connector_count == 15
    assert draft.subscription_pricing.monthly_shown == 2088.73
    assert draft.subscription_pricing.contract_total == 50879.52
    assert "$2,088.73" in draft.pricing


def test_mixed_pricing_renders_a_row_per_tier() -> None:
    from app.services.pricing.thunderstaff import compute_pricing_from_mix
    md = render_pricing_section(
        compute_pricing_from_mix({"high": 6, "medium": 6, "low": 3}, 24, 1875, 750), None,
    )
    assert "high complexity" in md
    assert "6 × $159.00" in md
    assert "3 × $89.00" in md


def _founding_partner_pricing():
    from app.services.pricing.thunderstaff import compute_pricing_from_mix
    return compute_pricing_from_mix(
        {"low": 5}, 12, 0, 10_000, build_credit=7_500, monthly_credit=544,
    )


def test_discounted_deal_hides_term_options() -> None:
    """A negotiated credit belongs to its term; other terms are not on offer."""
    md = render_pricing_section(_founding_partner_pricing(), None)
    assert "Term Options" not in md
    assert "$125.60" not in md   # 24mo with the same credit applied
    assert "$88.40" not in md    # 36mo


def test_undiscounted_deal_still_shows_term_options() -> None:
    from app.services.pricing.thunderstaff import compute_pricing_from_mix
    md = render_pricing_section(compute_pricing_from_mix({"low": 5}, 12, 0, 0), None)
    assert "Term Options" in md


def test_intro_does_not_claim_amortization_when_there_is_none() -> None:
    md = render_pricing_section(_founding_partner_pricing(), None)
    assert "amortized into the monthly fee" not in md
    assert "due at execution" in md.lower()


def test_build_credit_is_shown_as_a_line_item() -> None:
    md = render_pricing_section(_founding_partner_pricing(), None)
    assert "$10,000.00" in md
    assert "−$7,500.00" in md
    assert "$2,500.00" in md
    assert "−$544.00" in md
    assert "$200.00" in md


def test_commercial_terms_are_appended_verbatim() -> None:
    terms = "### Clawback\n\nRepay the full $7,500 within 30 days."
    md = render_pricing_section(_founding_partner_pricing(), None, commercial_terms=terms)
    assert terms in md


def test_roi_note_can_be_suppressed() -> None:
    md = render_pricing_section(_founding_partner_pricing(), None, include_roi_note=False)
    assert "Return on Investment" not in md


BATH_PLANET_LINES = [
    {"label": "Lead Enrichment & Scoring Engine", "amount": 800, "complexity": "medium"},
    {"label": "CRM Integration Connector", "amount": 200, "complexity": "high"},
    {"label": "Direct Mail & QR Tracking Connector", "amount": 200, "complexity": "high"},
    {"label": "Slack Alerting & Remarketing Handoff", "amount": 150, "complexity": "medium"},
]


def _line_item_pricing():
    from app.services.pricing.thunderstaff import compute_pricing_from_line_items
    return compute_pricing_from_line_items(BATH_PLANET_LINES, 12, 500)


def test_line_items_render_as_named_rows() -> None:
    md = render_pricing_section(_line_item_pricing(), None)
    for label, amount in [
        ("Lead Enrichment & Scoring Engine", "$800.00"),
        ("CRM Integration Connector", "$200.00"),
        ("Slack Alerting & Remarketing Handoff", "$150.00"),
    ]:
        assert label in md
        assert amount in md
    assert "$500.00" in md
    assert "$1,850.00" in md


def test_no_build_deal_does_not_claim_a_build_investment() -> None:
    md = render_pricing_section(_line_item_pricing(), None)
    assert "build investment due" not in md
    assert "Build Investment" not in md
    assert "no build fee" in md


def test_first_month_at_signing_payment_schedule() -> None:
    md = render_pricing_section(_line_item_pricing(), None, first_month_due_at_signing=True)
    assert "First month, due at signing" in md
    assert "Months 2–12" in md
    assert "$22,200.00" in md


def test_term_options_can_be_suppressed_for_single_term_deals() -> None:
    md = render_pricing_section(_line_item_pricing(), None, show_term_options=False)
    assert "Term Options" not in md


def test_redundant_base_monthly_row_is_omitted_when_nothing_is_deducted() -> None:
    md = render_pricing_section(_line_item_pricing(), None)
    assert "Base monthly" not in md
    assert "**Total monthly** | | **$1,850.00**" in md


# --- the run record -----------------------------------------------------------------
import json

import pytest

import app.services.proposal_writer_service as pws
from app.schemas.proposal_writer import ProposalWriterRequest
from tests.test_planning_writer import FAKE_LLM, seed, session  # noqa: F401


@pytest.fixture
def thunderstaff_run(session, monkeypatch):
    """run(stage_one) writes a Thunderstaff proposal through FAKE_LLM with the model stage replaced by stage_one."""
    from app.services import thunderstaff_writer_service

    monkeypatch.setattr(pws, "_proposal_campaigns", lambda _proposal: [Campaign(name="TS", variant="thunderstaff_subscription")])
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request, role="writer", **_: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)

    def run(stage_one):
        monkeypatch.setattr(thunderstaff_writer_service, "_stage_one", stage_one)
        return pws.run_proposal_writer(session, seed(session).id, ProposalWriterRequest())

    return run


def _stage_one_output(*_args):
    from app.schemas.thunderstaff import ThunderstaffConnector
    from app.services.thunderstaff_writer_service import ThunderstaffWriterOutput

    return ThunderstaffWriterOutput(
        connectors=[ThunderstaffConnector(label="c", category="Business Apps", complexity="medium")],
        overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=["x"],
        executive_summary="e",
    )


def test_a_completed_thunderstaff_run_records_the_resolved_profile(thunderstaff_run) -> None:
    run = thunderstaff_run(_stage_one_output)
    assert run.status == "completed" and run.model_used == "hermes/test-profile"
    stored = json.loads(run.input_json)
    assert stored["variant"] == "thunderstaff_subscription"
    assert stored["hermes_profile"] == "test-profile"  # the request named none


def test_a_failed_thunderstaff_run_keeps_the_requested_profile(thunderstaff_run) -> None:
    def unreachable(*_args):
        raise RuntimeError("Hermes is unreachable (ConnectError).")

    run = thunderstaff_run(unreachable)
    assert run.status == "failed" and run.model_used == "thunderstaff-failed"
    assert json.loads(run.input_json)["hermes_profile"] is None
