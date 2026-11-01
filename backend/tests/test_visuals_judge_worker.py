"""The automatic cover judge in the visuals worker: settled batches, protection rules, leases and the export."""

import base64
import json
import shutil
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image
from sqlmodel import Session, select

import app.services.document_service as docs
from app.models import AgentConfig, Proposal
from app.models.visual import (CoverJudgeState, ProposalVisualCandidate as Candidate, ProposalVisualJudgement as Judgement,
                               ProposalVisualSlot as Slot)
from app.services import llm_ledger
from app.services.adversarial import service as adversarial
from app.services.charts import render as chart_render
from app.services.hermes_client import HermesError
from app.services.visuals import images, judge, service, slots, storage, worker
from app.services.visuals.config import VisualConfig
from app.services.visuals.judge import JudgeError, Verdict
from tests.visual_fixtures import FakeComfy, visual_db  # noqa: F401

SCENE = "A commercial highway corridor at dusk with rows of roadway lights along a gently curving road."
REVISED = "A quiet maintenance yard at first light with service vans parked beside tall lighting poles."
BASE = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _png(shade: int) -> bytes:
    """A gradient that varies along both axes (nothing is trimmed), its blue channel set by shade so files differ."""
    width, height = 640, 272
    horizontal = Image.linear_gradient("L").rotate(90, expand=True).resize((width, height))
    vertical = Image.linear_gradient("L").resize((width, height))
    buffer = BytesIO()
    Image.merge("RGB", (horizontal, vertical, Image.new("L", (width, height), shade))).save(buffer, format="PNG")
    return buffer.getvalue()


class FakeJudge:
    def __init__(self) -> None:
        self.calls: list[SimpleNamespace] = []
        self.verdict = Verdict(decision="pick", index=0, reason="The cleanest image")
        self.error: Exception | None = None
        self.during = None

    def __call__(self, proposal_context, scene, images_, cfg, *, timeout):
        current = llm_ledger.current()
        self.calls.append(SimpleNamespace(context=proposal_context, scene=scene, images=list(images_), cfg=cfg,
                                          timeout=timeout, caller=current.caller, proposal_id=current.proposal_id))
        if self.during is not None:
            self.during()
        if self.error is not None:
            raise self.error
        return self.verdict


class World:
    def __init__(self, db) -> None:
        self.db, self.engine, self.session, self.proposal = db, db.engine, db.session, db.proposal
        self.fake = FakeJudge()
        self.comfy = FakeComfy()
        self.comfy.default = "executing"  # a submitted candidate stays in flight
        self.deps = worker.Deps(comfy=lambda: self.comfy, now=lambda: datetime.now(timezone.utc), judge=self.fake)
        self.clock = BASE
        self.shade = 0

    def since(self, at: datetime) -> None:
        row = self.session.get(CoverJudgeState, 1) or CoverJudgeState(id=1, since_at=at)
        row.since_at = at
        self.session.add(row)
        self.session.commit()

    def batch(self, *statuses: str) -> list[Candidate]:
        """One batch of cover candidates, oldest first, created after every earlier batch."""
        batch_id, made = uuid4(), []
        for status in statuses:
            self.clock += timedelta(seconds=1)
            self.shade += 40
            candidate = Candidate(proposal_id=self.proposal.id, slot="cover", scene=SCENE, prompt="p", model="m",
                                  resolution="2K", aspect_ratio=slots.get("cover").aspect_ratio, seed=1, status=status,
                                  batch_id=batch_id, created_at=self.clock)
            self.session.add(candidate)
            self.session.commit()
            if status == "ready":
                processed = images.process(_png(self.shade), slots.get("cover").final_ratio)
                for name, value in storage.write_candidate(self.proposal.id, candidate.id, processed).items():
                    setattr(candidate, name, value)
                candidate.width, candidate.height = processed.width, processed.height
                self.session.add(candidate)
                self.session.commit()
            self.session.refresh(candidate)
            made.append(candidate)
        return made

    def tick(self) -> None:
        worker.tick(self.engine, self.deps)
        self.session.expire_all()

    def slot(self) -> Slot | None:
        self.session.expire_all()
        return service.slot_rows(self.session, self.proposal.id).get("cover")

    def judgements(self) -> list[Judgement]:
        with Session(self.engine) as s:
            return list(s.exec(select(Judgement).order_by(Judgement.created_at)).all())


