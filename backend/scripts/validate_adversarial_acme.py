"""Isolated browser acceptance with a synthetic Acme RFP and controlled reviewers.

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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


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
    from app.models.adversarial import ReviewPanel
    from app.services.adversarial.worker import process_panel
    from app.schemas.adversarial import Redraft, ProseEdit
    from app.services.adversarial.redraft import apply_edits
    import uvicorn

    with tempfile.TemporaryDirectory() as directory:
        env = fixture.env.__wrapped__(Path(directory))
        engine, pid = env
        fixture.FakeTransport.behavior = "correctable"
        fixture.FakeTransport.calls = []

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
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    executable_path="/usr/bin/chromium", args=["--no-sandbox"]
                )
                page = browser.new_page(viewport={"width": 1440, "height": 1050})
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(f"http://127.0.0.1:8766/proposals/{pid}")
                page.get_by_role(
                    "button", name="Start adversarial review", exact=True
                ).click()
                page.get_by_text("queued", exact=True).first.wait_for()
                with Session(engine) as s:
                    panel = s.exec(select(ReviewPanel)).first()
                    panel_id = panel.id

                def redraft(raw, packet, report, request):
                    fix = Redraft(
                        edits=[
                            ProseEdit(
                                section="executive_summary",
                                content="Proposed intake pilot with buyer acceptance.",
                            )
                        ],
                        summary="Remove the unsupported delivery guarantee.",
                    )
                    return apply_edits(raw, fix), fix

                process_panel(engine, panel_id, fixture.FakeTransport, redraft)
                page.get_by_text("PASS · current package", exact=True).wait_for(
                    timeout=20000
                )
                page.get_by_role(
                    "heading", name="Adversarial review", exact=True
                ).scroll_into_view_if_needed()
                page.screenshot(path=str(args.output / "acme-review-desktop.png"))
                page.get_by_text("Best reviewed draft", exact=True).wait_for()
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
            assert (
                len(data["rounds"]) == 2
                and data["verdict"] == "PASS"
                and len(fixture.FakeTransport.calls) == 18
            )
            (args.output / "acme-review-validation.json").write_text(
                json.dumps(data, indent=2) + "\n"
            )
            print(
                json.dumps(
                    {
                        "reviewer_calls": 18,
                        "rounds": 2,
                        "verdict": data["verdict"],
                        "scores": [r["score"] for r in data["rounds"]],
                        "browser_errors": errors,
                        "output": str(args.output),
                    }
                )
            )
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            app.dependency_overrides.clear()


if __name__ == "__main__":
    main()
