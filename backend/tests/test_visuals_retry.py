"""The cover retry route and the per-slot retry budget (design 2026-11-01-cover-judge 4.5)."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlmodel import select

from app.models.visual import ProposalVisualCandidate as Candidate, ProposalVisualJudgement as Judgement
from app.services.adversarial import service as adversarial
from app.services.visuals import service, slots
from app.services.visuals.config import VisualConfig
from tests.visual_fixtures import add_candidate, visual_api, visual_db  # noqa: F401

SCENE = "A commercial highway corridor at dusk with rows of roadway lights along a gently curving road."
REVISED = "A quiet maintenance yard at first light with service vans parked beside tall lighting poles."
NO_ARTWORK = "retry budget used; no artwork"


def url(env, tail: str) -> str:
    return f"/api/v1/proposals/{env.proposal.id}/visuals/{tail}"


def settled_batch(env, *, judgement: str | None = "rejected", revised: str | None = REVISED, at: datetime | None = None):
    """One settled cover batch of two ready candidates and (unless judgement is None) its judgement row."""
    batch_id, made = uuid4(), []
    for _ in range(2):
        candidate = add_candidate(env.session, env.proposal.id)
        candidate.batch_id = batch_id
        if at is not None:
            candidate.created_at = at
        env.session.add(candidate)
        made.append(candidate)
    if judgement is not None:
        env.session.add(Judgement(proposal_id=env.proposal.id, slot="cover", batch_id=batch_id, status=judgement,
                                  revised_scene=revised, created_at=at or datetime.now(timezone.utc)))
    env.session.commit()
    return made


def queued(env) -> list[Candidate]:
    env.session.expire_all()
    return list(env.session.exec(select(Candidate).where(Candidate.status == "queued")).all())


def test_retry_uses_revised_scene(visual_api) -> None:
    [first, _] = settled_batch(visual_api)
    body = visual_api.http.post(url(visual_api, "cover/retry"), json={})
    assert body.status_code == 200
    made = queued(visual_api)
    assert len(made) == VisualConfig().candidates_per_slot
    assert len({c.batch_id for c in made}) == 1 and made[0].batch_id not in (None, first.batch_id)
    assert {c.scene for c in made} == {REVISED}
    assert service.slot_rows(visual_api.session, visual_api.proposal.id)["cover"].scene == REVISED


def test_retry_override_scene_guarded(visual_api) -> None:
    settled_batch(visual_api)
    bad = visual_api.http.post(url(visual_api, "cover/retry"), json={"scene": SCENE + " Five 24 hour depots."})
    assert bad.status_code == 400 and queued(visual_api) == []
    good = visual_api.http.post(url(visual_api, "cover/retry"), json={"scene": SCENE})
    assert good.status_code == 200 and {c.scene for c in queued(visual_api)} == {SCENE}


def test_retry_409_no_scene(visual_api) -> None:
    settled_batch(visual_api, judgement=None)
    response = visual_api.http.post(url(visual_api, "cover/retry"), json={})
    assert response.status_code == 409 and queued(visual_api) == []
    settled_batch(visual_api, judgement="failed", revised=None)
    assert visual_api.http.post(url(visual_api, "cover/retry"), json={}).status_code == 409


def test_retry_409_in_flight(visual_api) -> None:
    settled_batch(visual_api)
    add_candidate(visual_api.session, visual_api.proposal.id, status="queued")
    assert visual_api.http.post(url(visual_api, "cover/retry"), json={}).status_code == 409


def test_retry_409_review(visual_api, monkeypatch) -> None:
    settled_batch(visual_api)
    monkeypatch.setattr(adversarial, "review_in_progress", lambda session, proposal_id: True)
    assert visual_api.http.post(url(visual_api, "cover/retry"), json={}).status_code == 409


def test_retry_409_owner_or_agent_pick(visual_api) -> None:
    [first, _] = settled_batch(visual_api)
    for who in ("owner", "agent"):
        service.pick(visual_api.session, visual_api.proposal, "cover", first.id, picked_by=who)
        assert visual_api.http.post(url(visual_api, "cover/retry"), json={}).status_code == 409
    assert queued(visual_api) == []


def test_budget_stops_after_three_batches(visual_api) -> None:
    settled_batch(visual_api)
    for expected_used in (1, 2):
        assert service.budget(visual_api.session, visual_api.proposal.id, "cover") == {"used": expected_used, "max": 3,
                                                                                     "left": 3 - expected_used}
        assert visual_api.http.post(url(visual_api, "cover/retry"), json={}).status_code == 200
        for candidate in queued(visual_api):
            candidate.status = "ready"
            visual_api.session.add(candidate)
        visual_api.session.add(Judgement(proposal_id=visual_api.proposal.id, slot="cover", batch_id=candidate.batch_id,
                                         status="rejected", revised_scene=REVISED))
        visual_api.session.commit()
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover") == {"used": 3, "max": 3, "left": 0}
    response = visual_api.http.post(url(visual_api, "cover/retry"), json={})
    assert response.status_code == 409 and response.json()["detail"] == NO_ARTWORK
    assert queued(visual_api) == []


def test_skipped_judgements_do_not_count(visual_api) -> None:
    settled_batch(visual_api, judgement="skipped")
    settled_batch(visual_api, judgement="skipped")
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover")["used"] == 0


def test_agent_regenerate_counts_and_is_refused_over_budget(visual_api) -> None:
    settled_batch(visual_api)
    settled_batch(visual_api)
    ok = visual_api.http.post(url(visual_api, "cover/regenerate"), json={"scene": SCENE, "actor": "agent"})
    assert ok.status_code == 200
    for candidate in queued(visual_api):
        candidate.status = "ready"
        visual_api.session.add(candidate)
    visual_api.session.add(Judgement(proposal_id=visual_api.proposal.id, slot="cover", batch_id=candidate.batch_id,
                                     status="picked"))
    visual_api.session.commit()
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover")["left"] == 0
    refused = visual_api.http.post(url(visual_api, "cover/regenerate"), json={"scene": SCENE, "actor": "agent"})
    assert refused.status_code == 409 and refused.json()["detail"] == NO_ARTWORK
    assert queued(visual_api) == []


def test_owner_regenerate_resets_budget(visual_api) -> None:
    for _ in range(3):
        settled_batch(visual_api)
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover")["left"] == 0
    assert visual_api.http.post(url(visual_api, "cover/retry"), json={}).status_code == 409
    ok = visual_api.http.post(url(visual_api, "cover/regenerate"), json={"scene": SCENE, "actor": "owner"})
    assert ok.status_code == 200
    row = service.slot_rows(visual_api.session, visual_api.proposal.id)["cover"]
    assert row.owner_reset_at is not None
    # the owner's own new batch is the first of the new budget
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover") == {"used": 1, "max": 3, "left": 2}


def test_every_owner_action_sets_owner_reset_at_and_agent_actions_do_not(visual_api) -> None:
    [first, _] = settled_batch(visual_api, judgement=None)

    def reset():
        visual_api.session.expire_all()
        row = service.slot_rows(visual_api.session, visual_api.proposal.id).get("cover")
        return row.owner_reset_at if row else None

    assert visual_api.http.post(url(visual_api, "cover/pick"), json={"candidate_id": str(first.id)}).status_code == 200
    assert reset() is None
    assert service.slot_rows(visual_api.session, visual_api.proposal.id)["cover"].picked_by == "agent"
    assert visual_api.http.put(url(visual_api, "cover"), json={"scene": SCENE}).status_code == 200
    assert reset() is None
    assert visual_api.http.post(url(visual_api, "cover/pick"), json={"candidate_id": None}).status_code == 200
    assert reset() is None
    steps = [
        lambda: visual_api.http.post(url(visual_api, "cover/pick"), json={"candidate_id": str(first.id), "actor": "owner"}),
        lambda: visual_api.http.post(url(visual_api, "cover/pick"), json={"candidate_id": None, "actor": "owner"}),
        lambda: visual_api.http.put(url(visual_api, "cover"), json={"scene": SCENE, "actor": "owner"}),
        lambda: visual_api.http.put(url(visual_api, "cover"), json={"skipped": True, "actor": "owner"}),
    ]
    for step in steps:
        row = service.slot_row(visual_api.session, visual_api.proposal.id, "cover")
        row.owner_reset_at = None
        visual_api.session.commit()
        assert step().status_code == 200
        assert reset() is not None
    assert service.slot_rows(visual_api.session, visual_api.proposal.id)["cover"].picked_by is None


def test_missing_actor_counts_as_agent(visual_api) -> None:
    for _ in range(3):
        settled_batch(visual_api)
    refused = visual_api.http.post(url(visual_api, "cover/regenerate"), json={"scene": SCENE})
    assert refused.status_code == 409 and refused.json()["detail"] == NO_ARTWORK
    [first, _] = settled_batch(visual_api, judgement=None)
    before = service.slot_rows(visual_api.session, visual_api.proposal.id).get("cover")
    assert before is None or before.owner_reset_at is None
    assert visual_api.http.post(url(visual_api, "cover/pick"), json={"candidate_id": str(first.id)}).status_code == 200
    visual_api.session.expire_all()
    row = service.slot_rows(visual_api.session, visual_api.proposal.id)["cover"]
    assert row.picked_by == "agent" and row.owner_reset_at is None


def test_rejected_owner_action_does_not_set_owner_reset_at(visual_api) -> None:
    settled_batch(visual_api)
    bad = {"scene": SCENE + " Five 24 hour depots.", "actor": "owner"}
    assert visual_api.http.post(url(visual_api, "cover/regenerate"), json=bad).status_code == 400
    assert visual_api.http.put(url(visual_api, "cover"), json=bad).status_code == 400
    visual_api.session.expire_all()
    row = service.slot_rows(visual_api.session, visual_api.proposal.id).get("cover")
    assert row is None or row.owner_reset_at is None


def test_judge_pick_does_not_block_retry(visual_api) -> None:
    [first, _] = settled_batch(visual_api, judgement="rejected")
    service.pick(visual_api.session, visual_api.proposal, "cover", first.id, picked_by="judge")
    assert visual_api.http.post(url(visual_api, "cover/retry"), json={}).status_code == 200
    assert len(queued(visual_api)) == VisualConfig().candidates_per_slot


# --- the budget counts batches (final review I1) ----------------------------------------------------------------

def judge_on(env) -> None:
    """Record the judge cut-off before the proposal was made, so the proposal is judge-eligible."""
    from app.models.visual import CoverJudgeState

    env.session.add(CoverJudgeState(id=1, since_at=env.proposal.created_at - timedelta(minutes=1)))
    env.session.commit()
    assert service.judge_eligible(env.session, env.proposal) is True


def settle_queued(env) -> None:
    for candidate in queued(env):
        candidate.status = "ready"
        env.session.add(candidate)
    env.session.commit()


def requests(env) -> int:
    from app.models.visual import ProposalVisualRequest

    env.session.expire_all()
    return len(env.session.exec(select(ProposalVisualRequest)).all())


def test_budget_counts_batches_not_judgements(visual_api) -> None:
    settled_batch(visual_api, judgement=None)  # not judged yet: counts
    settled_batch(visual_api, judgement="skipped")  # skipped: does not count
    settled_batch(visual_api, judgement="picked")
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover") == {"used": 2, "max": 3, "left": 1}
    row = service.slot_row(visual_api.session, visual_api.proposal.id, "cover")
    row.owner_reset_at = datetime.now(timezone.utc)
    visual_api.session.commit()
    settled_batch(visual_api, judgement=None, at=datetime.now(timezone.utc) + timedelta(seconds=5))
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover") == {"used": 1, "max": 3, "left": 2}


def test_agent_generate_over_budget_is_refused(visual_api) -> None:
    judge_on(visual_api)
    for _ in range(3):
        settled_batch(visual_api, judgement=None)
    for body in (None, {"actor": "agent"}):
        response = visual_api.http.post(url(visual_api, "generate"), json=body)
        assert response.status_code == 409 and response.json()["detail"] == NO_ARTWORK
    assert requests(visual_api) == 0
    row = service.slot_rows(visual_api.session, visual_api.proposal.id).get("cover")
    assert row is None or row.owner_reset_at is None


def test_agent_generate_under_budget_or_not_judged_is_allowed(visual_api) -> None:
    for _ in range(3):
        settled_batch(visual_api, judgement=None)
    assert service.judge_eligible(visual_api.session, visual_api.proposal) is False  # no cut-off row: never judged
    assert visual_api.http.post(url(visual_api, "generate")).status_code == 200
    assert requests(visual_api) == 1


def test_owner_generate_is_never_refused_and_resets_the_budget(visual_api) -> None:
    judge_on(visual_api)
    for _ in range(3):
        settled_batch(visual_api, judgement="rejected")
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover")["left"] == 0
    response = visual_api.http.post(url(visual_api, "generate"), json={"actor": "owner"})
    assert response.status_code == 200 and requests(visual_api) == 1
    visual_api.session.expire_all()
    assert service.slot_rows(visual_api.session, visual_api.proposal.id)["cover"].owner_reset_at is not None
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover") == {"used": 0, "max": 3, "left": 3}


def test_agent_pick_then_agent_regenerates_stop_at_the_cap(visual_api) -> None:
    judge_on(visual_api)
    [first, _] = settled_batch(visual_api, judgement=None)
    pick = visual_api.http.post(url(visual_api, "cover/pick"), json={"candidate_id": str(first.id)})
    assert pick.status_code == 200  # an agent pick: the judge never judges again, so no judgement row ever appears
    for _ in range(2):
        ok = visual_api.http.post(url(visual_api, "cover/regenerate"), json={"scene": SCENE, "actor": "agent"})
        assert ok.status_code == 200
        settle_queued(visual_api)
    assert service.budget(visual_api.session, visual_api.proposal.id, "cover") == {"used": 3, "max": 3, "left": 0}
    refused = visual_api.http.post(url(visual_api, "cover/regenerate"), json={"scene": SCENE, "actor": "agent"})
    assert refused.status_code == 409 and refused.json()["detail"] == NO_ARTWORK
    assert queued(visual_api) == []
