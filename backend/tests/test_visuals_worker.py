"""Visuals worker: request -> scenes -> candidates -> one submission each -> polling -> files. Restart-safe."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from PIL import Image
from sqlalchemy import delete as sql_delete
from sqlmodel import Session, select

from app.models import Proposal
from app.models.visual import ProposalVisualCandidate as Candidate, ProposalVisualRequest as Request
from app.services.hermes_client import HermesError
from app.services.visuals import service, slots, storage, worker
from app.services.visuals.comfy import ComfyClient, ComfyError, ComfySubmitFailed, map_status
from app.services.visuals.config import VisualConfig
from tests.visual_fixtures import FakeComfy, gradient_png, seed_standard, visual_db  # noqa: F401

SCENE = "A commercial highway corridor at dusk with rows of roadway lights along a gently curving road."



class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **delta) -> None:
        self.t += timedelta(**delta)


def scenes_for(client, draft, requested, approved, cfg, *, timeout, scene_direction):
    return {key: (SCENE, "One record for every job" if key.startswith("concept") else None) for key in requested}


@pytest.fixture
def world(visual_db):
    comfy, clock = FakeComfy(), Clock()
    deps = worker.Deps(comfy=lambda: comfy, write_scenes=scenes_for, now=clock)
    return visual_db, comfy, clock, deps


def rows(engine, model, **where):
    with Session(engine) as s:
        query = select(model)
        for name, value in where.items():
            query = query.where(getattr(model, name) == value)
        return s.exec(query).all()


def test_happy_path_from_request_to_ready_files(world) -> None:
    db, comfy, clock, deps = world
    service.start_generation(db.session, db.proposal)
    worker.tick(db.engine, deps)
    assert rows(db.engine, Request)[0].status == "done"
    assert len(comfy.submitted) == 2 and all(c.status == "submitted" for c in rows(db.engine, Candidate))
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    ready = rows(db.engine, Candidate)
    assert all(c.status == "ready" and c.width == 1950 for c in ready)
    assert all(storage.file_path(db.proposal.id, c.print_file).is_file() for c in ready)
    db.session.expire_all()
    assert set(service.statuses(db.session, db.proposal.id).values()) == {"choose"}


def test_each_candidate_is_submitted_exactly_once(world) -> None:
    db, comfy, clock, deps = world
    comfy.default = "executing"
    service.start_generation(db.session, db.proposal)
    for _ in range(4):
        worker.tick(db.engine, deps)
        clock.advance(seconds=11)
    assert len(comfy.submitted) == 2
    assert all(c.status == "submitted" for c in rows(db.engine, Candidate))


def test_competing_worker_cannot_submit_an_already_claimed_candidate(world, monkeypatch) -> None:
    db, comfy, clock, deps = world
    service.start_generation(db.session, db.proposal)
    original_submit = comfy.submit

    def submit(prompt, **job):
        claimed = rows(db.engine, Candidate, status="submitting")
        assert len(claimed) == 1
        assert worker._submit_one(db.engine, deps, comfy, claimed[0].id)
        return original_submit(prompt, **job)

    monkeypatch.setattr(comfy, "submit", submit)
    worker.tick(db.engine, deps)
    assert len(comfy.submitted) == 2
    assert all(c.status == "submitted" for c in rows(db.engine, Candidate))


def test_submission_is_retried_then_fails(world) -> None:
    db, comfy, clock, deps = world
    comfy.fail_submit = 10_000
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    for _ in range(3):
        worker.tick(db.engine, deps)
        clock.advance(seconds=60)
    candidates = rows(db.engine, Candidate)
    assert all(c.status == "failed" and c.attempts == 3 and "Submission failed" in c.error for c in candidates)


def test_comfy_failure_marks_the_candidate_failed(world) -> None:
    db, comfy, clock, deps = world
    comfy.default = "non_retryable_error"
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    assert all(c.status == "failed" and "non_retryable_error" in c.error for c in rows(db.engine, Candidate))


def test_jobs_time_out_after_ninety_minutes(world) -> None:
    db, comfy, clock, deps = world
    comfy.default = "executing"
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)
    clock.advance(minutes=91)
    worker.tick(db.engine, deps)
    assert all(c.status == "failed" and c.error == "Timed out after 90 minutes" for c in rows(db.engine, Candidate))


def test_missing_comfy_key_fails_candidates_with_a_clear_message(world) -> None:
    db, comfy, clock, deps = world
    deps.comfy = lambda: None
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)
    assert all(c.status == "failed" and c.error == worker.NO_KEY for c in rows(db.engine, Candidate))


def test_art_direction_failure_retries_once_before_failing_without_candidates(world) -> None:
    db, comfy, clock, deps = world

    def down(*args, **kwargs):
        raise HermesError("Hermes is unreachable (ConnectError).")

    deps.write_scenes = down
    service.start_generation(db.session, db.proposal)
    worker.tick(db.engine, deps)
    request = rows(db.engine, Request)[0]
    assert request.status == "queued" and request.attempts == 1 and request.error is None
    assert request.started_at is None and request.finished_at is None and rows(db.engine, Candidate) == []
    worker.tick(db.engine, deps)
    db.session.expire_all()
    request = rows(db.engine, Request)[0]
    assert request.status == "failed" and request.attempts == 2 and "unreachable" in request.error
    assert rows(db.engine, Candidate) == []


def test_recover_requeues_writing_once_and_never_resubmits(world) -> None:
    db, comfy, clock, deps = world
    s, p = db.session, db.proposal
    s.add(Request(proposal_id=p.id, slots_json='["cover"]', status="writing", attempts=1))
    s.add(Request(proposal_id=p.id, slots_json='["banner_issues"]', status="writing", attempts=2))
    s.add(Candidate(proposal_id=p.id, slot="concept_1", scene=SCENE, prompt="p", model="m", resolution="2K",
                    aspect_ratio="16:9", seed=3, status="submitted", comfy_prompt_id="job-x", submitted_at=clock()))
    s.commit()
    worker.recover(db.engine)
    statuses = sorted((r.slots[0], r.status) for r in rows(db.engine, Request))
    assert statuses == [("banner_issues", "failed"), ("cover", "queued")]
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    collected = rows(db.engine, Candidate, comfy_prompt_id="job-x")[0]
    assert collected.status == "ready"
    assert all("Scene: " in prompt for prompt in comfy.submitted) and len(comfy.submitted) == 2  # only the re-queued cover


def test_worker_drops_retired_keys_from_stored_request(world) -> None:
    db, comfy, clock, deps = world
    asked: list[list[str]] = []

    def recording(client, draft, requested, approved, cfg, *, timeout, scene_direction):
        asked.append(list(requested))
        return scenes_for(client, draft, requested, approved, cfg, timeout=timeout, scene_direction=scene_direction)

    deps.write_scenes = recording
    s, p = db.session, db.proposal
    s.add(Request(proposal_id=p.id, slots_json='["cover", "banner_issues", "concept_1"]', status="queued"))  # left queued by the old build
    s.commit()
    worker.tick(db.engine, deps)
    assert asked == [["cover"]]  # the art director is asked for the cover only
    assert rows(db.engine, Request)[0].status == "done"
    assert {c.slot for c in rows(db.engine, Candidate)} == {"cover"} and len(comfy.submitted) == 2
    s.expire_all()
    assert set(service.slot_rows(s, p.id)) == {"cover"}  # no scene row for a retired key
    s.add(Request(proposal_id=p.id, slots_json='["banner_solutions"]', status="queued"))  # nothing active left to write
    s.commit()
    worker.tick(db.engine, deps)
    assert asked == [["cover"]]  # no second art-director call
    assert [r.status for r in rows(db.engine, Request)] == ["done", "done"] and len(rows(db.engine, Candidate)) == 2


def test_in_flight_cap(world, monkeypatch) -> None:
    db, comfy, clock, deps = world
    monkeypatch.setattr(worker, "MAX_IN_FLIGHT", 1)
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    comfy.default = "executing"
    worker.tick(db.engine, deps)
    assert len(comfy.submitted) == 1


def test_result_for_a_deleted_proposal_leaves_no_files(world) -> None:
    db, comfy, clock, deps = world
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)

    def delete_everything():
        with Session(db.engine) as s:
            s.delete(s.get(Proposal, db.proposal.id))  # the database cascades the visual rows (WS15)
            s.commit()

    comfy.on_fetch = delete_everything
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    folder = storage.proposal_dir(db.proposal.id)
    assert not folder.exists()  # not even the empty directory write_candidate recreated


def test_run_worker_returns_when_stopped(world) -> None:
    import threading

    db, comfy, clock, deps = world
    stop = threading.Event()
    stop.set()
    worker.run_worker(db.engine, stop, deps)


# --- Rulings R12 and R13: a failure the worker did not foresee settles the candidate; it is never polled forever ---


def logged_failures(caplog) -> list:
    """The worker's logged exceptions (records that carry a traceback)."""
    return [record for record in caplog.records if record.name == worker.LOG.name and record.exc_info]


