import json
from pathlib import Path

import pytest

import app.services.document_service as document_service
from app.services.layout.holes import LIMITS
from app.services.layout.repair import GRAPH_TRIED, NO_FIT
from tests.pipeline import artifacts as art, flow, scripts

pytestmark = pytest.mark.pipeline
DRAFT = json.loads((Path(__file__).parent / "fixtures" / "standard-draft.json").read_text(encoding="utf-8"))
HEADINGS = ["Engagement at a Glance", "Overview & Objectives", "Issues You Face", "Solutions That Define Success", "Pricing", "Executive Summary", "Master Services Agreement"]


def test_standard_proposal_runs_end_to_end(pipeline) -> None:
    """Write → one review (16 reviewers over HTTP) → one master revision → the cover visual → check → PDF, DOCX, Markdown,
    then one owner answer → one answer pass → check → PDF and DOCX of the pass's draft.

    Visuals: the cover is the one slot. After its pick it is "approved" (counts only tally choose/generating/failed, so
    all are 0). The DOCX shows one visual picture: the cover (embedded as a picture after the logo, not a word/media PNG
    but the slot's .print.jpg); docx_visual_count counts picture references, hence one.
    The three warns are the client details the record leaves blank (entity type, formation jurisdiction, address),
    printed as generic words.
    """
    scenario = flow.Scenario(
        name="standard",
        client={"company_name": "Acme Intake (synthetic)", "contact_name": "Jordan Lee", "contact_title": "Operations Lead", "billing_rate": 150},
        proposal={"title": "Acme intake pilot", "project_name": "Acme intake pilot", "pricing_method": "t_and_m", "msa_template": "MSA-2026.md",
                  "payment_terms": {"type": "deposit_monthly", "advance_percent": 20}},
        draft=DRAFT, visuals=True, expected_warns=["msa_placeholder", "msa_placeholder", "msa_placeholder"])
    result = flow.run_pipeline(pipeline, scenario)

    review = result.review
    assert (review["status"], review["valid_reviews"], review["expected_reviews"]) == ("completed", 16, 16), review
    assert review["revision_status"] == "applied" and review["decisions"]["applied"] == 1 and review["authored_count"] == 2, review
    assert len(pipeline.gateway.calls_of("review")) == 16 and len(pipeline.gateway.calls_of("master_revision")) == 1
    # WS11: two reviewers quote the guarantee (one material claim); the out-of-offer request is a minor claim, still sent.
    _, claims = scripts.revision_prompt_parts(pipeline.gateway.calls_of("master_revision")[0].user_text.rsplit("\nJSON schema:\n", 1)[0])
    by_quote = {c["quote"]: c for c in claims}
    assert (by_quote[scripts.GUARANTEE]["reviewers"], by_quote[scripts.GUARANTEE]["material"]) == (2, True), claims
    assert (by_quote[scripts.OUTSIDE_QUOTE]["reviewers"], by_quote[scripts.OUTSIDE_QUOTE]["material"]) == (1, False), claims
    # Every member finding of the two-reviewer claim maps to that claim's decision.
    panel = pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/adversarial-reviews/{review['panel_id']}").json()
    revision, findings = panel["revision"], panel["rounds"][0]["findings"]
    (decision,) = [d for d in revision["decisions"] if d["cluster_key"] == by_quote[scripts.GUARANTEE]["cluster_key"]]
    members = [f["stable_key"] for f in findings if f["proposal_quote"] == scripts.GUARANTEE]
    assert len(members) == 2 and sorted(decision["members"]) == sorted(members), (decision, members)
    assert decision["decision"] == "apply" and all(revision["decisions_by_finding"][k] == decision for k in members), revision
    # The report's claims: one material (the guarantee), so the rubric-2.0 verdict is CONCERNS.
    clusters = panel["rounds"][0]["report"]["clusters"]
    assert [c["cluster_key"] for c in clusters if c["material"]] == [by_quote[scripts.GUARANTEE]["cluster_key"]], clusters
    assert review["verdict"] == "CONCERNS", review
    # The scripted writer left the out-of-offer claim to the owner.
    outside = by_quote[scripts.OUTSIDE_QUOTE]["cluster_key"]
    assert [o["cluster_key"] for o in review["owner_needed"]] == [outside], review["owner_needed"]
    assert review["decisions"]["owner_needed"] == 1 and review["answers"]["last_pass"] is None, review
    assert all(c.headers.get("authorization") == "Bearer test-hermes-key" for c in pipeline.gateway.calls)
    assert pipeline.gateway.calls_of("unknown") == [], [c.user_text[:200] for c in pipeline.gateway.calls_of("unknown")]

    assert result.visuals["counts"] == {"choose": 0, "generating": 0, "failed": 0}, result.visuals["counts"]
    assert [s["status"] for s in result.visuals["slots"]] == ["approved"] and all(s["approved_candidate_id"] for s in result.visuals["slots"])
    assert len(pipeline.gateway.calls_of("scenes")) >= 1 and len(pipeline.comfy.submitted) == 2

    for fmt, check in result.checks.items():
        assert flow.block_names(check) == [], (fmt, check)
        assert flow.warn_names(check) == scenario.expected_warns, (fmt, check)

    pdf, docx, md = result.exports["pdf"], result.exports["docx"], result.exports["markdown"]
    # The layout pass packs the next section onto a short page (rung 1): 16 pages before it, 15 with it.
    assert 15 <= art.pdf_pages(pdf) <= 22, art.pdf_pages(pdf)
    text = art.pdf_text(pdf)
    assert art.pdf_toc_matches_headings(text, HEADINGS) == []
    # WS13: numbered sections in the text layer, and the glance chart is Figure 1.1.
    assert art.pdf_has_numbered_headings(text), text[:1500]
    assert art.pdf_first_figure_ok(text, art.print_html_chart_count(result.print_html)), text[:3000]
    assert art.print_html_chart_count(result.print_html) == 2 and art.docx_chart_count(docx) == 2 and len(art.markdown_figures(md)) == 2
    assert "Engagement at a Glance" in result.markdown
    assert art.docx_visual_count(docx) == 1
    assert art.placeholders(result.markdown) == [] and art.internal_leaks(result.markdown) == []
    assert scripts.GUARANTEE not in result.markdown and scripts.FIXED_SUMMARY in result.markdown and scripts.NEW_LIMITATION in result.markdown
    preamble = art.msa_preamble(result.markdown)
    assert "Acme Intake (synthetic), a privately held company (“Client”)" in preamble, preamble

    # The owner answers that claim; one answer pass applies it and its run becomes the finalized draft.
    status = flow.answer_and_apply(pipeline.http, result.proposal_id, review["panel_id"], outside, scripts.OWNER_ANSWER)
    last = status["answers"]["last_pass"]
    assert last["status"] == "completed" and last["error"] is None and last["counts"]["applied"] == 1, status["answers"]
    assert status["finalized_run_id"] == last["run_id"] and status["finalized_is_current"], status
    assert status["answers"]["pending"] == 0 and status["owner_needed"][0]["answer_status"] == "applied", status
    # The pass's new wording is reported: counted with the master revision's, listed on the pass and in its report section.
    assert last["authored_sentences"] == [{"section": "scope_limitations", "sentence": scripts.ANSWER_LIMITATION}], last
    assert status["authored_count"] == review["authored_count"] + 1 == 3, status
    report = pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/adversarial-reviews/{review['panel_id']}/report")
    assert report.status_code == 200 and f"Finalized draft: {last['run_id']}" in report.text, report.text[:400]
    pass_section = report.text.split("## Owner-answer pass 1", 1)[1]
    assert "Status: completed" in pass_section and "### New wording to check before sending" in pass_section, pass_section
    assert f"- scope_limitations: {scripts.ANSWER_LIMITATION}" in pass_section, pass_section
    assert len(pipeline.gateway.calls_of("owner_answers")) == 1 and len(pipeline.gateway.calls_of("commitment_audit")) == 2
    (answer_call,) = pipeline.gateway.calls_of("owner_answers")
    _, answered = scripts.revision_prompt_parts(answer_call.user_text.rsplit("\nJSON schema:\n", 1)[0])
    assert [(c["cluster_key"], c["owner_answer"]) for c in answered] == [(outside, scripts.OWNER_ANSWER)], answered
    for fmt in ("pdf", "docx"):
        check = flow._ok(pipeline.http.post(f"{flow.API}/proposals/{result.proposal_id}/documents/check", params={"format": fmt}))
        assert flow.block_names(check) == [] and flow.warn_names(check) == scenario.expected_warns, (fmt, check)
        # WS13: the Word export runs no Chromium pass. The API serves the export on a worker thread of this process, so
        # a counting wrapper on the module's HTML-to-PDF renderer sees every call; the PDF export (two to four passes: pass 1
        # with sentinels, the layout loop, the final) is the positive control that the wrapper is reached.
        pdf_renders: list = []
        real_render = document_service._render_html_to_pdf
        document_service._render_html_to_pdf = lambda *a, **k: pdf_renders.append(a) or real_render(*a, **k)
        try:
            record = flow._ok(pipeline.http.post(f"{flow.API}/proposals/{result.proposal_id}/documents/{fmt}"))
        finally:
            document_service._render_html_to_pdf = real_render
        assert (2 <= len(pdf_renders) <= LIMITS.max_renders) if fmt == "pdf" else pdf_renders == [], (fmt, pdf_renders)
        download = pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/documents/{record['id']}")
        assert download.status_code == 200 and len(download.content) > 1000, (fmt, download.status_code)
    markdown = flow._ok(pipeline.http.post(f"{flow.API}/proposals/{result.proposal_id}/documents/markdown"))
    answered_md = (pipeline.documents_dir / markdown["storage_key"]).read_text(encoding="utf-8")
    assert scripts.ANSWER_LIMITATION in answered_md and scripts.NEW_LIMITATION in answered_md and scripts.GUARANTEE not in answered_md
    flow.assert_ledger_parity(pipeline, expected_callers={"review.attempt", "review.revision", "review.answers", "review.audit", "visuals.scenes", "layout.kit"},
                              answer_passes=1)


