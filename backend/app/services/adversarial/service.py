"""Panel lifecycle and read APIs. Workers own inference, never HTTP requests.

Every fresh draft gets one review round and one writer master revision; nothing is re-reviewed.
The export gate only waits while that one-time review is in progress."""

import json
from collections import defaultdict
from uuid import uuid4
from sqlmodel import select
from app.core import plan_features
from app.models import AgentRun, Proposal
from app.models.adversarial import (
    ReviewPanel,
    ReviewRound,
    ReviewJob,
    ReviewAttempt,
    ReviewFinding,
    ReviewCorrection,
    ReviewDispatch,
    ReviewAnswerPass,
)
from app.schemas.adversarial import PanelConfig
from app.services import hermes_client
from app.services.adversarial import store
from app.services.adversarial.packet import (
    attempt_citations,
    build_packet,
    canonical,
    digest,
)
from app.services.adversarial.transport import ADMISSION_ATTEMPT_ID, largest_request_size, user_message
from app.services.proposal_writer_service import _latest_writer_run, _loads_dict

# "redrafting" is a legacy status; the worker settles such a panel on its next pass.
ACTIVE = {"queued", "running", "revising", "redrafting"}
TERMINAL = {"completed", "failed", "cancelled", "needs_review"}
IN_PROGRESS = "Your answers are being put into the proposal. The file can be made when that is done, in a few minutes."


REVISION_ROLES = ("revision", "auditor")  # the master revision's writer and its commitment auditor


def revision_role_preflight(session) -> list[dict]:
    """The revision and auditor profiles' host attestation, for the review preflight. Not ready only when
    HERMES_REQUIRE_ATTESTATION is set and the profile is unattested (the same rule as the resolver). The profiles are
    resolved through the request's `session`."""
    from app.core.config import get_settings
    from app.services import llm_roles

    required = get_settings().hermes_require_attestation
    results = []
    for role in REVISION_ROLES:
        profile = llm_roles.profile_for(role, session=session)
        attested = hermes_client.manifest_profile(profile) is not None
        ready = attested or not required
        results.append(dict(role=role, profile=profile, attested=attested, ready=ready,
                            error=None if ready else hermes_client.unattested_message(profile, role)))
    return results


def is_revision_run(run) -> bool:
    """A master revision or an answer pass's draft: the panel's own output, never reviewed."""
    if not run:
        return False
    markers = _loads_dict(run.input_json)
    return bool(markers.get("master_revision_of") or markers.get("answers_pass_of"))


def _wrote_only_pricing(data) -> bool:
    """Whether a run changed nothing but Pricing: it was written again, or a person edited its text alone."""
    if data.get("edited_from_run_id"):
        fields = set(data.get("edit_fields") or [])
        return bool(fields) and fields <= {"pricing", "pricing_model"}
    return bool(data.get("regenerated_from_run_id")) and data.get("section_key") == "pricing"


def drafts_before_prices(session, run, max_depth=64):
    """The drafts `run` came from by changes of Pricing alone, the nearest first. Every other section reads the same in them."""
    from uuid import UUID

    for _ in range(max_depth):
        data = _loads_dict(run.input_json)
        if not _wrote_only_pricing(data):
            return
        try:
            parent = session.get(AgentRun, UUID(str(data.get("edited_from_run_id") or data.get("regenerated_from_run_id"))))
        except ValueError:
            return
        if parent is None or parent.proposal_id != run.proposal_id:
            return
        yield parent
        run = parent


def review_before_prices(session, run):
    """The finished review that still counts for `run`, a draft without one of its own: only Pricing was written since the
    draft it left, so what it says of every other section holds. None when anything else changed."""
    from app.services.adversarial.answers import finalized_run_id

    for draft in drafts_before_prices(session, run) if run is not None else ():
        panel, _ = panel_for_run(session, draft)
        if panel is not None:
            return panel if panel.status == "completed" and finalized_run_id(session, panel) == draft.id else None
    return None


