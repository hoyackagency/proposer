"""Earlier free-text input moves into the brief on request (Phase 12 FB-31, defects a and b).

The old web Writer composed "Discovery interview\\n" + the interview answers + the General input and stored that as the
meeting_notes answer; the next Generate seeded General input from it, so every write nested the interview block once
more. POST /proposals/{id}/sources/earlier-input moves what the person wrote (meeting_notes not yet moved, plus notes not
already in it) into one unselected "Earlier input" note, without the repeated interview blocks.
"""

from uuid import UUID

import pytest
from sqlmodel import Session, select

from app.models import Proposal, ProposalSource, QARecord
from tests.settings_fixtures import ACME, GLOBEX, http, make_proposal, person, signed_in  # noqa: F401

INTERVIEW = [("purpose", "What is the purpose?", "Better reporting"), ("budget", "What is the budget?", "About 50k")]
USER_TEXT = "Client wants a scheduling portal.\n\nThey run three clinics."


def old_writer_input(records: list[tuple[str, str, str]], typed: str) -> str:
    """The old web Writer's composition (ProposalWorkspace.tsx discovery + Writer.tsx blocks), written out here."""
    discovery = "\n\n".join(f"Q: {question or key}\nA: {answer}" for key, question, answer in records if answer).strip()
    blocks = [discovery and "Discovery interview\n" + discovery, typed.strip()]
    return "\n\n".join(block for block in blocks if block)


def seed(session: Session, organization_id=None, *, meeting_notes: str | None = None, notes: str | None = None,
         interview=INTERVIEW) -> UUID:
    proposal = make_proposal(session, organization_id)
    proposal.notes = notes
    session.add(proposal)
    for key, question, answer in interview:
        session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key=key, question=question,
                             answer=answer))
    if meeting_notes is not None:
        session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="meeting_notes",
                             question="Meeting notes and requirements", answer=meeting_notes, source="pasted-input"))
    session.commit()
    return proposal.id


def nested_three_times() -> str:
    """Three Generates in the old Writer: each seeds General input with the stored text and prepends the interview."""
    stored = old_writer_input(INTERVIEW, USER_TEXT)
    for _ in range(2):
        stored = old_writer_input(INTERVIEW, stored)
    return stored


def sources(session: Session, proposal_id: UUID) -> list[ProposalSource]:
    session.expire_all()
    return list(session.exec(select(ProposalSource).where(ProposalSource.proposal_id == proposal_id)).all())


def meeting_notes(session: Session, proposal_id: UUID) -> QARecord:
    session.expire_all()
    return session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id,
                                               QARecord.question_key == "meeting_notes")).one()


def test_nested_interview_blocks_are_removed_and_the_text_moves_unselected(http, db_session):
    stored = nested_three_times()
    assert stored.count("Discovery interview") == 3
    proposal_id = seed(db_session, meeting_notes=stored)
    base = f"/api/v1/proposals/{proposal_id}"
    before = http.get(f"{base}/definition").json()

    response = http.post(f"{base}/sources/earlier-input")

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["adopted"] is True
    source = body["source"]
    assert (source["kind"], source["title"], source["selected"]) == ("notes", "Earlier input", False)
    assert source["text"] == USER_TEXT
    assert "Discovery interview" not in source["text"] and "Better reporting" not in source["text"]
    [row] = sources(db_session, proposal_id)
    assert str(row.id) == source["id"]
    record = meeting_notes(db_session, proposal_id)
    assert record.source == "moved-to-sources"
    assert record.answer == stored  # kept: MCP free-text writes still use the row
    after = http.get(f"{base}/definition").json()
    assert after["text"] == before["text"]  # the moved text waits for review; the definition is unchanged


def test_text_that_is_not_an_interview_block_stays_for_review(http, db_session):
    stale = old_writer_input([("purpose", "What is the purpose?", "Old answer")], USER_TEXT)
    stored = old_writer_input(INTERVIEW, stale)
    proposal_id = seed(db_session, meeting_notes=stored)

    source = http.post(f"/api/v1/proposals/{proposal_id}/sources/earlier-input").json()["source"]

    assert source["text"] == "Discovery interview\nQ: What is the purpose?\nA: Old answer\n\n" + USER_TEXT


