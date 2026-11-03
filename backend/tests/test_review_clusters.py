import random
from pathlib import Path

import pytest

from app.schemas.adversarial import VerifiedFinding, VerifiedReviewResult
from app.services.adversarial import clusters as cl
from app.services.adversarial import report as report_mod
from app.services import document_service


def packet_with(lines):
    return {"documents": [{"document_id": "proposal", "kind": "proposal", "text": "\n".join(lines)}]}


def plain_packet(n=40):
    return packet_with([f"# S{i // 10}" if i % 10 == 0 else f"line {i}" for i in range(n)])


def finding(key, loc, quote, category="support", severity="medium", prov=("j1",), explanation=None, fix=None):
    return dict(
        stable_key=key,
        severity=severity,
        category=category,
        proposal_location=loc,
        proposal_quote=quote,
        explanation=explanation or quote,
        required_fix=fix or f"fix {key}",
        provenance=list(prov),
    )


def test_overlapping_lines_in_one_section_merge_across_categories():
    findings = [
        finding("a", "proposal:line 10", "Support handover plan", "support", prov=("j1",)),
        finding("b", "proposal:lines 9-11", "Support handover plan", "Support/handover", prov=("j2",)),
        finding("c", "proposal:line 11", "Support handover plan", "security_controls", prov=("j3",)),
    ]
    out = cl.cluster(findings, packet_with(["# A"] + ["text"] * 30))
    assert len(out) == 1
    assert out[0]["reviewers"] == 3
    assert out[0]["material"] is True
    assert sorted(out[0]["members"]) == ["a", "b", "c"]


def test_same_lines_in_different_sections_do_not_merge():
    lines = ["intro"] * 8 + ["# A"] + ["t"] + ["body"] + ["# B"] + ["t"] * 5
    findings = [
        finding("a", "proposal:line 11", "Identical quote text here"),
        finding("b", "proposal:line 12", "Identical quote text here"),
    ]
    out = cl.cluster(findings, packet_with(lines))
    assert len(out) == 2
    assert {c["section"] for c in out} == {"A", "B"}


def test_similar_quotes_in_one_section_merge():
    findings = [
        finding("a", "proposal:line 22", "Managed hosting support includes monitoring and patching"),
        finding("b", "proposal:line 30", "Hosting support covers monitoring, patching and backups"),
    ]
    assert len(cl.cluster(findings, plain_packet())) == 1
    far = [finding("c", "proposal:line 22", "alpha bravo charlie"), finding("d", "proposal:line 30", "delta echo foxtrot")]
    assert len(cl.cluster(far, plain_packet())) == 2


def test_evidence_gaps_cluster_by_wording():
    gaps = [
        finding("a", "evidence", "Named engineers, locations, and NDAs for the six-person team before signature", "missing_evidence"),
        finding("b", "evidence", "Named identities, locations, and NDA status for the six-person team at signing.", "missing_evidence"),
        finding("c", "evidence", "AI evaluation test-set method and cost", "missing_evidence"),
    ]
    out = cl.cluster(gaps, plain_packet())
    assert sorted(len(c["members"]) for c in out) == [1, 2]
    assert {c["section"] for c in out} == {cl.EVIDENCE_SECTION}
    assert all(c["owner_evidence_required"] for c in out)


def test_deterministic_guards_merge_only_on_identical_text():
    def guard(key, text):
        return finding(key, "package", text, "deterministic_guard", "high", ("application",), explanation=text)

    out = cl.cluster([guard("a", "Same issue"), guard("b", "Same issue"), guard("c", "Same issue, reworded")], plain_packet())
    assert sorted(len(c["members"]) for c in out) == [1, 2]
    assert {c["section"] for c in out} == {cl.CHECKS_SECTION}


def test_cluster_is_order_independent():
    findings = [
        finding(f"k{i}", f"proposal:line {5 + i * 3}", f"Support monitoring patching item {i % 3}", prov=(f"j{i % 4}",))
        for i in range(12)
    ] + [finding("e1", "evidence", "Named engineers and locations", "missing_evidence")]
    base = cl.cluster(findings, plain_packet())
    for seed in range(5):
        shuffled = findings[:]
        random.Random(seed).shuffle(shuffled)
        assert cl.cluster(shuffled, plain_packet()) == base