def panel_for_run(session, run):
    """(panel, dispatch) for a writer run: its dispatch, the revision (or answer pass) run's own
    panel, or a panel started manually on it."""
    if not run:
        return None, None
    dispatch = session.get(ReviewDispatch, run.id)
    panel = session.get(ReviewPanel, dispatch.panel_id) if dispatch and dispatch.panel_id else None
    if not panel:
        try:
            from uuid import UUID

            panel_id = _loads_dict(run.input_json).get("adversarial_panel_id")
            candidate = session.get(ReviewPanel, UUID(str(panel_id))) if panel_id else None
        except (TypeError, ValueError):
            candidate = None
        if candidate and (
            run.id in {candidate.selected_run_id, candidate.base_run_id}
            or session.exec(
                select(ReviewAnswerPass.id).where(
                    ReviewAnswerPass.panel_id == candidate.id,
                    ReviewAnswerPass.run_id == run.id,
                )
            ).first()
        ):
            panel = candidate
    if not panel:
        panel = session.exec(
            select(ReviewPanel)
            .where(ReviewPanel.base_run_id == run.id)
            .order_by(ReviewPanel.created_at.desc())
        ).first()
    if panel and panel.proposal_id != run.proposal_id:
        panel = None
    return panel, dispatch


def start(session, proposal_id, request, expected_run_id=None):
    """Create the one-time review panel for the latest draft (one round, one master revision).

    expected_run_id is the automatic path. A manual start is allowed only when no panel is
    active and the latest draft is neither a master revision nor already linked to a panel.

    Bound to the proposal (staging plan 4): in runtime-gateway mode the review manifest that names each seat's
    expected model and the message cap is the proposal owner's runtime's, which an unbound call cannot read. The
    automatic dispatcher runs unbound; without this its seats kept the profiles.yaml models and the worker's
    effective-model check refused every attempt (phase 6, plan 16)."""
    from app.services import runtime_resolver

    with runtime_resolver.bind_proposal(proposal_id):
        return _start(session, proposal_id, request, expected_run_id)


def _start(session, proposal_id, request, expected_run_id=None):
    proposal = session.get(Proposal, proposal_id)
    if not proposal:
        raise ValueError("Proposal not found")
    if proposal.membership_id is not None:
        raise ValueError("Independent reviewer families are unavailable for private drafts")
    # The plan first: a workspace whose plan has no review is told so, and its configuration is not consulted. Then the
    # review configuration (its own, or the platform default by plan), which stays a condition of its own.
    plan_features.require(proposal.organization_id, plan_features.REVIEW)
    cfg = store.config(session, proposal.organization_id)
    if not cfg.enabled:
        raise ValueError(
            "Adversarial review is disabled. Validate reviewer routes and enable the dedicated panel configuration first."
        )
    latest = _latest_writer_run(session, proposal_id)
    if not latest or latest.status in {"running", "failed"}:
        raise ValueError("Generate a completed proposal draft first")
    owner = str(uuid4())
    key = "start:" + str(proposal_id)
    if not store.acquire(session.get_bind(), key, owner, 30):
        raise ValueError("Another review is starting for this proposal")
    try:
        session.expire_all()
        latest = _latest_writer_run(session, proposal_id)
        if not latest or latest.status in {"running", "failed"}:
            raise ValueError("Generate a completed proposal draft first")
        if expected_run_id and latest.id != expected_run_id:
            raise ValueError("Draft was superseded before review could start")
        dispatch = session.get(ReviewDispatch, latest.id)
        if expected_run_id and dispatch and dispatch.panel_id:
            return session.get(ReviewPanel, dispatch.panel_id)
        active = session.exec(
            select(ReviewPanel).where(
                ReviewPanel.proposal_id == proposal_id, ReviewPanel.status.in_(ACTIVE)
            )
        ).first()
        if active:
            raise ValueError("A review is already active for this proposal")
        if is_revision_run(latest):
            raise ValueError(
                "The latest draft is the finalized master revision; drafts are reviewed once and never re-reviewed."
            )
        linked = list(
            session.exec(
                select(ReviewPanel).where(ReviewPanel.base_run_id == latest.id)
            ).all()
        )
        if dispatch and dispatch.panel_id and all(p.id != dispatch.panel_id for p in linked):
            linked.append(session.get(ReviewPanel, dispatch.panel_id))
        # A draft whose earlier panel finished without a single valid review was never reviewed
        # (time budget, gateway or preflight failure), so its one-time review may start again.
        if any(p and not unreviewed(session, p) for p in linked):
            raise ValueError("This draft already had its one-time review")
        cfg.max_rounds = 1  # Legacy field; the worker always runs exactly one round.
        cfg.shots_per_role_model = request.shots_per_role_model
        packet = build_packet(
            session, proposal, json.loads(latest.output_json), str(latest.id)
        )
        cap, source = hermes_client.message_cap()
        # The exact user message the worker will send: the round packet (the panel run id and the attempt id
        # are both 36-character UUIDs) behind the review prefix.
        admitted = round_packet(packet, "0" * 36, 1)
        user_chars = len(user_message(ADMISSION_ATTEMPT_ID, admitted))
        if user_chars > cap:
            raise ValueError(
                f"Evidence packet is {user_chars:,} characters; the Hermes gateway passes at most {cap:,} "
                "characters per message whole and silently truncates the rest. Nothing was dispatched. "
                f"{hermes_client.MESSAGE_CAP_REMEDY} (cap source: {source})"
            )
        if len(canonical(packet).encode()) > cfg.max_packet_bytes:
            raise ValueError(
                "Evidence packet exceeds the configured capacity; nothing was truncated or dispatched"
            )
        # The transport's own measure for the largest seat (phase 10, D-17), not the worker's budget reservation
        # (reserve_size), which counted the packet's JSON once and admitted packets the transport then refused.
        if largest_request_size(admitted, cfg) > cfg.context_window_tokens:
            raise ValueError(
                "Complete evidence and output reservation exceed the configured reviewer context; nothing was truncated"
            )
        panel = ReviewPanel(
            proposal_id=proposal_id,
            base_run_id=latest.id,
            config_json=cfg.model_dump_json(),
            request_json=request.model_dump_json(),
            baseline_hash=packet["content_sha256"],
        )
        session.add(panel)
        session.flush()
        create_round(session, panel, json.loads(latest.output_json), packet, 1, cfg)
        if dispatch:
            dispatch.panel_id = panel.id
            dispatch.status = "dispatched"
            dispatch.error = None
            session.add(dispatch)
        session.commit()
        session.refresh(panel)
        return panel
    finally:
        store.release(session.get_bind(), key, owner)


