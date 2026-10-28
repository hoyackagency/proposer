"""Scripted model answers for the pipeline scenarios. Shapes match the real structured calls exactly."""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.schemas.adversarial import CommitmentAudit, FindingDecision, MasterRevision, OwnerAnswersRevision, RevisionEdit
from app.services.adversarial import revision
from app.services.adversarial.packet import canonical
from app.services.engine_pricing import MilestoneScope, MilestoneScopes
from app.services.layout.kit import ChartCandidate, LayoutKit, PullLine
from app.services.visuals.slots import SLOT_KEYS
from tests.pipeline.gateway import Call, completion

GUARANTEE = "We guarantee flawless delivery."
OUTSIDE_QUOTE = "Human approval precedes every ERP posting."
FIXED_SUMMARY = "Proposed intake pilot with buyer acceptance."
NEW_LIMITATION = "Delivery dates are proposed and become firm only after Acme acceptance testing."
# WS11: the owner answers the out-of-offer claim the master revision left to them; the answer pass appends a
# limitation that quotes the answer's own wording.
OWNER_ANSWER = "Human approval stays on every ERP posting, and round-the-clock support is not part of this pilot."
ANSWER_LIMITATION = "Round-the-clock support is not part of this pilot; human approval stays on every ERP posting."
PULL_LINE = "Shared visibility makes every handoff easier to trust."
MILESTONE_SCOPE = "Delivers the agreed work for stage {id} of the Acme program."
SCENE = "A commercial highway corridor at dusk with rows of roadway lights along a gently curving road."
FINDING_PROFILE = "adversary-cfo-astra"
# WS11: a second reviewer quotes the guarantee too, so that claim is material (two reviewers) and
# the out-of-offer request stays a minor single-reviewer claim that is still sent (and left to the owner).
SECOND_PROFILE = "adversary-ceo-sol"
CLEAN = dict(verdict="PASS", summary="Package matches the supplied synthetic evidence.", findings=[],
             verified_checks=["Compared scope, arithmetic and claims to the synthetic input."], missing_evidence=[])


def packet_of(call: Call) -> dict:
    return json.loads(call.body["messages"][1]["content"].split("\n", 1)[1])


def concern(packet: dict, quote: str, category: str, explanation: str, fix: str) -> dict:
    text = next(d["text"] for d in packet["documents"] if d["document_id"] == "proposal")
    line = next(i for i, t in enumerate(text.splitlines(), 1) if quote in t)
    return dict(severity="medium", category=category, proposal_quote=quote, proposal_location=f"proposal:line {line}",
                source_quote=None, source_location=None, explanation=explanation,
                client_impact="Creates a promise or expectation the offer does not support.", required_fix=fix,
                verification_step="Compare the revised proposal to the input and the offer.")


def review(models: dict[str, str], with_findings: bool = True):
    def answer(call: Call) -> dict:
        packet = packet_of(call)
        result = dict(CLEAN)
        if with_findings and call.profile in (FINDING_PROFILE, SECOND_PROFILE):
            text = next(d["text"] for d in packet["documents"] if d["document_id"] == "proposal")
            findings = []
            if GUARANTEE in text and call.profile == SECOND_PROFILE:
                findings.append(concern(packet, GUARANTEE, "Delivery assurance", "Flawless delivery is promised without any evidence.",
                                        "Replace the guarantee with acceptance criteria the buyer signs off."))
            elif GUARANTEE in text:
                findings.append(concern(packet, GUARANTEE, "unsupported_claim", "The delivery guarantee lacks supporting evidence.",
                                        "Use a qualified approach with buyer acceptance."))
            if OUTSIDE_QUOTE in text and call.profile == FINDING_PROFILE:
                findings.append(concern(packet, OUTSIDE_QUOTE, "scope_gap", "Nothing covers round-the-clock support after go-live.",
                                        "Add a round-the-clock managed support desk with an uptime guarantee."))
            if findings:
                result = dict(CLEAN, verdict="REVISE", summary="One unsupported promise; one request outside the offer.", findings=findings)
        return completion(canonical(result), models[call.profile])
    return answer


