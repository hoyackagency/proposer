"""The layout kit (the layout editor's output, checked item by item before the export uses it). Task 7 added the two models the
registry reads; Task 8 adds the rest of the kit, its hash and the deterministic acceptance (spec §5.5).

Import rules (Global Constraints): the module-level imports stay pydantic, typing, hashlib, re, types.SimpleNamespace,
layout.report and layout.holes.LIMITS. Everything from export_check, adversarial, document_service and layout.registry is
imported inside the functions that need it (Task 8, `_deps()`): export_check/checks.py imports export_check/model.py, which imports
layout/report.py, so a module-level import of either here would be a cycle that leaves ExportFacts undefined."""

import hashlib
import re
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from pydantic.json_schema import SkipJsonSchema

from app.services.layout.holes import LIMITS
from app.services.layout.report import Declined  # noqa: F401  (re-exported: kit.Declined is the one name every task uses)

PROPOSED_LABEL = "Hoyack's proposed approach for this engagement; confirmed at kickoff"

# The standard template's headings: where a pull line may sit.
SECTIONS = ("Engagement at a Glance", "Overview & Objectives", "Issues You Face", "Solutions That Define Success", "Relevant Experience",
            "Scope Limitations (Phase 1)", "Pricing", "Appendices", "Executive Summary")
# The prose sections a replacement may stand in for (Pricing, Scope Limitations and the glance are tables and lists): heading -> draft key.
SECTION_KEYS = {"Overview & Objectives": "overview_objectives", "Issues You Face": "issues_you_face",
                "Solutions That Define Success": "solutions_that_define_success", "Executive Summary": "executive_summary"}
FILLER_HEADINGS = {"engagement_cadence": "How we run the engagement", "risk_management": "How we manage risk", "phase_gates": "Phase gates"}
FILLER_ROW_KINDS = {"engagement_cadence": "cadence", "phase_gates": "phase_gates"}
FILLER_WORDS = (120, 220)
TEXT_RULES = ("placeholder", "stray_dollars", "internal_leak", "warranty_language")
ATTRIBUTION_RES = (
    re.compile(r"[—–-]\s*[A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*)*\s*$"),
    re.compile(r"(?i)\b(?:said|says|wrote|according to)\b"),
    re.compile(r"\bby\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\s*$"),
)
_NAME_RE = re.compile(r"[A-Z][A-Za-z0-9&'.-]*")
_POSSESSIVE_RE = re.compile(r"['’]s$")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’]*")
# Function words a table cell may add without the draft stating them (a cell is a phrase, not a quotation).
_FUNCTION_WORDS = frozenset(
    "a an the and or but nor of in on at to for by with from into onto per via as than then is are was were be been being "
    "it its this that these those each every all any our your their his her we you they he she them us not no".split())
# The draft section a candidate's rows may restate besides its quotes (F1); the filler headings have none (quotes only).
BACKING_KEYS = {**SECTION_KEYS, "Scope Limitations (Phase 1)": "scope_limitations", "Pricing": "pricing"}
_UPWORK_ON = SimpleNamespace(upwork_safe=True)   # _upwork_safe_text reads only proposal.upwork_safe


class RiskRow(BaseModel):
    """One risk, as the heat map and the register table read it (the owner's Low / Medium / High scale)."""

    risk: str
    likelihood: Literal["Low", "Medium", "High"]
    impact: Literal["Low", "Medium", "High"]
    mitigation: str
    owner: str | None = None


class ChartCandidate(BaseModel):
    """A chart or table the layout editor nominates for a section; `rows` stay None for a numeric kind (registry code computes them)."""

    section: str
    kind: str
    rows: list[dict] | None = None
    source_quotes: list[str] = []
    replaces: list[str] = []
    title: str | None = None
    assumption: str | None = None


class TightenedSection(BaseModel):
    """A section's prose rewritten shorter; must_keep are sentences of it that must survive word for word."""

    section: str
    text: str
    must_keep: list[str]


class FillerSection(BaseModel):
    """A short new section for a page that has room: its prose, plus the rows of its table (or the risks of its heat map)."""

    key: Literal["engagement_cadence", "risk_management", "phase_gates"]
    heading: str
    text: str
    rows: list[dict] = []
    risks: list[RiskRow] = []


