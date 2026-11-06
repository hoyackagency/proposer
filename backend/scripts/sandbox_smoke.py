#!/usr/bin/env python
"""Estimation smoke test against the sandbox stack (compose project proposer-est, backend on :8100).

Run from the repository root with the project's Python (it builds the pilot payload from the backend code):
    scripts/sandbox.sh up
    python backend/scripts/sandbox_smoke.py [--mixed] [--base-url http://localhost:8100/api/v1]

Phase 1 flow (default): client + proposal -> notes source (small_integration text) -> definition preview + snapshot
-> baseline create + freeze -> engine run bound to the baseline -> adopt -> calculations -> replay (expects
"reproduced").
Phase 2 flow (--mixed): the same baseline steps over the mixed_feature_implementation pilot -> mixed engine run ->
an independent bottom-up check -> the run's findings -> replay. It ends with "replay: reproduced" and
"check: independent".
HTTP is stdlib urllib only. It refuses the live stack (port 8000).
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

DEFAULT_BASE = "http://localhost:8100/api/v1"


def call(base: str, method: str, path: str, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read() or "null")
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {path} -> HTTP {exc.code}: {exc.read().decode()[:500]}") from None


def bound_run(base: str, data, title: str, boundary: str):
    """Client, proposal, definition snapshot and frozen baseline over the pilot's text, then a run bound to it."""
    from tests.fixtures.estimation.pilots import snapshot_text

    text = snapshot_text(data)
    client = call(base, "POST", "/clients", {"company_name": "Smoke Test Co (sandbox)"})
    proposal = call(base, "POST", "/proposals", {"client_id": client["id"], "title": title, "msa_template": "none"})
    pid = proposal["id"]
    print(f"client {client['id']}  proposal {pid}")

    call(base, "POST", f"/proposals/{pid}/sources/notes", {"title": "Pilot scope (synthetic acceptance fixture)", "text": text})
    preview = call(base, "GET", f"/proposals/{pid}/definition")
    snapshot = call(base, "POST", f"/proposals/{pid}/definition/snapshots", {"expected_hash": preview["definition_hash"]})
    print(f"definition {preview['chars']} chars  snapshot {snapshot['id']}")

    requirements = [r.model_dump(mode="json") for r in data.requirements]
    baseline = call(base, "POST", f"/proposals/{pid}/estimate-baselines", {
        "purpose": "budget", "maturity": "apd", "validity_conditions": "90 days", "owner": "Smoke Test",
        "boundary": boundary, "definition_snapshot_id": snapshot["id"], "requirements": requirements})
    baseline = call(base, "POST", f"/proposals/{pid}/estimate-baselines/{baseline['id']}/freeze",
                    {"expected_sha256": baseline["preview_sha256"]})
    print(f"baseline {baseline['id']} {baseline['status']} rev {baseline['revision']}")

    payload = data.model_dump(mode="json")
    payload["baseline_id"] = baseline["id"]
    run = call(base, "POST", f"/proposals/{pid}/engine-runs", payload)
    print(f"run {run['id']} status {run['status']}  P70 {run['outputs'].get('estimate', {}).get('hours', {}).get('P70')}")
    if run["status"] != "complete":
        print(f"run did not complete: {run['status']} {run.get('reason')}", file=sys.stderr)
    return pid, run


def phase1(base: str) -> int:
    from tests.fixtures.estimation.pilots import small_integration

    pid, run = bound_run(base, small_integration(), "Phase 1 smoke: small integration", "Synthetic small integration")
    if run["status"] != "complete":
        return 1
    rid = run["id"]

    adopted = call(base, "POST", f"/proposals/{pid}/engine-runs/{rid}/adopt")
    print(f"adopted: {adopted.get('adopted')}")

    calc = call(base, "GET", f"/proposals/{pid}/engine-runs/{rid}/calculations?limit=1000")
    print(f"calculations: {calc['trace_status']}, {calc['total']} nodes, reconciliation {calc['reconciliation'] or 'clean'}")
    if calc["trace_status"] != "recorded" or calc["reconciliation"]:
        return 1

    replay = call(base, "POST", f"/proposals/{pid}/engine-runs/{rid}/replay")
    print(f"replay: {replay['status']}")
    return 0 if replay["status"] == "reproduced" else 1


def independent_check(p50: Decimal) -> dict:
    """A separately authored bottom-up estimate within the divergence threshold (5 percent above the run's P50)."""
    total = (p50 * Decimal("1.05")).quantize(Decimal("0.01"))
    basis = {"status": "judgment", "note": "a second estimator's task list"}
    return {"method": "bottom_up", "author": "Smoke second estimator", "authored_independently": True,
            "shared_inputs": ["requirements_baseline"],
            "package": {"package_id": "WP-010", "title": "Independent bottom-up", "package_class": "delivery",
                        "method": "bottom_up", "rationale": "A second estimator listed the whole job task by task.",
                        "alternatives_rejected": [{"method": "analogy", "reason": "no comparable project on record"}],
                        "covers": ["delivery.ci_cd"],
                        "lines": [{"coverage_key": "delivery.ci_cd", "role": "engineer_qa", "quantity": str(total),
                                   "unit": "hour", "hours_per_unit": "1", "basis": basis}]}}


def phase2(base: str) -> int:
    from tests.fixtures.estimation.pilots import mixed_feature_implementation

    pid, run = bound_run(base, mixed_feature_implementation(), "Phase 2 smoke: mixed feature implementation",
                         "Synthetic feature implementation")
    if run["status"] != "complete":
        return 1
    rid = run["id"]
    out = run["outputs"]
    methods = ", ".join(f"{p['package_id']} {p['method']}" for p in out["packages"])
    print(f"estimate method {out['estimate']['method']}  packages: {methods}")
    print(f"benchmark {out['benchmarks']['decision']['selected']}  coverage blocks "
          f"{sum(i['severity'] == 'block' for i in out['coverage']['issues'])}")

    check = call(base, "POST", f"/proposals/{pid}/engine-runs/{rid}/checks",
                 independent_check(Decimal(out["estimate"]["hours"]["P50"])))
    print(f"check {check['id']} {check['status']} divergence {check['divergence']} (threshold {check['threshold']})")
    listed = call(base, "GET", f"/proposals/{pid}/engine-runs/{rid}/checks")
    independence = listed[0]["independence"] if len(listed) == 1 else f"{len(listed)} checks listed"

    findings = call(base, "GET", f"/proposals/{pid}/engine-runs/{rid}/findings")
    print("findings: " + (", ".join(f"{f['code']} ({f['severity']})" for f in findings["findings"]) or "none"))

    replay = call(base, "POST", f"/proposals/{pid}/engine-runs/{rid}/replay")
    print(f"replay: {replay['status']}")
    print(f"check: {independence}")
    return 0 if replay["status"] == "reproduced" and independence == "independent" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--mixed", action="store_true", help="run the Phase 2 mixed-method flow")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    if urlparse(base).port == 8000:
        print("refusing to run against port 8000 (the live stack); use the sandbox on :8100", file=sys.stderr)
        return 2
    return phase2(base) if args.mixed else phase1(base)


if __name__ == "__main__":
    raise SystemExit(main())