def revision_prompt_parts(prompt: str) -> tuple[dict, list]:
    """(current draft, sent claims) from the master-revision prompt the backend composes."""
    draft_marker, findings_marker = "\n\nCURRENT DRAFT (JSON):\n", "\n\nCLAIMS ("
    end = prompt.rindex(findings_marker)
    start = prompt.rindex(draft_marker, 0, end) + len(draft_marker)
    findings = prompt[prompt.index("\n", end + len(findings_marker)) + 1:]
    return json.loads(prompt[start:end]), json.loads(findings)


def master_revision(call: Call) -> str:
    draft, claims = revision_prompt_parts(call.user_text.rsplit("\nJSON schema:\n", 1)[0])
    decisions, fix_keys = [], []
    for claim in claims:
        key = claim["cluster_key"]
        if claim.get("owner_evidence_required"):
            decisions.append(FindingDecision(cluster_key=key, decision="owner_needed", rationale="Evidence only the owner can supply."))
        elif claim["quote"] == GUARANTEE and claim["editable"]:
            fix_keys.append(key)
            decisions.append(FindingDecision(cluster_key=key, decision="apply", rationale="A qualified approach with buyer acceptance fits the pilot."))
        elif claim["quote"] == OUTSIDE_QUOTE:
            decisions.append(FindingDecision(cluster_key=key, decision="owner_needed",
                                             rationale="Only the owner can say whether managed support is part of this pilot."))
        else:
            decisions.append(FindingDecision(cluster_key=key, decision="owner_needed", rationale="Scripted writer: left to the owner."))
    edits = []
    if fix_keys and isinstance(draft.get("executive_summary"), str):
        edits = [RevisionEdit(section="executive_summary", content=draft["executive_summary"].replace(GUARANTEE, FIXED_SUMMARY), cluster_keys=fix_keys),
                 RevisionEdit(section="scope_limitations", content=list(draft.get("scope_limitations") or []) + [NEW_LIMITATION], cluster_keys=fix_keys)]
    return MasterRevision(decisions=decisions, edits=edits, summary="Removed the unsupported guarantee; left managed support to the owner.").model_dump_json()


def owner_answers(call: Call) -> str:
    """The answer pass: apply every answered claim by appending ANSWER_LIMITATION (the answer's wording) to scope_limitations."""
    draft, claims = revision_prompt_parts(call.user_text.rsplit("\nJSON schema:\n", 1)[0])
    keys = [c["cluster_key"] for c in claims if c.get("owner_answer")]
    decisions = [FindingDecision(cluster_key=k, decision="apply", rationale="The owner's answer settles the claim.") for k in keys]
    edits = [RevisionEdit(section="scope_limitations", content=list(draft.get("scope_limitations") or []) + [ANSWER_LIMITATION],
                          cluster_keys=keys)] if keys else []
    return OwnerAnswersRevision(decisions=decisions, edits=edits, summary="Applied the owner's answer on managed support.").model_dump_json()


def commitment_audit(call: Call) -> str:
    ids, removed = revision.audit_ids(call.user_text), revision.audit_removed_ids(call.user_text)
    return CommitmentAudit(verdicts=[{"id": i, "commitment": False, "reason": "scripted"} for i in ids]
                           + [{"id": i, "removes_protection": False, "reason": "scripted"} for i in removed]).model_dump_json()


def scenes(call: Call) -> str:
    requested = [key for key in SLOT_KEYS if key in call.user_text] or list(SLOT_KEYS)
    return json.dumps({"slots": [{"slot": key, "scene": SCENE, "caption": ("One record for every job" if key.startswith("concept") else None)}
                                 for key in requested]})


