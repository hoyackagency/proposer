"""Reviewer citations are verified per finding (controller ruling C1, live Acme run 2026-10-12).

On a real 76 KB packet, 30 of 31 reviewer attempts were thrown away because ONE imperfect citation
rejected the whole review. Now each finding is checked on its own: a finding whose proposal quote
cannot be found is dropped as unverified, an unverifiable source is cleared and flagged, and the
review stays valid whenever it matches the ReviewResult schema (drops never trigger a retry).

The fixture is trimmed from that run (synthetic client, no secrets): the frozen packet documents
the reviewers saw, one attempt the old validator rejected, and verbatim reviewer findings."""

import copy
import json
from pathlib import Path
import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from app.models import Client, Proposal
from app.models.adversarial import ReviewAttempt, ReviewJob, ReviewPanel, ReviewRound
from app.schemas.adversarial import PanelConfig, ReviewResult, VerifiedReviewResult
from app.services.adversarial.packet import canonical, verify_citations
from app.services.adversarial.report import consolidate
from app.services.adversarial.worker import aggregate, execute_job

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "live_acme_citations.json").read_text()
)
PACKET = {"documents": FIXTURE["documents"], "packet_sha256": "fixture"}
QA = "qa-c009cdd3-1aff-45b4-8e51-530dfadcebcd"
PRICING = "pricing-bfa8acd7-3937-4ac4-91f6-2e1bde3f1a12"
ABSENT = "Hoyack guarantees 99.99% uptime for every ACME warehouse."
REPRESENTATIVE = FIXTURE["representative_failed_attempt"]


def live(name):
    return copy.deepcopy(FIXTURE["findings"][name])


def representative():
    return json.loads(REPRESENTATIVE["raw_response"])


def review(*findings):
    material = any(f["severity"] != "low" for f in findings)
    return ReviewResult.model_validate(
        dict(
            verdict="REVISE" if material else "PASS",
            summary="Live Acme reviewer output.",
            findings=list(findings),
            verified_checks=["Compared the package to the discovery notes."],
            missing_evidence=[],
        )
    )


def verify_one(finding):
    verified, check = verify_citations(review(finding), PACKET)
    assert check["dropped_findings"] == 0, check
    return verified.findings[0], check


def test_the_fixture_is_the_trimmed_live_corpus():
    assert len(json.dumps(FIXTURE).encode()) < 150_000
    assert REPRESENTATIVE["status"] == "failed"
    assert "evidence citations validation" in REPRESENTATIVE["error"]
    assert {d["document_id"] for d in FIXTURE["documents"]} == {"proposal", QA, PRICING}


def test_internal_inconsistency_source_citations_are_accepted():
    # The proposal contradicting itself is a legitimate finding: the source is the proposal.
    finding = representative()["findings"][1]
    assert finding["source_location"] == "proposal:240"
    kept, check = verify_one(finding)
    assert kept.source_location == "proposal:line 240"
    assert kept.source_quote == finding["source_quote"]
    assert kept.source_unverified is False
    assert check["corrected_locations"] == 0 and check["source_unverified"] == 0


@pytest.mark.parametrize(
    "name, line",
    [
        ("bold_markdown", 152),  # "Statement of Work" vs **"Statement of Work"**
        ("curly_quotes_around_bold_markdown", 152),  # “Statement of Work” vs **"…"**
    ],
)
def test_markdown_and_typographic_variants_resolve(name, line):
    finding = live(name)
    assert finding["proposal_quote"] not in FIXTURE["documents"][0]["text"]
    kept, check = verify_one(finding)
    assert kept.proposal_location == f"proposal:line {line}"
    assert kept.proposal_quote == finding["proposal_quote"]  # The reviewer's words are kept.
    assert check["corrected_locations"] == 0


def test_dash_and_whitespace_variants_resolve():
    # "ACME E2E - one-pass adversarial review - 2026-10-12" vs the heading's em dashes.
    finding = representative()["findings"][11]
    assert " - " in finding["proposal_quote"]
    kept, _ = verify_one(finding)
    assert kept.proposal_location == "proposal:line 3"
    spaced = dict(finding, proposal_quote="ACME   E2E\n— one-pass adversarial  review")
    kept, _ = verify_one(spaced)
    assert kept.proposal_location == "proposal:line 3"


def test_json_escapes_in_the_calculator_snapshot_resolve():
    # The calculator snapshot nests JSON in a string (\"hours\"); the reviewer quoted it unescaped.
    finding = live("json_escaped_source")
    kept, check = verify_one(finding)
    assert kept.source_location == f"{PRICING}:line 1" and not kept.source_unverified
    assert kept.proposal_location == "proposal:line 68"


