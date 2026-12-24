# ruff: noqa: F811 -- pytest fixtures
"""Cover artwork, 17-15 step 1: the reason a sample is off, plain errors, the style the checker is told, a way past the
cover hold, and a proposal that was sent keeps what it shows."""

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError
from sqlmodel import Session, select

from app.api.routes import documents
from app.core import plan_features
from app.core.config import get_settings
from app.models import Proposal
from app.models.visual import (ProposalVisualCandidate as Candidate, ProposalVisualJudgement as Judgement,
                               ProposalVisualRequest, ProposalVisualSlot as Slot)
from app.services.hermes_client import HermesInvalidReply
from app.services.offers import SENT_LOCK
from app.services.settings_store import get_org_settings
from app.services.visuals import automatic, judge, prompts, samples, service, worker
from app.services.visuals.art_direction import ArtDirectionError
from app.services.visuals.comfy import ComfyError, ComfySubmitFailed
from tests.settings_fixtures import ACME, CLIENT_ORG, http, person, signed_in  # noqa: F401
from tests.test_visuals_judge_worker import SCENE, World, w  # noqa: F401
from tests.visual_fixtures import FakeComfy, add_candidate, visual_api, visual_db  # noqa: F401

PRESETS = "/api/v1/settings/visuals/presets"
PLAIN = "We can't make pictures right now. Try again later."
SENT = "This proposal was sent, so what it shows can't change. Set it back to Draft to change it."


def _status(db, value: str) -> Proposal:
    db.proposal.status = value
    db.session.add(db.proposal)
    db.session.commit()
    return db.proposal


# --- why a sample is off -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("role,service_on,covers,reason", [
    ("owner", True, True, None),
    ("member", True, True, "owner"),
    ("owner", True, False, "plan"),
    ("member", True, False, "plan"),
    ("owner", False, False, "service"),
    ("member", False, True, "service"),
])
def test_presets_name_the_one_reason_a_sample_is_off(signed_in, monkeypatch, role, service_on, covers, reason) -> None:
    client = signed_in(person(role, CLIENT_ORG))
    monkeypatch.setattr(get_settings(), "visuals_worker_enabled", service_on)
    monkeypatch.setattr(plan_features, "allows", lambda org, feature: covers)
    presets = client.get(PRESETS).json()
    texts = {"service": PLAIN, "plan": "Your plan does not include cover artwork.",
             "owner": "Only a workspace owner can make a sample."}
    assert presets["samples_off"] == (None if reason is None else {"reason": reason, "text": texts[reason]})
    assert presets["samples_enabled"] is (service_on and covers)  # an older web app reads this one


@pytest.mark.parametrize("organization,name", [(ACME, "Hoyack Signature"), (CLIENT_ORG, "Signature")])
def test_a_firm_does_not_see_the_owners_name_on_the_style(signed_in, organization, name) -> None:
    assert signed_in(person("owner", organization)).get(PRESETS).json()["signature_name"] == name


# --- both picture services are told the same thing ---------------------------------------------------------------

def test_both_picture_services_are_told_to_avoid_photographs() -> None:
    assert "photograph" in prompts.QWEN_NEGATIVES and "photorealis" in prompts.QWEN_NEGATIVES
    text = prompts.build("cover", SCENE, "Photorealistic city.")
    assert text.endswith(prompts.NEGATIVES) and "no photograph" in prompts.NEGATIVES.lower()
    assert "photorealis" in prompts.NEGATIVES


# --- plain errors: the cause goes to the log ---------------------------------------------------------------------

def test_the_refusal_is_plain_and_names_no_supplier() -> None:
    assert service.CREDITS_MESSAGE == service.UNAVAILABLE == PLAIN
    for text in (samples.FAILED, samples.UNCERTAIN, samples.TIMEOUT_MESSAGE):
        assert not any(word in text.lower() for word in ("comfy", "gemini", "integration")), text