def test_unexpected_error_collecting_the_image_fails_the_candidate(world, caplog) -> None:
    db, comfy, clock, deps = world
    fetches: list[int] = []

    def unexpected_output_shape():
        fetches.append(1)
        raise TypeError("'NoneType' object is not iterable")

    comfy.on_fetch = unexpected_output_shape
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    candidates = rows(db.engine, Candidate)
    assert len(candidates) == 2
    assert all(c.status == "failed" and c.error.startswith("Could not collect the image") for c in candidates)
    assert [record.exc_info[0] for record in logged_failures(caplog)] == [TypeError, TypeError]
    clock.advance(seconds=60)
    worker.tick(db.engine, deps)
    assert len(fetches) == 2  # one fetch per candidate; a failed candidate is not fetched again


def test_unexpected_error_processing_the_image_fails_the_candidate_and_leaves_no_files(world, monkeypatch, caplog) -> None:
    db, comfy, clock, deps = world
    calls: list[int] = []

    def bomb(raw, final_ratio):
        calls.append(1)
        raise Image.DecompressionBombError("Image size exceeds the limit")  # neither a ValueError nor an OSError

    monkeypatch.setattr(worker.images, "process", bomb)
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    candidates = rows(db.engine, Candidate)
    assert len(candidates) == 2
    assert all(c.status == "failed" and c.error.startswith("Could not process the image") for c in candidates)
    folder = storage.proposal_dir(db.proposal.id)
    assert not folder.exists()  # not even the empty directory write_candidate recreated
    assert [record.exc_info[0] for record in logged_failures(caplog)] == [Image.DecompressionBombError] * 2
    clock.advance(seconds=60)
    worker.tick(db.engine, deps)
    assert len(calls) == 2  # one attempt per candidate; a failed candidate is not processed again


