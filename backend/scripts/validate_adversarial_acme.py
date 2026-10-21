"""Isolated browser acceptance with a synthetic Acme RFP and controlled reviewers.

The owner starts one adversarial review in the browser. Sixteen controlled reviewers review the draft
ONCE (cfo-astra raises the unsupported guarantee, round score 88), then the scripted writer makes ONE
master revision through the worker's reviser seam. The page must show the revision as the finalized
draft; nothing is reviewed a second time.

Requires dev dependencies + playwright, Chromium, and a built frontend directory.
No real provider calls, application database, profiles, or client records are changed.
"""

import argparse
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from validate_automatic_review_acme import (  # noqa: E402  (stdlib-only module top level)
    AUTHORED,
    FIXED_SUMMARY,
    GUARANTEE,
    NEW_LIMITATION,
    AUDIT_LINE,
    NEW_WORDING,
    REVISION_SUMMARY,
    scripted_commitment_audit,
    scripted_master_revision,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frontend-dist", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    spec = importlib.util.spec_from_file_location(
        "acme_tests", Path(__file__).resolve().parents[1] / "tests/test_adversarial.py"
    )
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    from playwright.sync_api import sync_playwright
    from sqlmodel import Session, select
    from app.main import app
    from app.core.db import get_session
    from app.models import AgentConfig
    from app.models.adversarial import ReviewDispatch, ReviewPanel
    from app.schemas.adversarial import MasterRevision, PanelConfig
    from app.services import proposal_writer_service as pws
    from app.services.adversarial.worker import process_panel
    import uvicorn

    with tempfile.TemporaryDirectory() as directory:
        env = fixture.env.__wrapped__(Path(directory))
        engine, pid = env
        fixture.FakeTransport.behavior = "correctable"
        fixture.FakeTransport.calls = []
        base = fixture.base_raw(env)
        # This check drives the owner's manual Start button, so switch off automatic dispatch: the
        # fixture draft's queued dispatch then reads "disabled" (terminal) and the button is enabled.
        # validate_automatic_review_acme.py covers the automatic path.
        with Session(engine) as s:
            row = s.exec(
                select(AgentConfig).where(
                    AgentConfig.agent_key == "proposal_adversarial_panel"
                )
            ).one()
            cfg = PanelConfig.model_validate_json(row.settings_json)
            cfg.auto_review_on_draft = False
            row.settings_json = cfg.model_dump_json()
            s.add(row)
            s.commit()
        writer_calls = []

        def reviser(prepared):
            # The worker's reviser seam receives the composed writer prompt; answer it like the
            # writer's structured call would.
            writer_calls.append(prepared)
            return scripted_master_revision(prepared.prompt, MasterRevision, prepared.request)

        def sessions():
            with Session(engine) as session:
                yield session

        app.dependency_overrides[get_session] = sessions
        app.mount("/assets", StaticFiles(directory=args.frontend_dist / "assets"))

        @app.get("/{path:path}")
        def spa(path: str):
            return FileResponse(args.frontend_dist / "index.html")

        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=8766, log_level="error", lifespan="off"
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        errors = []
        # The revision reads the writer's agent settings through the global engine: keep it on the
        # temporary database (and the writer config offline).
        stack = [
            patch("app.core.db.engine", engine),
            patch.object(pws, "_active_agent_settings", lambda _session, _key: {}),
        ]
        for item in stack:
            item.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    executable_path="/usr/bin/chromium", args=["--no-sandbox"]
                )
                page = browser.new_page(viewport={"width": 1440, "height": 1050})
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(f"http://127.0.0.1:8766/proposals/{pid}")
                page.get_by_text(
                    "Every new draft gets one adversarial review (16 reviewers: CEO, CFO, COO and CTO "
                    "lenses across four models). The writer then makes one master revision within what "
                    "Hoyack offers, and that revision becomes the final draft.",
                    exact=True,
                ).wait_for()
                page.get_by_text("Automatic review: disabled", exact=True).wait_for()
                page.get_by_role(
                    "button", name="Start adversarial review", exact=True
                ).click()
                page.get_by_text("queued", exact=True).first.wait_for()
                with Session(engine) as s:
                    panel = s.exec(select(ReviewPanel)).one()
                    panel_id = panel.id
                    request = json.loads(panel.request_json)
                assert request == {"shots_per_role_model": 1, "master_revision": True}, (
                    request
                )

                process_panel(
                    engine, panel_id, fixture.FakeTransport, reviser, scripted_commitment_audit
                )
                outcome = page.get_by_test_id("revision-outcome")
                outcome.wait_for(timeout=20000)
                assert outcome.inner_text().strip() == "Master revision applied", (
                    outcome.inner_text()
                )
                page.get_by_text(
                    "Round 1 (informational): CONCERNS · 88/100 · 16/16 valid reviews",
                    exact=True,
                ).wait_for(timeout=20000)
                page.get_by_text(
                    "Decisions: 1 applied · 0 declined as outside what Hoyack offers"
                    " · 0 left to the owner · 0 not sent (prompt limit)",
                    exact=True,
                ).wait_for()
                page.get_by_text("Edited sections", exact=True).wait_for()
                page.get_by_text("Applied in revision", exact=True).wait_for()
                # The writer's own sentences, listed for the owner to read before sending.
                wording = page.get_by_test_id("new-wording")
                wording.wait_for()
                assert wording.inner_text().strip() == NEW_WORDING, wording.inner_text()
                items = wording.locator("xpath=..").locator("li").all_inner_texts()
                assert items == [
                    f"{a['section'].replace('_', ' ')}: {a['sentence']}" for a in AUTHORED
                ], items
                audit_line = page.get_by_test_id("commitment-audit")
                assert audit_line.inner_text().strip() == AUDIT_LINE, audit_line.inner_text()
                page.get_by_text("This draft already had its one-time review.", exact=True).wait_for()
                assert page.get_by_role(
                    "button", name="Start adversarial review", exact=True
                ).is_disabled()
                for text in ["Best reviewed draft", "PASS · current package"]:
                    assert page.get_by_text(text).count() == 0, text
                page.get_by_role(
                    "heading", name="Adversarial review", exact=True
                ).scroll_into_view_if_needed()
                page.screenshot(path=str(args.output / "acme-review-desktop.png"))
                outcome.scroll_into_view_if_needed()
                page.screenshot(path=str(args.output / "acme-review-revision.png"))
                with page.expect_download() as download:
                    page.get_by_role("link", name="Download full report").click()
                download.value.save_as(args.output / "acme-review-report.md")
                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_role(
                    "heading", name="Adversarial review", exact=True
                ).scroll_into_view_if_needed()
                page.screenshot(path=str(args.output / "acme-review-mobile.png"))
                assert not errors, errors
                browser.close()
            data = fixture.result(env, panel_id)
            runs = fixture.writer_runs(env)
            report = (args.output / "acme-review-report.md").read_text()
            assert "Master revision" in report, report[:2000]
            assert f"### {NEW_WORDING}" in report, report[:4000]
            for a in AUTHORED:
                assert f"- {a['section']}: {a['sentence']}" in report, a
            assert len(data["rounds"]) == 1 and len(fixture.FakeTransport.calls) == 16
            assert len(writer_calls) == 1, writer_calls
            assert data["status"] == "completed" and data["verdict"] == "CONCERNS", data
            assert data["rounds"][0]["score"] == 88, data["rounds"][0]["score"]
            assert data["revision_status"] == "applied", data["revision_status"]
            assert data["revision"]["summary"] == REVISION_SUMMARY, data["revision"]
            assert data["revision"]["authored_sentences"] == AUTHORED, data["revision"]
            # Round 8 (B2): the replaced guarantee reaches the auditor as a removal.
            assert data["revision"]["commitment_audit"]["removed_sentences"] == 1, data["revision"]
            assert len(runs) == 2 and str(runs[-1].id) == data["selected_run_id"], runs
            revised = json.loads(runs[-1].output_json)
            meta = json.loads(runs[-1].input_json)
            assert meta["adversarial_panel_id"] == str(panel_id), meta
            assert meta["master_revision_of"] == str(runs[0].id), meta
            assert GUARANTEE not in revised["executive_summary"], revised
            assert FIXED_SUMMARY in revised["executive_summary"], revised
            assert revised["scope_limitations"] == base["scope_limitations"] + [
                NEW_LIMITATION
            ], revised
            fixture.assert_protected_identical(base, revised)
            with Session(engine) as s:
                dispatches = s.exec(select(ReviewDispatch)).all()
            # Only the fixture draft was ever queued; the manual start linked it, the revision none.
            assert [str(d.writer_run_id) for d in dispatches] == [str(runs[0].id)], dispatches
            assert str(dispatches[0].panel_id) == str(panel_id), dispatches
            # One-time review: the settled panel is never reviewed or revised again.
            process_panel(
                engine, panel_id, fixture.FakeTransport, reviser, scripted_commitment_audit
            )
            assert len(fixture.FakeTransport.calls) == 16 and len(writer_calls) == 1
            assert len(fixture.writer_runs(env)) == 2
            (args.output / "acme-review-validation.json").write_text(
                json.dumps(data, indent=2) + "\n"
            )
            print(
                json.dumps(
                    {
                        "reviewer_calls": len(fixture.FakeTransport.calls),
                        "rounds": len(data["rounds"]),
                        "verdict": data["verdict"],
                        "scores": [r["score"] for r in data["rounds"]],
                        "revision_status": data["revision_status"],
                        "decisions": data["revision"]["counts"],
                        "edited_sections": [
                            e["section"] for e in data["revision"]["edits_applied"]
                        ],
                        "authored_sentences": len(data["revision"]["authored_sentences"]),
                        "removed_sentences": data["revision"]["commitment_audit"][
                            "removed_sentences"
                        ],
                        "writer_runs": len(fixture.writer_runs(env)),
                        "browser_errors": errors,
                        "output": str(args.output),
                    }
                )
            )
        finally:
            for item in reversed(stack):
                item.stop()
            server.should_exit = True
            thread.join(timeout=5)
            app.dependency_overrides.clear()


if __name__ == "__main__":
    main()