class PullLine(BaseModel):
    section: str
    text: str


class LayoutKit(BaseModel):
    draft_hash: str
    candidates: list[ChartCandidate] = []
    tightened: list[TightenedSection] = []
    fillers: list[FillerSection] = []
    pull_lines: list[PullLine] = []
    # Render-time only (document_service fills it from charts.resolve_kit before the loop); never stored, not in the JSON schema.
    # accept_kit never reads it. kind -> ChartImage.
    images: SkipJsonSchema[dict | None] = Field(default=None, exclude=True)


class KitRejected(Exception):
    """accept_kit found nothing left to use; the editor stores the run as failed with `declined`."""

    def __init__(self, declined: list[Declined]) -> None:
        super().__init__("; ".join(f"{d.item}: {d.reason}" for d in declined) or "the kit offered nothing")
        self.declined = declined


def _deps() -> SimpleNamespace:
    from app.services import document_service
    from app.services.adversarial import revision
    from app.services.adversarial.packet import canonical
    from app.services.export_check import checks, model
    from app.services.layout import overrides, registry

    return SimpleNamespace(
        canonical=canonical, figures=revision.figures, sentences=revision.sentences, figure_problems=revision.figure_problems,
        original_text=revision.original_text, commitment_phrases=revision.commitment_phrases, CHECKS=checks.REGISTRY,
        ExportText=model.ExportText, Section=model.Section, ExportFacts=model.ExportFacts,
        plain_text=document_service._plain_text_for_layout, upwork_safe_text=document_service._upwork_safe_text,
        registry=registry, split_prose_template=overrides.split_prose_template)


def draft_hash(draft_raw: dict, offer_row_id: str | None = None) -> str:
    """Bind a kit to the stored draft and the engine offer row that priced it (§3.12)."""
    value = _deps().canonical(draft_raw)
    if offer_row_id is not None:
        value += "\noffer:" + offer_row_id
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def first_error(exc: ValidationError) -> str:
    """The first validation problem, with its dotted field path when present."""
    error = exc.errors()[0]
    path = ".".join(str(part) for part in error["loc"])
    return f"{path}: {error['msg']}" if path else error["msg"]


def _text_rule_hits(section: str, text: str) -> list[str]:
    """The export checks' text rules (placeholder, stray dollars, internal leak words, warranty wording) over one text under a
    section heading: the hit messages. Not raw_markdown: kit prose is Markdown that the HTML stage renders."""
    deps = _deps()
    text_in = deps.ExportText([deps.Section(section, section, text)])
    facts = deps.ExportFacts(format="pdf")
    return [hit.message for rule in TEXT_RULES for hit in deps.CHECKS[rule].fn(text_in, facts)]


def _collapse(text: str) -> str:
    """A run of two or more spaces inside a line prints as a forced line break (prose_html): never in accepted kit text (ruling P77)."""
    return "\n".join(re.sub(" {2,}", " ", line).strip(" ") for line in text.split("\n"))


