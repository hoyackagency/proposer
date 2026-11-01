"""Bundle validation and immutable transcript import (Task 3)."""

import copy
import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

import app.core.db as db
from app.models import Client, Proposal, ProposalSource
from app.services import conch_import_service as svc
from app.services.conch_client import ConchError
from app.services.conch_import_service import (BundleInvalid, bundle_error_message, import_bundle, render_transcript,
                                               validate_bundle)
from tests.conch_fakes import make_bundle, revision_of

JOB = str(uuid4())
BIG = 10_000_000


@pytest.fixture
def session():
    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def proposal(session):
    client = Client(company_name="Acme")
    session.add(client)
    session.commit()
    row = Proposal(client_id=client.id, title="Bid")
    session.add(row)
    session.commit()
    return row


def _ok(bundle, **over):
    args = dict(job_id=bundle["job_id"], attempt=bundle["attempt"], revision=bundle["revision"], max_chars=BIG)
    args.update(over)
    validate_bundle(bundle, **args)


def test_401_utterance_bundle_keeps_the_last_requirement(session, proposal) -> None:
    last = "The system must export to SAP by March 3."
    bundle = make_bundle(JOB, utterances=401, last_text=last)
    _ok(bundle)
    assert render_transcript(bundle).endswith(last)
    assert len(render_transcript(bundle).splitlines()) == 401
    row = import_bundle(session, proposal_id=proposal.id, service_id="svc", bundle=bundle)
    assert last in row.text


def test_render_labels_and_timestamps() -> None:
    bundle = make_bundle(JOB, utterances=2)
    bundle["utterances"][1]["speaker_id"] = None
    assert render_transcript(bundle).splitlines() == ["[00:00:00] Alex: Synthetic utterance number 0.",
                                                      "[00:00:05] Unknown speaker: ..."]
    bundle["speakers"][1]["display_name"] = None
    bundle["utterances"][1]["speaker_id"] = "spk-2"
    assert "[00:00:05] SPEAKER_01: ..." in render_transcript(bundle)


def test_revision_mismatch_and_tampering_rejected() -> None:
    bundle = make_bundle(JOB)
    tampered = copy.deepcopy(bundle)
    tampered["utterances"][0]["text"] = "changed"
    with pytest.raises(BundleInvalid):
        _ok(tampered)
    with pytest.raises(BundleInvalid):
        _ok(bundle, revision="b" * 64)
    _ok(bundle, revision=None)


def test_float_forms_verify_without_coercion() -> None:
    bundle = make_bundle(JOB)
    assert bundle["utterances"][0]["start"] == 0.0
    wire = json.loads(json.dumps(bundle))
    _ok(wire)
    assert '"start": 0.0' in json.dumps(wire)


CASES = {
    "count_mismatch": (lambda: make_bundle(JOB, utterance_count=9), {}),
    "empty_text": (lambda: make_bundle(JOB, text="  \n"), {}),
    "duplicate_index": (lambda: _redo(lambda b: b["utterances"][1].update(index=0)), {}),
    "decreasing_start": (lambda: _redo(lambda b: b["utterances"][2].update(start=1.0, end=2.0)), {}),
    "negative_time": (lambda: _redo(lambda b: b["utterances"][0].update(start=-1.0)), {}),
    "end_before_start": (lambda: _redo(lambda b: b["utterances"][0].update(end=-0.5)), {}),
    "nan_time": (lambda: _nan(), {}),
    "unknown_speaker": (lambda: _redo(lambda b: b["utterances"][0].update(speaker_id="ghost")), {}),
    "unhashable_speaker": (lambda: _redo(lambda b: b["utterances"][0].update(speaker_id=["spk-1"])), {}),
    "huge_int_time": (lambda: _redo(lambda b: b["utterances"][0].update(start=10**400, end=10**401)), {}),
    "wrong_job": (lambda: make_bundle(JOB), {"job_id": str(uuid4())}),
    "wrong_attempt": (lambda: make_bundle(JOB, attempt=1), {"attempt": 2}),
    "schema_v2": (lambda: make_bundle(JOB, schema_version=2), {}),
    "missing_revision": (lambda: _no_revision(), {}),
}


def _redo(mutate):
    bundle = make_bundle(JOB)
    mutate(bundle)
    bundle["revision"] = revision_of(bundle)
    return bundle


def _nan():
    bundle = make_bundle(JOB)
    bundle["utterances"][0]["start"] = float("nan")
    return bundle


def _no_revision():
    bundle = make_bundle(JOB)
    del bundle["revision"]
    return bundle


