"""Proposal sources, the deterministic definition composer and immutable snapshots (Task 6)."""

import hashlib
import json
from datetime import datetime, timezone
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from docx import Document
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.config import get_settings
from app.core.db import get_session
from app.main import app
from app.models import AgentRun, Client, Proposal, ProposalSource, QARecord
from app.models.conch import ConchSubmission
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.services import conch_client
from app.services import proposal_writer_service as pws
from app.services.proposal_definition import EVIDENCE_PREAMBLE, format_smartform, writer_qa_records
from tests.conch_fakes import FakeConch, make_bundle

T0 = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)

    def override():
        with Session(engine) as session:
            yield session

    settings = get_settings()
    monkeypatch.setattr(settings, "conch_enabled", True)
    monkeypatch.setattr(settings, "conch_service_id", "conch")
    monkeypatch.setattr(settings, "conch_max_transcript_chars", 2_000_000)
    fake = FakeConch()
    fake.forbid_start_retry = True
    monkeypatch.setattr(conch_client, "TRANSPORT", fake.transport)
    app.dependency_overrides[get_session] = override
    yield TestClient(app), engine, fake
    app.dependency_overrides.pop(get_session, None)
    engine.dispose()


def make_proposal(engine, title: str = "Bid") -> UUID:
    with Session(engine) as session:
        client = Client(company_name="Co")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title=title)
        session.add(proposal)
        session.commit()
        return proposal.id


def add_transcript(engine, proposal_id: UUID, *, text: str = "[00:00:00] Alex: hello", reviewed: bool = False,
                   selected: bool = False, position: int = 1, warnings: list[str] | None = None,
                   duration: float | None = 3725.0, source_id: UUID | None = None, title: str = "Kickoff") -> UUID:
    with Session(engine) as session:
        row = ProposalSource(id=source_id or uuid4(), proposal_id=proposal_id, kind="conch_transcript", title=title,
                             text=text, revision="b" * 64, service_id="conch", job_id=str(uuid4()), attempt=1,
                             duration_seconds=duration, warnings_json=json.dumps(warnings or []), selected=selected,
                             position=position, reviewed_at=T0 if reviewed else None)
        session.add(row)
        session.commit()
        return row.id


def docx_bytes(*paragraphs: str) -> bytes:
    document = Document()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_document_and_note_round_trip_and_mark_source_backed(env) -> None:
    http, engine, _ = env
    proposal_id = make_proposal(engine)
    base = f"/api/v1/proposals/{proposal_id}"

    docx = http.post(f"{base}/sources/documents",
                     files={"file": ("brief.docx", docx_bytes("Scope one.", "Scope two."), "application/octet-stream")})
    assert docx.status_code == 201, docx.text
    assert docx.json()["kind"] == "document"
    assert docx.json()["text"] == "Scope one.\n\nScope two."
    assert docx.json()["revision"] == sha("Scope one.\n\nScope two.")

    txt = http.post(f"{base}/sources/documents", files={"file": ("notes.txt", b"Plain\x00 text\n", "text/plain")})
    assert txt.status_code == 201, txt.text
    assert txt.json()["text"] == "Plain text"

    pdf = http.post(f"{base}/sources/documents", files={"file": ("rfp.pdf", b"%PDF-1.7", "application/pdf")})
    assert pdf.status_code == 422
    assert pdf.json()["detail"] == "Could not read the PDF"  # a truncated PDF; a text PDF is read (test_import_pdf.py)
    empty = http.post(f"{base}/sources/documents", files={"file": ("blank.md", b"  \n", "text/markdown")})
    assert empty.status_code == 422
    other = http.post(f"{base}/sources/documents", files={"file": ("data.xlsx", b"PK\x03\x04", "application/zip")})
    assert other.status_code == 422

    note = http.post(f"{base}/sources/notes", json={"title": "Owner thoughts", "text": "  Keep it lean.  "})
    assert note.status_code == 201, note.text
    assert note.json()["kind"] == "notes"
    assert note.json()["revision"] == sha("Keep it lean.")

    listed = http.get(f"{base}/sources")
    assert listed.status_code == 200
    rows = listed.json()
    assert [row["title"] for row in rows] == ["brief.docx", "notes.txt", "Owner thoughts"]
    assert [row["position"] for row in rows] == [1, 2, 3]
    for row in rows:
        assert row["selected"] is True and row["archived"] is False and row["warnings"] == []
    assert http.get(f"/api/v1/proposals/{proposal_id}").json()["source_backed"] is True
    listed_proposals = http.get("/api/v1/proposals").json()
    assert [p["source_backed"] for p in listed_proposals if p["id"] == str(proposal_id)] == [True]
    with Session(engine) as session:
        assert session.get(Proposal, proposal_id).source_backed is True