def _cells(value):
    """Every value a row carries as text: strings as they are, numbers through str, list and dict items recursively, None skipped
    (ruling P30)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, bool) or value is None:
        return
    elif isinstance(value, (int, float)):
        yield str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _cells(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _cells(item)


def _mapped(value, fn):
    """The value with every string in it passed through fn."""
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        return {key: _mapped(item, fn) for key, item in value.items()}
    if isinstance(value, list):
        return [_mapped(item, fn) for item in value]
    return value


def _found(needle: str, haystack: str) -> bool:
    return " ".join(needle.split()) in " ".join(haystack.split())


def _name(word: str) -> str:
    """A capitalised word as a name: sentence-final punctuation and a possessive dropped ("Acme's" is Acme, F6)."""
    return _POSSESSIVE_RE.sub("", word.rstrip(".,;:'-&")).rstrip(".,;:'-&")


def _stem(word: str) -> str:
    """One word as the backing check compares it: lowercased, without a possessive, a simple inflection or a final e."""
    word = _POSSESSIVE_RE.sub("", word.lower()).strip("'’")
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)]
            break
    return word.rstrip("e") or word


def _content_words(text: str) -> list[str]:
    """The words of a text that carry content (hyphenated words split), as _stem compares them."""
    return [_stem(part) for word in _WORD_RE.findall(text) for part in word.split("-")
            if part and part.lower() not in _FUNCTION_WORDS]


class _Figures:
    """The figures of a text for provenance (F3): money and percent figures match on (kind, value), so a percent never stands on an
    equal bare number of hours; a plain number or a token matches any figure of the same value. Money formats stay normalised
    ($38,500 = 38500 = 38.5k)."""

    def __init__(self, figures, text: str) -> None:
        self.figures = figures
        found = list(figures(text))
        self.values = {value for _, value, _ in found}
        self.typed = {(kind, value) for kind, value, _ in found if kind in ("money", "percent")}

    def missing(self, texts) -> str | None:
        """The first figure in the texts this text does not state, as written."""
        for text in texts:
            for kind, value, matched in self.figures(text):
                stated = (kind, value) in self.typed if kind in ("money", "percent") else value in self.values
                if not stated:
                    return matched
        return None


class _Acceptance:
    """One accept_kit call: the corpus's figure values are computed once, every kit string is cleaned (spaces collapsed, Upwork-safe
    masking) before any rule reads it, and each failing item is dropped with a Declined."""

    def __init__(self, draft_raw: dict, corpus: str, upwork_safe: bool) -> None:
        self.deps = _deps()
        self.draft_raw = draft_raw
        self.corpus = corpus
        self.upwork_safe = upwork_safe
        self.corpus_figures = _Figures(self.deps.figures, corpus)
        self._original = None

    def values(self, text: str) -> set[str]:
        return {value for _, value, _ in self.deps.figures(text)}

    def clean(self, text: str) -> str:
        text = _collapse(text)
        return self.deps.upwork_safe_text(text, _UPWORK_ON, None) if self.upwork_safe else text

    def unprovenanced(self, texts) -> str | None:
        """The first figure in the texts that the draft does not state, as `number X is not in the draft`."""
        matched = self.corpus_figures.missing(texts)
        return f"number {matched} is not in the draft" if matched is not None else None

    def commercial(self, texts) -> str | None:
        """The fillers' commercial-phrase rule (no charge, complimentary, guarantee, discount...) over every sentence (F9)."""
        for text in texts:
            for sentence in self.deps.sentences(text):
                phrases = self.deps.commitment_phrases(sentence)
                if phrases:
                    return f"commercial phrase: {phrases[0]}"
        return None

    def unbacked(self, c: ChartCandidate) -> str | None:
        """F1 (design §5.5, Q2 = b): an authored table prints as the draft's own content, without the proposed label, so every string
        cell must be backed by the candidate's quotes or its section's draft text: each content word (ignoring case, a possessive and
        simple inflection) and each figure (as provenance matches them). The first cell that is not, or None."""
        section = self.draft_raw.get(BACKING_KEYS.get(c.section, ""))
        backing = "\n".join([*c.source_quotes, *_cells(section)])
        words = set(_content_words(backing))
        figures = _Figures(self.deps.figures, backing)
        for cell in _cells(c.rows):
            if not isinstance(cell, str):
                continue
            if any(word not in words for word in _content_words(cell)):
                return cell
            matched = figures.missing([cell])
            if matched is not None:
                return matched
        return None

    def rule_hits(self, section: str, texts) -> str | None:
        hits = _text_rule_hits(section, "\n".join(texts))
        return "; ".join(hits) if hits else None

    def original_licences(self):
        if self._original is None:
            self._original = self.deps.original_text(self.draft_raw)
        return self._original

    # -- candidates --------------------------------------------------------------------------------------------------

    def candidate(self, c: ChartCandidate, kept: list[ChartCandidate], declined: list[Declined]) -> ChartCandidate | None:
        item = f"candidate {c.kind} ({c.section})"

        def no(reason: str) -> None:
            declined.append(Declined(item=item, reason=reason))

        registry = self.deps.registry
        kind = registry.REGISTRY.get(c.kind)
        if kind is None:
            return no("unknown chart kind")
        if kind.renderer is None:
            return no("kind has no renderer this round")
        if c.section not in kind.fits_sections:
            return no("kind does not fit this section")
        if registry.computes_own_data(kind):
            # Registry code computes the data and the action title: the kit only nominates the kind.
            c = c.model_copy(update={"rows": None, "title": None, "assumption": None})
        else:
            c = c.model_copy(update={"rows": _mapped(c.rows, self.clean) if c.rows is not None else None,
                                     "title": self.clean(c.title) if c.title is not None else None,
                                     "assumption": self.clean(c.assumption) if c.assumption is not None else None})
            if kind.data_schema is not None:
                payload = {"rows": c.rows or [], **({"assumption": c.assumption} if c.assumption is not None else {})}  # as registry.choose validates
                try:
                    kind.data_schema.model_validate(payload)
                except ValidationError:
                    return no("rows do not match the kind's schema")
        if any(not _found(quote, self.corpus) for quote in c.source_quotes):
            return no("source quote not in the draft")
        if not registry.computes_own_data(kind):
            texts = [*([c.title] if c.title else []), *([c.assumption] if c.assumption else []), *_cells(c.rows)]
            problem = self.unprovenanced(texts)
            if problem:
                return no(problem)
            problem = self.rule_hits(c.section, texts) or self.commercial(texts)
            if problem:
                return no(problem)
            if c.kind == "kpi_before_after":
                if not all(self.pair_is_stated(row, c.source_quotes) for row in c.rows or []):
                    return no("KPI pair is not stated by the quoted sentence")
            elif not c.source_quotes:
                return no("authored rows need a source quote")
            else:
                # The KPI bars have their own rule (§5.8 item 2: one quoted sentence states the pair); every other authored kind
                # restates its quotes or its section.
                unbacked = self.unbacked(c)
                if unbacked is not None:
                    return no(f"row not backed by its source quotes or the section: {unbacked}")
        if any(k.section == c.section and k.kind == c.kind for k in kept):
            return no("duplicate candidate")
        missing = [span for span in c.replaces if not _found(span, self.corpus)]
        if missing:
            declined.append(Declined(item=item, reason="replaced span not in the draft; the chart adds, it does not replace"))
            c = c.model_copy(update={"replaces": [span for span in c.replaces if span not in missing]})
        return c

    def pair_is_stated(self, row, quotes: list[str]) -> bool:
        """Spec §5.8 item 2: one quoted draft sentence states every figure of the pair (never the joined quotes)."""
        needed = set().union(*(self.values(cell) for cell in _cells(row)))
        return any(needed <= self.values(sentence) for quote in quotes for sentence in self.deps.sentences(quote))

    # -- tightened sections ------------------------------------------------------------------------------------------

    def proper_names(self, text: str) -> list[str]:
        """The capitalised words that are not the first word of their sentence, without sentence-final punctuation (ruling P31)."""
        names: list[str] = []
        for sentence in self.deps.sentences(text):
            for match in _NAME_RE.finditer(sentence):
                name = _name(match.group(0))
                if match.start() > 0 and name and name not in names:
                    names.append(name)
        return names

    def tightened(self, t: TightenedSection, kept: list[TightenedSection]) -> tuple[TightenedSection | None, str | None]:
        key = SECTION_KEYS.get(t.section)
        if key is None:
            return None, "section cannot be tightened"
        if any(k.section == t.section for k in kept):
            return None, "duplicate tightened section"
        deps = self.deps
        text = self.clean(t.text)
        must_keep = [self.clean(sentence) for sentence in t.must_keep]
        original = self.draft_raw.get(key)
        prose, template = deps.split_prose_template(original if isinstance(original, str) else "")
        template_lines = {line.strip() for line in template.splitlines() if line.strip()}
        if deps.split_prose_template(text)[1] or any(line.strip() in template_lines for line in text.splitlines()):
            return None, "tightened text repeats the section's template block"
        if len(deps.plain_text(text)) >= len(deps.plain_text(prose)):
            return None, "not shorter than the section"
        kept_values = self.values(text)
        kept_names = {_name(match.group(0)) for sentence in deps.sentences(text) for match in _NAME_RE.finditer(sentence)}
        lost = next((matched for _, value, matched in deps.figures(prose) if value not in kept_values), None)
        lost = lost or next((name for name in self.proper_names(prose) if name not in kept_names), None)
        if lost:
            return None, f"drops a figure or name: {lost}"
        for sentence in must_keep:
            if not _found(sentence, text):
                return None, f"must-keep sentence missing: {sentence[:60]}"
        commercial, numbers = deps.figure_problems(text, self.original_licences())
        if commercial:
            return None, f"commercial phrase: {deps.commitment_phrases(commercial[0])[0]}"
        if numbers:
            return None, f"new figure: {numbers[0]}"
        problem = self.rule_hits(t.section, [text])
        if problem:
            return None, problem
        return t.model_copy(update={"text": text, "must_keep": must_keep}), None

    # -- pull lines --------------------------------------------------------------------------------------------------

    def pull_line(self, p: PullLine, kept: list[PullLine]) -> tuple[PullLine | None, str | None]:
        if p.section not in SECTIONS:
            return None, "unknown section"
        if any(k.section == p.section for k in kept):
            return None, "duplicate pull line"
        text = self.clean(p.text)
        words = len(text.split())
        if words > LIMITS.pull_line_max_words:
            return None, f"{words} words; a pull line has at most {LIMITS.pull_line_max_words}"
        if any(pattern.search(text) for pattern in ATTRIBUTION_RES):
            return None, "attributed quotation"
        problem = self.unprovenanced([text]) or self.rule_hits(p.section, [text]) or self.commercial([text])
        if problem:
            return None, problem
        return p.model_copy(update={"text": text}), None

    # -- fillers -----------------------------------------------------------------------------------------------------

    def filler(self, f: FillerSection) -> tuple[FillerSection | None, str | None]:
        deps = self.deps
        heading = FILLER_HEADINGS[f.key]
        text = self.clean(f.text)
        rows = _mapped(f.rows, self.clean)
        risks = [RiskRow.model_validate(_mapped(risk.model_dump(), self.clean)) for risk in f.risks]
        words = len(text.split())
        if not FILLER_WORDS[0] <= words <= FILLER_WORDS[1]:
            return None, f"{words} words; a filler has {FILLER_WORDS[0]} to {FILLER_WORDS[1]}"
        for sentence in deps.sentences(text):
            phrases = deps.commitment_phrases(sentence)
            if phrases:
                return None, f"commercial phrase: {phrases[0]}"
        texts = [text, *_cells(rows), *_cells([risk.model_dump() for risk in risks])]
        problem = self.unprovenanced(texts) or self.rule_hits(heading, texts)
        if problem:
            return None, problem
        return f.model_copy(update={"heading": heading, "text": text, "rows": rows, "risks": risks}), None


