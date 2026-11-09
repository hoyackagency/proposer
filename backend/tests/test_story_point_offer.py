from decimal import Decimal

import pytest

import app.services.document_service as docs
from app.services import engine_pricing_render as render
from app.services.document_profiles import GOV_BY_ID
from app.services.engine_pricing import OfferView
from app.services.engine_runs import service
from app.services.export_check.model import ExportBlocked
from tests.engine_run_fixtures import offer_view, view_from
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_story_point_engine import story_input


@pytest.fixture(scope="module")
def story_view() -> OfferView:
    return view_from(story_input(), "R2@30")


def adopt_story_run(session, proposal):
    proposal.bidding_methodology = "story_points"
    proposal.max_block_hours = 100
    session.add(proposal)
    session.commit()
    run = service.create_run(session, proposal.id, story_input())
    service.adopt(session, proposal.id, run.id)
    service.set_offer(session, proposal.id, run.id, "R2@30")
    session.refresh(proposal)
    return run


def test_offer_view_carries_story_blocks_only_when_present(story_view) -> None:
    assert story_view.bidding_methodology == "story_points"
    assert [block["id"] for block in story_view.delivery_blocks] == ["BLOCK-A", "BLOCK-B", "BLOCK-C"]
    assert story_view.delivery_blocks[0]["tasks"][0]["id"] == "JIRA-1"
    assert story_view.delivery_blocks[0]["tasks"][0]["acceptance_criteria"][0]["id"] == "AC-101"

    legacy = offer_view()
    assert legacy.bidding_methodology is None and legacy.delivery_blocks is None
    assert "bidding_methodology" not in legacy.model_dump()
    assert "delivery_blocks" not in legacy.model_dump()
    assert "bidding_methodology" not in legacy.model_dump_json()
    assert "delivery_blocks" not in legacy.model_dump_json()


def test_standard_scope_falls_back_to_jira_task_and_acceptance_detail(story_view) -> None:
    table = render.milestone_table(story_view, {})

    assert "BLOCK-A Coherent outcome A" in table
    assert "JIRA-1 Reviewed task 1" in table and "JIRA-2 Reviewed task 2" in table
    assert "10 story points" in table and "40.0 hours" in table
    assert "AC-101: Task 1 satisfies its reviewed outcome." in table
    assert "Verification: Reviewed acceptance test" in table
    assert "AC-201: Outcome A is accepted end to end." in table
    assert "JIRA-3 Reviewed task 3" in table and "JIRA-4 Reviewed task 4" in table


def test_owner_milestone_scope_overrides_jira_fallback(story_view) -> None:
    owner = {"M1": "Owner-approved scope"}
    milestone = story_view.milestones[0]
    scope = render._scope(story_view, owner, milestone)
    standard = render.milestone_table(story_view, owner)
    gov = render.gov_rows(story_view, owner, list(GOV_BY_ID["price_cost"].columns))

    assert scope == "Owner-approved scope"
    assert "JIRA-1" not in scope and "BLOCK-A" not in scope
    assert "JIRA-1" not in standard and "Owner-approved scope" in standard
    assert "JIRA-1" not in gov[0]["Description"] and "Owner-approved scope" in gov[0]["Description"]


def test_standard_and_gov_amounts_still_reconcile_to_engine_fee(story_view) -> None:
    standard = render.milestone_table(story_view, {})
    for milestone in story_view.milestones:
        assert render.money(story_view.row["milestone_amounts"][milestone["id"]]) in standard
    assert render.money(story_view.row["fee"]) in standard
    assert sum((Decimal(story_view.row["milestone_amounts"][m["id"]]) for m in story_view.milestones), Decimal(0)) \
        == Decimal(story_view.row["fee"])

    rows = render.gov_rows(story_view, {}, list(GOV_BY_ID["price_cost"].columns))
    assert len(rows) == len(story_view.milestones)
    assert "JIRA-1 Reviewed task 1" in rows[0]["Description"]
    assert "AC-203: Outcome C is accepted end to end." in rows[1]["Description"]
    assert sum((Decimal(row["Amount"].replace("$", "").replace(",", "")) for row in rows), Decimal(0)) \
        == Decimal(story_view.row["fee"])


def test_current_proposal_cap_blocks_an_oversized_priced_block(offered) -> None:
    session, proposal, _, tmp_path = offered
    adopt_story_run(session, proposal)
    proposal.max_block_hours = 50
    proposal.include_charts = False
    session.add(proposal)
    session.commit()

    with pytest.raises(ExportBlocked) as caught:
        docs.generate_markdown(session, proposal.id, output_dir=tmp_path / "capped")

    findings = [finding for finding in caught.value.report.blocking if finding.id == "delivery_block_too_large"]
    assert len(findings) == 2
    assert {finding.excerpt for finding in findings} == {"BLOCK-A", "BLOCK-B"}
    assert all("50-hour" in finding.message for finding in findings)


def test_priced_block_at_cap_is_allowed_while_larger_blocks_are_named(offered) -> None:
    session, proposal, _, tmp_path = offered
    adopt_story_run(session, proposal)
    proposal.max_block_hours = 40
    proposal.include_charts = False
    session.add(proposal)
    session.commit()

    with pytest.raises(ExportBlocked) as caught:
        docs.generate_markdown(session, proposal.id, output_dir=tmp_path / "capped")

    findings = [finding for finding in caught.value.report.blocking if finding.id == "delivery_block_too_large"]
    assert len(findings) == 2
    assert {finding.excerpt for finding in findings} == {"BLOCK-A", "BLOCK-B"}
    assert all("BLOCK-C" not in finding.message for finding in findings)