def test_note_versions_keep_old_rows_and_move_selection(env) -> None:
    http, engine, _ = env
    proposal_id = make_proposal(engine)
    base = f"/api/v1/proposals/{proposal_id}"
    add_transcript(engine, proposal_id, position=1)
    first = http.post(f"{base}/sources/notes", json={"title": "Notes", "text": "v1"}).json()
    assert first["position"] == 2 and first["selected"] is True
    assert http.patch(f"{base}/sources/{first['id']}", json={"position": 7}).status_code == 200

    second = http.post(f"{base}/sources/notes", json={"title": "Notes", "text": "v2", "supersedes_id": first["id"]})
    assert second.status_code == 201, second.text
    second = second.json()
    assert second["supersedes_id"] == first["id"]
    assert second["selected"] is True and second["position"] == 7

    rows = {row["id"]: row for row in http.get(f"{base}/sources").json()}
    assert rows[first["id"]]["selected"] is False and rows[first["id"]]["text"] == "v1"
    assert rows[second["id"]]["text"] == "v2"
    definition = http.get(f"{base}/definition").json()["text"]
    assert "v2" in definition and "v1" not in definition

    refork = http.post(f"{base}/sources/notes", json={"title": "Notes", "text": "v2b", "supersedes_id": first["id"]})
    assert refork.status_code == 409
    assert refork.json()["detail"] == "This note version was already revised; edit the latest version"
    assert len(http.get(f"{base}/sources").json()) == 3

    assert http.patch(f"{base}/sources/{second['id']}", json={"selected": False}).status_code == 200
    third = http.post(f"{base}/sources/notes", json={"title": "Notes", "text": "v3", "supersedes_id": second["id"]})
    assert third.json()["selected"] is False and third.json()["position"] == 7

    foreign = http.post(f"/api/v1/proposals/{make_proposal(engine)}/sources/notes",
                        json={"title": "x", "text": "y", "supersedes_id": first["id"]})
    assert foreign.status_code == 404


def test_unreviewed_transcript_cannot_be_selected(env) -> None:
    http, engine, _ = env
    proposal_id = make_proposal(engine)
    source_id = add_transcript(engine, proposal_id)
    url = f"/api/v1/proposals/{proposal_id}/sources/{source_id}"

    refused = http.patch(url, json={"selected": True})
    assert refused.status_code == 409
    assert refused.json()["detail"] == "Review the transcript before including it"
    with Session(engine) as session:
        assert session.get(ProposalSource, source_id).selected is False

    reviewed = http.patch(url, json={"reviewed": True})
    assert reviewed.status_code == 200 and reviewed.json()["reviewed"] is True
    selected = http.patch(url, json={"selected": True})
    assert selected.status_code == 200 and selected.json()["selected"] is True

    unreviewed = http.patch(url, json={"reviewed": False})
    assert unreviewed.json()["reviewed"] is False and unreviewed.json()["selected"] is False

    both = http.patch(url, json={"reviewed": True, "selected": True})
    assert both.status_code == 200 and both.json()["selected"] is True
    archived = http.patch(url, json={"archived": True})
    assert archived.json()["archived"] is True and archived.json()["selected"] is False
    assert http.get(f"/api/v1/proposals/{proposal_id}/sources").json()[0]["archived"] is True


