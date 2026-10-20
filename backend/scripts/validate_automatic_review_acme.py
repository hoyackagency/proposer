"""Synthetic Acme E2E: HTTP input -> writer -> ONE automatic review -> ONE writer master revision
-> finalized draft -> export.

Scenarios (--scenario):
  one-pass (default)  cfo-astra returns REVISE with two medium findings (round score 98, PASS under rubric 2.0). The scripted
                      writer master revision removes the unsupported guarantee from the executive summary,
                      appends one qualifying scope limitation and declines the other finding as outside the
                      offer (with an offer basis). The revision becomes the finalized draft and exports.
                      An owner edit after finalization then starts no new review and still exports.
  revision-fails      Same review; the writer call raises. The reviewed base draft stays the latest and
                      final draft, revision_status is "failed" and export is allowed.

Runs the real application lifespan worker, persistence, Hermes HTTP transport, scoring, master-revision
guards and browser UI. Only model responses are scripted: reviewers through a local HTTP gateway, the
writer through gov_writer_service._call_json (the writer's structured call the revision uses).
Uses a temporary database and never calls live providers.
"""

import argparse
from contextlib import contextmanager, ExitStack
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

RFP = """SYNTHETIC ACME RFP: Provide a proposed eight-week intake pilot.
Human approval is required before ERP posting. Buyer provides mailbox access.
Approved pricing: 100 hours at $150/hour, total $15,000. No uptime guarantee is supplied.
This synthetic acceptance scenario does not require a contract attachment."""
GUARANTEE = "We guarantee flawless delivery."
OUTSIDE_QUOTE = "Human approval precedes every ERP posting."
DRAFT = dict(
    overview_objectives="Acme needs a controlled intake pilot.",
    issues_you_face="Manual entry delays purchasing.",
    solutions_that_define_success=OUTSIDE_QUOTE,
    scope_limitations=["Buyer supplies mailbox access."],
    pricing="100 hours at $150/hour, total $15,000.",
    executive_summary=GUARANTEE,
    adversarial_estimate_notes=[],
    pricing_model=dict(
        billing_rate=150,
        total_hours=100,
        total_budget=15000,
        milestones=[
            dict(
                milestone="Pilot",
                scope="Controlled intake",
                hours=100,
                estimate=15000,
                tasks=[dict(task="Build and test", hours=100)],
            )
        ],
    ),
)
# What the scripted writer master revision writes (no figures, so the figure guard accepts it).
FIXED_SUMMARY = "Proposed intake pilot with buyer acceptance."
NEW_LIMITATION = (
    "Delivery dates are proposed and become firm only after Acme acceptance testing."
)
# The sentences of the applied edits that are not word for word from the reviewed draft: the
# owner reads them before sending (panel revision.authored_sentences, signal authored_count).
AUTHORED = [
    dict(section="executive_summary", sentence=FIXED_SUMMARY),
    dict(section="scope_limitations", sentence=NEW_LIMITATION),
]
NEW_WORDING = "New wording to check before sending"
# Round 7: the master revision block shows the commitment auditor's count (scripted: no flags).
AUDIT_LINE = (
    f"Commitment auditor: 0 of {len(AUTHORED)} new sentences flagged as a commitment and removed"
    " before saving."
)
OFFER_BASIS = (
    "Outside the offer: the Acme RFP supplies no uptime guarantee and the engagement is the "
    "controlled intake pilot only; a round-the-clock managed support desk is not a Hoyack "
    "deliverable in this proposal."
)
REVISION_SUMMARY = (
    "Removed the unsupported delivery guarantee, qualified delivery dates as an assumption, and "
    "declined managed support as outside the offer."
)
OWNER_EDIT = "Acme needs a controlled intake pilot with owner-approved wording."
IN_PROGRESS = "Automatic review in progress; the finalized draft will be ready shortly."
# Editable by the master revision (default template); every other key must stay byte-identical.
EDITABLE = {
    "overview_objectives",
    "issues_you_face",
    "solutions_that_define_success",
    "executive_summary",
    "scope_limitations",
}
WORKER_POLL_SECONDS = 2


