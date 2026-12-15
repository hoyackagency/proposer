from datetime import datetime, timedelta, timezone

from sqlmodel import select

from app.core.config import get_settings
from app.models.visual import CoverJudgeState, ProposalVisualRequest
from app.services.visuals import automatic, service, worker
from app.services.visuals.judge import Verdict
from tests.visual_fixtures import FakeComfy, visual_db  # noqa: F401


def test_finalized_proposal_queues_once_and_holds_export(visual_db, monkeypatch):
    db = visual_db
    monkeypatch.setattr(get_settings(), "visuals_auto_cover_since", db.proposal.created_at - timedelta(seconds=1))
    monkeypatch.setattr(get_settings(), "visuals_worker_enabled", True)
    monkeypatch.setattr(service, "judge_eligible", lambda *args: True)
    assert automatic.export_hold(db.session, db.proposal) == "cover generation pending"
    automatic.queue_one(db.engine)
    automatic.queue_one(db.engine)
    requests = db.session.exec(select(ProposalVisualRequest)).all()
    assert len(requests) == 1
    assert requests[0].draft_run_id is not None
    assert automatic.export_hold(db.session, db.proposal) == "cover generation pending"
    service.update_slot(db.session, db.proposal, "cover", skipped=True, actor="owner")
    assert automatic.export_hold(db.session, db.proposal) is None


def test_cutoff_leaves_existing_proposals_alone(visual_db, monkeypatch):
    db = visual_db
    monkeypatch.setattr(get_settings(), "visuals_auto_cover_since", datetime.now(timezone.utc) + timedelta(days=1))
    automatic.queue_one(db.engine)
    assert db.session.exec(select(ProposalVisualRequest)).first() is None
    assert automatic.export_hold(db.session, db.proposal) is None


def test_worker_retries_rejected_cover_then_applies_judges_pick(visual_db, monkeypatch):
    db = visual_db
    settings = get_settings()
    monkeypatch.setattr(settings, "visuals_worker_enabled", True)
    monkeypatch.setattr(settings, "visuals_auto_cover_since", db.proposal.created_at - timedelta(seconds=1))
    db.session.add(CoverJudgeState(id=1, since_at=settings.visuals_auto_cover_since))
    db.session.commit()
    scene = "An orderly workshop with unmarked machinery and quiet pools of warm daylight."
    revised = "A clean maintenance yard at dusk with rows of softly lit equipment."
    verdicts = iter((
        Verdict(decision="reject", reason="Simplify the scene", revised_scene=revised),
        Verdict(decision="pick", index=0, reason="Clear visual focus"),
    ))
    comfy = FakeComfy()
    clock = [datetime.now(timezone.utc)]
    deps = worker.Deps(
        comfy=lambda: comfy,
        write_scenes=lambda *args, **kwargs: {"cover": (scene, None)},
        now=lambda: clock[0],
        judge=lambda *args, **kwargs: next(verdicts),
    )
    for _ in range(5):
        worker.tick(db.engine, deps)
        clock[0] += timedelta(seconds=11)
    db.session.expire_all()
    assert len(db.session.exec(select(ProposalVisualRequest)).all()) == 1
    assert len(comfy.submitted) == 4
    assert service.slot_rows(db.session, db.proposal.id)["cover"].picked_by == "judge"
    assert automatic.export_hold(db.session, db.proposal) is None
