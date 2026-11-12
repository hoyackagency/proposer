"""An offering-bound Upwork bid, end to end through the scripted Hermes gateway.

Seed the greenfield offering over the API, bind two proposals to it and write each as a background job (the only path
that runs the planning chain): one unattended (chain priced, engine run adopted, offer set, offering letter structure on
the writer request) and one with the review gate (chain gated, no engine run, the bid still written).
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

import app.services.proposal_writer_service as pws
from scripts import seed_offerings
from tests.pipeline import flow
from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from tests.pipeline.test_planning_documents import SOURCE, planning_script

pytestmark = pytest.mark.pipeline
STANDARD = json.loads((Path(__file__).parent / "fixtures" / "standard-draft.json").read_text(encoding="utf-8"))
LETTER = (
    "We build new web applications from an idea through a working first release, and this scheduling portal is the "
    "kind of system we make. Our engineers start with the dispatcher workflow you described, ship a small version "
    "your coordinators can use within weeks, and keep every change reviewable as you learn from real jobs. "
    "Shall we talk through the first release this week?"
)
PAST_WORK = {
    "id": "greenfield-dispatch", "title": "Dispatch scheduling platform", "client_type": "field service operator",
    "client_name": "Hidden Dispatch Co", "may_name_client": False,
    "summary": "Built a dispatch scheduling platform from scratch.", "offerings": ["greenfield"],
}
CLIENT = {
    "company_name": "Acme Field Service (synthetic)", "legal_name": "Acme Field Service LLC",
    "entity_type": "limited liability company", "formation_jurisdiction": "Texas",
    "address": "1 Main St, Austin, TX 78701", "contact_name": "Riley Stone", "contact_title": "Operations Lead",
    "billing_rate": 175,
}
DRAFT = {**STANDARD, "executive_summary": LETTER, "pricing_model": None, "pricing": ""}
WRITE_BODY = {"input_text": SOURCE, "force_llm": True, "allow_research_plan": False, "research_mode": "off",
              "short_upwork_summary": True}


def new_proposal(http, title: str, **extra) -> str:
    client = flow._ok(http.post(f"{flow.API}/clients", json={**CLIENT, "company_name": f"{CLIENT['company_name']} {title}"}))
    body = {"title": title, "project_name": title, "client_id": client["id"], "pricing_method": "fixed_price",
            "msa_template": "none", "upwork_safe": True, "offering_key": "greenfield", **extra}
    return flow._ok(http.post(f"{flow.API}/proposals", json=body))["id"]


def background_write(http, proposal_id: str) -> tuple[dict, dict]:
    """Queue write-from-input in the background and wait for the job; the job and the writer run it produced."""
    queued = http.post(f"{flow.API}/proposals/{proposal_id}/agents/write-from-input?background=true", json=WRITE_BODY)
    assert queued.status_code == 202, queued.text
    job = flow.wait_until(
        lambda: flow._ok(http.get(f"{flow.API}/proposals/{proposal_id}/agents/write-jobs/{queued.json()['id']}")),
        lambda value: value["status"] in {"completed", "failed"}, budget=120,
    )
    assert job["status"] == "completed", job
    run = flow._ok(http.get(f"{flow.API}/proposals/{proposal_id}/agents/runs/{job['agent_run_id']}"))
    assert run["status"] in ("completed", "needs_review"), run
    return job, run


def chain_of(run: dict) -> dict:
    return json.loads(run["input_json"])["planning_chain"]


def test_offering_bid_unattended_and_gated(pipeline, monkeypatch) -> None:
    http = pipeline.http
    pipeline.use_script(planning_script())
    requests: list = []
    real_writer = pws._run_writer_tasks

    def recording_writer(proposal, client, qa_records, pricing, request, *args, **kwargs):
        requests.append((str(proposal.id), request))
        return real_writer(proposal, client, qa_records, pricing, request, *args, **kwargs)

    # conftest's fake writer is the monkeypatched attribute; wrap it so each request is recorded.
    monkeypatch.setattr(pws, "_run_writer_tasks", recording_writer)
    pipeline.set_draft(DRAFT)

    seeded = seed_offerings.seed(http, flow.API)
    assert seeded == {"created": 6, "updated": 0, "unchanged": 0}
    profile = flow._ok(http.get(f"{flow.API}/company-profile"))
    profile["past_performance"] = [PAST_WORK, {**PAST_WORK, "id": "audit-only", "title": "Audit work", "offerings": ["audit"]}]
    flow._ok(http.put(f"{flow.API}/company-profile", json=profile))

    # 1. Unattended: the chain generates, reviews, runs and adopts the engine, and offers a row before the writer runs.
    unattended = new_proposal(http, "Unattended greenfield bid")
    detail = flow._ok(http.get(f"{flow.API}/proposals/{unattended}"))
    assert detail["offering_key"] == "greenfield" and detail["effective_review_gate"] is False
    job, run = background_write(http, unattended)
    chain = chain_of(run)
    assert chain["status"] == "priced", chain
    assert chain["reason"] == "no_target_cheapest_row"  # no capacity target, so the cheapest priced, selectable row
    assert chain["documents"] == list(DOCUMENT_CATALOG)
    assert chain["reviewed"] == chain["documents"]
    runs = flow._ok(http.get(f"{flow.API}/proposals/{unattended}/engine-runs"))
    assert [item["id"] for item in runs] == [chain["engine_run_id"]]
    engine_run = flow._ok(http.get(f"{flow.API}/proposals/{unattended}/engine-runs/{chain['engine_run_id']}"))
    assert engine_run["adopted"] is True and engine_run["status"] == "complete"
    menu = engine_run["outputs"]["client"]["menu"]
    eligible = [row for row in menu if row["priced"] and row["selectable"]]
    assert chain["offer_row_id"] == min(eligible, key=lambda row: float(row["fee"]))["row_id"]
    offer = flow._ok(http.get(f"{flow.API}/proposals/{unattended}/engine-offer"))
    assert offer["stale_reason"] is None and offer["applies"] is True
    assert json.dumps(offer).count(chain["offer_row_id"]) >= 1

    sent = dict(requests)[unattended]
    structure = sent.letter_structure
    assert structure is not None and [move.id for move in structure.moves] == ["can_do", "past_work", "how", "close"]
    assert [(item.name, item.detail) for item in structure.sourced_experience] == [
        ("Dispatch scheduling platform", "field service operator")]
    assert "Hidden Dispatch Co" not in structure.model_dump_json()
    written = json.loads(run["output_json"])
    words = len(written["executive_summary"].split())
    assert 50 <= words <= 90, words
    assert "$" not in written["executive_summary"]
    assert json.loads(run["input_json"])["offering_key"] == "greenfield"

    # 2. Review gate: the chain stops after generation, no engine run, but the bid is still written.
    gated = new_proposal(http, "Gated greenfield bid", review_gate=True)
    assert flow._ok(http.get(f"{flow.API}/proposals/{gated}"))["effective_review_gate"] is True
    gated_job, gated_run = background_write(http, gated)
    gated_chain = chain_of(gated_run)
    assert gated_chain["status"] == "gated" and gated_chain["reason"] == "review_gate", gated_chain
    assert gated_chain["engine_run_id"] is None and gated_chain["reviewed"] == []
    assert flow._ok(http.get(f"{flow.API}/proposals/{gated}/engine-runs")) == []
    gated_documents = flow._ok(http.get(f"{flow.API}/proposals/{gated}/planning-documents"))
    assert len(gated_documents) == 10
    assert all(doc["versions"][0]["status"] == "draft" for doc in gated_documents)
    assert 50 <= len(json.loads(gated_run["output_json"])["executive_summary"].split()) <= 90
    assert dict(requests)[gated].letter_structure is not None

    for pid, written_job in ((unattended, job), (gated, gated_job)):  # let each automatic review settle before teardown
        flow.wait_until(
            lambda pid=pid, written_job=written_job: flow._ok(http.get(
                f"{flow.API}/proposals/{pid}/automatic-review", params={"run_id": written_job["agent_run_id"]})),
            lambda status: bool(status.get("terminal")), budget=120,
        )

    planning_calls = [call for call in pipeline.gateway.calls if call.kind.startswith("planning_")]
    assert len(planning_calls) == 18  # nine model-called kinds for each proposal
    assert pipeline.gateway.calls_of("unknown") == []
    assert pipeline.gateway.base.startswith("http://127.0.0.1:")


def test_offering_bid_at_an_approved_rate_prices_hours_times_that_rate(pipeline) -> None:
    """Updraft sets billing_rate_override at create; the engine prices the bid at exactly it, the stored writer run carries
    the exact fee table, and the rendered pricing names no other rate (owner, 2026-11-12)."""
    http = pipeline.http
    pipeline.use_script(planning_script())
    pipeline.set_draft(DRAFT)
    seed_offerings.seed(http, flow.API)

    pid = new_proposal(http, "Approved rate greenfield bid", billing_rate_override=150)
    job, run = background_write(http, pid)
    chain = chain_of(run)
    assert chain["status"] == "priced", chain
    engine_run = flow._ok(http.get(f"{flow.API}/proposals/{pid}/engine-runs/{chain['engine_run_id']}"))
    assert engine_run["inputs"]["commercial"]["approved_rate"] == "150"
    row = next(r for r in engine_run["outputs"]["client"]["menu"] if r["row_id"] == chain["offer_row_id"])
    assert row["unit"] == row["premium_unit"] == "150"  # the proposal is upwork_safe: nothing is grossed up either

    model = json.loads(run["output_json"])["pricing_model"]
    assert model["pricing_method"] == "fixed_price" and model["billing_rate"] == 150
    assert model["milestones"] and model["total_budget"] == float(row["fee"])
    for milestone in model["milestones"]:
        assert milestone["estimate"] == round(milestone["hours"] * model["billing_rate"], 2)
    assert Decimal(str(model["total_hours"])) == sum((Decimal(str(m["hours"])) for m in model["milestones"]), Decimal(0))
    assert sum((Decimal(str(m["estimate"])) for m in model["milestones"]), Decimal(0)) == Decimal(str(model["total_budget"]))

    internal_units = {r["engine_unit"] for r in engine_run["outputs"]["internal"]["rows"] if "engine_unit" in r}
    preview = http.get(f"{flow.API}/proposals/{pid}/documents/preview").text
    assert "$150.00/hour" in preview and "specialized" not in preview.lower()
    for unit in internal_units - {"150"}:
        assert f"${float(unit):,.2f}/hour" not in preview

    flow.wait_until(
        lambda: flow._ok(http.get(f"{flow.API}/proposals/{pid}/automatic-review", params={"run_id": job["agent_run_id"]})),
        lambda status: bool(status.get("terminal")), budget=120,
    )

    # the pipeline's final draft, read after the review and master revision settled (the scripted panel's revision applies
    # no changes, so this is the first writer run itself): it still carries the exact fee table
    final = flow._ok(http.get(f"{flow.API}/proposals/{pid}/agents/runs/latest/proposal-writer"))
    final_model = json.loads(final["output_json"])["pricing_model"]
    assert final_model is not None and final_model["billing_rate"] == 150 and final_model["pricing_method"] == "fixed_price"
    assert [(m["milestone"], m["hours"], m["estimate"]) for m in final_model["milestones"]] == [
        (m["milestone"], m["hours"], m["estimate"]) for m in model["milestones"]]
    assert Decimal(str(final_model["total_budget"])) == Decimal(row["fee"])
    assert Decimal(str(final_model["total_hours"])) == sum((Decimal(str(m["hours"])) for m in final_model["milestones"]), Decimal(0))
    for field in ("timeline_weeks", "recommended_weekly_hours", "weekly_burn"):
        assert final_model[field] == model[field]