def test_sources_of_another_proposal_are_404(env) -> None:
    http, engine, _ = env
    owner, other = make_proposal(engine), make_proposal(engine)
    source_id = add_transcript(engine, owner, reviewed=True)

    assert http.get(f"/api/v1/proposals/{other}/sources").json() == []
    assert http.patch(f"/api/v1/proposals/{other}/sources/{source_id}", json={"selected": True}).status_code == 404
    with Session(engine) as session:
        assert session.get(ProposalSource, source_id).selected is False
    missing = uuid4()
    assert http.get(f"/api/v1/proposals/{missing}/sources").status_code == 404
    assert http.get(f"/api/v1/proposals/{missing}/definition").status_code == 404
    assert http.post(f"/api/v1/proposals/{missing}/sources/notes", json={"title": "a", "text": "b"}).status_code == 404
    assert http.post(f"/api/v1/proposals/{missing}/definition/snapshots", json={"expected_hash": "x"}).status_code == 404


def test_definition_orders_by_position_then_id_and_labels_provenance(env) -> None:
    http, engine, _ = env
    proposal_id = make_proposal(engine)
    with Session(engine) as session:
        session.add(QARecord(id=UUID(int=2), proposal_id=proposal_id, section="discovery", question_key="budget",
                             question="What is the budget?", answer="About 50k"))
        session.add(QARecord(id=UUID(int=1), proposal_id=proposal_id, section="discovery",
                             question_key="meeting_notes", question="Meeting notes", answer="LEGACY AGGREGATE"))
        session.add(QARecord(id=UUID(int=3), proposal_id=proposal_id, section="discovery", question_key="timeline",
                             question="When?", answer="Q3"))
        session.add(ProposalSource(id=UUID(int=11), proposal_id=proposal_id, kind="notes", title="Owner thoughts",
                                   text="Keep it lean.", revision=sha("Keep it lean."), selected=True, position=2))
        session.add(ProposalSource(id=UUID(int=10), proposal_id=proposal_id, kind="document", title="spec.txt",
                                   text="Document body.", revision=sha("Document body."), selected=True, position=2))
        session.add(ProposalSource(id=UUID(int=12), proposal_id=proposal_id, kind="document", title="unselected",
                                   text="nope", revision=sha("nope"), selected=False, position=0))
        session.add(ProposalSource(id=UUID(int=13), proposal_id=proposal_id, kind="notes", title="archived",
                                   text="gone", revision=sha("gone"), selected=True, archived=True, position=0))
        session.commit()
    transcript_id = add_transcript(engine, proposal_id, reviewed=True, selected=True, position=1,
                                   warnings=["speaker_identity_unverified_across_chunks", "legacy_source_checksum_unavailable"],
                                   source_id=UUID(int=20))

    response = http.get(f"/api/v1/proposals/{proposal_id}/definition")
    assert response.status_code == 200
    body = response.json()
    expected = (
        "## Smartform Interrogation\n\nQ: What is the budget?\nA: About 50k\n\nQ: When?\nA: Q3"
        "\n\n---\n\n"
        f"## Evidence Notice\n\n{EVIDENCE_PREAMBLE}"
        "\n\n---\n\n"
        f"## Meeting Transcript: Kickoff (source {transcript_id}, revision bbbbbbbbbbbb, 1:02:05)\n\n"
        "Warnings: speaker_identity_unverified_across_chunks, legacy_source_checksum_unavailable\n\n"
        "[00:00:00] Alex: hello"
        "\n\n---\n\n"
        f"## Supporting Document: spec.txt (source {UUID(int=10)}, revision {sha('Document body.')[:12]})\n\n"
        "Document body."
        "\n\n---\n\n"
        f"## Owner Notes: Owner thoughts (source {UUID(int=11)}, revision {sha('Keep it lean.')[:12]})\n\n"
        "Keep it lean."
    )
    assert body["text"] == expected
    assert body["chars"] == len(expected)
    smartform = "Q: What is the budget?\nA: About 50k\n\nQ: When?\nA: Q3"
    assert body["manifest"] == [
        {"smartform_sha256": sha(smartform)},
        {"source_id": str(transcript_id), "kind": "conch_transcript", "title": "Kickoff", "revision": "b" * 64,
         "position": 1},
        {"source_id": str(UUID(int=10)), "kind": "document", "title": "spec.txt", "revision": sha("Document body."),
         "position": 2},
        {"source_id": str(UUID(int=11)), "kind": "notes", "title": "Owner thoughts", "revision": sha("Keep it lean."),
         "position": 2},
        {"settings_version": 1},
    ]
    assert body["definition_hash"] == sha(expected + "\0" + json.dumps(body["manifest"], sort_keys=True))


