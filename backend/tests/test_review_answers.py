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

CLAIMS = [
    dict(cluster_key="c1", section="executive_summary", severity="high", reviewers=2,
         members=["a", "b"], material=True),
    dict(cluster_key="c2", section="scope_limitations", severity="medium", reviewers=1,
         members=["c"], material=False),
]


def finished_panel(s, pid):
    """A terminal panel whose round holds CLAIMS, one finding row per member, and a
    master_revision/2 record that left every claim to the owner (no draft saved)."""
    panel = service.start(s, pid, StartReview())
    round_ = s.exec(select(ReviewRound).where(ReviewRound.panel_id == panel.id)).first()
    round_.report_json = canonical(dict(clusters=CLAIMS))
    round_.status = "completed"
    s.add(round_)
    for claim in CLAIMS:
        for key in claim["members"]:
            s.add(ReviewFinding(round_id=round_.id, stable_key=key, payload_json="{}"))
    decisions = [
        dict(cluster_key=c["cluster_key"], members=c["members"], section=c["section"],
             severity=c["severity"], summary="s", rationale="Needs the owner.",
             decision="owner_needed", offer_basis=None, source="writer")
        for c in CLAIMS
    ]
    s.add(
        ReviewCorrection(
            round_id=round_.id,
            status="completed",
            correction_json=canonical(
                dict(schema_version="master_revision/2", decisions=decisions,
                     counts=dict(empty_counts(), owner_needed=2))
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
            can_apply=False,
            last_pass=dict(id=str(item.id), status="queued", run_id=None, counts=None, error=None),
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
            service.delete_reviews(s, pid)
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
        service.delete_reviews(s, pid)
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
