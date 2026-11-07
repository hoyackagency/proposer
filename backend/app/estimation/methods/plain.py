# backend/app/estimation/methods/plain.py
"""Input-text helpers shared by the engine-run schemas and the work-package schemas (kept here so neither imports the other)."""

import re

from pydantic import BaseModel, ConfigDict


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# Labels and notes are plain words: money, percentages and hour figures come only from the engine (WS6 spec A1).
FIGURES = re.compile(r"[$%]|\d[\s-]*(?:h|hrs?|hours?)\b", re.IGNORECASE)


def plain_text(value: str | None, limit: int, what: str) -> str | None:
    if value is None:
        return None
    text = " ".join(value.split())
    if not text:
        raise ValueError(f"{what} must not be blank")
    if len(text) > limit:
        raise ValueError(f"{what} must be at most {limit} characters")
    if FIGURES.search(text):
        raise ValueError(f"{what} must not carry money, percentages or hours; the engine supplies every figure")
    return text