@pytest.mark.parametrize("stored", [
    "Comfy Cloud refused the job: subscription or credits required",  # what an older version stored
    "Submission failed: Comfy Cloud returned HTTP 400",
    "Comfy Cloud needs COMFYUI_API_KEY or COMFY_CLOUD_API_KEY",
    "Timed out after 30 minutes",
])
def test_a_stored_cause_is_not_shown(visual_api, stored) -> None:
    db = visual_api
    candidate = add_candidate(db.session, db.proposal.id, status="failed")
    candidate.error = stored
    db.session.add_all([candidate, ProposalVisualRequest(proposal_id=db.proposal.id, slots_json='["cover"]',
                                                         status="failed", error=stored)])
    db.session.commit()
    state = visual_api.http.get(f"/api/v1/proposals/{db.proposal.id}/visuals").json()
    assert state["request"]["error"] == PLAIN and state["slots"][0]["candidates"][0]["error"] == PLAIN


@pytest.mark.parametrize("text", [worker.NO_DRAFT, SENT_LOCK])
def test_a_plain_reason_is_still_shown(visual_db, text) -> None:
    db = visual_db
    db.session.add(ProposalVisualRequest(proposal_id=db.proposal.id, slots_json='["cover"]', status="failed", error=text))
    db.session.commit()
    assert service.state(db.session, db.proposal)["request"]["error"] == text


def test_a_checker_failure_is_plain(visual_db) -> None:
    db = visual_db
    candidate = add_candidate(db.session, db.proposal.id)
    db.session.add(Judgement(proposal_id=db.proposal.id, slot="cover", batch_id=candidate.id, status="failed",
                             error="Hermes returned HTTP 500", candidate_ids_json="[]", profile="cover-judge"))
    db.session.commit()
    [slot] = service.state(db.session, db.proposal)["slots"]
    assert slot["judgement"]["error"] == "We couldn't pick a cover. Choose one yourself."


@pytest.mark.parametrize("error,kind", [(ComfyError("Comfy is unreachable (ConnectError)"), "ComfyError"),
                                        (ComfySubmitFailed("Comfy did not answer before the timeout"), "ComfySubmitFailed")])
def test_the_kind_of_a_failed_picture_goes_to_the_log(visual_db, monkeypatch, caplog, error, kind) -> None:
    db, clock = visual_db, [datetime.now(timezone.utc)]
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    comfy = FakeComfy()

    def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(comfy, "submit", refuse)
    deps = worker.Deps(comfy=lambda: comfy, now=lambda: clock[0])
    with caplog.at_level(logging.WARNING, logger=worker.__name__):
        for _ in range(worker.MAX_SUBMIT_ATTEMPTS):
            worker.tick(db.engine, deps)
            clock[0] += timedelta(minutes=1)
    db.session.expire_all()
    failed = service.candidates_by_slot(db.session, db.proposal.id)["cover"]
    assert [c.status for c in failed] == ["failed", "failed"]
    for candidate in failed:
        assert any(str(candidate.id) in r.getMessage() and kind in r.getMessage() for r in caplog.records)
        assert candidate.error == f"Submission failed: {error}"  # the cause stays in the row
    assert str(error) not in caplog.text
    [slot] = service.state(db.session, db.proposal)["slots"]
    assert {c["error"] for c in slot["candidates"]} == {PLAIN}


# Words of a client, a scene or the picture service's answer: they stay in the row and never reach the log.
SECRET = "Birch; Sons LLC"


class Refused(BaseModel):
    scene: int


def _validation_error() -> Exception:
    try:
        Refused(scene=SECRET)
    except ValidationError as exc:
        return exc
    raise AssertionError


@pytest.mark.parametrize("error", [ArtDirectionError(f"the scene names '{SECRET}'; cover: too short"),
                                   HermesInvalidReply(f"Hermes profile x returned invalid JSON: {SECRET}"),
                                   _validation_error()])
