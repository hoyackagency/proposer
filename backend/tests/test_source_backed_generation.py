"""Generate from an immutable definition snapshot through the existing writer (Task 7, guide §7 steps 4-6)."""

import json
import threading
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.services.proposal_writer_service as pws
from app.core.config import get_settings
from app.core.db import get_session, make_engine
from app.main import app
from app.models import AgentRun, Client, Proposal, ProposalSource, QARecord
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.schemas.proposal_writer import ProposalSectionRegenerateRequest, ProposalWriterRequest
from app.services import hermes_client
from app.services.adversarial.packet import build_packet
from app.services.proposal_definition import DefinitionInput, compose_definition, create_snapshot, writer_qa_records
from tests.test_exhibits_writer import FAKE_LLM, FIXED_SETTINGS, writer_draft

REQUIREMENT = "The system must export to SAP by March 3."
T_REVIEWED = "2026-10-31T12:00:00+00:00"


def transcript_text(utterances: int = 401, last: str = REQUIREMENT) -> str:
    lines = [f"[00:{i // 60:02}:{i % 60:02}] Alex: utterance number {i} about the intake workflow." for i in range(utterances - 1)]
    lines.append(f"[01:00:00] Sam: {last}")
    return "\n".join(lines)


def _writer_mocks(monkeypatch) -> None:
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request, role="writer", **_: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)


class Capture:
    """A stub _run_writer_tasks that records the real writer context (via _proposal_context) per run."""

    def __init__(self, before=None) -> None:
        self.contexts: dict[UUID | None, str] = {}
        self.qa: dict[UUID | None, list[tuple[str, str]]] = {}
        self.before = before

    def __call__(self, proposal, client, qa_records, pricing, request, run_id=None, engine_facts=None, *, session, today=None):
        context = pws._proposal_context(proposal, client, list(qa_records), pricing, request, session=session)
        self.contexts[run_id] = context
        self.qa[run_id] = [(r.question_key, r.answer) for r in qa_records]
        if self.before:
            self.before(context)
        return writer_draft()

    @property
    def last(self) -> str:
        return list(self.contexts.values())[-1]


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)

    def override():
        with Session(engine) as session:
            yield session

    _writer_mocks(monkeypatch)
    app.dependency_overrides[get_session] = override
    yield TestClient(app), engine
    app.dependency_overrides.pop(get_session, None)
    engine.dispose()


def make_proposal(engine) -> UUID:
    with Session(engine) as session:
        client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Pilot")
        session.add(proposal)
        session.commit()
        session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="budget", question="Budget?",
                             answer="About 50k"))
        session.commit()
        return proposal.id


def add_source(engine, proposal_id: UUID, *, kind: str = "conch_transcript", text: str | None = None,
               title: str = "Kickoff", position: int = 1) -> UUID:
    from datetime import datetime

    with Session(engine) as session:
        row = ProposalSource(proposal_id=proposal_id, kind=kind, title=title, text=text or transcript_text(),
                             revision="b" * 64, service_id="conch" if kind == "conch_transcript" else None,
                             job_id=str(uuid4()) if kind == "conch_transcript" else None, attempt=1 if kind == "conch_transcript" else None,
                             duration_seconds=3600.0, warnings_json="[]", selected=True, position=position,
                             reviewed_at=datetime.fromisoformat(T_REVIEWED))
        session.add(row)
        session.commit()
        return row.id


def snapshot_via_api(http: TestClient, proposal_id: UUID) -> dict:
    base = f"/api/v1/proposals/{proposal_id}"
    preview = http.get(f"{base}/definition").json()
    created = http.post(f"{base}/definition/snapshots", json={"expected_hash": preview["definition_hash"]})
    assert created.status_code == 201, created.text
    return created.json()


def generate(http: TestClient, proposal_id: UUID, **body):
    return http.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input", json=body)


def meeting_notes_rows(engine, proposal_id: UUID) -> list[QARecord]:
    with Session(engine) as session:
        return list(session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id,
                                                        QARecord.question_key == "meeting_notes")).all())


def test_input_text_and_snapshot_are_mutually_exclusive(env, monkeypatch) -> None:
    http, engine = env
    monkeypatch.setattr(pws, "_run_writer_tasks", Capture())
    proposal_id = make_proposal(engine)
    add_source(engine, proposal_id)
    snapshot = snapshot_via_api(http, proposal_id)

    both = generate(http, proposal_id, input_text="notes", definition_snapshot_id=snapshot["id"])
    neither = generate(http, proposal_id)
    assert both.status_code == 422 and neither.status_code == 422
    with Session(engine) as session:
        assert session.exec(select(AgentRun)).all() == []
    assert meeting_notes_rows(engine, proposal_id) == []


