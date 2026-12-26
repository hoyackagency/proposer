"""Visual service: derived slot status, the state payload and the owner's actions with their 400/404/409 rules."""

import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlmodel import select

from app.models import AgentConfig
from app.models.visual import ProposalVisualRequest
from app.services.visuals import service
from app.services.visuals.service import VisualConflict, VisualRejected
from tests.visual_fixtures import add_candidate, make_engine, seed_standard, visual_db  # noqa: F401

SCENE = "A commercial highway corridor at dusk with rows of roadway lights along a gently curving road."


def cand(status, id=None):
    return SimpleNamespace(id=id or uuid4(), status=status)


def test_status_precedence() -> None:
    ready = cand("ready")
    row = SimpleNamespace(approved_candidate_id=ready.id, skipped=True)
    assert service.slot_status("cover", row, [ready], set()) == "approved"
    assert service.slot_status("cover", SimpleNamespace(approved_candidate_id=None, skipped=True), [cand("queued")], {"cover"}) == "skipped"
    assert service.slot_status("cover", None, [cand("ready"), cand("submitted")], set()) == "generating"
    assert service.slot_status("cover", None, [], {"cover"}) == "generating"
    assert service.slot_status("cover", None, [cand("failed"), cand("ready")], set()) == "choose"
    assert service.slot_status("cover", None, [cand("failed")], set()) == "failed"
    assert service.slot_status("cover", None, [], set()) == "empty"
    stale = SimpleNamespace(approved_candidate_id=uuid4(), skipped=False)
    assert service.slot_status("cover", stale, [cand("ready")], set()) == "choose"


