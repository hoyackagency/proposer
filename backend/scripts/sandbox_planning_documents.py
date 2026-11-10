#!/usr/bin/env python
"""Retain one deterministic planning-document proposal from the sandbox on :8100.

Run after ``scripts/sandbox.sh up`` with the project's Python:

    python backend/scripts/sandbox_planning_documents.py

The sandbox has no Hermes gateway. This script therefore seeds the checked-in scripted responses and a short draft
through a container-local fixture command, then drives review, snapshots, every document download, the Jira engine run,
adoption, offer selection and proposal exports over real HTTP. No model call is made and no fixture text is represented
as model-written. The successful proposal and client remain in the sandbox for owner inspection.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request
from uuid import UUID, uuid4
import xml.etree.ElementTree as ET
import zipfile

import yaml

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

DEFAULT_BASE = "http://localhost:8100/api/v1"
DEFAULT_OUTPUT = Path("/home/hoyack/work/proposer/outputs/planning-documents-sample")
FIXTURES = BACKEND / "tests" / "pipeline" / "fixtures"
COMPOSE_PROJECT = "proposer-est"
EDITED_CANVAS_MARKER = "Synthetic reviewer edit: one validated dispatch record."
MODEL_LABEL = "synthetic-fixture-not-model-written"


@dataclass
class HTTPResult:
    status: int
    headers: dict[str, str]
    content: bytes


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def request(
    base: str,
    method: str,
    path: str,
    body: dict | None = None,
    *,
    expected: int | None = None,
    timeout: int = 300,
) -> HTTPResult:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = HTTPResult(response.status, dict(response.headers.items()), response.read())
    except urllib.error.HTTPError as exc:
        result = HTTPResult(exc.code, dict(exc.headers.items()), exc.read())
    success = 200 <= result.status < 300 if expected is None else result.status == expected
    require(
        success,
        f"{method} {path}: expected HTTP {expected or '2xx'}, got {result.status}: "
        f"{result.content[:1000].decode('utf-8', errors='replace')}",
    )
    return result


def json_call(base: str, method: str, path: str, body: dict | None = None, *, expected: int | None = None) -> dict | list:
    result = request(base, method, path, body, expected=expected)
    return json.loads(result.content) if result.content else {}


def snapshot(base: str, proposal_id: str) -> dict:
    preview = json_call(base, "GET", f"/proposals/{proposal_id}/definition")
    stored = json_call(
        base,
        "POST",
        f"/proposals/{proposal_id}/definition/snapshots",
        {"expected_hash": preview["definition_hash"]},
        expected=201,
    )
    return {**preview, **stored}


def short_draft(run_id: str) -> dict:
    return {
        "overview_objectives": (
            "Acme dispatchers enter each job in a spreadsheet and again in the calendar. This synthetic proposal "
            "covers one validated job record, scheduling and customer notification, with a dispatcher retaining "
            "control of every entry."
        ),
        "issues_you_face": (
            "Duplicate entry creates conflicting job details and missed schedule changes. Dispatchers cannot rely "
            "on either copy as the complete record, and customers may receive stale information."
        ),
        "solutions_that_define_success": (
            "Implement the reviewed ACME-101 job-creation workflow and ACME-102 notification workflow. Acceptance "
            "requires a dispatcher to save a valid job and a confirmed job to send one notification. The two tasks "
            "form one coherent 38-hour delivery block using their separately stated story-point rates."
        ),
        "scope_limitations": [
            "Accounting migration is excluded.",
            "The notification provider remains Acme's existing provider.",
            "Story-point rates are synthetic planning judgments, not calibrated actuals.",
        ],
        "pricing": "",
        "executive_summary": (
            "Riley,\n\nThank you for the opportunity to provide this synthetic proposal. The reviewed plan replaces "
            "duplicate job entry with one validated record and a customer notification. The delivery block and its "
            "task-level acceptance criteria are itemized in pricing. The next step is owner review of this sandbox "
            "sample; no approval or production authorization is implied.\n\n-Brandon Cross\nFounder, Hoyack LLC"
        ),
        "adversarial_estimate_notes": [],
        "research_plan": [],
        "relevant_experience_ids": [],
        "pricing_model": None,
        "engine_run_id": run_id,
    }


def seed_in_backend(payload: dict) -> None:
    require(os.environ.get("COMPOSE_PROJECT_NAME") != "proposer", "refusing the live compose project 'proposer'")
    env = dict(os.environ)
    env.pop("COMPOSE_PROJECT_NAME", None)
    command = [
        "docker", "compose", "-p", COMPOSE_PROJECT,
        "-f", str(ROOT / "docker-compose.yml"),
        "-f", str(ROOT / "docker-compose.sandbox.yml"),
        "exec", "-T", "backend", "python", "/app/scripts/sandbox_planning_documents.py", "--seed-fixtures",
    ]
    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )
    if result.stdout.strip():
        print(result.stdout.strip())
    require(result.returncode == 0, f"fixture seed failed ({result.returncode}): {result.stderr[-2000:]}")


def seed_fixtures(payload: dict) -> None:
    from sqlmodel import Session

    from app.core.db import engine
    from app.models import PlanningDocument
    from app.schemas.proposal_writer import ProposalDraft
    from app.services.planning_documents.catalog import DOCUMENT_CATALOG
    from app.services.planning_documents.service import edit_document
    from app.services.proposal_writer_service import _save_draft_run

    proposal_id = UUID(payload["proposal_id"])
    with Session(engine) as session:
        for kind, content in payload.get("documents", {}).items():
            if kind == "jira_register":
                continue
            document = PlanningDocument(
                proposal_id=proposal_id,
                kind=kind,
                title=DOCUMENT_CATALOG[kind]["title"],
                selected=True,
            )
            session.add(document)
            session.commit()
            session.refresh(document)
            edit_document(
                session,
                proposal_id,
                document.id,
                content,
                channel="agent",
                definition_snapshot_id=UUID(payload["definition_snapshot_id"]),
            )
        if payload.get("draft") is not None:
            draft = ProposalDraft.model_validate(payload["draft"])
            run = _save_draft_run(
                session,
                proposal_id,
                draft,
                input_json={
                    "definition_snapshot_id": payload["definition_snapshot_id"],
                    "fixture": MODEL_LABEL,
                    "model_calls": 0,
                },
                status="needs_review",
                model_used=MODEL_LABEL,
                layout_reason=None,
            )
            print(f"seeded synthetic proposal draft {run.id}; model calls: 0")
    if payload.get("documents"):
        print(f"seeded {len(payload['documents'])} deterministic planning drafts; model calls: 0")


def download_planning(base: str, proposal_id: str, documents: list[dict], output: Path) -> dict[str, str]:
    suffixes = {"markdown": "md", "json": "json", "yaml": "yaml", "svg": "svg", "csv": "csv"}
    downloaded: dict[tuple[str, str], bytes] = {}
    paths: dict[str, str] = {}
    for document in documents:
        kind = document["kind"]
        for export_format in document["formats"]:
            result = request(
                base,
                "GET",
                f"/proposals/{proposal_id}/planning-documents/{document['id']}/download?format={export_format}",
            )
            name = f"{kind}-v{document['current_version']}.{suffixes[export_format]}"
            require(
                result.headers.get("content-disposition") == f'attachment; filename="{name}"',
                f"unexpected download filename for {kind}/{export_format}: {result.headers}",
            )
            target = output / "documents" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(result.content)
            downloaded[(kind, export_format)] = result.content
            paths[f"{kind}/{export_format}"] = str(target)
    require(len(downloaded) == 24, f"expected 24 planning downloads, got {len(downloaded)}")

    by_kind = {document["kind"]: document for document in documents}
    openapi = yaml.safe_load(downloaded[("openapi", "yaml")])
    require(openapi == by_kind["openapi"]["content"], "OpenAPI YAML differs from reviewed JSON")
    erd = ET.fromstring(downloaded[("database", "svg")])
    require(erd.tag.endswith("svg"), "database SVG is not an SVG document")
    require(
        {element.attrib["data-entity"] for element in erd.iter() if "data-entity" in element.attrib} == {"User", "Job"},
        "ERD entities do not match the fixture",
    )
    require(
        {element.attrib["data-relationship"] for element in erd.iter() if "data-relationship" in element.attrib}
        == {"user_jobs"},
        "ERD relationship is missing",
    )
    csv_payloads = {}
    for kind in ("jira_plan", "jira_register"):
        rows = list(csv.DictReader(io.StringIO(downloaded[(kind, "csv")].decode("utf-8"))))
        require([row["id"] for row in rows] == ["ACME-101", "ACME-102"], f"{kind} task IDs differ")
        require(sum((Decimal(row["hours"]) for row in rows), Decimal(0)) == Decimal(38), f"{kind} hours differ")
        csv_payloads[kind] = rows
    require(
        downloaded[("jira_plan", "csv")] == downloaded[("jira_register", "csv")],
        "Jira plan and register CSV exports differ",
    )
    require(
        json.loads(downloaded[("jira_register", "json")])[0]["hours"] == "20",
        "Jira register JSON is not the deterministic task register",
    )
    return paths


def export_proposal(base: str, proposal_id: str, row: dict, output: Path) -> tuple[dict[str, str], dict]:
    paths: dict[str, str] = {}
    checks = {}
    for export_format in ("markdown", "docx", "pdf"):
        check = json_call(base, "POST", f"/proposals/{proposal_id}/documents/check?format={export_format}")
        checks[export_format] = check
        blocking = [finding for finding in check.get("findings", []) if finding.get("severity") == "block"]
        require(not blocking, f"{export_format} export check blocks: {blocking}")
        record = json_call(base, "POST", f"/proposals/{proposal_id}/documents/{export_format}")
        result = request(base, "GET", f"/proposals/{proposal_id}/documents/{record['id']}")
        target = output / "proposal" / record["filename"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(result.content)
        paths[export_format] = str(target)

    markdown = Path(paths["markdown"]).read_text(encoding="utf-8")
    with zipfile.ZipFile(paths["docx"]) as archive:
        docx_xml = archive.read("word/document.xml").decode("utf-8")
    from pypdf import PdfReader

    pdf = PdfReader(paths["pdf"])
    pdf_text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    for label, text in (("Markdown", markdown), ("DOCX", docx_xml), ("PDF", pdf_text)):
        require("ACME-101" in text and "ACME-102" in text, f"{label} lacks Jira task detail")
        require("AC-101" in text and "AC-102" in text, f"{label} lacks acceptance detail")
        for marker in ("planning.documents", "frozen_source", "content_sha256", "agent_run_id", "not_calibrated"):
            require(marker not in text, f"{label} leaked internal marker {marker}")
    require("Story points and hours by delivery block" in markdown, "Markdown lacks the story-point figure")
    require("Story points and hours by delivery block" in pdf_text, "PDF lacks the story-point chart")
    require("BLOCK-1: 8 SP, 38 h" in docx_xml, "DOCX lacks the story-point chart values")
    require(sum((Decimal(value) for value in row["milestone_amounts"].values()), Decimal(0)) == Decimal(row["fee"]),
            "proposal milestone amounts do not reconcile to the offered fee")
    return paths, {"checks": checks, "pdf_pages": len(pdf.pages)}


def run_flow(base: str, output: Path) -> dict:
    deadline = time.monotonic() + 60
    while True:
        try:
            json_call(base, "GET", "/clients")
            break
        except (OSError, RuntimeError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)
    responses = json.loads((FIXTURES / "planning" / "responses.json").read_text(encoding="utf-8"))
    source = (FIXTURES / "planning" / "source.md").read_text(encoding="utf-8")
    suffix = uuid4().hex[:12]
    client_id = None
    proposal_id = None
    complete = False
    try:
        client = json_call(base, "POST", "/clients", {
            "company_name": f"Acme Field Service {suffix} (synthetic)",
            "legal_name": "Acme Field Service LLC",
            "entity_type": "limited liability company",
            "formation_jurisdiction": "Texas",
            "address": "1 Main St, Austin, TX 78701",
            "contact_name": "Riley Stone",
            "contact_title": "Operations Lead",
            "billing_rate": 175,
        })
        client_id = client["id"]
        proposal = json_call(base, "POST", "/proposals", {
            "client_id": client_id,
            "title": f"Acme job coordination {suffix}",
            "project_name": "Acme job coordination",
            "pricing_method": "fixed_price",
            "msa_template": "none",
            "include_charts": True,
        })
        proposal_id = proposal["id"]
        base_path = f"/proposals/{proposal_id}"
        print(f"created retained synthetic client {client_id} and proposal {proposal_id}")
        json_call(base, "POST", f"{base_path}/sources/notes", {
            "title": "Synthetic software-development discovery",
            "text": source,
            "selected": True,
        })
        original = snapshot(base, proposal_id)
        settings = json_call(base, "PUT", f"{base_path}/planning-documents/settings", {
            "profile": "software_development",
            "apply_profile": True,
        })
        require(settings["methodology"] == "story_points" and settings["max_block_hours"] == 100,
                f"software profile settings differ: {settings}")
        seed_in_backend({
            "proposal_id": proposal_id,
            "definition_snapshot_id": original["id"],
            "documents": responses,
        })
        documents = json_call(base, "GET", f"{base_path}/planning-documents")
        require(len(documents) == 10 and all(document["current_version"] == 1 for document in documents),
                "fixture documents did not produce ten v1 drafts")
        require(all(document["versions"][0]["status"] == "draft" and document["source_id"] is None
                    for document in documents), "fixture documents were reviewed or sourced before HTTP review")
        require(json_call(base, "GET", f"{base_path}/definition")["text"] == original["text"],
                "draft fixtures changed the definition before review")
        for document in documents:
            reviewed = json_call(
                base,
                "POST",
                f"{base_path}/planning-documents/{document['id']}/review",
                {"channel": "agent"},
            )
            require(reviewed["versions"][0]["status"] == "reviewed" and reviewed["source_id"] is not None,
                    f"HTTP review failed for {document['kind']}")
        reviewed_snapshot = snapshot(base, proposal_id)
        require(sum(item.get("kind") == "planning_document" for item in reviewed_snapshot["manifest"]) == 10,
                "reviewed snapshot does not contain all ten document sources")

        lean = next(document for document in documents if document["kind"] == "lean_canvas")
        lean = json_call(base, "GET", f"{base_path}/planning-documents/{lean['id']}")
        old_source_id = lean["source_id"]
        edited_content = dict(lean["content"])
        edited_content["problem"] = [EDITED_CANVAS_MARKER]
        edited = json_call(base, "PUT", f"{base_path}/planning-documents/{lean['id']}", {
            "content": edited_content,
            "channel": "agent",
            "expected_version": 1,
        })
        require(edited["current_version"] == 2 and edited["source_id"] is None, "Lean canvas edit did not create v2 draft")
        sources = json_call(base, "GET", f"{base_path}/sources")
        old_source = next(source for source in sources if source["id"] == old_source_id)
        require(old_source["archived"] and not old_source["selected"], "editing did not archive the old source")
        draft_definition = json_call(base, "GET", f"{base_path}/definition")
        require(EDITED_CANVAS_MARKER not in draft_definition["text"], "unreviewed v2 entered the definition")
        require(reviewed_snapshot["text"] != draft_definition["text"], "reviewed snapshot text was not preserved")
        json_call(base, "POST", f"{base_path}/planning-documents/{lean['id']}/review", {"channel": "agent"})
        final_snapshot = snapshot(base, proposal_id)
        require(EDITED_CANVAS_MARKER in final_snapshot["text"], "reviewed v2 did not enter the final snapshot")

        documents = json_call(base, "GET", f"{base_path}/planning-documents")
        planning_paths = download_planning(base, proposal_id, documents, output)
        jira = next(document for document in documents if document["kind"] == "jira_plan")
        version = next(version for version in jira["versions"] if version["version"] == jira["current_version"])
        run = json_call(
            base,
            "POST",
            f"{base_path}/planning-documents/{jira['id']}/versions/{version['id']}/engine-run",
            expected=201,
        )
        require(run["status"] == "complete", f"Jira engine run failed: {run.get('reason')}")
        require(run["inputs"]["bidding_methodology"] == "story_points", "run did not use story points")
        require(run["inputs"]["delivery_block_cap_hours"] == "100", "run lost the 100-hour cap")
        require(run["outputs"]["gate"]["status"] == "not_applicable", "story-point run invoked the SFP gate")
        require(Decimal(run["outputs"]["estimate"]["base_hours"]) == Decimal(38), "story-point hours differ")
        blocks = run["outputs"]["client"]["delivery_blocks"]
        require(len(blocks) == 1 and Decimal(blocks[0]["hours"]) == Decimal(38), "delivery block differs")
        require(all(Decimal(block["hours"]) <= 100 for block in blocks), "delivery block exceeds 100 hours")
        calculations = json_call(base, "GET", f"{base_path}/engine-runs/{run['id']}/calculations?limit=1")
        require(calculations["trace_status"] == "recorded" and calculations["reconciliation"] == [],
                f"engine calculations do not reconcile: {calculations}")
        replay = json_call(base, "POST", f"{base_path}/engine-runs/{run['id']}/replay")
        require(replay["status"] == "reproduced", f"engine replay failed: {replay}")
        adopted = json_call(base, "POST", f"{base_path}/engine-runs/{run['id']}/adopt")
        require(adopted["adopted"] is True, "engine run was not adopted")
        row = next(row for row in run["outputs"]["client"]["menu"] if row["row_id"] == "R2@30")
        require(row["priced"] and row["selectable"], "expected granular offer row is not selectable")
        offer = json_call(base, "PUT", f"{base_path}/engine-offer", {"run_id": run["id"], "row_id": row["row_id"]})
        require(offer["run_id"] == run["id"] and offer["row_id"] == row["row_id"], "offer was not selected")

        seed_in_backend({
            "proposal_id": proposal_id,
            "definition_snapshot_id": final_snapshot["id"],
            "draft": short_draft(run["id"]),
        })
        proposal_paths, export_evidence = export_proposal(base, proposal_id, row, output)
        output.mkdir(parents=True, exist_ok=True)
        manifest = {
            "synthetic": True,
            "model_calls": 0,
            "model_written": False,
            "fixture": "backend/tests/pipeline/fixtures/planning/responses.json plus short_draft()",
            "base_url": base,
            "client_id": client_id,
            "proposal_id": proposal_id,
            "definition_snapshots": {
                "original": original["id"],
                "reviewed_v1": reviewed_snapshot["id"],
                "final_v2": final_snapshot["id"],
            },
            "planning_document_count": len(documents),
            "planning_download_count": len(planning_paths),
            "engine_run_id": run["id"],
            "engine_replay": replay["status"],
            "offer": {"row_id": row["row_id"], "fee": row["fee"], "hours": row["billed_hours"]},
            "delivery_blocks": blocks,
            "planning_downloads": planning_paths,
            "proposal_downloads": proposal_paths,
            "export_evidence": export_evidence,
        }
        manifest_path = output / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        complete = True
        return manifest
    finally:
        if not complete:
            if proposal_id is not None:
                json_call(base, "DELETE", f"/proposals/{proposal_id}")
            if client_id is not None:
                json_call(base, "DELETE", f"/clients/{client_id}", expected=204)
            print("failed run cleaned up its synthetic proposal and client; no failed sample retained", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--seed-fixtures", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.seed_fixtures:
        seed_fixtures(json.load(sys.stdin))
        return 0
    from urllib.parse import urlparse

    base = args.base_url.rstrip("/")
    if urlparse(base).port == 8000:
        print("refusing to run against port 8000 (the live stack); use the sandbox on :8100", file=sys.stderr)
        return 2
    manifest = run_flow(base, args.output_dir)
    print(
        f"Planning document sandbox sample: PASS; proposal={manifest['proposal_id']}; "
        f"24 planning downloads; run={manifest['engine_run_id']}; output={args.output_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