def test_a_refused_scene_leaves_no_words_in_the_log(visual_db, caplog, error) -> None:
    db = visual_db

    def refuse(*args, **kwargs):
        raise error

    request = service.start_generation(db.session, db.proposal)
    deps = worker.Deps(comfy=FakeComfy, write_scenes=refuse)
    for _ in range(worker.MAX_REQUEST_ATTEMPTS):
        worker.tick(db.engine, deps)
    assert str(request.id) in caplog.text and type(error).__name__ in caplog.text
    assert "Birch" not in caplog.text and "Sons" not in caplog.text


@pytest.mark.parametrize("where", ["submit", "status", "fetch"])
@pytest.mark.parametrize("error", [ComfySubmitFailed(f"Comfy returned HTTP 400: {SECRET}"), ValueError(SECRET), _validation_error()])
def test_a_refused_picture_leaves_no_words_in_the_log(visual_db, monkeypatch, caplog, where, error) -> None:
    db, clock, comfy = visual_db, [datetime.now(timezone.utc)], FakeComfy()

    def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(comfy, {"submit": "submit", "status": "status", "fetch": "fetch_image"}[where], refuse)
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    for _ in range(3):
        worker.tick(db.engine, worker.Deps(comfy=lambda: comfy, now=lambda: clock[0]))
        clock[0] += timedelta(hours=2)
    db.session.expire_all()
    failed = service.candidates_by_slot(db.session, db.proposal.id)["cover"]
    assert failed and all(c.status == "failed" and str(c.id) in caplog.text for c in failed)
    assert "Birch" not in caplog.text and "Sons" not in caplog.text


@pytest.mark.parametrize("error", [judge.JudgeError(f"the scene names '{SECRET}'"), _validation_error()])
def test_a_failed_check_leaves_no_words_in_the_log(w, caplog, error) -> None:
    w.batch("ready", "ready")
    w.fake.error = error
    w.tick()
    [judgement] = w.judgements()
    assert str(judgement.id) in caplog.text and type(error).__name__ in caplog.text
    assert "Birch" not in caplog.text and "Sons" not in caplog.text


@pytest.mark.parametrize("error", [ComfySubmitFailed(f"Comfy returned HTTP 400: {SECRET}"), ComfyError(SECRET)])
def test_a_refused_sample_leaves_no_words_in_the_log(visual_db, monkeypatch, caplog, error) -> None:
    sample = SimpleNamespace(id=uuid4(), job_id=None, prompt="p", model="m")
    monkeypatch.setattr(samples, "claim", lambda engine, at: (sample, at))
    monkeypatch.setattr(worker, "_comfy", lambda: SimpleNamespace(close=lambda: None))

    def refuse(*args):
        raise error

    monkeypatch.setattr(samples, "_advance", refuse)
    assert samples.tick(visual_db.engine)
    assert str(sample.id) in caplog.text and type(error).__name__ in caplog.text and "Birch" not in caplog.text


# --- the checker is told the style that was used -----------------------------------------------------------------

def test_the_checker_is_told_the_style_the_pictures_were_made_with(w) -> None:
    made = w.batch("ready", "ready")
    for candidate in made:
        candidate.prompt = prompts.build("cover", SCENE, "Soft watercolor in muted greens.", scene_direction="Wide roads.")
        w.session.add(candidate)
    w.session.commit()
    w.tick()
    assert w.fake.calls[0].context["style"] == "Soft watercolor in muted greens."


def test_the_checker_falls_back_to_the_workspace_style(visual_db) -> None:
    db = visual_db
    style = get_org_settings(db.session, db.proposal).visuals.style_prompt
    assert judge.proposal_context(db.session, db.proposal)["style"] == style
    assert judge.proposal_context(db.session, db.proposal, prompt="  ")["style"] == style


# --- "No cover" in one step --------------------------------------------------------------------------------------