def test_pipeline_exports_with_kit(pipeline) -> None:
    """Write -> one review -> the worker prepares the layout kit (one layout-editor call at effort high) -> the PDF's check
    report says the export used it. No MSA and no visuals: the kit is the only addition to the review-then-export path."""
    scenario = flow.Scenario(
        name="kit",
        client={"company_name": "Acme Intake (synthetic)", "contact_name": "Jordan Lee", "contact_title": "Operations Lead", "billing_rate": 150},
        proposal={"title": "Acme intake pilot", "project_name": "Acme intake pilot", "pricing_method": "t_and_m", "msa_template": "none",
                  "payment_terms": {"type": "deposit_monthly", "advance_percent": 20}},
        draft=DRAFT, visuals=False, expected_warns=[])
    result = flow.run_pipeline(pipeline, scenario)
    assert result.review["status"] == "completed" and result.review["revision_status"] == "applied", result.review
    assert result.layout["state"] == "ready" and result.layout["declined"] == [], result.layout
    assert result.layout["counts"]["candidates"] == 2, result.layout
    assert result.layout["counts"]["pull_lines"] == 1 and result.layout["prepared_at"], result.layout
    (kit_call,) = pipeline.gateway.calls_of("layout_kit")
    assert kit_call.profile == "layout-editor" and kit_call.schema_title == "LayoutKit"
    assert kit_call.body["model_options"] == {"reasoning": {"enabled": True, "effort": "high"}}
    assert "Set draft_hash" in kit_call.user_text and DRAFT["issues_you_face"][:60] in kit_call.user_text
    layout = result.checks["pdf"]["layout"]
    assert layout["repairs"], layout   # LC1: this scenario must place at least one kit item
    assert any(r["rung"] in ("chart", "labelled_figure", "pull_line", "filler", "tightened") for r in layout["repairs"]), layout
    assert all(r["rung"] != "pull_line" or r["detail"] == GRAPH_TRIED.format(reason=NO_FIT) for r in layout["repairs"]), layout
    assert any(d["item"] == "candidate current_future (Issues You Face)"
               and d["reason"] == "half footprint does not serve a small hole" for d in layout["declined"]), layout
    assert layout["kit_state"] == "ready" and layout["renders"] <= 4, layout
    assert result.checks["docx"]["layout"] is None  # repairs are PDF-only
    status = flow._ok(pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/automatic-review"))
    assert status["finalized_is_current"] is True  # a layout_editor run is never the draft
    for fmt, check in result.checks.items():
        assert flow.block_names(check) == [] and flow.warn_names(check) == [], (fmt, check)
    flow.assert_ledger_parity(pipeline, expected_callers={"review.attempt", "review.revision", "layout.kit"})


OVER_REASON = "The approval queue and the audit export are protected scope, and together they need the full pilot hours."


def test_over_budget_fixed_price_write_names_the_budget(pipeline) -> None:
    """§7.2: a fixed-price write over the client's $12,000 budget prints the budget row and the gap sentence in Pricing,
    and the Executive Summary carries the statement after the master revision (finalisation restores it)."""
    draft = {**DRAFT, "pricing_model": {**DRAFT["pricing_model"], "budget_gap_reason": OVER_REASON}}
    scenario = flow.Scenario(
        name="over-budget",
        client={"company_name": "Acme Intake (synthetic)", "contact_name": "Jordan Lee", "contact_title": "Operations Lead", "billing_rate": 150},
        proposal={"title": "Acme intake pilot", "project_name": "Acme intake pilot", "pricing_method": "fixed_price", "msa_template": "MSA-2026.md"},
        draft=draft, visuals=False, expected_warns=[],
        write_body={**flow.Scenario.__dataclass_fields__["write_body"].default_factory(), "target_budget": 12000})
    result = flow.run_pipeline(pipeline, scenario)
    sentence = f"This price is $3,000 (25%) above your stated budget of $12,000. {OVER_REASON}"
    pricing = result.markdown.split("# Pricing", 1)[1].split("\n# ", 1)[0]
    summary = result.markdown.split("# Executive Summary", 1)[1].split("\n# ", 1)[0]
    assert "| Your stated budget | $12,000 |" in pricing and sentence in pricing, pricing
    assert sentence in summary, summary
    for fmt, check in result.checks.items():
        assert flow.block_names(check) == [] and "budget_unstated" not in flow.warn_names(check), (fmt, check)

    pricing = result.markdown.split("# Pricing", 1)[1].split("\n# ", 1)[0]
    assert "credited against the milestone acceptance invoices" in pricing and "on acceptance of each milestone" in pricing
    assert "| Fixed price |" in pricing and "Recommended weekly burn" not in pricing and pricing.count("Payment terms:") == 1
    glance = result.markdown.split("# Engagement at a Glance", 1)[1].split("\n# ", 1)[0]
    assert "Month " not in glance and "Payment terms:" not in glance


TERM_SENTENCE = ("Term: notwithstanding Section 5.1.1, this Statement of Work runs for an initial six months and then month to month; "
                 "either Party may end it on thirty (30) days' notice.")
CLIENT = {"company_name": "Acme Intake (synthetic)", "contact_name": "Jordan Lee", "contact_title": "Operations Lead", "billing_rate": 150}


def test_subscription_month_to_month_prints_the_fee_and_the_sow_term(pipeline) -> None:
    draft = {**DRAFT, "pricing_model": {**DRAFT["pricing_model"], "monthly_fee": 2500, "term_months": 6}}
    scenario = flow.Scenario(
        name="subscription-m2m", client=CLIENT, draft=draft, visuals=False, layout=False,
        proposal={"title": "Acme ops subscription", "project_name": "Acme ops subscription", "pricing_method": "subscription",
                  "msa_template": "MSA-2026.md"},
        expected_warns=["msa_placeholder", "msa_placeholder", "msa_placeholder"],
        write_body={"input_text": "Six months, then month to month.", "force_llm": True, "allow_research_plan": False,
                    "research_mode": "off", "pricing_method": "subscription",
                    "engagement_term": {"initial_months": 6, "then": "month_to_month"}})
    result = flow.run_pipeline(pipeline, scenario)
    assert TERM_SENTENCE in result.markdown
    assert result.markdown.count("Term: notwithstanding Section 5.1.1") == 1   # 5.1.1 itself stays standard: pinned by tests/test_msa_fields.py
    # (the pipeline fixture tests/pipeline/fixtures/MSA-2026.md has no 5.1.1 clause and no {{initial_term_months}})
    assert "$2,500" in result.markdown.split("# Pricing", 1)[1]        # Task 13's monthly-fee terms print the fee


def test_short_bid_write_omits_the_glance_and_experience_and_keeps_the_msa(pipeline) -> None:
    scenario = flow.Scenario(
        name="short-bid", client=CLIENT, draft=DRAFT, visuals=False, layout=False,
        proposal={"title": "Acme intake fix", "project_name": "Acme intake fix", "pricing_method": "t_and_m",
                  "msa_template": "MSA-2026.md", "payment_terms": {"type": "deposit_monthly", "advance_percent": 20}},
        expected_warns=["msa_placeholder", "msa_placeholder", "msa_placeholder"],
        write_body={"input_text": "Please keep it to one page if possible.", "force_llm": True, "allow_research_plan": False,
                    "research_mode": "off"})
    result = flow.run_pipeline(pipeline, scenario)
    runs = flow._ok(pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/agents/runs"))
    first = min((r for r in runs if r["agent_name"] == "proposal_writer"), key=lambda r: r["created_at"])
    assert json.loads(first["input_json"])["short_bid"] is True
    assert "Engagement at a Glance" not in result.markdown and "Relevant Experience" not in result.markdown
    assert "Master Services Agreement" in result.markdown   # §12 Q2
    assert art.print_html_chart_count(result.print_html) <= 2   # no investment chart; phases (never hours beside it, Q1)
