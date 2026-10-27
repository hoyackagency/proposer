import json
from pathlib import Path

import pytest

from tests.engine_run_fixtures import SYNTHETIC_PLAN, synthetic_input
from tests.pipeline import artifacts as art, flow, scripts

pytestmark = pytest.mark.pipeline
DRAFT = {**json.loads((Path(__file__).parent / "fixtures" / "standard-draft.json").read_text(encoding="utf-8")), "pricing_model": None, "pricing": ""}
HEADINGS = ["Engagement at a Glance", "Overview & Objectives", "Issues You Face", "Solutions That Define Success", "Pricing", "Executive Summary", "Master Services Agreement"]


def adopt_offer(p: flow.Pipeline, pid: str) -> None:
    """Engine run, adopt it, set the offer: all before the draft is written so the offer is not stale."""
    base = f"{flow.API}/proposals/{pid}"
    payload = json.loads(synthetic_input().model_dump_json())
    payload["estimate"]["milestone_plan"] = SYNTHETIC_PLAN
    run = p.http.post(f"{base}/engine-runs", json=payload)
    assert run.status_code == 201 and run.json()["status"] == "complete", run.text
    run_id = run.json()["id"]
    assert p.http.post(f"{base}/engine-runs/{run_id}/adopt").json()["adopted"] is True
    assert p.http.put(f"{base}/engine-offer", json={"run_id": run_id, "row_id": "R1@30"}).status_code == 200


def test_engine_priced_proposal_carries_the_charts(pipeline) -> None:
    """Engine run -> adopt -> offer -> write -> review -> the cover visual -> check -> exports, with the four charts everywhere.

    Visual and chart counting follow test_standard. A complete client record leaves no msa_placeholder warn.
    """
    scenario = flow.Scenario(
        name="engine",
        client={"company_name": "Acme Build (synthetic)", "legal_name": "Acme Build LLC", "entity_type": "limited liability company",
                "formation_jurisdiction": "Texas", "address": "1 Main St, Austin, TX 78701", "contact_name": "Sam Ortiz", "contact_title": "COO", "billing_rate": 175},
        proposal={"title": "Acme build program", "project_name": "Acme build program", "pricing_method": "fixed_price", "msa_template": "MSA-2026.md", "include_charts": True},
        draft=DRAFT, visuals=True, expected_warns=[], before_write=adopt_offer)
    result = flow.run_pipeline(pipeline, scenario)

    assert result.review["status"] == "completed" and result.review["valid_reviews"] == 16, result.review
    assert pipeline.gateway.calls_of("unknown") == [], [c.user_text[:200] for c in pipeline.gateway.calls_of("unknown")]
    offer = pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/engine-offer").json()
    assert offer["stale_reason"] is None, offer
    for fmt, check in result.checks.items():
        assert flow.block_names(check) == [] and flow.warn_names(check) == [], (fmt, check)

    pdf, docx, md = result.exports["pdf"], result.exports["docx"], result.exports["markdown"]
    # The layout pass closes a glance that spilled onto a second page (the glance fit) and packs Scope onto a short page
    # (rung 1): 20 pages before it, 18 with it.
    assert 18 <= art.pdf_pages(pdf) <= 26, art.pdf_pages(pdf)
    assert art.pdf_toc_matches_headings(art.pdf_text(pdf), HEADINGS) == []
    assert art.print_html_chart_count(result.print_html) == 4 and art.docx_chart_count(docx) == 4 and len(art.markdown_figures(md)) == 4
    assert "Engagement at a Glance" in result.markdown
    assert art.docx_visual_count(docx) == 1
    assert art.placeholders(result.markdown) == [] and art.internal_leaks(result.markdown) == []
    assert "Acme Build LLC, a Texas limited liability company with offices located at 1 Main St, Austin, TX 78701" in art.msa_preamble(result.markdown)
    assert "{{" not in result.markdown
    assert len(pipeline.gateway.calls_of("milestone_scopes")) >= 1
    assert scripts.MILESTONE_SCOPE.format(id="M1") in result.markdown
    flow.assert_ledger_parity(pipeline, expected_callers={"review.attempt", "review.revision", "visuals.scenes", "engine.milestones", "layout.kit"})