def test_no_cover_drops_the_picture_we_picked(visual_api) -> None:
    db = visual_api
    cover = add_candidate(db.session, db.proposal.id)
    service.pick(db.session, db.proposal, "cover", cover.id, picked_by="judge")
    body = visual_api.http.put(f"/api/v1/proposals/{db.proposal.id}/visuals/cover",
                               json={"skipped": True, "actor": "owner"}).json()
    [slot] = body["slots"]
    assert (slot["status"], slot["approved_candidate_id"], slot["picked_by"]) == ("skipped", None, None)
    assert [c["status"] for c in slot["candidates"]] == ["ready"]  # the pictures stay, so one can still be used


def test_an_assistant_does_not_drop_a_cover_a_person_chose(visual_db) -> None:
    db = visual_db
    cover = add_candidate(db.session, db.proposal.id)
    service.pick(db.session, db.proposal, "cover", cover.id, picked_by="owner")
    row = service.update_slot(db.session, db.proposal, "cover", skipped=True, actor="agent")
    assert (row.approved_candidate_id, row.picked_by) == (cover.id, "owner")


# --- a way past the cover hold -----------------------------------------------------------------------------------

@pytest.fixture
def held(visual_api, monkeypatch):
    settings, made = get_settings(), []
    monkeypatch.setattr(settings, "visuals_auto_cover_since", visual_api.proposal.created_at - timedelta(seconds=1))
    monkeypatch.setattr(settings, "visuals_worker_enabled", True)
    monkeypatch.setattr(service, "judge_eligible", lambda *args: True)

    def generate(session, proposal_id, force=False):
        made.append(proposal_id)
        raise ValueError("generated")

    for kind in ("pdf", "docx", "markdown"):
        monkeypatch.setitem(documents.GENERATORS, kind, generate)
    return SimpleNamespace(made=made, **vars(visual_api))


def test_the_cover_hold_says_what_to_do(held) -> None:
    url = f"/api/v1/proposals/{held.proposal.id}/documents"
    waiting = held.http.post(url + "/pdf")
    assert waiting.status_code == 409 and waiting.json() == {
        "detail": "The cover picture is not ready yet. Wait for it, or export without a cover.", "code": "cover_not_ready"}
    add_candidate(held.session, held.proposal.id, status="failed")
    assert held.http.post(url + "/docx").json() == {
        "detail": "There is no cover picture yet. Pick or make one under Advanced options, Cover artwork, or export without a cover.",
        "code": "cover_not_ready"}
    assert held.made == []


@pytest.mark.parametrize("kind", ["pdf", "docx"])
def test_an_export_can_go_out_without_the_cover(held, kind) -> None:
    held.http.post(f"/api/v1/proposals/{held.proposal.id}/documents/{kind}?without_cover=true")
    assert held.made == [held.proposal.id]


def test_a_sent_proposal_is_not_held_for_a_cover_it_can_no_longer_get(held) -> None:
    _status(held, "sent")
    assert automatic.export_hold(held.session, held.proposal) is None
    automatic.queue_one(held.engine)
    assert held.session.exec(select(ProposalVisualRequest)).first() is None


# --- a sent proposal keeps what it shows -------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["sent", "pending", "accepted", "declined"])
def test_no_artwork_action_changes_a_sent_proposal(visual_api, status) -> None:
    db = visual_api
    cover, other = add_candidate(db.session, db.proposal.id), add_candidate(db.session, db.proposal.id)
    service.pick(db.session, db.proposal, "cover", cover.id, picked_by="owner")
    _status(db, status)
    base = f"/api/v1/proposals/{db.proposal.id}/visuals"
    calls = [("POST", "/generate", {"actor": "owner"}), ("POST", "/cover/retry", {}),
             ("POST", "/cover/regenerate", {"scene": SCENE, "actor": "owner"}),
             ("PUT", "/cover", {"skipped": True, "actor": "owner"}), ("PUT", "/cover", {"scene": SCENE}),
             ("POST", "/cover/pick", {"candidate_id": str(other.id), "actor": "owner"}),
             ("POST", "/cover/pick", {"candidate_id": None, "actor": "owner"})]
    for method, path, body in calls:
        answer = db.http.request(method, base + path, json=body)
        assert (answer.status_code, answer.json()["detail"]) == (409, SENT), path
    db.session.expire_all()
    assert service.slot_rows(db.session, db.proposal.id)["cover"].approved_candidate_id == cover.id
    assert len(db.session.exec(select(Candidate)).all()) == 2 and db.session.exec(select(ProposalVisualRequest)).first() is None
    assert db.http.get(base).json()["locked"] == SENT  # reading stays open
    _status(db, "draft")
    assert db.http.get(base).json()["locked"] is None
    assert db.http.post(base + "/cover/pick", json={"candidate_id": str(other.id), "actor": "owner"}).status_code == 200


