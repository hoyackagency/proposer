"""Scan an already-normalized proposal into an importable structure.

Deterministic heading mapping, no LLM. The scan writes nothing -- it produces a
report the operator reviews before committing.

Pricing found in the source is captured as reference only. It is never placed
in a client-facing section and never seeds a new proposal's pricing, because
source documents carry figures from whichever engine was current when they were
written (and, in at least one real case, a stated formula that does not compute).
"""

import re
from dataclasses import dataclass, field
from itertools import islice

MAX_HEADINGS = 1000
MAX_FIGURES = 5000


def _heading_re(level: int) -> re.Pattern:
    return re.compile(r"^#{%d} (?!#)(.*)$" % level, re.MULTILINE)


# Numbering and label noise stripped before matching: "1.", "6.1", "IV.",
# "Section 2 -", "Part Three:", plus markdown emphasis and trailing punctuation.
_LEADING_NUMBER_RE = re.compile(r"^\d+(\.\d+)*[.)]?\s*")
_LEADING_LABEL_RE = re.compile(
    r"^(section|part|chapter|phase|appendix)\s+([0-9]+|[ivxlc]+|one|two|three|four|five|six|seven|eight|nine|ten)\b[\s.:–—-]*",
    re.IGNORECASE,
)
_LEADING_ROMAN_RE = re.compile(r"^[ivxlc]+[.)]\s+", re.IGNORECASE)
_EMPHASIS_RE = re.compile(r"[*_`]")

# Substring fallback when no exact synonym matches. Ordered: first hit wins, so
# more specific phrases must precede generic ones. Mapping a section by keyword
# is recorded as low-confidence for operator review.
KEYWORD_RULES: list[tuple[tuple[str, ...], str]] = [
    (("scope limitation", "limitation", "exclusion", "out of scope", "not included"), "@limitations"),
    (("scope of work", "deliverable", "what we will build", "work to be performed"), "@scope"),
    (("pricing", "investment", "fee", "cost", "budget", "rates"), "@pricing"),
    (("master services", "msa", "terms and conditions", "agreement"), "@msa"),
    (("table of contents", "contents"), "@ignored"),
    (("issue", "problem", "challenge", "pain", "broken", "struggle", "today"), "issues_you_face"),
    (("solution", "approach", "how we", "what success", "proposed", "recommendation"), "solutions_that_define_success"),
    (("summary", "closing", "conclusion", "next step", "in closing"), "executive_summary"),
    (("overview", "objective", "opportunity", "introduction", "background", "goal"), "overview_objectives"),
]

SECTION_SYNONYMS: dict[str, str] = {
    "overview & objectives": "overview_objectives",
    "overview and objectives": "overview_objectives",
    "overview": "overview_objectives",
    "objectives": "overview_objectives",
    "issues you face": "issues_you_face",
    "problem": "issues_you_face",
    "problems": "issues_you_face",
    "challenges": "issues_you_face",
    "solutions that define success": "solutions_that_define_success",
    "solution": "solutions_that_define_success",
    "solutions": "solutions_that_define_success",
    "approach": "solutions_that_define_success",
    "executive summary": "executive_summary",
    "summary": "executive_summary",
}

SCOPE_HEADINGS = {"scope of work", "scope"}
LIMITATION_HEADINGS = {"scope limitations", "limitations", "exclusions", "out of scope"}
PRICING_HEADINGS = {"pricing", "investment", "fees", "cost", "pricing & investment"}
MSA_HEADINGS = {"master services agreement", "msa", "terms and conditions"}
IGNORED_HEADINGS = {"table of contents", "contents", "toc"}


# Currency and percentage tokens. Narrative sections routinely restate pricing
# in prose -- the sample proposal's Executive Summary quotes its own monthly fee
# and setup fee -- so heading-level separation alone does not keep stale figures
# out of an imported draft.
_FIGURE_RE = re.compile(r"\$\s?[\d,]+(?:\.\d{2})?|\b\d+(?:\.\d+)?%")


@dataclass
class ScanReport:
    title: str | None = None
    sections: dict[str, str] = field(default_factory=dict)
    scope_limitations: list[str] = field(default_factory=list)
    qa_records: list[dict] = field(default_factory=list)
    reference_only: dict[str, str] = field(default_factory=dict)
    unmapped: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    flagged_figures: list[dict] = field(default_factory=list)
    #: Headings placed by keyword rather than an exact synonym. Review these.
    low_confidence: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "title": self.title,
            "sections": self.sections,
            "scope_limitations": self.scope_limitations,
            "qa_records": self.qa_records,
            "reference_only": self.reference_only,
            "unmapped": self.unmapped,
            "ignored": self.ignored,
            "flagged_figures": self.flagged_figures,
            "low_confidence": self.low_confidence,
        }


