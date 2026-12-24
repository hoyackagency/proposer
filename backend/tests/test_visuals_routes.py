"""The visuals API: state, generation rules, scene/caption edits, picks, image files and proposal deletion."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.db import get_session
from app.main import app
from app.models import AgentRun, Proposal, QARecord
from app.models.visual import ProposalVisualCandidate, ProposalVisualRequest, ProposalVisualSlot
from app.services.visuals import service, storage
from tests.visual_fixtures import add_candidate, seed_standard, visual_api, visual_db  # noqa: F401

SCENE = "A commercial highway corridor at dusk with rows of roadway lights along a gently curving road."


def base(env) -> str:
    return f"/api/v1/proposals/{env.proposal.id}/visuals"


def test_state_has_one_slot(visual_api) -> None:
    body = visual_api.http.get(base(visual_api)).json()
    assert [s["slot"] for s in body["slots"]] == ["cover"]
    assert all(s["status"] == "empty" for s in body["slots"]) and body["applies"] is True


def test_generate_creates_one_request(visual_api) -> None:
    body = visual_api.http.post(base(visual_api) + "/generate").json()
    assert body["request"]["status"] == "queued" and body["request"]["active"] is True
    assert body["counts"]["generating"] == 1


def test_double_generate_conflicts(visual_api) -> None:
    assert visual_api.http.post(base(visual_api) + "/generate").status_code == 200
    second = visual_api.http.post(base(visual_api) + "/generate")
    assert second.status_code == 409 and "already being generated" in second.json()["detail"]
    requests = visual_api.session.exec(select(ProposalVisualRequest)).all()
    assert len(requests) == 1


def test_generate_without_a_draft_is_rejected(visual_api) -> None:
    bare = seed_standard(visual_api.session, draft=None)
    response = visual_api.http.post(f"/api/v1/proposals/{bare.id}/visuals/generate")
    assert response.status_code == 400 and "draft" in response.json()["detail"]
    assert visual_api.http.post(f"/api/v1/proposals/{uuid4()}/visuals/generate").status_code == 404


def test_scene_edits_are_guarded_and_retired_keys_are_409(visual_api) -> None:
    url = base(visual_api)
    assert visual_api.http.put(url + "/cover", json={"scene": SCENE + " Five 24 hour depots."}).status_code == 400
    assert visual_api.http.put(url + "/cover", json={"caption": "Nope"}).status_code == 400
    assert visual_api.http.put(url + "/footer", json={"skipped": True}).status_code == 404
    retired = visual_api.http.put(url + "/concept_1", json={"scene": SCENE})
    assert retired.status_code == 409 and "slot retired" in retired.json()["detail"]
    assert visual_api.http.put(url + "/banner_issues", json={"skipped": True}).status_code == 409
    body = visual_api.http.put(url + "/cover", json={"scene": SCENE})
    assert body.status_code == 200 and body.json()["slots"][0]["scene"] == SCENE


def test_regenerate_route(visual_api) -> None:
    url = base(visual_api)
    assert visual_api.http.post(url + "/cover/regenerate", json={}).status_code == 400
    body = visual_api.http.post(url + "/cover/regenerate", json={"scene": SCENE}).json()
    cover = body["slots"][0]
    assert cover["status"] == "generating" and len(cover["candidates"]) == 2


def test_a_second_regenerate_conflicts_while_the_first_is_in_flight(visual_api) -> None:
    url = base(visual_api)
    assert visual_api.http.post(url + "/cover/regenerate", json={"scene": SCENE}).status_code == 200
    second = visual_api.http.post(url + "/cover/regenerate", json={"scene": SCENE})
    assert second.status_code == 409 and "still being generated" in second.json()["detail"]
    assert len(visual_api.session.exec(select(ProposalVisualCandidate)).all()) == 2  # only the first call queued paid jobs
    assert visual_api.http.post(url + "/banner_issues/regenerate", json={"scene": SCENE}).status_code == 409


def test_pick_and_image_routes(visual_api) -> None:
    s, p = visual_api.session, visual_api.proposal
    candidate = add_candidate(s, p.id, "cover")
    body = visual_api.http.post(base(visual_api) + "/cover/pick", json={"candidate_id": str(candidate.id)}).json()
    assert body["slots"][0]["status"] == "approved" and body["slots"][0]["candidates"][0]["approved"] is True
    image = visual_api.http.get(base(visual_api) + f"/candidates/{candidate.id}/image?size=print")
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg" and image.content.startswith(b"\xff\xd8\xff")
    assert visual_api.http.get(base(visual_api) + f"/candidates/{candidate.id}/image?size=huge").status_code == 422
    other = seed_standard(s)
    assert visual_api.http.get(f"/api/v1/proposals/{other.id}/visuals/candidates/{candidate.id}/image").status_code == 404
    cleared = visual_api.http.post(base(visual_api) + "/cover/pick", json={"candidate_id": None}).json()
    assert cleared["slots"][0]["status"] == "choose"


def test_deleting_the_proposal_removes_visual_rows_and_files(visual_api) -> None:
    s, p = visual_api.session, visual_api.proposal
    add_candidate(s, p.id, "cover")
    folder = storage.proposal_dir(p.id)
    assert folder.exists()
    assert visual_api.http.delete(f"/api/v1/proposals/{p.id}").status_code == 200
    assert not folder.exists()
    assert all(not items for items in service.candidates_by_slot(s, p.id).values())


def _enforce_foreign_keys(connection, _record) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


@pytest.mark.usefixtures("visual_db")  # patches client_assets_dir, so add_candidate writes real files under tmp_path
def test_delete_respects_foreign_keys() -> None:
    """Postgres rejects a proposal DELETE that runs before its children's. SQLite checks foreign keys only when asked."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    event.listen(engine, "connect", _enforce_foreign_keys)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        assert session.connection().exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        proposal = seed_standard(session)
        proposal_id = proposal.id
        candidate = add_candidate(session, proposal_id, "cover")
        session.add(ProposalVisualSlot(proposal_id=proposal_id, slot="cover", approved_candidate_id=candidate.id))
        session.add(ProposalVisualRequest(proposal_id=proposal_id, slots_json='["cover"]', status="done"))
        session.add(QARecord(proposal_id=proposal_id, section="overview", question_key="goal",
                             question="What is the goal?", answer="Fewer follow-ups"))
        session.commit()
        children = (AgentRun, QARecord, ProposalVisualSlot, ProposalVisualRequest, ProposalVisualCandidate)
        assert all(len(session.exec(select(model)).all()) == 1 for model in children)
        folder = storage.proposal_dir(proposal_id)
        assert folder.exists()

        app.dependency_overrides[get_session] = lambda: session
        try:
            response = TestClient(app).delete(f"/api/v1/proposals/{proposal_id}")
        finally:
            app.dependency_overrides.clear()

        assert response.status_code == 200
        assert session.get(Proposal, proposal_id) is None
        assert all(not session.exec(select(model)).all() for model in children)
        assert not folder.exists()