def test_notes_not_in_meeting_notes_are_appended_and_cleared(http, db_session):
    proposal_id = seed(db_session, meeting_notes=nested_three_times(), notes="  Keep the budget under 60k.  ")

    source = http.post(f"/api/v1/proposals/{proposal_id}/sources/earlier-input").json()["source"]

    assert source["text"] == USER_TEXT + "\n\nKeep the budget under 60k."
    db_session.expire_all()
    assert db_session.get(Proposal, proposal_id).notes is None


def test_notes_already_in_meeting_notes_are_not_duplicated(http, db_session):
    proposal_id = seed(db_session, meeting_notes=nested_three_times(), notes="They run three clinics.")

    source = http.post(f"/api/v1/proposals/{proposal_id}/sources/earlier-input").json()["source"]

    assert source["text"] == USER_TEXT
    db_session.expire_all()
    assert db_session.get(Proposal, proposal_id).notes is None


def test_notes_alone_are_moved(http, db_session):
    proposal_id = seed(db_session, notes="Scope typed at create.")

    response = http.post(f"/api/v1/proposals/{proposal_id}/sources/earlier-input")

    assert response.status_code == 201, response.text
    assert response.json()["source"]["text"] == "Scope typed at create."
    assert response.json()["source"]["selected"] is False
    db_session.expire_all()
    assert db_session.get(Proposal, proposal_id).notes is None
    assert db_session.get(Proposal, proposal_id).source_backed is True


def test_a_second_call_moves_nothing_and_creates_nothing(http, db_session):
    proposal_id = seed(db_session, meeting_notes=nested_three_times(), notes="Extra.")
    base = f"/api/v1/proposals/{proposal_id}"
    assert http.post(f"{base}/sources/earlier-input").status_code == 201

    again = http.post(f"{base}/sources/earlier-input")

    assert again.status_code == 200, again.text
    assert again.json() == {"adopted": False, "source": None}
    assert len(sources(db_session, proposal_id)) == 1


@pytest.mark.parametrize("stored", [None, "", old_writer_input(INTERVIEW, "")])
def test_nothing_to_move_answers_adopted_false(http, db_session, stored):
    proposal_id = seed(db_session, meeting_notes=stored)

    response = http.post(f"/api/v1/proposals/{proposal_id}/sources/earlier-input")

    assert response.status_code == 200, response.text
    assert response.json() == {"adopted": False, "source": None}
    assert sources(db_session, proposal_id) == []


def test_an_unknown_proposal_is_404(http, db_session):
    response = http.post("/api/v1/proposals/00000000-0000-0000-0000-000000000001/sources/earlier-input")
    assert response.status_code == 404


def test_another_organization_gets_404_and_nothing_moves(signed_in, db_session):
    proposal_id = seed(db_session, ACME, meeting_notes=nested_three_times(), notes="Acme only.")
    globex = signed_in(person("owner", GLOBEX))

    response = globex.post(f"/api/v1/proposals/{proposal_id}/sources/earlier-input")

    assert response.status_code == 404
    assert sources(db_session, proposal_id) == []
    assert meeting_notes(db_session, proposal_id).source == "pasted-input"
    assert db_session.get(Proposal, proposal_id).notes == "Acme only."


def test_a_viewer_is_refused_and_a_member_may_move(signed_in, db_session):
    proposal_id = seed(db_session, ACME, meeting_notes=nested_three_times())
    viewer = signed_in(person("viewer"))
    member = signed_in(person("member"))

    refused = viewer.post(f"/api/v1/proposals/{proposal_id}/sources/earlier-input")

    assert refused.status_code == 403
    assert sources(db_session, proposal_id) == []
    moved = member.post(f"/api/v1/proposals/{proposal_id}/sources/earlier-input")
    assert moved.status_code == 201, moved.text
    assert moved.json()["source"]["text"] == USER_TEXT