def test_severity_is_the_maximum_and_material_rule():
    p = plain_packet()
    one = cl.cluster([finding("a", "proposal:line 5", "support handover plan", severity="medium")], p)[0]
    assert (one["severity"], one["material"]) == ("medium", False)
    two = cl.cluster(
        [finding("a", "proposal:line 5", "support handover plan", severity="medium", prov=("j1",)), finding("b", "proposal:line 5", "support handover plan", severity="low", prov=("j2",))], p
    )[0]
    assert (two["severity"], two["reviewers"], two["material"]) == ("medium", 2, True)
    assert cl.cluster([finding("a", "proposal:line 5", "support handover plan", severity="high")], p)[0]["material"] is True
    app_only = cl.cluster([finding("a", "proposal:line 5", "support handover plan", severity="medium", prov=("application",))], p)[0]
    assert (app_only["reviewers"], app_only["material"]) == (0, False)
    mixed = cl.cluster(
        [finding("a", "proposal:line 5", "support handover plan", severity="medium", prov=("application", "j1"))], p
    )[0]
    assert mixed["reviewers"] == 1


def test_cluster_fields_and_key():
    p = plain_packet()
    out = cl.cluster(
        [
            finding("a", "proposal:line 5", "support handover plan", "price", "low", ("j1",), fix="F1"),
            finding("b", "proposal:line 5", "support handover plan", "Pricing detail", "high", ("j2",), fix="F2"),
            finding("c", "proposal:line 5", "support handover plan", "price", "medium", ("j3",), fix="F1"),
        ],
        p,
    )[0]
    assert out["members"] == ["b", "c", "a"]
    assert out["representative"] == "b"
    assert out["fixes"] == ["F2", "F1"]
    assert out["dimension"] == "financial"
    assert out["categories"] == ["Pricing detail", "price"]
    assert len(out["cluster_key"]) == 24
    assert out["section"] == "S0"


def test_unparseable_location_is_its_own_claim():
    findings = [
        finding("a", "proposal:12", "same words here"),
        finding("b", "client:line 3", "same words here"),
        finding("c", "", "same words here"),
    ]
    out = cl.cluster(findings, plain_packet())
    assert len(out) == 3
    assert {c["section"] for c in out} == {cl.OTHER_SECTION}


def test_section_of_and_sections():
    heads = cl.sections(packet_with(["front", "# **Bold_ Head**  x", "a", "## Sub", "b"]))
    assert heads == ["(front)", "Bold Head x", "Bold Head x", "Sub", "Sub"]
    assert cl.section_of("proposal:line 3", heads) == "Bold Head x"
    assert cl.section_of("proposal:line 99", heads) == cl.OTHER_SECTION
    assert cl.section_of("evidence", heads) == cl.EVIDENCE_SECTION
    assert cl.section_of("package", heads) == cl.CHECKS_SECTION


def test_editable_field_standard_and_gov():
    assert cl.editable_field("Overview & Objectives", "standard") == "overview_objectives"
    assert cl.editable_field("Scope Limitations (Phase 1)", "standard") == "scope_limitations"
    assert cl.editable_field("Pricing", "standard") is None
    assert cl.editable_field("Limitation of Liability", "standard") is None
    assert cl.editable_field("3. Technical Approach", "gov") == "technical_approach"
    assert cl.editable_field("9. Price / Cost Proposal", "gov") is None
    assert cl.editable_field("Overview & Objectives", "gov") is None


def test_gov_packet_gives_editable_clusters():
    p = packet_with(["# Cover", "## Table of Contents", "- x", "## 3. Technical Approach", "body", "more"])
    out = cl.cluster([finding("a", "proposal:line 5", "body")], p)[0]
    assert (out["section"], out["editable"], out["field"]) == ("3. Technical Approach", True, "technical_approach")


