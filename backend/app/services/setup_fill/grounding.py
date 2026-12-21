"""Check that the quoted supporting text occurs in the supplied source."""
import unicodedata
from dataclasses import dataclass
from typing import Any

_PUNCTUATION = str.maketrans("‘’“”‐‑–—", "''\"\"----")


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().translate(_PUNCTUATION).split())


@dataclass
class Finding:
    value: Any
    evidence: str
    confidence: str
    note: str | None = None
    preview: dict | None = None


def check(answer, normalized_source: str) -> Finding:
    evidence = normalize(answer.evidence)
    note = None
    if not evidence:
        note = "No quote was given."
    elif evidence not in normalized_source:
        note = "The quote was not found in your text."
    return Finding(answer.model_dump(mode="json", exclude_none=True)["value"], answer.evidence,
                   "low" if note else answer.confidence, note)
