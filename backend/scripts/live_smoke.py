"""Budgeted live smoke: one real write through the gateway, one review panel, one PDF export. About 10 minutes.

Required before a deploy that touches the LLM path (writer, review, Hermes client, prompts, profiles). Appends one line
to docs/ops/live-smoke-log.md. Never deletes anything; refuses to run when /health does not answer.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys
import time

import httpx

NOTES = """Synthetic discovery notes (smoke). Northwind Field Services runs 40 technicians across three branches. Dispatchers
build daily routes by hand from a shared spreadsheet and phone calls; completed jobs are invoiced two to five days later
because paperwork is photographed and re-keyed. The owner wants same-day invoicing and a route board the branches share.
Systems: QuickBooks Online, a legacy Access job database, Microsoft 365. Budget signal: under $60,000 for a first phase,
decision by the end of the quarter. Constraints: no technician app rollout in phase one; dispatchers keep final say."""
CLIENT = "ACME Smoke (synthetic)"
REPO = Path(__file__).resolve().parents[2]


def find_or_create_client(http, name: str) -> dict:
    for client in http.get("/clients").json():
        if client.get("company_name") == name:
            return client
    return http.post("/clients", json={"company_name": name, "billing_rate": 150}).json()


def summary_row(f: dict) -> str:
    return (f"| {f['when']} | {f['proposal']} | {f['write_s']:.0f} s | {f['model']} | {f['valid_reviews']}/16 | {f['verdict']} | "
            f"{f['authored']} | {f['export_warns']} warn / {f['export_blocks']} block |")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--client", default=CLIENT)
    parser.add_argument("--skip-review", action="store_true")
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--log", type=Path, default=REPO / "docs" / "ops" / "live-smoke-log.md")
    args = parser.parse_args(argv)
    with httpx.Client(base_url=args.base_url + "/api/v1", timeout=args.timeout) as http:
        health = httpx.get(args.base_url + "/health", timeout=10)
        if health.status_code != 200:
            print(f"refusing: {args.base_url}/health -> {health.status_code}", file=sys.stderr)
            return 2
        writer = http.get("/llm/hermes/health").json()
        assert writer.get("ok") and writer.get("writer_allowed"), writer
        preflight = http.post("/adversarial/preflight").json()
        assert preflight.get("ready"), preflight
        client = find_or_create_client(http, args.client)
        proposal = http.post("/proposals", json={"client_id": client["id"], "title": f"Live smoke {datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z",
                                                 "project_name": "Live smoke", "pricing_method": "t_and_m", "msa_template": "none"}).json()
        pid = proposal["id"]
        started = time.monotonic()
        run = http.post(f"/proposals/{pid}/agents/write-from-input",
                        json={"input_text": NOTES, "force_llm": True, "pricing_method": "t_and_m", "allow_research_plan": True, "research_mode": "plan"}).json()
        write_s = time.monotonic() - started
        assert run.get("status") == "completed", run
        figures = dict(when=f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%MZ}", proposal=pid, write_s=write_s, model=run.get("model_used"),
                       valid_reviews="-", verdict="-", authored="-", export_warns="-", export_blocks="-")
        if not args.skip_review:
            deadline = time.monotonic() + args.timeout
            while True:
                status = http.get(f"/proposals/{pid}/automatic-review", params={"run_id": run["id"]}).json()
                if status.get("terminal") or time.monotonic() > deadline:
                    break
                time.sleep(30)
            figures.update(valid_reviews=status.get("valid_reviews"), verdict=status.get("verdict"), authored=status.get("authored_count"))
        check = http.post(f"/proposals/{pid}/documents/check", params={"format": "pdf"}).json()
        findings = check.get("findings", [])
        figures.update(export_warns=sum(1 for h in findings if h.get("severity") == "warn"),
                       export_blocks=sum(1 for h in findings if h.get("severity") == "block"))
        if figures["export_blocks"] == 0:
            http.post(f"/proposals/{pid}/documents/pdf")
    row = summary_row(figures)
    args.log.parent.mkdir(parents=True, exist_ok=True)
    if not args.log.exists():
        args.log.write_text("# Live smoke log\n\n| when | proposal | write | model | reviews | verdict | authored | export |\n|---|---|---|---|---|---|---|---|\n", encoding="utf-8")
    args.log.write_text(args.log.read_text(encoding="utf-8") + row + "\n", encoding="utf-8")
    print(row)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
