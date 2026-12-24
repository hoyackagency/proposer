"""The questions about the kind of work on a proposal, and their answers.

An answer is text and is kept as it was typed: no number is read out of it and nothing is multiplied. It is an ordinary
answer row (`driver.<quantity>` or `trade.<question>`), so it reaches the brief with the others. A quantity has one key
for every kind of work, so an answer survives a change of the kind of work.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlmodel import Session, select

from app.models import Proposal, QARecord
from app.services.import_service import strip_nul_bytes
from app.services.industries.content import CONTENT, Choice, Industry
from app.services.proposal_questions import is_trade_key

SECTION = "kind_of_work"
DOES_NOT_APPLY = "Does not apply"
CHOOSE_AN_ANSWER = "Choose one of the answers."


@dataclass(frozen=True)
class Asked:
    """One question or quantity, with the answer that is stored for it."""

    key: str
    ask: str
    needed: bool
    label: str | None = None
    unit: str | None = None
    choices: tuple[Choice, ...] = ()
    only_if: dict[str, list[str]] = field(default_factory=dict)
    text: str = ""  # as stored, and as the writer reads it

    @property
    def does_not_apply(self) -> bool:
        return self.text == DOES_NOT_APPLY

    @property
    def answer(self) -> str:
        """As the person gave it: the key of a choice, or the text."""
        if self.does_not_apply:
            return ""
        return next((choice.key for choice in self.choices if choice.label == self.text), self.text)


def _all(industry: Industry, stored: dict[str, str]) -> list[Asked]:
    """Every question of the kind of work, needed ones first; then every quantity, needed ones first."""
    questions = [Asked(key=f"trade.{item.key}", ask=item.ask, needed=item.needed, choices=item.choices or (),
                       text=stored.get(f"trade.{item.key}", "")) for item in industry.questions]
    quantities = [Asked(key=f"driver.{use.key}", ask=(driver := CONTENT.shared.drivers[use.key]).ask, needed=use.needed,
                        label=driver.label, unit=driver.unit, only_if=use.only_if or {},
                        text=stored.get(f"driver.{use.key}", "")) for use in industry.drivers]
    return [*sorted(questions, key=lambda item: not item.needed), *sorted(quantities, key=lambda item: not item.needed)]


def _stored(session: Session, proposal: Proposal) -> list[QARecord]:
    rows = session.exec(select(QARecord).where(QARecord.proposal_id == proposal.id)
                        .order_by(QARecord.created_at, QARecord.id)).all()
    return [row for row in rows if is_trade_key(row.question_key)]


def asked(session: Session, proposal: Proposal, industry: Industry) -> list[Asked]:
    """What to ask now. A quantity that depends on an answer is left out until that answer is given."""
    found = _all(industry, {row.question_key: row.answer for row in _stored(session, proposal)})
    answers = {item.key: item.answer for item in found}
    return [item for item in found
            if all(answers.get(f"trade.{question}") in wanted for question, wanted in item.only_if.items())]


def save(session: Session, proposal: Proposal, industry: Industry, key: str, answer: str, does_not_apply: bool) -> None:
    """Replace the answer; an empty one takes it back. LookupError: this kind of work does not ask it. The table has no rule
    against two rows for one key, so the caller holds the proposal and any second row goes here."""
    item = next((item for item in _all(industry, {}) if item.key == key), None)
    if item is None:
        raise LookupError(key)
    text = DOES_NOT_APPLY if does_not_apply else strip_nul_bytes(answer).strip()
    if item.choices and text and not does_not_apply:
        text = next((choice.label for choice in item.choices if choice.key == text), "")
        if not text:
            raise ValueError(CHOOSE_AN_ANSWER)
    rows = [row for row in _stored(session, proposal) if row.question_key == key]
    for row in rows[1:] if text else rows:
        session.delete(row)
    if text:
        row = rows[0] if rows else QARecord(proposal_id=proposal.id, section=SECTION, question_key=key,
                                            question=item.ask, answer=text)
        row.question, row.answer = item.ask, text
        session.add(row)
    session.commit()
