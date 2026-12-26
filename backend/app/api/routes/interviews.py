from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import Proposal, QARecord
from app.schemas.industry import KindOfWorkRead, TradeAnswer, TradeAnswers, TradeChoiceRead, TradeQuestionRead, TradeQuestionsRead
from app.schemas.qa import InterviewAnswer, QARecordRead
from app.services import proposal_definition
from app.services.adversarial.service import review_in_progress
from app.services.import_service import strip_nul_bytes
from app.services.industries import questions as trade
from app.services.industries.resolve import KindOfWork, kind_of_work
from app.services.proposal_questions import DISCOVERY_QUESTIONS, answered_keys, next_question

router = APIRouter(prefix="/proposals/{proposal_id}/interview", tags=["interviews"])

REVIEW_IN_PROGRESS = "A review is running. You can change these answers when it is done."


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
        answer=strip_nul_bytes(payload.answer),
    )
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


@router.get("/status")
def interview_status(proposal_id: UUID, session: SessionDep) -> dict:
    answered = answered_keys(
        session.exec(select(QARecord.question_key).where(QARecord.proposal_id == proposal_id)).all()
    )
    question = next_question(answered)
    return {
        "answered_count": len(answered),
        "total_count": len(DISCOVERY_QUESTIONS),
        "next_question": question,
        "complete": question is None,
    }


def _trade_read(session, proposal: Proposal, kind: KindOfWork) -> TradeQuestionsRead:
    if kind.industry is None:
        return TradeQuestionsRead(kind_of_work=None, message=kind.message, questions=[])
    return TradeQuestionsRead(
        kind_of_work=KindOfWorkRead(key=kind.industry.key, name=kind.name), message=None,
        questions=[TradeQuestionRead(
            key=item.key, label=item.label, ask=item.ask, unit=item.unit, needed=item.needed, answer=item.answer,
            does_not_apply=item.does_not_apply,
            choices=[TradeChoiceRead(key=choice.key, label=choice.label) for choice in item.choices],
        ) for item in trade.asked(session, proposal, kind.industry)],
        newer_than_draft=proposal_definition.answers_after_draft(session, proposal.id))


@router.get("/trade", response_model=TradeQuestionsRead)
def read_trade_questions(proposal_id: UUID, session: SessionDep) -> TradeQuestionsRead:
    """The questions about the proposal's kind of work, with their answers. They are not part of the interview's count."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return _trade_read(session, proposal, kind_of_work(session, proposal))


def _answer(session, proposal_id: UUID, answers: dict[str, TradeAnswer]) -> TradeQuestionsRead:
    proposal = session.get(Proposal, proposal_id, with_for_update=True)  # one save at a time: no second row for a key
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if review_in_progress(session, proposal_id):  # the review reads the answers, as it reads the quote
        raise HTTPException(status_code=409, detail=REVIEW_IN_PROGRESS)
    kind = kind_of_work(session, proposal)
    try:
        for key, given in answers.items():
            trade.save(session, proposal, kind.industry, key, given.answer, given.does_not_apply, commit=False)
    except LookupError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail="This proposal does not ask that question.") from exc
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    session.commit()
    return _trade_read(session, proposal, kind)


@router.put("/trade", response_model=TradeQuestionsRead)
def answer_trade_questions(proposal_id: UUID, payload: TradeAnswers, session: SessionDep) -> TradeQuestionsRead:
    """Save several answers at once: all of them, or none when one is refused."""
    return _answer(session, proposal_id, payload.answers)


@router.put("/trade/{key}", response_model=TradeQuestionsRead)
def answer_trade_question(proposal_id: UUID, key: str, payload: TradeAnswer, session: SessionDep) -> TradeQuestionsRead:
    """Save one answer in place of the one before. The questions come back, because an answer can bring up others."""
    return _answer(session, proposal_id, {key: payload})
