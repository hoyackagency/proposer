"""Owner answers per claim and the queued answer pass (WS11 Task 5). No model call here: the
pass rows a worker would write are built by hand in the master_revision/2 record shape."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

import json
import re
from contextlib import contextmanager
from uuid import uuid4
import pytest
from sqlmodel import Session, select
from app.models import AgentRun
from app.models.adversarial import (
    ReviewAnswerPass,
    ReviewCorrection,
    ReviewDispatch,
    ReviewFinding,
    ReviewPanel,
    ReviewRound,
    now,
)
from app.schemas.adversarial import StartReview
from app.services import proposal_writer_service as pws
from app.services.adversarial import answers, service
from app.services.adversarial.dispatch import automatic_result
from app.services.adversarial.packet import canonical
from app.services.adversarial.revision import empty_counts
from test_adversarial import env  # noqa: F401


@pytest.fixture(autouse=True)
def worker_on(hermes_test_gateway):
    """The review worker runs answer passes; the suite switches it off, so these tests switch it
    back on (no worker thread starts: the HTTP client below never runs the app's lifespan)."""
    from app.core.config import get_settings

    get_settings().adversarial_worker_enabled = True


CLAIMS = [
    dict(cluster_key="c1", section="executive_summary", severity="high", reviewers=2,
         members=["a", "b"], material=True),
    dict(cluster_key="c2", section="scope_limitations", severity="medium", reviewers=1,
         members=["c"], material=False),
]


def finished_panel(s, pid, claims=CLAIMS):
    """A terminal panel whose round holds the claims, one finding row per member, and a
    master_revision/2 record that left every claim to the owner (no draft saved)."""
    panel = service.start(s, pid, StartReview())
    round_ = s.exec(select(ReviewRound).where(ReviewRound.panel_id == panel.id)).first()
    round_.report_json = canonical(dict(clusters=claims))
    round_.status = "completed"
    s.add(round_)
    for claim in claims:
        for key in claim["members"]:
            s.add(ReviewFinding(round_id=round_.id, stable_key=key,
                                payload_json=canonical(dict(category="support", provenance=[key]))))
    decisions = [
        dict(cluster_key=c["cluster_key"], members=c["members"], section=c["section"],
             severity=c["severity"], summary="s", rationale="Needs the owner.",
             decision="owner_needed", offer_basis=None, source="writer")
        for c in claims
    ]
    s.add(
        ReviewCorrection(
            round_id=round_.id,
            status="completed",
            correction_json=canonical(
                dict(schema_version="master_revision/2", decisions=decisions,
                     counts=dict(empty_counts(), owner_needed=len(claims)))
            ),
            completed_at=now(),
        )
    )
    panel.status = "completed"
    panel.revision_status = "no_applicable_changes"
    s.add(panel)
    s.commit()
    return panel


def derived_run(s, pid, **markers):
    """A saved writer run carrying review markers (never queued for review)."""
    base = s.exec(select(AgentRun).order_by(AgentRun.created_at)).first()
    run = AgentRun(
        proposal_id=pid,
        agent_name="proposal_writer",
        output_json=base.output_json,
        input_json=json.dumps({k: str(v) for k, v in markers.items()}),
        completed_at=now(),
    )
    s.add(run)
    s.commit()
    return run


def finished_pass(s, panel, status, decisions, run=None):
    """A pass row as Task 6 writes it: every pending answer sent, decisions per claim."""
    sent = answers.pending(s, panel)
    item = ReviewAnswerPass(
        panel_id=panel.id,
        round_id=service.first_round(s, panel.id).id,
        proposal_id=panel.proposal_id,
        base_run_id=answers.finalized_run_id(s, panel),
        status=status,
        answers_json=canonical(
            {k: {"answer": v, "sha": answers.answer_sha(v)} for k, v in sent.items()}
        ),
        record_json=canonical(
            dict(
                schema_version="master_revision/2",
                decisions=[dict(cluster_key=k, decision=d) for k, d in decisions.items()],
                counts=dict(applied=1),
            )
        ),
        run_id=run.id if run else None,
        completed_at=now(),
    )
    s.add(item)
    s.commit()
    return item


@contextmanager
def http(engine):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.db import get_session

    def sessions():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = sessions
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def rows(s, panel):
    round_ = service.first_round(s, panel.id)
    return {
        r.stable_key: r
        for r in s.exec(select(ReviewFinding).where(ReviewFinding.round_id == round_.id)).all()
    }


def test_cluster_answer_sets_and_clears_every_member(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid)
        result = answers.answer_cluster(s, panel, "c1", "  Six weeks, confirmed by Hoyack.  ")
        s.commit()
        assert result["members"] == 2 and result["cluster_key"] == "c1"
        found = rows(s, panel)
        assert {found[k].answer for k in ("a", "b")} == {"Six weeks, confirmed by Hoyack."}
        assert found["a"].answered_at and found["b"].answered_at and found["c"].answer is None
        assert answers.cluster_answers(s, service.first_round(s, panel.id)) == {
            "c1": "Six weeks, confirmed by Hoyack."
        }
        answers.answer_cluster(s, panel, "c1", "   ")
        s.commit()
        found = rows(s, panel)
        assert all(found[k].answer is None and found[k].answered_at is None for k in "ab")
        with pytest.raises(LookupError):
            answers.answer_cluster(s, panel, "nope", "text")
        panel_id = panel.id
    with http(engine) as client:
        base = f"/api/v1/proposals/{pid}/adversarial-reviews/{panel_id}"
        resp = client.post(f"{base}/clusters/c2/answer", json={"answer": "Yes."})
        assert resp.status_code == 200
        assert resp.json() == dict(
            recorded=True, cluster_key="c2", members=1, answer_status="pending"
        )
        cleared = client.post(f"{base}/clusters/c2/answer", json={"answer": ""})
        assert cleared.status_code == 200 and cleared.json()["answer_status"] == "unanswered"
        assert client.post(f"{base}/clusters/zz/answer", json={"answer": "x"}).status_code == 404
        assert client.post(f"{base}/clusters/c2/answer", json={"answer": "x" * 10001}).status_code == 422


def test_apply_requires_terminal_panel_pending_answers_and_no_active_pass(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid)
        panel.status = "running"
        s.add(panel)
        s.commit()
        with pytest.raises(ValueError, match="^" + answers.PANEL_NOT_TERMINAL + "$"):
            answers.start_pass(s, pid, panel.id)
        panel.status = "completed"
        s.add(panel)
        s.commit()
        with pytest.raises(ValueError, match="^" + answers.NO_PENDING + "$"):
            answers.start_pass(s, pid, panel.id)
        answers.answer_cluster(s, panel, "c1", "Six weeks.")
        s.commit()
        item = answers.start_pass(s, pid, panel.id)
        assert item.status == "queued" and item.base_run_id == panel.base_run_id
        assert item.round_id == service.first_round(s, panel.id).id
        assert json.loads(item.answers_json) == {
            "c1": {"answer": "Six weeks.", "sha": answers.answer_sha("Six weeks.")}
        }
        assert answers.latest_pass(s, panel).id == item.id
        with pytest.raises(ValueError, match="^" + answers.PASS_ACTIVE + "$"):
            answers.start_pass(s, pid, panel.id)
        assert automatic_result(s, pid)["answers"] == dict(
            answered=1,
            pending=1,
            owner_needed=2,
            owner_needed_answered=1,
            can_apply=False,
            last_pass=dict(id=str(item.id), status="queued", run_id=None, counts=None, error=None,
                           authored_sentences=[], authored_count=0),
        )
        item.status = "failed"
        item.error = "the writer call failed"
        s.add(item)
        s.commit()
        # A failed pass saved nothing, so its answers are still pending.
        assert automatic_result(s, pid)["answers"]["can_apply"] is True
        panel_id = panel.id
    with http(engine) as client:
        base = f"/api/v1/proposals/{pid}/adversarial-reviews/{panel_id}"
        resp = client.post(f"{base}/answers/apply")
        assert resp.status_code == 202 and resp.json()["status"] == "queued"
        again = client.post(f"{base}/answers/apply")
        assert again.status_code == 409 and again.json()["detail"] == answers.PASS_ACTIVE
        assert client.post(f"/api/v1/proposals/{pid}/adversarial-reviews/{uuid4()}/answers/apply").status_code == 404


def test_apply_refuses_when_the_owner_edited_after_review(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid)
        revision = derived_run(
            s, pid, adversarial_panel_id=panel.id, master_revision_of=panel.base_run_id
        )
        panel.selected_run_id = revision.id
        panel.revision_status = "applied"
        s.add(panel)
        s.commit()
        assert answers.finalized_run_id(s, panel) == revision.id
        answers.answer_cluster(s, panel, "c1", "Six weeks.")
        s.commit()
        assert automatic_result(s, pid)["answers"]["can_apply"] is True
        # The owner edits the finalized draft by hand: the answers no longer apply to it.
        pws.update_latest_proposal_draft(
            s, pid, pws.ProposalDraftUpdate(executive_summary="Owner edit.")
        )
        with pytest.raises(ValueError, match="^" + re.escape(answers.DRAFT_CHANGED) + "$"):
            answers.start_pass(s, pid, panel.id)
        status = automatic_result(s, pid, revision.id)
        assert status["answers"]["can_apply"] is False and not status["finalized_is_current"]
        assert s.exec(select(ReviewAnswerPass)).all() == []
        panel_id = panel.id
    with http(engine) as client:
        resp = client.post(f"/api/v1/proposals/{pid}/adversarial-reviews/{panel_id}/answers/apply")
        assert resp.status_code == 409 and resp.json()["detail"] == answers.DRAFT_CHANGED


def test_a_completed_pass_run_is_the_finalized_draft(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid)
        answers.answer_cluster(s, panel, "c1", "Six weeks.")
        s.commit()
        item = finished_pass(s, panel, "queued", {})
        run = derived_run(
            s, pid, answers_pass_of=item.id, adversarial_panel_id=panel.id,
            master_revision_of=panel.base_run_id,
        )
        item.status, item.run_id = "completed", run.id
        item.record_json = canonical(dict(decisions=[dict(cluster_key="c1", decision="apply")]))
        s.add(item)
        s.commit()
        assert answers.finalized_run_id(s, panel) == run.id
        status = automatic_result(s, pid)
        assert status["panel_id"] == str(panel.id) and status["writer_run_id"] == str(run.id)
        assert status["finalized_run_id"] == str(run.id) and status["finalized_is_current"]
        assert status["answers"]["last_pass"]["run_id"] == str(run.id)
        # A new answer applies on top of the pass's draft.
        answers.answer_cluster(s, panel, "c2", "Out of scope.")
        s.commit()
        assert answers.start_pass(s, pid, panel.id).base_run_id == run.id


def test_queued_pass_blocks_exports_and_edits(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid)
        assert service.delivery_guard(s, pid) is None
        answers.answer_cluster(s, panel, "c1", "Six weeks.")
        s.commit()
        item = answers.start_pass(s, pid, panel.id)
        assert service.review_in_progress(s, pid)
        runs = len(s.exec(select(AgentRun)).all())
        with http(engine) as client:
            base = f"/api/v1/proposals/{pid}"
            gate = client.post(f"{base}/documents/markdown")
            assert gate.status_code == 409 and gate.json()["detail"] == service.IN_PROGRESS
            edit = client.patch(f"{base}/agents/draft", json={"executive_summary": "Owner edit."})
            assert edit.status_code == 409 and edit.json()["detail"] == answers.PASS_RUNNING_EDIT
            regen = client.post(
                f"{base}/agents/draft/regenerate-section", json={"section_key": "executive_summary"}
            )
            assert regen.status_code == 409 and regen.json()["detail"] == answers.PASS_RUNNING_EDIT
        s.expire_all()
        assert len(s.exec(select(AgentRun)).all()) == runs  # nothing was saved
        with pytest.raises(ValueError, match=service.IN_PROGRESS):
            service.delivery_guard(s, pid)
        with pytest.raises(ValueError, match="answer pass"):
            service.guard_proposal_delete(s, pid)
        item.status = "running"
        s.add(item)
        s.commit()
        assert service.review_in_progress(s, pid)
        item.status = "no_changes"
        s.add(item)
        s.commit()
        assert service.delivery_guard(s, pid) is None
        # Once the pass finished, edits are allowed again.
        assert pws.update_latest_proposal_draft(
            s, pid, pws.ProposalDraftUpdate(executive_summary="Owner edit.")
        )
        panel_id = panel.id
    with Session(engine) as s:
        assert service.guard_proposal_delete(s, pid) is None  # the pass finished: the proposal may go
        s.delete(s.get(ReviewPanel, panel_id))  # the database cascades its rounds and passes (WS15)
        s.commit()
        assert s.exec(select(ReviewAnswerPass)).all() == [] and not s.get(ReviewPanel, panel_id)
        # Without a panel the answers block is empty, never missing.
        assert automatic_result(s, pid)["answers"] == dict(
            answered=0, pending=0, owner_needed=0, can_apply=False, last_pass=None
        )


def test_pass_run_is_never_queued_for_review(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid)
        answers.answer_cluster(s, panel, "c1", "Six weeks.")
        s.commit()
        item = finished_pass(s, panel, "queued", {})
        bare = derived_run(s, pid, answers_pass_of=item.id)
        assert s.get(ReviewDispatch, bare.id) is None
        assert pws._without_review_markers(json.loads(bare.input_json)) == {}
        run = derived_run(s, pid, answers_pass_of=item.id, adversarial_panel_id=panel.id)
        assert s.get(ReviewDispatch, run.id) is None
        # Not yet the pass's run: it does not belong to the panel.
        assert service.panel_for_run(s, run)[0] is None
        item.run_id = run.id
        s.add(item)
        s.commit()
        assert service.panel_for_run(s, run)[0].id == panel.id
        assert service.is_revision_run(run)
        with pytest.raises(ValueError, match="finalized master revision"):
            service.start(s, pid, StartReview())


def test_answer_status_transitions(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid)
        assert answers.answer_statuses(s, panel) == {"c1": "unanswered", "c2": "unanswered"}
        answers.answer_cluster(s, panel, "c1", "Six weeks.")
        answers.answer_cluster(s, panel, "c2", "We host it.")
        s.commit()
        assert answers.answer_statuses(s, panel) == {"c1": "pending", "c2": "pending"}
        assert answers.pending(s, panel) == {"c1": "Six weeks.", "c2": "We host it."}
        finished_pass(s, panel, "failed", {"c1": "apply", "c2": "apply"})
        assert answers.answer_statuses(s, panel) == {"c1": "pending", "c2": "pending"}
        finished_pass(s, panel, "no_changes", {"c1": "apply", "c2": "owner_needed"})
        assert answers.answer_statuses(s, panel) == {"c1": "applied", "c2": "still_needed"}
        assert answers.pending(s, panel) == {}
        owner_needed = {o["cluster_key"]: o for o in automatic_result(s, pid)["owner_needed"]}
        assert owner_needed["c1"]["answer_status"] == "applied"
        assert owner_needed["c2"]["answer_status"] == "still_needed"
        with pytest.raises(ValueError, match="^" + answers.NO_PENDING + "$"):
            answers.start_pass(s, pid, panel.id)
        # A changed answer is pending again; the unchanged one keeps its status.
        answers.answer_cluster(s, panel, "c2", "We host it on Hoyack's AWS account.")
        s.commit()
        assert answers.answer_statuses(s, panel) == {"c1": "applied", "c2": "pending"}
        later = finished_pass(s, panel, "completed", {"c2": "apply"})
        assert json.loads(later.answers_json).keys() == {"c2"}
        assert answers.answer_statuses(s, panel) == {"c1": "applied", "c2": "applied"}
        # Changing back to text an earlier pass sent is still new to the latest draft.
        answers.answer_cluster(s, panel, "c2", "We host it.")
        s.commit()
        assert answers.answer_statuses(s, panel)["c2"] == "pending"


def test_edits_during_a_normal_review_stay_allowed(env):
    engine, pid = env
    with Session(engine) as s:
        panel = service.start(s, pid, StartReview())
        assert panel.status == "queued" and service.review_in_progress(s, pid)
        assert pws.update_latest_proposal_draft(
            s, pid, pws.ProposalDraftUpdate(executive_summary="Owner edit.")
        )


def test_answers_are_recorded_only_on_a_finished_review(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid)
        panel.status = "revising"
        s.add(panel)
        s.commit()
        with pytest.raises(ValueError, match="^" + re.escape(answers.NOT_FINISHED) + "$"):
            answers.answer_cluster(s, panel, "c1", "Six weeks.")
        panel_id = panel.id
    with http(engine) as client:
        resp = client.post(
            f"/api/v1/proposals/{pid}/adversarial-reviews/{panel_id}/clusters/c1/answer",
            json={"answer": "Six weeks."},
        )
        assert resp.status_code == 409 and resp.json()["detail"] == answers.NOT_FINISHED
    with Session(engine) as s:
        assert all(r.answer is None for r in rows(s, s.get(ReviewPanel, panel_id)).values())


# ---------------------------------------------------------------- the answer pass (Task 6)

from app.models import LlmCall  # noqa: E402
from app.models.adversarial import ReviewLease  # noqa: E402
from app.schemas.adversarial import (  # noqa: E402
    CommitmentAudit,
    FindingDecision,
    OwnerAnswersRevision,
    PanelConfig,
    RevisionEdit,
)
from app.services import llm_ledger  # noqa: E402
from app.services.adversarial import revision as revision_module, store, worker  # noqa: E402
from test_ledger_clients import ledger_db  # noqa: E402,F401

LIMITS = ["Buyer supplies mailbox access."]
SUPPORT_ANSWER = "Hoyack supports every release for 30 days after each production release."
SUPPORT_ITEM = "Release support covers the 30 days after each production release."
PASS_CLAIMS = [
    dict(cluster_key="c1", section="Executive Summary", editable=True, severity="high",
         reviewers=2, members=["5e1f0a9d", "77c2b4e1"], material=True, quote="We guarantee flawless delivery.",
         explanation="The delivery promise is unsupported.", fixes=["State the acceptance basis."],
         owner_evidence_required=False),
    dict(cluster_key="c2", section="Scope Limitations (Phase 1)", editable=True,
         severity="medium", reviewers=1, members=["9b03d6aa"], material=False,
         quote="Buyer supplies mailbox access.", explanation="Release support is undefined.",
         fixes=["Say how long release support lasts."], owner_evidence_required=True),
]


def answered(s, pid, **texts):
    """A finished panel on PASS_CLAIMS with the given answers, and its queued pass."""
    panel = finished_panel(s, pid, PASS_CLAIMS)
    for key, text in texts.items():
        answers.answer_cluster(s, panel, key, text)
    s.commit()
    item = answers.start_pass(s, pid, panel.id)
    s.refresh(panel)
    s.expunge(item)  # read after the session: detached copies keep their loaded values
    return panel, item


def scripted(edits=(), decide=None, seen=None, before=None):
    """The answer pass's writer seam: edits (section, content, cluster_keys) and decisions
    {cluster_key: decision} (default: apply every sent claim)."""

    def writer(prepared):
        if seen is not None:
            seen.append(prepared)
        if before:
            before(prepared)
        keys = [c["cluster_key"] for c in prepared.findings]
        chosen = decide or {k: "apply" for k in keys}
        return OwnerAnswersRevision(
            decisions=[
                FindingDecision(cluster_key=k, decision=d, rationale="From the owner's answer.")
                for k, d in chosen.items()
            ],
            edits=[RevisionEdit(section=a, content=b, cluster_keys=c) for a, b, c in edits],
            summary="Applied the owner's answers.",
        )

    return writer


def auditor(seen=None, tokens=None):
    def audit(prepared, request):
        if seen is not None:
            seen.append(request.prompt)
        if tokens is not None:
            record_row(tokens)
        return CommitmentAudit(
            verdicts=[
                {"id": i, "commitment": False, "reason": "scripted"}
                for i in revision_module.audit_ids(request.prompt)
            ]
            + [
                {"id": i, "removes_protection": False, "reason": "scripted"}
                for i in revision_module.audit_removed_ids(request.prompt)
            ]
        )

    return audit


def record_row(total):
    """One ledger row, attributed by whoever called (the worker's thread attribution)."""
    handle = llm_ledger.open_call(profile="proposal-writer", requested_model="hermes-agent", request_chars=1)
    handle.http_status, handle.usage = 200, {"total_tokens": total}
    llm_ledger.close_call(handle, outcome="ok")


def writer_runs(s):
    return list(
        s.exec(
            select(AgentRun)
            .where(AgentRun.agent_name == "proposal_writer")
            .order_by(AgentRun.created_at)
        ).all()
    )


def settled(engine, pass_id):
    with Session(engine) as s:
        return s.get(ReviewAnswerPass, pass_id)


def test_pass_applies_an_answer_and_saves_the_finalized_draft(env):
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
        # A cancelled-but-finished review still takes its pass: the pass has no Cancel.
        panel.cancel_requested = True
        s.add(panel)
        s.commit()
        s.refresh(panel)
        runs = len(writer_runs(s))
        reserved = panel.reserved_tokens
    seen = []
    write = scripted([("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])], seen=seen)
    worker.process_passes(engine, writer=write, auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "completed" and done.error is None and done.run_id
    assert done.started_at and done.completed_at
    prepared = seen[0]
    assert revision_module.ANSWERS_LABEL in prepared.prompt and SUPPORT_ANSWER in prepared.prompt
    sent = json.loads(prepared.prompt.rsplit("\n", 1)[-1])
    assert [(c["cluster_key"], c["owner_answer"], c["owner_evidence_required"]) for c in sent] == [
        ("c2", SUPPORT_ANSWER, False)
    ]
    record = json.loads(done.record_json)
    assert record["schema_version"] == "master_revision/2" and record["kind"] == "owner_answers"
    assert [(d["cluster_key"], d["decision"]) for d in record["decisions"]] == [("c2", "apply")]
    assert record["base_run_id"] == str(item.base_run_id) and record["changed"] is True
    with Session(engine) as s:
        runs_now = writer_runs(s)
        assert len(runs_now) == runs + 1
        run = runs_now[-1]
        assert run.id == done.run_id == pws._latest_writer_run(s, pid).id
        assert json.loads(run.output_json)["scope_limitations"] == LIMITS + [SUPPORT_ITEM]
        markers = json.loads(run.input_json)
        assert markers["answers_pass_of"] == str(item.id)
        assert markers["review_round"] == 1  # the round it answers, as on the master revision's run
        assert markers["adversarial_panel_id"] == str(panel.id)
        assert markers["master_revision_of"] == str(panel.base_run_id)
        assert markers["revision"]["applied"] == 1
        assert s.get(ReviewDispatch, run.id) is None  # never queued for another review
        status = automatic_result(s, pid)
        assert status["finalized_run_id"] == str(run.id) and status["finalized_is_current"]
        assert answers.answer_statuses(s, s.get(ReviewPanel, panel.id))["c2"] == "applied"
        assert status["answers"]["last_pass"]["status"] == "completed"
        assert s.get(ReviewLease, answers.lease_key(pid)) is None  # the lease is released
        # Ruling N: the review's reservations are never touched by a pass.
        assert s.get(ReviewPanel, panel.id).reserved_tokens == reserved


def test_without_the_answer_the_same_edit_is_dropped(env):
    """Control for the widening: the master revision's guards refuse the answer's figure."""
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)
        prepared = revision_module.prepare_answers(s, item)
    prepared.owner_answers = {}
    edit = OwnerAnswersRevision(
        edits=[RevisionEdit(section="scope_limitations", content=LIMITS + [SUPPORT_ITEM],
                            cluster_keys=["c2"])],
        summary="s",
    )
    screened = revision_module.screen(prepared, edit)
    assert not screened.applied
    assert screened.dropped[0]["reason"].startswith(revision_module.FIGURE_REASON)


def test_answer_license_is_per_addressed_cluster(env):
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(
            s, pid, c1=SUPPORT_ANSWER, c2="Release support is described in the statement of work."
        )
    write = scripted(
        [("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])],
        decide={"c1": "owner_needed", "c2": "apply"},
    )
    worker.process_passes(engine, writer=write, auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "no_changes" and done.run_id is None
    record = json.loads(done.record_json)
    decided = {d["cluster_key"]: d for d in record["decisions"]}
    assert decided["c2"]["decision"] == "owner_needed" and decided["c2"]["source"] == "edit_dropped"
    assert record["edits_dropped"][0]["reason"].startswith(revision_module.FIGURE_REASON)
    with Session(engine) as s:
        assert answers.answer_statuses(s, s.get(ReviewPanel, panel.id)) == {
            "c1": "still_needed", "c2": "still_needed"
        }
    # The unit rule: only the answers of the addressed claims license, and only when every
    # addressed claim was answered.
    original = revision_module.original_text(json.loads(_base_output(engine, item)))
    by_key = {"c1": SUPPORT_ANSWER, "c2": "No figures here."}
    figures = lambda lic: revision_module.figure_problems(SUPPORT_ITEM, lic)[1]  # noqa: E731
    assert figures(original) == ["30 day"]
    assert figures(revision_module.owner_answer_license(original, by_key, ["c1"])) == []
    assert figures(revision_module.owner_answer_license(original, by_key, ["c2"])) == ["30 day"]
    assert figures(revision_module.owner_answer_license(original, by_key, ["c1", "zz"])) == ["30 day"]
    assert revision_module.owner_answer_license(original, by_key, []) is original
    # A copy: the draft's own licence is untouched for the other edits.
    assert ("30", "day") not in original.quantities


def _base_output(engine, item):
    with Session(engine) as s:
        return s.get(AgentRun, item.base_run_id).output_json


def test_answers_never_license_money_or_percent(env):
    engine, pid = env
    money = "Support costs $500 per release and covers 10% of the build hours."
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=money)
        original = revision_module.original_text(json.loads(_base_output(engine, item)))
    licensed = revision_module.owner_answer_license(original, {"c2": money}, ["c2"])
    assert licensed.money == original.money
    assert revision_module.figure_problems("Support covers 10% of the build hours.", licensed)[1]
    assert revision_module.figure_problems("Support costs $500 per release.", licensed)[1]
    write = scripted([("scope_limitations", LIMITS + ["Support covers 10% of the build hours."], ["c2"])])
    worker.process_passes(engine, writer=write, auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "no_changes"
    with Session(engine) as s:
        assert answers.answer_statuses(s, s.get(ReviewPanel, panel.id))["c2"] == "still_needed"


def test_auditor_sees_owner_answers_as_offer(env):
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)
    prompts = []
    write = scripted([("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])])
    worker.process_passes(engine, writer=write, auditor=auditor(prompts))
    assert settled(engine, item.id).status == "completed"
    (prompt,) = prompts
    offer = re.search(r"<<<BEGIN (DATA-[0-9a-f]+) HOYACK OFFER>>>\n(.*?)\n<<<END \1 HOYACK OFFER>>>",
                      prompt, re.DOTALL).group(2)
    heading = "OWNER'S ANSWERS (statements by Hoyack's owner; they extend what Hoyack offers):"
    assert revision_module.OWNER_ANSWERS_HEADING == heading
    assert offer.endswith(heading + "\n- [Scope Limitations (Phase 1)] " + SUPPORT_ANSWER)
    # The master revision's auditor prompt is unchanged: no answers block.
    raw = json.loads(_base_output(engine, item))
    assert heading not in revision_module.audit_prompt(raw, raw, [], "offer")


def test_pass_with_no_changes_saves_no_draft(env):
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
        runs = len(writer_runs(s))
    audits = []
    worker.process_passes(
        engine, writer=scripted(decide={"c2": "owner_needed"}), auditor=auditor(audits)
    )
    done = settled(engine, item.id)
    assert done.status == "no_changes" and done.run_id is None and done.error is None
    assert audits == []  # nothing authored: no auditor call
    record = json.loads(done.record_json)
    assert record["kind"] == "owner_answers" and record["changed"] is False
    with Session(engine) as s:
        assert len(writer_runs(s)) == runs
        status = automatic_result(s, pid)
        assert status["finalized_run_id"] == str(panel.base_run_id)
        assert answers.answer_statuses(s, s.get(ReviewPanel, panel.id))["c2"] == "still_needed"


def test_failed_pass_saves_nothing_and_answers_stay_pending(env):
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
        runs = len(writer_runs(s))

    def broken(prepared):
        raise RuntimeError("gateway down")

    worker.process_passes(engine, writer=broken, auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "failed" and done.run_id is None
    assert done.error == "Answer pass failed: the writer call failed (RuntimeError: gateway down)."
    with Session(engine) as s:
        assert len(writer_runs(s)) == runs
        assert answers.answer_statuses(s, s.get(ReviewPanel, panel.id))["c2"] == "pending"
        assert automatic_result(s, pid)["answers"]["can_apply"] is True
        assert automatic_result(s, pid)["answers"]["last_pass"]["error"] == done.error


def full_rewrite(engine, pid):
    """A new writer draft (write-proposal) saved while the pass is queued or running."""
    with Session(engine) as s:
        base = pws._latest_writer_run(s, pid)
        s.add(AgentRun(proposal_id=pid, agent_name="proposal_writer", output_json=base.output_json,
                       input_json="{}", completed_at=now()))
        s.commit()


def test_pass_fails_when_the_draft_changed_before_it_ran(env):
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)
    full_rewrite(engine, pid)
    calls = []
    worker.process_passes(engine, writer=scripted(seen=calls), auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "failed" and done.error == answers.DRAFT_CHANGED
    assert calls == []  # no model call


def test_pass_saves_nothing_when_the_draft_changed_during_the_call(env):
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
        runs = len(writer_runs(s))
    write = scripted(
        [("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])],
        before=lambda prepared: full_rewrite(engine, pid),
    )
    worker.process_passes(engine, writer=write, auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "failed" and done.error == answers.DRAFT_CHANGED and done.run_id is None
    with Session(engine) as s:
        assert len(writer_runs(s)) == runs + 1  # only the rewrite
        assert answers.answer_statuses(s, s.get(ReviewPanel, panel.id))["c2"] == "pending"


def test_pass_calls_are_ledgered_as_review_answers(env, ledger_db):
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
    # The master revision's own audit row, before the pass started, is not the pass's.
    with llm_ledger.attribution("review.audit", proposal_id=pid, panel_id=panel.id):
        record_row(999)

    def write(prepared):
        record_row(300)
        return scripted([("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])])(prepared)

    worker.process_passes(engine, writer=write, auditor=auditor(tokens=50))
    done = settled(engine, item.id)
    assert done.status == "completed"
    with Session(ledger_db) as s:
        rows = {r.caller: r for r in s.exec(select(LlmCall)).all() if r.total_tokens != 999}
    assert set(rows) == {"review.answers", "review.audit"}
    for row in rows.values():
        assert row.proposal_id == pid and row.panel_id == panel.id and row.attempt_id is None
    assert done.tokens_used == 350
    assert json.loads(done.record_json)["usage"] == {
        "tokens": 350, "estimated": False, "method": "gateway_usage"
    }


def test_unmeasured_pass_usage_keeps_the_estimate(env, ledger_db):
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)
    worker.process_passes(
        engine, writer=scripted([("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])]),
        auditor=auditor(),
    )
    usage = json.loads(settled(engine, item.id).record_json)["usage"]
    assert usage["estimated"] is True and usage["method"] == "utf8_bytes_div_4" and usage["note"]


def test_interrupted_pass_is_settled_failed(env):
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
        panel_id = panel.id
        row = s.get(ReviewAnswerPass, item.id)
        row.status, row.started_at = "running", now()
        s.add(row)
        s.commit()
    # A live worker still holds the lease: the pass is left alone.
    assert store.acquire(engine, answers.lease_key(pid), "live-worker", 60)
    worker.process_passes(engine, writer=scripted(), auditor=auditor())
    assert settled(engine, item.id).status == "running"
    # Its worker died: the lease expired.
    with Session(engine) as s:
        lease = s.get(ReviewLease, answers.lease_key(pid))
        lease.expires_at = 0
        s.add(lease)
        s.commit()
    calls = []
    worker.process_passes(engine, writer=scripted(seen=calls), auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "failed" and done.error == "Answer pass interrupted; apply the answers again."
    assert calls == [] and done.completed_at
    with Session(engine) as s:
        assert answers.answer_statuses(s, s.get(ReviewPanel, panel_id))["c2"] == "pending"
        assert not service.review_in_progress(s, pid)
        assert automatic_result(s, pid)["answers"]["can_apply"] is True


def test_pass_budget_is_bounded_per_pass(env):
    """Ruling N: a pass is refused only when its own reservation exceeds the review's token budget;
    it never adds to the review's reserved tokens."""
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
        row = s.get(ReviewPanel, panel.id)
        row.config_json = PanelConfig.model_validate_json(row.config_json).model_copy(
            update={"token_budget": 1000}
        ).model_dump_json()
        s.add(row)
        s.commit()
    calls = []
    worker.process_passes(engine, writer=scripted(seen=calls), auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "failed" and calls == []
    assert done.error == "Answer pass failed: the pass is larger than the review's token budget."


def test_pass_answer_schema_sizes_its_reservation(env):
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)
        prepared = revision_module.prepare_answers(s, item)
    assert prepared.output_schema is OwnerAnswersRevision
    schema = canonical(OwnerAnswersRevision.model_json_schema())
    assert prepared.reserve_tokens == (
        prepared.prompt_bytes + len(schema) + len(canonical(prepared.raw).encode()) + 1000
    )


def test_claims_over_the_prompt_cap_stay_pending(env):
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c1="The acceptance basis is the pilot test plan.",
                               c2=SUPPORT_ANSWER)
        # Most severe first, the first always: a tiny cap sends c1 (high) only.
        assert list(revision_module.prepare_answers(s, item, cap=1).owner_answers) == ["c1"]
    original = revision_module.PROMPT_CAP_BYTES
    revision_module.PROMPT_CAP_BYTES = 1
    try:
        seen = []
        worker.process_passes(engine, writer=scripted(decide={"c1": "owner_needed"}, seen=seen),
                              auditor=auditor())
    finally:
        revision_module.PROMPT_CAP_BYTES = original
    assert [c["cluster_key"] for c in seen[0].findings] == ["c1"]
    done = settled(engine, item.id)
    assert done.status == "no_changes" and json.loads(done.answers_json).keys() == {"c1"}
    with Session(engine) as s:
        assert answers.answer_statuses(s, s.get(ReviewPanel, panel.id)) == {
            "c1": "still_needed", "c2": "pending"
        }


def test_answer_money_spans_license_nothing():
    """Minor 3: the numbers of a money or percent figure in an answer are never licensed, as a
    bare number or with a unit; the answer's other figures still are."""
    answer = "Support costs $500 per release, five hundred dollars a site, 10 percent of 20 releases."
    lic = revision_module.owner_answer_license(revision_module.OriginalText(), {"c": answer}, ["c"])
    assert "500" not in lic.numbers and ("500", "release") not in lic.quantities
    assert "10" not in lic.numbers and ("20", "release") in lic.quantities
    assert revision_module._without_money("Costs $500 per release.").split() == ["Costs", "per", "release."]


def test_internal_error_after_the_writer_is_labelled(env, monkeypatch):
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)

    def broken(*args):
        raise RuntimeError("bug")

    monkeypatch.setattr(revision_module, "conclude", broken)
    worker.process_passes(engine, writer=scripted([("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])]),
                          auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "failed" and done.run_id is None
    assert done.error == "Answer pass failed: an internal error."


# ---------------------------------------------------------------- final review fixes


def test_pass_wording_is_reported_and_counted(env):
    """Finding 2a/2b: the pass's new wording counts in authored_count, is listed on last_pass and
    in the report's own pass section, and the report's finalized draft is the pass's run."""
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
        panel_id = panel.id
    write = scripted([("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])])
    worker.process_passes(engine, writer=write, auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "completed"
    wording = [{"section": "scope_limitations", "sentence": SUPPORT_ITEM}]
    with Session(engine) as s:
        status = automatic_result(s, pid)
        # The master revision saved nothing (no_applicable_changes): the pass's one sentence.
        assert status["authored_count"] == 1
        last = status["answers"]["last_pass"]
        assert last["authored_sentences"] == wording and last["authored_count"] == 1
    with http(engine) as client:
        report = client.get(f"/api/v1/proposals/{pid}/adversarial-reviews/{panel_id}/report").text
    assert f"Finalized draft: {done.run_id}" in report
    section = report.split("## Owner-answer pass 1", 1)[1]
    assert "Status: completed" in section and f"Pass run: {done.run_id}" in section
    assert "Decisions: 1 applied, 0 declined outside the offer, 0 still owner-needed" in section
    assert "### Applied" in section and "From the owner's answer." in section
    assert "### New wording to check before sending" in section
    assert f"- scope_limitations: {SUPPORT_ITEM}" in section
    assert "Commitment auditor: 0 of 1 new sentences flagged and removed before saving." in section


def test_failed_pass_is_reported_with_its_error(env):
    engine, pid = env
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
        panel_id, base = panel.id, panel.base_run_id

    def broken(prepared):
        raise RuntimeError("gateway down")

    worker.process_passes(engine, writer=broken, auditor=auditor())
    with Session(engine) as s:
        last = automatic_result(s, pid)["answers"]["last_pass"]
        assert last["status"] == "failed" and last["authored_sentences"] == []
    with http(engine) as client:
        report = client.get(f"/api/v1/proposals/{pid}/adversarial-reviews/{panel_id}/report").text
    assert f"Finalized draft: {base}" in report
    section = report.split("## Owner-answer pass 1", 1)[1]
    assert "Status: failed" in section and "Pass run: none (no draft saved)" in section
    assert "Error: Answer pass failed: the writer call failed (RuntimeError: gateway down)." in section


def test_pass_drops_edits_that_address_no_answered_claim(env):
    """Finding 2d: an answer pass edits only for answered claims; an edit naming no claim, or only
    an unanswered one, is dropped with its reason, and the answered edit still applies."""
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)
    summary = "A fresh executive summary that nobody asked the pass to write."
    write = scripted(
        [
            ("executive_summary", summary, []),
            ("overview", "An unanswered claim's new overview.", ["c1"]),
            ("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"]),
        ],
        decide={"c2": "apply"},
    )
    worker.process_passes(engine, writer=write, auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "completed"
    record = json.loads(done.record_json)
    assert record["edits_applied"] == [{"section": "scope_limitations", "cluster_keys": ["c2"]}]
    assert [(e["section"], e["reason"], e["cluster_keys"]) for e in record["edits_dropped"]] == [
        ("executive_summary", revision_module.UNANSWERED_EDIT, []),
        ("overview", revision_module.UNANSWERED_EDIT, []),
    ]
    with Session(engine) as s:
        output = json.loads(s.get(AgentRun, done.run_id).output_json)
        assert summary not in json.dumps(output)


def test_pass_with_only_unrelated_edits_saves_nothing(env):
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)
        runs = len(writer_runs(s))
    write = scripted([("executive_summary", "Unrelated new summary.", [])])
    worker.process_passes(engine, writer=write, auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "no_changes" and done.run_id is None
    record = json.loads(done.record_json)
    assert record["edits_dropped"][0]["reason"] == revision_module.UNANSWERED_EDIT
    with Session(engine) as s:
        assert len(writer_runs(s)) == runs


def test_apply_is_refused_while_the_review_worker_is_off(env):
    """Finding 3: with the review worker off a queued pass would never start, so none is queued."""
    from app.core.config import get_settings

    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid, PASS_CLAIMS)
        answers.answer_cluster(s, panel, "c2", SUPPORT_ANSWER)
        s.commit()
        get_settings().adversarial_worker_enabled = False
        with pytest.raises(ValueError, match="^" + re.escape(answers.WORKER_OFF) + "$"):
            answers.start_pass(s, pid, panel.id)
        assert automatic_result(s, pid)["answers"]["can_apply"] is False
        assert answers.latest_pass(s, panel) is None
        panel_id = panel.id
    with http(engine) as client:
        resp = client.post(f"/api/v1/proposals/{pid}/adversarial-reviews/{panel_id}/answers/apply")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Automatic review processing is off; answer passes cannot run."


def _age(engine, pass_id, seconds):
    from datetime import timedelta

    with Session(engine) as s:
        row = s.get(ReviewAnswerPass, pass_id)
        row.created_at = now() - timedelta(seconds=seconds)
        s.add(row)
        s.commit()


def test_queued_pass_expires_after_thirty_minutes(env):
    """Finding 3: a pass still queued 30 minutes after it was queued fails as expired; nothing is
    called or saved and its answers stay pending. A younger one runs."""
    engine, pid = env
    assert answers.QUEUED_PASS_EXPIRY_SECONDS == 1800
    with Session(engine) as s:
        panel, item = answered(s, pid, c2=SUPPORT_ANSWER)
        panel_id = panel.id
        runs = len(writer_runs(s))
    _age(engine, item.id, answers.QUEUED_PASS_EXPIRY_SECONDS - 60)
    # Its proposal's lease is held (a worker is taking it): left alone.
    assert store.acquire(engine, answers.lease_key(pid), "busy-worker", 60)
    answers.settle_expired(engine, max_age=0)
    assert settled(engine, item.id).status == "queued"
    store.release(engine, answers.lease_key(pid), "busy-worker")
    _age(engine, item.id, answers.QUEUED_PASS_EXPIRY_SECONDS + 1)
    calls = []
    worker.process_passes(engine, writer=scripted(seen=calls), auditor=auditor())
    done = settled(engine, item.id)
    assert done.status == "failed" and done.completed_at and done.run_id is None
    assert done.error == "Answer pass expired before it started; apply the answers again."
    assert calls == []
    with Session(engine) as s:
        assert len(writer_runs(s)) == runs
        assert answers.answer_statuses(s, s.get(ReviewPanel, panel_id))["c2"] == "pending"
        assert not service.review_in_progress(s, pid)
        assert automatic_result(s, pid)["answers"]["can_apply"] is True


def test_young_queued_pass_is_not_expired(env):
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)
    _age(engine, item.id, answers.QUEUED_PASS_EXPIRY_SECONDS - 60)
    calls = []
    worker.process_passes(
        engine, writer=scripted([("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])], seen=calls),
        auditor=auditor(),
    )
    assert settled(engine, item.id).status == "completed" and len(calls) == 1


def test_pass_with_no_answered_claim_left_calls_no_writer(env):
    """Finding 4: when none of the sent answers names a claim of the round any more, the pass
    settles no_changes before any writer call and consumes nothing."""
    engine, pid = env
    with Session(engine) as s:
        _, item = answered(s, pid, c2=SUPPORT_ANSWER)
        round_ = s.get(ReviewRound, item.round_id)
        round_.report_json = canonical(dict(clusters=[PASS_CLAIMS[0]]))
        s.add(round_)
        s.commit()
        runs = len(writer_runs(s))
    calls = []
    worker.process_passes(engine, writer=scripted(seen=calls), auditor=auditor())
    done = settled(engine, item.id)
    assert calls == []
    assert done.status == "no_changes" and done.run_id is None and done.error is None
    assert json.loads(done.answers_json) == {} and done.tokens_used == 0
    record = json.loads(done.record_json)
    assert record["kind"] == "owner_answers" and record["decisions"] == [] and record["changed"] is False
    with Session(engine) as s:
        assert len(writer_runs(s)) == runs


def test_round_view_derives_claims_for_an_old_report(env):
    """Finding 5: a round consolidated before WS11 has no stored claims; the panel detail derives
    them on read (not stored), so the round view lists the claims owner_needed names."""
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid, [])
        round_ = service.first_round(s, panel.id)
        findings = [
            dict(stable_key=k, severity="high", category="support", proposal_location="proposal:line 3",
                 proposal_quote="We guarantee flawless delivery.", explanation="Unsupported promise.",
                 required_fix="State the basis.", provenance=[k])
            for k in ("f1", "f2")
        ] + [
            dict(stable_key="f3", severity="low", category="clarity", proposal_location="proposal:line 9",
                 proposal_quote="Release cadence is weekly for every client site.", explanation="Vague cadence.",
                 required_fix="Name the cadence.", provenance=["f3"])
        ]
        stored = canonical(dict(findings=findings, summary="old"))
        round_.report_json = stored
        s.add(round_)
        for f in findings:
            s.add(ReviewFinding(round_id=round_.id, stable_key=f["stable_key"], payload_json="{}"))
        from app.services.adversarial.dispatch import round_claims

        claims = round_claims(round_)
        assert len(claims) == 2
        correction = s.exec(select(ReviewCorrection).where(ReviewCorrection.round_id == round_.id)).first()
        correction.correction_json = canonical(
            dict(
                schema_version="master_revision/2",
                counts=dict(empty_counts(), owner_needed=len(claims)),
                decisions=[
                    dict(cluster_key=c["cluster_key"], members=c["members"], section=c["section"],
                         severity=c["severity"], summary="s", rationale="r", decision="owner_needed",
                         offer_basis=None, source="writer")
                    for c in claims
                ],
            )
        )
        s.add(correction)
        s.commit()
        report = service.detail(s, panel)["rounds"][0]["report"]
        assert [c["cluster_key"] for c in report["clusters"]] == [c["cluster_key"] for c in claims]
        assert report["cluster_count"] == 2 and report["material_clusters"] == 1
        owner = automatic_result(s, pid)["owner_needed"]
        assert sorted(o["cluster_key"] for o in owner) == sorted(c["cluster_key"] for c in report["clusters"])
        assert s.get(ReviewRound, round_.id).report_json == stored  # derived on read, never stored


def repriced(s, pid, pricing="New prices."):
    """The newest draft with its Pricing written again, as saving the price table does."""
    newest = pws._latest_writer_run(s, pid)
    run = AgentRun(proposal_id=pid, agent_name="proposal_writer", status="section-regenerated", completed_at=now(),
                   output_json=canonical({**json.loads(newest.output_json), "pricing": pricing}),
                   input_json=json.dumps({"regenerated_from_run_id": str(newest.id), "section_key": "pricing", "hermes_profile": "kept"}))
    s.add(run)
    s.commit()
    return run


def test_new_prices_keep_the_review_and_its_answers_go_into_the_draft_with_them(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid, PASS_CLAIMS)
        before = automatic_result(s, pid)
        repriced(s, pid, "Older prices.")
        draft = repriced(s, pid)  # saved twice
        after = automatic_result(s, pid)
        assert (before["prices_changed_since"], after["prices_changed_since"]) == (False, True)
        same = ("status", "panel_id", "score", "verdict", "owner_needed")
        assert {key: after[key] for key in same} == {key: before[key] for key in same} and after["owner_needed"]
        assert after["finalized_run_id"] == str(draft.id) and after["finalized_is_current"]
        answers.answer_cluster(s, panel, "c2", SUPPORT_ANSWER)
        s.commit()
        assert automatic_result(s, pid)["answers"]["can_apply"] is True
        item = answers.start_pass(s, pid, panel.id)
        assert item.base_run_id == draft.id
        panel_id, draft_id = panel.id, draft.id
        s.expunge(item)
    worker.process_passes(engine, writer=scripted([("scope_limitations", LIMITS + [SUPPORT_ITEM], ["c2"])]), auditor=auditor())
    done = settled(engine, item.id)
    assert (done.status, done.error) == ("completed", None)
    with Session(engine) as s:
        run = pws._latest_writer_run(s, pid)
        saved, kept = json.loads(run.output_json), json.loads(run.input_json)
        assert run.id == done.run_id and saved["pricing"] == "New prices." and SUPPORT_ITEM in saved["scope_limitations"]
        # The next change of the prices starts from these, and the draft is no change of Pricing itself.
        assert kept["regenerated_from_run_id"] == str(draft_id) and kept["hermes_profile"] == "kept" and "section_key" not in kept
        assert automatic_result(s, pid)["prices_changed_since"] is False
        # Anything else that changes ends it: the review was of another text.
        repriced(s, pid)
        pws.update_latest_proposal_draft(s, pid, pws.ProposalDraftUpdate(executive_summary="Owner edit."))
        changed = automatic_result(s, pid)
        assert changed["panel_id"] is None and changed["prices_changed_since"] is False
        assert answers.pass_base(s, s.get(ReviewPanel, panel_id)) is None