@pytest.fixture
def w(visual_db):
    world = World(visual_db)
    world.since(visual_db.proposal.created_at - timedelta(minutes=1))
    return world


def test_queue_candidates_shares_one_batch_id(w) -> None:
    queued = service.queue_candidates(w.session, w.proposal.id, "cover", SCENE, VisualConfig())
    w.session.commit()
    again = service.queue_candidates(w.session, w.proposal.id, "cover", SCENE, VisualConfig())
    w.session.commit()
    assert len({c.batch_id for c in queued}) == 1 and queued[0].batch_id is not None
    assert {c.batch_id for c in again} != {c.batch_id for c in queued}


def test_settled_batch_is_judged_and_picked(w) -> None:
    first, second = w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="pick", index=1, reason="Clean lettering-free scene")
    w.tick()
    slot = w.slot()
    assert slot.approved_candidate_id == second.id and slot.picked_by == "judge"
    [verdict] = w.judgements()
    assert (verdict.status, verdict.index, verdict.candidate_id, verdict.reason) == ("picked", 1, second.id,
                                                                                  "Clean lettering-free scene")
    assert verdict.batch_id == first.batch_id and json.loads(verdict.candidate_ids_json) == [str(first.id), str(second.id)]
    assert verdict.finished_at is not None and verdict.lease_owner is None and verdict.retry_number == 0
    [call] = w.fake.calls
    assert call.caller == "visuals.judge" and call.proposal_id == w.proposal.id
    assert call.scene == SCENE and call.context["title"] == "LMI Automation"
    expected = [judge.load_preview(storage.file_path(w.proposal.id, c.preview_file)) for c in (first, second)]
    assert call.images == expected and expected[0] != expected[1]


def test_in_flight_batch_waits(w) -> None:
    w.batch("ready", "submitted")
    w.tick()
    assert w.fake.calls == [] and w.judgements() == []
    assert w.slot() is None or w.slot().approved_candidate_id is None


def test_zero_ready_skipped_without_call(w) -> None:
    w.batch("failed", "failed")
    w.tick()
    [verdict] = w.judgements()
    assert verdict.status == "skipped" and verdict.reason == "no ready candidates" and w.fake.calls == []


def test_single_ready_still_judged(w) -> None:
    _, ready = w.batch("failed", "ready")
    w.tick()
    [call] = w.fake.calls
    assert len(call.images) == 1
    [verdict] = w.judgements()
    assert verdict.status == "picked" and verdict.candidate_id == ready.id
    assert json.loads(verdict.candidate_ids_json) == [str(ready.id)]
    assert w.slot().approved_candidate_id == ready.id


def test_reject_stores_revised_scene_no_pick(w) -> None:
    w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="reject", reason="Both show garbled signs", revised_scene=REVISED)
    w.tick()
    [verdict] = w.judgements()
    assert (verdict.status, verdict.reason, verdict.revised_scene) == ("rejected", "Both show garbled signs", REVISED)
    assert verdict.candidate_id is None and verdict.index is None
    assert w.slot() is None or w.slot().approved_candidate_id is None


def test_revised_scene_failing_guard_is_failed(w) -> None:
    w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="reject", reason="Garbled", revised_scene=f"{REVISED} Lighting Maintenance Inc. at 5 pm.")
    w.tick()
    [verdict] = w.judgements()
    assert verdict.status == "failed" and "Lighting Maintenance Inc." in verdict.error and "digits" in verdict.error
    assert w.slot() is None or w.slot().approved_candidate_id is None


@pytest.mark.parametrize("error", [JudgeError("The judge picked candidate 7, which does not exist"),
                                   HermesError("Hermes is unreachable (ConnectError).")])
def test_judge_error_is_failed_no_pick(w, error) -> None:
    w.batch("ready", "ready")
    w.fake.error = error
    w.tick()
    [verdict] = w.judgements()
    assert verdict.status == "failed" and verdict.error == str(error) and verdict.lease_owner is None
    assert w.slot() is None or w.slot().approved_candidate_id is None


