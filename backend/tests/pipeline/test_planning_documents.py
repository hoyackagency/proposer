from __future__ import annotations

import csv
from datetime import datetime
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
from uuid import UUID
import xml.etree.ElementTree as ET
import zipfile

import pytest
from sqlmodel import Session, select
import yaml

import app.services.document_service as document_service
from app.core import db
from app.core.config import get_settings
from app.models import AgentRun, ProposalDefinitionSnapshot
from app.services.engine_pricing_render import money
from app.services.planning_documents.complexity import analyze_complexity
from app.services.planning_documents.schemas import CONTENT_MODELS
from tests.pipeline import artifacts as art, flow, scripts
from tests.pipeline.gateway import Call

pytestmark = pytest.mark.pipeline
FIXTURES = Path(__file__).parent / "fixtures" / "planning"
RESPONSES = json.loads((FIXTURES / "responses.json").read_text(encoding="utf-8"))
SOURCE = (FIXTURES / "source.md").read_text(encoding="utf-8")
FEATURE_OFF = json.loads((FIXTURES / "feature-off.json").read_text(encoding="utf-8"))
DRAFT = {
    **json.loads((Path(__file__).parent / "fixtures" / "standard-draft.json").read_text(encoding="utf-8")),
    "pricing_model": None,
    "pricing": "",
}
# The ten kinds the catalog had before Phase 16 added the service documents (openapi included: a retired kind still
# generates, reviews and downloads). The scripted responses exist for these kinds only.
LEGACY_KINDS = ["lean_canvas", "brd", "frd", "nfr", "ux", "backend", "openapi", "database", "jira_plan", "jira_register"]
SOFTWARE_KINDS = [kind for kind in LEGACY_KINDS if kind != "openapi"]  # the software_development preset
MODEL_KINDS = [kind for kind in LEGACY_KINDS if kind != "jira_register"]
EXPECTED_DOWNLOAD_PAIRS = {
    ("lean_canvas", "markdown"), ("lean_canvas", "json"),
    ("brd", "markdown"), ("brd", "json"),
    ("frd", "markdown"), ("frd", "json"),
    ("nfr", "markdown"), ("nfr", "json"),
    ("ux", "markdown"), ("ux", "json"),
    ("backend", "markdown"), ("backend", "json"),
    ("openapi", "markdown"), ("openapi", "json"), ("openapi", "yaml"),
    ("database", "markdown"), ("database", "json"), ("database", "svg"),
    ("jira_plan", "markdown"), ("jira_plan", "json"), ("jira_plan", "csv"),
    ("jira_register", "markdown"), ("jira_register", "json"), ("jira_register", "csv"),
}
OLD_CANVAS_MARKER = "Generated draft canvas marker"
NEW_CANVAS_MARKER = "Owner edited canvas marker: one validated dispatch record."


def planning_script() -> dict:
    def document(call: Call) -> str:
        kind = json.loads(call.user_text)["document_kind"]
        assert call.kind == f"planning_{kind}"
        assert call.schema_title == CONTENT_MODELS[kind].model_json_schema()["title"]
        return json.dumps(RESPONSES[kind])

    return {
        **{f"planning_{kind}": document for kind in RESPONSES},
        "milestone_scopes": lambda _call: json.dumps({"items": []}),
    }


def snapshot(http, proposal_id: str) -> dict:
    definition = flow._ok(http.get(f"{flow.API}/proposals/{proposal_id}/definition"))
    stored = flow._ok(http.post(
        f"{flow.API}/proposals/{proposal_id}/definition/snapshots",
        json={"expected_hash": definition["definition_hash"]},
    ))
    return {**definition, **stored}