def test_failed_processing_removes_partly_written_files(world, monkeypatch) -> None:
    db, comfy, clock, deps = world

    def disk_fills_after_the_print(proposal_id, candidate_id, processed, *, owner=None):
        folder = storage.proposal_dir(proposal_id, owner=owner)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{candidate_id}.print.jpg").write_bytes(processed.print_jpeg)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(worker.storage, "write_candidate", disk_fills_after_the_print)
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    candidates = rows(db.engine, Candidate)
    assert len(candidates) == 2
    assert all(c.status == "failed" and c.error.startswith("Could not process the image") for c in candidates)
    assert list(storage.proposal_dir(db.proposal.id).iterdir()) == []


def test_comfy_outage_while_collecting_keeps_polling_until_the_timeout(world) -> None:
    db, comfy, clock, deps = world

    def outage():
        raise ComfyError("Comfy Cloud is unreachable (ConnectError)")

    comfy.on_fetch = outage
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    assert all(c.status == "submitted" for c in rows(db.engine, Candidate))  # an outage does not fail a paid job
    clock.advance(minutes=91)
    worker.tick(db.engine, deps)
    assert all(c.status == "failed" and c.error == "Timed out after 90 minutes" for c in rows(db.engine, Candidate))


# --- Ruling R17: an unexpected error while submitting fails that one candidate; it must not stall the worker ---