def unreviewed(session, panel):
    """True for a settled panel in which no reviewer completed a valid review."""
    if panel.status not in TERMINAL:
        return False
    return not session.exec(
        select(ReviewJob)
        .join(ReviewRound)
        .where(ReviewRound.panel_id == panel.id, ReviewJob.status == "completed")
    ).first()


def round_packet(packet, panel_run_id, number):
    """The packet as the round stores it and the worker sends it: the panel run id and the round number added,
    and the packet digest recomputed over the result."""
    packet = dict(packet, panel_run_id=str(panel_run_id), round=number)
    packet.pop("packet_sha256", None)
    packet["packet_sha256"] = digest(packet)
    return packet


def create_round(session, panel, raw, packet, number, cfg):
    packet = round_packet(packet, panel.id, number)
    round = ReviewRound(
        panel_id=panel.id,
        number=number,
        revision_id=packet["proposal_revision_id"],
        packet_json=canonical(packet),
        packet_hash=packet["packet_sha256"],
        content_hash=packet["content_sha256"],
        draft_json=canonical(raw),
        expected_jobs=len(cfg.reviewers) * cfg.shots_per_role_model,
    )
    session.add(round)
    session.flush()
    # One round per draft (number 1, offset 0). The rotation only matters for legacy panels.
    offset = ((number - 1) * len({r.role for r in cfg.reviewers})) % len(cfg.reviewers)
    reviewers = cfg.reviewers[offset:] + cfg.reviewers[:offset]
    for position, reviewer in enumerate(reviewers):
        # Record the model the fresh manifest attests. A later attempt must come back as that model.
        expected_model = _attested_model(reviewer)
        for shot in range(1, cfg.shots_per_role_model + 1):
            session.add(
                ReviewJob(
                    round_id=round.id,
                    role=reviewer.role,
                    profile=reviewer.profile,
                    expected_model=expected_model,
                    shot=shot,
                    dispatch_order=position * cfg.shots_per_role_model + shot,
                )
            )
    session.flush()
    return round