def test_legacy_input_text_path_is_unchanged(env, monkeypatch) -> None:
    http, engine = env
    capture = Capture()
    monkeypatch.setattr(pws, "_run_writer_tasks", capture)
    proposal_id = make_proposal(engine)

    response = generate(http, proposal_id, input_text="Pasted discovery notes.\x00", force_llm=True)
    assert response.status_code == 200, response.text
    rows = meeting_notes_rows(engine, proposal_id)
    assert [(r.answer, r.source, r.question) for r in rows] == [("Pasted discovery notes.", "pasted-input",
                                                                   "Meeting notes and requirements")]
    assert "- Meeting notes and requirements: Pasted discovery notes." in capture.last
    with Session(engine) as session:
        run = session.get(AgentRun, UUID(response.json()["id"]))
        assert "definition_snapshot_id" not in json.loads(run.input_json)
        assert session.exec(select(ProposalDefinitionSnapshot)).all() == []

    again = generate(http, proposal_id, input_text="Replaced notes.", force_llm=True)
    assert again.status_code == 200
    assert [r.answer for r in meeting_notes_rows(engine, proposal_id)] == ["Replaced notes."]


def test_snapshot_text_reaches_the_writer_and_is_linked_to_the_run(env, monkeypatch) -> None:
    http, engine = env
    capture = Capture()
    monkeypatch.setattr(pws, "_run_writer_tasks", capture)
    proposal_id = make_proposal(engine)
    add_source(engine, proposal_id)
    snapshot = snapshot_via_api(http, proposal_id)

    response = generate(http, proposal_id, definition_snapshot_id=snapshot["id"], force_llm=True)
    assert response.status_code == 200, response.text
    run_id = UUID(response.json()["id"])
    assert REQUIREMENT in capture.contexts[run_id]
    assert ("meeting_notes", transcript_text()) not in capture.qa[run_id]  # the snapshot, not the bare transcript
    with Session(engine) as session:
        stored = session.get(ProposalDefinitionSnapshot, UUID(snapshot["id"]))
        run = session.get(AgentRun, run_id)
        assert capture.qa[run_id][-1] == ("meeting_notes", stored.text)
        assert stored.agent_run_id == run.id
        assert json.loads(run.input_json)["definition_snapshot_id"] == str(stored.id)
        assert run.status == "completed"
    assert meeting_notes_rows(engine, proposal_id) == []


def test_generate_twice_does_not_duplicate_transcript_or_prior_input(env, monkeypatch) -> None:
    http, engine = env
    capture = Capture()
    monkeypatch.setattr(pws, "_run_writer_tasks", capture)
    proposal_id = make_proposal(engine)
    # A legacy Generate left a meeting_notes row whose text is the frontend's combined General Input block.
    legacy = generate(http, proposal_id, input_text="## General Input\n\nOld pasted notes.", force_llm=True)
    assert legacy.status_code == 200
    add_source(engine, proposal_id)

    first = generate(http, proposal_id, definition_snapshot_id=snapshot_via_api(http, proposal_id)["id"], force_llm=True)
    second = generate(http, proposal_id, definition_snapshot_id=snapshot_via_api(http, proposal_id)["id"], force_llm=True)
    assert first.status_code == second.status_code == 200
    context = capture.contexts[UUID(second.json()["id"])]
    assert context.count(REQUIREMENT) == 1
    assert context.count("utterance number 0 about") == 1
    assert "General Input" not in context and "Old pasted notes." not in context
    # The legacy row is untouched: source-backed generation never writes meeting_notes.
    assert [r.answer for r in meeting_notes_rows(engine, proposal_id)] == ["## General Input\n\nOld pasted notes."]