def test_unexpected_judge_error_is_failed_and_tick_survives(w, caplog) -> None:
    w.batch("ready", "ready")
    w.fake.error = KeyError("boom")
    w.tick()
    [verdict] = w.judgements()
    assert verdict.status == "failed" and verdict.error == worker.JUDGE_UNEXPECTED


def _pick_then_new_batch(w, who: str):
    old = w.batch("ready")
    service.pick(w.session, w.proposal, "cover", old[0].id, picked_by=who)
    w.batch("ready", "ready")
    w.tick()
    return old[0]


def test_owner_pick_never_replaced(w) -> None:
    old = _pick_then_new_batch(w, "owner")
    assert w.fake.calls == [] and w.judgements() == []
    assert (w.slot().approved_candidate_id, w.slot().picked_by) == (old.id, "owner")


def test_agent_pick_never_replaced(w) -> None:
    old = _pick_then_new_batch(w, "agent")
    assert w.fake.calls == [] and w.judgements() == []
    assert (w.slot().approved_candidate_id, w.slot().picked_by) == (old.id, "agent")


def test_pick_records_picked_by_and_clearing_forgets_it(w) -> None:
    [ready] = w.batch("ready")
    assert service.pick(w.session, w.proposal, "cover", ready.id, picked_by="owner").picked_by == "owner"
    assert service.pick(w.session, w.proposal, "cover", None, picked_by="owner").picked_by is None


def test_newer_batch_pick_replaces_judge_pick(w) -> None:
    first = w.batch("ready", "ready")
    w.tick()
    assert w.slot().approved_candidate_id == first[0].id
    second = w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="pick", index=1, reason="Better fit")
    w.tick()
    assert (w.slot().approved_candidate_id, w.slot().picked_by) == (second[1].id, "judge")
    assert [j.status for j in w.judgements()] == ["picked", "picked"]


@pytest.mark.parametrize("outcome", ["reject", "failed", "skipped"])
def test_newer_batch_reject_keeps_earlier_judge_pick(w, outcome) -> None:
    first = w.batch("ready", "ready")
    w.tick()
    if outcome == "reject":
        w.fake.verdict = Verdict(decision="reject", reason="Garbled", revised_scene=REVISED)
        w.batch("ready", "ready")
    elif outcome == "failed":
        w.fake.error = JudgeError("bad answer")
        w.batch("ready", "ready")
    else:
        w.batch("failed", "failed")
    w.tick()
    assert (w.slot().approved_candidate_id, w.slot().picked_by) == (first[0].id, "judge")
    assert w.judgements()[-1].status == {"reject": "rejected"}.get(outcome, outcome)


def test_review_in_progress_defers(w, monkeypatch) -> None:
    w.batch("ready", "ready")
    monkeypatch.setattr(adversarial, "review_in_progress", lambda *a: True)
    w.tick()
    assert w.fake.calls == [] and w.judgements() == []
    monkeypatch.setattr(adversarial, "review_in_progress", lambda *a: False)
    w.tick()
    assert len(w.fake.calls) == 1 and w.judgements()[0].status == "picked"


def test_skipped_slot_is_not_judged(w) -> None:
    w.batch("ready", "ready")
    row = service.slot_row(w.session, w.proposal.id, "cover")
    row.skipped = True
    w.session.add(row)
    w.session.commit()
    w.tick()
    assert w.fake.calls == [] and w.judgements() == []


def test_judged_once_per_batch(w) -> None:
    w.batch("ready", "ready")
    w.tick()
    w.tick()
    assert len(w.fake.calls) == 1 and len(w.judgements()) == 1


def test_expired_lease_rejudged(w) -> None:
    batch = w.batch("ready", "ready")
    now = datetime.now(timezone.utc)
    w.session.add(Judgement(proposal_id=w.proposal.id, slot="cover", batch_id=batch[0].batch_id, status="running",
                            lease_owner="crashed-worker", lease_expires_at=now - timedelta(seconds=1)))
    w.session.commit()
    w.tick()
    [verdict] = w.judgements()
    assert len(w.fake.calls) == 1 and verdict.status == "picked" and verdict.lease_owner is None