def _attested_model(reviewer) -> str:
    """The fresh manifest model for this seat, or the model already recorded on the reviewer."""
    record = hermes_client.manifest_profile(reviewer.profile)
    model = record.get("model") if isinstance(record, dict) else None
    if isinstance(model, str) and model.strip():
        return model.strip()
    return reviewer.expected_model


def get_panel(session, proposal_id, panel_id):
    panel = session.get(ReviewPanel, panel_id)
    if not panel or panel.proposal_id != proposal_id:
        raise LookupError("Review not found")
    return panel


def detail(session, panel):
    from sqlalchemy import inspect as sa_inspect

    if sa_inspect(panel).expired_attributes:
        session.refresh(panel)  # model_dump() does not load expired columns.
    data = panel.model_dump(mode="json")
    data["config"] = json.loads(data.pop("config_json"))
    data.pop("request_json")
    data["options"] = review_options(panel)
    data["rounds"] = []
    # Per-finding citation checks (C1): totals over the panel's consolidated reports.
    data["citations"] = {
        "dropped_findings": 0,
        "corrected_locations": 0,
        "source_unverified": 0,
    }
    rounds = session.exec(
        select(ReviewRound)
        .where(ReviewRound.panel_id == panel.id)
        .order_by(ReviewRound.number)
    ).all()
    # One query per child table for the whole panel, grouped here: against a remote database every query is a round
    # trip, and a per-round, per-job or per-attempt query made the proposal page take seconds.
    round_ids = [r.id for r in rounds]
    corrections: dict = {}
    jobs_by_round: dict = defaultdict(list)
    attempts_by_job: dict = defaultdict(list)
    findings_by_round: dict = defaultdict(list)
    if round_ids:
        for c in session.exec(select(ReviewCorrection).where(ReviewCorrection.round_id.in_(round_ids))).all():
            corrections.setdefault(c.round_id, c)  # The first, as .first() per round returned.
        for j in session.exec(
            select(ReviewJob)
            .where(ReviewJob.round_id.in_(round_ids))
            .order_by(ReviewJob.profile, ReviewJob.shot)
        ).all():
            jobs_by_round[j.round_id].append(j)
        job_ids = [j.id for jobs in jobs_by_round.values() for j in jobs]
        if job_ids:
            for a in session.exec(
                select(ReviewAttempt)
                .where(ReviewAttempt.job_id.in_(job_ids))
                .order_by(ReviewAttempt.number)
            ).all():
                attempts_by_job[a.job_id].append(a)
        for f in session.exec(select(ReviewFinding).where(ReviewFinding.round_id.in_(round_ids))).all():
            findings_by_round[f.round_id].append(f)
    for r in rounds:
        row = r.model_dump(mode="json", exclude={"draft_json", "packet_json"})
        row["report"] = json.loads(row.pop("report_json"))
        _with_claims(r, row["report"])
        for key in data["citations"]:
            data["citations"][key] += row["report"].get(key) or 0
        correction = corrections.get(r.id)
        row["correction"] = (
            correction.model_dump(mode="json", exclude={"candidate_json"})
            if correction
            else None
        )
        row["jobs"] = []
        for j in jobs_by_round[r.id]:
            item = j.model_dump(mode="json")
            item["attempts"] = []
            item["citations"] = None  # The check of the attempt the job completed with.
            for a in attempts_by_job[j.id]:
                attempt = a.model_dump(
                    mode="json",
                    exclude={"raw_response", "metadata_json", "result_json"},
                )
                attempt["result"] = json.loads(a.result_json) if a.result_json else None
                attempt["citations"] = attempt_citations(a)
                if a.status == "completed" and attempt["citations"]:
                    item["citations"] = attempt["citations"]
                item["attempts"].append(attempt)
            row["jobs"].append(item)
        row["findings"] = [
            dict(
                f.model_dump(mode="json", exclude={"payload_json"}),
                **json.loads(f.payload_json),
            )
            for f in findings_by_round[r.id]
        ]
        data["rounds"].append(row)
    data["revision"] = revision_detail(session, panel)
    return data


def _with_claims(round, report):
    """A round consolidated before WS11 stores no claims: derive them on read (never stored), so
    the round view shows the claims the owner-needed list and the answers use."""
    from app.services.adversarial.dispatch import round_claims

    if not report or report.get("clusters") is not None:
        return
    claims = round_claims(round, report)
    if not claims and report.get("findings"):
        return  # Not derivable (logged): the view falls back to one claim per finding.
    report["clusters"] = claims
    report["cluster_count"] = len(claims)
    report["material_clusters"] = sum(1 for c in claims if c.get("material"))