def test_unexpected_submit_error_fails_one_candidate_and_the_worker_carries_on(world, caplog) -> None:
    db, comfy, clock, deps = world
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)  # two jobs are now at Comfy, due for their first poll in ten seconds
    first_batch = {c.id for c in rows(db.engine, Candidate)}
    assert {c.status for c in rows(db.engine, Candidate)} == {"submitted"}

    real_submit, calls = comfy.submit, []

    def breaks_on_the_first_call(prompt, **job):
        calls.append(prompt)
        if len(calls) == 1:
            raise RuntimeError("unexpected reply shape")  # not a ComfyError
        return real_submit(prompt, **job)

    comfy.submit = breaks_on_the_first_call
    # A second cover batch (regenerate would be refused while the first is in flight).
    service.queue_candidates(db.session, db.proposal.id, "cover", SCENE, VisualConfig())
    db.session.commit()
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    second_batch = [c for c in rows(db.engine, Candidate) if c.id not in first_batch]
    failed = [c for c in second_batch if c.status == "failed"]
    waiting = [c for c in second_batch if c.status == "submitted"]
    assert len(failed) == 1 and len(waiting) == 1  # the submit loop went on to the next candidate
    assert failed[0].error == "Submission failed: unexpected reply shape"
    assert failed[0].attempts == 1 and failed[0].comfy_prompt_id is None  # failed at once; no retry
    assert [record.exc_info[0] for record in logged_failures(caplog)] == [RuntimeError]
    first = [c for c in rows(db.engine, Candidate) if c.id in first_batch]
    assert len(first) == 2 and all(c.status == "ready" for c in first)  # polling still ran in the same tick

    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    assert rows(db.engine, Candidate, id=waiting[0].id)[0].status == "ready"
    assert rows(db.engine, Candidate, id=failed[0].id)[0].status == "failed"
    assert len(calls) == 2  # the failed candidate was not submitted again


# --- Ruling R18: a submit that may have queued a paid job is never retried ---


def test_an_unconfirmed_submit_is_never_retried(world, caplog) -> None:
    db, comfy, clock, deps = world
    calls: list[str] = []

    def unconfirmed(prompt, **job):
        calls.append(prompt)
        raise ComfySubmitFailed("Comfy Cloud did not answer before the timeout")  # Comfy may have queued the job

    comfy.submit = unconfirmed
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    for _ in range(4):
        worker.tick(db.engine, deps)
        clock.advance(seconds=60)  # far past any backoff
    candidates = rows(db.engine, Candidate)
    assert len(candidates) == 2
    assert all(c.status == "failed" and c.attempts == 1 and c.comfy_prompt_id is None for c in candidates)
    assert all(c.error == "Submission failed: Comfy Cloud did not answer before the timeout" for c in candidates)
    assert len(calls) == 2  # one submit per candidate; a retry could queue and charge a second job
    warnings = " ".join(r.getMessage() for r in caplog.records if r.name == worker.LOG.name and r.levelname == "WARNING")
    assert all(str(c.id) in warnings for c in candidates)


# --- Final review I2: the key never reaches a candidate's error text (so the panel and the MCP last_error) or the log ---


