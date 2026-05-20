from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import Proposal, QARecord
from app.schemas.qa import InterviewAnswer, QARecordRead
from app.services.proposal_questions import DISCOVERY_QUESTIONS, next_question

router = APIRouter(prefix="/proposals/{proposal_id}/interview", tags=["interviews"])


@router.post("/start")
def start_interview(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {"next_question": DISCOVERY_QUESTIONS[0], "complete": False}


@router.post("/answer", response_model=QARecordRead)
def answer_current_question(proposal_id: UUID, payload: InterviewAnswer, session: SessionDep) -> QARecord:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    answered = set(
        session.exec(select(QARecord.question_key).where(QARecord.proposal_id == proposal_id)).all()
    )
    question = next_question(answered)
    if question is None:
        raise HTTPException(status_code=409, detail="Interview is already complete")
    record = QARecord(
        proposal_id=proposal_id,
        section=question["section"],
        question_key=question["question_key"],
        question=question["question"],
        answer=payload.answer,
    )
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


@router.get("/status")
def interview_status(proposal_id: UUID, session: SessionDep) -> dict:
    answered = set(
        session.exec(select(QARecord.question_key).where(QARecord.proposal_id == proposal_id)).all()
    )
    question = next_question(answered)
    return {
        "answered_count": len(answered),
        "total_count": len(DISCOVERY_QUESTIONS),
        "next_question": question,
        "complete": question is None,
    }
