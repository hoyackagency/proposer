"""Freeze the same complete rendered package and source records for every reviewer."""

import hashlib
import json
import re
from pathlib import Path
from uuid import UUID
from sqlmodel import Session, select
from app.models import (
    AgentRun,
    Campaign,
    Client,
    PricingModel,
    Proposal,
    QARecord,
    Transcript,
)
from app.services.document_profiles import parse_draft


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def document(document_id, kind, text, version="1"):
    return dict(
        document_id=document_id,
        version=str(version),
        kind=kind,
        text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


def _draft_date(session: Session, proposal: Proposal, revision_id: str):
    """A stable date for the rendered package: the reviewed run's creation time, never the
    wall clock, so the content hash survives a review that crosses midnight."""
    try:
        run = session.get(AgentRun, UUID(str(revision_id)))
    except (TypeError, ValueError):
        run = None
    if run is not None and run.created_at:
        return run.created_at
    return proposal.created_at


def build_packet(session: Session, proposal: Proposal, raw: dict, revision_id: str):
    from app.services import document_service as docs
    from app.services.gov_document_service import markdown as gov_markdown

    client = session.get(Client, proposal.client_id)
    qa = list(
        session.exec(
            select(QARecord)
            .where(QARecord.proposal_id == proposal.id)
            .order_by(QARecord.id)
        ).all()
    )
    transcripts = list(
        session.exec(
            select(Transcript)
            .where(Transcript.proposal_id == proposal.id)
            .order_by(Transcript.id)
        ).all()
    )
    prices = list(
        session.exec(
            select(PricingModel)
            .where(PricingModel.proposal_id == proposal.id)
            .order_by(PricingModel.created_at)
        ).all()
    )
    draft = parse_draft(raw)
    if raw.get("template_key") == "gov":
        rendered = gov_markdown(draft, proposal, client)
    else:
        rendered = docs._render_markdown(
            proposal,
            client,
            qa,
            prices[0] if prices else None,
            draft,
            Path("/tmp"),
            prepared_at=_draft_date(session, proposal, revision_id),
        )
    documents = [document("proposal", "proposal", rendered, digest(raw))]
    for q in qa:
        documents.append(
            document(f"qa-{q.id}", "discovery", q.question + "\n" + q.answer)
        )
    for t in transcripts:
        documents.append(document(f"transcript-{t.id}", "transcript", t.content))
    documents.append(
        document("bid-context", "requirements", canonical(proposal.bid_context))
    )
    if proposal.notes:
        documents.append(document("proposal-notes", "discovery", proposal.notes))
    for p in prices:
        documents.append(
            document(
                f"pricing-{p.id}", "calculator", canonical(p.model_dump(mode="json"))
            )
        )
    for key in (
        "pricing_model",
        "pricing_snapshot",
        "planning_table",
        "planning_scope",
        "subscription_pricing",
    ):
        if raw.get(key):
            documents.append(
                document(key.replace("_", "-"), "calculator", canonical(raw[key]))
            )
    campaign_ids = json.loads(proposal.campaign_ids_json or "[]")
    for cid in sorted(campaign_ids):
        c = session.get(Campaign, UUID(cid))
        if c:
            documents.append(
                document(
                    f"campaign-{c.id}", "campaign", canonical(c.model_dump(mode="json"))
                )
            )
    if client:
        documents.append(
            document("client", "buyer", canonical(client.model_dump(mode="json")))
        )
    # Changes to rendering settings and evidence invalidate approval even if prose stays identical.
    binding = proposal.model_dump(
        mode="json", exclude={"updated_at", "status", "created_at"}
    )
    missing = []
    if not (
        qa
        or transcripts
        or proposal.notes
        or proposal.bid_context.get("instructions")
        or proposal.bid_context.get("requirements")
    ):
        missing.append("Original discovery, requirements or RFP evidence is missing.")
    if not any(d["kind"] == "calculator" for d in documents):
        missing.append("An authoritative pricing/calculator snapshot is missing.")
    if proposal.bid_context.get("attachments"):
        missing.append(
            "Referenced bid attachments require their original extracted content and attribution in discovery before verification."
        )
    if "MSA template not found" in rendered or (
        raw.get("attach_msa") and not raw.get("msa_text", "").strip()
    ):
        missing.append("The selected contract attachment is unavailable.")
    issues = deterministic_checks(raw)
    content_hash = digest(
        {
            "documents": documents,
            "draft": raw,
            "settings": binding,
            "missing": missing,
            "checks": issues,
        }
    )
    packet = {
        "schema_version": "1.0",
        "proposal_id": str(proposal.id),
        "proposal_revision_id": revision_id,
        "documents": documents,
        "claim_source_map": [],
        "content_sha256": content_hash,
        "source_policy": {
            "authoritative_document_ids": [
                d["document_id"]
                for d in documents
                if d["kind"]
                in {"discovery", "transcript", "requirements", "calculator"}
            ],
            "unresolved_conflicts": [],
            "missing_evidence": missing,
        },
        "deterministic_issues": issues,
    }
    packet["packet_sha256"] = digest(packet)
    return packet


def deterministic_checks(raw):
    issues = []
    cost = raw.get("pricing_model") or raw.get("pricing_snapshot", {}).get("cost_model")
    if cost:
        milestones = cost.get("milestones", [])
        rate = cost.get("billing_rate", 0)
        for i, m in enumerate(milestones):
            if abs(m.get("hours", 0) * rate - m.get("estimate", 0)) > 0.011:
                issues.append(
                    f"Milestone {i + 1}: hours × billing rate differs from amount."
                )
            if (
                m.get("tasks")
                and abs(sum(t.get("hours", 0) for t in m["tasks"]) - m.get("hours", 0))
                > 0.011
            ):
                issues.append(
                    f"Milestone {i + 1}: task hours differ from milestone hours."
                )
        if (
            milestones
            and abs(
                sum(m.get("estimate", 0) for m in milestones)
                - cost.get("total_budget", 0)
            )
            > 0.011
        ):
            issues.append("Milestone amounts do not sum to the quoted total.")
        if abs(cost.get("total_hours", 0) * rate - cost.get("total_budget", 0)) > 0.011:
            issues.append("Total hours × billing rate differs from total budget.")
    if raw.get("planning_table"):
        from app.schemas.proposal_writer import ProposalDraft
        from app.services.proposal_writer_service import _planning_review

        status, error, _ = _planning_review(ProposalDraft.model_validate(raw), raw)
        if status == "needs_review":
            issues.append(error or "Planning delivery guard requires review.")
    if raw.get("template_key") == "gov":
        for item in raw.get("review_items", []):
            if not item.get("resolved"):
                issues.append("Gov review item: " + item["explanation"])
    return issues


def numbered_packet(packet):
    copy = json.loads(canonical(packet))
    for doc in copy["documents"]:
        doc["text"] = "\n".join(
            f"{i}: {line}" for i, line in enumerate(doc["text"].splitlines(), 1)
        )
    return copy


def validate_citations(result, packet):
    docs = {d["document_id"]: d["text"] for d in packet["documents"]}

    def resolve(location, quote, proposal=False):
        match = re.fullmatch(r"([\w-]+):(?:lines? )?(\d+)(?:-(\d+))?", location or "")
        if not match or not quote:
            raise ValueError(
                "Citations require an exact excerpt and document-id:line N[-M] or document-id:N[-M]"
            )
        key, start, end = match.groups()
        if (
            key not in docs
            or (proposal and key != "proposal")
            or (not proposal and key == "proposal")
        ):
            raise ValueError("Citation refers to the wrong or unavailable document")
        lines = docs[key].splitlines()
        a, b = int(start), int(end or start)
        if a < 1 or b < a or b > len(lines) or quote not in "\n".join(lines[a - 1 : b]):
            raise ValueError("Quoted excerpt does not resolve at its stated location")

    for f in result.findings:
        resolve(f.proposal_location, f.proposal_quote, True)
        if f.source_quote is not None or f.source_location is not None:
            resolve(f.source_location, f.source_quote)
    # A reviewer PASS no longer grants anything (one-pass review: no approval, no export gate),
    # so a contract-valid PASS stays a valid review even when the packet has missing evidence or
    # deterministic issues. consolidate() adds those application findings itself, which keeps
    # the round-1 verdict BLOCKED and sends them to the writer as owner-evidence findings.