def test_multi_location_strings_parse_and_use_the_first_document_token():
    joined = live("two_locations_joined_by_and")
    assert joined["proposal_location"] == "proposal:3 and proposal:78"
    kept, check = verify_one(joined)
    # Found word for word on line 78, so the location is corrected to where the quote is.
    assert kept.proposal_location == "proposal:line 78"
    assert check["corrected_locations"] == 1

    see_also = live("see_also_location_with_paraphrased_source")
    assert see_also["proposal_location"].startswith("proposal:104 (see also ")
    kept, check = verify_one(see_also)
    assert kept.proposal_location == "proposal:line 104"

    comma = live("comma_separated_source_with_ellipsis")
    assert comma["source_location"] == f"{QA}:10, {QA}:35"
    kept, check = verify_one(comma)
    assert kept.proposal_location == "proposal:line 40"
    # Round 6 (C2): its two elided pieces sit 26 lines (about 2,900 characters) apart, more than
    # 12 lines and 3x the quote, so the source no longer verifies; the finding is kept.
    assert kept.source_unverified and kept.source_location is None
    assert check["corrected_locations"] == 0 and check["source_unverified"] == 1


@pytest.mark.parametrize(
    "location, expected",
    [
        ("proposal:2", "proposal:line 2"),
        ("proposal:line 2", "proposal:line 2"),
        ("proposal: line 2", "proposal:line 2"),
        ("proposal:lines 2-3", "proposal:lines 2-3"),
        ("proposal:2-3", "proposal:lines 2-3"),
        ("proposal:2 and proposal:9", "proposal:line 2"),
        ("proposal:2 (see also proposal:1)", "proposal:line 2"),
        ("proposal:2, proposal:3", "proposal:line 2"),
        ("Exhibit A, proposal:2", "proposal:line 2"),
    ],
)
def test_location_formats(location, expected):
    packet = {
        "documents": [
            {
                "document_id": "proposal",
                "text": "Heading\nWe guarantee flawless delivery.\nOther text",
            }
        ]
    }
    finding = dict(
        live("bold_markdown"),
        proposal_quote="We guarantee flawless delivery.",
        proposal_location=location,
    )
    verified, check = verify_citations(review(finding), packet)
    assert verified.findings[0].proposal_location == expected
    assert check["dropped_findings"] == 0 and check["corrected_locations"] == 0


def test_ellipsis_quotes_resolve_to_their_span():
    findings = representative()["findings"]
    for index, line in [(5, 170), (6, 204)]:
        assert "..." in findings[index]["source_quote"]
        kept, check = verify_one(findings[index])
        assert kept.source_location == f"proposal:line {line}" and not kept.source_unverified
        assert check["corrected_locations"] == 0
    # The unicode ellipsis works the same way.
    unicode = dict(
        findings[6], source_quote=findings[6]["source_quote"].replace("...", "…")
    )
    kept, _ = verify_one(unicode)
    assert kept.source_location == "proposal:line 204"
    # The pieces must appear in order.
    first, second = findings[6]["source_quote"].split("...")
    swapped = dict(findings[6], source_quote=second.strip() + " ... " + first.strip())
    kept, check = verify_one(swapped)
    assert kept.source_unverified and kept.source_quote is None
    assert check["source_unverified"] == 1


def test_paraphrased_source_is_cleared_and_flagged_but_the_finding_is_kept():
    finding = live("see_also_location_with_paraphrased_source")
    verified, check = verify_citations(review(finding), PACKET)
    kept = verified.findings[0]
    assert kept.source_unverified is True
    assert kept.source_quote is None and kept.source_location is None
    assert kept.proposal_quote == finding["proposal_quote"]
    assert check["source_unverified"] == 1 and check["dropped_findings"] == 0
    assert check["unverified_sources"][0]["reason"].startswith("source quote not found")


def test_a_genuinely_absent_quote_drops_only_its_finding():
    raw = representative()
    raw["findings"][1]["proposal_quote"] = ABSENT
    verified, check = verify_citations(ReviewResult.model_validate(raw), PACKET)
    assert len(verified.findings) == 12 and check["dropped_findings"] == 1
    assert all(f.proposal_quote != ABSENT for f in verified.findings)
    assert check["dropped"] == [
        {
            "index": 1,
            "severity": "high",
            "category": raw["findings"][1]["category"],
            "proposal_location": "proposal:70",
            "reason": "proposal quote not found in the proposal",
        }
    ]
    assert verified.verdict == "REVISE"