def test_prose_headings_still_rendered_by_document_service():
    source = Path(document_service.__file__).read_text()
    for heading in cl.PROSE_HEADINGS:
        assert f'"# {heading}"' in source


def test_derive_prefers_stored_clusters():
    stored = [{"cluster_key": "x"}]
    findings = [finding("a", "proposal:line 5", "q")]
    assert cl.derive({"clusters": stored, "findings": findings}, plain_packet()) is stored
    derived = cl.derive({"findings": findings}, plain_packet())
    assert len(derived) == 1 and derived[0]["members"] == ["a"]


def test_distinct_claims_on_one_line_stay_apart():
    out = cl.cluster(
        [
            finding("a", "proposal:line 5", "named engineers locations signature"),
            finding("b", "proposal:line 5", "release support patching schedule"),
        ],
        plain_packet(),
    )
    assert len(out) == 2


def test_no_chaining_through_a_bridge():
    gaps = [
        finding("a", "evidence", "alpha bravo charlie delta echo foxtrot golf hotel india", "missing_evidence", "high", explanation="alpha bravo charlie delta echo foxtrot golf hotel india"),
        finding("b", "evidence", "alpha bravo charlie delta kilo lima mike novem oscar", "missing_evidence", "medium", explanation="alpha bravo charlie delta kilo lima mike novem oscar"),
        finding("c", "evidence", "kilo lima mike novem oscar papa quebe romeo sierr", "missing_evidence", "medium", explanation="kilo lima mike novem oscar papa quebe romeo sierr"),
    ]
    assert cl.jaccard(cl.stems(gaps[0]["explanation"]), cl.stems(gaps[1]["explanation"])) >= cl.GAP_SIMILARITY
    assert cl.jaccard(cl.stems(gaps[1]["explanation"]), cl.stems(gaps[2]["explanation"])) >= cl.GAP_SIMILARITY
    assert cl.jaccard(cl.stems(gaps[0]["explanation"]), cl.stems(gaps[2]["explanation"])) < cl.GAP_SIMILARITY
    out = cl.cluster(gaps, plain_packet())
    assert sorted(sorted(c["members"]) for c in out) == [["a", "b"], ["c"]]


def test_reversed_range_is_normalised():
    out = cl.cluster(
        [finding("a", "proposal:lines 11-9", "support plan"), finding("b", "proposal:line 10", "support plan")],
        plain_packet(),
    )
    assert len(out) == 1


# --- rubric 2.0 (consolidate) ---


def _review(verdict="REVISE", severity="high", quote="line 3", loc="proposal:line 3"):
    if severity is None:
        return VerifiedReviewResult(verdict="PASS", summary="ok", findings=[], verified_checks=["c"], missing_evidence=[])
    findings = [
        VerifiedFinding(
            severity=severity, category="unsupported_claim", proposal_quote=quote,
            proposal_location=loc, source_quote=None, source_location=None,
            explanation="No support.", client_impact="Risk.", required_fix="Cut it.",
            verification_step="Check.",
        )
    ]
    return VerifiedReviewResult(verdict=verdict, summary="s", findings=findings, verified_checks=["c"], missing_evidence=[])


def _packet():
    packet = plain_packet()
    packet["source_policy"] = {"missing_evidence": []}
    packet["deterministic_issues"] = []
    return packet


def test_rubric_two_scores_clusters_not_findings():
    reviews = [(f"j{i}", _review()) for i in range(16)]
    r = report_mod.consolidate(reviews, 16, _packet())
    assert r["schema_version"] == "2.0" and r["rubric_version"] == "2.0"
    assert r["cluster_count"] == 1 and r["material_clusters"] == 1 and r["material_count"] == 1
    assert r["finding_count"] == 1 and r["material_findings"] == 1
    assert r["score"] == 88 and r["verdict"] == "CONCERNS"
    assert r["findings"][0]["cluster_key"] == r["clusters"][0]["cluster_key"]
    assert "1 findings in 1 claims: 1 material, 0 minor" in r["summary"]


