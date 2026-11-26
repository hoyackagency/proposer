"""Budgeted live smoke: one real write through the gateway, one review panel, one PDF export. About 10 minutes.

Required before a deploy that touches the LLM path (writer, review, Hermes client, prompts, profiles). Appends one line
to docs/ops/live-smoke-log.md. Never deletes anything; refuses to run when /health does not answer.

Exit codes: 0 ok; 1 an API call failed or the write did not complete; 2 /health unreachable; 3 the review did not reach a
terminal state before the timeout; 4 the export check or PDF export failed; 5 the review did not complete with every valid
review; 6 no writer.draft ledger row with usage_source gateway for the smoke proposal (the ledger did not capture the
writer's gateway usage; a review or export failure, 3 to 5, takes precedence); 7 a ledger row ran on a profile that is not
its caller's role profile (callers and roles from app.services.llm_roles.CALLER_ROLES, each role's profile from the running
backend's GET /llm/status roles; writer.draft and the other multi-step callers may use any of their roles' profiles, since a
ledger row does not name its task; review.attempt rows go to the reviewer registry and are not checked; 3 to 6 take
precedence). The proposal's ledger rows, and each caller's profiles against its expected ones, are printed to stdout.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys
import time

import os

import httpx

NOTES = """Synthetic discovery notes (smoke). Northwind Field Services runs 40 technicians across three branches. Dispatchers
build daily routes by hand from a shared spreadsheet and phone calls; completed jobs are invoiced two to five days later
because paperwork is photographed and re-keyed. The owner wants same-day invoicing and a route board the branches share.
Systems: QuickBooks Online, a legacy Access job database, Microsoft 365. Budget signal: under $60,000 for a first phase,
decision by the end of the quarter. Constraints: no technician app rollout in phase one; dispatchers keep final say."""
CLIENT = "ACME Smoke (synthetic)"
REPO = Path(__file__).resolve().parents[2]


API = "/api/v1"
# How long the smoke waits for the review panel to finish, and each API call's HTTP timeout (the write included): the
# panel's own budget (PanelConfig.max_duration_seconds, 5400 s since Phase A) plus a margin, so a healthy panel that
# uses all of it is not reported as a timeout (exit 3).
DEFAULT_TIMEOUT_SECONDS = 5700
HEADER = "# Live smoke log\n\n| when | proposal | write | model | reviews | verdict | authored | export |\n|---|---|---|---|---|---|---|---|\n"


def _client(base_url: str, timeout: float) -> httpx.Client:
    """With sign-in on (README "Sign-in") every /api/v1 call needs a caller: PROPOSER_API_KEY, a `prop_` machine key,
    is sent as the bearer when it is set; without it no header is sent, as for a Proposer with sign-in off."""
    key = os.environ.get("PROPOSER_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else None
    return httpx.Client(base_url=base_url, timeout=timeout, headers=headers)


def _ok(response, what: str):
    """Return the JSON body of a 2xx response; otherwise print the status and body to stderr and exit 1."""
    if not 200 <= response.status_code < 300:
        print(f"{what}: HTTP {response.status_code}\n{response.text[:500]}", file=sys.stderr)
        raise SystemExit(1)
    return response.json()


def find_or_create_client(http, name: str) -> dict:
    for client in _ok(http.get("/clients"), "list clients"):
        if client.get("company_name") == name:
            return client
    return _ok(http.post("/clients", json={"company_name": name, "billing_rate": 150}), "create client")


def ledger_summary(rows: list[dict]) -> str:
    """One line per caller: row count, outcomes and gateway tokens, for the smoke output."""
    by_caller: dict[str, list[dict]] = {}
    for row in rows:
        by_caller.setdefault(row.get("caller") or "unattributed", []).append(row)
    lines = []
    for caller in sorted(by_caller):
        group = by_caller[caller]
        outcomes = sorted({str(r.get("outcome")) for r in group})
        tokens = sum(r.get("total_tokens") or 0 for r in group if r.get("usage_source") == "gateway")
        lines.append(f"  ledger {caller}: {len(group)} call(s), outcomes {','.join(outcomes)}, {tokens} gateway tokens")
    return "\n".join(lines) or "  ledger: no rows"


def caller_profiles(rows: list[dict], role_profiles: dict[str, str], caller_roles: dict[str, tuple[str, ...]]) -> tuple[str, bool]:
    """One line per caller: the profiles its rows ran on against its roles' profiles, and whether every checked row
    matched. A caller with no role (review.attempt) is printed, not checked; a row without a profile is not checked."""
    by_caller: dict[str, set[str]] = {}
    for row in rows:
        by_caller.setdefault(row.get("caller") or "unattributed", set()).add(row.get("profile") or "")
    lines, ok = [], True
    for caller in sorted(by_caller):
        used = sorted(by_caller[caller] - {""}) or ["-"]
        if caller not in caller_roles:
            lines.append(f"  profile {caller}: {','.join(used)} (not a role caller; not checked)")
            continue
        expected = {role_profiles.get(role) or f"<no profile for {role}>" for role in caller_roles[caller]}
        wrong = sorted(by_caller[caller] - {""} - expected)
        ok = ok and not wrong
        lines.append(f"  profile {caller}: {','.join(used)} (expected {','.join(sorted(expected))})"
                     + (f" MISMATCH {','.join(wrong)}" if wrong else ""))
    return "\n".join(lines) or "  profile: no rows", ok


def has_writer_gateway_usage(rows: list[dict]) -> bool:
    return any(r.get("caller") == "writer.draft" and r.get("usage_source") == "gateway" for r in rows)


def quarantine_note(status) -> str:
    """One line naming the quarantined reviewer seats in a GET /llm/status body; empty when there are none (or the
    backend is older and does not report them). A quarantined seat fails its review at once, so the panel cannot
    reach every valid review until an operator clears it."""
    try:
        seats = status["profiles"]["reviewers"]["quarantined"]
    except (KeyError, TypeError):
        return ""
    if not seats:
        return ""
    names = ", ".join(f"{seat.get('profile')} (since {seat.get('since') or 'unknown'})" for seat in seats)
    return (f"{len(seats)} reviewer seat(s) quarantined: {names}. Their reviews will fail until each is cleared, once "
            "its gateway call is confirmed finished: docker compose exec backend python "
            "scripts/recover_adversarial_profile.py --profile <name> --reason '...' --confirm-upstream-idle")


def _quarantine_warning(http) -> None:
    """Print quarantine_note for the running backend to stderr. Never raises: the note is advice, not a check."""
    try:
        response = http.get("/llm/status")
        note = quarantine_note(response.json()) if response.status_code == 200 else ""
    except Exception:
        note = ""
    if note:
        print(note, file=sys.stderr)


def summary_row(f: dict) -> str:
    return (f"| {f['when']} | {f['proposal']} | {f['write_s']:.0f} s | {f['model']} | {f['valid_reviews']}/16 | {f['verdict']} | "
            f"{f['authored']} | {f['export_warns']} warn / {f['export_blocks']} block |")


def _append_row(log: Path, row: str) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    needs_header = not log.exists() or log.stat().st_size == 0
    with log.open("a", encoding="utf-8") as fh:
        if needs_header:
            fh.write(HEADER)
        fh.write(row + "\n")


def main(argv=None) -> int:
    sys.path.insert(0, str(REPO / "backend"))
    from app.core.logging import configure

    configure()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--client", default=CLIENT)
    parser.add_argument("--skip-review", action="store_true")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS,
                        help="seconds to wait for the review panel to reach a terminal state (default %(default)s: the "
                             "panel's 5400 s budget plus a margin); also each API call's HTTP timeout")
    parser.add_argument("--log", type=Path, default=None)
    args = parser.parse_args(argv)
    log = args.log
    if log is None:
        if (REPO / "docs").is_dir():
            log = REPO / "docs" / "ops" / "live-smoke-log.md"
        else:
            log = Path.cwd() / "live-smoke-log.md"
            print(f"{REPO / 'docs'} not found; writing the ledger to {log}", file=sys.stderr)
    try:
        with _client(args.base_url, 10) as probe:
            health = probe.get("/health")
    except httpx.HTTPError as exc:
        print(f"refusing: {args.base_url}/health unreachable ({exc.__class__.__name__})", file=sys.stderr)
        return 2
    if health.status_code != 200:
        print(f"refusing: {args.base_url}/health -> {health.status_code}", file=sys.stderr)
        return 2
    rc = 0
    with _client(args.base_url + API, max(args.timeout, 60)) as http:
        writer = _ok(http.get("/llm/hermes/health"), "hermes health")
        if not (writer.get("ok") and writer.get("writer_allowed")):
            print(f"refusing: gateway not ready for writing: {writer}", file=sys.stderr)
            return 1
        preflight = _ok(http.post("/adversarial/preflight"), "adversarial preflight")
        if not preflight.get("ready"):
            print(f"refusing: adversarial preflight not ready: {preflight}", file=sys.stderr)
            return 1
        if not args.skip_review:
            _quarantine_warning(http)
        client = find_or_create_client(http, args.client)
        proposal = _ok(http.post("/proposals", json={"client_id": client["id"], "title": f"Live smoke {datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z",
                                                     "project_name": "Live smoke", "pricing_method": "t_and_m", "msa_template": "none"}), "create proposal")
        pid = proposal["id"]
        started = time.monotonic()
        run = _ok(http.post(f"/proposals/{pid}/agents/write-from-input",
                            json={"input_text": NOTES, "force_llm": True, "pricing_method": "t_and_m", "allow_research_plan": True, "research_mode": "plan"}),
                  "write-from-input")
        write_s = time.monotonic() - started
        figures = dict(when=f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%MZ}", proposal=pid, write_s=write_s, model=run.get("model_used"),
                       valid_reviews="-", verdict="-", authored="-", export_warns="-", export_blocks="-")
        if run.get("status") != "completed":
            print(f"write did not complete: {run}", file=sys.stderr)
            figures.update(verdict="WRITE_FAILED")
            rc = 1
        else:
            ledger = _ok(http.get("/llm/usage/calls", params={"proposal_id": pid, "limit": 1000}), "llm usage calls")
            print(ledger_summary(ledger))
            if not has_writer_gateway_usage(ledger):
                print("no writer.draft ledger row with usage_source gateway for this proposal", file=sys.stderr)
                rc = 6
            from app.services.llm_roles import CALLER_ROLES  # the one caller -> role map (backend is on sys.path)

            status_roles = _ok(http.get("/llm/status"), "llm status").get("roles") or []
            table, profiles_ok = caller_profiles(ledger, {r.get("role"): r.get("profile") for r in status_roles}, CALLER_ROLES)
            print(table)
            if not profiles_ok:
                print("a ledger row ran on a profile other than its caller's role profile", file=sys.stderr)
                rc = rc or 7
            review_ok = True
            if not args.skip_review:
                deadline = time.monotonic() + args.timeout
                while True:
                    status = _ok(http.get(f"/proposals/{pid}/automatic-review", params={"run_id": run["id"]}), "automatic review")
                    if status.get("terminal") or time.monotonic() > deadline:
                        break
                    time.sleep(30)
                figures.update(valid_reviews=status.get("valid_reviews"), verdict=status.get("verdict"), authored=status.get("authored_count"))
                if not status.get("terminal"):
                    figures.update(verdict="TIMEOUT")
                    print("review did not reach a terminal state before the timeout; export skipped", file=sys.stderr)
                    review_ok = False
                    rc = 3
                else:
                    expected = status.get("expected_reviews") or 16
                    if status.get("status") != "completed" or status.get("valid_reviews") != expected:
                        figures.update(verdict=str(status.get("status") or "UNKNOWN").upper())
                        print(f"review did not complete with {expected} valid reviews: {status}; export skipped", file=sys.stderr)
                        _quarantine_warning(http)
                        review_ok = False
                        rc = 5
            if review_ok:
                resp = http.post(f"/proposals/{pid}/documents/check", params={"format": "pdf"})
                if not 200 <= resp.status_code < 300:
                    print(f"export check: HTTP {resp.status_code}\n{resp.text[:500]}", file=sys.stderr)
                    figures.update(export_warns="ERR", export_blocks="ERR")
                    rc = 4
                else:
                    findings = resp.json().get("findings", [])
                    figures.update(export_warns=sum(1 for h in findings if h.get("severity") == "warn"),
                                   export_blocks=sum(1 for h in findings if h.get("severity") == "block"))
                    if figures["export_blocks"] == 0:
                        pdf = http.post(f"/proposals/{pid}/documents/pdf")
                        if not 200 <= pdf.status_code < 300:
                            print(f"export pdf: HTTP {pdf.status_code}\n{pdf.text[:500]}", file=sys.stderr)
                            figures.update(export_warns="ERR", export_blocks="ERR")
                            rc = 4
    row = summary_row(figures)
    _append_row(log, row)
    print(row)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