def _flag_figures(where: str, body: str) -> list[dict]:
    """Report money/percentage tokens found in narrative text.

    Not scrubbed automatically -- redacting mid-sentence would mangle the prose.
    The operator resolves these before the draft is used.
    """
    flagged = []
    for match in _FIGURE_RE.finditer(body):
        if len(flagged) >= MAX_FIGURES:
            raise ValueError("Too many figures")
        figure = match.group(0).strip()
        # Percentages are frequently thresholds or accuracy targets rather than
        # pricing. Tagging the kind keeps currency high-signal so the operator
        # does not learn to ignore the list.
        flagged.append(
            {
                "location": where,
                "figure": figure,
                "kind": "currency" if figure.startswith("$") else "percent",
            }
        )
    return flagged


def _normalize(heading: str) -> str:
    """Reduce a heading to a comparable key.

    Strips markdown emphasis, numbering ("1.", "6.1", "IV."), label prefixes
    ("Section 2 —", "Part Three:"), and trailing punctuation, then lowercases
    and normalizes "&" to "and".
    """
    value = _EMPHASIS_RE.sub("", heading).strip()
    value = _LEADING_LABEL_RE.sub("", value)
    value = _LEADING_ROMAN_RE.sub("", value)
    value = _LEADING_NUMBER_RE.sub("", value)
    value = value.strip().strip(":;.,-–—").strip()
    value = value.lower().replace("&", "and")
    return " ".join(value.split())


def _split_at_level(text: str, level: int) -> list[tuple[str, str]]:
    matches = list(islice(_heading_re(level).finditer(text), MAX_HEADINGS + 1))
    if len(matches) > MAX_HEADINGS:
        raise ValueError("Too many headings")
    sections = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        # Drop a trailing horizontal rule left over from the section separator.
        body = re.sub(r"\n*-{3,}\s*$", "", body).strip()
        sections.append((match.group(1).strip(), body))
    return sections


def _recognized_count(sections: list[tuple[str, str]]) -> int:
    return sum(1 for heading, _ in sections if _classify(_normalize(heading))[0])


def _split_sections(text: str) -> list[tuple[str, str]]:
    """Split on whichever heading level actually carries the sections.

    Documents converted from Word frequently use ## for what the sample uses #.
    Splitting only at level 1 returned nothing at all for those -- no sections
    and no unmapped headings, so the failure was invisible. Try each level and
    keep the one that recognizes the most sections.
    """
    best: list[tuple[str, str]] = []
    best_score = 0
    for level in (1, 2, 3):
        candidate = _split_at_level(text, level)
        if not candidate:
            continue
        score = _recognized_count(candidate)
        if score > best_score:
            best, best_score = candidate, score
        elif best_score == 0 and not best:
            best = candidate
    return best


def _classify(key: str) -> tuple[str | None, bool]:
    """Map a normalized heading to a destination.

    Returns (destination, exact). Destinations prefixed with @ are the
    non-narrative buckets. ``exact`` is False for keyword matches, which are
    reported as low-confidence.
    """
    if key in IGNORED_HEADINGS:
        return "@ignored", True
    if key in SECTION_SYNONYMS:
        return SECTION_SYNONYMS[key], True
    if key in LIMITATION_HEADINGS:
        return "@limitations", True
    if key in SCOPE_HEADINGS:
        return "@scope", True
    if key in PRICING_HEADINGS:
        return "@pricing", True
    if key in MSA_HEADINGS:
        return "@msa", True
    for needles, destination in KEYWORD_RULES:
        if any(needle in key for needle in needles):
            return destination, False
    return None, False


def _split_limitations(body: str) -> list[str]:
    return [para.strip() for para in re.split(r"\n\s*\n", body) if para.strip()]


def scan_proposal_text(text: str) -> ScanReport:
    """Map a normalized proposal's headings onto importable fields."""
    report = ScanReport()
    for position, (heading, body) in enumerate(_split_sections(text)):
        destination, exact = _classify(_normalize(heading))

        if destination is None:
            # Only the very first heading may be the document title, and only
            # when it carries no body of its own. Anything else is a real
            # section the scanner failed to place, and must be reported rather
            # than silently absorbed.
            if position == 0 and report.title is None and len(body) < 400:
                report.title = heading
            else:
                report.unmapped.append(heading)
            continue

        if not exact:
            report.low_confidence.append({"heading": heading, "mapped_to": destination})

        if destination == "@ignored":
            report.ignored.append(heading)
        elif destination == "@limitations":
            report.scope_limitations = _split_limitations(body)
            report.flagged_figures.extend(_flag_figures("scope_limitations", body))
        elif destination == "@scope":
            report.qa_records.append(
                {
                    "section": "scope",
                    "question_key": "imported_scope_of_work",
                    "question": f"Imported: {heading}",
                    "answer": body,
                }
            )
        elif destination == "@pricing":
            report.reference_only["pricing_observed"] = body
        elif destination == "@msa":
            # Store the heading and a short excerpt only. The MSA is rendered
            # from the proposal's template, not from imported text.
            report.reference_only["msa_detected"] = f"{heading}\n\n{body[:280]}"
        else:
            report.sections[destination] = body
            report.flagged_figures.extend(_flag_figures(destination, body))
        if len(report.flagged_figures) > MAX_FIGURES:
            raise ValueError("Too many figures")
    return report
