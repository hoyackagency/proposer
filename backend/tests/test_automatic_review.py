"""Draft-save outbox (fresh generations only) and the asynchronous one-time review:
one round, one writer master revision, then the finalized draft."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

import json
import threading
import time
from uuid import UUID, uuid4
import pytest
from sqlmodel import Session, select
from app.models import AgentRun, AgentConfig
from app.models.adversarial import ReviewDispatch, ReviewPanel, ReviewRound, now
from app.models.review_outbox import intermediate_draft
from app.services import hermes_client
from app.services import proposal_writer_service as pws
from app.services.adversarial.dispatch import dispatch_pending, automatic_result
from app.services.adversarial.packet import canonical
from app.services.adversarial.service import delivery_guard, start
from app.services.adversarial.worker import run_worker
from app.schemas.adversarial import StartReview
from test_adversarial import _gov_draft, env, FakeTransport, reset, writer, WRITER_CALLS  # noqa: F401

IN_PROGRESS = "Automatic review in progress; the finalized draft will be ready shortly."


def test_draft_and_outbox_commit_and_rollback_together(env):
    engine, pid = env
    with Session(engine) as s:
        original = s.exec(select(AgentRun)).first()
        assert s.get(ReviewDispatch, original.id)
        run = AgentRun(
            proposal_id=pid,
            agent_name="proposal_writer",
            output_json=original.output_json,
        )
        s.add(run)
        s.flush()
        run_id = run.id
        assert s.get(ReviewDispatch, run_id)
        s.rollback()
    with Session(engine) as s:
        assert s.get(AgentRun, run_id) is None
        assert s.get(ReviewDispatch, run_id) is None


def test_only_completed_final_drafts_queue(env):
    engine, pid = env
    with Session(engine) as s:
        raw = s.exec(select(AgentRun)).first().output_json
        for status in ("running", "failed"):
            run = AgentRun(
                proposal_id=pid,
                agent_name="proposal_writer",
                output_json=raw,
                status=status,
            )
            s.add(run)
            s.commit()
            assert s.get(ReviewDispatch, run.id) is None
        with intermediate_draft(s):
            run = AgentRun(
                proposal_id=pid, agent_name="proposal_writer", output_json=raw
            )
            s.add(run)
            s.commit()
        assert s.get(ReviewDispatch, run.id) is None
        run = AgentRun(
            proposal_id=pid,
            agent_name="proposal_writer",
            status="running",
            completed_at=None,
        )
        s.add(run)
        s.commit()
        signal = automatic_result(s, pid, run.id)
        assert signal["status"] == "draft_running" and not signal["terminal"]
        assert signal["finalized_run_id"] is None

        run.output_json = raw
        run.status = "completed"
        run.completed_at = now()
        s.add(run)
        s.commit()
        assert s.get(ReviewDispatch, run.id).status == "queued"


@pytest.mark.parametrize(
    "marker",
    [
        {"edited_from_run_id": "x"},
        {"regenerated_from_run_id": "x", "section_key": "pricing"},
        {"source": "import", "filename": "acme.docx"},
        {"adversarial_panel_id": "x", "master_revision_of": "y"},
        {"master_revision_of": "y"},
    ],
)
def test_derived_drafts_never_queue_a_review(env, marker):
    engine, pid = env
    with Session(engine) as s:
        raw = s.exec(select(AgentRun)).first().output_json
        run = AgentRun(
            proposal_id=pid,
            agent_name="proposal_writer",
            output_json=raw,
            input_json=json.dumps(marker),
            status="edited",
        )
        s.add(run)
        s.commit()
        assert s.get(ReviewDispatch, run.id) is None
        # The latest draft has no review in progress, so export is never held.
        assert delivery_guard(s, pid) is None
        assert automatic_result(s, pid)["status"] == "not_requested"


def test_owner_edits_and_regenerations_never_queue_a_review(env, monkeypatch):
    engine, pid = env
    with Session(engine) as s:
        edited = pws.update_latest_proposal_draft(
            s, pid, pws.ProposalDraftUpdate(executive_summary="Owner edit.")
        )
        assert not s.get(ReviewDispatch, edited.id)
        # Section regeneration: the intermediate full write is suppressed and the merged
        # draft carries regenerated_from_run_id.
        fresh = pws.ProposalDraft.model_validate_json(edited.output_json)

        def fake_writer(session, proposal_id, request):
            run = AgentRun(
                proposal_id=proposal_id,
                agent_name="proposal_writer",
                output_json=fresh.model_copy(
                    update={"issues_you_face": "Regenerated issues."}
                ).model_dump_json(),
                input_json=json.dumps({"llm_provider": "openai"}),
            )
            session.add(run)
            session.commit()
            session.refresh(run)
            return run

        monkeypatch.setattr(pws, "run_proposal_writer", fake_writer)
        regenerated = pws.regenerate_proposal_section(
            s, pid, pws.ProposalSectionRegenerateRequest(section_key="issues_you_face")
        )
        assert json.loads(regenerated.input_json)["regenerated_from_run_id"]
        assert not s.get(ReviewDispatch, regenerated.id)
        queued = s.exec(
            select(ReviewDispatch).where(ReviewDispatch.status == "queued")
        ).all()
        assert len(queued) == 1  # Only the original fresh generation.


def test_gov_edit_drops_review_markers_and_never_queues(env):
    from test_adversarial import _gov_draft, set_draft
    from app.schemas.gov import GovDraftUpdate

    engine, pid = env
    raw = _gov_draft(env, unresolved=False)
    set_draft(
        env,
        raw,
        {"template_key": "gov", "adversarial_panel_id": "p", "master_revision_of": "b"},
    )
    with Session(engine) as s:
        latest = pws._latest_writer_run(s, pid)
        edited = pws.update_latest_proposal_draft(
            s, pid, GovDraftUpdate(template_key="gov", review_items=[])
        )
        meta = json.loads(edited.input_json)
        assert meta["edited_from_run_id"] == str(latest.id)
        assert "adversarial_panel_id" not in meta and "master_revision_of" not in meta
        assert not s.get(ReviewDispatch, edited.id)


def _set_enabled(engine, enabled):
    with Session(engine) as s:
        config = s.exec(select(AgentConfig)).first()
        cfg = json.loads(config.settings_json)
        cfg["enabled"] = enabled
        config.settings_json = json.dumps(cfg)
        s.add(config)
        s.commit()
        return cfg


def test_drafts_written_while_disabled_are_settled_not_reviewed_on_enable(env):
    """C06: enabling the panel never retroactively reviews (and revises) a backlog of drafts."""
    engine, pid = env
    _set_enabled(engine, False)
    with Session(engine) as s:
        old = s.exec(select(AgentRun)).first()
        new = AgentRun(
            proposal_id=pid, agent_name="proposal_writer", output_json=old.output_json
        )
        s.add(new)
        s.commit()
        old_id, new_id = old.id, new.id
        signal = automatic_result(s, pid)
        assert signal["status"] == "disabled" and signal["terminal"]
        assert signal["manual_review_enabled"] is False
        assert "manually" not in signal["error"]
        assert delivery_guard(s, pid) is None  # Disabled review never holds export.
    dispatch_pending(engine)  # The worker settles the queue while the panel is off.
    with Session(engine) as s:
        assert not s.exec(select(ReviewPanel)).all()
        for run_id in (old_id, new_id):
            dispatch = s.get(ReviewDispatch, run_id)
            assert dispatch.status == "disabled" and "was off" in dispatch.error
    _set_enabled(engine, True)
    dispatch_pending(engine)
    dispatch_pending(engine)
    with Session(engine) as s:
        assert not s.exec(select(ReviewPanel)).all()
        assert delivery_guard(s, pid) is None
        signal = automatic_result(s, pid)
        assert signal["status"] == "disabled" and signal["terminal"]
        assert signal["finalized_run_id"] == str(new_id)
        assert signal["manual_review_enabled"] is True
        assert pws._latest_writer_run(s, pid).id == new_id
        # A fresh draft written while the panel is on is reviewed as usual.
        fresh = AgentRun(
            proposal_id=pid, agent_name="proposal_writer", output_json=old.output_json
        )
        s.add(fresh)
        s.commit()
        fresh_id = fresh.id
    dispatch_pending(engine)
    with Session(engine) as s:
        panel = s.exec(select(ReviewPanel)).one()
        assert panel.base_run_id == fresh_id
        assert json.loads(panel.request_json) == {
            "shots_per_role_model": 1,
            "master_revision": True,
        }


def test_enabling_through_the_api_settles_a_backlog_without_a_worker(env):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.db import get_session

    engine, pid = env
    cfg = _set_enabled(engine, False)
    with Session(engine) as s:
        old = s.exec(select(AgentRun)).first()
        backlog = AgentRun(
            proposal_id=pid, agent_name="proposal_writer", output_json=old.output_json
        )
        s.add(backlog)
        s.commit()
        backlog_id = backlog.id
        assert s.get(ReviewDispatch, backlog_id).status == "queued"

    def sessions():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = sessions
    try:
        cfg["enabled"] = True
        response = TestClient(app).put("/api/v1/adversarial/config", json=cfg)
        assert response.status_code == 200, response.text
    finally:
        app.dependency_overrides.clear()
    with Session(engine) as s:
        assert s.get(ReviewDispatch, backlog_id).status == "disabled"
        assert delivery_guard(s, pid) is None
    dispatch_pending(engine)
    with Session(engine) as s:
        assert not s.exec(select(ReviewPanel)).all()


def test_manual_and_automatic_start_share_dispatch(env):
    engine, pid = env
    with Session(engine) as s:
        panel = start(s, pid, StartReview())
        panel_id = panel.id
    dispatch_pending(engine)
    with Session(engine) as s:
        assert automatic_result(s, pid)["panel_id"] == str(panel_id)
        assert len(s.exec(select(ReviewPanel)).all()) == 1


def test_export_is_held_only_while_the_review_is_in_progress(env):
    engine, pid = env
    with Session(engine) as s:
        with pytest.raises(ValueError) as exc:
            delivery_guard(s, pid)  # Dispatch queued, automatic review enabled.
        assert str(exc.value) == IN_PROGRESS
    dispatch_pending(engine)
    with Session(engine) as s:
        panel = s.exec(select(ReviewPanel)).one()
        for status in ("queued", "running", "revising"):
            panel.status = status
            s.add(panel)
            s.commit()
            with pytest.raises(ValueError, match="in progress"):
                delivery_guard(s, pid)
        for status in ("completed", "failed", "cancelled", "needs_review"):
            panel.status = status
            s.add(panel)
            s.commit()
            assert delivery_guard(s, pid) is None
        # A blocked dispatch (e.g. capacity) never holds export either.
        run = AgentRun(
            proposal_id=pid,
            agent_name="proposal_writer",
            output_json=s.exec(select(AgentRun)).first().output_json,
        )
        s.add(run)
        s.commit()
        dispatch = s.get(ReviewDispatch, run.id)
        dispatch.status = "blocked"
        s.add(dispatch)
        s.commit()
        assert delivery_guard(s, pid) is None


def _wait_terminal(engine, pid, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with Session(engine) as s:
            data = automatic_result(s, pid)
        if data["panel_id"] and data["terminal"]:
            return data
        time.sleep(0.02)
    raise AssertionError(data)


def _worker(engine, **kwargs):
    stop = threading.Event()
    thread = threading.Thread(
        target=run_worker,
        args=(engine, stop),
        kwargs=dict(transport_factory=FakeTransport, poll_seconds=0.01, **kwargs),
        daemon=True,
    )
    thread.start()
    return stop, thread


def test_background_worker_clean_draft_is_final_without_a_duplicate_run(env):
    engine, pid = env
    stop, thread = _worker(engine)
    try:
        data = _wait_terminal(engine, pid)
        assert data["status"] == "completed", data
        assert data["verdict"] == "PASS" and data["score"] == 100
        assert data["revision_status"] == "not_needed"
        assert data["coverage_complete"] and data["valid_reviews"] == 16
        assert data["expected_reviews"] == 16
        assert data["revision_run_id"] is None and data["selected_run_id"] is None
        assert data["finalized_run_id"] == data["writer_run_id"]
        assert data["finalized_is_current"] and data["report_path"]
        assert data["decisions"] == {
            "applied": 0,
            "declined_outside_offer": 0,
            "owner_needed": 0,
            "not_sent": 0,
        }
        assert data["owner_needed"] == [] and not WRITER_CALLS
        dispatch_pending(engine)
        with Session(engine) as s:
            assert len(s.exec(select(ReviewPanel)).all()) == 1
            assert len(s.exec(select(ReviewDispatch)).all()) == 1
            # The layout kit job the worker queues beside the draft is a sidecar run, not a draft (Task 10).
            assert len(s.exec(select(AgentRun).where(AgentRun.agent_name == "proposal_writer")).all()) == 1
            with pytest.raises(LookupError):
                automatic_result(s, pid, uuid4())
    finally:
        stop.set()
        thread.join(5)


def test_background_worker_applies_one_master_revision_and_never_re_reviews(env):
    engine, pid = env
    FakeTransport.behavior = "multi"

    def decide(prepared):
        from app.schemas.adversarial import FindingDecision

        decisions = []
        for f in prepared.findings:
            if f["quote"] == "Manual entry delays purchasing.":
                decisions.append(
                    FindingDecision(
                        cluster_key=f["cluster_key"],
                        decision="decline_outside_offer",
                        rationale="Approval routing redesign is not in the pilot.",
                        offer_basis="Campaign exclusion: no ERP workflow redesign.",
                    )
                )
            elif f["quote"] == "We guarantee flawless delivery.":
                decisions.append(
                    FindingDecision(
                        cluster_key=f["cluster_key"], decision="apply", rationale="Qualified."
                    )
                )
            # Everything else is left undecided -> owner_needed.
        return decisions

    reviser = writer(
        [("executive_summary", "Proposed approach with buyer acceptance.")], decide=decide
    )
    stop, thread = _worker(engine, reviser=reviser)
    try:
        data = _wait_terminal(engine, pid)
        assert data["status"] == "completed" and data["revision_status"] == "applied"
        assert data["verdict"] == "CONCERNS"  # Round-1 verdict, informational only.
        assert data["revision_run_id"] and data["selected_run_id"] == data["revision_run_id"]
        assert data["finalized_run_id"] == data["revision_run_id"]
        assert data["finalized_is_current"]
        assert data["decisions"] == {
            "applied": 1,
            "declined_outside_offer": 1,
            "owner_needed": 2,
            "not_sent": 0,
        }
        assert len(data["owner_needed"]) == 2
        assert set(data["owner_needed"][0]) == {
            "cluster_key", "severity", "section", "summary", "rationale",
            "reviewers", "members", "answer", "answer_status",
        }
        assert {o["rationale"] for o in data["owner_needed"]} == {"No decision from writer."}
        # The revision run resolves to the same panel.
        with Session(engine) as s:
            same = automatic_result(s, pid, UUID(data["revision_run_id"]))
            assert same["panel_id"] == data["panel_id"] and same["terminal"]
            assert same["finalized_run_id"] == data["revision_run_id"]
            base = automatic_result(s, pid, UUID(data["writer_run_id"]))
            assert base["finalized_is_current"] and base["revision_status"] == "applied"
        # Several more worker polls: no second round, no second panel, no new reviewer calls.
        time.sleep(0.3)
        dispatch_pending(engine)
        with Session(engine) as s:
            assert len(s.exec(select(ReviewPanel)).all()) == 1
            assert len(s.exec(select(ReviewRound)).all()) == 1
            assert len(s.exec(select(ReviewDispatch)).all()) == 1
            runs = s.exec(
                select(AgentRun).where(AgentRun.agent_name == "proposal_writer").order_by(AgentRun.created_at)
            ).all()
            assert len(runs) == 2
            assert pws._latest_writer_run(s, pid).id == runs[1].id
            assert delivery_guard(s, pid) is None
        assert len(FakeTransport.calls) == 16 and len(reviser.calls) == 1
        # An owner edit after finalization never starts another review.
        with Session(engine) as s:
            edited = pws.update_latest_proposal_draft(
                s, pid, pws.ProposalDraftUpdate(issues_you_face="Owner edit after review.")
            )
            assert not s.get(ReviewDispatch, edited.id)
        time.sleep(0.3)
        with Session(engine) as s:
            assert len(s.exec(select(ReviewPanel)).all()) == 1
            signal = automatic_result(s, pid)
            assert signal["status"] == "not_requested" and signal["terminal"]
            assert signal["finalized_run_id"] == str(edited.id)
            assert delivery_guard(s, pid) is None
        assert len(FakeTransport.calls) == 16
    finally:
        stop.set()
        thread.join(5)


def test_concurrent_dispatchers_create_one_panel(env):
    engine, _ = env
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: dispatch_pending(engine), range(2)))
    with Session(engine) as s:
        assert len(s.exec(select(ReviewPanel)).all()) == 1


def test_capacity_failure_is_visible_and_recoverable_by_manual_start(env):
    engine, pid = env
    with Session(engine) as s:
        config = s.exec(select(AgentConfig)).first()
        cfg = json.loads(config.settings_json)
        cfg["max_packet_bytes"] = 1000
        config.settings_json = json.dumps(cfg)
        s.add(config)
        s.commit()
    dispatch_pending(engine)
    with Session(engine) as s:
        data = automatic_result(s, pid)
        assert data["status"] == "blocked" and data["error"] and data["terminal"]
        assert data["finalized_run_id"] == data["writer_run_id"]
        assert delivery_guard(s, pid) is None  # Blocked review never holds export.
        config = s.exec(select(AgentConfig)).first()
        cfg["max_packet_bytes"] = 100000
        config.settings_json = json.dumps(cfg)
        s.add(config)
        s.commit()
        start(s, pid, StartReview())
        assert automatic_result(s, pid)["status"] == "queued"


def test_oversized_packet_for_the_gateway_is_visible_and_recoverable_by_manual_start(env, monkeypatch):
    # Same shape as the capacity test above, but the limit is the gateway message cap.
    engine, pid = env
    monkeypatch.setattr(hermes_client, "message_cap", lambda: (500, "override"))
    dispatch_pending(engine)
    with Session(engine) as s:
        data = automatic_result(s, pid)
        assert data["status"] == "blocked" and data["terminal"]
        assert data["error"].startswith("Evidence packet is")
        assert "passes at most 500 characters" in data["error"]
        assert data["error"].endswith("(cap source: override)")  # (F8) the operator sees where the cap came from
        assert hermes_client.MESSAGE_CAP_REMEDY in data["error"]  # the same remedy sentence as the client's refusal
        assert data["finalized_run_id"] == data["writer_run_id"]
        assert delivery_guard(s, pid) is None  # Blocked review never holds export.
        assert s.exec(select(ReviewPanel)).all() == [] and FakeTransport.calls == []  # nothing was dispatched
        monkeypatch.setattr(hermes_client, "message_cap", lambda: (10_000_000, "manifest"))
        start(s, pid, StartReview())
        assert automatic_result(s, pid)["status"] == "queued"


def test_owner_needed_list_is_complete(env, monkeypatch):
    from app.services.adversarial import service
    from app.services.adversarial.revision import empty_counts

    engine, pid = env
    with Session(engine) as s:
        panel = start(s, pid, StartReview())
        panel_id = panel.id
    decisions = [
        dict(
            cluster_key=f"c{i}",
            members=[f"k{i}"],
            section="Pricing",
            severity="medium",
            summary="s",
            rationale="r",
            decision="owner_needed",
        )
        for i in range(25)
    ]
    monkeypatch.setattr(
        service,
        "revision_detail",
        lambda session, panel: dict(
            status="no_applicable_changes",
            run_id=None,
            counts=dict(empty_counts(), owner_needed=25),
            decisions=decisions,
        ),
    )
    with Session(engine) as s:
        data = automatic_result(s, pid)
    assert data["panel_id"] == str(panel_id)
    assert len(data["owner_needed"]) == 25 and data["decisions"]["owner_needed"] == 25
    assert canonical(data["owner_needed"][0]) == canonical(
        dict(
            cluster_key="c0",
            severity="medium",
            section="Pricing",
            summary="s",
            rationale="r",
            reviewers=None,
            members=["k0"],
            answer=None,
            answer_status="unanswered",
        )
    )
    # A revision block without authored sentences (legacy records) reports none to read.
    assert data["authored_count"] == 0


def test_v1_owner_needed_folds_findings_into_their_claim_with_the_shared_answer(env):
    from datetime import timedelta
    from app.models.adversarial import ReviewFinding
    from app.services.adversarial.dispatch import _owner_needed

    engine, pid = env
    with Session(engine) as s:
        panel = start(s, pid, StartReview())
        round_ = s.exec(select(ReviewRound).where(ReviewRound.panel_id == panel.id)).first()
        round_.report_json = canonical(
            dict(
                clusters=[
                    dict(cluster_key="c1", section="Pricing", severity="high", reviewers=3,
                         members=["a", "b"], material=True),
                    dict(cluster_key="c2", section="Scope", severity="low", reviewers=1,
                         members=["c"], material=False),
                ]
            )
        )
        s.add(round_)
        stamp = now()
        for key, answer, at in (("a", "old", stamp), ("b", "new", stamp + timedelta(minutes=1))):
            s.add(ReviewFinding(round_id=round_.id, stable_key=key, payload_json="{}", answer=answer, answered_at=at))
        s.commit()
        decisions = [
            dict(stable_key="a", cluster_key="c1", severity="medium", summary="first", rationale="r1", decision="owner_needed"),
            dict(stable_key="b", cluster_key="c1", severity="high", summary="second", rationale="r2", decision="owner_needed"),
            dict(stable_key="c", cluster_key="c2", severity="low", summary="third", rationale="r3", decision="apply"),
        ]
        items = _owner_needed(s, round_, dict(decisions=decisions))
    assert len(items) == 1
    assert items[0] | dict(answer=None) == dict(
        cluster_key="c1", severity="high", section="Pricing", summary="first", rationale="r1",
        reviewers=3, members=["a", "b"], answer=None, answer_status="pending",
    ) and items[0]["answer"] == "new"


def test_disabled_review_queues_a_layout_kit(env):
    """§3.12 LC1 (i): a draft settled as disabled gets its kit, as the MCP text says."""
    engine, pid = env
    _set_enabled(engine, False)
    dispatch_pending(engine)
    with Session(engine) as s:
        (job,) = s.exec(select(AgentRun).where(AgentRun.agent_name == "layout_editor")).all()
        assert job.status == "queued" and json.loads(job.input_json)["reason"] == "review_disabled"
        assert json.loads(job.input_json)["base_run_id"] == str(pws._latest_writer_run(s, pid).id)


def test_disabled_review_on_a_gov_draft_queues_nothing(env, caplog):
    engine, pid = env
    _set_enabled(engine, False)
    gov = _gov_draft(env, False)
    with Session(engine) as s:
        s.add(AgentRun(proposal_id=pid, agent_name="proposal_writer", output_json=canonical(gov), input_json="{}", model_used="test-writer"))
        s.commit()
    with caplog.at_level("INFO", logger="app.services.layout.editor"):
        dispatch_pending(engine)
    with Session(engine) as s:
        assert s.exec(select(AgentRun).where(AgentRun.agent_name == "layout_editor")).all() == []
        assert {d.status for d in s.exec(select(ReviewDispatch)).all()} == {"disabled"}
    assert "Layout kits apply to standard proposals only." in caplog.text


def test_upwork_safe_proposals_skip_automatic_review(env):
    """Updraft drafts (upwork_safe) are not auto-reviewed for now; manual review stays available
    (owner decision 2026-12-14: mixing panel models caused load/unload churn)."""
    from app.models import Proposal

    engine, pid = env
    with Session(engine) as s:
        proposal = s.get(Proposal, pid)
        proposal.upwork_safe = True
        s.add(proposal)
        s.commit()
        run_id = pws._latest_writer_run(s, pid).id
        assert automatic_result(s, pid, run_id)["status"] == "disabled"
    dispatch_pending(engine)
    with Session(engine) as s:
        assert {d.status for d in s.exec(select(ReviewDispatch)).all()} == {"disabled"}
        assert s.exec(select(ReviewPanel)).all() == []
        signal = automatic_result(s, pid, run_id)
        assert signal["automatic_enabled"] is False and signal["manual_review_enabled"] is True
        assert signal["status"] == "disabled" and signal["terminal"]