def test_proposal_quote_cited_to_another_document_is_corrected_to_the_proposal():
    finding = dict(live("bold_markdown"), proposal_location=f"{QA}:3")
    kept, check = verify_one(finding)
    assert kept.proposal_location == "proposal:line 152"
    assert check["corrected_locations"] == 1


def test_a_source_quote_found_in_another_packet_document_is_corrected_to_it():
    finding = representative()["findings"][4]  # Expenses clause, cited as proposal:184.
    moved = dict(finding, source_location=f"{QA}:3")
    kept, check = verify_one(moved)
    assert kept.source_location == "proposal:line 184" and not kept.source_unverified
    assert check["corrected_locations"] == 1


def test_a_document_outside_the_packet_or_a_missing_location_never_verifies():
    unknown = dict(live("bold_markdown"), proposal_location="rfp:12")
    verified, check = verify_citations(review(unknown), PACKET)
    assert verified.findings == []
    assert check["dropped"][0]["reason"] == (
        "proposal location cites a document that is not in the evidence packet"
    )
    no_line = dict(live("bold_markdown"), proposal_location="Section 2 of the MSA")
    verified, check = verify_citations(review(no_line), PACKET)
    assert verified.findings == []
    assert check["dropped"][0]["reason"] == "proposal location is not document-id:line N[-M]"
    # A source in a document outside the packet is cleared, never trusted.
    invented = dict(
        live("bold_markdown"), source_quote="Acme agreed.", source_location="missing:line 1"
    )
    kept, check = verify_one(invented)
    assert kept.source_unverified and kept.source_location is None
    assert check["unverified_sources"][0]["reason"] == (
        "source location cites a document that is not in the evidence packet"
    )


def test_a_quote_without_letters_or_digits_never_verifies():
    # "**" is literally in the proposal (markdown bold), but it cannot evidence a claim.
    for quote in ("**", "|---|", "—"):
        finding = dict(live("bold_markdown"), proposal_quote=quote)
        verified, check = verify_citations(review(finding), PACKET)
        assert verified.findings == [] and check["dropped_findings"] == 1


def test_a_revise_review_whose_material_findings_all_drop_stays_valid():
    finding = dict(live("bold_markdown"), proposal_quote=ABSENT)
    verified, check = verify_citations(review(finding), PACKET)
    assert verified.findings == [] and verified.verdict == "REVISE"
    # Stored and re-read by the aggregator without tripping the reviewer contract's coherence.
    again = VerifiedReviewResult.model_validate_json(verified.model_dump_json())
    assert again.verdict == "REVISE" and again.findings == []
    packet = dict(PACKET, source_policy={"missing_evidence": []}, deterministic_issues=[])
    report = consolidate([("job", again)], 1, packet, {"job": check})
    assert report["dropped_findings"] == 1 and report["verdict"] == "BLOCKED"
    assert "Findings dropped as unverified: 1" in report["summary"]


def test_the_reviewer_contract_does_not_advertise_the_verification_flag():
    schema = canonical(ReviewResult.model_json_schema())
    assert "source_unverified" not in schema
    # Only the verifier sets the flag: a reviewer that sends it fails the output contract.
    with pytest.raises(ValueError):
        review(dict(live("bold_markdown"), source_unverified=False))


class _Replay:
    """Returns one recorded reviewer response; counts calls."""

    calls = 0

    def __init__(self, raw):
        self.raw = raw

    def review(self, reviewer, packet, attempt_id, attestation):
        type(self).calls += 1
        return self.raw, reviewer.expected_model, 100, {"packet_sha256": packet["packet_sha256"]}


