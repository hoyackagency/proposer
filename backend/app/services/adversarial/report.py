"""Deterministic consolidation and scoring. Never majority voting.

The verdict and score describe the one review round; they are informational and never gate the
draft or its export. The writer's master revision acts on the consolidated findings."""

from app.services.adversarial import clusters as clustering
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


def citation_checks(citations):
    """Per-job citation checks (packet.verify_citations) and their totals for the report."""
    checks = {
        job: {
            "dropped_findings": check.get("dropped_findings", 0),
            "dropped": check.get("dropped", []),
            "corrected_locations": check.get("corrected_locations", 0),
            "source_unverified": check.get("source_unverified", 0),
            "unverified_sources": check.get("unverified_sources", []),
        }
        for job, check in (citations or {}).items()
        if check
    }
    totals = {
        key: sum(c[key] for c in checks.values())
        for key in ("dropped_findings", "corrected_locations", "source_unverified")
    }
    return checks, totals


def consolidate(reviews, expected_jobs, packet, citations=None):
    """citations: {job id: check} from the per-finding citation check of each valid review."""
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
                    verification_step="Confirm the evidence or the qualified wording before sending the proposal.",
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
                verification_step="Recompute the guards after the owner supplies the evidence or correction.",
            ),
            "application",
        )
    items = sorted(
        findings.values(), key=lambda f: (-SEVERITY[f["severity"]], f["stable_key"])
    )
    for f in items:
        f["source_unverified"] = bool(f.get("source_unverified"))
        f["normalized_severity"] = "minor" if f["severity"] == "low" else "material"
        f["location"], f["claim"] = f["proposal_location"], f["proposal_quote"]
        f["evidence"] = {
            "quote": f["source_quote"],
            "location": f["source_location"],
            "unverified": f["source_unverified"],
            "impact": f["client_impact"],
            "fix": f["required_fix"],
            "recheck": f["verification_step"],
        }
    claims = clustering.cluster(items, packet)
    by_member = {key: c["cluster_key"] for c in claims for key in c["members"]}
    for f in items:
        f["cluster_key"] = by_member[f["stable_key"]]
    scores = dict(WEIGHTS)
    for c in claims:
        d = c["dimension"]
        scores[d] = max(0, scores[d] - (PENALTY[c["severity"]] if c["material"] else 1))
    complete = len(reviews) == expected_jobs
    score = sum(scores.values())
    if not complete:
        score = min(score, 40)
    checks, totals = citation_checks(citations)
    material_claims = sum(c["material"] for c in claims)
    if not complete or any(c["material"] and c["severity"] == "critical" for c in claims):
        verdict = "BLOCKED"
    elif material_claims:
        verdict = "CONCERNS"
    else:
        verdict = "PASS"
    return {
        "schema_version": "2.0",
        "rubric_version": "2.0",
        "verdict": verdict,
        "score": score,
        "dimensions": scores,
        "dimension_maxima": WEIGHTS,
        "coverage_complete": complete,
        "valid_reviews": len(reviews),
        "expected_reviews": expected_jobs,
        "findings": items,
        "clusters": claims,
        "finding_count": len(items),
        "material_findings": sum(f["severity"] != "low" for f in items),
        "cluster_count": len(claims),
        "material_clusters": material_claims,
        "material_count": material_claims,
        # Findings dropped because their proposal quote did not resolve, locations corrected to
        # where a quote was found, and sources cleared as unverified (C1).
        **totals,
        "citation_checks": checks,
        "summary": f"{len(reviews)}/{expected_jobs} valid reviews; {len(items)} findings in {len(claims)} claims: {material_claims} material, {len(claims) - material_claims} minor. Findings dropped as unverified: {totals['dropped_findings']}.",
        "score_explanation": "Rubric 2.0. Starts at 100 across five dimensions. Findings are grouped into claims; each material claim (critical or high, or raised by two or more reviewers) deducts 25/12/6/1 for critical/high/medium/low once within its dimension, and each minor claim deducts 1. Incomplete coverage or a critical claim is BLOCKED and incomplete coverage is capped at 40; any other material claim is CONCERNS; otherwise PASS. Individual reviewer verdicts do not gate the result. The verdict and score describe this one review and are informational; the writer's master revision then applies the findings that fit the offer.",
    }
