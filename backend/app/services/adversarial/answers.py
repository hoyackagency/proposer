"""Owner answers per claim and the answer pass that applies them (WS11).

An answer is stored on every member finding of a claim. Starting a pass only queues it; the
review worker runs it. A pass sends the pending answers: those no finished pass has sent with
the same text."""

import hashlib
import json
from uuid import uuid4
from sqlmodel import select
from app.models.adversarial import ReviewAnswerPass, ReviewFinding, now
from app.services.adversarial import service, store
from app.services.adversarial.packet import canonical
from app.services.proposal_writer_service import _latest_writer_run

PANEL_NOT_TERMINAL = "The review is still running; answer passes start once it is finished."
NO_PENDING = "No new owner answers to apply."
PASS_ACTIVE = "An answer pass is already running for this proposal."
DRAFT_CHANGED = (
    "The draft changed after the review (an edit or a new draft). Owner answers apply only to "
    "the reviewed draft: start a new review, or revert the edit."
)
NOT_FINISHED = "Answers can be recorded once the review is finished."
PASS_RUNNING_EDIT = "An owner-answer pass is running; edit the draft once it finishes."

ACTIVE_PASS = ("queued", "running")
# A pass that finished: its answers were sent and decided, whether or not a draft was saved.
FINISHED_PASS = ("completed", "no_changes")


