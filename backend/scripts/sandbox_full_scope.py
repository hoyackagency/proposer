#!/usr/bin/env python
"""Full-scope engagements against the sandbox stack (compose project proposer-est, backend on :8100).

Run from the repository root with the project's Python (it builds the engagements from the backend test fixtures):
    scripts/sandbox.sh up
    python backend/scripts/sandbox_full_scope.py [--base-url http://localhost:8100/api/v1]

For each synthetic engagement in tests/fixtures/estimation/pilots.py FULL_SCOPE (full_software_implementation,
full_modernization): client + proposal (msa_template none) -> notes source, definition snapshot -> baseline create,
review, freeze -> bound engine run -> adopt -> offer the recommended row -> the role-short row refused without a
reason, then offered over MCP with one (exception_by_agent) -> the recommended row offered again -> an independent and a
dependent divergent check, the divergence reconciled -> findings -> replay -> client view -> GET engine-offer status.

Labor cost rates are set on the company profile for the run and the profile is restored afterwards, whatever happens.
It prints one summary line per engagement and exits 0 only when every engagement passes. HTTP is stdlib urllib only.
It refuses the live stack (port 8000).
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from sandbox_smoke import DEFAULT_BASE, bound_run, call  # noqa: E402  (importing it puts backend/ on sys.path)

MCP = {"X-Proposer-Channel": "mcp"}
RATES = {"project_management": 60, "senior": 90, "engineer_qa": 65, "devops": 75}
INTERNAL_WORDS = ("cost", "margin", "markup", "labor", "economics", "correlated_diagnostic", "internal")


def status_of(base: str, method: str, path: str, body=None) -> tuple[int, str]:
    """(HTTP status, body text) without exiting on an error status: for the refusals the flow expects."""
    request = urllib.request.Request(base + path, data=json.dumps(body).encode(), method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def engagement(base: str, name: str, build) -> bool:
    from tests.fixtures.estimation.pilots import independent_check

    data = build()
    pid, run = bound_run(base, data, f"Full scope: {name} (synthetic)", "The synthetic engagement's application",
                         company=f"Full Scope Co {name} (sandbox)", review=True)
    problems: list[str] = []
    if run["status"] != "complete":
        print(f"{name}: run {run['status']}: {run.get('reason')}")
        return False
    rid, out = run["id"], run["outputs"]
    menu = out["client"]["menu"]
    recommended = out["client"]["recommended"]
    short = [r["row_id"] for r in out["internal"]["rows"] if r.get("role_capacity_short")]
    if recommended is None or len(short) != 1:
        problems.append(f"recommended {recommended}, role-short rows {short}")
    call(base, "POST", f"/proposals/{pid}/engine-runs/{rid}/adopt")

    offer = {"run_id": rid, "row_id": recommended}
    call(base, "PUT", f"/proposals/{pid}/engine-offer", offer)
    if short:
        code, _ = status_of(base, "PUT", f"/proposals/{pid}/engine-offer", {"run_id": rid, "row_id": short[0]})
        if code != 409:
            problems.append(f"the role-short row {short[0]} was offered without a reason (HTTP {code})")
        call(base, "PUT", f"/proposals/{pid}/engine-offer",
             {"run_id": rid, "row_id": short[0], "exception_reason": "Sandbox: a senior contractor covers the gap."},
             headers=MCP)
        excepted = call(base, "GET", f"/proposals/{pid}/engine-offer")
        if "exception_by_agent" not in {f["code"] for f in excepted["findings"]}:
            problems.append("no exception_by_agent finding for the MCP exception")
        call(base, "PUT", f"/proposals/{pid}/engine-offer", offer)  # the recommended row is the final offer

    p50 = Decimal(out["estimate"]["hours"]["P50"])
    checks = f"/proposals/{pid}/engine-runs/{rid}/checks"
    call(base, "POST", checks, independent_check(p50))
    dependent = call(base, "POST", checks, independent_check(
        p50, "1.40", authored_independently=False,
        shared_inputs=["requirements_baseline", "function_list", "primary_estimate"]))
    if dependent["status"] == "divergent":
        call(base, "POST", f"/proposals/{pid}/estimate-checks/{dependent['id']}/reconcile",
             {"explanation": "The dependent check reused the primary function list.", "action": "accept_primary"})
    states = sorted(f"{c['independence']}:{c['state']}" for c in call(base, "GET", checks))
    if states != ["dependent:reconciled", "independent:within_threshold"]:
        problems.append(f"check states {states}")

    findings = call(base, "GET", f"/proposals/{pid}/engine-runs/{rid}/findings")["findings"]
    blocking = [f["code"] for f in findings if f["severity"] == "block"]
    replay = call(base, "POST", f"/proposals/{pid}/engine-runs/{rid}/replay")["status"]
    view = json.dumps(call(base, "GET", f"/proposals/{pid}/engine-runs/{rid}/client-view")).lower()
    leaked = [w for w in INTERNAL_WORDS if w in view]
    status = call(base, "GET", f"/proposals/{pid}/engine-offer")
    if blocking or replay != "reproduced" or leaked or status["stale_reason"] or status["offer"]["row_id"] != recommended:
        problems.append(f"blocking {blocking}, replay {replay}, client view leaks {leaked}, "
                        f"stale {status['stale_reason']}, offered {status['offer']['row_id']}")

    issues = out["coverage"]["issues"]
    count = {code: sum(i["code"] == code for i in issues) for code in ("gap", "excluded")}
    blocks = sum(i["severity"] == "block" for i in issues)
    offered = next(r for r in menu if r["row_id"] == recommended) if recommended else {}
    sfp = next(p["size_sfp"] for p in out["packages"] if p["method"] == "sfp_parametric")
    print(f"{name}: P70 {out['estimate']['hours']['P70']} h, SFP {sfp}, {len(out['packages'])} packages | "
          f"offered {recommended} fee {offered.get('fee')} | ledger {len(out['coverage']['cells'])} cells, "
          f"{count['gap']} gaps, {count['excluded']} excluded, {blocks} blocks | role-short {','.join(short) or 'none'} | "
          f"checks {', '.join(states)} | findings {', '.join(sorted(f['code'] for f in findings)) or 'none'} | "
          f"replay {replay}")
    for problem in problems:
        print(f"  FAIL {name}: {problem}", file=sys.stderr)
    return not problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    if urlparse(base).port == 8000:
        print("refusing to run against port 8000 (the live stack); use the sandbox on :8100", file=sys.stderr)
        return 2
    from tests.fixtures.estimation.pilots import FULL_SCOPE

    original = call(base, "GET", "/company-profile")
    call(base, "PUT", "/company-profile", {**original, "labor_cost_rates": RATES})
    try:
        results = [engagement(base, name, build) for name, build in FULL_SCOPE.items()]
    finally:
        call(base, "PUT", "/company-profile", original)
        restored = call(base, "GET", "/company-profile") == original
        print(f"company profile restored: {'yes' if restored else 'NO'}")
    return 0 if all(results) and restored else 1


if __name__ == "__main__":
    raise SystemExit(main())