def test_the_switches_of_a_sent_proposal_do_not_change(visual_api) -> None:
    db = visual_api
    _status(db, "sent")
    url = f"/api/v1/proposals/{db.proposal.id}"
    before = {name: getattr(db.proposal, name) for name in ("include_charts", "include_glance", "include_visuals")}
    for name, value in before.items():
        refused = db.http.patch(url, json={name: not value, "notes": "changed"})
        assert (refused.status_code, refused.json()["detail"]) == (409, SENT), name
    db.session.expire_all()
    assert {name: getattr(db.proposal, name) for name in before} == before and db.proposal.notes != "changed"
    assert db.http.patch(url, json={**before, "notes": "changed"}).status_code == 200  # an older app may send them all


def test_the_switches_change_when_the_proposal_goes_back_to_draft(visual_api) -> None:
    db = visual_api
    url = f"/api/v1/proposals/{db.proposal.id}"
    sent = db.http.patch(url, json={"include_charts": False, "status": "pending"})  # still a draft when it is changed
    assert sent.status_code == 200 and sent.json()["include_charts"] is False
    back = db.http.patch(url, json={"include_charts": True, "status": "draft"})
    assert back.status_code == 200 and back.json()["include_charts"] is True


def test_the_checker_does_not_look_at_a_sent_proposal(w) -> None:
    w.batch("ready", "ready")
    _status(w, "sent")
    w.tick()
    assert w.fake.calls == [] and w.judgements() == [] and w.slot() is None
    _status(w, "draft")
    w.tick()
    assert len(w.fake.calls) == 1 and w.slot().picked_by == "judge"


def test_the_checker_does_not_finish_its_pick_after_sending(w) -> None:
    w.batch("ready", "ready")

    def send() -> None:
        with Session(w.engine) as other:
            proposal = other.get(Proposal, w.proposal.id)
            proposal.status = "sent"
            other.add(proposal)
            other.commit()

    w.fake.during = send
    w.tick()
    assert len(w.fake.calls) == 1 and (w.slot() is None or w.slot().approved_candidate_id is None)
    [verdict] = w.judgements()
    assert verdict.status == "skipped" and verdict.candidate_id is None and "sent" in verdict.reason


@pytest.mark.parametrize("when", ["before", "during"])
def test_no_pictures_are_ordered_once_the_proposal_was_sent(visual_db, when) -> None:
    db, comfy, asked = visual_db, FakeComfy(), []
    service.start_generation(db.session, db.proposal, "owner")

    def write_scenes(*args, **kwargs):
        asked.append(1)
        _status(db, "sent")
        return {"cover": (SCENE, None)}

    if when == "before":
        _status(db, "sent")
    worker.tick(db.engine, worker.Deps(comfy=lambda: comfy, write_scenes=write_scenes, now=lambda: datetime.now(timezone.utc)))
    db.session.expire_all()
    request = db.session.exec(select(ProposalVisualRequest)).one()
    assert (request.status, request.error) == ("failed", SENT) and asked == ([1] if when == "during" else [])
    assert comfy.submitted == [] and db.session.exec(select(Candidate)).first() is None
    row = db.session.exec(select(Slot)).first()
    assert row is None or row.scene is None
