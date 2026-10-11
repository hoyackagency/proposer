"""UI smoke test against an isolated test server with a previously generated Acme draft.

Optional test dependency: playwright. Start the backend on the same isolated database
and point GOV_UI_URL at the Vite server. Never run against a production database.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from playwright.sync_api import sync_playwright, expect
from sqlmodel import Session
from app.core.db import engine
from app.models import AgentRun, Client
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import gov_writer_service as gov
from app.services.document_profiles import parse_draft
from test_gov import seed


def main():
    # Refuse accidental reuse against a non-isolated database.
    if str(engine.url) != "sqlite:////tmp/gov-validation.db":
        raise RuntimeError("This test requires DATABASE_URL=sqlite:////tmp/gov-validation.db")
    directory = Path("generated_documents/gov-acme")
    source = max(directory.glob("synthetic-acme-rfp-response-*.draft.json"), key=lambda p: p.stat().st_mtime)
    with Session(engine) as session:
        proposal = seed(session)
        draft = parse_draft(json.loads(source.read_text()))
        draft = gov.refresh_review(draft, proposal)
        client = session.get(Client, proposal.client_id)
        evidence = gov._evidence(proposal, client, [], [], ProposalWriterRequest())
        run = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", model_used="live-Acme-fixture", status="needs_review", output_json=draft.model_dump_json(), input_json=json.dumps({"template_key": "gov", "evidence": evidence}))
        session.add(run); session.commit()
        proposal_id, client_id = str(proposal.id), str(proposal.client_id)
    url = os.environ.get("GOV_UI_URL", "http://172.17.0.1:15175")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path="/usr/bin/chromium", args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"{url}/proposals/{proposal_id}")
        expect(page.get_by_role("heading", name="Gov draft · version 1")).to_be_visible()
        summary = page.locator("#gov-executive_summary textarea").first
        summary.fill("Synthetic browser edit: Acme retains human approval for the pilot.")
        page.get_by_role("button", name="Save Edits", exact=True).click()
        expect(page.get_by_role("button", name="Save Edits", exact=True)).to_be_enabled()
        page.reload()
        expect(page.locator("#gov-executive_summary textarea").first).to_have_value("Synthetic browser edit: Acme retains human approval for the pilot.")
        page.get_by_text("Draft history", exact=True).click()
        history = page.get_by_label("Previous draft")
        expect(history.locator("option")).to_have_count(3)
        history.select_option(index=2)
        expect(page.get_by_text("Previous versions are read-only.", exact=False)).to_be_visible()
        # Changing the selected profile leaves the saved Gov draft editable.
        page.get_by_label("Proposal template").select_option("default")
        page.get_by_role("button", name="Save Template & Bid Details").click()
        expect(page.get_by_text("The saved draft uses Gov.", exact=False)).to_be_visible()
        page.reload()
        expect(page.get_by_label("Proposal template")).to_have_value("default")
        expect(page.get_by_role("heading", name="Gov draft · version 1")).to_be_visible()
        page.get_by_role("heading", name="Gov draft · version 1").scroll_into_view_if_needed()
        page.screenshot(path=str(directory / "acme-workspace.png"))
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=str(directory / "acme-workspace-mobile.png"))
        page.set_viewport_size({"width": 1440, "height": 1000})
        page.goto(f"{url}/proposals")
        panel = page.get_by_role("heading", name="New Proposal", exact=True).locator("..")
        panel.get_by_label("Proposal template").select_option("gov")
        panel.locator("select").nth(1).select_option(client_id)
        panel.get_by_placeholder("Proposal title").fill("Synthetic Acme UI-created Gov")
        panel.get_by_role("button", name="Create Proposal", exact=True).click()
        page.wait_for_url("**/proposals/*")
        expect(page.get_by_label("Proposal template")).to_have_value("gov")
        assert not errors, errors
        browser.close()
    print("Browser checks passed: create Gov, edit/save/reload, switch template without losing saved draft, desktop/mobile screenshots; no page errors.")


if __name__ == "__main__":
    main()
