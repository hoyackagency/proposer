# backend/app/services/exhibits.py
"""Exhibits: dollar-free supporting tables for the standard template (spec 2026-10-12-exhibits-design)."""

import re

from app.schemas.proposal_writer import Exhibit, PricingCostModel

MAX_EXHIBITS = 8
MAX_WRITER_EXHIBITS = 6
MIN_COLUMNS, MAX_COLUMNS = 2, 8
MAX_ROWS = 60
MAX_TITLE, MAX_INTRO, MAX_COLUMN, MAX_CELL = 120, 600, 60, 300
TASK_BREAKDOWN_TITLE = "Milestone task breakdown"
CURRENCY_RE = re.compile(r"\$\s?\d|\d[\d,.]*\s?(?:USD|dollars?)\b|\bUSD\s?\d", re.IGNORECASE)
CELL_MARKUP_RE = re.compile(r"[|<>\n\r]")
INTRO_MARKUP_RE = re.compile(r"[|<>]")


def validate_exhibit(ex: Exhibit) -> list[str]:
    """Every rule the exhibit breaks; an empty list means it may be saved and rendered."""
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
    if any(CURRENCY_RE.search(text) for text in [*texts, ex.intro]):
        problems.append("contains a currency amount (dollar figures belong in the Pricing section)")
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
            rows.append([_plain_cell(milestone.milestone), _plain_cell(task.task), f"{task.hours:g}", "" if CURRENCY_RE.search(note) else note])
    if not rows:
        return None
    return Exhibit(title=TASK_BREAKDOWN_TITLE, columns=["Milestone", "Task", "Hours", "Notes"], rows=rows, source="computed")