def revision_prompt_parts(prompt):
    """(current draft, sent findings) from the master-revision prompt the backend composes."""
    draft_marker, findings_marker = "\n\nCURRENT DRAFT (JSON):\n", "\n\nFINDINGS ("
    end = prompt.rindex(findings_marker)
    start = prompt.rindex(draft_marker, 0, end) + len(draft_marker)
    findings = prompt[prompt.index("\n", end + len(findings_marker)) + 1 :]
    return json.loads(prompt[start:end]), json.loads(findings)


def scripted_commitment_audit(prepared=None, audit=None, prompt=None):
    """Scripted commitment auditor (round 6, K4; round 7, A1; round 8, B2): answers "no
    commitment" for every listed sentence id (Sn) and "no protection removed" for every removed
    sentence id (Rn). The worker's auditor seam (prepared, request) and the structured call
    (prompt=...) both accept it."""
    from app.schemas.adversarial import CommitmentAudit
    from app.services.adversarial import revision

    if audit is not None:
        assert (audit.items or audit.removals) and "COMMITMENT AUDIT" in audit.prompt, audit
        ids = [item["id"] for item in audit.items]
        removed = [item["id"] for item in audit.removals]
    else:
        assert prompt and "COMMITMENT AUDIT" in prompt
        ids = revision.audit_ids(prompt)
        removed = revision.audit_removed_ids(prompt)
    assert ids or removed, "the auditor prompt lists no sentence ids"
    return CommitmentAudit(
        verdicts=[{"id": i, "commitment": False, "reason": "scripted"} for i in ids]
        + [{"id": i, "removes_protection": False, "reason": "scripted"} for i in removed]
    )


def scripted_master_revision(prompt, schema, request=None):
    """Scripted writer answer, shaped exactly like the real structured call's output.

    Applies the guarantee finding (replaces the unsupported sentence in the executive summary and
    appends one qualifying scope limitation), declines the
    managed-support finding as outside the offer, and leaves anything else to the owner."""
    from app.schemas.adversarial import FindingDecision, MasterRevision, RevisionEdit

    assert schema is MasterRevision, schema
    assert "MASTER REVISION" in prompt and "required_fix" in prompt
    draft, findings = revision_prompt_parts(prompt)
    decisions, fix_keys = [], []
    for finding in findings:
        key = finding["stable_key"]
        if finding.get("owner_evidence_required"):
            decisions.append(
                FindingDecision(
                    stable_key=key,
                    decision="owner_needed",
                    rationale="Evidence only the owner can supply.",
                )
            )
        elif finding["proposal_quote"] == GUARANTEE:
            fix_keys.append(key)
            decisions.append(
                FindingDecision(
                    stable_key=key,
                    decision="apply",
                    rationale="A qualified approach with buyer acceptance fits the pilot.",
                )
            )
        elif finding["proposal_quote"] == OUTSIDE_QUOTE:
            decisions.append(
                FindingDecision(
                    stable_key=key,
                    decision="decline_outside_offer",
                    rationale="The fix would add a support service Hoyack does not offer here.",
                    offer_basis=OFFER_BASIS,
                )
            )
        else:
            decisions.append(
                FindingDecision(
                    stable_key=key,
                    decision="owner_needed",
                    rationale="Scripted writer: left to the owner.",
                )
            )
    edits = []
    if fix_keys:
        edits = [
            # Remove the unsupported sentence and keep the rest of the writer's summary.
            RevisionEdit(
                section="executive_summary",
                content=str(draft.get("executive_summary") or GUARANTEE).replace(
                    GUARANTEE, FIXED_SUMMARY
                ),
                finding_keys=fix_keys,
            ),
            RevisionEdit(
                section="scope_limitations",
                content=list(draft.get("scope_limitations") or []) + [NEW_LIMITATION],
                finding_keys=fix_keys,
            ),
        ]
    return MasterRevision(decisions=decisions, edits=edits, summary=REVISION_SUMMARY)


