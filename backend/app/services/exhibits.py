# backend/app/services/exhibits.py
"""Supporting tables; currency is reserved for explicitly labelled provisional third-party estimates."""

import re

from app.schemas.proposal_writer import Exhibit, PricingCostModel, ProposalDraft
from app.services.price_text import our_amounts

MAX_EXHIBITS = 8
MAX_WRITER_EXHIBITS = 6
MIN_COLUMNS, MAX_COLUMNS = 2, 8
MAX_ROWS = 60
MAX_TITLE, MAX_INTRO, MAX_COLUMN, MAX_CELL = 120, 600, 60, 300
TASK_BREAKDOWN_TITLE = "Milestone task breakdown"
THIRD_PARTY_TITLE_RE = re.compile(r"(?i)\bestimate \(third-party, provisional\)\s*$")
INTERNAL_NOTE_RE = re.compile(r"(?i)\bbrandon(?:['’]s\b|-only\b)|\b(?:ceo|founder)-only\b|\battendance\b[^.]{0,40}\bassumed\b")
CURRENCY_RE = re.compile(r"\$\s?\d|\d[\d,.]*\s?(?:USD|dollars?)\b|\bUSD\s?\d", re.IGNORECASE)
CELL_MARKUP_RE = re.compile(r"[|<>\n\r]")
INTRO_MARKUP_RE = re.compile(r"[|<>\n\r]")
# The columns of a table that hold prices, and the ones that count something ("Total hours", "Error rate").
PRICE_COLUMN_RE = re.compile(r"(?i)\b(?:price|rate|fee|cost|amount|charge)s?\b")
TOTAL_COLUMN_RE = re.compile(r"(?i)\btotals?\b")
COUNT_COLUMN_RE = re.compile(r"(?i)(?<!per )(?<!an )(?<!/)\b(?:hours?|hrs?|days?|weeks?|months|count|number|users?|records?|items|points?)\b"
                             r"|\b(?:error|response|success|conversion|refresh|sample) rate\b")
NUMBER_CELL_RE = re.compile(r"(?i)^\W*\d[\d,]*(?:\.\d+)?\s*(?:k|m)?\s*(?:/\s*(?:hour|hr|h))?$")


def _hides_prices(draft: ProposalDraft) -> bool:
    return draft.pricing_model is not None and draft.pricing_model.prices_hidden


def _price_columns(labels: list[str]) -> list[int]:
    """The columns that hold prices. A total beside columns of hours, with no price column, is a total of hours."""
    priced = [i for i, label in enumerate(labels) if PRICE_COLUMN_RE.search(label) and not COUNT_COLUMN_RE.search(label)]
    if priced or not any(COUNT_COLUMN_RE.search(label) for label in labels):
        priced += [i for i, label in enumerate(labels) if TOTAL_COLUMN_RE.search(label) and not COUNT_COLUMN_RE.search(label)]
    return priced


def _states_a_price(ex: Exhibit) -> bool:
    """A price in any wording, or a column of plain numbers under a price heading. A third-party estimate may have both."""
    if THIRD_PARTY_TITLE_RE.search(ex.title):
        return False
    texts = [ex.title, ex.intro, *ex.columns, *(cell for row in ex.rows for cell in row)]
    return (any(our_amounts(text) for text in texts)
            or any(NUMBER_CELL_RE.search(row[i]) for row in ex.rows for i in _price_columns(ex.columns) if i < len(row)))


def validate_exhibit(ex: Exhibit, *, hidden: bool = False) -> list[str]:
    """Every rule the exhibit breaks; an empty list means it may be saved and rendered. `hidden`: the draft does not show
    its prices, so a table may not hold one either, with or without a currency."""
    problems: list[str] = []
    if not ex.title.strip() or len(ex.title) > MAX_TITLE:
        problems.append(f"title must be 1-{MAX_TITLE} characters")
    if len(ex.intro) > MAX_INTRO:
        problems.append(f"intro is longer than {MAX_INTRO} characters")
    if not MIN_COLUMNS <= len(ex.columns) <= MAX_COLUMNS:
        problems.append(f"needs {MIN_COLUMNS}-{MAX_COLUMNS} columns")
    if any(not label.strip() or len(label) > MAX_COLUMN for label in ex.columns):
        problems.append(f"column labels must be 1-{MAX_COLUMN} characters")
    if not 1 <= len(ex.rows) <= MAX_ROWS:
        problems.append(f"needs 1-{MAX_ROWS} rows")
    for number, row in enumerate(ex.rows, 1):
        if len(row) != len(ex.columns):
            problems.append(f"row {number} has {len(row)} cells for {len(ex.columns)} columns")
        if any(len(cell) > MAX_CELL for cell in row):
            problems.append(f"row {number} has a cell longer than {MAX_CELL} characters")
    texts = [ex.title, *ex.columns, *(cell for row in ex.rows for cell in row)]
    if any(CELL_MARKUP_RE.search(text) for text in texts) or INTRO_MARKUP_RE.search(ex.intro):
        problems.append("text may not contain |, <, > or line breaks")
    if not THIRD_PARTY_TITLE_RE.search(ex.title) and any(CURRENCY_RE.search(text) for text in [*texts, ex.intro]):
        problems.append("contains a currency amount (dollar figures belong in the Pricing section)")
    elif hidden and _states_a_price(ex):
        problems.append("contains a price, and this proposal does not show its prices")
    return problems


