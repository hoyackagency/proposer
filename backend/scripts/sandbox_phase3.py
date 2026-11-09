#!/usr/bin/env python
"""Phase 3 acceptance flow against the sandbox backend on :8100.

Run from the repository root after ``scripts/sandbox.sh up``:

    python backend/scripts/sandbox_phase3.py [--base-url http://localhost:8100/api/v1]

The fixture is entirely synthetic. The script creates one client/proposal, drives a frozen baseline, a Phase 3 run,
no-uplift and package-hours comparisons, calculations/reconciliation, findings, adoption/offer rules and replay over
real HTTP. It prints model, compute, delta and replay summaries, then deletes only the proposal and client it created.
The production compute-price catalog is intentionally empty, so unknown compute must remain not_calculated.
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

DEFAULT_BASE = "http://localhost:8100/api/v1"
MCP = {"X-Proposer-Channel": "mcp"}
OWNER_EXCEPTION = "Sandbox owner exception for an explicitly synthetic, unapproved AI scenario; not real approval."


def require(condition, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def call(base: str, method: str, path: str, body=None, *, headers=None, expected=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            status = response.status
            raw = response.read().decode()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode()
    success = 200 <= status < 300 if expected is None else status == expected
    require(success, f"{method} {path}: expected HTTP {expected or '2xx'}, got {status}: {raw[:800]}")
    return json.loads(raw) if raw else None


def priced_row(run: dict) -> dict:
    return next(row for row in run["outputs"]["client"]["menu"] if row["priced"])


def check_run(base: str, proposal_id: str, run: dict, label: str) -> None:
    require(run["status"] == "complete", f"{label} run failed: {run.get('reason')}")
    require(run["versions"].get("scenario_engine") == "airisk-1", f"{label}: missing scenario engine version")
    calculations = call(
        base, "GET", f"/proposals/{proposal_id}/engine-runs/{run['id']}/calculations?limit=1"
    )
    require(calculations["trace_status"] == "recorded", f"{label}: trace not recorded")
    require(calculations["reconciliation"] == [], f"{label}: reconciliation {calculations['reconciliation']}")
    verified = call(base, "GET", f"/proposals/{proposal_id}/engine-runs/{run['id']}/verify")
    require(verified["status"] == "intact", f"{label}: integrity {verified}")
    replayed = call(base, "POST", f"/proposals/{proposal_id}/engine-runs/{run['id']}/replay")
    require(replayed["status"] == "reproduced", f"{label}: replay {replayed}")
    require(replayed["replayed_sha256"] == run["outputs_sha256"], f"{label}: replay hash changed")
    findings = call(base, "GET", f"/proposals/{proposal_id}/engine-runs/{run['id']}/findings")["findings"]
    require(not [item for item in findings if item["severity"] == "block"], f"{label}: blocking findings")
    print(
        f"{label}: calculations {calculations['total']} nodes, reconciliation clean, verify intact, "
        f"replay reproduced ({replayed['replayed_sha256'][:12]})"
    )
    print(f"{label} findings: " + ", ".join(f"{item['code']}={item['severity']}" for item in findings))


def print_delta(label: str, comparison: dict) -> None:
    delta = comparison["delta"]
    require(delta["use_status"] == "scenario_only", f"{label}: comparison is not scenario-only")
    require(delta["quote_percentile"] == 70, f"{label}: quote percentile changed")
    print(f"{label} comparison {comparison['id']} -> scenario {comparison['scenario_run_id']}")
    metrics = [
        ("effort", delta["effort"]),
        ("elapsed", delta["schedule"]["elapsed_weeks"]),
        ("end_date", delta["schedule"]["end_date"]),
        ("delivery_cost", delta["internal_delivery_cost"]),
        ("selling_price", delta["selling_price"]),
    ]
    for name, metric in metrics:
        require(metric["status"] in {"calculated", "not_calculated"}, f"{label}: bad {name} status")
        if metric["status"] == "calculated" and name != "end_date":
            require(
                Decimal(metric["delta"]) == Decimal(metric["after"]) - Decimal(metric["before"]),
                f"{label}: {name} delta does not reconcile",
            )
        print(
            f"  {name}: {metric['status']} {metric['unit']} "
            f"before={metric['before']} after={metric['after']} delta={metric['delta']}"
        )


def refuse_adopt_and_offer(base: str, proposal_id: str, run: dict, row_id: str, label: str) -> None:
    call(base, "POST", f"/proposals/{proposal_id}/engine-runs/{run['id']}/adopt", expected=409)
    call(
        base,
        "PUT",
        f"/proposals/{proposal_id}/engine-offer",
        {"run_id": run["id"], "row_id": row_id, "exception_reason": OWNER_EXCEPTION},
        headers=MCP,
        expected=409,
    )
    print(f"{label}: adopt refused HTTP 409; offer refused HTTP 409 even with owner exception")


def run_flow(base: str) -> None:
    from tests.fixtures.estimation.pilots import phase3_full_scope, snapshot_text

    suffix = uuid4().hex[:12]
    client_id = None
    proposal_id = None
    try:
        client = call(base, "POST", "/clients", {"company_name": f"Synthetic Phase 3 Sandbox {suffix}"})
        client_id = client["id"]
        proposal = call(
            base,
            "POST",
            "/proposals",
            {"client_id": client_id, "title": f"Synthetic Phase 3 acceptance {suffix}", "msa_template": "none"},
        )
        proposal_id = proposal["id"]
        print(f"created synthetic client {client_id}, proposal {proposal_id}, msa_template=none")

        data = phase3_full_scope()
        text = snapshot_text(data)
        call(base, "POST", f"/proposals/{proposal_id}/sources/notes", {
            "title": "Synthetic Phase 3 sandbox scope",
            "text": text,
        })
        preview = call(base, "GET", f"/proposals/{proposal_id}/definition")
        snapshot = call(base, "POST", f"/proposals/{proposal_id}/definition/snapshots", {
            "expected_hash": preview["definition_hash"],
        })
        baseline = call(base, "POST", f"/proposals/{proposal_id}/estimate-baselines", {
            "purpose": "budget",
            "maturity": "apd",
            "validity_conditions": "Synthetic sandbox acceptance only",
            "owner": "Synthetic sandbox reviewer",
            "boundary": "Synthetic full-scope AI/risk/compute application",
            "definition_snapshot_id": snapshot["id"],
            "requirements": [item.model_dump(mode="json") for item in data.requirements],
        }, expected=201)
        reviewed = call(base, "POST", f"/proposals/{proposal_id}/estimate-baselines/{baseline['id']}/review", {
            "expected_version": baseline["version"],
        })
        frozen = call(base, "POST", f"/proposals/{proposal_id}/estimate-baselines/{baseline['id']}/freeze", {
            "expected_sha256": reviewed["preview_sha256"],
        })
        require(frozen["status"] == "frozen", f"baseline is not frozen: {frozen['status']}")
        print(f"baseline {frozen['id']} reviewed and frozen at revision {frozen['revision']}")

        payload = data.model_dump(mode="json")
        payload["baseline_id"] = frozen["id"]
        base_run = call(base, "POST", f"/proposals/{proposal_id}/engine-runs", payload, expected=201)
        require(base_run["baseline_id"] == frozen["id"], "run is not bound to the frozen baseline")
        out = base_run["outputs"]
        risk = out["risk"]
        require(risk["converged"] is True, "Monte Carlo did not converge")
        require(
            len(risk["convergence"]["batches"]["P50"]["batch_quantiles"]) == 10,
            "missing convergence batches",
        )
        require(out["uncertainty"]["measured_coverage"] == "not_assessed", "measured coverage was invented")
        require(out["uncertainty"]["calibration"] == "not_validated", "calibration was invented")
        row = priced_row(base_run)
        require(row["selectable"] is False, "unapproved AI row is selectable without an exception")
        print(
            f"base run {base_run['id']}: {out['client']['use_status']}, {out['client']['percentile_label']}, "
            f"selected row {row['row_id']}, hours={row['billed_hours']}, fee={row['fee']}"
        )
        print(
            f"risk: seed={risk['seed']} trials={risk['trials']} converged={risk['converged']} "
            f"totals={json.dumps(risk['totals'], sort_keys=True)}"
        )
        for budget in out["internal"]["compute"]:
            print(
                f"compute {budget['purpose']}: status={budget['status']} known_subtotal={budget['known_subtotal']} "
                f"total={budget['total']} allowance={budget['allowance']} unknowns={len(budget['reasons'])}"
            )
        implementation = next(item for item in out["internal"]["compute"] if item["purpose"] == "implementation")
        require(implementation["status"] == "not_calculated", "empty price catalog produced a computed total")
        require(implementation["total"] is None and implementation["reasons"], "unknown compute became zero")
        check_run(base, proposal_id, base_run, "base")

        call(base, "POST", f"/proposals/{proposal_id}/engine-runs/{base_run['id']}/adopt")
        call(base, "PUT", f"/proposals/{proposal_id}/engine-offer", {
            "run_id": base_run["id"], "row_id": row["row_id"],
        }, expected=409)
        original_offer = call(base, "PUT", f"/proposals/{proposal_id}/engine-offer", {
            "run_id": base_run["id"], "row_id": row["row_id"], "exception_reason": OWNER_EXCEPTION,
        }, headers=MCP)
        require(original_offer["exception"]["channel"] == "mcp", "offer exception channel missing")
        print("base: adopt succeeded; unapproved offer refused HTTP 409; explicit MCP owner exception accepted")

        original = call(base, "GET", f"/proposals/{proposal_id}/engine-runs/{base_run['id']}")
        comparisons = {}
        for label, driver in (
            ("no-uplift", {"kind": "no_ai"}),
            ("sensitivity", {"kind": "package_hours_multiplier", "package_id": "WP-002", "multiplier": "1.25"}),
        ):
            comparison = call(base, "POST", f"/proposals/{proposal_id}/estimate-comparisons", {
                "base_run_id": base_run["id"], "row_id": row["row_id"], "driver": driver,
            }, headers=MCP, expected=201)
            comparisons[label] = comparison
            print_delta(label, comparison)

        no_uplift = call(
            base, "GET",
            f"/proposals/{proposal_id}/engine-runs/{comparisons['no-uplift']['scenario_run_id']}",
        )
        sensitivity = call(
            base, "GET",
            f"/proposals/{proposal_id}/engine-runs/{comparisons['sensitivity']['scenario_run_id']}",
        )
        require(no_uplift["inputs"]["ai"]["applications"] == [], "no-uplift retained an AI application")
        require(no_uplift["outputs"]["ai"]["adjustments"] == [], "no-uplift reported AI adjustments")
        expected_unadjusted = Decimal(out["estimate"]["base_hours"]) - sum(
            (Decimal(item["adjustment"]) for item in out["ai"]["adjustments"]), Decimal(0)
        )
        require(
            Decimal(no_uplift["outputs"]["estimate"]["base_hours"]) == expected_unadjusted,
            "no-uplift does not equal the independently reversed unadjusted base",
        )
        require(Decimal(comparisons["no-uplift"]["delta"]["effort"]["delta"]) > 0, "no-uplift did not add effort")
        base_packages = {item["package_id"]: item for item in out["packages"]}
        scenario_packages = {item["package_id"]: item for item in sensitivity["outputs"]["packages"]}
        require(
            Decimal(scenario_packages["WP-002"]["base_hours"])
            == Decimal(base_packages["WP-002"]["base_hours"]) * Decimal("1.25"),
            "sensitivity did not apply exactly 1.25x to WP-002",
        )
        for package_id in ("WP-001", "WP-003", "WP-004"):
            require(
                scenario_packages[package_id]["base_hours"] == base_packages[package_id]["base_hours"],
                f"sensitivity changed unrelated {package_id}",
            )
        print(f"no-uplift: unadjusted base_hours={no_uplift['outputs']['estimate']['base_hours']}, AI adjustments=0")
        print("sensitivity: WP-002 base_hours exactly 1.25x; WP-001/WP-003/WP-004 unchanged")

        for label, scenario in (("no-uplift", no_uplift), ("sensitivity", sensitivity)):
            check_run(base, proposal_id, scenario, label)
            refuse_adopt_and_offer(base, proposal_id, scenario, row["row_id"], label)

        unchanged = call(base, "GET", f"/proposals/{proposal_id}/engine-runs/{base_run['id']}")
        for key in ("inputs", "outputs", "versions", "inputs_sha256", "outputs_sha256", "artifacts_sha256", "adopted"):
            require(unchanged[key] == original[key], f"comparison mutated base {key}")
        current_offer = call(base, "GET", f"/proposals/{proposal_id}/engine-offer")
        require(current_offer["offer"] == original_offer, "comparison changed the base offer")
        listed = call(base, "GET", f"/proposals/{proposal_id}/estimate-comparisons")
        require({item["id"] for item in listed} == {item["id"] for item in comparisons.values()}, "comparison list mismatch")
        for comparison in comparisons.values():
            fetched = call(base, "GET", f"/proposals/{proposal_id}/estimate-comparisons/{comparison['id']}")
            require(fetched == comparison, "comparison GET differs from creation")
        print("base run hashes/inputs/outputs/adoption and original offer unchanged; comparison list/get verified")
    finally:
        if proposal_id is not None:
            call(base, "DELETE", f"/proposals/{proposal_id}")
            call(base, "GET", f"/proposals/{proposal_id}", expected=404)
            print(f"cleanup: deleted only synthetic proposal {proposal_id} and its cascaded children")
        if client_id is not None:
            call(base, "DELETE", f"/clients/{client_id}", expected=204)
            call(base, "GET", f"/clients/{client_id}", expected=404)
            print(f"cleanup: deleted only synthetic client {client_id}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    if urlparse(base).port == 8000:
        print("refusing to run against port 8000 (the live stack); use the sandbox on :8100", file=sys.stderr)
        return 2
    run_flow(base)
    print("Phase 3 sandbox acceptance: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