def milestone_scopes(call: Call) -> str:
    """One plain scope sentence per milestone id the prompt lists ("- M1 (label): ...")."""
    ids = re.findall(r"^- (M\d+)\b", call.user_text, flags=re.M)
    return MilestoneScopes(items=[MilestoneScope(id=i, scope=MILESTONE_SCOPE.format(id=i)) for i in ids]).model_dump_json()


def layout_kit(call: Call) -> str:
    """Nominate Pricing's numeric bar and a sourced Issues table before the Issues pull line.

    The nine-row current/future table needs a half footprint, so the small Issues hole rejects it for size. Every cell quotes
    the synthetic draft verbatim, and source_quotes carry the future state from Solutions into the Issues nomination.
    """
    changes = [
        ("Manual entry delays purchasing.", "A coordinator confirms or corrects each field instead of typing it"),
        ("fields are missed under load", "places each proposed value next to the region of the page it came from"),
        ("approvals wait in personal inboxes", "the item moves to the approver the finance rules name"),
        ("Nobody can see which orders are stuck or why", "The queue shows how many items are waiting in each state and for how long"),
        ("month-end reconciliation re-reads every email.", "Month-end reconciliation reads that trail directly."),
        ("the only way to find the state of an order is to search for it.", "Exceptions are visible rather than hidden."),
        # Keep the complete supporting clauses: clipped fragments can drop their qualifying conditions.
        ("When a supplier sends a corrected document, the earlier version is still in the thread and both can end up retyped.",
         "Corrections are kept"),
        ("Errors surface later, at receiving or at invoice matching, when they are more expensive to unwind and the person who made them no longer remembers the order.",
         "the confirmed values on one screen"),
        ("At month end the finance team rebuilds the approval trail by hand, opening each thread to confirm who approved what and when.",
         "Each item keeps its source document, the proposed values, every correction, the approval and the posting reference."),
    ]
    return LayoutKit(draft_hash="scripted", candidates=[
        ChartCandidate(section="Pricing", kind="pricing_bar"),
        ChartCandidate(section="Issues You Face", kind="current_future",
                       rows=[{"current": current, "future": future} for current, future in changes],
                       source_quotes=[text for pair in changes for text in pair]),
    ], pull_lines=[PullLine(section="Issues You Face", text=PULL_LINE)]).model_dump_json()


def standard_script(models: dict[str, str]) -> dict:
    return {"review": review(models), "master_revision": master_revision, "owner_answers": owner_answers,
            "commitment_audit": commitment_audit, "scenes": scenes, "milestone_scopes": milestone_scopes, "layout_kit": layout_kit}


def gov_outline(call: Call) -> str:
    """The shared plan the section calls cite: Acme's deliverables D1 and D2, as in the narrative's schedule table."""
    from tests.test_gov import acme_outline
    return acme_outline().model_dump_json()


def gov_narrative(call: Call) -> str:
    """The one section the call names on its "Section: <id>" marker line (or, in a prompt without one, after "Return only
    section "); the whole narrative when it names none."""
    from tests.test_gov import acme_narrative
    marker = re.findall(r"^Section: (\S+)$", call.user_text, re.M)
    section_id = marker[-1] if marker else None
    if section_id is None and "Return only section " in call.user_text:
        section_id = call.user_text.split("Return only section ", 1)[1].split(".", 1)[0].strip()
    narrative = acme_narrative(section_id=section_id)
    for section in narrative.sections:  # the shared fixture leaves one "[Input needed: ...]" gap, which blocks every export
        section.content = section.content.replace(" [Input needed: committed personnel]", "")
    return narrative.model_dump_json()


def pricing_cost_model(call: Call) -> str:
    return (Path(__file__).parent / "fixtures" / "gov-cost.json").read_text(encoding="utf-8")


def gov_script(models: dict[str, str]) -> dict:
    return {**standard_script(models), "gov_outline": gov_outline, "gov_narrative": gov_narrative, "pricing_cost_model": pricing_cost_model}