def test_a_comfy_reply_that_echoes_the_key_never_reaches_the_candidate_or_the_log(world, caplog, monkeypatch) -> None:
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "comfyui_model", "gemini-3-pro-image-preview")
    db, comfy, clock, deps = world
    secret = "sk-live-9f8e7d6c5b4a3210"

    def echoes_the_request(request):
        # parsed and re-serialised with sorted keys, so extra_data (which holds the key) comes first
        return httpx.Response(400, text=json.dumps(json.loads(request.content), sort_keys=True))

    deps.comfy = lambda: ComfyClient("https://cloud.test", secret, transport=httpx.MockTransport(echoes_the_request))
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)
    candidates = rows(db.engine, Candidate)
    assert len(candidates) == 2
    assert all(c.status == "failed" and c.error.startswith("Submission failed: Comfy Cloud returned HTTP 400") for c in candidates)
    assert all("api_key_comfy_org" in c.error and secret not in c.error for c in candidates)
    assert "not retried" in caplog.text and secret not in caplog.text


# --- Final review I3: an unexpected error after the claim fails the request; it must not wedge it in "writing" ---


def raises_once(real, error):
    """Wrap a function so its first call raises `error` and later calls go through."""
    calls: list[int] = []

    def wrapper(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise error
        return real(*args, **kwargs)

    return wrapper


@pytest.mark.parametrize("target", [
    pytest.param("standard_draft", id="first read after the claim"),
    pytest.param("slot_rows", id="later read after the claim"),
    pytest.param("queue_candidates", id="applying the scenes"),
])
def test_an_unexpected_error_after_the_claim_fails_the_request_and_a_new_generate_is_accepted(world, monkeypatch, caplog, target) -> None:
    db, comfy, clock, deps = world
    first = service.start_generation(db.session, db.proposal)
    monkeypatch.setattr(service, target, raises_once(getattr(service, target), RuntimeError("connection lost")))
    worker.tick(db.engine, deps)
    request = rows(db.engine, Request, id=first.id)[0]
    assert request.status == "failed" and request.error == "The visuals request failed unexpectedly"
    assert request.finished_at is not None
    assert rows(db.engine, Candidate) == [] and rows(db.engine, service.ProposalVisualSlot) == []  # one transaction: nothing partial
    [record] = logged_failures(caplog)  # where it failed is logged, with the kind of error and not its words
    assert record.getMessage() == f"visuals request {first.id} failed unexpectedly (RuntimeError)"
    assert record.exc_info[0] is RuntimeError and "in _process_request" in caplog.text and "connection lost" not in caplog.text
    db.session.expire_all()
    assert service.active_request(db.session, db.proposal.id) is None

    second = service.start_generation(db.session, db.proposal)  # not a 409: the failed request no longer holds the proposal
    worker.tick(db.engine, deps)
    assert second.id != first.id and rows(db.engine, Request, id=second.id)[0].status == "done"
    assert len(rows(db.engine, Candidate)) == 2 and len(comfy.submitted) == 2


# --- Final review M3: a delete that lands between _update's read and its write is not an error ---


def test_a_candidate_deleted_between_the_read_and_the_write_is_not_an_error(world, monkeypatch) -> None:
    """The UPDATE then matches no row. The StaleDataError used to escape the tick, leave the files just written behind
    and skip the rest of that tick's polls."""
    db, comfy, clock, deps = world
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)  # two jobs are now at Comfy
    doomed: list = []

    class DeletedByAnotherRequest(Session):
        def commit(self) -> None:
            ready = next((o for o in self.dirty if isinstance(o, Candidate) and o.status == "ready"), None)
            if ready is not None and not doomed:
                doomed.append(ready.id)
                with db.engine.begin() as other:  # the owner deletes the proposal in a transaction of its own
                    other.execute(sql_delete(Candidate.__table__).where(Candidate.__table__.c.id == ready.id))
            super().commit()

    monkeypatch.setattr(worker, "Session", DeletedByAnotherRequest)
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)  # must not raise
    survivors = rows(db.engine, Candidate)
    assert len(doomed) == 1 and [c.id for c in survivors] != doomed and len(survivors) == 1
    assert survivors[0].status == "ready"  # the other candidate was still polled in the same tick
    left = sorted(path.name for path in storage.proposal_dir(db.proposal.id).iterdir())
    assert left and all(name.startswith(str(survivors[0].id)) for name in left)  # nothing is left for the deleted one


