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

# Level-1 headings only. Sub-headings (## 6.1 Pricing Model, the MSA's numbered
# clauses) stay inside their parent section's body.
_HEADING_RE = re.compile(r"^# (?!#)(.*)$", re.MULTILINE)
_LEADING_NUMBER_RE = re.compile(r"^\d+(\.\d+)*\.?\s*")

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
        }


def _flag_figures(where: str, body: str) -> list[dict]:
    """Report money/percentage tokens found in narrative text.

    Not scrubbed automatically -- redacting mid-sentence would mangle the prose.
    The operator resolves these before the draft is used.
    """
    flagged = []
    for match in _FIGURE_RE.finditer(body):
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
    return _LEADING_NUMBER_RE.sub("", heading.strip()).strip().lower()


def _split_sections(text: str) -> list[tuple[str, str]]:
    matches = list(_HEADING_RE.finditer(text))
    sections = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        # Drop a trailing horizontal rule left over from the section separator.
        body = re.sub(r"\n*-{3,}\s*$", "", body).strip()
        sections.append((match.group(1).strip(), body))
    return sections


def _split_limitations(body: str) -> list[str]:
    return [para.strip() for para in re.split(r"\n\s*\n", body) if para.strip()]


def scan_proposal_text(text: str) -> ScanReport:
    """Map a normalized proposal's headings onto importable fields."""
    report = ScanReport()
    for position, (heading, body) in enumerate(_split_sections(text)):
        key = _normalize(heading)

        if key in IGNORED_HEADINGS:
            report.ignored.append(heading)
            continue
        if key in SECTION_SYNONYMS:
            destination = SECTION_SYNONYMS[key]
            report.sections[destination] = body
            report.flagged_figures.extend(_flag_figures(destination, body))
            continue
        if key in LIMITATION_HEADINGS:
            report.scope_limitations = _split_limitations(body)
            report.flagged_figures.extend(_flag_figures("scope_limitations", body))
            continue
        if key in SCOPE_HEADINGS:
            report.qa_records.append(
                {
                    "section": "scope",
                    "question_key": "imported_scope_of_work",
                    "question": f"Imported: {heading}",
                    "answer": body,
                }
            )
            continue
        if key in PRICING_HEADINGS:
            report.reference_only["pricing_observed"] = body
            continue
        if key in MSA_HEADINGS:
            # Store the heading and a short excerpt only. The MSA is rendered
            # from the proposal's template, not from imported text.
            report.reference_only["msa_detected"] = f"{heading}\n\n{body[:280]}"
            continue
        if position == 0 and report.title is None:
            report.title = heading
            continue
        report.unmapped.append(heading)
    return report
