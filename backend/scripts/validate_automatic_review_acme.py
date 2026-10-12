"""Synthetic Acme E2E: HTTP input -> writer -> automatic worker -> best fit -> export.

Runs the real application lifespan/worker, persistence, Hermes HTTP transport, scoring,
protected redraft application and browser UI. Only model responses are scripted.
Uses a temporary database and local HTTP reviewer gateway; never calls live providers.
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
DRAFT = dict(
    overview_objectives="Acme needs a controlled intake pilot.",
    issues_you_face="Manual entry delays purchasing.",
    solutions_that_define_success="Human approval precedes every ERP posting.",
    scope_limitations=["Buyer supplies mailbox access."],
    pricing="100 hours at $150/hour, total $15,000.",
    executive_summary="We guarantee flawless delivery.",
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frontend-dist", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scenario", choices=["pass", "best-of-three"], default="pass")
    parser.add_argument(
        "--database-url",
        help="Optional dedicated empty test database; defaults to temporary SQLite",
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
    from app.models.adversarial import ReviewDispatch, ReviewPanel
    from app.schemas.adversarial import PanelConfig, Redraft, ProseEdit
    from app.schemas.proposal_writer import ProposalDraft
    from app.services.adversarial.packet import canonical
    from app.services import proposal_writer_service as writer

    config = PanelConfig(
        enabled=True,
        token_budget=3000000,
        job_timeout_seconds=10,
        context_window_tokens=100000,
    )
    reviewers = {r.profile: r for r in config.reviewers}
    calls, errors, corrections = [], [], []
    gateway = FastAPI()

    @gateway.get("/p/{profile}/v1/models")
    def models(profile: str):
        assert profile in reviewers
        return {"data": [{"id": profile}]}

    @gateway.get("/p/{profile}/v1/toolsets")
    def toolsets(profile: str):
        assert profile in reviewers
        return {"data": []}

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
        negative = args.scenario == "best-of-three" or packet["round"] == 1
        if negative and profile == "adversary-cfo-astra":
            quote = [
                "We guarantee flawless delivery.",
                "Proposed qualified approach.",
                "Proposed tentative approach.",
            ][packet["round"] - 1]
            text = next(
                d["text"] for d in packet["documents"] if d["document_id"] == "proposal"
            )
            line = next(t.split(":", 1)[0] for t in text.splitlines() if quote in t)
            result.update(
                verdict="REVISE",
                findings=[
                    dict(
                        severity="medium" if packet["round"] == 2 else "high",
                        category="unsupported_claim",
                        proposal_quote=quote,
                        proposal_location=f"proposal:line {line}",
                        source_quote=None,
                        source_location=None,
                        explanation="Synthetic concern: the delivery claim lacks supporting evidence.",
                        client_impact="Creates an unsupported promise.",
                        required_fix="Use a qualified approach with buyer acceptance.",
                        verification_step="Compare the revised summary to the Acme RFP.",
                    )
                ],
            )
        return {
            "choices": [
                {"finish_reason": "stop", "message": {"content": canonical(result)}}
            ],
            "runtime": {"model": reviewers[profile].expected_model},
            "usage": {"total_tokens": 100},
        }

    def correction(prompt, schema, request):
        assert schema is Redraft and "required_fix" in prompt
        content = (
            (
                "Proposed qualified approach."
                if not corrections
                else "Proposed tentative approach."
            )
            if args.scenario == "best-of-three"
            else "Proposed intake pilot with buyer acceptance."
        )
        corrections.append(content)
        return Redraft(
            edits=[ProseEdit(section="executive_summary", content=content)],
            summary="Apply consolidated Acme concerns.",
        )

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
                    provider="openai",
                    model_name="synthetic-writer",
                    model_string="synthetic-writer",
                    reasoning_effort=None,
                    thinking=None,
                ),
            )
        )
        stack.enter_context(
            patch.object(
                writer,
                "_run_crewai_writer",
                lambda *a, **kw: ProposalDraft.model_validate(DRAFT),
            )
        )
        stack.enter_context(
            patch("app.services.gov_writer_service._call_json", correction)
        )
        app.mount("/assets", StaticFiles(directory=args.frontend_dist / "assets"))

        @app.get("/{path:path}")
        def spa(path: str):
            return FileResponse(args.frontend_dist / "index.html")

        app_url = stack.enter_context(serve(app))
        with httpx.Client(base_url=app_url + "/api/v1", timeout=30) as client:

            def post(path, data=None):
                response = client.post(path, json=data)
                assert response.is_success, response.text
                return response.json()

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
                assert draft["status"] == "completed"
                page.goto(f"{app_url}/proposals/{pid}")
                # No Start Review request and no process_panel() call: lifespan worker owns dispatch.
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    signal = client.get(
                        f"/proposals/{pid}/automatic-review",
                        params={"run_id": draft["id"]},
                    ).json()
                    if signal["terminal"]:
                        break
                    time.sleep(0.1)
                expected_scores = (
                    [88, 94, 88] if args.scenario == "best-of-three" else [88, 100]
                )
                assert signal["selected_run_id"] and signal["selected_round"] == 2, (
                    signal
                )
                assert (
                    signal["score"] == expected_scores[1]
                    and signal["selected_is_current"]
                ), signal
                panel = client.get(
                    f"/proposals/{pid}/adversarial-reviews/{signal['panel_id']}"
                ).json()
                assert [r["score"] for r in panel["rounds"]] == expected_scores, panel
                assert len(calls) == len(expected_scores) * 16
                selected = client.get(
                    f"/proposals/{pid}/agents/runs/latest/proposal-writer"
                ).json()
                assert selected["id"] == signal["selected_run_id"]
                assert (
                    json.loads(selected["output_json"])["pricing_model"]
                    == json.loads(draft["output_json"])["pricing_model"]
                )
                assert (
                    json.loads(selected["output_json"])["executive_summary"]
                    == corrections[0]
                )
                page.get_by_text("Best reviewed draft", exact=True).wait_for(
                    timeout=15000
                )
                page.get_by_text(
                    f"Automatic review: {'needs review' if args.scenario == 'best-of-three' else 'completed'} · Best score {expected_scores[1]}/100 · Best draft saved",
                    exact=True,
                ).wait_for(timeout=15000)
                page.get_by_role(
                    "heading", name="Adversarial review", exact=True
                ).scroll_into_view_if_needed()
                page.screenshot(path=str(args.output / "acme-automatic-desktop.png"))
                page.set_viewport_size({"width": 390, "height": 844})
                page.screenshot(path=str(args.output / "acme-automatic-mobile.png"))
                report = client.get(signal["report_path"])
                report.raise_for_status()
                (args.output / "acme-review-report.md").write_text(report.text)
                export = client.post(f"/proposals/{pid}/documents/markdown")
                if args.scenario == "pass":
                    export.raise_for_status()
                    document = export.json()
                    artifact = client.get(
                        f"/proposals/{pid}/documents/{document['id']}"
                    )
                    artifact.raise_for_status()
                    assert (
                        corrections[0] in artifact.text
                        and "We guarantee flawless delivery." not in artifact.text
                    )
                    (args.output / "acme-selected-proposal.md").write_text(
                        artifact.text
                    )
                else:
                    assert export.status_code == 409, export.text
                # Allow another worker poll; selected output must not re-enter the queue.
                time.sleep(2.2)
                with Session(engine) as s:
                    assert len(s.exec(select(ReviewPanel)).all()) == 1
                    assert len(s.exec(select(ReviewDispatch)).all()) == 1
                    assert (
                        len(
                            s.exec(
                                select(AgentRun).where(
                                    AgentRun.agent_name == "proposal_writer"
                                )
                            ).all()
                        )
                        == 2
                    )
                assert not errors, errors
                browser.close()
                summary = dict(
                    mode="controlled HTTP model responses",
                    scenario=args.scenario,
                    reviewer_calls=len(calls),
                    scores=expected_scores,
                    signal=signal,
                    saved_run_id=selected["id"],
                    export_status=export.status_code,
                    browser_errors=errors,
                )
                (args.output / "acme-automatic-validation.json").write_text(
                    json.dumps(dict(summary, panel=panel, calls=calls), indent=2) + "\n"
                )
                print(json.dumps(summary))


if __name__ == "__main__":
    main()