def test_live_lease_is_left_alone(w) -> None:
    batch = w.batch("ready", "ready")
    w.session.add(Judgement(proposal_id=w.proposal.id, slot="cover", batch_id=batch[0].batch_id, status="running",
                            lease_owner="other-worker", lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)))
    w.session.commit()
    w.tick()
    assert w.fake.calls == [] and w.judgements()[0].status == "running"


def _during(w, action):
    def run():
        with Session(w.engine) as s:
            action(s)
            s.commit()
    w.fake.during = run


def test_apply_pick_of_unready_candidate_fails(w) -> None:
    _, second = w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="pick", index=1, reason="Best")

    def fail_second(s):
        row = s.get(Candidate, second.id)
        row.status, row.error = "failed", "gone"
        s.add(row)

    _during(w, fail_second)
    w.tick()
    [verdict] = w.judgements()
    assert verdict.status == "failed" and "no longer ready" in verdict.error
    assert w.slot() is None or w.slot().approved_candidate_id is None


def test_owner_pick_during_call_wins(w) -> None:
    first, _ = w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="pick", index=1, reason="Best")
    _during(w, lambda s: service.pick(s, s.get(Proposal, w.proposal.id), "cover", first.id, picked_by="owner"))
    w.tick()
    assert (w.slot().approved_candidate_id, w.slot().picked_by) == (first.id, "owner")
    [verdict] = w.judgements()
    assert verdict.status == "skipped" and verdict.candidate_id is None and "owner" in verdict.reason


def test_proposal_deleted_during_call(w) -> None:
    w.batch("ready", "ready")
    proposal_id = w.proposal.id
    _during(w, lambda s: s.delete(s.get(Proposal, proposal_id)))
    w.tick()
    assert len(w.fake.calls) == 1 and w.judgements() == []
    with Session(w.engine) as s:
        assert s.get(Proposal, proposal_id) is None


def test_old_proposal_regenerate_not_judged(w) -> None:
    w.since(w.proposal.created_at + timedelta(minutes=1))
    queued = service.queue_candidates(w.session, w.proposal.id, "cover", SCENE, VisualConfig())
    w.session.commit()
    assert queued[0].batch_id is not None
    for candidate in queued:
        candidate.status = "ready"
        w.session.add(candidate)
    w.session.commit()
    w.tick()
    assert w.fake.calls == [] and w.judgements() == []
    assert service.judge_eligible(w.session, w.proposal) is False


def test_no_cut_off_row_judges_nothing(w) -> None:
    w.session.delete(w.session.get(CoverJudgeState, 1))
    w.session.commit()
    w.batch("ready", "ready")
    w.tick()
    assert w.fake.calls == [] and service.judge_eligible(w.session, w.proposal) is False


def test_disabled_setting_no_call(w) -> None:
    w.session.add(AgentConfig(name="Art", agent_key="visual_art_director",
                              settings_json=json.dumps({"cover_judge_enabled": False})))
    w.session.commit()
    w.batch("ready", "ready")
    w.tick()
    assert w.fake.calls == [] and w.judgements() == []
    assert service.judge_eligible(w.session, w.proposal) is False


def test_judge_eligible_and_latest_judgement(w) -> None:
    assert service.judge_eligible(w.session, w.proposal) is True
    assert service.latest_judgement(w.session, w.proposal.id, "cover") is None
    w.batch("ready", "ready")
    w.tick()
    w.fake.verdict = Verdict(decision="reject", reason="Garbled", revised_scene=REVISED)
    w.batch("ready", "ready")
    w.tick()
    assert service.latest_judgement(w.session, w.proposal.id, "cover").status == "rejected"


def test_tick_survives_a_judging_crash(w, monkeypatch) -> None:
    def broken(*a, **k):
        raise RuntimeError("database hiccup")

    monkeypatch.setattr(worker, "_judge_candidates", broken)
    w.batch("ready", "ready")
    [waiting] = w.batch("queued")  # the Comfy part of the tick submits it
    w.tick()  # no exception escapes
    with Session(w.engine) as s:
        assert s.get(Candidate, waiting.id).status == "submitted"
    assert w.comfy.submit_calls == 1 and w.fake.calls == []