def test_definition_without_sources_has_no_evidence_notice_and_unknown_duration(env) -> None:
    http, engine, _ = env
    proposal_id = make_proposal(engine)
    with Session(engine) as session:
        session.add(QARecord(proposal_id=proposal_id, section="d", question_key="goal", question="Goal?", answer="Win"))
        session.commit()
    assert http.get(f"/api/v1/proposals/{proposal_id}/definition").json()["text"] == \
        "## Smartform Interrogation\n\nQ: Goal?\nA: Win"
    source_id = add_transcript(engine, proposal_id, reviewed=True, selected=True, duration=None)
    text = http.get(f"/api/v1/proposals/{proposal_id}/definition").json()["text"]
    assert f"## Meeting Transcript: Kickoff (source {source_id}, revision bbbbbbbbbbbb, unknown)\n\n[00:00:00]" in text
    assert "## Evidence Notice" in text


def test_definition_preview_is_deterministic_and_has_no_model_calls(env, monkeypatch) -> None:
    http, engine, _ = env

    def forbidden(*args, **kwargs):
        pytest.fail("the definition preview must not call the writer")

    monkeypatch.setattr(pws, "_run_writer_tasks", forbidden)
    proposal_id = make_proposal(engine)
    add_transcript(engine, proposal_id, reviewed=True, selected=True)
    http.post(f"/api/v1/proposals/{proposal_id}/sources/notes", json={"title": "N", "text": "note"})
    first = http.get(f"/api/v1/proposals/{proposal_id}/definition").json()
    second = http.get(f"/api/v1/proposals/{proposal_id}/definition").json()
    assert first == second
    with Session(engine) as session:
        assert session.exec(select(AgentRun)).all() == []
        assert session.exec(select(ProposalDefinitionSnapshot)).all() == []


def test_stale_expected_hash_is_409(env) -> None:
    http, engine, _ = env
    proposal_id = make_proposal(engine)
    base = f"/api/v1/proposals/{proposal_id}"
    source_id = add_transcript(engine, proposal_id, reviewed=True, selected=True)
    note = http.post(f"{base}/sources/notes", json={"title": "N", "text": "note"}).json()
    preview = http.get(f"{base}/definition").json()

    assert http.patch(f"{base}/sources/{note['id']}", json={"selected": False}).status_code == 200
    stale = http.post(f"{base}/definition/snapshots", json={"expected_hash": preview["definition_hash"]})
    assert stale.status_code == 409
    with Session(engine) as session:
        assert session.exec(select(ProposalDefinitionSnapshot)).all() == []

    fresh = http.get(f"{base}/definition").json()
    created = http.post(f"{base}/definition/snapshots", json={"expected_hash": fresh["definition_hash"]})
    assert created.status_code == 201, created.text
    assert created.json()["definition_hash"] == fresh["definition_hash"]
    assert created.json()["chars"] == fresh["chars"]
    with Session(engine) as session:
        snapshot = session.get(ProposalDefinitionSnapshot, UUID(created.json()["id"]))
        assert snapshot.proposal_id == proposal_id and snapshot.text == fresh["text"]
        assert json.loads(snapshot.manifest_json) == fresh["manifest"]
        assert snapshot.agent_run_id is None
        assert [entry.get("source_id") for entry in json.loads(snapshot.manifest_json)[1:-1]] == [str(source_id)]


def test_401_utterance_requirement_reaches_preview_and_snapshot(env) -> None:
    http, engine, fake = env
    proposal_id = make_proposal(engine)
    job = fake.add_job(status="completed", execution_state="terminal")
    requirement = "REQUIREMENT: single sign-on through SAML for every contractor account."
    bundle = fake.publish(make_bundle(job["id"], utterances=401, last_text=requirement))
    base = f"/api/v1/proposals/{proposal_id}"

    imported = http.post(f"{base}/sources/recordings", json={"job_id": job["id"]})
    assert imported.status_code == 201, imported.text
    source = imported.json()
    assert source["kind"] == "conch_transcript" and source["selected"] is False and source["reviewed"] is False
    assert source["revision"] == bundle["revision"]
    assert source["text"].count("\n") == 400 and source["text"].endswith(requirement)
    assert http.patch(f"{base}/sources/{source['id']}", json={"reviewed": True, "selected": True}).status_code == 200

    preview = http.get(f"{base}/definition").json()
    assert requirement in preview["text"]
    assert source["text"] in preview["text"]
    created = http.post(f"{base}/definition/snapshots", json={"expected_hash": preview["definition_hash"]}).json()
    with Session(engine) as session:
        snapshot = session.get(ProposalDefinitionSnapshot, UUID(created["id"]))
        assert snapshot.text == preview["text"] and snapshot.text.rstrip().endswith(requirement)