def test_concurrent_generations_keep_their_own_snapshots(tmp_path, monkeypatch) -> None:
    _writer_mocks(monkeypatch)
    engine = make_engine(f"sqlite:///{tmp_path / 'race.db'}")
    SQLModel.metadata.create_all(engine)
    proposal_id = make_proposal(engine)
    note_a = add_source(engine, proposal_id, kind="notes", text="ALPHA-ONLY requirement", title="A")
    note_b = add_source(engine, proposal_id, kind="notes", text="BRAVO-ONLY requirement", title="B", position=2)
    snapshots = {}
    with Session(engine) as session:
        from app.services import company_profile

        company_profile.get_profile(session)  # seeded once here, as at startup: a lazy first read is not under test
        for name, keep in (("a", note_a), ("b", note_b)):
            for source in session.exec(select(ProposalSource).where(ProposalSource.proposal_id == proposal_id)).all():
                source.selected = source.id == keep
                session.add(source)
            session.commit()
            snapshot = create_snapshot(session, proposal_id, compose_definition(session, proposal_id).definition_hash)
            snapshots[name] = DefinitionInput(snapshot.id, snapshot.text)
    barrier = threading.Barrier(2, timeout=20)
    capture = Capture(before=lambda _context: barrier.wait())
    monkeypatch.setattr(pws, "_run_writer_tasks", capture)
    runs, errors = {}, []

    def worker(name: str) -> None:
        try:
            with Session(engine) as session:
                run = pws.run_proposal_writer(session, proposal_id, ProposalWriterRequest(force_llm=True),
                                              definition=snapshots[name])
                runs[name] = run.id
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    assert "ALPHA-ONLY" in capture.contexts[runs["a"]] and "BRAVO-ONLY" not in capture.contexts[runs["a"]]
    assert "BRAVO-ONLY" in capture.contexts[runs["b"]] and "ALPHA-ONLY" not in capture.contexts[runs["b"]]
    with Session(engine) as session:
        for name in ("a", "b"):
            run = session.get(AgentRun, runs[name])
            assert json.loads(run.input_json)["definition_snapshot_id"] == str(snapshots[name].snapshot_id)
            assert session.get(ProposalDefinitionSnapshot, snapshots[name].snapshot_id).agent_run_id == run.id
            assert writer_qa_records(session, proposal_id, run)[-1].answer == snapshots[name].text
        assert session.exec(select(QARecord).where(QARecord.question_key == "meeting_notes")).all() == []
    engine.dispose()


def test_writer_failure_keeps_the_snapshot(env, monkeypatch) -> None:
    http, engine = env

    def boom(*args, **kwargs):
        raise RuntimeError("synthetic gateway failure")

    monkeypatch.setattr(pws, "_run_writer_tasks", boom)
    proposal_id = make_proposal(engine)
    add_source(engine, proposal_id)
    snapshot = snapshot_via_api(http, proposal_id)

    response = generate(http, proposal_id, definition_snapshot_id=snapshot["id"], force_llm=True)
    assert response.status_code == 502
    with Session(engine) as session:
        run = session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal_id)).one()
        assert run.status == "failed"
        assert session.get(ProposalDefinitionSnapshot, UUID(snapshot["id"])).agent_run_id == run.id
        assert json.loads(run.input_json)["definition_snapshot_id"] == snapshot["id"]
    assert meeting_notes_rows(engine, proposal_id) == []


def test_oversized_definition_fails_loudly_and_keeps_snapshot(env, monkeypatch) -> None:
    http, engine = env
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", 1000)
    sent = []

    def through_the_size_guard(context: str) -> None:
        sent.append(context)
        hermes_client.check_message_sizes([{"role": "user", "content": context}])

    monkeypatch.setattr(pws, "_run_writer_tasks", Capture(before=through_the_size_guard))
    proposal_id = make_proposal(engine)
    add_source(engine, proposal_id)
    snapshot = snapshot_via_api(http, proposal_id)

    response = generate(http, proposal_id, definition_snapshot_id=snapshot["id"], force_llm=True)
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert "1,000 characters" in detail and "Nothing was sent" in detail
    with Session(engine) as session:
        stored = session.get(ProposalDefinitionSnapshot, UUID(snapshot["id"]))
        run = session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal_id)).one()
        assert run.status == "failed" and stored.agent_run_id == run.id
        # Nothing was sliced to fit: the whole snapshot (and the last utterance) reached the guard.
        assert stored.text in sent[0] and sent[0].count(REQUIREMENT) == 1
        assert stored.text.rstrip().endswith(REQUIREMENT)