def _b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


def test_export_uses_judge_pick(w, monkeypatch) -> None:
    first, second = w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="pick", index=1, reason="Best")
    w.tick()
    picked, other = (storage.file_path(w.proposal.id, c.print_file) for c in (second, first))
    assert picked.read_bytes() != other.read_bytes()

    record = docs.generate_docx(w.session, w.proposal.id, force=True, output_dir=w.db.tmp_path / "docx")
    with zipfile.ZipFile(w.db.tmp_path / "docx" / record.storage_key) as archive:
        media = [archive.read(name) for name in archive.namelist() if name.startswith("word/media/")]
    assert picked.read_bytes() in media and other.read_bytes() not in media

    printed: list[str] = []
    original = docs._markdown_to_print_html

    def capture(*args, **kwargs):
        html = original(*args, **kwargs)
        printed.append(html)
        return html

    monkeypatch.setattr(docs, "_markdown_to_print_html", capture)
    out = Path(tempfile.mkdtemp(prefix=".judge-pdf-", dir=Path(__file__).resolve().parents[1]))
    try:
        if chart_render.find_chromium() is None:
            pytest.skip("no Chromium")
        pdf = docs.generate_pdf(w.session, w.proposal.id, force=True, output_dir=out)
        assert (out / pdf.storage_key).is_file()
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert printed and all(_b64(picked) in html and _b64(other) not in html for html in printed)


def test_export_after_full_reject_has_no_cover_and_no_error(w) -> None:
    baseline = docs.generate_docx(w.session, w.proposal.id, force=True, output_dir=w.db.tmp_path / "before")
    w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="reject", reason="Garbled", revised_scene=REVISED)
    w.tick()
    assert w.judgements()[0].status == "rejected"
    record = docs.generate_docx(w.session, w.proposal.id, force=True, output_dir=w.db.tmp_path / "after")
    before = zipfile.ZipFile(w.db.tmp_path / "before" / baseline.storage_key).read("word/document.xml").decode()
    after = zipfile.ZipFile(w.db.tmp_path / "after" / record.storage_key).read("word/document.xml").decode()
    assert after.count("<pic:pic") == before.count("<pic:pic")
    html = docs.render_preview_html(w.session, w.proposal.id)
    assert '<img class="cover-art"' not in html


def test_owner_clear_does_not_rejudge_existing_batch(w) -> None:
    old = w.batch("ready")
    service.pick(w.session, w.proposal, "cover", old[0].id, picked_by="owner")
    w.batch("ready", "ready")  # settled, passed over because of the owner pick
    w.tick()
    assert w.fake.calls == []
    service.pick(w.session, w.proposal, "cover", None, actor="owner")  # the owner clears it
    assert w.slot().owner_reset_at is not None
    w.tick()
    w.tick()
    assert w.fake.calls == [] and w.judgements() == []


def test_owner_regenerate_after_clear_is_judged(w) -> None:
    old = w.batch("ready")
    service.pick(w.session, w.proposal, "cover", old[0].id, picked_by="owner")
    w.batch("ready", "ready")
    service.pick(w.session, w.proposal, "cover", None, actor="owner")
    w.tick()
    assert w.fake.calls == []
    queued = service.regenerate(w.session, w.proposal, "cover", SCENE, actor="owner")
    for index, candidate in enumerate(queued):
        candidate.status = "ready"
        w.session.add(candidate)
        processed = images.process(_png(40 * (index + 1)), slots.get("cover").final_ratio)
        for name, value in storage.write_candidate(w.proposal.id, candidate.id, processed).items():
            setattr(candidate, name, value)
    w.session.commit()
    w.tick()
    [call] = w.fake.calls
    assert call.scene == SCENE
    [verdict] = w.judgements()
    assert verdict.batch_id == queued[0].batch_id and verdict.status == "picked"


def test_worker_never_calls_retry_when_auto_retry_false(w) -> None:
    w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="reject", reason="Garbled", revised_scene=REVISED)
    for _ in range(4):
        w.tick()
    assert len(w.fake.calls) == 1
    w.session.expire_all()
    assert len(w.session.exec(select(Candidate)).all()) == 2