def assert_downloads(http, proposal_id: str, documents: list[dict]) -> dict[tuple[str, str], bytes]:
    offered_pairs = {(document["kind"], export_format) for document in documents for export_format in document["formats"]}
    assert offered_pairs == EXPECTED_DOWNLOAD_PAIRS
    assert len(offered_pairs) == len(EXPECTED_DOWNLOAD_PAIRS) == 24
    downloads: dict[tuple[str, str], bytes] = {}
    suffixes = {"markdown": "md", "json": "json", "yaml": "yaml", "svg": "svg", "csv": "csv"}
    for document in documents:
        kind = document["kind"]
        for export_format in document["formats"]:
            response = http.get(
                f"{flow.API}/proposals/{proposal_id}/planning-documents/{document['id']}/download",
                params={"format": export_format},
            )
            assert response.status_code == 200, (kind, export_format, response.text)
            expected_name = f"{kind}-v{document['current_version']}.{suffixes[export_format]}"
            assert response.headers["content-disposition"] == f'attachment; filename="{expected_name}"'
            downloads[(kind, export_format)] = response.content
            if export_format == "json" and kind != "jira_register":
                assert json.loads(response.content) == document["content"]
            elif export_format == "markdown":
                assert response.headers["content-type"].startswith("text/markdown")
                assert response.text.startswith("# ")
            elif export_format == "yaml":
                assert response.headers["content-type"].startswith("application/yaml")
            elif export_format == "svg":
                assert response.headers["content-type"].startswith("image/svg+xml")
            elif export_format == "csv":
                assert response.headers["content-type"].startswith("text/csv")

    openapi = next(document for document in documents if document["kind"] == "openapi")
    assert yaml.safe_load(downloads[("openapi", "yaml")]) == openapi["content"]

    erd = ET.fromstring(downloads[("database", "svg")])
    assert erd.tag.endswith("svg")
    assert {element.attrib["data-entity"] for element in erd.iter() if "data-entity" in element.attrib} == {"User", "Job"}
    assert {
        element.attrib["data-relationship"] for element in erd.iter() if "data-relationship" in element.attrib
    } == {"user_jobs"}

    for kind in ("jira_plan", "jira_register"):
        rows = list(csv.DictReader(io.StringIO(downloads[(kind, "csv")].decode("utf-8"))))
        assert [row["id"] for row in rows] == ["ACME-101", "ACME-102"]
        assert [(row["story_points"], row["hours_per_story_point"], row["hours"]) for row in rows] == [
            ("5", "4", "20"), ("3", "6", "18")
        ]
        assert sum((Decimal(row["hours"]) for row in rows), Decimal(0)) == Decimal(38)
        assert all(row["delivery_block_id"] == "BLOCK-1" for row in rows)
    assert downloads[("jira_plan", "csv")] == downloads[("jira_register", "csv")]
    register_rows = json.loads(downloads[("jira_register", "json")])
    assert [row["id"] for row in register_rows] == ["ACME-101", "ACME-102"]
    assert [row["hours"] for row in register_rows] == ["20", "18"]
    return downloads