def test_pick_route_rejects_foreign_and_unready(visual_api) -> None:
    """The pick route the MCP pick_cover tool calls: another proposal's candidate is 404, an unready one 409."""
    s, p = visual_api.session, visual_api.proposal
    other = seed_standard(s)
    foreign = add_candidate(s, other.id, "cover")
    unready = add_candidate(s, p.id, "cover", status="failed")
    post = lambda cid: visual_api.http.post(base(visual_api) + "/cover/pick", json={"candidate_id": str(cid), "actor": "agent"})
    assert post(foreign.id).status_code == 404
    assert post(unready.id).status_code == 409


def test_one_proposals_own_look_replaces_the_workspaces_and_goes_away_again(visual_api) -> None:  # 17-15 section 5.3
    url, look = f"{base(visual_api)}/cover", "Soft watercolor in muted greens, #2F5D50 and warm grey."
    saved = visual_api.http.put(url, json={"scene": SCENE, "look": look, "actor": "owner"})
    assert saved.status_code == 200 and saved.json()["slots"][0]["look"] == look, saved.text
    session, proposal = visual_api.session, visual_api.proposal
    session.refresh(proposal)
    [first, *_] = service.queue_candidates(session, proposal.id, "cover", SCENE, service.VisualConfig())
    assert first.prompt.startswith(f"{look}\n\nScene: {SCENE}")
    session.rollback()

    assert visual_api.http.put(url, json={"look": "", "actor": "owner"}).json()["slots"][0]["look"] is None
    session.refresh(proposal)
    [back, *_] = service.queue_candidates(session, proposal.id, "cover", SCENE, service.VisualConfig())
    assert look not in back.prompt


def test_a_look_names_nobody(visual_api) -> None:
    url = f"{base(visual_api)}/cover"
    from app.models import Client
    name = visual_api.session.get(Client, visual_api.proposal.client_id).company_name
    for look in (f"In the house colors of {name}", "Like www.example.com", "x" * 1501):
        refused = visual_api.http.put(url, json={"look": look, "actor": "owner"})
        assert refused.status_code == 400 and "look" in refused.json()["detail"], refused.text


def test_a_look_is_not_saved_on_a_proposal_that_was_sent_or_removed_meanwhile(visual_api, monkeypatch) -> None:
    from app.services import defaults_snapshot

    url, before = f"{base(visual_api)}/cover", visual_api.proposal.defaults_snapshot
    sent = Proposal(**{**visual_api.proposal.model_dump(), "status": "sent"})  # the row as another request left it
    for stored, code in ((sent, 409), (None, 404)):
        monkeypatch.setattr(defaults_snapshot, "_locked", lambda session, proposal_id, stored=stored: stored)
        refused = visual_api.http.put(url, json={"look": "Soft watercolor in muted greens.", "actor": "owner"})
        assert refused.status_code == code, refused.text
    visual_api.session.refresh(visual_api.proposal)
    assert visual_api.proposal.defaults_snapshot == before
