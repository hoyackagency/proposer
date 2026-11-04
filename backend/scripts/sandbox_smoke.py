#!/usr/bin/env python
"""Phase 1 smoke test against the sandbox stack (compose project proposer-est, backend on :8100).

Run from the repository root with the project's Python (it builds the pilot payload from the backend code):
    scripts/sandbox.sh up
    python backend/scripts/sandbox_smoke.py [--base-url http://localhost:8100/api/v1]

Flow: client + proposal -> notes source (small_integration text) -> definition preview + snapshot -> baseline create +
freeze -> engine run bound to the baseline -> adopt -> calculations -> replay (expects "reproduced").
HTTP is stdlib urllib only. It refuses the live stack (port 8000).
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    base = parser.parse_args().base_url.rstrip("/")
    if urlparse(base).port == 8000:
        print("refusing to run against port 8000 (the live stack); use the sandbox on :8100", file=sys.stderr)
        return 2

    from tests.fixtures.estimation.pilots import small_integration, snapshot_text

    data = small_integration()
    text = snapshot_text(data)

    client = call(base, "POST", "/clients", {"company_name": "Smoke Test Co (sandbox)"})
    proposal = call(base, "POST", "/proposals", {"client_id": client["id"], "title": "Phase 1 smoke: small integration", "msa_template": "none"})
    pid = proposal["id"]
    print(f"client {client['id']}  proposal {pid}")

    call(base, "POST", f"/proposals/{pid}/sources/notes", {"title": "Pilot scope (synthetic acceptance fixture)", "text": text})
    preview = call(base, "GET", f"/proposals/{pid}/definition")
    snapshot = call(base, "POST", f"/proposals/{pid}/definition/snapshots", {"expected_hash": preview["definition_hash"]})
    print(f"definition {preview['chars']} chars  snapshot {snapshot['id']}")

    requirements = [r.model_dump(mode="json") for r in data.requirements]
    baseline = call(base, "POST", f"/proposals/{pid}/estimate-baselines", {
        "purpose": "budget", "maturity": "apd", "validity_conditions": "90 days", "owner": "Smoke Test",
        "boundary": "Synthetic small integration", "definition_snapshot_id": snapshot["id"], "requirements": requirements})
    baseline = call(base, "POST", f"/proposals/{pid}/estimate-baselines/{baseline['id']}/freeze",
                    {"expected_sha256": baseline["preview_sha256"]})
    print(f"baseline {baseline['id']} {baseline['status']} rev {baseline['revision']}")

    payload = data.model_dump(mode="json")
    payload["baseline_id"] = baseline["id"]
    run = call(base, "POST", f"/proposals/{pid}/engine-runs", payload)
    rid = run["id"]
    print(f"run {rid} status {run['status']}  P70 {run['outputs'].get('estimate', {}).get('hours', {}).get('P70')}")
    if run["status"] != "complete":
        print(f"run did not complete: {run['status']}", file=sys.stderr)
        return 1

    adopted = call(base, "POST", f"/proposals/{pid}/engine-runs/{rid}/adopt")
    print(f"adopted: {adopted.get('adopted')}")

    calc = call(base, "GET", f"/proposals/{pid}/engine-runs/{rid}/calculations?limit=1000")
    print(f"calculations: {calc['trace_status']}, {calc['total']} nodes, reconciliation {calc['reconciliation'] or 'clean'}")
    if calc["trace_status"] != "recorded" or calc["reconciliation"]:
        return 1

    replay = call(base, "POST", f"/proposals/{pid}/engine-runs/{rid}/replay")
    print(f"replay: {replay['status']}")
    return 0 if replay["status"] == "reproduced" else 1


if __name__ == "__main__":
    raise SystemExit(main())