def prepare_planning_offer(p: flow.Pipeline, proposal_id: str, scenario: flow.Scenario, state: dict) -> None:
    http = p.http
    base = f"{flow.API}/proposals/{proposal_id}"
    flow._ok(http.post(f"{base}/sources/notes", json={
        "title": "Synthetic software-development discovery", "text": SOURCE, "selected": True,
    }))
    original = snapshot(http, proposal_id)
    state["snapshots"] = [original]

    settings = flow._ok(http.put(f"{base}/planning-documents/settings", json={
        "profile": "software_development", "apply_profile": True,
    }))
    assert settings == {
        "profile": "software_development",
        "kinds": SOFTWARE_KINDS,
        "methodology": "story_points",
        "max_block_hours": 100,
    }

    queued = http.post(f"{base}/planning-documents/generate?background=true", json={
        "definition_snapshot_id": original["id"], "kinds": list(reversed(LEGACY_KINDS)),
    })
    assert queued.status_code == 202, queued.text
    job = flow.wait_until(
        lambda: flow._ok(http.get(f"{base}/agents/write-jobs/{queued.json()['id']}")),
        lambda value: value["status"] in {"completed", "failed"}, budget=90,
    )
    assert job["status"] == "completed", job
    state["planning_run_id"] = job["agent_run_id"]

    documents = flow._ok(http.get(f"{base}/planning-documents"))
    assert [document["kind"] for document in documents] == LEGACY_KINDS
    assert all(document["current_version"] == 1 for document in documents)
    assert all(document["versions"][0]["status"] == "draft" and document["source_id"] is None for document in documents)
    assert flow._ok(http.get(f"{base}/definition"))["text"] == original["text"]
    assert flow._ok(http.get(f"{base}/sources"))[0]["kind"] == "notes"
    by_kind = {document["kind"]: document for document in documents}
    assert by_kind["jira_register"]["content"]["plan"] == by_kind["jira_plan"]["content"]
    assert by_kind["jira_register"]["content"]["plan_reference"] == {
        "version_id": by_kind["jira_plan"]["versions"][0]["id"],
        "content_sha256": by_kind["jira_plan"]["versions"][0]["content_sha256"],
    }
    state["downloads"] = assert_downloads(http, proposal_id, documents)

    for document in documents:
        reviewed = flow._ok(http.post(
            f"{base}/planning-documents/{document['id']}/review", json={"channel": "owner"},
        ))
        assert reviewed["versions"][0]["status"] == "reviewed" and reviewed["source_id"] is not None
    reviewed_snapshot = snapshot(http, proposal_id)
    state["snapshots"].append(reviewed_snapshot)
    assert OLD_CANVAS_MARKER in reviewed_snapshot["text"]
    assert sum(item.get("kind") == "planning_document" for item in reviewed_snapshot["manifest"]) == 10

    lean = flow._ok(http.get(f"{base}/planning-documents/{by_kind['lean_canvas']['id']}"))
    old_source_id = lean["source_id"]
    edited_content = dict(lean["content"])
    edited_content["problem"] = [NEW_CANVAS_MARKER]
    edited = flow._ok(http.put(f"{base}/planning-documents/{lean['id']}", json={
        "content": edited_content, "channel": "owner", "expected_version": 1,
    }))
    assert edited["current_version"] == 2 and edited["source_id"] is None
    assert [version["status"] for version in edited["versions"]] == ["draft", "reviewed"]
    old_source = next(source for source in flow._ok(http.get(f"{base}/sources")) if source["id"] == old_source_id)
    assert old_source["archived"] is True and old_source["selected"] is False
    draft_definition = flow._ok(http.get(f"{base}/definition"))["text"]
    assert OLD_CANVAS_MARKER not in draft_definition and NEW_CANVAS_MARKER not in draft_definition
    draft_snapshot = snapshot(http, proposal_id)
    state["snapshots"].append(draft_snapshot)

    flow._ok(http.post(f"{base}/planning-documents/{lean['id']}/review", json={"channel": "owner"}))
    final = snapshot(http, proposal_id)
    state["snapshots"].append(final)
    assert NEW_CANVAS_MARKER in final["text"] and OLD_CANVAS_MARKER not in final["text"]
    final_documents = flow._ok(http.get(f"{base}/planning-documents"))
    edited_downloads = assert_downloads(http, proposal_id, final_documents)
    assert NEW_CANVAS_MARKER in edited_downloads[("lean_canvas", "markdown")].decode("utf-8")
    assert edited_downloads[("lean_canvas", "json")] != state["downloads"][("lean_canvas", "json")]

    complexity = analyze_complexity({document["kind"]: document["content"] for document in final_documents})
    assert complexity.calibration_status == "not_calibrated" and complexity.missing_documents == []
    assert [factor.score for factor in complexity.factors] == [3, 2, 2, 1, 2, 3, 3]
    assert all(factor.status == "provided" for factor in complexity.factors)

    jira = next(document for document in final_documents if document["kind"] == "jira_plan")
    jira_version = next(version for version in jira["versions"] if version["version"] == 1)
    response = http.post(
        f"{base}/planning-documents/{jira['id']}/versions/{jira_version['id']}/engine-run",
    )
    assert response.status_code == 201, response.text
    run = response.json()
    assert run["status"] == "complete", run["reason"]
    assert run["inputs"]["bidding_methodology"] == "story_points"
    assert run["inputs"]["delivery_block_cap_hours"] == "100"
    assert run["inputs"]["runs"] == [] and run["inputs"]["classifications"] == []
    assert run["outputs"]["gate"]["status"] == "not_applicable"
    assert run["outputs"]["estimate"]["size_sfp"] is None
    assert Decimal(run["outputs"]["estimate"]["base_hours"]) == Decimal(38)
    lines = [line for package in run["inputs"]["packages"] for line in package["lines"]]
    assert [(line["quantity"], line["hours_per_unit"], line["unit"]) for line in lines] == [
        ("5", "4", "story_point"), ("3", "6", "story_point")
    ]
    blocks = run["outputs"]["client"]["delivery_blocks"]
    assert len(blocks) == 1 and Decimal(blocks[0]["hours"]) == Decimal(38) <= 100
    assert [(task["id"], task["hours"]) for task in blocks[0]["tasks"]] == [("ACME-101", "20"), ("ACME-102", "18")]
    state["run"] = run

    adopted = flow._ok(http.post(f"{base}/engine-runs/{run['id']}/adopt"))
    assert adopted["adopted"] is True
    row = next(row for row in run["outputs"]["client"]["menu"] if row["row_id"] == "R2@30")
    assert row["priced"] is True and row["selectable"] is True
    flow._ok(http.put(f"{base}/engine-offer", json={"run_id": run["id"], "row_id": row["row_id"]}))
    state["row"] = row
    scenario.write_body = {
        "definition_snapshot_id": final["id"], "force_llm": True,
        "allow_research_plan": False, "research_mode": "off",
    }