# --- the save path re-checks under a row lock (final review I2/I3) and one judgement per tick (M1) --------------

def test_owner_clear_during_call_skips_and_does_not_pick(w) -> None:
    w.batch("ready", "ready")
    _during(w, lambda s: service.pick(s, s.get(Proposal, w.proposal.id), "cover", None, picked_by="owner"))
    w.tick()
    assert len(w.fake.calls) == 1
    assert w.slot().approved_candidate_id is None and w.slot().picked_by is None
    [verdict] = w.judgements()
    assert verdict.status == "skipped" and verdict.candidate_id is None and "owner changed the cover" in verdict.reason


def test_owner_pick_between_the_judges_read_and_write_survives(w, monkeypatch) -> None:
    first, _ = w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="pick", index=1, reason="Best")
    original = worker._changed_during_call

    def owner_picks_after_the_read(session, proposal, row, batch_id):
        reason = original(session, proposal, row, batch_id)  # the judge has read the slot: nothing changed yet
        with Session(w.engine) as other:
            service.pick(other, other.get(Proposal, w.proposal.id), "cover", first.id, picked_by="owner")
        return reason

    monkeypatch.setattr(worker, "_changed_during_call", owner_picks_after_the_read)
    w.tick()
    assert (w.slot().approved_candidate_id, w.slot().picked_by) == (first.id, "owner")
    [verdict] = w.judgements()
    assert verdict.status == "skipped" and verdict.candidate_id is None and verdict.lease_owner is None


def test_review_started_during_call_skips(w, monkeypatch) -> None:
    w.batch("ready", "ready")
    w.fake.during = lambda: monkeypatch.setattr(adversarial, "review_in_progress", lambda *a: True)
    w.tick()
    assert len(w.fake.calls) == 1
    assert w.slot() is None or w.slot().approved_candidate_id is None
    [verdict] = w.judgements()
    assert verdict.status == "skipped" and "review" in verdict.reason


def test_judge_disabled_during_call_skips(w) -> None:
    w.batch("ready", "ready")
    _during(w, lambda s: s.add(AgentConfig(name="Art", agent_key="visual_art_director",
                                           settings_json=json.dumps({"cover_judge_enabled": False}))))
    w.tick()
    assert len(w.fake.calls) == 1
    assert w.slot() is None or w.slot().approved_candidate_id is None
    [verdict] = w.judgements()
    assert verdict.status == "skipped" and "no longer applies" in verdict.reason


def test_reject_after_an_owner_pick_during_call_is_skipped(w) -> None:
    first, _ = w.batch("ready", "ready")
    w.fake.verdict = Verdict(decision="reject", reason="Garbled", revised_scene=REVISED)
    _during(w, lambda s: service.pick(s, s.get(Proposal, w.proposal.id), "cover", first.id, picked_by="owner"))
    w.tick()
    assert (w.slot().approved_candidate_id, w.slot().picked_by) == (first.id, "owner")
    [verdict] = w.judgements()
    assert verdict.status == "skipped" and verdict.revised_scene is None


def test_one_judgement_per_tick(w) -> None:
    from tests.visual_fixtures import seed_standard

    w.batch("ready", "ready")
    other = seed_standard(w.session)
    batch_id = uuid4()
    for _ in range(2):
        candidate = Candidate(proposal_id=other.id, slot="cover", scene=SCENE, prompt="p", model="m", resolution="2K",
                              aspect_ratio=slots.get("cover").aspect_ratio, seed=1, status="ready", batch_id=batch_id)
        processed = images.process(_png(200), slots.get("cover").final_ratio)
        w.session.add(candidate)
        w.session.commit()
        for name, value in storage.write_candidate(other.id, candidate.id, processed).items():
            setattr(candidate, name, value)
        w.session.add(candidate)
        w.session.commit()
    w.tick()
    assert len(w.fake.calls) == 1 and len(w.judgements()) == 1
    w.tick()
    assert len(w.fake.calls) == 2 and {j.proposal_id for j in w.judgements()} == {w.proposal.id, other.id}
