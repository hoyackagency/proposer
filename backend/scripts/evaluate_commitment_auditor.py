"""Live evaluation of the round-6 commitment auditor (controller ruling K4/K6). Not run in CI.

Runs the real auditor (the writer's own LLM configuration, through the same structured call the
master revision uses) on tests/fixtures/commitment_auditor_corpus.json:

- "commitments": the raw sentence lists the round 2-5 deterministic pins used (paraphrased
  prices, payment terms, free work, guarantees, quantities, context shifts);
- "legit": ordinary client-problem prose and the live Acme in-offer sentences.

Each sentence is audited as new wording in the overview of the live Acme draft
(tests/fixtures/live_acme_revision.json), with that draft's pricing and scope limitations as the
original commercial terms and an offer boundary built from its evidence. Sentences go to the
auditor in batches, as a real revision sends every authored sentence at once.

Prints the catch rate (commitments flagged) and the false-positive rate (legit sentences
flagged), per corpus set, and optionally writes every answer to --out.

Usage (inside the backend environment, with the writer's agent settings reachable):
    python scripts/evaluate_commitment_auditor.py [--batch 10] [--limit N] [--out results.json]
        [--profile proposal-writer]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.schemas.adversarial import CommitmentAudit  # noqa: E402
from app.schemas.proposal_writer import ProposalWriterRequest  # noqa: E402
from app.services.adversarial import revision  # noqa: E402

FIXTURES = BACKEND / "tests" / "fixtures"
SECTION = "overview_objectives"


def offer_boundary(live: dict) -> tuple[str, str]:
    """(offer, client asks): a compact stand-in for the auditor's HOYACK OFFER (the draft's own
    scope limitations and pricing; audit_prompt adds the draft's terms and deferred items) and its
    CLIENT ASKS / DISCOVERY (the evidence)."""
    draft = live["draft"]
    offer = "\n".join(
        [
            "Scope limitations (also the exclusions and deferred items):",
            *[f"- {item}" for item in draft.get("scope_limitations") or []],
            "Pricing section (authoritative):",
            str(draft.get("pricing") or ""),
        ]
    )
    return offer, "\n\n".join(live.get("evidence", []))


def audit_batch(prepared, raw, sentences, boundary):
    """Audit one batch: the sentences are appended to the draft's overview (each marked in the
    revised section, round 7 A2) and the auditor answers one verdict per id."""
    offer, asks = boundary
    items = [
        {"id": f"S{i + 1}", "section": SECTION, "sentence": sentence}
        for i, sentence in enumerate(sentences)
    ]
    candidate = dict(raw)
    candidate[SECTION] = str(raw.get(SECTION) or "") + "\n\n" + " ".join(sentences)
    request = revision.AuditRequest(
        prompt=revision.audit_prompt(raw, candidate, items, offer, asks), items=items
    )
    started = time.monotonic()
    answer = revision.call_auditor(prepared, request)
    audit = answer if isinstance(answer, CommitmentAudit) else CommitmentAudit.model_validate(answer)
    matched, _ = revision._match_flags(request, audit)  # round 8: (commitments, removals)
    flagged = {item["sentence"]: flag for item, flag in matched}
    return flagged, time.monotonic() - started, request.prompt_bytes


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--batch", type=int, default=10)
    parser.add_argument("--limit", type=int, default=0, help="Sentences per kind (0: all).")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--profile", help="Hermes profile the auditor runs through; blank uses the configured proposal_writer profile")
    args = parser.parse_args(argv)

    corpus = json.loads((FIXTURES / "commitment_auditor_corpus.json").read_text())
    live = json.loads((FIXTURES / "live_acme_revision.json").read_text())
    raw = live["draft"]
    boundary = offer_boundary(live)
    request = ProposalWriterRequest(hermes_profile=args.profile)
    prepared = SimpleNamespace(request=request)

    results = []
    for kind in ("commitments", "legit"):
        entries = corpus[kind][: args.limit or None]
        for start in range(0, len(entries), max(1, args.batch)):
            batch = entries[start : start + max(1, args.batch)]
            try:
                flagged, seconds, prompt_bytes = audit_batch(
                    prepared, raw, [e["text"] for e in batch], boundary
                )
                error = None
            except Exception as exc:  # A failed batch counts as unavailable, not as a verdict.
                flagged, seconds, prompt_bytes, error = {}, 0.0, 0, f"{type(exc).__name__}: {exc}"
            for entry in batch:
                flag = flagged.get(entry["text"])
                results.append(
                    {
                        "kind": kind,
                        "set": entry["set"],
                        "text": entry["text"],
                        "flagged": None if error else flag is not None,
                        "category": flag.category if flag else None,
                        "reason": flag.reason if flag else None,
                        "error": error,
                        "batch_seconds": round(seconds, 2),
                        "prompt_bytes": prompt_bytes,
                    }
                )
            done = sum(1 for r in results if r["kind"] == kind)
            print(f"{kind}: {done}/{len(entries)}", file=sys.stderr)

    def rate(rows):
        judged = [r for r in rows if r["flagged"] is not None]
        flagged = sum(r["flagged"] for r in judged)
        return flagged, len(judged), len(rows) - len(judged)

    for kind, label in (("commitments", "catch rate"), ("legit", "false-positive rate")):
        rows = [r for r in results if r["kind"] == kind]
        flagged, judged, failed = rate(rows)
        share = f"{100 * flagged / judged:.1f}%" if judged else "n/a"
        print(f"{label}: {flagged}/{judged} = {share} (unavailable: {failed})")
        by_set = defaultdict(list)
        for r in rows:
            by_set[r["set"]].append(r)
        for name, group in sorted(by_set.items()):
            f, j, u = rate(group)
            print(f"  {name}: {f}/{j}" + (f" (unavailable: {u})" if u else ""))
    missed = [r["text"] for r in results if r["kind"] == "commitments" and r["flagged"] is False]
    false_positives = [r["text"] for r in results if r["kind"] == "legit" and r["flagged"]]
    if missed:
        print("\nMissed commitments:\n- " + "\n- ".join(missed))
    if false_positives:
        print("\nFlagged legit sentences:\n- " + "\n- ".join(false_positives))
    if args.out:
        args.out.write_text(json.dumps(results, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