@pytest.mark.parametrize("name", sorted(CASES))
def test_structural_checks(name) -> None:
    build, over = CASES[name]
    bundle = build()
    args = dict(job_id=JOB, attempt=bundle.get("attempt"), revision=None, max_chars=BIG)
    args.update(over)
    with pytest.raises(BundleInvalid):
        validate_bundle(bundle, **args)


def test_oversized_bundle_is_rejected_not_truncated() -> None:
    bundle = make_bundle(JOB, utterances=50)
    with pytest.raises(BundleInvalid, match=r"Transcript is larger than the import limit \(100 characters\)"):
        _ok(bundle, max_chars=100)


def test_import_is_idempotent_and_never_selects(session, proposal) -> None:
    bundle = make_bundle(JOB, last_text="Done.")
    first = import_bundle(session, proposal_id=proposal.id, service_id="svc", bundle=bundle)
    second = import_bundle(session, proposal_id=proposal.id, service_id="svc", bundle=bundle)
    session.commit()
    rows = session.exec(select(ProposalSource)).all()
    assert len(rows) == 1 and first.id == second.id
    row = rows[0]
    assert row.selected is False and row.kind == "conch_transcript" and row.position == 1
    assert row.title == "Synthetic call" and row.revision == bundle["revision"] and row.attempt == 1
    assert json.loads(row.bundle_json) == bundle and json.loads(row.warnings_json) == []
    assert row.duration_seconds == bundle["duration_seconds"]


def test_title_falls_back_and_position_increments(session, proposal) -> None:
    a = import_bundle(session, proposal_id=proposal.id, service_id="svc", bundle=make_bundle(JOB, title=None))
    b = import_bundle(session, proposal_id=proposal.id, service_id="svc",
                      bundle=make_bundle(str(uuid4()), title=None, source_filename=None))
    assert a.title == "call.wav" and b.title == "Meeting recording" and (a.position, b.position) == (1, 2)


def test_concurrent_insert_returns_the_existing_row(session, proposal, monkeypatch) -> None:
    bundle = make_bundle(JOB)
    winner = import_bundle(session, proposal_id=proposal.id, service_id="svc", bundle=bundle)
    session.commit()
    real = svc._find_existing
    calls = []

    def blind_first(*args, **kwargs):
        calls.append(1)
        return None if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(svc, "_find_existing", blind_first)
    again = import_bundle(session, proposal_id=proposal.id, service_id="svc", bundle=bundle)
    assert again.id == winner.id and len(calls) == 2
    assert len(session.exec(select(ProposalSource)).all()) == 1


def test_older_attempt_import_does_not_touch_newer_source(session, proposal) -> None:
    newer = import_bundle(session, proposal_id=proposal.id, service_id="svc", bundle=make_bundle(JOB, attempt=2))
    newer.selected, newer.reviewed_at = True, datetime.now(timezone.utc)
    session.commit()
    older = import_bundle(session, proposal_id=proposal.id, service_id="svc", bundle=make_bundle(JOB, attempt=1))
    session.commit()
    session.refresh(newer)
    assert older.id != newer.id and older.selected is False and older.reviewed_at is None
    assert newer.selected is True and newer.reviewed_at is not None and newer.attempt == 2


def test_bundle_error_messages() -> None:
    def msg(status, code, text="x"):
        return bundle_error_message(ConchError(text, status=status, code=code, retryable=False))

    message, retryable = msg(409, "TRANSCRIPT_NOT_READY")
    assert retryable is True and "not ready" in message.lower()
    message, retryable = msg(409, "LEGACY_TRANSCRIPT_AMBIGUOUS")
    assert retryable is False and "needs review in Conch" in message
    message, retryable = msg(422, "EMPTY_TRANSCRIPT")
    assert retryable is False and "not usable" in message
    message, retryable = msg(404, "NOT_FOUND")
    assert retryable is False and "revision no longer available" in message


def test_zero_utterances_rejected(session, proposal) -> None:
    bundle = make_bundle(JOB, utterances=0)
    assert bundle["revision"] == revision_of(bundle)
    with pytest.raises(BundleInvalid, match="The transcript has no spoken text"):
        _ok(bundle)
    assert session.exec(select(ProposalSource)).all() == []


def test_blank_utterances_rejected(session, proposal) -> None:
    bundle = make_bundle(JOB, utterances=2, last_text="   ")
    bundle["utterances"][0]["text"] = "\n\t "
    bundle["revision"] = revision_of(bundle)
    with pytest.raises(BundleInvalid, match="The transcript has no spoken text"):
        _ok(bundle)
    assert session.exec(select(ProposalSource)).all() == []
