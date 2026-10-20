"""Review benchmark (WS11 spec section 6): how one stored review round clusters, and what one master revision decides.

Usage, from backend/:
    python scripts/review_benchmark.py <round_id>             # offline: re-cluster the round's findings
    python scripts/review_benchmark.py <round_id> --revise    # plus one dry-run master revision

Offline it re-clusters the round's stored findings with the current code and prints
"findings N → claims C (material M)" and a per-section table. It makes no model call and writes nothing.

--revise runs one master revision on the clustered round through the real gateway: one writer call (ledger caller
review.revision) and at most one commitment-auditor call (review.audit), both attributed to the round's panel, then
the same guards the worker runs. Those calls are ledgered like any other; nothing else is saved: the session is
rolled back, so no draft, panel or correction row changes. It prints the decision counts and the share of material
claims the writer settled, (applied + declined_outside_offer) / material claims.

Exit codes: 0 ok; 1 the round is unknown or has no completed report; 2 the dry-run revision failed (writer call,
invalid output, protected change or auditor).
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import sys
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SETTLED = ("apply", "decline_outside_offer")


def recluster(round) -> tuple[dict, list[dict]]:
    """(the round's report, its findings clustered by the current code)."""
    from app.services.adversarial import clusters

    report = json.loads(round.report_json or "{}")
    packet = json.loads(round.packet_json or "{}")
    return report, clusters.cluster(report.get("findings", []), packet if isinstance(packet, dict) else {})


def offline_lines(findings: list[dict], claims: list[dict]) -> list[str]:
    """The counts line, then one table row per section (document order of first appearance)."""
    material = [c for c in claims if c["material"]]
    lines = [f"findings {len(findings)} → claims {len(claims)} (material {len(material)})", "",
             "| section | findings | claims | material |", "|---|---|---|---|"]
    rows: dict[str, list[int]] = {}
    for c in claims:
        row = rows.setdefault(c["section"], [0, 0, 0])
        row[0] += len(c["members"])
        row[1] += 1
        row[2] += 1 if c["material"] else 0
    for section, (n, claim_count, material_count) in sorted(rows.items(), key=lambda kv: (-kv[1][2], -kv[1][1], kv[0])):
        lines.append(f"| {section} | {n} | {claim_count} | {material_count} |")
    return lines


def revise(session, round, report: dict, claims: list[dict], writer, auditor):
    """One dry-run master revision on a clustered copy of the report. Model calls carry the worker's ledger attribution.
    The caller rolls the session back."""
    from app.models.adversarial import ReviewPanel
    from app.services import llm_ledger
    from app.services.adversarial import revision

    panel = session.get(ReviewPanel, round.panel_id)
    ids = {"proposal_id": panel.proposal_id, "panel_id": panel.id}
    clustered = dict(copy.deepcopy(report), clusters=claims)
    prepared = revision.prepare(session, panel, round, clustered)
    with llm_ledger.attribution("review.revision", **ids):
        output = writer(prepared)
    screened = revision.screen(prepared, output)
    request = revision.audit_request(prepared, screened)
    audit = None
    if request is not None:
        with llm_ledger.attribution("review.audit", **ids):
            audit = auditor(prepared, request)
    return revision.conclude(prepared, screened, request, audit)


def revise_lines(result, claims: list[dict]) -> list[str]:
    record = result.record
    material = {c["cluster_key"] for c in claims if c["material"]}
    settled = sum(1 for d in record["decisions"] if d.get("cluster_key") in material and d.get("decision") in SETTLED)
    share = settled / len(material) if material else 0.0
    counts = ", ".join(f"{k} {v}" for k, v in record["counts"].items())
    return [f"decisions: {counts}",
            f"changed {result.changed}; authored sentences {len(record.get('authored_sentences') or [])}; "
            f"commitment flags {(record.get('commitment_audit') or {}).get('flag_count', 0)}",
            f"share = (applied + declined_outside_offer) / material claims = {settled}/{len(material)} = {share:.0%}"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("round_id", type=UUID)
    parser.add_argument("--revise", action="store_true", help="also run one dry-run master revision (one writer and one auditor call)")
    args = parser.parse_args(argv)

    from sqlmodel import Session

    from app.core import db
    from app.models.adversarial import ReviewRound
    from app.services.adversarial import revision

    with Session(db.engine) as session:
        try:
            round = session.get(ReviewRound, args.round_id)
            if round is None or round.status != "completed" or not round.report_json:
                print(f"round {args.round_id} not found or has no completed report", file=sys.stderr)
                return 1
            report, claims = recluster(round)
            print("\n".join(offline_lines(report.get("findings", []), claims)))
            if not args.revise:
                return 0
            try:
                # Looked up at call time, so a patched seam applies.
                result = revise(session, round, report, claims, revision.call_writer, revision.call_auditor)
            except Exception as exc:
                print(f"dry-run revision failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                return 2
            print()
            print("\n".join(revise_lines(result, claims)))
            return 0
        finally:
            session.rollback()  # dry run: nothing this session touched is saved


if __name__ == "__main__":
    raise SystemExit(main())
