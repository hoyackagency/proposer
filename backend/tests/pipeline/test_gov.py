import pytest

from tests.pipeline import artifacts as art, flow, scripts
from tests.pipeline.conftest import REVIEWER_MODELS
from tests.test_gov import acme_context

pytestmark = pytest.mark.pipeline
# A Gov draft carries no SOW exhibits, so the owner fills the attached MSA's Statement of Work fields; left unfilled they print
# as underscore blanks, which the export check blocks as unrendered markdown.
SOW_FIELDS = {
    "sow_scope_product_and_specifications": "A purchase-order intake pilot: mailbox intake, field extraction, a review queue and an audit trail.",
    "sow_schedule_milestones_and_responsibilities": "Pilot in week 6 and handover in week 8, proposed and firm after Acme acceptance testing.",
    "sow_fees_rates_and_payment_terms": "Time and materials at the agreed hourly rate, invoiced monthly in arrears.",
    "sow_support_and_maintenance": "Support and maintenance are not included and are quoted on request.",
    "sow_additional_project_details": "Production ERP posting is excluded from the pilot.",
}


def fill_sow(p: flow.Pipeline, pid: str) -> None:
    response = p.http.patch(f"{flow.API}/proposals/{pid}", json={"msa_fields": SOW_FIELDS})
    assert response.status_code == 200, response.text


def test_gov_proposal_with_msa_runs_end_to_end(pipeline) -> None:
    """Gov template with the MSA attached: narrative and pricing come over HTTP from the scripted gateway.

    The Gov TOC numbers its sections and lists the attached contract as "Contract Attachment"; the contract's own title is in the body.
    The master revision ends no_applicable_changes (the standard scripted revision finds nothing to apply on a Gov draft).
    The fake writer is never used (the Gov path calls gov_narrative and pricing_cost_model through the gateway).
    """
    pipeline.use_script(scripts.gov_script(REVIEWER_MODELS))
    scenario = flow.Scenario(
        name="gov",
        client={"company_name": "Acme Manufacturing (synthetic)", "legal_name": "Acme Manufacturing Inc.", "entity_type": "corporation",
                "formation_jurisdiction": "Delaware", "address": "2 Plant Rd, Dayton, OH 45402", "contact_name": "Riley Chen", "contact_title": "Procurement Lead", "billing_rate": 150},
        proposal={"title": "ACME-2026-017 response", "project_name": "Purchase-order intake pilot", "proposal_template": "gov", "gov_attach_msa": True,
                  "pricing_method": "t_and_m", "msa_template": "MSA-2026.md", "bid_context": acme_context().model_dump(mode="json")},
        draft=None, visuals=False, expected_warns=[], before_write=fill_sow, layout=False)
    result = flow.run_pipeline(pipeline, scenario)

    assert result.review["status"] == "completed" and result.review["valid_reviews"] == 16, result.review
    assert result.review["revision_status"] in {"applied", "no_applicable_changes"}, result.review
    # One outline call, then one call per model-written section.
    assert len(pipeline.gateway.calls_of("gov_outline")) == 1 and len(pipeline.gateway.calls_of("gov_narrative")) == 8
    assert len(pipeline.gateway.calls_of("pricing_cost_model")) == 1
    assert pipeline.gateway.calls_of("pricing_cost_model")[0].body["model_options"] == {"reasoning": {"enabled": True, "effort": "high"}}
    assert pipeline.gateway.calls_of("unknown") == [], [c.user_text[:200] for c in pipeline.gateway.calls_of("unknown")]
    assert pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/visuals").json()["applies"] is False
    for fmt, check in result.checks.items():
        assert flow.block_names(check) == [] and flow.warn_names(check) == [], (fmt, check)
    pdf = result.exports["pdf"]
    assert 10 <= art.pdf_pages(pdf) <= 20, art.pdf_pages(pdf)
    text = art.pdf_text(pdf)
    assert art.pdf_toc_matches_headings(text, ["1. Executive Summary", "4. Technical Approach", "9. Price / Cost Proposal", "Contract Attachment"]) == []
    assert "Master Services Agreement" in text  # the attached contract's own heading, in the body
    assert art.placeholders(result.markdown) == [] and art.internal_leaks(result.markdown) == []
    assert "Acme Manufacturing Inc., a Delaware corporation" in art.msa_preamble(result.markdown)
    flow.assert_ledger_parity(pipeline, expected_callers={"review.attempt", "review.revision", "gov.outline", "gov.narrative", "gov.cost"})