@contextmanager
def serve(app):
    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(app, log_level="error", lifespan="on")
        server = uvicorn.Server(config)
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started, "Application failed to start"
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(10)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--frontend-dist", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--scenario", choices=["one-pass", "revision-fails"], default="one-pass"
    )
    parser.add_argument(
        "--database-url",
        help="Optional dedicated empty test database; defaults to temporary SQLite. "
        "Never point this at a live database: the script writes the panel config and records.",
    )
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    from fastapi import FastAPI, Request
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    import httpx
    from playwright.sync_api import sync_playwright
    from sqlalchemy import event
    from sqlmodel import Session, SQLModel, create_engine, select
    from app.main import app
    from app.core.config import get_settings
    from app.models import AgentRun
    from app.models.adversarial import (
        ReviewCorrection,
        ReviewDispatch,
        ReviewPanel,
        ReviewRound,
    )
    from app.schemas.adversarial import PanelConfig
    from app.schemas.proposal_writer import ProposalDraft
    from app.services.adversarial.packet import canonical
    from app.services import proposal_writer_service as writer

    one_pass = args.scenario == "one-pass"
    config = PanelConfig(
        enabled=True,
        token_budget=3000000,
        job_timeout_seconds=10,
        context_window_tokens=100000,
    )
    assert config.master_revision is True
    reviewers = {r.profile: r for r in config.reviewers}
    calls, errors, writer_calls = [], [], []
    # Holds the writer inside its master revision until the in-progress export gate and UI are checked.
    gate = threading.Event()
    gateway = FastAPI()

    @gateway.get("/p/{profile}/v1/models")
    def models(profile: str):
        assert profile in reviewers
        return {"data": [{"id": profile}]}

    @gateway.get("/p/{profile}/v1/toolsets")
    def toolsets(profile: str):
        assert profile in reviewers
        return {"data": []}

    def concern(packet, quote, category, explanation, fix):
        text = next(
            d["text"] for d in packet["documents"] if d["document_id"] == "proposal"
        )
        line = next(i for i, t in enumerate(text.splitlines(), 1) if quote in t)
        return dict(
            severity="medium",
            category=category,
            proposal_quote=quote,
            proposal_location=f"proposal:line {line}",
            source_quote=None,
            source_location=None,
            explanation=explanation,
            client_impact="Creates a promise or expectation the offer does not support.",
            required_fix=fix,
            verification_step="Compare the revised proposal to the Acme RFP and the offer.",
        )

    @gateway.post("/p/{profile}/v1/chat/completions")
    async def review(profile: str, request: Request):
        assert request.headers["authorization"] == "Bearer synthetic-gateway-key"
        body = await request.json()
        assert body["model"] == profile and body["tools"] == []
        assert "x-hermes-session-id" not in request.headers
        packet = json.loads(body["messages"][1]["content"].split("\n", 1)[1])
        key = request.headers["idempotency-key"]
        assert key not in {c["attempt_id"] for c in calls}
        calls.append(dict(profile=profile, round=packet["round"], attempt_id=key))
        result = dict(
            verdict="PASS",
            summary="Package matches supplied synthetic Acme evidence.",
            findings=[],
            verified_checks=[
                "Compared scope, arithmetic and claims to the original Acme RFP."
            ],
            missing_evidence=[],
        )
        if profile == "adversary-cfo-astra":
            # Two medium findings from one reviewer are two minor claims: 100 - 1 - 1 = round score 98, PASS (rubric 2.0).
            result.update(
                verdict="REVISE",
                summary="One unsupported promise; one request outside the offer.",
                findings=[
                    concern(
                        packet,
                        GUARANTEE,
                        "unsupported_claim",
                        "Synthetic concern: the delivery guarantee lacks supporting evidence.",
                        "Use a qualified approach with buyer acceptance.",
                    ),
                    concern(
                        packet,
                        OUTSIDE_QUOTE,
                        "scope_gap",
                        "Synthetic concern: nothing covers round-the-clock support after go-live.",
                        "Add a round-the-clock managed support desk with an uptime guarantee.",
                    ),
                ],
            )
        return {
            "choices": [
                {"finish_reason": "stop", "message": {"content": canonical(result)}}
            ],
            "runtime": {"model": reviewers[profile].expected_model},
            "usage": {"total_tokens": 100},
        }

    def writer_call(prompt, schema, request, **_options):
        from app.schemas.adversarial import CommitmentAudit

        if schema is CommitmentAudit:
            # The commitment auditor uses the same structured call; the scripted one flags
            # nothing (round 6, K4).
            assert "COMMITMENT AUDIT" in prompt
            return scripted_commitment_audit(prompt=prompt)
        writer_calls.append(
            dict(prompt_bytes=len(prompt.encode()), schema=schema.__name__)
        )
        gate.wait(30)
        if not one_pass:
            raise RuntimeError("Synthetic writer outage")
        return scripted_master_revision(prompt, schema, request)

    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        temp = Path(directory)
        database_url = args.database_url or f"sqlite:///{temp / 'acme.db'}"
        engine = create_engine(
            database_url,
            **(
                {"connect_args": {"check_same_thread": False, "timeout": 30}}
                if database_url.startswith("sqlite")
                else {}
            ),
        )
        if database_url.startswith("sqlite"):

            @event.listens_for(engine, "connect")
            def pragmas(conn, _):
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA foreign_keys=ON")

        SQLModel.metadata.create_all(engine)
        manifest = temp / "synthetic-manifest.json"
        manifest.write_text(
            canonical(
                dict(
                    verified_at=time.time(),
                    profiles={
                        r.profile: dict(
                            model=r.expected_model,
                            tools_enabled=False,
                            memory_enabled=False,
                            fallback_enabled=False,
                            context_tokens=100000,
                            config_sha256="synthetic-config",
                            persona_sha256="synthetic-persona",
                        )
                        for r in config.reviewers
                    },
                )
            )
        )
        gateway_url = stack.enter_context(serve(gateway))
        settings = get_settings()
        for name, value in dict(
            hermes_api_base=gateway_url,
            hermes_review_manifest_file=str(manifest),
            adversarial_worker_enabled=True,
            database_url=database_url,
            generated_documents_dir=str(temp / "documents"),
        ).items():
            stack.enter_context(patch.object(settings, name, value))
        stack.enter_context(patch("app.core.db.engine", engine))
        stack.enter_context(
            patch(
                "app.services.adversarial.transport.get_hermes_api_key",
                lambda: "synthetic-gateway-key",
            )
        )
        stack.enter_context(
            patch.object(writer, "GENERATION_LOG_PATH", temp / "generation.jsonl")
        )
        stack.enter_context(
            patch.object(
                writer,
                "_resolve_llm_config",
                lambda request: dict(
                    provider="hermes",
                    hermes_profile="synthetic-writer",
                    model_name="synthetic-writer",
                    model_string="openai/hermes-agent",
                    base_url=f"{gateway_url}/p/synthetic-writer/v1",
                    api_key="synthetic-gateway-key",
                    timeout=settings.hermes_timeout_seconds,
                    model_used="hermes/synthetic-writer",
                ),
            )
        )
        stack.enter_context(
            patch.object(
                writer,
                "_run_writer_tasks",
                lambda *a, **kw: ProposalDraft.model_validate(DRAFT),
            )
        )
        stack.enter_context(
            patch("app.services.gov_writer_service._call_json", writer_call)
        )
        app.mount("/assets", StaticFiles(directory=args.frontend_dist / "assets"))

        @app.get("/{path:path}")
        def spa(path: str):
            return FileResponse(args.frontend_dist / "index.html")

        app_url = stack.enter_context(serve(app))

        def counts():
            with Session(engine) as s:
                return dict(
                    panels=len(s.exec(select(ReviewPanel)).all()),
                    rounds=len(s.exec(select(ReviewRound)).all()),
                    dispatches=len(s.exec(select(ReviewDispatch)).all()),
                    corrections=len(s.exec(select(ReviewCorrection)).all()),
                    writer_runs=len(
                        s.exec(
                            select(AgentRun).where(
                                AgentRun.agent_name == "proposal_writer"
                            )
                        ).all()
                    ),
                )

        with httpx.Client(base_url=app_url + "/api/v1", timeout=30) as client:

            def post(path, data=None):
                response = client.post(path, json=data)
                assert response.is_success, response.text
                return response.json()

            def automatic(run_id=None):
                response = client.get(
                    f"/proposals/{pid}/automatic-review",
                    params={"run_id": run_id} if run_id else None,
                )
                response.raise_for_status()
                return response.json()

            def latest_run():
                response = client.get(
                    f"/proposals/{pid}/agents/runs/latest/proposal-writer"
                )
                response.raise_for_status()
                return response.json()

            def export_markdown():
                response = client.post(f"/proposals/{pid}/documents/markdown")
                if not response.is_success:
                    return response, None
                artifact = client.get(
                    f"/proposals/{pid}/documents/{response.json()['id']}"
                )
                artifact.raise_for_status()
                return response, artifact.text

            response = client.put("/adversarial/config", json=config.model_dump())
            response.raise_for_status()
            acme = post(
                "/clients", dict(company_name="Acme (synthetic E2E)", billing_rate=150)
            )
            proposal = post(
                "/proposals",
                dict(
                    client_id=acme["id"],
                    title="Acme automatic review pilot",
                    msa_template="none",
                ),
            )
            pid = proposal["id"]
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    executable_path="/usr/bin/chromium", args=["--no-sandbox"]
                )
                page = browser.new_page(viewport={"width": 1440, "height": 1050})
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                draft = post(
                    f"/proposals/{pid}/agents/write-from-input",
                    dict(input_text=RFP, force_llm=True),
                )
                assert draft["status"] == "completed", draft
                base = json.loads(draft["output_json"])
                assert GUARANTEE in base["executive_summary"], base
                page.goto(f"{app_url}/proposals/{pid}")
                # No Start Review request and no process_panel() call: the lifespan worker owns
                # dispatch. Wait until the panel is in its master revision (the writer is held).
                seen = []
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    signal = automatic(draft["id"])
                    if not seen or seen[-1] != signal["status"]:
                        seen.append(signal["status"])
                    if signal["status"] == "revising" or signal["terminal"]:
                        break
                    time.sleep(0.1)
                assert signal["status"] == "revising", (seen, signal)
                assert len(calls) == 16 and len(writer_calls) == 1, (calls, writer_calls)
                # Export waits only while the one-time review is in progress.
                gated = client.post(f"/proposals/{pid}/documents/markdown")
                assert gated.status_code == 409, gated.text
                assert gated.json()["detail"] == IN_PROGRESS, gated.text
                page.get_by_text("Automatic review: revising", exact=True).wait_for(
                    timeout=15000
                )
                page.screenshot(path=str(args.output / "acme-automatic-revising.png"))
                gate.set()
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    signal = automatic(draft["id"])
                    if seen[-1] != signal["status"]:
                        seen.append(signal["status"])
                    if signal["terminal"]:
                        break
                    time.sleep(0.1)
                assert signal["terminal"], (seen, signal)
                panel = client.get(
                    f"/proposals/{pid}/adversarial-reviews/{signal['panel_id']}"
                ).json()
                # Exactly one round of 16 reviewers and one writer call. Never a second round.
                assert len(panel["rounds"]) == 1, panel
                assert panel["rounds"][0]["number"] == 1, panel
                assert [r["score"] for r in panel["rounds"]] == [98], panel
                assert len(calls) == 16 and {c["round"] for c in calls} == {1}, calls
                assert len(writer_calls) == 1, writer_calls
                assert panel["status"] == "completed", panel
                assert panel["verdict"] == "PASS", panel
                assert "approval_current" not in panel, panel
                assert panel["options"] == {
                    "shots_per_role_model": 1,
                    "master_revision": True,
                }, panel["options"]
                # R10 contract common to both scenarios.
                assert signal["automatic_enabled"] is True, signal
                assert signal["writer_run_id"] == draft["id"], signal
                assert signal["status"] == "completed", signal
                assert signal["terminal"] is True, signal
                assert signal["panel_id"] == panel["id"], signal
                assert signal["verdict"] == "PASS" and signal["score"] == 98, signal
                assert signal["coverage_complete"] is True, signal
                assert signal["valid_reviews"] == 16, signal
                assert signal["expected_reviews"] == 16, signal
                assert signal["report_path"] == (
                    f"/proposals/{pid}/adversarial-reviews/{panel['id']}/report"
                ), signal
                latest = latest_run()
                revised = json.loads(latest["output_json"])
                revision_id = None
                if one_pass:
                    revision_id = signal["revision_run_id"]
                    assert signal["revision_status"] == "applied", signal
                    assert revision_id and revision_id != draft["id"], signal
                    assert signal["selected_run_id"] == revision_id, signal
                    assert signal["finalized_run_id"] == revision_id, signal
                    assert signal["finalized_is_current"] is True, signal
                    assert signal["decisions"] == dict(
                        applied=1, declined_outside_offer=1, owner_needed=0, not_sent=0
                    ), signal
                    assert signal["owner_needed"] == [], signal
                    assert signal["authored_count"] == len(AUTHORED), signal
                    assert signal["commitment_flags"] == 0, signal
                    assert signal["error"] is None, signal
                    # The revision run resolves to the same panel.
                    by_revision = automatic(revision_id)
                    assert by_revision["panel_id"] == panel["id"], by_revision
                    assert by_revision["revision_run_id"] == revision_id, by_revision
                    assert by_revision["finalized_is_current"] is True, by_revision
                    revision = panel["revision"]
                    assert revision["status"] == "applied", revision
                    assert revision["run_id"] == revision_id, revision
                    assert revision["summary"] == REVISION_SUMMARY, revision
                    assert [e["section"] for e in revision["edits_applied"]] == [
                        "executive_summary",
                        "scope_limitations",
                    ], revision
                    assert revision["edits_dropped"] == [], revision
                    assert revision["authored_sentences"] == AUTHORED, revision
                    # Round 8 (B2): the replaced guarantee reaches the auditor as a removal.
                    audit = revision["commitment_audit"]
                    assert audit["removed_sentences"] == 1, audit
                    assert audit["removal_flag_count"] == 0, audit
                    by_quote = {
                        f["proposal_quote"]: f["stable_key"]
                        for f in panel["rounds"][0]["findings"]
                    }
                    decisions = {d["stable_key"]: d for d in revision["decisions"]}
                    applied = decisions[by_quote[GUARANTEE]]
                    declined = decisions[by_quote[OUTSIDE_QUOTE]]
                    assert applied["decision"] == "apply", applied
                    assert declined["decision"] == "decline_outside_offer", declined
                    assert declined["offer_basis"] == OFFER_BASIS, declined
                    # The latest writer run is the master revision, saved at its resting status.
                    assert latest["id"] == revision_id, latest
                    assert latest["status"] == "completed", latest
                    assert latest["error_message"] is None, latest
                    meta = json.loads(latest["input_json"])
                    assert meta["adversarial_panel_id"] == panel["id"], meta
                    assert meta["master_revision_of"] == draft["id"], meta
                    assert meta["review_round"] == 1, meta
                    assert meta["revision"] == signal["decisions"], meta
                    assert GUARANTEE not in revised["executive_summary"], revised
                    assert FIXED_SUMMARY in revised["executive_summary"], revised
                    assert revised["scope_limitations"] == base["scope_limitations"] + [
                        NEW_LIMITATION
                    ], revised
                    expected_runs = 2
                else:
                    assert signal["revision_status"] == "failed", signal
                    assert signal["revision_run_id"] is None, signal
                    assert signal["selected_run_id"] is None, signal
                    assert signal["finalized_run_id"] == draft["id"], signal
                    assert signal["finalized_is_current"] is True, signal
                    assert signal["decisions"] == dict(
                        applied=0, declined_outside_offer=0, owner_needed=0, not_sent=0
                    ), signal
                    assert signal["authored_count"] == 0, signal
                    assert signal["error"], signal
                    assert "Master revision failed" in signal["error"], signal
                    assert panel["revision"]["status"] == "failed", panel["revision"]
                    assert panel["revision"]["run_id"] is None, panel["revision"]
                    assert panel["revision"]["error"], panel["revision"]
                    assert panel["revision"]["authored_sentences"] == [], panel["revision"]
                    correction = panel["rounds"][0]["correction"]
                    assert correction and correction["status"] == "failed", correction
                    # The reviewed base draft stays the latest and final draft.
                    assert latest["id"] == draft["id"], latest
                    assert latest["status"] == "completed", latest
                    assert revised == base
                    expected_runs = 1
                # Pricing and every key outside the narrative sections are byte-identical.
                assert set(revised) == set(base), set(revised) ^ set(base)
                assert revised["pricing_model"] == base["pricing_model"]
                protected = sorted(set(base) - EDITABLE)
                for key in protected:
                    assert canonical(revised[key]) == canonical(base[key]), key
                # Browser: status, round-1 verdict/score as information, the revision outcome.
                page.get_by_text("Automatic review: completed", exact=True).wait_for(
                    timeout=15000
                )
                outcome = page.get_by_test_id("revision-outcome")
                outcome.wait_for(timeout=15000)
                expected_outcome = (
                    "Master revision applied" if one_pass else "Revision failed"
                )
                assert outcome.inner_text().strip() == expected_outcome, (
                    outcome.inner_text()
                )
                page.get_by_text(
                    "Round 1 (informational): PASS · 98/100 · 16/16 valid reviews",
                    exact=True,
                ).wait_for(timeout=15000)
                for text in ["Best reviewed draft", "PASS · current package"]:
                    assert page.get_by_text(text).count() == 0, text
                if one_pass:
                    page.get_by_text(
                        "Decisions: 1 applied · 1 declined as outside what Hoyack offers"
                        " · 0 left to the owner · 0 not sent (prompt limit)",
                        exact=True,
                    ).wait_for(timeout=15000)
                    page.get_by_text("Edited sections", exact=True).wait_for()
                    page.get_by_text("Applied in revision", exact=True).wait_for()
                    page.get_by_text(
                        "Declined: outside what Hoyack offers", exact=True
                    ).wait_for()
                    page.get_by_text(OFFER_BASIS).first.wait_for()
                    # The writer's own sentences, listed for the owner to read before sending.
                    wording = page.get_by_test_id("new-wording")
                    wording.wait_for(timeout=15000)
                    assert wording.inner_text().strip() == NEW_WORDING, wording.inner_text()
                    items = wording.locator("xpath=..").locator("li").all_inner_texts()
                    assert items == [
                        f"{a['section'].replace('_', ' ')}: {a['sentence']}" for a in AUTHORED
                    ], items
                    audit_line = page.get_by_test_id("commitment-audit")
                    assert audit_line.inner_text().strip() == AUDIT_LINE, audit_line.inner_text()
                else:
                    assert page.get_by_test_id("new-wording").count() == 0
                    assert page.get_by_test_id("commitment-audit").count() == 0
                page.get_by_role(
                    "heading", name="Adversarial review", exact=True
                ).scroll_into_view_if_needed()
                page.screenshot(path=str(args.output / "acme-automatic-desktop.png"))
                outcome.scroll_into_view_if_needed()
                page.screenshot(path=str(args.output / "acme-automatic-revision.png"))
                page.set_viewport_size({"width": 390, "height": 844})
                page.screenshot(path=str(args.output / "acme-automatic-mobile.png"))
                page.set_viewport_size({"width": 1440, "height": 1050})
                report = client.get(signal["report_path"])
                report.raise_for_status()
                assert "Master revision" in report.text, report.text[:2000]
                if one_pass:
                    assert OFFER_BASIS in report.text, report.text[:4000]
                    assert f"### {NEW_WORDING}" in report.text, report.text[:4000]
                    for a in AUTHORED:
                        line = f"- {a['section']}: {a['sentence']}"
                        assert line in report.text, line
                else:
                    assert NEW_WORDING not in report.text, report.text[:4000]
                (args.output / "acme-review-report.md").write_text(report.text)
                # Export: allowed once the review is terminal, whatever its verdict.
                export, artifact = export_markdown()
                assert export.status_code == 200, export.text
                if one_pass:
                    assert FIXED_SUMMARY in artifact and NEW_LIMITATION in artifact
                    assert GUARANTEE not in artifact
                else:
                    assert GUARANTEE in artifact
                (args.output / "acme-final-proposal.md").write_text(artifact)
                # No recursion: allow another worker poll; the finalized draft never re-enters review.
                time.sleep(WORKER_POLL_SECONDS + 0.2)
                settled = counts()
                assert settled == dict(
                    panels=1,
                    rounds=1,
                    dispatches=1,
                    corrections=1,
                    writer_runs=expected_runs,
                ), settled
                owner_edit = None
                if one_pass:
                    # An owner edit after finalization starts no new review and still exports.
                    response = client.patch(
                        f"/proposals/{pid}/agents/draft",
                        json=dict(overview_objectives=OWNER_EDIT),
                    )
                    assert response.is_success, response.text
                    edited = response.json()
                    edited_meta = json.loads(edited["input_json"])
                    assert edited_meta.get("edited_from_run_id") == revision_id, (
                        edited_meta
                    )
                    time.sleep(2 * WORKER_POLL_SECONDS + 0.5)
                    after_edit = counts()
                    assert after_edit == dict(settled, writer_runs=3), after_edit
                    with Session(engine) as s:
                        dispatched = [
                            str(d.writer_run_id)
                            for d in s.exec(select(ReviewDispatch)).all()
                        ]
                    assert dispatched == [draft["id"]], dispatched
                    current = automatic()
                    assert current["writer_run_id"] == edited["id"], current
                    assert current["status"] == "not_requested", current
                    assert current["terminal"] is True, current
                    assert current["panel_id"] is None, current
                    finalized = automatic(revision_id)
                    assert finalized["finalized_run_id"] == revision_id, finalized
                    assert finalized["finalized_is_current"] is False, finalized
                    edit_export, edit_artifact = export_markdown()
                    assert edit_export.status_code == 200, edit_export.text
                    assert OWNER_EDIT in edit_artifact and FIXED_SUMMARY in edit_artifact
                    (args.output / "acme-after-owner-edit.md").write_text(edit_artifact)
                    page.reload()
                    page.get_by_text(
                        "This review covers an earlier draft. Edits after finalization do not start another review.",
                        exact=True,
                    ).wait_for(timeout=15000)
                    page.get_by_role(
                        "heading", name="Adversarial review", exact=True
                    ).scroll_into_view_if_needed()
                    page.screenshot(path=str(args.output / "acme-after-owner-edit.png"))
                    owner_edit = dict(
                        edited_run_id=edited["id"],
                        counts=after_edit,
                        latest_status=current["status"],
                        finalized_is_current=finalized["finalized_is_current"],
                        export_status=edit_export.status_code,
                    )
                assert not errors, errors
                browser.close()
                summary = dict(
                    mode="controlled HTTP model responses",
                    scenario=args.scenario,
                    reviewer_calls=len(calls),
                    rounds=len(panel["rounds"]),
                    score=panel["rounds"][0]["score"],
                    verdict=panel["verdict"],
                    statuses_seen=seen,
                    in_progress_export_status=gated.status_code,
                    writer_calls=len(writer_calls),
                    revision_status=signal["revision_status"],
                    decisions=signal["decisions"],
                    authored_count=signal["authored_count"],
                    commitment_flags=signal.get("commitment_flags"),
                    removed_sentences=(
                        (panel.get("revision") or {}).get("commitment_audit") or {}
                    ).get("removed_sentences", 0),
                    base_run_id=draft["id"],
                    finalized_run_id=signal["finalized_run_id"],
                    latest_run_id=latest["id"],
                    latest_status=latest["status"],
                    protected_keys_unchanged=protected,
                    export_status=export.status_code,
                    counts=settled,
                    owner_edit_after_finalization=owner_edit,
                    browser_errors=errors,
                )
                (args.output / "acme-automatic-validation.json").write_text(
                    json.dumps(
                        dict(summary, signal=signal, panel=panel, calls=calls), indent=2
                    )
                    + "\n"
                )
                print(json.dumps(summary))


if __name__ == "__main__":
    main()
