import json
import re
from pathlib import Path
import shutil

import pytest

from tests.pipeline import flow
from tests.smoke.support import skip_or_fail

pytestmark = pytest.mark.smoke
DRAFT_PATH = Path(__file__).parents[1] / "pipeline" / "fixtures" / "standard-draft.json"


def _launch(pw):
    """Chromium from the image (/usr/bin/chromium), else the one on PATH; skip when neither starts."""
    reasons = []
    candidates = [p for p in dict.fromkeys(("/usr/bin/chromium", shutil.which("chromium"))) if p and Path(p).exists()]
    for path in candidates:
        try:
            return pw.chromium.launch(executable_path=path, args=["--no-sandbox"])
        except Exception as exc:  # noqa: BLE001
            reasons.append(f"{path}: {str(exc).splitlines()[0]}")
    skip_or_fail("no launchable chromium: " + ("; ".join(reasons) or "none found"))


def test_workspace_write_review_and_pdf(served) -> None:
    from playwright.sync_api import sync_playwright

    url, p = served
    p.set_draft(json.loads(DRAFT_PATH.read_text(encoding="utf-8")))
    client = p.http.post(f"{flow.API}/clients", json={"company_name": "Acme Smoke (synthetic)", "billing_rate": 150}).json()
    proposal = p.http.post(f"{flow.API}/proposals", json={"client_id": client["id"], "title": "Acme smoke", "project_name": "Acme smoke",
                                                          "pricing_method": "t_and_m", "msa_template": "MSA-2026.md"}).json()
    pid = proposal["id"]
    errors: list[str] = []
    with sync_playwright() as pw:
        browser = _launch(pw)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1050})
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{url}/proposals/{pid}")
            page.get_by_role("button", name="Writer profile").click()  # WS14: the gateway status chip sits in this section
            chip = page.get_by_test_id("llm-status-chip")
            chip.wait_for(timeout=15_000)
            flow.wait_until(lambda: {"t": chip.inner_text()}, lambda d: re.match(r"Gateway (ok|down) · manifest", d["t"]) is not None, budget=15)
            page.get_by_role("button", name="General Input").click()  # the section starts collapsed
            page.get_by_placeholder("Upload documents or paste meeting notes").fill("Synthetic discovery notes typed in the browser.")
            page.get_by_role("button", name="Generate Proposal").click()
            review = flow.wait_until(lambda: p.http.get(f"{flow.API}/proposals/{pid}/automatic-review").json(),
                                     lambda s: bool(s.get("terminal")) and s.get("status") != "not_requested", budget=90)  # not_requested = the click has not written yet
            assert review["status"] == "completed", review
            page.reload()
            # The workspace's export button is "Export PDF" (enabled once a draft exists); the only "Generate PDF" is in
            # the always-enabled MVP Actions panel.
            page.get_by_role("button", name="Export PDF", exact=True).click()
            docs = flow.wait_until(lambda: {"docs": p.http.get(f"{flow.API}/proposals/{pid}/documents").json()},
                                   lambda d: any(x["format"] == "pdf" for x in d["docs"]), budget=60)["docs"]
            pdf = next(x for x in docs if x["format"] == "pdf")
            download = p.http.get(f"{flow.API}/proposals/{pid}/documents/{pdf['id']}")
            assert download.status_code == 200 and download.headers["content-type"].startswith("application/pdf") and len(download.content) > 10_000
        finally:
            browser.close()
    assert errors == [], errors
