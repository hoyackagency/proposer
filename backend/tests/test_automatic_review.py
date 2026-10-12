"""Draft-save outbox and asynchronous best-fit handoff, without manual review starts."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

import json
import threading
import time
from uuid import uuid4
import pytest
from sqlmodel import Session, select
from app.models import AgentRun, AgentConfig
from app.models.adversarial import ReviewDispatch, ReviewPanel
from app.models.review_outbox import intermediate_draft
from app.services.adversarial.dispatch import dispatch_pending, automatic_result
from app.services.adversarial.service import delivery_guard, start
from app.services.adversarial.worker import run_worker
from app.schemas.adversarial import StartReview
from test_adversarial import env, FakeTransport, reset  # noqa: F401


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
        from app.models.adversarial import now

        run.output_json = raw
        run.status = "completed"
        run.completed_at = now()
        s.add(run)
        s.commit()
        assert s.get(ReviewDispatch, run.id).status == "queued"


def test_disabled_queue_recovers_when_enabled_and_supersedes_old_draft(env):
    engine, pid = env
    with Session(engine) as s:
        config = s.exec(select(AgentConfig)).first()
        cfg = json.loads(config.settings_json)
        cfg["enabled"] = False
        config.settings_json = json.dumps(cfg)
        s.add(config)
        old = s.exec(select(AgentRun)).first()
        new = AgentRun(
            proposal_id=pid, agent_name="proposal_writer", output_json=old.output_json
        )
        s.add(new)
        s.commit()
        old_id, new_id = old.id, new.id
        assert automatic_result(s, pid)["status"] == "disabled"
    dispatch_pending(engine)
    with Session(engine) as s:
        assert not s.exec(select(ReviewPanel)).all()
        config = s.exec(select(AgentConfig)).first()
        cfg["enabled"] = True
        config.settings_json = json.dumps(cfg)
        s.add(config)
        s.commit()
        with pytest.raises(ValueError, match="pending"):
            delivery_guard(s, pid)
    dispatch_pending(engine)
    dispatch_pending(engine)
    with Session(engine) as s:
        assert s.get(ReviewDispatch, old_id).status == "superseded"
        assert s.get(ReviewDispatch, new_id).panel_id
        assert len(s.exec(select(ReviewPanel)).all()) == 1


def test_manual_and_automatic_start_share_dispatch(env):
    engine, pid = env
    with Session(engine) as s:
        panel = start(s, pid, StartReview())
        panel_id = panel.id
    dispatch_pending(engine)
    with Session(engine) as s:
        assert automatic_result(s, pid)["panel_id"] == str(panel_id)
        assert len(s.exec(select(ReviewPanel)).all()) == 1


def test_background_worker_saves_best_fit_without_recursive_review(env):
    engine, pid = env
    stop = threading.Event()
    thread = threading.Thread(
        target=run_worker,
        args=(engine, stop),
        kwargs=dict(transport_factory=FakeTransport, poll_seconds=0.01),
        daemon=True,
    )
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with Session(engine) as s:
                data = automatic_result(s, pid)
            if data["selected_run_id"]:
                break
            time.sleep(0.02)
        assert data["status"] == "completed", data
        assert data["score"] == 100 and data["selected_is_current"]
        assert data["report_path"] and data["terminal"]
        # Repeated dispatch after selection cannot enqueue the winning draft.
        dispatch_pending(engine)
        with Session(engine) as s:
            assert len(s.exec(select(ReviewPanel)).all()) == 1
            assert len(s.exec(select(ReviewDispatch)).all()) == 1
            assert len(s.exec(select(AgentRun)).all()) == 2
            with pytest.raises(LookupError):
                automatic_result(s, pid, uuid4())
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
        assert data["status"] == "blocked" and data["error"]
        config = s.exec(select(AgentConfig)).first()
        cfg["max_packet_bytes"] = 100000
        config.settings_json = json.dumps(cfg)
        s.add(config)
        s.commit()
        start(s, pid, StartReview())
        assert automatic_result(s, pid)["status"] == "queued"
