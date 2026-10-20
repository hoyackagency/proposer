import random
from pathlib import Path

import pytest

from app.services.adversarial import clusters as cl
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
        finding("a", "proposal:line 10", "x1", "support", prov=("j1",)),
        finding("b", "proposal:lines 9-11", "y2", "Support/handover", prov=("j2",)),
        finding("c", "proposal:line 11", "z3", "security_controls", prov=("j3",)),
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
    one = cl.cluster([finding("a", "proposal:line 5", "q", severity="medium")], p)[0]
    assert (one["severity"], one["material"]) == ("medium", False)
    two = cl.cluster(
        [finding("a", "proposal:line 5", "q", severity="medium", prov=("j1",)), finding("b", "proposal:line 5", "q", severity="low", prov=("j2",))], p
    )[0]
    assert (two["severity"], two["reviewers"], two["material"]) == ("medium", 2, True)
    assert cl.cluster([finding("a", "proposal:line 5", "q", severity="high")], p)[0]["material"] is True
    app_only = cl.cluster([finding("a", "proposal:line 5", "q", severity="medium", prov=("application",))], p)[0]
    assert (app_only["reviewers"], app_only["material"]) == (0, False)
    mixed = cl.cluster(
        [finding("a", "proposal:line 5", "q", severity="medium", prov=("application", "j1"))], p
    )[0]
    assert mixed["reviewers"] == 1


def test_cluster_fields_and_key():
    p = plain_packet()
    out = cl.cluster(
        [
            finding("a", "proposal:line 5", "q", "price", "low", ("j1",), fix="F1"),
            finding("b", "proposal:line 5", "q", "Pricing detail", "high", ("j2",), fix="F2"),
            finding("c", "proposal:line 5", "q", "price", "medium", ("j3",), fix="F1"),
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