def review_options(panel):
    options = json.loads(panel.request_json or "{}")
    try:
        cfg = PanelConfig.model_validate_json(panel.config_json)
        switch = cfg.master_revision
    except ValueError:
        switch = True
    requested = options.get("master_revision", options.get("auto_redraft", True))
    return {
        "shots_per_role_model": options.get("shots_per_role_model", 1),
        "master_revision": bool(switch and requested),
    }


def first_round(session, panel_id):
    return session.exec(
        select(ReviewRound)
        .where(ReviewRound.panel_id == panel_id)
        .order_by(ReviewRound.number)
    ).first()


def revision_detail(session, panel):
    """The master-revision block shown on the panel and used by the report."""
    from app.services.adversarial.revision import empty_counts, load_record

    round = first_round(session, panel.id)
    correction = (
        session.exec(
            select(ReviewCorrection).where(ReviewCorrection.round_id == round.id)
        ).first()
        if round
        else None
    )
    record = load_record(correction)
    decisions = _claim_decisions(round, record)
    error = correction.error if correction and correction.error else None
    if panel.revision_status == "failed" and not error:
        error = panel.error
    return {
        "status": panel.revision_status,
        "run_id": str(panel.selected_run_id)
        if panel.revision_status == "applied" and panel.selected_run_id
        else None,
        "summary": record.get("summary"),
        "model_used": record.get("model_used"),
        "counts": record.get("counts") or empty_counts(),
        "decisions": decisions,
        # Each finding's decision: a claim's decision for each of its members (master_revision/2),
        # or the finding's own decision (master_revision/1).
        "decisions_by_finding": {
            member: d for d in decisions for member in d.get("members") or []
        },
        "edits_applied": record.get("edits_applied", []),
        "edits_dropped": record.get("edits_dropped", []),
        # The writer's own sentences in the finalized draft: the owner reads them before sending.
        # Only an applied (saved) revision puts them in a draft.
        "authored_sentences": record.get("authored_sentences", [])
        if panel.revision_status == "applied"
        else [],
        # Round 6 (K4): the commitment auditor's result (flags removed before saving).
        "commitment_audit": record.get("commitment_audit"),
        "tokens_used": correction.tokens_used if correction else None,
        "tokens_estimated": bool(record.get("usage", {}).get("estimated")),
        # Long free text was cut to bounded excerpts / the prompt was still over its cap (None
        # when there is no master-revision record).
        "context_truncated": record.get("context_truncated"),
        "prompt_over_cap": record.get("prompt_over_cap"),
        "error": error,
    }


def _claim_decisions(round, record):
    """The record's decisions, each with cluster_key and members. A master_revision/1 record
    decided findings: each decision keeps its stable_key, is its own only member, and names the
    claim (derived from the round's report) that holds it."""
    from app.services.adversarial import clusters

    decisions = [dict(d) for d in record.get("decisions", [])]
    if record.get("schema_version") != "master_revision/1" or not decisions:
        return decisions
    try:
        report = json.loads(round.report_json or "{}")
        packet = json.loads(round.packet_json or "{}")
        claims = clusters.derive(report, packet) if isinstance(report, dict) else []
    except (TypeError, ValueError, AttributeError, KeyError):
        claims = []
    claim_of = {m: c["cluster_key"] for c in claims for m in c.get("members") or []}
    for d in decisions:
        d["cluster_key"] = claim_of.get(d.get("stable_key"))
        d["members"] = [d["stable_key"]] if d.get("stable_key") else []
    return decisions


def answers_running(session, proposal_id):
    """True while an owner-answer pass is queued or running: a person started it, it takes minutes, and it writes the
    draft from the answers and the prices it read. Prices, terms and files wait for that alone."""
    return bool(session.exec(
        select(ReviewAnswerPass.id).where(
            ReviewAnswerPass.proposal_id == proposal_id,
            ReviewAnswerPass.status.in_(("queued", "running")),
        )
    ).first())


