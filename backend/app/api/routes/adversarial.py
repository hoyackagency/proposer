"""Proposal-scoped review actions in the app's existing single-workspace access model."""

import json
from uuid import UUID
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from sqlmodel import select
from app.api.deps import SessionDep
from app.core.plan_features import FeatureNotInPlan
from app.models import AgentConfig, Proposal
from app.models.adversarial import (
    ReviewPanel,
    ReviewRound,
    ReviewJob,
    ReviewAttempt,
    ReviewFinding,
    now,
)
from app.schemas.adversarial import PanelConfig, StartReview, FindingAnswer, ClusterAnswer, WaitingChanges
from app.services.adversarial import service, store
from app.services.last_change import touch
from app.services.adversarial.transport import HermesTransport, TransportError

router = APIRouter(tags=["adversarial review"])


@router.get("/adversarial/config")
def get_config(session: SessionDep):
    return store.config(session)


@router.put("/adversarial/config")
def set_config(payload: PanelConfig, session: SessionDep):
    if payload.schema_version != "2.0":
        raise HTTPException(
            422, "New panels require the four-role registry (schema 2.0)."
        )
    record = session.exec(
        select(AgentConfig)
        .where(AgentConfig.agent_key == "proposal_adversarial_panel")
        .order_by(AgentConfig.updated_at.desc())
    ).first()
    previous = store.config(session)
    if not (previous.enabled and previous.auto_review_on_draft):
        # Drafts written while automatic review was off are settled, never reviewed in a
        # burst when it is switched on (the worker does the same on each poll).
        from app.services.adversarial.dispatch import settle_disabled

        settle_disabled(session)
    if record is None:
        record = AgentConfig(
            name="Adversarial proposal panel", agent_key="proposal_adversarial_panel"
        )
    record.settings_json = payload.model_dump_json()
    record.is_active = True
    record.updated_at = now()
    session.add(record)
    session.commit()
    return payload


@router.post("/adversarial/preflight")
def preflight(session: SessionDep, request: Request):
    from app.services import runtime_resolver

    cfg = store.config(session)
    with runtime_resolver.bind_caller(request):  # the caller's own runtime in gateway mode (staging 04)
        transport = HermesTransport(cfg)
    results = []
    for reviewer in cfg.reviewers:
        try:
            transport.preflight(reviewer)
            results.append(dict(profile=reviewer.profile, ready=True, error=None))
        except Exception as exc:
            results.append(
                dict(
                    profile=reviewer.profile,
                    ready=False,
                    error=str(exc)
                    if isinstance(exc, TransportError)
                    else "Reviewer configuration is unavailable.",
                )
            )
    # WS18: the master revision runs on the revision and auditor profiles; each must be attested when that is required.
    roles = service.revision_role_preflight(session)
    return {"ready": all(r["ready"] for r in results + roles), "reviewers": results, "roles": roles}


PREFIX = "/proposals/{proposal_id}/adversarial-reviews"