def answer_sha(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _claims(round, report=None):
    from app.services.adversarial.dispatch import round_claims

    return round_claims(round, report)


def answer_cluster(session, panel, cluster_key, text):
    """Set (or, for empty text, clear) the owner's answer on every member finding of a claim.
    Only a finished review takes answers (ValueError otherwise). The caller commits."""
    if panel.status not in service.TERMINAL:
        raise ValueError(NOT_FINISHED)
    round = service.first_round(session, panel.id)
    claim = next((c for c in _claims(round) if c.get("cluster_key") == cluster_key), None)
    if not claim:
        raise LookupError("Claim not found")
    text = (text or "").strip() or None
    stamp = now() if text else None
    found = session.exec(
        select(ReviewFinding).where(
            ReviewFinding.round_id == round.id,
            ReviewFinding.stable_key.in_(list(claim.get("members") or [])),
        )
    ).all()
    for row in found:
        row.answer = text
        row.answered_at = stamp
        session.add(row)
    session.flush()
    return {"cluster_key": cluster_key, "members": len(found), "answer": text}


def cluster_answers(session, round, claims=None):
    """The shared answer per answered claim. If members disagree, the latest answer wins."""
    if not round:
        return {}
    answered = {
        r.stable_key: r
        for r in session.exec(
            select(ReviewFinding).where(
                ReviewFinding.round_id == round.id,
                ReviewFinding.answer != None,  # noqa: E711
            )
        ).all()
        if r.answer
    }
    out = {}
    for claim in _claims(round) if claims is None else claims:
        rows = [answered[m] for m in claim.get("members") or [] if m in answered]
        if rows:
            latest = max(rows, key=lambda r: r.answered_at.timestamp() if r.answered_at else 0)
            out[claim["cluster_key"]] = latest.answer
    return out


def _passes(session, panel, statuses=None):
    query = select(ReviewAnswerPass).where(ReviewAnswerPass.panel_id == panel.id)
    if statuses:
        query = query.where(ReviewAnswerPass.status.in_(statuses))
    return list(session.exec(query.order_by(ReviewAnswerPass.created_at.desc())).all())


def _loads(text):
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def state(session, panel, report=None):
    """One read of the panel's answers, shared by every helper in one call (a status poll reads
    the claims once): the round, its claims, the answer and the status per claim. `report` is the
    round's parsed report when the caller already has it.

    An answer's status comes from the latest finished pass that sent that claim: the same text
    (sha) gives that pass's decision (apply: applied, anything else: still_needed); different
    text is pending. Failed, queued and running passes do not count."""
    round = service.first_round(session, panel.id)
    claims = _claims(round, report)
    current = cluster_answers(session, round, claims)
    finished = _passes(session, panel, FINISHED_PASS)
    statuses = {}
    for claim in claims:
        key = claim["cluster_key"]
        if key not in current:
            statuses[key] = "unanswered"
            continue
        statuses[key] = "pending"
        for item in finished:
            sent = _loads(item.answers_json).get(key)
            if sent is None:
                continue
            if isinstance(sent, dict) and sent.get("sha") == answer_sha(current[key]):
                decision = next(
                    (
                        d.get("decision")
                        for d in _loads(item.record_json).get("decisions") or []
                        if isinstance(d, dict) and d.get("cluster_key") == key
                    ),
                    None,
                )
                statuses[key] = "applied" if decision == "apply" else "still_needed"
            break
    return {"round": round, "claims": claims, "answers": current, "statuses": statuses}


def answer_statuses(session, panel):
    """unanswered | pending | applied | still_needed for every claim of the panel's round."""
    return state(session, panel)["statuses"]


def pending(session, panel, read=None):
    """{cluster_key: answer text} for each answer no finished pass has sent as it now reads."""
    read = read or state(session, panel)
    return {k: v for k, v in read["answers"].items() if read["statuses"].get(k) == "pending"}


def latest_pass(session, panel):
    passes = _passes(session, panel)
    return passes[0] if passes else None


def finalized_run_id(session, panel):
    """The panel's finalized draft: the latest completed pass's run, else the applied master
    revision, else the reviewed draft."""
    for item in _passes(session, panel, ("completed",)):
        if item.run_id:
            return item.run_id
    if panel.revision_status == "applied" and panel.selected_run_id:
        return panel.selected_run_id
    return panel.base_run_id


def _active_pass(session, proposal_id):
    return session.exec(
        select(ReviewAnswerPass).where(
            ReviewAnswerPass.proposal_id == proposal_id,
            ReviewAnswerPass.status.in_(ACTIVE_PASS),
        )
    ).first()


def blocker(session, panel, read=None):
    """Why an answer pass cannot start for this panel now, or None."""
    if panel.status not in service.TERMINAL:
        return PANEL_NOT_TERMINAL
    if not pending(session, panel, read):
        return NO_PENDING
    if _active_pass(session, panel.proposal_id):
        return PASS_ACTIVE
    latest = _latest_writer_run(session, panel.proposal_id)
    if not latest or latest.id != finalized_run_id(session, panel):
        return DRAFT_CHANGED
    return None


def start_pass(session, proposal_id, panel_id):
    """Queue one answer pass for the panel's pending answers and commit it. Raises LookupError
    for an unknown panel and ValueError (one of the messages above) when it cannot start."""
    panel = service.get_panel(session, proposal_id, panel_id)
    owner = str(uuid4())
    key = "start:" + str(proposal_id)
    if not store.acquire(session.get_bind(), key, owner, 30):
        raise ValueError("Another review is starting for this proposal")
    try:
        session.expire_all()
        read = state(session, panel)
        reason = blocker(session, panel, read)
        if reason:
            raise ValueError(reason)
        sent = pending(session, panel, read)
        item = ReviewAnswerPass(
            panel_id=panel.id,
            round_id=read["round"].id,
            proposal_id=proposal_id,
            base_run_id=finalized_run_id(session, panel),
            answers_json=canonical(
                {k: {"answer": v, "sha": answer_sha(v)} for k, v in sent.items()}
            ),
        )
        session.add(item)
        session.commit()
        session.refresh(item)
        return item
    finally:
        store.release(session.get_bind(), key, owner)


def refuse_edit_while_pass_runs(session, proposal_id):
    """Draft edits wait while an owner-answer pass is queued or running (its draft would be
    built on a stale base). Edits during a normal review stay allowed."""
    from app.services.engine_pricing import ConflictError

    if _active_pass(session, proposal_id):
        raise ConflictError(PASS_RUNNING_EDIT)


def summary(session, panel, owner_needed, read=None):
    """The status API's answers block."""
    read = read or state(session, panel)
    statuses = read["statuses"]
    last = latest_pass(session, panel)
    record = _loads(last.record_json) if last else {}
    return {
        "answered": sum(1 for s in statuses.values() if s != "unanswered"),
        "pending": sum(1 for s in statuses.values() if s == "pending"),
        "owner_needed": len(owner_needed),
        "can_apply": blocker(session, panel, read) is None,
        "last_pass": {
            "id": str(last.id),
            "status": last.status,
            "run_id": str(last.run_id) if last.run_id else None,
            "counts": record.get("counts"),
            "error": last.error,
        }
        if last
        else None,
    }