def reviewed_drafts(session, latest):
    """The ids of the drafts whose review still speaks of `latest`: its own, and the ones it came from by changes of
    Pricing alone (a person saved prices while the review ran)."""
    return [latest.id, *(draft.id for draft in drafts_before_prices(session, latest))]


def running_panel(session, proposal_id, latest=None):
    """The one-time review that is queued or running for the newest draft, or for the draft it came from by changes of
    Pricing alone. A panel the owner cancelled does not count, even while the worker is still winding it down."""
    latest = latest or _latest_writer_run(session, proposal_id)
    if not latest:
        return None
    return session.exec(
        select(ReviewPanel).where(
            ReviewPanel.proposal_id == proposal_id,
            ReviewPanel.base_run_id.in_(reviewed_drafts(session, latest)),
            ReviewPanel.status.in_(ACTIVE),
            ReviewPanel.cancel_requested == False,  # noqa: E712
        )
    ).first()


def review_in_progress(session, proposal_id):
    """True only while the latest draft's one-time review, or an owner-answer pass for the
    proposal, is queued or running. A panel the owner cancelled never counts, even while
    the worker is still winding it down.

    This holds what the review reads and what follows the final text (the answers to the questions, the layout kit, the
    automatic cover). It does NOT hold prices, terms, a cover a person makes or picks, or an export (17-54): the
    master revision never writes Pricing, so it goes in with the prices as they are when it ends (worker.finish), and a
    file made meanwhile keeps the revision out until a person asks for it (worker.held_for_person)."""
    latest = _latest_writer_run(session, proposal_id)
    if not latest:
        return False
    if answers_running(session, proposal_id):
        return True
    if running_panel(session, proposal_id, latest):
        return True
    dispatch = session.get(ReviewDispatch, latest.id)
    if dispatch and dispatch.status == "queued" and not dispatch.panel_id:
        proposal = session.get(Proposal, proposal_id)
        if proposal is None:
            return False
        cfg = store.config(session, proposal.organization_id)
        from app.services.adversarial.dispatch import automatic_review_applies

        return automatic_review_applies(proposal, cfg)
    return False


def delivery_guard(session, proposal_id):
    """Export waits only while an owner-answer pass writes the draft. The automatic review never holds it (17-54): a file
    made while it runs is marked in the list of files, and the review's revision then waits for a press. No PASS
    requirement: a terminal, failed, blocked, disabled or never-requested review never blocks export either."""
    if answers_running(session, proposal_id):
        raise ValueError(IN_PROGRESS)
    return None


def review_spans(session, proposal_id) -> list[tuple]:
    """(from, until) for each review whose changes a file made in between does not have: from when the reviewed draft was
    written until the review ended (None while it still runs). A review that ended with nothing to change has none."""
    spans = []
    for panel in session.exec(select(ReviewPanel).where(ReviewPanel.proposal_id == proposal_id)).all():
        if panel.status in ACTIVE and not panel.cancel_requested:
            until = None
        elif panel.status == "completed" and panel.revision_status in ("held", "applied") and panel.completed_at:
            until = panel.completed_at
        else:
            continue
        base = session.get(AgentRun, panel.base_run_id)
        if base is not None:
            spans.append((base.created_at, until))
    return spans


def made_before_review_end(made_at, spans) -> bool:
    """Whether a file made at `made_at` was made while a review still ran that then had changes for the text."""
    naive = lambda moment: moment.replace(tzinfo=None) if moment is not None else None  # noqa: E731  SQLite reads them naive
    made = naive(made_at)
    return any(naive(start) <= made and (until is None or made < naive(until)) for start, until in spans)


def guard_proposal_delete(session, proposal_id) -> None:
    """Refuse a proposal delete while a worker is using its review evidence. The review rows themselves go with the
    proposal: the database cascades its delete (WS15)."""
    panels = session.exec(select(ReviewPanel.status).where(ReviewPanel.proposal_id == proposal_id)).all()
    if any(status in ACTIVE for status in panels):
        raise ValueError(
            "Cancel the active adversarial review before deleting this proposal"
        )
    passes = session.exec(select(ReviewAnswerPass.status).where(ReviewAnswerPass.proposal_id == proposal_id)).all()
    if any(status in {"queued", "running"} for status in passes):
        raise ValueError(
            "Wait for the owner-answer pass to finish before deleting this proposal"
        )