@router.get("/proposals/{proposal_id}/automatic-review")
def automatic_review(
    proposal_id: UUID, session: SessionDep, run_id: UUID | None = None
):
    from app.services.adversarial.dispatch import automatic_result

    try:
        return automatic_result(session, proposal_id, run_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post(PREFIX, status_code=202)
def start_review(proposal_id: UUID, payload: StartReview, session: SessionDep):
    """Manual start: one review round plus one master revision, for a draft never reviewed."""
    try:
        return service.detail(session, service.start(session, proposal_id, payload))
    except FeatureNotInPlan as exc:  # review is a Founder Edition feature: 403, or 402 for a failed payment
        raise HTTPException(exc.status_code, exc.detail()) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get(PREFIX)
def list_reviews(proposal_id: UUID, session: SessionDep):
    if not session.get(Proposal, proposal_id):
        raise HTTPException(404, "Proposal not found")
    return [
        service.detail(session, p)
        for p in session.exec(
            select(ReviewPanel)
            .where(ReviewPanel.proposal_id == proposal_id)
            .order_by(ReviewPanel.created_at.desc())
        ).all()
    ]


def owned(session, proposal_id, panel_id):
    try:
        return service.get_panel(session, proposal_id, panel_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get(PREFIX + "/{panel_id}")
def get_review(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    return service.detail(session, owned(session, proposal_id, panel_id))


@router.post(PREFIX + "/{panel_id}/cancel")
def cancel_review(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    panel = owned(session, proposal_id, panel_id)
    if panel.status not in service.ACTIVE:
        raise HTTPException(409, "Review is already finished")
    panel.cancel_requested = True
    session.add(panel)
    session.commit()
    session.refresh(panel)  # The commit expired the instance; detail() needs its columns.
    return service.detail(session, panel)


@router.get(PREFIX + "/{panel_id}/revision/changes", response_model=WaitingChanges)
def revision_changes(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    """ "See them": what the review's changes that wait for a press would change, section by section, with the old and
    the new sentences. Read from the two drafts the review keeps; no model is asked."""
    from app.services.adversarial import held_changes

    return {"changes": held_changes.waiting(session, owned(session, proposal_id, panel_id))}


@router.post(PREFIX + "/{panel_id}/revision/use")
def use_revision(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    """ "Use them": the review's changes that waited (a file was made while it ran) become the newest draft, with the
    prices as they are now. Answers the automatic review's status, as GET .../automatic-review does."""
    from app.services import preview_cache
    from app.services.adversarial import worker
    from app.services.adversarial.dispatch import automatic_result

    panel = owned(session, proposal_id, panel_id)
    try:
        worker.use_held_revision(session, panel)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
    proposal = session.get(Proposal, proposal_id)
    session.commit()
    preview_cache.warm(proposal.organization_id, proposal.id)
    return automatic_result(session, proposal_id)


@router.post(PREFIX + "/{panel_id}/findings/{finding_id}/answer")
def answer_finding(
    proposal_id: UUID,
    panel_id: UUID,
    finding_id: UUID,
    payload: FindingAnswer,
    session: SessionDep,
):
    owned(session, proposal_id, panel_id)
    finding = session.get(ReviewFinding, finding_id)
    round = session.get(ReviewRound, finding.round_id) if finding else None
    if not round or round.panel_id != panel_id:
        raise HTTPException(404, "Finding not found")
    finding.answer = payload.answer
    finding.answered_at = now()
    session.add(finding)
    touch(session, proposal_id)  # an answer is work on the proposal
    session.commit()
    return {
        "recorded": True,
        "message": "Response recorded as an owner annotation. Each draft is reviewed once; this note does not start another review.",
    }


@router.post(PREFIX + "/{panel_id}/clusters/{cluster_key}/answer")
def answer_cluster(
    proposal_id: UUID,
    panel_id: UUID,
    cluster_key: str,
    payload: ClusterAnswer,
    session: SessionDep,
):
    """The owner's answer to one claim, stored on every member finding; empty clears it. It
    never starts a review: an answer pass applies answers (POST .../answers/apply)."""
    from app.services.adversarial import answers

    panel = owned(session, proposal_id, panel_id)
    try:
        result = answers.answer_cluster(session, panel, cluster_key, payload.answer)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    session.commit()
    return {
        "recorded": True,
        "cluster_key": cluster_key,
        "members": result["members"],
        "answer_status": answers.answer_statuses(session, panel).get(cluster_key, "unanswered"),
    }


@router.post(PREFIX + "/{panel_id}/answers/apply", status_code=202)
def apply_answers(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    """Queue one owner-answer pass; the review worker runs it."""
    from app.services.adversarial import answers

    owned(session, proposal_id, panel_id)
    try:
        item = answers.start_pass(session, proposal_id, panel_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"pass_id": str(item.id), "status": item.status}


@router.get(PREFIX + "/{panel_id}/rounds/{round_id}/packet")
def get_packet(proposal_id: UUID, panel_id: UUID, round_id: UUID, session: SessionDep):
    owned(session, proposal_id, panel_id)
    round = session.get(ReviewRound, round_id)
    if not round or round.panel_id != panel_id:
        raise HTTPException(404, "Round not found")
    return {
        "packet": json.loads(round.packet_json),
        "draft": json.loads(round.draft_json),
    }


@router.get(PREFIX + "/{panel_id}/attempts/{attempt_id}")
def get_attempt(
    proposal_id: UUID, panel_id: UUID, attempt_id: UUID, session: SessionDep
):
    owned(session, proposal_id, panel_id)
    attempt = session.get(ReviewAttempt, attempt_id)
    job = session.get(ReviewJob, attempt.job_id) if attempt else None
    round = session.get(ReviewRound, job.round_id) if job else None
    if not round or round.panel_id != panel_id:
        raise HTTPException(404, "Attempt not found")
    return attempt


@router.get(PREFIX + "/{panel_id}/report", response_class=PlainTextResponse)
def download_report(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    from app.services.adversarial import answers

    panel = owned(session, proposal_id, panel_id)
    data = service.detail(session, panel)
    passes = answers.pass_details(session, panel)
    lines = [
        f"# Adversarial review — {panel.status}",
        f"Round-1 verdict (informational): {panel.verdict}",
        f"Master revision: {panel.revision_status or 'none'}",
        # The latest completed answer pass's draft, else the master revision, else the reviewed one.
        f"Finalized draft: {answers.finalized_run_id(session, panel)}",
        f"Measured tokens: {panel.tokens_used if panel.tokens_used is not None else 'unknown / incomplete'}",
        "Cost: unknown. The score describes this one review; it is not an award probability or compliance certification.",
    ]
    if panel.error:
        lines.append(f"Note: {panel.error}")
    for r in data["rounds"]:
        report = r["report"]
        lines += [
            f"\n## Round {r['number']} — {r['verdict']} — {r['score']}/100",
            f"Packet SHA-256: {r['packet_hash']}",
            report.get("summary", "Pending"),
            report.get("score_explanation", ""),
        ]
        if "dropped_findings" in report:
            # The summary states "Findings dropped as unverified: N" (C1).
            lines.append(
                f"Citation checks: {report['corrected_locations']} locations corrected; "
                f"{report['source_unverified']} source citations unverified (those findings "
                "are kept without their source)."
            )
        for job in r["jobs"]:
            lines.append(
                f"- {job['role'].upper()} / {job['expected_model']} / shot {job['shot']}: {job['status']}. {job['error'] or ''}"
            )
        lines += claim_markdown(session, r, data["revision"])
    lines += master_revision_markdown(data["revision"])
    for n, item in enumerate(passes, 1):
        lines += answer_pass_markdown(n, item)
    return PlainTextResponse(
        "\n\n".join(lines),
        headers={"Content-Disposition": f'attachment; filename="review-{panel.id}.md"'},
    )


def _clip(text, n=200):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def claim_markdown(session, r, revision):
    """A round's claims: material ones grouped by section with their fixes, member findings and
    owner answers, then the minor ones, one line each. Claims come from the stored report or, for a
    round written before WS11, are derived from its findings."""
    from app.services.adversarial.dispatch import round_claims

    claims = round_claims(session.get(ReviewRound, UUID(str(r["id"]))))
    findings = {f["stable_key"]: f for f in r["findings"]}
    decided = revision["decisions_by_finding"] if r["number"] == 1 else {}

    def head(c, where=""):
        verdicts = list(dict.fromkeys(decided[m]["decision"] for m in c["members"] if m in decided))
        return (
            f"- [{(c['severity'] or '').upper()}] {_clip(c.get('quote') or c.get('explanation')) or '(no quote)'}"
            f" — {c['reviewers']} reviewers, {len(c['members'])} findings"
            f" — {' / '.join(verdicts) or 'no decision'}{where}"
        )

    lines = []
    if not claims and r["findings"]:
        lines.append("\nClaims could not be derived for this round; findings follow.")
        lines += [
            f"- [{(f['severity'] or '').upper()}] {f['category']}: {_clip(f.get('proposal_quote') or f.get('explanation'))}"
            f" ({', '.join(f['provenance'])})" + (f" — Owner response: {f['answer']}" if f.get("answer") else "")
            for f in r["findings"]
        ]
        return lines
    material = [c for c in claims if c["material"]]
    if material:
        lines.append("\n### Material claims")
        for section in dict.fromkeys(c["section"] for c in material):
            lines.append(f"\n#### {section}")
            for c in (c for c in material if c["section"] == section):
                lines.append(head(c))
                lines += [f"  - Fix: {fix}" for fix in c["fixes"]]
                for m in c["members"]:
                    f = findings.get(m)
                    if f:
                        lines.append(
                            f"  - {f['category']} ({', '.join(f['provenance'])})"
                            + (f" — Owner response: {f['answer']}" if f.get("answer") else "")
                        )
    minor = [c for c in claims if not c["material"]]
    if minor:
        lines.append("\n### Minor claims")
        lines += [head(c, f" ({c['section']})") for c in minor]
    return lines


def master_revision_markdown(revision):
    """The "Master revision" report section: applied, declined (with offer basis),
    owner-needed and not-sent findings, and the edited sections. Decisions are per claim."""
    counts = revision["counts"]
    lines = [
        "\n## Master revision",
        f"Status: {revision['status'] or 'not attempted'}",
        f"Writer: {revision['model_used'] or 'unknown'}",
        f"Revision run: {revision['run_id'] or 'none (the reviewed draft stays final)'}",
        f"Decisions: {counts['applied']} applied, {counts['declined_outside_offer']} declined outside the offer, "
        f"{counts['owner_needed']} owner-needed, {counts['not_sent']} not sent",
    ]
    if revision["summary"]:
        lines.append(f"Summary: {revision['summary']}")
    if revision["error"]:
        lines.append(f"Error: {revision['error']}")
    lines += decision_markdown(revision["decisions"])
    lines += changes_markdown(revision)
    return lines


def answer_pass_markdown(n, item):
    """One owner-answer pass: its status, decisions per answered claim, edits, new wording,
    commitment audit and error."""
    counts = item["counts"] or {}
    lines = [
        f"\n## Owner-answer pass {n}",
        f"Status: {item['status']}",
        f"Pass run: {item['run_id'] or 'none (no draft saved)'}",
        f"Revised draft: {item['base_run_id']}",
    ]
    if item["counts"]:
        lines.append(
            f"Decisions: {counts.get('applied', 0)} applied, {counts.get('declined_outside_offer', 0)} declined "
            f"outside the offer, {counts.get('owner_needed', 0)} still owner-needed"
        )
    if item["summary"]:
        lines.append(f"Summary: {item['summary']}")
    if item["error"]:
        lines.append(f"Error: {item['error']}")
    lines += decision_markdown(item["decisions"])
    lines += changes_markdown(item)
    return lines


def decision_markdown(decisions):
    """The decisions per claim, grouped: applied, declined (with offer basis), owner needed, not sent."""
    lines = []
    groups = [
        ("Applied", "apply"),
        ("Declined outside the offer", "decline_outside_offer"),
        ("Owner needed", "owner_needed"),
        ("Not sent to the writer", "not_sent"),
    ]
    for title, kind in groups:
        items = [d for d in decisions if d.get("decision") == kind]
        if not items:
            continue
        lines.append(f"\n### {title}")
        for d in items:
            text = (
                f"- [{(d.get('severity') or '').upper()}] "
                + (f"{d['section']}: " if d.get("section") else "")
                + f"{d.get('summary') or d.get('cluster_key') or d.get('stable_key')}"
                + (f" ({len(d['members'])} findings)" if len(d.get("members") or []) > 1 else "")
                + f" — {d.get('rationale') or ''}"
            )
            if d.get("offer_basis"):
                text += f" Offer basis: {d['offer_basis']}"
            lines.append(text)
    return lines


def changes_markdown(revision):
    """The edited sections, the new wording to check, the commitment audit and the edits not
    applied, of the master revision or an answer pass."""
    lines = []
    if revision["edits_applied"]:
        lines.append("\n### Edited sections")
        # master_revision/2 edits list claims; master_revision/1 edits listed findings.
        lines += [
            f"- {e['section']} (claims: {', '.join(e['cluster_keys']) or 'none listed'})"
            if "cluster_keys" in e
            else f"- {e['section']} (findings: {', '.join(e.get('finding_keys') or []) or 'none listed'})"
            for e in revision["edits_applied"]
        ]
    if revision.get("authored_sentences"):
        lines += [
            "\n### New wording to check before sending",
            "The writer wrote these sentences; they are not word for word from the reviewed "
            "draft. The revision guard is a backstop, not a proof, so read them before the "
            "proposal is sent.",
        ]
        lines += [f"- {a['section']}: {a['sentence']}" for a in revision["authored_sentences"]]
    audit = revision.get("commitment_audit") or {}
    if audit:
        lines.append(
            f"\nCommitment auditor: {audit.get('flag_count', 0)} of {audit.get('sentences', 0)} "
            "new sentences flagged and removed before saving."
            if audit.get("status") == "completed"
            else "\nCommitment auditor: no new sentences to audit."
        )
        if audit.get("removed_sentences"):
            lines.append(
                f"Commitment auditor: {audit.get('removal_flag_count', 0)} of "
                f"{audit['removed_sentences']} removed sentences carried a protective qualifier; "
                "those sections were left as reviewed."
            )
    if revision["edits_dropped"]:
        lines.append("\n### Edits not applied")
        lines += [f"- {e['section']}: {e['reason']}" for e in revision["edits_dropped"]]
    return lines