def test_state_marks_retired_rows_legacy(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    add_candidate(s, p.id, "cover")
    add_candidate(s, p.id, "concept_1", status="failed")  # a row a six-slot proposal left behind
    body = service.state(s, p)
    assert [(slot["slot"], slot["legacy"]) for slot in body["slots"]] == [("cover", False), ("concept_1", True)]
    assert body["slots"][0]["status"] == "choose" and body["slots"][1]["status"] == "failed"  # legacy status is still derived
    assert body["slots"][0]["candidates"][0]["preview_url"].endswith("/image?size=preview")
    assert body["slots"][1]["candidates"][0]["status"] == "failed"  # ... and its candidates are listed
    assert body["counts"] == {"choose": 1, "generating": 0, "failed": 0}  # legacy rows never count
    assert body["standard"] is True and body["applies"] is True and body["request"] is None
    assert [slot["slot"] for slot in service.state(s, seed_standard(s))["slots"]] == ["cover"]  # no legacy rows, no legacy entries


def test_start_generation_requests_the_cover_only(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    request = service.start_generation(s, p)
    assert request.slots == ["cover"]
    assert request.draft_run_id is not None and request.status == "queued"
    assert service.statuses(s, p.id) == {"cover": "generating"}


def test_start_generation_needs_a_standard_draft(visual_db, monkeypatch) -> None:
    s = visual_db.session
    bare = seed_standard(s, draft=None)
    with pytest.raises(VisualRejected, match="standard proposal with a draft"):
        service.start_generation(s, bare)
    import app.services.engine_pricing as engine_pricing
    monkeypatch.setattr(engine_pricing, "standard_template", lambda *a: False)
    with pytest.raises(VisualRejected):
        service.start_generation(s, visual_db.proposal)


def test_start_generation_conflicts(visual_db, monkeypatch) -> None:
    s, p = visual_db.session, visual_db.proposal
    service.start_generation(s, p)
    with pytest.raises(VisualConflict, match="already being generated"):
        service.start_generation(s, p)
    import app.services.adversarial.service as adversarial
    monkeypatch.setattr(adversarial, "review_in_progress", lambda *a: True)
    with pytest.raises(VisualConflict, match="art director"):  # 17-54: the automatic review is not what holds a cover
        service.regenerate(s, p, "cover", SCENE)
    monkeypatch.setattr(adversarial, "answers_running", lambda *a: True)
    with pytest.raises(VisualConflict, match="answers are being put"):
        service.regenerate(s, p, "cover", SCENE)


def test_start_generation_takes_the_draft_lock_before_checking_for_an_active_request(visual_db, monkeypatch) -> None:
    """Two simultaneous Generates serialize on the draft lock, so the one that waited must see the other's request."""
    from sqlmodel import select

    import app.services.proposal_writer_service as writer

    s, p = visual_db.session, visual_db.proposal
    seen = []

    def lock_spy(session, proposal_id):
        seen.append((proposal_id, service.active_request(session, proposal_id)))
        # By the time this Generate gets the lock, the one that held it first has committed its request.
        session.add(ProposalVisualRequest(proposal_id=proposal_id, slots_json='["cover"]'))
        session.commit()

    monkeypatch.setattr(writer, "lock_proposal_drafts", lock_spy)
    with pytest.raises(VisualConflict, match="already being generated"):
        service.start_generation(s, p)
    assert seen == [(p.id, None)]
    assert len(s.exec(select(ProposalVisualRequest)).all()) == 1


def test_nothing_to_generate_is_rejected(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    service.update_slot(s, p, "cover", skipped=True)
    with pytest.raises(VisualRejected, match="already has a cover"):
        service.start_generation(s, p)


def test_invalid_config_is_rejected_and_the_cause_is_logged(visual_db, caplog) -> None:
    s, p = visual_db.session, visual_db.proposal
    s.add(AgentConfig(name="Art", agent_key="visual_art_director", settings_json=json.dumps({"resolution": "8K"})))
    s.commit()
    with pytest.raises(VisualRejected, match="can't make pictures right now"):
        service.start_generation(s, p)
    assert "resolution" in caplog.text


def test_regenerate_queues_candidates_with_the_edited_scene(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    queued = service.regenerate(s, p, "cover", SCENE)
    assert len(queued) == 2 and all(c.status == "queued" and c.aspect_ratio == "21:9" for c in queued)
    assert f"Scene: {SCENE}" in queued[0].prompt
    assert service.slot_rows(s, p.id)["cover"].scene == SCENE


def test_regenerate_unskips(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    service.update_slot(s, p, "cover", skipped=True)
    service.regenerate(s, p, "cover", SCENE)
    assert service.slot_rows(s, p.id)["cover"].skipped is False
    assert service.statuses(s, p.id)["cover"] == "generating"


def test_regenerate_rules(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    with pytest.raises(VisualRejected, match="Say what the cover shows"):
        service.regenerate(s, p, "cover")
    with pytest.raises(VisualRejected, match="digits"):
        service.regenerate(s, p, "cover", SCENE + " Seen 24 times.")
    with pytest.raises(LookupError):
        service.regenerate(s, p, "footer", SCENE)
    s.add(ProposalVisualRequest(proposal_id=p.id, slots_json='["cover"]', status="writing"))
    s.commit()
    with pytest.raises(VisualConflict, match="writing this slot"):
        service.regenerate(s, p, "cover", SCENE)


def test_regenerate_conflicts_while_the_slot_has_candidates_in_flight(visual_db) -> None:
    """Final review M1: the panel locks its button, but nothing stopped a second call (MCP) from stacking paid jobs."""
    s, p = visual_db.session, visual_db.proposal
    queued = service.regenerate(s, p, "cover", SCENE)
    with pytest.raises(VisualConflict, match="still being generated; wait for them to finish"):
        service.regenerate(s, p, "cover", SCENE + " A second take at dawn.")
    assert len(service.candidates_by_slot(s, p.id)["cover"]) == 2  # no extra paid candidates ...
    assert service.slot_rows(s, p.id)["cover"].scene == SCENE  # ... and the refused scene was not kept
    queued[0].status = "submitted"  # a job at Comfy counts as in flight too
    s.add(queued[0])
    s.commit()
    with pytest.raises(VisualConflict, match="still being generated"):
        service.regenerate(s, p, "cover", SCENE)
    for candidate, status in zip(queued, ("ready", "failed")):  # once every candidate has settled, it is allowed again
        candidate.status = status
        s.add(candidate)
    s.commit()
    assert len(service.regenerate(s, p, "cover", SCENE)) == 2
    assert len(service.candidates_by_slot(s, p.id)["cover"]) == 4


def test_generate_409_while_credits_marker_set(visual_db, monkeypatch) -> None:
    """Spec §5.9: after a Comfy 402, Generate and Regenerate are refused for ten minutes, before any art-director call."""
    s, p = visual_db.session, visual_db.proposal
    assert service.CREDITS_MESSAGE == "We can't make pictures right now. Try again later."  # byte for byte: the MCP generate_visuals text quotes it
    service.mark_credits_exhausted()
    with pytest.raises(VisualConflict, match="can't make pictures right now"):
        service.start_generation(s, p)
    with pytest.raises(VisualConflict, match="can't make pictures right now"):
        service.regenerate(s, p, "cover", SCENE)
    assert service.latest_request(s, p.id) is None and service.candidates_by_slot(s, p.id)["cover"] == []  # no art-director call, nothing queued
    later = service._now() + timedelta(minutes=10, seconds=1)
    monkeypatch.setattr(service, "_now", lambda: later)
    assert service.credits_exhausted() is False
    assert service.start_generation(s, p).slots == ["cover"]  # ten minutes on, Generate is accepted again


def test_regenerate_retired_key_409(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    for key in ("banner_issues", "concept_1"):
        with pytest.raises(VisualConflict, match="slot retired"):
            service.regenerate(s, p, key, SCENE)
        with pytest.raises(VisualConflict, match="slot retired"):
            service.update_slot(s, p, key, scene=SCENE)
        with pytest.raises(VisualConflict, match="slot retired"):
            service.update_slot(s, p, key, skipped=True)
    assert all(not service.candidates_by_slot(s, p.id)[key] for key in ("banner_issues", "concept_1"))  # nothing was queued
    assert service.slot_rows(s, p.id) == {}  # no row was created either
    with pytest.raises(LookupError):  # an unknown key is still a 404, not a 409
        service.regenerate(s, p, "footer", SCENE)


def test_update_slot_rules(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    with pytest.raises(VisualRejected, match="Only concept slots"):
        service.update_slot(s, p, "cover", caption="A caption")
    s.add(ProposalVisualRequest(proposal_id=p.id, slots_json='["cover"]', status="queued"))
    s.commit()
    with pytest.raises(VisualConflict):
        service.update_slot(s, p, "cover", scene=SCENE)
    assert service.update_slot(s, p, "cover", skipped=True).skipped is True


def test_pick_rules(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    cover = add_candidate(s, p.id, "cover")
    banner = add_candidate(s, p.id, "banner_overview")
    failed = add_candidate(s, p.id, "cover", status="failed")
    with pytest.raises(LookupError):
        service.pick(s, p, "cover", banner.id)
    with pytest.raises(VisualConflict, match="ready"):
        service.pick(s, p, "cover", failed.id)
    service.update_slot(s, p, "cover", skipped=True)
    row = service.pick(s, p, "cover", cover.id)
    assert row.approved_candidate_id == cover.id and row.skipped is False
    assert service.pick(s, p, "cover", None).approved_candidate_id is None


def test_pick_clear_on_retired_key_allowed(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    legacy = add_candidate(s, p.id, "banner_issues")
    with pytest.raises(VisualConflict, match="slot retired"):
        service.pick(s, p, "banner_issues", legacy.id)
    row = service.slot_row(s, p.id, "banner_issues")  # the pick an older proposal already holds, written as the data is
    row.approved_candidate_id = legacy.id
    s.commit()
    assert service.state(s, p)["slots"][1]["status"] == "approved"
    assert service.pick(s, p, "banner_issues", None).approved_candidate_id is None  # "Clear pick" stays possible


def test_candidate_file_rules(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    ready = add_candidate(s, p.id, "cover")
    assert service.candidate_file(s, p.id, ready.id, "preview").name == f"{ready.id}.preview.jpg"
    assert service.candidate_file(s, p.id, ready.id, "print").name == f"{ready.id}.print.jpg"
    with pytest.raises(LookupError):
        service.candidate_file(s, uuid4(), ready.id, "preview")
    with pytest.raises(LookupError):
        service.candidate_file(s, p.id, add_candidate(s, p.id, "cover", status="failed").id, "preview")
    (visual_db.tmp_path / "assets" / "visuals" / str(p.id) / f"{ready.id}.print.jpg").unlink()
    with pytest.raises(LookupError):
        service.candidate_file(s, p.id, ready.id, "print")


def test_deleting_the_proposal_deletes_its_visual_rows(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    add_candidate(s, p.id, "cover")
    service.start_generation(s, p)
    s.delete(p)  # the database cascades the visual rows (WS15)
    s.commit()
    assert service.slot_rows(s, p.id) == {} and service.latest_request(s, p.id) is None
    assert all(not items for items in service.candidates_by_slot(s, p.id).values())


def test_offer_applies_is_unchanged_by_the_refactor(visual_db) -> None:
    from app.schemas.proposal_writer import PlanningDraft
    from app.services.engine_pricing import offer_applies, standard_template
    from tests.visual_fixtures import DRAFT

    s, p = visual_db.session, visual_db.proposal
    assert standard_template(s, p, DRAFT) is True and offer_applies(s, p, DRAFT) is True
    planning = PlanningDraft.model_construct()
    assert standard_template(s, p, planning) is False and offer_applies(s, p, planning) is False


def test_state_has_picked_by_judgement_budget(visual_db) -> None:
    from app.models.visual import ProposalVisualJudgement as Judgement, ProposalVisualSlot

    s, p = visual_db.session, visual_db.proposal
    empty = service.state(s, p)["slots"]
    assert empty == [] or empty[0]["judgement"] is None
    first, second = add_candidate(s, p.id, "cover"), add_candidate(s, p.id, "cover")
    first.batch_id, second.batch_id = uuid4(), uuid4()
    s.add_all([first, second, ProposalVisualSlot(proposal_id=p.id, slot="cover", approved_candidate_id=first.id,
                                                 picked_by="judge")])
    s.add(Judgement(proposal_id=p.id, slot="cover", batch_id=first.batch_id, status="picked", candidate_id=first.id,
                    index=0, reason="clean", retry_number=0))
    s.commit()
    slot = service.state(s, p)["slots"][0]
    # two batches, one not judged yet: both count (the budget counts batches, final review I1)
    assert slot["picked_by"] == "judge" and slot["budget"] == {"used": 2, "max": 3, "left": 1}
    assert slot["judgement"]["status"] == "picked" and slot["judgement"]["reason"] == "clean"
    assert slot["judgement"]["kept_earlier_pick"] is False
    assert {c["batch_id"] for c in slot["candidates"]} == {str(first.batch_id), str(second.batch_id)}
    s.add(Judgement(proposal_id=p.id, slot="cover", batch_id=second.batch_id, status="rejected", reason="lettering",
                    revised_scene="x", retry_number=1))
    s.commit()
    slot = service.state(s, p)["slots"][0]
    assert slot["judgement"]["status"] == "rejected" and slot["judgement"]["kept_earlier_pick"] is True
    row = s.exec(select(ProposalVisualSlot)).first()
    row.picked_by = "owner"
    s.add(row)
    s.commit()
    assert service.state(s, p)["slots"][0]["judgement"]["kept_earlier_pick"] is False


def test_queued_prompt_starts_with_the_workspace_style_then_the_scene_then_the_fixed_rules(visual_db, monkeypatch) -> None:
    """FB-23: the workspace's style text leads; composition and negatives follow and cannot be edited away."""
    from app.core.config import get_settings
    from app.schemas.org_settings import VisualsSettings
    from app.services import settings_store
    from app.services.visuals import prompts
    s, p = visual_db.session, visual_db.proposal
    style = "Loose watercolour wash with ink outlines; muted greens."
    direction = "Follow a curving road from the depot to the repair site."
    settings_store.write_group(s, p.organization_id, "visuals", VisualsSettings(style_prompt=style, scene_direction=direction),
                               expected_version=settings_store.current_version(s, p), actor=settings_store.SIGN_IN_OFF)
    monkeypatch.setattr(get_settings(), "comfyui_model", "")
    for provider in ("cloud", "local"):
        monkeypatch.setattr(get_settings(), "comfy_provider", provider)
        queued = service.queue_candidates(s, p.id, "cover", SCENE, service.VisualConfig(resolution="4K"))
        for candidate in queued:
            assert candidate.model == "qwen_image_2.1_bf16.safetensors"
            assert candidate.resolution == "2K"
            assert candidate.prompt.split("\n\n") == [style, f"Scene: {SCENE} {direction}", prompts.QWEN_SUFFIX]

    monkeypatch.setattr(get_settings(), "comfy_provider", "cloud")
    monkeypatch.setattr(get_settings(), "comfyui_model", "gemini-3-pro-image-preview")
    [gemini] = service.queue_candidates(s, p.id, "cover", SCENE, service.VisualConfig(candidates_per_slot=1, resolution="4K"))
    assert gemini.model == "gemini-3-pro-image-preview" and gemini.resolution == "4K"
    assert gemini.prompt.split("\n\n") == [style, f"Scene: {SCENE} {direction}", prompts.COMPOSITION["wide"], prompts.NEGATIVES]


def test_the_default_style_names_no_vendor_and_fixes_no_hex_colour() -> None:
    import re
    from app.services.visuals import prompts
    assert prompts.STYLE_PRESETS["editorial_illustration"] == prompts.DEFAULT_STYLE_PROMPT
    assert not re.search(r"#[0-9A-Fa-f]{6}", prompts.DEFAULT_STYLE_PROMPT)
    assert "hoyack" not in prompts.DEFAULT_STYLE_PROMPT.lower()

def test_manual_regeneration_uses_current_direction_without_changing_saved_scene(visual_db):  # noqa: F811
    from app.schemas.org_settings import VisualsSettings
    from app.services import settings_store
    from app.services.visuals import prompts

    session, proposal = visual_db.session, visual_db.proposal
    service.update_slot(session, proposal, "cover", scene=SCENE)
    direction = "Link the sites with a ribbon of reflected light."
    settings_store.write_group(session, proposal.organization_id, "visuals", VisualsSettings(scene_direction=direction),
                               expected_version=None, actor=settings_store.SIGN_IN_OFF)
    queued = service.regenerate(session, proposal, "cover", actor="owner")
    for candidate in queued:
        assert candidate.scene == SCENE
        assert candidate.prompt.count(direction) == 1
        assert candidate.prompt.startswith(prompts.SIGNATURE_STYLE_PROMPT)
        assert candidate.prompt.split("\n\n")[1] == f"Scene: {SCENE} {direction}"
