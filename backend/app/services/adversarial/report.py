"""Deterministic consolidation, scoring and approval. Never majority voting."""

import json

from app.services.adversarial.packet import digest

SEVERITY = {"critical": 4, "high": 3, "medium": 2, "low": 1}
PENALTY = {"critical": 25, "high": 12, "medium": 6, "low": 1}
WEIGHTS = {
    "factual": 25,
    "financial": 25,
    "delivery": 20,
    "strategic": 20,
    "clarity": 10,
}


def dimension(category):
    c = category.lower()
    if any(x in c for x in ["financ", "price", "arithmetic", "fee", "cost", "payment"]):
        return "financial"
    if any(
        x in c
        for x in [
            "scope",
            "deliver",
            "staff",
            "depend",
            "date",
            "accept",
            "operat",
            "security",
            "architect",
            "technical",
            "integrat",
            "migration",
            "reliab",
            "scalab",
        ]
    ):
        return "delivery"
    if any(x in c for x in ["strateg", "value", "govern", "fit"]):
        return "strategic"
    if any(x in c for x in ["clarity", "style", "preference"]):
        return "clarity"
    return "factual"


def consolidate(reviews, expected_jobs, packet):
    findings = {}

    def add(payload, provenance):
        # Exact claim/category/evidence clusters only; conflicting proposed fixes stay as alternatives.
        key = digest(
            [
                payload["category"].casefold(),
                payload["proposal_location"],
                payload["proposal_quote"].strip().casefold(),
                payload.get("source_location"),
            ]
        )[:24]
        if key not in findings:
            findings[key] = dict(
                payload, stable_key=key, provenance=[], alternatives=[]
            )
        f = findings[key]
        if SEVERITY[payload["severity"]] > SEVERITY[f["severity"]]:
            f["severity"] = payload["severity"]
        f["provenance"].append(provenance)
        if payload not in f["alternatives"]:
            f["alternatives"].append(payload)

    for job_id, result in reviews:
        for f in result.findings:
            add(f.model_dump(), job_id)
        for gap in result.missing_evidence:
            add(
                dict(
                    severity="medium",
                    category="missing_evidence",
                    proposal_quote=gap,
                    proposal_location="evidence",
                    source_quote=None,
                    source_location=None,
                    explanation=gap,
                    client_impact="A material claim cannot be verified.",
                    required_fix="Supply authoritative evidence or qualify/remove the unsupported claim.",
                    verification_step="Re-review the full corrected package against supplied evidence.",
                ),
                job_id,
            )
    for text in (
        packet["source_policy"]["missing_evidence"] + packet["deterministic_issues"]
    ):
        add(
            dict(
                severity="high",
                category="deterministic_guard",
                proposal_quote=text,
                proposal_location="package",
                source_quote=None,
                source_location=None,
                explanation=text,
                client_impact="Required evidence or delivery checks are incomplete.",
                required_fix="Correct the source or protected pricing through its existing owner workflow.",
                verification_step="Recompute guards and run a fresh panel.",
            ),
            "application",
        )
    items = sorted(
        findings.values(), key=lambda f: (-SEVERITY[f["severity"]], f["stable_key"])
    )
    for f in items:
        f["normalized_severity"] = "minor" if f["severity"] == "low" else "material"
        f["location"], f["claim"] = f["proposal_location"], f["proposal_quote"]
        f["evidence"] = {
            "quote": f["source_quote"],
            "location": f["source_location"],
            "impact": f["client_impact"],
            "fix": f["required_fix"],
            "recheck": f["verification_step"],
        }
    scores = dict(WEIGHTS)
    for f in items:
        d = dimension(f["category"])
        scores[d] = max(0, scores[d] - PENALTY[f["severity"]])
    complete = len(reviews) == expected_jobs
    score = sum(scores.values())
    if not complete:
        score = min(score, 40)
    passed = (
        complete
        and all(r.verdict == "PASS" for _, r in reviews)
        and not any(f["severity"] != "low" for f in items)
    )
    return {
        "schema_version": "1.0",
        "rubric_version": "1.1",
        "verdict": "PASS" if passed else "BLOCKED",
        "score": score,
        "dimensions": scores,
        "dimension_maxima": WEIGHTS,
        "coverage_complete": complete,
        "valid_reviews": len(reviews),
        "expected_reviews": expected_jobs,
        "findings": items,
        "material_count": sum(f["severity"] != "low" for f in items),
        "summary": f"{len(reviews)}/{expected_jobs} valid reviews; {sum(f['severity'] != 'low' for f in items)} material concerns, {sum(f['severity'] == 'low' for f in items)} suggestions.",
        "score_explanation": "Starts at 100 across five dimensions. Each unique concern deducts 25/12/6/1 for critical/high/medium/low within its dimension. Incomplete coverage is capped at 40 and cannot be selected. Scores rank reviewed drafts; only a unanimous valid PASS with clear guards approves delivery.",
    }


def best_round(rounds):
    eligible = [r for r in rounds if json.loads(r.report_json).get("coverage_complete")]
    return max(
        eligible,
        key=lambda r: (
            r.verdict == "PASS",
            r.score or 0,
            -json.loads(r.report_json)["material_count"],
            -r.number,
        ),
        default=None,
    )
