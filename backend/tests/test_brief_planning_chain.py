"""The offering planning chain on brief writes (Phase 12 OD-6, FB-17).

Every web write becomes a brief write: it supplies a definition snapshot of the selected sources and interview answers.
Such a write now follows the free-text write's chain rules (private drafts skipped, synchronous writes skipped, the
chain for background writes), generating from the person's snapshot. After a chain that reviewed documents, the writer
reads a fresh snapshot of the selected sources (the reviewed documents among them) and the interview, never meeting_notes.
"""

from __future__ import annotations

import logging
from uuid import UUID, uuid4

from sqlmodel import Session

from app.models import Client, ProposalSource, QARecord
from app.services import proposal_definition, write_jobs
from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from app.services.proposal_definition import compose_definition, create_snapshot
from tests.test_offering_planning_chain import (  # noqa: F401 (fixtures)
    background_write, docs, engine, recorded_chain, scripted, seed, writer,
)

MARKER = "MEETING-NOTES-MARKER-5c1e"
SCOPE = "Build a scheduling portal for three clinics."


def brief(engine, proposal_id: UUID, *, scope: bool = True) -> UUID:
    """The person's brief: an interview answer, meeting_notes holding a marker (it must never reach the writer), a
    selected scope note, and the snapshot the web takes of the definition preview."""
    with Session(engine) as session:
        write_jobs.upsert_input_record(session, proposal_id, MARKER)
        session.add(QARecord(proposal_id=proposal_id, section="discovery", question_key="goal", question="Goal",
                             answer="A scheduling portal"))
        if scope:
            session.add(ProposalSource(proposal_id=proposal_id, kind="notes", title="Scope of work", text=SCOPE,
                                       revision="a" * 64, selected=True, position=1))
        session.commit()
        return create_snapshot(session, proposal_id, compose_definition(session, proposal_id).definition_hash).id


def snapshot_write(engine, proposal_id: UUID, snapshot_id: UUID) -> UUID:
    return background_write(engine, proposal_id, {"definition_snapshot_id": str(snapshot_id)})


def test_a_background_brief_write_without_an_offering_records_no_offering(engine, scripted, writer):
    proposal = seed(engine, offering=False)
    snapshot_id = brief(engine, proposal.id)

    chain = recorded_chain(engine, snapshot_write(engine, proposal.id, snapshot_id))

    assert (chain["status"], chain["reason"]) == ("skipped", "no_offering")
    assert scripted["calls"] == []
    assert writer[0]["definition"].snapshot_id == snapshot_id  # nothing reviewed: the person's own snapshot


def test_a_sync_brief_write_skips_the_chain(engine, scripted, writer):
    proposal = seed(engine)
    snapshot_id = brief(engine, proposal.id)
    with Session(engine) as session:
        run_id = write_jobs.run_write(session, proposal.id, "write_from_input",
                                      {"definition_snapshot_id": str(snapshot_id)}).id

    assert (recorded_chain(engine, run_id)["status"], recorded_chain(engine, run_id)["reason"]) == (
        "skipped", "sync_request")
    assert scripted["calls"] == [] and docs(engine, proposal.id) == {}
    assert writer[0]["definition"].snapshot_id == snapshot_id


def test_a_private_brief_write_skips_the_chain(engine, scripted, writer):
    proposal = seed(engine)
    with Session(engine) as session:
        row = session.get(type(proposal), proposal.id)
        client = session.get(Client, row.client_id)
        client.membership_id = row.membership_id = uuid4()
        session.add(client)
        session.add(row)
        session.commit()
    snapshot_id = brief(engine, proposal.id)

    chain = recorded_chain(engine, snapshot_write(engine, proposal.id, snapshot_id))

    assert (chain["status"], chain["reason"]) == ("skipped", "private_membership")
    assert scripted["calls"] == []


def test_a_planning_enabled_offering_generates_from_the_persons_snapshot(engine, scripted, writer, monkeypatch):
    from app.services.planning_documents import generate as generate_module

    seen = []
    real = generate_module.generate_documents

    def spy(session, proposal_id, request, *, definition, **kwargs):
        seen.append((request.definition_snapshot_id, definition.snapshot_id, definition.text))
        return real(session, proposal_id, request, definition=definition, **kwargs)

    monkeypatch.setattr(generate_module, "generate_documents", spy)
    proposal = seed(engine)  # story points: generate, review, engine run, adopt, offer
    snapshot_id = brief(engine, proposal.id)

    chain = recorded_chain(engine, snapshot_write(engine, proposal.id, snapshot_id))

    assert chain["status"] == "priced", chain
    assert chain["engine_run_id"] is not None
    [(request_snapshot, definition_snapshot, text)] = seen
    assert request_snapshot == definition_snapshot == snapshot_id
    assert SCOPE in text and MARKER not in text


def test_after_review_the_writer_reads_a_fresh_snapshot_without_meeting_notes(engine, scripted, writer):
    proposal = seed(engine, key="ai_governance", kinds=["lean_canvas", "brd"], methodology="bottom_up")
    snapshot_id = brief(engine, proposal.id)

    chain = recorded_chain(engine, snapshot_write(engine, proposal.id, snapshot_id))

    assert chain["status"] == "fallback" and chain["reviewed"] == ["lean_canvas", "brd"]
    [call] = writer
    definition = call["definition"]
    assert definition.snapshot_id != snapshot_id
    assert SCOPE in definition.text and "Q: Goal\nA: A scheduling portal" in definition.text
    for kind in ("lean_canvas", "brd"):
        assert f"Supporting Document: {DOCUMENT_CATALOG[kind]['title']}" in definition.text
    assert MARKER not in definition.text and "Meeting Notes" not in definition.text


def test_a_fresh_snapshot_that_cannot_be_built_falls_back_to_the_persons(engine, scripted, writer, monkeypatch,
                                                                         caplog):
    def broken(_session, _proposal_id):
        raise RuntimeError("database went away")

    monkeypatch.setattr(proposal_definition, "snapshot_current", broken)
    proposal = seed(engine, key="ai_governance", kinds=["lean_canvas", "brd"], methodology="bottom_up")
    snapshot_id = brief(engine, proposal.id)

    with caplog.at_level(logging.WARNING, logger="app.agents"):
        chain = recorded_chain(engine, snapshot_write(engine, proposal.id, snapshot_id))

    assert chain["status"] == "fallback"
    assert writer[0]["definition"].snapshot_id == snapshot_id
    assert any("chain_definition_failed" in record.getMessage() for record in caplog.records)


def test_snapshot_current_composes_without_the_hash_check(engine):
    proposal = seed(engine, offering=False)
    brief(engine, proposal.id)
    with Session(engine) as session:
        expected = compose_definition(session, proposal.id)
        stored = proposal_definition.snapshot_current(session, proposal.id)
    assert stored.text == expected.text
    assert MARKER not in stored.text and SCOPE in stored.text
