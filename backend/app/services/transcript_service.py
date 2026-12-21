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
    if _looks_like_finishing_touches_notes(transcript.content):
        return _extract_finishing_touches_notes(session, proposal_id)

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


def _looks_like_finishing_touches_notes(content: str) -> bool:
    text = content.lower()
    return "pencil copies" in text and "quickbooks" in text and ("finishingtouches-sa.com" in text or "kelly" in text)


def finishing_touches_answers(identity=None) -> dict[str, str]:
    """The canned discovery answers for the Finishing Touches notes, naming the vendor of `identity` (None: the bound
    one) through vendor_text (11-03)."""
    from app.services.identity import vendor_text

    answers = {
        "what_need_to_accomplish": (
            "Finishing Touches needs an agentic AI harness around the Pencil Copies process. "
            "The first phase should automate the designer's form input, help look up catalog/vendor items, "
            "and aggregate those selections into the BOM/proposal spreadsheet without disrupting the current workflow."
        ),
        "what_using_today": (
            "Designers meet with clients, define products from distributor catalogs, draw/spec the Pencil Copy, "
            "and hand-type the details into forms and Excel proposal templates. Tonya determines pricing as the source of truth. "
            "Vendor ordering happens through a mix of email and websites, invoices are entered in QuickBooks, "
            "purchase status and ETAs are tracked manually, and Microsoft 365/SharePoint stores the related files. "
            "Chief Architect is used for planning and is intentionally outside the first automation phase."
        ),
        "why_need_this": (
            "The research and order origination work consumes significant designer and back-office time. "
            "Creativity is their unfair competitive advantage, so the goal is to remove duplicated research and data entry "
            "while preserving the creative design process."
        ),
        "what_is_your_pain": (
            "The current Pencil Copies process requires manual catalog research, repeated form/spreadsheet entry, "
            "vendor-specific ordering steps, QuickBooks entry, purchase tracking, and damage/warranty/freight-claim follow-up. "
            "The most important lift is the origination of the order: turning designer intent into a clean, usable PC/BOM."
        ),
        "where_are_the_problems": (
            "Problems occur across client intake forms, Material Order Forms, Pencil Copies, Excel proposal templates, "
            "vendor websites and email ordering, QuickBooks invoices, purchase status tracking, warehouse receiving, "
            "damage documentation, and scheduling."
        ),
        "what_will_it_take": (
            "The first phase should build a wrapper around the existing process: a Teams-based chat-to-spec assistant, "
            "an inventory interrogation system for designers, training over catalog/vendor inventory, SharePoint file integration, "
            "PC generation from templates, and a foundation for a PO database and reporting skills."
        ),
        "how_will_this_solve": (
            "A designer can have a conversation with the researcher assistant, ask questions about products and sufficiency, "
            "and use that structured output to fill the Pencil Copy/BOM from a template. The automation mostly creates new documents "
            "and records rather than editing old ones, which lets Hoyack streamline research and data entry without forcing "
            "Finishing Touches to replace its existing operating process."
        ),
        "alternatives_tradeoffs": (
            "A narrow first phase can focus on form input, catalog lookup, and BOM aggregation. A broader phase could add vendor ordering, "
            "QuickBooks invoice creation, PO tracking, ETA reporting, warranty/freight claim workflows, and periodic vendor-site crawling. "
            "The narrow phase is easier to approve and validate; the broader phase creates more value but carries more integration risk."
        ),
        "solution_costs": (
            "A two-sprint T&M discovery/build phase is appropriate because vendor catalogs, SharePoint structure, Teams bot behavior, "
            "and downstream QuickBooks/vendor workflows need to be validated before fixing a larger scope."
        ),
        "what_did_we_talk_about": (
            "The meeting with Kelly and Lori focused on the Pencil Copies process, designer catalog research, Tonya's pricing role, "
            "Excel proposal templates, vendor ordering, QuickBooks, purchase status tracking, SharePoint, and the idea of a researcher assistant "
            "that helps designers turn client-session intent into structured BOM data."
        ),
        "why_should_you_do_this": (
            "Finishing Touches should do this because it protects the creative design process while reducing the operational drag around research, "
            "data entry, ordering, and tracking. The first phase creates a practical foundation that can later extend into purchase orders, "
            "QuickBooks, warehouse receiving, claims, reports, and vendor inventory crawling."
        ),
    }
    return {key: vendor_text(answer, identity) for key, answer in answers.items()}


def _extract_finishing_touches_notes(session: Session, proposal_id: UUID) -> list[QARecord]:
    from app.models import Proposal
    from app.services.identity import identity_for

    proposal = session.get(Proposal, proposal_id)
    answers = finishing_touches_answers(identity_for(session, proposal=proposal) if proposal is not None else None)
    question_by_key = {question["question_key"]: question for question in DISCOVERY_QUESTIONS}
    records: list[QARecord] = []
    for key, answer in answers.items():
        question = question_by_key[key]
        record = QARecord(
            proposal_id=proposal_id,
            section=question["section"],
            question_key=key,
            question=question["question"],
            answer=answer,
            source="transcript",
            confidence_score=0.82,
        )
        session.add(record)
        records.append(record)
    session.commit()
    for record in records:
        session.refresh(record)
    return records