def test_existing_recording_import_binds_once(env, monkeypatch) -> None:
    http, engine, fake = env
    first, second = make_proposal(engine), make_proposal(engine)
    job = fake.add_job(status="completed", execution_state="terminal", title="Discovery call")
    fake.publish(make_bundle(job["id"]))

    created = http.post(f"/api/v1/proposals/{first}/sources/recordings", json={"job_id": job["id"]})
    assert created.status_code == 201, created.text
    again = http.post(f"/api/v1/proposals/{first}/sources/recordings", json={"job_id": job["id"]})
    assert again.status_code == 201 and again.json()["id"] == created.json()["id"]
    stolen = http.post(f"/api/v1/proposals/{second}/sources/recordings", json={"job_id": job["id"]})
    assert stolen.status_code == 409

    with Session(engine) as session:
        subs = session.exec(select(ConchSubmission)).all()
        assert len(subs) == 1
        sub = subs[0]
        assert sub.proposal_id == first and sub.job_id == job["id"] and sub.outcome == "submitted"
        assert sub.submission_key == f"existing:conch:{job['id']}"
        assert session.exec(select(ProposalSource).where(ProposalSource.proposal_id == second)).all() == []
        assert session.get(Proposal, first).source_backed is True
    assert not any(path.endswith(("/start", "/retry")) for _, path in fake.calls)
    assert fake.forbidden == []

    assert http.post(f"/api/v1/proposals/{first}/sources/recordings", json={"job_id": "not-a-uuid"}).status_code == 422
    unknown = http.post(f"/api/v1/proposals/{first}/sources/recordings", json={"job_id": str(uuid4())})
    assert unknown.status_code == 404
    pending = fake.add_job()
    not_ready = http.post(f"/api/v1/proposals/{first}/sources/recordings", json={"job_id": pending["id"]})
    assert not_ready.status_code == 409
    with Session(engine) as session:
        assert len(session.exec(select(ConchSubmission)).all()) == 1  # failed imports leave no binding

    monkeypatch.setattr(get_settings(), "conch_enabled", False)
    assert http.post(f"/api/v1/proposals/{first}/sources/recordings", json={"job_id": job["id"]}).status_code == 503


def test_existing_recording_with_an_odd_bundle_is_422_not_500(env, monkeypatch) -> None:
    from app.services import conch_import_service

    http, engine, fake = env
    proposal_id = make_proposal(engine)
    job = fake.add_job(status="completed", execution_state="terminal")
    fake.publish(make_bundle(job["id"]))

    def odd(*args, **kwargs):
        raise TypeError("unhashable type: 'list'")

    monkeypatch.setattr(conch_import_service, "validate_bundle", odd)
    response = http.post(f"/api/v1/proposals/{proposal_id}/sources/recordings", json={"job_id": job["id"]})
    assert response.status_code == 422
    assert response.json()["detail"] == "Transcript bundle could not be validated"
    with Session(engine) as session:
        assert session.exec(select(ConchSubmission)).all() == []  # no binding left behind


def test_note_can_be_created_unselected_for_review(env) -> None:
    http, engine, _ = env
    proposal_id = make_proposal(engine)
    base = f"/api/v1/proposals/{proposal_id}"
    held = http.post(f"{base}/sources/notes", json={"title": "Previous input", "text": "## Smartform Interrogation\n\nQ",
                                                    "selected": False})
    assert held.status_code == 201, held.text
    assert held.json()["selected"] is False
    default = http.post(f"{base}/sources/notes", json={"title": "Owner", "text": "Keep it lean."}).json()
    assert default["selected"] is True  # R9: a note without the flag starts selected
    definition = http.get(f"{base}/definition").json()["text"]
    assert "Smartform Interrogation" not in definition and "Keep it lean." in definition