def _plain_cell(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("|", "/").replace("<", "").replace(">", "")).strip()


def build_task_breakdown_exhibit(cost_model: PricingCostModel | None) -> Exhibit | None:
    """The computed exhibit: one row per milestone task, hours only. A note that carries a
    currency amount is left blank so the table never repeats Pricing figures."""
    if cost_model is None:
        return None
    rows = []
    for milestone in cost_model.milestones:
        for task in milestone.tasks:
            note = _plain_cell(task.notes or "")
            rows.append([_plain_cell(milestone.milestone), _plain_cell(task.task), f"{task.hours:g}", "" if CURRENCY_RE.search(note) or INTERNAL_NOTE_RE.search(note) else note])
    if not rows:
        return None
    return Exhibit(title=TASK_BREAKDOWN_TITLE, columns=["Milestone", "Task", "Hours", "Notes"], rows=rows, source="computed")



def apply_exhibits(draft: ProposalDraft, include: bool) -> ProposalDraft:
    """Final exhibits for a fresh writer draft: none when the flag is off; otherwise the computed
    task breakdown first, then valid writer tables (source forced to writer, capped). Every
    dropped table is noted in adversarial_estimate_notes."""
    if not include:
        return draft.model_copy(update={"exhibits": []})
    notes = list(draft.adversarial_estimate_notes)
    kept: list[Exhibit] = []
    candidates = []
    computed = build_task_breakdown_exhibit(draft.pricing_model)
    if computed:
        candidates.append(computed)
    for index, item in enumerate(draft.exhibits):
        writer_table = item.model_copy(update={"source": "writer", "intro": re.sub(r"\s+", " ", item.intro).strip()})
        if index >= MAX_WRITER_EXHIBITS:
            notes.append(f'Exhibit "{writer_table.title}" was dropped: more than {MAX_WRITER_EXHIBITS} writer exhibits.')
            continue
        candidates.append(writer_table)
    for candidate in candidates:
        problems = validate_exhibit(candidate, hidden=_hides_prices(draft))
        if problems:
            notes.append(f'Exhibit "{candidate.title}" was dropped: {"; ".join(problems)}.')
        elif len(kept) < MAX_EXHIBITS:
            kept.append(candidate)
    return draft.model_copy(update={"exhibits": kept, "adversarial_estimate_notes": notes})


def refresh_computed_exhibit(draft: ProposalDraft) -> ProposalDraft:
    """Rebuild the computed task breakdown from the draft's current pricing model (after a pricing
    regeneration). Writer tables are kept in place; drafts without a computed exhibit are unchanged. Once the draft
    hides its prices, a writer table that states one is dropped, and noted as apply_exhibits notes it."""
    writer_tables = [item for item in draft.exhibits if item.source != "computed"]
    if _hides_prices(draft) and (priced := [item for item in writer_tables if _states_a_price(item)]):
        writer_tables = [item for item in writer_tables if item not in priced]
        notes = [f'Exhibit "{item.title}" was dropped: contains a price, and this proposal does not show its prices.' for item in priced]
        draft = draft.model_copy(update={
            "exhibits": [item for item in draft.exhibits if item not in priced],
            "adversarial_estimate_notes": [*draft.adversarial_estimate_notes, *notes]})
    if not any(item.source == "computed" for item in draft.exhibits):
        return draft
    rebuilt = build_task_breakdown_exhibit(draft.pricing_model)
    kept = [rebuilt] if rebuilt and not validate_exhibit(rebuilt) else []
    return draft.model_copy(update={"exhibits": kept + writer_tables})


class ExhibitValidationError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("Invalid exhibits: " + " | ".join(problems))


def require_valid_exhibits(items: list[Exhibit], *, hidden: bool = False) -> None:
    problems = [f'exhibit {index} "{item.title}": {problem}' for index, item in enumerate(items, 1)
                for problem in validate_exhibit(item, hidden=hidden)]
    if len(items) > MAX_EXHIBITS:
        problems.append(f"at most {MAX_EXHIBITS} exhibits")
    if problems:
        raise ExhibitValidationError(problems)


def exhibit_heading(index: int, ex: Exhibit) -> str:
    return f"Appendix {chr(ord('A') + index)} — {ex.title}"


def exhibit_table_markdown(ex: Exhibit) -> str:
    lines = ["| " + " | ".join(ex.columns) + " |", "| " + " | ".join("---" for _ in ex.columns) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in ex.rows]
    return "\n".join(lines)


def exhibits_markdown(items: list[Exhibit]) -> str:
    blocks = []
    for index, item in enumerate(items):
        block = [f"## {exhibit_heading(index, item)}", ""]
        if item.intro.strip():
            block += [item.intro.strip(), ""]
        block.append(exhibit_table_markdown(item))
        blocks.append("\n".join(block))
    return "\n\n".join(blocks)