def test_planning_documents_run_through_priced_reviewed_exports(pipeline, monkeypatch) -> None:
    # The scripted plan carries a model-written rate of 6 on one task and the figures below follow it; the owner's rate
    # (wave 4) would make every task 4, so this test is about the exports and keeps the model's rate.
    monkeypatch.setattr(get_settings(), "planning_hours_per_story_point", None)
    pipeline.use_script(planning_script())
    state: dict = {}
    scenario = flow.Scenario(
        name="planning-documents",
        client={
            "company_name": "Acme Field Service (synthetic)", "legal_name": "Acme Field Service LLC",
            "entity_type": "limited liability company", "formation_jurisdiction": "Texas",
            "address": "1 Main St, Austin, TX 78701", "contact_name": "Riley Stone",
            "contact_title": "Operations Lead", "billing_rate": 175,
        },
        proposal={
            "title": "Acme job coordination", "project_name": "Acme job coordination",
            "pricing_method": "fixed_price", "msa_template": "MSA-2026.md", "include_charts": True,
        },
        draft=DRAFT, visuals=False, expected_warns=[],
    )
    scenario.before_write = lambda p, proposal_id: prepare_planning_offer(p, proposal_id, scenario, state)
    result = flow.run_pipeline(pipeline, scenario)

    planning_calls = [call for call in pipeline.gateway.calls if call.kind.startswith("planning_")]
    assert [call.kind for call in planning_calls] == [f"planning_{kind}" for kind in MODEL_KINDS]
    original = state["snapshots"][0]
    for call in planning_calls:
        prompt = json.loads(call.user_text)
        assert prompt["frozen_source"] == original["text"]
        assert prompt["definition_snapshot_id"] == original["id"]
    assert "planning_jira_register" not in {call.kind for call in planning_calls}
    assert len(RESPONSES) == 10

    assert result.review["status"] == "completed" and result.review["valid_reviews"] == 16
    assert result.review["revision_status"] == "applied"
    assert scripts.FIXED_SUMMARY in result.markdown and scripts.GUARANTEE not in result.markdown
    review_calls = pipeline.gateway.calls_of("review")
    assert len(review_calls) == 16
    assert all(NEW_CANVAS_MARKER in call.user_text for call in review_calls)
    assert all(OLD_CANVAS_MARKER not in call.user_text for call in review_calls)
    writer_runs = flow._ok(pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/agents/runs"))
    writer = next(run for run in writer_runs if run["agent_name"] == "proposal_writer")
    assert json.loads(writer["input_json"])["definition_snapshot_id"] == state["snapshots"][-1]["id"]

    with Session(db.engine) as session:
        stored = list(session.exec(select(ProposalDefinitionSnapshot).where(
            ProposalDefinitionSnapshot.proposal_id == UUID(result.proposal_id),
        )).all())
        by_id = {str(row.id): row for row in stored}
        for expected in state["snapshots"]:
            row = by_id[expected["id"]]
            assert row.text == expected["text"]
            assert row.manifest_json == json.dumps(expected["manifest"], sort_keys=True)
            assert row.definition_hash == expected["definition_hash"]
        planning_run = session.get(AgentRun, UUID(state["planning_run_id"]))
        assert planning_run.status == "completed" and planning_run.tokens_used == 900

    offer = flow._ok(pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/engine-offer"))
    assert offer["stale_reason"] is None and offer["applies"] is True
    for export_format, check in result.checks.items():
        assert flow.block_names(check) == [], (export_format, check)
        assert flow.warn_names(check) == [], (export_format, check)

    row = state["row"]
    assert sum((Decimal(value) for value in row["milestone_amounts"].values()), Decimal(0)) == Decimal(row["fee"])
    assert money(row["fee"]) in result.markdown
    assert all(money(value) in result.markdown for value in row["milestone_amounts"].values())
    assert "ACME-101 Implement job creation" in result.markdown
    assert "ACME-102 Implement customer notification" in result.markdown
    assert "5 story points" in result.markdown and "20.0 hours" in result.markdown
    assert "3 story points" in result.markdown and "18.0 hours" in result.markdown
    assert "AC-101: A dispatcher can save a valid job." in result.markdown

    story_figure = "*Figure: Story points and hours by delivery block. BLOCK-1: 8 SP, 38 h.*"
    assert story_figure in art.markdown_figures(result.exports["markdown"])
    assert result.print_html.count("<svg") >= 4
    assert "Story points and hours by delivery block" in result.print_html
    pdf_text = art.pdf_text(result.exports["pdf"])
    assert "Story points and hours by delivery block" in pdf_text
    with zipfile.ZipFile(result.exports["docx"]) as archive:
        docx_xml = archive.read("word/document.xml").decode("utf-8")
    assert "BLOCK-1: 8 SP, 38 h" in docx_xml
    assert art.docx_chart_count(result.exports["docx"]) == art.print_html_chart_count(result.print_html)

    for text in (result.markdown, pdf_text, docx_xml):
        assert art.placeholders(text) == []
        assert art.internal_leaks(text) == []
        for marker in ("planning.documents", "frozen_source", "content_sha256", "agent_run_id", "not_calibrated"):
            assert marker not in text
    assert pipeline.gateway.base.startswith("http://127.0.0.1:")
    assert all(call.headers.get("authorization") == "Bearer test-hermes-key" for call in pipeline.gateway.calls)
    assert pipeline.gateway.calls_of("unknown") == []
    flow.assert_ledger_parity(pipeline, expected_callers={
        "planning.documents", "review.attempt", "review.revision", "review.audit", "engine.milestones", "layout.kit",
    })
    planning_rows = [row for row in flow.ledger_rows() if row.caller == "planning.documents"]
    assert len(planning_rows) == 9
    assert all(str(row.proposal_id) == result.proposal_id for row in planning_rows)
    assert all(str(row.agent_run_id) == state["planning_run_id"] for row in planning_rows)
    assert all(row.profile == "proposal-writer" and row.usage_source == "gateway" for row in planning_rows)


class PinnedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 1, 1)


def test_feature_off_standard_behavior_and_markdown_bytes_are_unchanged(pipeline, monkeypatch) -> None:
    monkeypatch.setattr(document_service, "datetime", PinnedDatetime)
    scenario = flow.Scenario(
        name="planning-feature-off",
        client={
            "company_name": "Acme Intake (synthetic)", "legal_name": "Acme Intake LLC",
            "entity_type": "limited liability company", "formation_jurisdiction": "Texas",
            "address": "1 Main St, Austin, TX 78701", "contact_name": "Jordan Lee",
            "contact_title": "Operations Lead", "billing_rate": 150,
        },
        proposal={
            "title": "Acme intake pilot", "project_name": "Acme intake pilot", "pricing_method": "t_and_m",
            "msa_template": "none", "payment_terms": {"type": "deposit_monthly", "advance_percent": 20},
        },
        draft=json.loads((Path(__file__).parent / "fixtures" / "standard-draft.json").read_text(encoding="utf-8")),
        visuals=False, expected_warns=[],
    )
    result = flow.run_pipeline(pipeline, scenario)

    catalog = flow._ok(pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/planning-documents/catalog"))
    # A new General proposal preselects its two kinds. This alone must never start planning.
    assert catalog["settings"] == {
        "profile": "general", "kinds": ["brd", "delivery_plan"], "methodology": "sfp", "max_block_hours": None,
    }
    assert flow._ok(pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/planning-documents")) == []
    assert flow._ok(pipeline.http.get(f"{flow.API}/proposals/{result.proposal_id}/sources")) == []
    assert not [call for call in pipeline.gateway.calls if call.kind.startswith("planning_")]
    assert result.review["status"] == "completed" and result.review["revision_status"] == "applied"
    assert scripts.FIXED_SUMMARY in result.markdown and scripts.GUARANTEE not in result.markdown
    assert art.print_html_chart_count(result.print_html) == 2
    assert "story_points" not in result.print_html
    assert not any("Story points and hours by delivery block" in figure for figure in art.markdown_figures(result.exports["markdown"]))
    assert art.placeholders(result.markdown) == [] and art.internal_leaks(result.markdown) == []
    for check in result.checks.values():
        assert flow.block_names(check) == [] and flow.warn_names(check) == []

    digest = hashlib.sha256(result.exports["markdown"].read_bytes()).hexdigest()
    assert digest == FEATURE_OFF["standard_markdown_sha256"], digest
    flow.assert_ledger_parity(pipeline, expected_callers={
        "review.attempt", "review.revision", "review.audit", "layout.kit",
    })