def test_recording_bound_by_upload_is_not_reimported_from_current(env) -> None:
    http, engine, fake = env
    proposal_id = make_proposal(engine)
    job = fake.add_job(status="completed", execution_state="terminal")
    fake.publish(make_bundle(job["id"]))
    with Session(engine) as session:
        session.add(ConchSubmission(proposal_id=proposal_id, proposal_ref=proposal_id, service_id="conch",
                                    submission_key=str(uuid4()), filename="a.wav", content_type="audio/wav",
                                    size_bytes=1, sha256="a" * 64, outcome="submitted", job_id=job["id"], attempt=1))
        session.commit()
    calls_before = len(fake.calls)
    refused = http.post(f"/api/v1/proposals/{proposal_id}/sources/recordings", json={"job_id": job["id"]})
    assert refused.status_code == 409
    assert refused.json()["detail"] == "This recording was uploaded here; its transcript arrives through the upload"
    assert len(fake.calls) == calls_before
    with Session(engine) as session:
        assert session.exec(select(ProposalSource)).all() == []


def test_writer_qa_records_swap_meeting_notes_for_the_runs_snapshot(env) -> None:
    _, engine, _ = env
    proposal_id = make_proposal(engine)
    with Session(engine) as session:
        session.add(QARecord(id=UUID(int=1), proposal_id=proposal_id, section="discovery", question_key="budget",
                             question="Budget?", answer="50k"))
        session.add(QARecord(id=UUID(int=2), proposal_id=proposal_id, section="discovery",
                             question_key="meeting_notes", question="Meeting notes and requirements", answer="stale"))
        snapshot = ProposalDefinitionSnapshot(proposal_id=proposal_id, text="SNAPSHOT TEXT", manifest_json="[]",
                                              definition_hash="h")
        session.add(snapshot)
        session.commit()
        origin = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer",
                          input_json=json.dumps({"definition_snapshot_id": str(snapshot.id)}))
        session.add(origin)
        session.commit()
        legacy = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", input_json="{}")
        session.add(legacy)
        session.commit()

        records = writer_qa_records(session, proposal_id, origin)
        assert [(r.question_key, r.answer) for r in records] == [("budget", "50k"), ("meeting_notes", "SNAPSHOT TEXT")]
        assert records[1] not in session
        assert [r.answer for r in writer_qa_records(session, proposal_id, legacy)] == ["50k", "stale"]
        assert [r.answer for r in writer_qa_records(session, proposal_id, None)] == ["50k", "stale"]
        session.commit()
        stored = session.exec(select(QARecord).where(QARecord.question_key == "meeting_notes")).all()
        assert [r.answer for r in stored] == ["stale"]


FRONTEND_RECORDS = [
    {"question_key": "budget", "question": "What is the budget?", "answer": "About 50k"},
    {"question_key": "meeting_notes", "question": "Meeting notes and requirements", "answer": "excluded"},
    {"question_key": "timeline", "question": None, "answer": "Q3"},
    {"question_key": None, "question": None, "answer": "No key"},
    {"question_key": "count", "question": "How many?", "answer": 5},
    {"question_key": "blank", "question": "", "answer": ""},
    {"question_key": "multi", "question": "Details?", "answer": "line one\nline two"},
]
# Produced by running the frontend formatSmartformInput (frontend/src/main.tsx) under node on FRONTEND_RECORDS.
FRONTEND_EXPECTED = (
    "Q: What is the budget?\nA: About 50k\n\nQ: timeline\nA: Q3\n\nQ: Question\nA: No key\n\nQ: \nA: "
    "\n\nQ: Details?\nA: line one\nline two"
)


def test_format_smartform_matches_frontend() -> None:
    assert format_smartform(FRONTEND_RECORDS) == FRONTEND_EXPECTED
    assert format_smartform([]) == ""
    assert format_smartform([{"question_key": "meeting_notes", "question": "x", "answer": "y"}]) == ""
    record = QARecord(proposal_id=uuid4(), section="d", question_key="k", question="Q?", answer="A")
    assert format_smartform([record]) == "Q: Q?\nA: A"
