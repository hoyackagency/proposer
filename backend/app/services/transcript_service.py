from io import StringIO
from uuid import UUID

from sqlmodel import Session

from app.models import QARecord, Transcript
from app.services.proposal_questions import DISCOVERY_QUESTIONS

TRANSCRIPT_MAX_CHARS = 400_000
ANSWER_LINE_CHARS = 2000

KEYWORDS = {
    "what_need_to_accomplish": ["need", "build", "accomplish", "goal", "outcome"],
    "what_using_today": ["today", "currently", "using", "spreadsheet", "email", "system"],
    "why_need_this": ["because", "why", "growth", "urgent", "now"],
    "what_is_your_pain": ["pain", "frustrated", "slow", "manual", "problem", "waste"],
    "where_are_the_problems": ["where", "handoff", "intake", "accounting", "sales", "reporting"],
    "what_will_it_take": ["solution", "need to", "would take", "integrate", "automate"],
    "how_will_this_solve": ["solve", "reduce", "automatically", "so that"],
    "alternatives_tradeoffs": ["alternative", "tradeoff", "option", "instead"],
    "solution_costs": ["budget", "cost", "price", "deposit", "hours"],
    "what_did_we_talk_about": ["discussed", "talked", "meeting"],
    "why_should_you_do_this": ["should", "worth", "value", "benefit"],
}


def store_transcript(session: Session, proposal_id: UUID, content: str, filename: str | None = None) -> Transcript:
    transcript = Transcript(proposal_id=proposal_id, content=content, filename=filename)
    session.add(transcript)
    session.commit()
    session.refresh(transcript)
    return transcript


def extract_qa_from_transcript(session: Session, proposal_id: UUID, transcript: Transcript) -> list[QARecord]:
    lines = StringIO(transcript.content, newline=None)
    records: list[QARecord] = []
    for question in DISCOVERY_QUESTIONS:
        keywords = KEYWORDS[question["question_key"]]
        lines.seek(0)
        matches = []
        for line in lines:
            line = line.strip()
            normalized = line.lower()
            first = min((pos for key in keywords if (pos := normalized.find(key)) >= 0), default=None)
            if first is not None:
                start = max(0, min(first - ANSWER_LINE_CHARS // 2, len(line) - ANSWER_LINE_CHARS))
                matches.append(line[start:start + ANSWER_LINE_CHARS])
                if len(matches) == 3:
                    break
        if not matches:
            continue
        answer = " ".join(matches[:3])
        record = QARecord(
            proposal_id=proposal_id,
            section=question["section"],
            question_key=question["question_key"],
            question=question["question"],
            answer=answer,
            source="transcript",
            confidence_score=0.65,
        )
        session.add(record)
        records.append(record)
    session.commit()
    for record in records:
        session.refresh(record)
    return records