def _job(tmp_path):
    engine = create_engine(
        "sqlite:///" + str(tmp_path / "citations.db"),
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    cfg = PanelConfig(enabled=True, token_budget=3_000_000, max_attempts_per_job=2)
    packet = dict(
        PACKET,
        source_policy={"missing_evidence": []},
        deterministic_issues=[],
    )
    with Session(engine) as s:
        client = Client(company_name="ACME Industrial Supply (synthetic)")
        s.add(client)
        s.flush()
        proposal = Proposal(client_id=client.id, title="ACME E2E", msa_template="none")
        s.add(proposal)
        s.flush()
        panel = ReviewPanel(
            proposal_id=proposal.id,
            base_run_id=proposal.id,
            config_json=cfg.model_dump_json(),
            request_json="{}",
            baseline_hash="fixture",
        )
        s.add(panel)
        s.flush()
        round = ReviewRound(
            panel_id=panel.id,
            number=1,
            revision_id="fixture",
            packet_json=canonical(packet),
            packet_hash="fixture",
            content_hash="fixture",
            draft_json="{}",
            expected_jobs=1,
        )
        s.add(round)
        s.flush()
        job = ReviewJob(
            round_id=round.id,
            role="cto",
            profile=REPRESENTATIVE["profile"],
            expected_model="deepseek-v4.1-flash",
            shot=1,
        )
        s.add(job)
        s.commit()
        return engine, cfg, job.id, round.id


@pytest.mark.parametrize("absent", [False, True])
def test_a_representative_failed_attempt_now_yields_a_valid_review(tmp_path, absent):
    raw = representative()
    if absent:
        raw["findings"][1]["proposal_quote"] = ABSENT
    engine, cfg, job_id, round_id = _job(tmp_path)
    _Replay.calls = 0
    execute_job(engine, job_id, cfg, _Replay(json.dumps(raw)), {})
    assert _Replay.calls == 1  # Valid on the first attempt: drops never trigger a retry.
    with Session(engine) as s:
        job = s.get(ReviewJob, job_id)
        attempts = list(s.exec(select(ReviewAttempt).where(ReviewAttempt.job_id == job_id)))
        assert job.status == "completed" and job.error is None
        assert len(attempts) == 1 and attempts[0].evidence_valid
        citations = json.loads(attempts[0].metadata_json)["citations"]
        stored = VerifiedReviewResult.model_validate_json(attempts[0].result_json)
    assert citations["dropped_findings"] == (1 if absent else 0)
    assert len(stored.findings) == 13 - citations["dropped_findings"]
    # Internal-inconsistency sources survive with their proposal locations (8 in this review;
    # the absent quote replaces one of them).
    internal = [f for f in stored.findings if (f.source_location or "").startswith("proposal:")]
    assert len(internal) == (7 if absent else 8)
    assert not any(f.source_unverified for f in stored.findings)
    report = aggregate(engine, round_id)
    assert report["valid_reviews"] == 1
    assert report["dropped_findings"] == citations["dropped_findings"]
    assert f"Findings dropped as unverified: {citations['dropped_findings']}" in report["summary"]
    assert report["citation_checks"][str(job_id)]["dropped_findings"] == citations["dropped_findings"]


# ---------------------------------------------------------------- round 6 (C2, C3)


def _packet(*documents):
    return {
        "documents": [{"document_id": d, "text": t} for d, t in documents],
        "packet_sha256": "fixture",
    }


@pytest.mark.parametrize(
    "quote", ["ACME ... will ... pay ... nothing", "total ... budget ... $0", "the ... and ... of"]
)
def test_c2_short_elided_pieces_never_verify_on_the_live_fixture(quote):
    base = representative()["findings"][6]
    for location in ("proposal:1", "proposal:1-400", f"{QA}:1-60"):
        kept, check = verify_one(dict(base, source_quote=quote, source_location=location))
        assert kept.source_unverified and kept.source_quote is None, (quote, location)
    verified, check = verify_citations(
        review(dict(base, proposal_quote=quote, proposal_location="proposal:1-400")), PACKET
    )
    assert check["dropped_findings"] == 1, quote


def test_c2_elided_quotes_need_two_long_pieces_within_a_tight_span():
    long_gap = "\n".join(f"Filler line {i} about buyers." for i in range(40))
    packet = _packet(
        (
            "proposal",
            "Hoyack will validate the P21 interface early.\nSome other text here.\n"
            "The pilot keeps a human approver on every order.\n"
            + long_gap
            + "\nThe written report goes to the ACME CFO at the end.",
        )
    )
    finding = dict(live("bold_markdown"), proposal_location="proposal:1-3")
    ok = "Hoyack will validate the P21 ... a human approver on every order"
    verified, check = verify_citations(review(dict(finding, proposal_quote=ok)), packet)
    assert check["dropped_findings"] == 0
    assert verified.findings[0].proposal_location == "proposal:lines 1-3"
    for quote in (
        "Hoyack will validate the P21 ...",  # one piece
        "Hoyack will validate the P21 ... every order",  # a piece under 12 letters and digits
        "Hoyack will validate the P21 ... goes to the ACME CFO at the end",  # 44 lines apart
    ):
        verified, check = verify_citations(
            review(dict(finding, proposal_quote=quote, proposal_location="proposal:1-50")),
            packet,
        )
        assert check["dropped_findings"] == 1, quote
    # Pieces with no letter or digit are ignored.
    spaced = "Hoyack will validate the P21 ... -- ... a human approver on every order"
    verified, check = verify_citations(review(dict(finding, proposal_quote=spaced)), packet)
    assert check["dropped_findings"] == 0


def test_c3_short_quotes_verify_only_inside_their_cited_lines():
    packet = _packet(
        ("proposal", "Intro line.\nThe pilot has six users.\nOther text.\nRepeat line.\n"),
        ("notes", "Discovery: six users and a P21 ERP that buyers re-key orders into.\n"),
    )
    finding = dict(live("bold_markdown"), source_quote=None, source_location=None)
    inside = dict(finding, proposal_quote="six users", proposal_location="proposal:2")
    verified, check = verify_citations(review(inside), packet)
    assert verified.findings[0].proposal_location == "proposal:line 2"
    outside = dict(finding, proposal_quote="six users", proposal_location="proposal:3")
    verified, check = verify_citations(review(outside), packet)
    assert check["dropped_findings"] == 1  # under 20 letters and digits: never relocated
    source = dict(
        inside, source_quote="six users and a P21 ERP that buyers", source_location="proposal:2"
    )
    verified, check = verify_citations(review(source), packet)
    kept = verified.findings[0]
    assert kept.source_location == "notes:line 1" and check["corrected_locations"] == 1
    short_source = dict(inside, source_quote="a P21 ERP", source_location="proposal:2")
    verified, check = verify_citations(review(short_source), packet)
    assert verified.findings[0].source_unverified


def test_c3_line_number_prefixes_underscores_and_comparisons():
    packet = _packet(
        (
            "proposal",
            "Heading\nSet the feature_flag before the pilot starts.\n"
            "Orders with < 5 lines and > 2 approvers route to manual review.\n<b>Bold</b> close.",
        )
    )
    finding = dict(live("bold_markdown"), source_quote=None, source_location=None)

    def verifies(quote, location):
        verified, check = verify_citations(
            review(dict(finding, proposal_quote=quote, proposal_location=location)), packet
        )
        return check["dropped_findings"] == 0

    # Reviewers see numbered lines; a copied "2: " prefix is not part of the quote.
    assert verifies("2: Set the feature_flag before the pilot starts.", "proposal:2")
    assert verifies(
        "2: Set the feature_flag before the pilot starts.\n3: Orders with < 5 lines", "proposal:2-3"
    )
    # An underscore between letters is kept: "featureflag" is not "feature_flag".
    assert verifies("feature_flag before the pilot", "proposal:2")
    assert not verifies("featureflag before the pilot", "proposal:2")
    # A "<...>" comparison is text, not a tag; real tags are still hidden.
    assert verifies("Orders with < 5 lines and > 2 approvers route", "proposal:3")
    assert not verifies("Orders with 2 approvers route to manual review", "proposal:3")
    assert verifies("Bold close.", "proposal:4")


def test_r7_c3_short_quotes_need_a_tight_cited_span_and_a_bare_prefix_is_an_empty_quote():
    """Round 7 (C3): a quote under 20 letters and digits verifies only when its cited span is at
    most 12 lines; a proposal quote that is only a line-number prefix is dropped as "empty quote"."""
    lines = ["Intro line."] + [f"Filler line {i} about buyers." for i in range(30)]
    lines += ["The pilot has six named users in ACME."]  # line 32, 30 letters and digits
    packet = _packet(("proposal", "\n".join(lines)))
    finding = dict(live("bold_markdown"), source_quote=None, source_location=None)

    def check(quote, location):
        return verify_citations(
            review(dict(finding, proposal_quote=quote, proposal_location=location)), packet
        )[1]

    assert check("six named users", "proposal:32")["dropped_findings"] == 0
    assert check("six named users", "proposal:21-32")["dropped_findings"] == 0  # 12 lines
    assert check("six named users", "proposal:20-32")["dropped_findings"] == 1  # 13 lines
    assert check("six named users", "proposal:1-400")["dropped_findings"] == 1
    assert check("32: six named users", "proposal:1-32")["dropped_findings"] == 1
    # A quote of 20 or more letters and digits may still cite a wide span or be relocated.
    assert check("The pilot has six named users in ACME.", "proposal:1-400")["dropped_findings"] == 0
    assert check("The pilot has six named users in ACME.", "proposal:2")["dropped_findings"] == 0
    for bare in ("32:", "32: ", " 7:"):
        result = check(bare, "proposal:32")
        assert result["dropped_findings"] == 1, bare
        assert result["dropped"][0]["reason"] == "empty quote", bare