# --- Spec §5.9: a Comfy 402 stops submissions and says "credits" on every surface ---


def test_worker_stops_after_402_and_fails_queued_without_submit(world, caplog) -> None:
    db, comfy, clock, deps = world
    service.regenerate(db.session, db.proposal, "cover", SCENE)
    worker.tick(db.engine, deps)  # two paid jobs are at Comfy
    paid = {c.id for c in rows(db.engine, Candidate)}
    assert len(paid) == 2 and comfy.submit_calls == 2
    service.queue_candidates(db.session, db.proposal.id, "cover", SCENE, VisualConfig())  # two more, not yet submitted
    db.session.commit()
    comfy.credits_exhausted = True
    clock.advance(seconds=11)
    worker.tick(db.engine, deps)
    fresh = [c for c in rows(db.engine, Candidate) if c.id not in paid]
    assert len(fresh) == 2
    assert all(c.status == "failed" and c.error == worker.CREDITS_MESSAGE and c.comfy_prompt_id is None for c in fresh)
    assert comfy.submit_calls == 3  # one refused call; the second queued candidate was never offered to Comfy
    assert all(c.status == "ready" for c in rows(db.engine, Candidate) if c.id in paid)  # paid jobs were still polled in the same tick
    assert logged_failures(caplog) == []  # a refusal is a warning, not a traceback
    assert service.credits_exhausted() is True


def test_request_marked_failed_with_credits_message(world) -> None:
    db, comfy, clock, deps = world
    other = seed_standard(db.session)
    service.regenerate(db.session, other, "cover", SCENE)  # another proposal's two queued candidates, same account
    comfy.credits_exhausted = True
    request = service.start_generation(db.session, db.proposal)
    worker.tick(db.engine, deps)  # scenes written, two candidates queued, the first submit of the tick is refused
    stored = rows(db.engine, Request, id=request.id)[0]
    assert (stored.status, stored.error) == ("failed", worker.CREDITS_MESSAGE) and stored.finished_at is not None
    assert len(rows(db.engine, Candidate)) == 4
    assert all(c.status == "failed" and c.error == worker.CREDITS_MESSAGE and c.comfy_prompt_id is None for c in rows(db.engine, Candidate))
    assert comfy.submit_calls == 1
    assert service.latest_request(db.session, other.id) is None  # nothing to flip for a regenerate-only proposal
    db.session.expire_all()
    assert service.active_request(db.session, db.proposal.id) is None
    assert service.state(db.session, db.proposal)["request"]["error"] == worker.CREDITS_MESSAGE  # what the panel's status line, the MCP hint and the pool runner print


def test_scene_writer_and_renderer_receive_the_same_workspace_direction(world):
    from app.schemas.org_settings import VisualsSettings
    from app.services import settings_store

    db, comfy, _, deps = world
    visuals = VisualsSettings(style_prompt="Ink on cream paper.", scene_direction="Trace the work between each depot.")
    settings_store.write_group(db.session, db.proposal.organization_id, "visuals", visuals,
                               expected_version=None, actor=settings_store.SIGN_IN_OFF)
    directions = []

    def record(*args, **kwargs):
        directions.append(kwargs["scene_direction"])
        return scenes_for(*args, **kwargs)

    deps.write_scenes = record
    service.start_generation(db.session, db.proposal)
    worker.tick(db.engine, deps)
    assert directions == [visuals.scene_direction]
    assert len(comfy.submitted) == 2
    assert all(prompt.startswith(visuals.style_prompt) and visuals.scene_direction in prompt for prompt in comfy.submitted)