def accept_kit(kit: LayoutKit, draft_raw: dict, corpus: str, *, upwork_safe: bool) -> tuple[LayoutKit, list[Declined]]:
    """Spec §5.5: every item of the kit is checked on its own; a failing one is dropped with a Declined, and a kit with nothing
    left raises KitRejected. corpus is the bound Markdown the export renders (the provenance of every number)."""
    judge = _Acceptance(draft_raw, corpus, upwork_safe)
    declined: list[Declined] = []
    candidates: list[ChartCandidate] = []
    for candidate in kit.candidates:
        accepted = judge.candidate(candidate, candidates, declined)
        if accepted is not None:
            candidates.append(accepted)
    tightened: list[TightenedSection] = []
    for section in kit.tightened:
        accepted, reason = judge.tightened(section, tightened)
        if accepted is not None:
            tightened.append(accepted)
        else:
            declined.append(Declined(item=f"tightened {section.section}", reason=reason))
    fillers: list[FillerSection] = []
    for filler in kit.fillers:
        accepted, reason = judge.filler(filler)
        if accepted is not None:
            fillers.append(accepted)
        else:
            declined.append(Declined(item=f"filler {filler.key}", reason=reason))
    pull_lines: list[PullLine] = []
    for line in kit.pull_lines:
        accepted, reason = judge.pull_line(line, pull_lines)
        if accepted is not None:
            pull_lines.append(accepted)
        else:
            declined.append(Declined(item=f"pull line {line.section}", reason=reason))
    if not (candidates or tightened or fillers or pull_lines):
        raise KitRejected(declined)
    return kit.model_copy(update={"candidates": candidates, "tightened": tightened, "fillers": fillers, "pull_lines": pull_lines}), declined