def test_clean_draft_passes_even_if_a_reviewer_said_revise():
    reviews = [("j0", _review("REVISE", "low", "line 3", "proposal:line 3")),
               ("j1", _review("REVISE", "low", "line 15", "proposal:line 15"))]
    r = report_mod.consolidate(reviews, 2, _packet())
    assert r["material_clusters"] == 0 and r["cluster_count"] == 2
    assert r["verdict"] == "PASS" and r["score"] == 98


def test_critical_cluster_blocks():
    r = report_mod.consolidate([("j0", _review("REVISE", "critical"))], 1, _packet())
    assert r["verdict"] == "BLOCKED" and r["score"] == 75


def test_incomplete_coverage_passes_with_capped_score():
    r = report_mod.consolidate([("j0", _review("PASS", None))], 16, _packet())
    assert r["verdict"] == "PASS" and r["score"] == 40 and not r["coverage_complete"]


def test_no_valid_reviews_blocks():
    r = report_mod.consolidate([], 16, _packet())
    assert r["verdict"] == "BLOCKED" and r["valid_reviews"] == 0


def test_single_medium_from_one_reviewer_is_minor_and_passes():
    reviews = [("j0", _review("REVISE", "medium"))] + [(f"j{i}", _review("PASS", None)) for i in range(1, 16)]
    r = report_mod.consolidate(reviews, 16, _packet())
    assert r["verdict"] == "PASS" and r["score"] == 99 and r["material_count"] == 0
    assert r["cluster_count"] == 1 and r["finding_count"] == 1


# Ruling G: the glance page repeats scope limitations verbatim; a quote of it is a claim about
# the editable section it repeats.
EXCLUSION = "Production SLA, 24/7 monitoring and managed support are excluded."
GLANCE_LINES = [
    "# Engagement at a Glance",
    "**Out of scope**",
    "",
    f"- {EXCLUSION}",
    "- Pricing is fixed at the quoted amount for the pilot.",
    "# Overview & Objectives",
    "Acme needs a controlled intake pilot.",
    "# Scope Limitations (Phase 1)",
    f"- *{EXCLUSION}*",
    "- Short item.",
    "# Pricing",
    "Pricing is fixed at the quoted amount for the pilot.",
]


def test_glance_quote_relocates_to_its_editable_section_and_merges():
    packet = packet_with(GLANCE_LINES)
    findings = [
        finding("a", "proposal:line 4", EXCLUSION, prov=("j1",)),
        finding("b", "proposal:line 9", EXCLUSION.upper(), prov=("j2",)),
    ]
    (out,) = cl.cluster(findings, packet)
    assert out["section"] == "Scope Limitations (Phase 1)"
    assert out["editable"] is True and out["field"] == "scope_limitations"
    assert sorted(out["members"]) == ["a", "b"] and out["reviewers"] == 2
    assert out["quoted_in"] == ["Engagement at a Glance"]
    (direct,) = cl.cluster([findings[1]], packet)
    assert direct["quoted_in"] == []


def test_pricing_only_quote_stays_non_editable():
    packet = packet_with(GLANCE_LINES)
    quote = "Pricing is fixed at the quoted amount for the pilot."
    for line, section in ((5, "Engagement at a Glance"), (12, "Pricing")):
        (out,) = cl.cluster([finding("p", f"proposal:line {line}", quote)], packet)
        assert out["section"] == section and out["editable"] is False and out["field"] is None
        assert out["quoted_in"] == []


def test_short_quote_is_not_relocated():
    lines = GLANCE_LINES[:4] + ["- Short item."] + GLANCE_LINES[5:]
    (out,) = cl.cluster([finding("s", "proposal:line 5", "Short item.")], packet_with(lines))
    assert len(cl.normalised("Short item.")) < cl.RELOCATE_MIN_CHARS
    assert out["section"] == "Engagement at a Glance" and out["editable"] is False


def test_normalised_text():
    assert cl.normalised("  - **Managed**\n  _support_  desk ") == "managed support desk"