def test_regenerate_and_review_packet_read_the_runs_snapshot(env, monkeypatch) -> None:
    http, engine = env
    capture = Capture()
    monkeypatch.setattr(pws, "_run_writer_tasks", capture)
    proposal_id = make_proposal(engine)
    add_source(engine, proposal_id)
    snapshot = snapshot_via_api(http, proposal_id)
    response = generate(http, proposal_id, definition_snapshot_id=snapshot["id"], force_llm=True)
    assert response.status_code == 200, response.text
    run_id = UUID(response.json()["id"])
    with Session(engine) as session:
        session.add(QARecord(proposal_id=proposal_id, section="discovery", question_key="meeting_notes",
                             question="Meeting notes and requirements", answer="STALE LEGACY NOTES", source="pasted-input"))
        session.commit()
        stored = session.get(ProposalDefinitionSnapshot, UUID(snapshot["id"]))
        run = session.get(AgentRun, run_id)
        proposal = session.get(Proposal, proposal_id)

        answers = [r.answer for r in writer_qa_records(session, proposal_id, run)]
        assert stored.text in answers and "STALE LEGACY NOTES" not in answers
        packet = build_packet(session, proposal, json.loads(run.output_json), str(run.id))
        discovery = "\n".join(d["text"] for d in packet["documents"] if d["kind"] == "discovery")
        assert REQUIREMENT in discovery and "STALE LEGACY NOTES" not in discovery
        again = build_packet(session, proposal, json.loads(run.output_json), str(run.id))
        assert again["content_sha256"] == packet["content_sha256"]

        regenerated = pws.regenerate_proposal_section(
            session, proposal_id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
        fresh = capture.contexts[UUID(json.loads(regenerated.input_json)["source_regeneration_run_id"])]
        assert REQUIREMENT in fresh and "STALE LEGACY NOTES" not in fresh
        regenerated_answers = [r.answer for r in writer_qa_records(session, proposal_id, regenerated)]
        assert stored.text in regenerated_answers and "STALE LEGACY NOTES" not in regenerated_answers
        # The snapshot stays linked to the Generate run, not the regeneration's internal run.
        session.refresh(stored)
        assert stored.agent_run_id == run_id


def test_snapshot_of_another_proposal_is_404(env, monkeypatch) -> None:
    http, engine = env
    monkeypatch.setattr(pws, "_run_writer_tasks", Capture())
    first, second = make_proposal(engine), make_proposal(engine)
    add_source(engine, first)
    snapshot = snapshot_via_api(http, first)

    response = generate(http, second, definition_snapshot_id=snapshot["id"], force_llm=True)
    assert response.status_code == 404
    missing = generate(http, second, definition_snapshot_id=str(uuid4()), force_llm=True)
    assert missing.status_code == 404
    with Session(engine) as session:
        assert session.exec(select(AgentRun)).all() == []
        assert session.get(ProposalDefinitionSnapshot, UUID(snapshot["id"])).agent_run_id is None


def test_unhandled_writer_failure_rolls_back_pending_changes_but_keeps_the_snapshot(env, monkeypatch) -> None:
    http, engine = env
    monkeypatch.setattr(pws, "_run_writer_tasks", Capture())

    def leak_then_fail(session, proposal_id, proposal, client, qa_records, pricing, request, run, started, **kwargs):
        # A branch writer (Gov/Planning/Thunderstaff) rewrote the run's input without the snapshot id and left a
        # change pending, then failed without handling it.
        run.input_json = json.dumps({"variant": "branch"})
        proposal.title = "LEAKED PENDING CHANGE"
        session.add_all([run, proposal])
        raise RuntimeError("synthetic failure outside the writer's own handler")

    monkeypatch.setattr(pws, "_write_run", leak_then_fail)
    proposal_id = make_proposal(engine)
    add_source(engine, proposal_id)
    snapshot = snapshot_via_api(http, proposal_id)

    response = generate(http, proposal_id, definition_snapshot_id=snapshot["id"], force_llm=True)
    assert response.status_code == 502
    with Session(engine) as session:
        assert session.get(Proposal, proposal_id).title == "Pilot"
        run = session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal_id)).one()
        assert session.get(ProposalDefinitionSnapshot, UUID(snapshot["id"])).agent_run_id == run.id
        assert json.loads(run.input_json)["definition_snapshot_id"] == snapshot["id"]


def test_legacy_pricing_regeneration_keeps_the_unordered_qa_read(env, monkeypatch) -> None:
    http, engine = env
    monkeypatch.setattr(pws, "_run_writer_tasks", Capture())
    proposal_id = make_proposal(engine)
    with Session(engine) as session:
        for n in (9, 3, 7):  # insertion order differs from id order
            session.add(QARecord(id=UUID(int=n), proposal_id=proposal_id, section="discovery", question_key=f"k{n}",
                                 question=f"Q{n}", answer=f"A{n}"))
            session.commit()
    assert generate(http, proposal_id, input_text="Legacy notes.", force_llm=True).status_code == 200
    seen = []

    def pricing(proposal, client, qa_records, *args, **kwargs):
        seen.append([r.question_key for r in qa_records])
        return writer_draft().pricing_model

    monkeypatch.setattr(pws, "_run_pricing_modeler", pricing)
    with Session(engine) as session:
        unordered = [r.question_key for r in session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id)).all()]
        assert unordered != sorted(unordered, key=lambda key: session.exec(
            select(QARecord).where(QARecord.question_key == key)).one().id)  # the fixture really differs
        latest = pws._latest_writer_run(session, proposal_id)
        assert [r.question_key for r in writer_qa_records(session, proposal_id, latest, ordered=False)] == unordered
        pws.regenerate_proposal_section(session, proposal_id, ProposalSectionRegenerateRequest(section_key="pricing", instruction="Plan it again."))
    assert seen == [unordered]
