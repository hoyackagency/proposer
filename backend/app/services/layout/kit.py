"""The layout kit (the layout editor's output, checked item by item before the export uses it). Task 7 added the two models the
registry reads; Task 8 adds the rest of the kit, its hash and the deterministic acceptance (spec §5.5).

Import rules (Global Constraints): the module-level imports stay pydantic, typing, hashlib, re, types.SimpleNamespace,
layout.report and layout.holes.LIMITS. Everything from export_check, adversarial, document_service and layout.registry is
imported inside the functions that need it (Task 8, `_deps()`): export_check/checks.py imports export_check/model.py, which imports
layout/report.py, so a module-level import of either here would be a cycle that leaves ExportFacts undefined."""

import hashlib
import re
from types import SimpleNamespace
from typing import Literal, NamedTuple, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.json_schema import SkipJsonSchema

from app.services.layout.holes import LIMITS
from app.services.layout.report import Declined  # noqa: F401  (re-exported: kit.Declined is the one name every task uses)

PROPOSED_LABEL = "Hoyack's proposed approach for this engagement; confirmed at kickoff"  # the seed identity's label


def proposed_label() -> str:
    """The label above a filler section, under the export identity's name: PROPOSED_LABEL for the seed, the legal
    name's for another organization, and no name when it has none."""
    from app.services.identity import current_identity, export_name

    name = export_name(current_identity())
    if not name:
        return "Proposed approach for this engagement; confirmed at kickoff"
    return f"{name}'s proposed approach for this engagement; confirmed at kickoff"


# The standard template's headings: where a pull line may sit.
SECTIONS = ("Engagement at a Glance", "Overview & Objectives", "Issues You Face", "Solutions That Define Success", "Relevant Experience",
            "Scope Limitations (Phase 1)", "Pricing", "Appendices", "Executive Summary")
# The prose sections a replacement may stand in for (Pricing, Scope Limitations and the glance are tables and lists): heading -> draft key.
SECTION_KEYS = {"Overview & Objectives": "overview_objectives", "Issues You Face": "issues_you_face",
                "Solutions That Define Success": "solutions_that_define_success", "Executive Summary": "executive_summary"}
FILLER_HEADINGS = {"engagement_cadence": "How we run the engagement", "risk_management": "How we manage risk", "phase_gates": "Phase gates"}
FILLER_ROW_KINDS = {"engagement_cadence": "cadence", "phase_gates": "phase_gates"}
SCHEMA_REASON = "rows do not match the kind's schema"
DENSITY_REASON = "below the kind's density: {min_text}"
SHADOW_REASON = "filler sections carry their own figure"
RISK_FIGURE_REASON = "risk figure needs 5 risks ({n} given)"
FILLER_ROWS_REASON = "filler rows do not match {kind} fields: {err}"
QUOTE_REASON = "source quote not in the draft"
DUPLICATE_FILLER_REASON = "duplicate filler"
UPWORK_CONTACT_REASON = "contact detail in an Upwork-safe export"
EXCERPT_MAX = 80
FILLER_WORDS = (120, 220)
TEXT_RULES = ("placeholder", "stray_dollars", "internal_leak", "warranty_language")
ATTRIBUTION_RES = (
    re.compile(r"[—–-]\s*[A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*)*\s*$"),
    re.compile(r"(?i)\b(?:said|says|wrote|according to)\b"),
    re.compile(r"\bby\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\s*$"),
    re.compile(r"(?i:\bas)\s+[A-Z][\w'’-]*(?:\s+[A-Z][\w'’-]*)*\s+put\s+it\b"),
    re.compile(r"\b(?!(?:The|A|An|This|That|These|Those|Our|Your|Their|Its|Each|Every)\b)[A-Z][\w'’-]*\s+notes\b"),
)
COMMERCIAL_FAMILIES = ("guarante", "warrant", "refund", "discount", "waiv", "rebate", "complimentary", "free of charge",
                       "at no cost", "no charge", "money back")
OFFER_ACTORS = ("we", "our", "us", "you", "your", "they", "their", "client", "vendor", "hoyack", "hoyack's")
CLAIM_CONDITION_RE = re.compile(r"\b(?:if|unless|until|except|only|provided|when|once|upon|subject to)\b.*", re.I)


GENERIC_TERMS = frozenset({"API", "SLA", "SLO", "KPI", "ROI", "ERP", "CRM", "POS", "PMS", "OTA", "AI", "IT", "UI", "UX", "PDF",
                           "CSV", "SQL", "SSO", "MFA", "QA", "MVP", "SaaS"})
POLARITY_RE = re.compile(r"\b(?:not|no|never|without|unless|except|only|until|excluded?|excludes|out of scope|optional)\b|n't", re.IGNORECASE)
CONDITION_REASON = "drops a condition: {sentence60}"
RESTATES_REASON = "restates a sentence of the section"
MONEY_WORD_RE = re.compile(r"(?i)\b(?:usd|dollars?)\b")
_DATE_HEADS = frozenset("Monday Tuesday Wednesday Thursday Friday Saturday Sunday January February March April May June July August "
                        "September October November December Mon Tue Tues Wed Thu Thur Thurs Fri Sat Sun Jan Feb Mar Apr Jun Jul Aug "
                        "Sep Sept Oct Nov Dec".split())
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

    model_config = ConfigDict(extra="forbid")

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
    # Render-time only; document_service fills this from charts.resolve_kit's omitted; accept_kit never reads it.
    omitted: SkipJsonSchema[dict[str, str] | None] = Field(None, exclude=True)


class KitRejected(Exception):
    """accept_kit found nothing left to use; the editor stores the run as failed with `declined`."""

    def __init__(self, declined: list[Declined]) -> None:
        super().__init__("; ".join(f"{d.item}: {d.reason}" for d in declined) or "the kit offered nothing")
        self.declined = declined


def _deps() -> SimpleNamespace:
    from app.services import document_service, greeting
    from app.services.adversarial import revision
    from app.services.adversarial.packet import canonical
    from app.services.charts import data
    from app.services.export_check import checks, model
    from app.services.layout import overrides, registry

    return SimpleNamespace(
        canonical=canonical, figures=revision.figures, sentences=revision.sentences, figure_problems=revision.figure_problems,
        sentence_figures=revision.sentence_figures,
        original_text=revision.original_text, commitment_phrases=revision.commitment_phrases, CHECKS=checks.REGISTRY,
        ExportText=model.ExportText, Section=model.Section, ExportFacts=model.ExportFacts,
        plain_text=document_service._plain_text_for_layout, upwork_safe_text=document_service._upwork_safe_text,
        registry=registry, split_prose_template=overrides.split_prose_template, min_risks=data.MIN_RISKS, greeting=greeting)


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


def _text_rule_findings(section: str, text: str) -> list[tuple[str, str]]:
    """The export checks' text rules (placeholder, stray dollars, internal leak words, warranty wording) over one text under a
    section heading: the hit messages and excerpts. Not raw_markdown: kit prose is Markdown that the HTML stage renders."""
    deps = _deps()
    text_in = deps.ExportText([deps.Section(section, section, text)])
    facts = deps.ExportFacts(format="pdf")
    return [(hit.message, hit.excerpt) for rule in TEXT_RULES for hit in deps.CHECKS[rule].fn(text_in, facts)]


def _text_rule_hits(section: str, text: str) -> list[str]:
    return [message for message, _ in _text_rule_findings(section, text)]


def _beyond(findings: list[tuple[str, str]], baseline_messages: Sequence[str]) -> list[tuple[str, str]]:
    """Remove only as many occurrences of a finding as the section itself carries."""
    from collections import Counter

    remaining = Counter(baseline_messages)
    hits = []
    for message, excerpt in findings:
        if remaining[message]:
            remaining[message] -= 1
        else:
            hits.append((message, excerpt))
    return hits


def baseline_rule_hits(section: str, text: str, section_text: str) -> list[str]:
    return [message for message, _ in _beyond(_text_rule_findings(section, text), _text_rule_hits(section, section_text))]


def _collapse(text: str) -> str:
    """Collapse inner space runs that prose_html would turn into line breaks, preserving list indentation (P77, LC6)."""
    def collapse_line(line: str) -> str:
        indent = len(line) - len(line.lstrip(" "))
        return (line[:indent] + re.sub(" {2,}", " ", line[indent:])).rstrip(" ")

    return "\n".join(collapse_line(line) for line in text.split("\n"))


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


def own_vendor_only(kit: "LayoutKit", source: str) -> "LayoutKit":
    """The kit with no other vendor in the texts and cells it prints: a model may write "Hoyack" as the owner of a risk in
    another workspace's document, and a filler is not checked against the draft word by word. The name stays when `source`
    (the proposal's own text) states it, apart from Proposer's own template sentences. Quotes, replaces and must_keep are
    matched against the draft and stay as they are. The Hoyack workspace's kit comes back unchanged."""
    from app.services.identity import SEED_VENDOR, in_export_voice, vendor_name, without_seed_vendor

    seed = SEED_VENDOR.lower()
    if seed in vendor_name().lower() or seed in in_export_voice(source).lower():
        return kit

    def own(item, *fields):
        values = {field: getattr(item, field) for field in fields}
        return item.model_copy(update={field: _mapped(value, without_seed_vendor) for field, value in values.items()})

    return kit.model_copy(update={
        "candidates": [own(c, "rows", "title", "assumption") for c in kit.candidates],
        "tightened": [own(t, "text") for t in kit.tightened],
        "fillers": [own(f, "heading", "text", "rows").model_copy(update={"risks": [own(r, "risk", "mitigation", "owner") for r in f.risks]})
                    for f in kit.fillers],
        "pull_lines": [own(p, "text") for p in kit.pull_lines]})


def _found(needle: str, haystack: str) -> bool:
    return " ".join(needle.split()) in " ".join(haystack.split())


def _name(word: str) -> str:
    """A capitalised word as a name: punctuation and a possessive dropped ("Acme's" is Acme, F6), including a trailing
    apostrophe, hyphen and ampersand (P31)."""
    return _POSSESSIVE_RE.sub("", word.rstrip(".,;:'-&")).rstrip(".,;:'-&")


def _stem(word: str) -> str:
    """One word as the backing check compares it: lowercased, without a possessive, a simple inflection or a final e."""
    word = _POSSESSIVE_RE.sub("", word.lower()).strip("'’")
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3 and not (suffix == "s" and word.endswith("ss")):
            word = word[: -len(suffix)]
            break
    return word.rstrip("e") or word


def _content_words(text: str) -> list[str]:
    """The words of a text that carry content (hyphenated words split), as _stem compares them."""
    return [_stem(part) for word in _WORD_RE.findall(text) for part in word.split("-")
            if part and part.lower() not in _FUNCTION_WORDS]


def _jaccard(left: str, right: str) -> float:
    a, b = set(_content_words(left)), set(_content_words(right))
    return len(a & b) / len(a | b) if a or b else 0.0


def _supported_improvement_disclaimer(source: str, claim: str) -> bool:
    """Recognize one bounded nominalization, not a general synonym/polarity licence.

    ``X configuration will be improved where supported, without guaranteeing Y`` may become
    ``Supported X improvements do not guarantee Y``. X and Y stay identical; only ``universal``
    may disappear from the negated outcome (neither wording promises that outcome). Full-clause
    matching preserves the support condition and excludes embedded actors, other conditions,
    extra commitments and affirmative guarantees.
    """
    def plain(text):
        return " ".join(text.strip().removesuffix(".").lower().split())

    noun = r"[a-z][a-z'’\-]*(?: [a-z][a-z'’\-]*)*"
    before = re.fullmatch(rf"(?P<topic>{noun}) configuration will be improved where supported, "
                         rf"without guaranteeing (?P<outcome>{noun})", plain(source))
    after = re.fullmatch(rf"supported (?P<topic>{noun}) improvements do not guarantee (?P<outcome>{noun})", plain(claim))
    if not before or not after or before["topic"] != after["topic"]:
        return False
    # A subject/object must be nominal; do not disguise a governing predicate or a further
    # condition as X/Y merely because the outer sentence matches the two templates.
    nominal = before["topic"] + " " + before["outcome"] + " " + after["outcome"]
    if (CLAIM_CONDITION_RE.search(nominal) or POLARITY_RE.search(nominal)
            or set(nominal.split()) & set(OFFER_ACTORS)
            or re.search(r"\b(?:will|shall|must|may|can|cannot|could|should|would|require[sd]?|asks?|promis\w*|guarante\w*)\b", nominal)):
        return False
    return after["outcome"] in {before["outcome"], before["outcome"].removeprefix("universal ")}


def _discount_accounting_reference(source: str, claim: str) -> bool:
    """Expand ``that discount`` from its one explicit antecedent in the same sentence.

    The target must retain the same subject and positive ``must account for`` obligation.
    A final ``, not just ...`` contrasts another accounting factor; it does not negate that
    obligation. This cannot license granting a discount or changing its amount/description.
    """
    def plain(text):
        return " ".join(text.strip().removesuffix(".").lower().split())

    before = re.fullmatch(r"(?:a|an|the) (?P<factor>[^,;.!?]+? discount) [^,;.!?]+, but "
                          r"(?P<subject>[a-z][a-z'’ -]*) must account for that discount"
                          r"(?:, not just [^,;.!?]+)?", plain(source))
    after = re.fullmatch(r"(?P<subject>[a-z][a-z'’ -]*) must account for the (?P<factor>[^,;.!?]+? discount)", plain(claim))
    if not before or not after:
        return False
    main = plain(source).split(", not just ", 1)[0]
    if (CLAIM_CONDITION_RE.search(main) or POLARITY_RE.search(main)
            or len(re.findall(r"\bdiscounts?\b", main)) != 2):
        return False
    return before["subject"] == after["subject"] and before["factor"] == after["factor"]


def _bounded_restatement_family(source: str, claim: str) -> str | None:
    if _supported_improvement_disclaimer(source, claim):
        return "guarante"
    if _discount_accounting_reference(source, claim):
        return "discount"
    return None


def _actors() -> str:
    """The actor words a claim clause may open with: the seed's (Hoyack among them) plus the bound workspace's own
    vendor name when it has one (11-03), so a client's draft that names its own company reads the same way."""
    from app.services.identity import NEUTRAL_VENDOR, SEED_VENDOR, vendor_name

    name = vendor_name()
    extra = "" if name in (SEED_VENDOR, NEUTRAL_VENDOR) else "|" + re.escape(name)
    return rf"we|you|they|Hoyack|client|vendor{extra}"


def _claim_actor(text: str):
    """Find the governing actor after an optional numeric calendar adjunct, not inside it.

    This only locates the subject; the original clause still supplies its words, conditions
    and polarity. Conditional prefixes such as ``only after approval`` are not stripped.
    """
    text = re.sub(r"^\s*(?:across|during|in|over)\s+(?:days?|weeks?|months?)\s+\d+"
                  r"(?:\s*[-–—]\s*\d+)?\s*,\s*", "", text, flags=re.I)
    return re.match(rf"\s*({_actors()})(?!\w)", text, re.I)


def _backed_nominal_object(claim: str, source: str) -> bool:
    """A client/vendor modifier in an exact deliverable object is not an asserted actor.

    Only a complete object introduced by deliver/provide/develop + an article qualifies;
    governed actions (ask/require ... to), finite predicates and commercial phrases do not.
    """
    label = claim.strip().removesuffix(".")
    if not re.match(r"(?:client|vendor)\b", label, re.I):
        return False
    if (POLARITY_RE.search(label) or CLAIM_CONDITION_RE.search(label)
            or any(family in label.lower() for family in COMMERCIAL_FAMILIES)
            or re.search(r"\b(?:will|shall|must|may|can|cannot|could|should|would|is|are|was|were|has|have|had|"
                         r"do|does|did|to|posts?|approves?|reviews?|refunds?|requires?|asks?|guarante\w*|promis\w*)\b", label, re.I)):
        return False
    return bool(re.search(r"\b(?:deliver|provide|develop)\s+(?:the|a|an)\s+" + re.escape(label)
                          + r"(?=\s*[,.;]|\s*$)", source, re.I))


def _money_shaped(matched: str, text: str) -> bool:
    """A plain number backs money only through its format or a nearby currency word."""
    if re.search(r"\d,\d{3}", matched) or re.search(r"[kKM]$", matched):
        return True
    # Do not borrow currency context from the mantissa of a different scaled value (70k != 70).
    continuation = r"(?!\d|[.,]\d|(?:\s?(?:k|mm|m|bn|b)|\s+(?:thousand|million|billion))\b)"
    for occurrence in re.finditer(r"(?<!\d)(?<!\d[.,])" + re.escape(matched) + continuation, text, re.IGNORECASE):
        before = text[:occurrence.start()].split()[-3:]
        after = text[occurrence.end():].split()[:3]
        if any(MONEY_WORD_RE.search(token) for token in [*before, *after]):
            return True
    return False


class _Figures:
    """The figures of a text for provenance (F3): money and percent figures match on (kind, value), so a percent never stands on an
    equal bare number of hours. Money can also stand on a money-shaped plain number; a plain number or a token matches any
    figure of the same value. Money formats stay normalised ($38,500 = 38500 = 38.5k)."""

    def __init__(self, figures, text: str) -> None:
        self.figures = figures
        found = list(figures(text))
        self.values = {value for _, value, _ in found}
        self.typed = {(kind, value) for kind, value, _ in found if kind in ("money", "percent")}
        self.money_plain = {value for kind, value, matched in found if kind == "plain" and _money_shaped(matched, text)}

    def missing(self, texts) -> str | None:
        """The first figure in the texts this text does not state, as written."""
        for text in texts:
            for kind, value, matched in self.figures(text):
                stated = (kind, value) in self.typed if kind in ("money", "percent") else value in self.values
                if kind == "money" and value in self.money_plain:
                    stated = True
                if not stated:
                    return matched
        return None


class _Problem(NamedTuple):
    reason: str
    excerpt: str | None = None


def claim_rule_hits(section: str, texts, section_text: str, quotes: Sequence[str] = (),
                    *, candidate: ChartCandidate | None = None) -> list[str]:
    """Recheck the restatement licence at export, including older stored kits."""
    acceptance = _Acceptance({BACKING_KEYS.get(section, ""): section_text}, section_text, False)
    problem = acceptance.commercial(texts, section, quotes) or acceptance.claim_polarity(texts, section, quotes, candidate=candidate)
    return [problem.reason] if problem else []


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
        self._section_texts: dict[str, str] = {}

    def values(self, text: str) -> set[str]:
        return {value for _, value, _ in self.deps.figures(text)}

    def clean(self, text: str) -> str:
        return _collapse(text)

    def has_contact(self, texts) -> bool:
        return self.upwork_safe and any(self.deps.upwork_safe_text(t, _UPWORK_ON, None) != t
                                        for t in texts if isinstance(t, str))

    def unprovenanced(self, texts) -> _Problem | None:
        """The first figure in the texts that the draft does not state, as `number X is not in the draft`."""
        matched = self.corpus_figures.missing(texts)
        return _Problem(f"number {matched} is not in the draft") if matched is not None else None

    def section_text(self, section: str) -> str:
        if section not in self._section_texts:
            self._section_texts[section] = "\n".join(_cells(self.draft_raw.get(BACKING_KEYS.get(section, ""))))
        return self._section_texts[section]

    def claim_clauses(self, text: str) -> list[str]:
        clauses = []
        for sentence in self.deps.sentences(text):
            for independent in sentence.split(";"):
                actor = ""
                # A conjunction inside a condition belongs to the same commitment.
                boundaries = re.finditer(rf"\b(?:and|but)\s+(?=(?:{_actors()}|posts?|approves?|reviews?|refunds?)(?!\w))"
                                         r"|,\s+so\s+(?!(?:that|long\s+as)\b)", independent, re.I)
                pieces, begin = [], 0
                for boundary in boundaries:
                    if not CLAIM_CONDITION_RE.search(independent[begin:boundary.start()]):
                        pieces.append(independent[begin:boundary.start()])
                        begin = boundary.end()
                pieces.append(independent[begin:])
                for clause in pieces:
                    named = re.match(rf"\s*({_actors()})(?!\w)", clause, re.I)
                    if named:
                        actor = named[1]
                    elif actor and re.match(r"\s*(?:posts?|approves?|reviews?|refunds?)\b", clause, re.I):
                        clause = actor + " " + clause.strip()
                    clauses.append(clause)
        return clauses

    def commercial_licensed(self, sentence: str, section: str, quotes: Sequence[str] = ()) -> bool:
        """A section may restate its commercial wording without adding words or offer actors."""
        backing = [self.section_text(section), *quotes]

        def family(phrase: str) -> str | None:
            phrase = phrase.replace("extra ", "").replace("additional ", "")
            return next((name for name in COMMERCIAL_FAMILIES if name in phrase), None)

        def actors(text: str) -> set[str]:
            tokens = {_POSSESSIVE_RE.sub("", word.lower().replace("’", "'")) for word in _WORD_RE.findall(text)}
            return tokens & {_POSSESSIVE_RE.sub("", actor) for actor in OFFER_ACTORS}

        def markers(text):
            return {m.lower() for m in POLARITY_RE.findall(text)} | set(re.findall(r"\b(?:if|when|provided)\b", text.lower()))

        sources = [clause for text in backing for clause in self.claim_clauses(text)]
        for claim in self.claim_clauses(sentence):
            families = {family(phrase) for phrase in self.deps.commitment_phrases(claim)}
            if not families:
                continue
            if None in families:
                return False
            supported = False
            for source in sources:
                source_families = {family(p) for p in self.deps.commitment_phrases(source)}
                if families == source_families == {_bounded_restatement_family(source, claim)}:
                    supported = True
                    break
                if not (families <= source_families and set(_content_words(claim)) <= set(_content_words(source))
                        and actors(claim) <= actors(source) and markers(claim) == markers(source)):
                    continue
                # A condition cannot be reduced to its marker alone ("if approved" != "if pilot fails").
                condition = CLAIM_CONDITION_RE.search(source)
                if condition and not set(_content_words(condition[0])) <= set(_content_words(claim)):
                    continue
                # Preserve order of content, actors and polarity: identical word sets can still reverse a promise.
                def tokens(text):
                    content = set(_content_words(text))
                    return [_stem(word) for word in _WORD_RE.findall(text)
                            if _stem(word) in content or word.lower() in OFFER_ACTORS or POLARITY_RE.fullmatch(word)]
                source_tokens = iter(tokens(source))
                if not all(any(token == backed for backed in source_tokens) for token in tokens(claim)):
                    continue
                # An infinitive commitment can belong to an embedded actor: "we ask you to refund"
                # does not license "we refund". Keep its governing actor/predicate prefix intact.
                governed = []
                for phrase in self.deps.commitment_phrases(source):
                    if family(phrase) not in families:
                        continue
                    action = re.search(re.escape(phrase), source, re.I)
                    prefix = source[:action.start()] if action else ""
                    if re.search(r"\bto\b", prefix, re.I):
                        target_tokens = iter(tokens(claim))
                        governed.append(all(any(token == backed for backed in target_tokens) for token in tokens(prefix)))
                if governed and not all(governed):
                    continue
                if re.search(r"\b(?:require|requires|with) your approval\b", source, re.I) and "approval" not in claim.lower():
                    continue
                supported = True
                break
            if not supported:
                return False
        return True

    def commercial(self, texts, section: str | None = None, quotes: Sequence[str] = ()) -> _Problem | None:
        """Commercial phrases need the section's licence; fillers remain absolute."""
        for text in texts:
            for sentence in self.deps.sentences(text):
                phrases = self.deps.commitment_phrases(sentence)
                if section is not None and self.commercial_licensed(sentence, section, quotes):
                    continue
                if phrases:
                    return _Problem(f"commercial phrase: {phrases[0]}", excerpt=sentence[:EXCERPT_MAX])
        return None

    def claim_polarity(self, texts, section: str, quotes: Sequence[str] = (),
                       *, candidate: ChartCandidate | None = None) -> _Problem | None:
        """Do not reverse a supported clause in a title, cell, or pull line, commercial or otherwise."""
        sources = [clause for text in [self.section_text(section), *quotes] for clause in self.claim_clauses(text)]
        # Exit criteria name the condition, not an unconditional authorization. Only exempt
        # the full condition predicate when the SAME row prints its source-exact Decision.
        # Count occurrences: an identical unguarded criterion in another row must still fail.
        from collections import Counter

        gate_conditions = Counter()
        if candidate is not None and candidate.kind == "phase_gates":
            def plain(text):
                return " ".join(text.strip().removesuffix(".").lower().split())
            printed = {plain(text) for text in texts if isinstance(text, str)}
            source_sentences = {plain(sentence) for text in [self.section_text(section), *quotes]
                                for sentence in self.deps.sentences(text)}
            for row in candidate.rows or []:
                decision = row.get("decision")
                if not isinstance(decision, str) or plain(decision) not in printed & source_sentences:
                    continue
                condition = re.search(r"\bonly (?:after|if)\s+(.+)", plain(decision))
                if condition:
                    for criterion in row.get("exit_criteria") or []:
                        if isinstance(criterion, str) and plain(criterion) == condition[1]:
                            gate_conditions[plain(criterion)] += 1
        def markers(text):
            return {m.lower() for m in POLARITY_RE.findall(text)} | set(re.findall(r"\b(?:if|when|provided)\b", text.lower()))
        def same_actor(source, target, actor):
            backed = _claim_actor(source)
            if backed is None or backed[1].lower() != actor[1].lower():
                return False
            target_calendar = target[:len(target) - len(actor.string)]
            source_calendar = source[:len(source) - len(backed.string)]
            if target_calendar and " ".join(target_calendar.lower().split()) != " ".join(source_calendar.lower().split()):
                return False
            # New calendar-prefix support is for the exact following clause, not a licence
            # to turn "we ask the client to review" into "we review" after dropping it.
            return backed.string == source or backed.string.lower().startswith(actor.string.strip().removesuffix(".").lower())
        for text in texts:
            for target in self.claim_clauses(text):
                if gate_conditions and gate_conditions[plain(target)]:
                    gate_conditions[plain(target)] -= 1
                    continue
                actor = _claim_actor(target)
                if actor:
                    supporting = [source for source in sources if set(_content_words(target)) <= set(_content_words(source))]
                    if not any(same_actor(source, target, actor) or _backed_nominal_object(target, source) for source in supporting):
                        return _Problem("claim changes its supporting clause's actor", excerpt=target[:EXCERPT_MAX])
                for source in sources:
                    target_words, source_words = set(_content_words(target)), set(_content_words(source))
                    related = _jaccard(source, target) >= 0.5 or (len(target_words) >= 2 and target_words <= source_words)
                    if related and markers(source) != markers(target) and not _bounded_restatement_family(source, target):
                        return _Problem(CONDITION_REASON.format(sentence60=source[:60]))
                    condition = CLAIM_CONDITION_RE.search(source)
                    if related and condition and not set(_content_words(condition[0])) <= target_words:
                        return _Problem(CONDITION_REASON.format(sentence60=source[:60]))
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

    def rule_hits(self, section: str, texts) -> _Problem | None:
        hits = _beyond(_text_rule_findings(section, "\n".join(texts)), _text_rule_hits(section, self.section_text(section)))
        return _Problem("; ".join(message for message, _ in hits), excerpt=hits[0][1][:EXCERPT_MAX]) if hits else None

    def original_licences(self):
        if self._original is None:
            self._original = self.deps.original_text(self.draft_raw)
        return self._original

    # -- candidates --------------------------------------------------------------------------------------------------

    def candidate(self, c: ChartCandidate, kept: list[ChartCandidate], declined: list[Declined]) -> ChartCandidate | None:
        item = f"candidate {c.kind} ({c.section})"

        def no(problem: str | _Problem) -> None:
            p = _Problem(problem) if isinstance(problem, str) else problem
            declined.append(Declined(item=item, reason=p.reason, excerpt=p.excerpt))

        registry = self.deps.registry
        kind = registry.REGISTRY.get(c.kind)
        if kind is None:
            return no("unknown chart kind")
        if kind.renderer is None:
            return no("kind has no renderer this round")
        if c.section not in kind.fits_sections:
            return no("kind does not fit this section")
        if c.section in FILLER_HEADINGS.values():
            return no(SHADOW_REASON)
        if registry.computes_own_data(kind):
            # Registry code computes the data and the action title: the kit only nominates the kind.
            c = c.model_copy(update={"rows": None, "title": None, "assumption": None})
        else:
            c = c.model_copy(update={"rows": _mapped(c.rows, self.clean) if c.rows is not None else None,
                                     "title": self.clean(c.title) if c.title is not None else None,
                                     "assumption": self.clean(c.assumption) if c.assumption is not None else None})
            if self.has_contact([c.title, c.assumption, *_cells(c.rows)]):
                return no(UPWORK_CONTACT_REASON)
            if kind.data_schema is not None:
                payload = {"rows": c.rows or [], **({"assumption": c.assumption} if c.assumption is not None else {})}  # as registry.choose validates
                try:
                    validated = kind.data_schema.model_validate(payload)
                except ValidationError as exc:
                    return no(f"{SCHEMA_REASON}: {first_error(exc)}")
                if kind.min_density is not None and not kind.min_density(validated):
                    return no(DENSITY_REASON.format(min_text=kind.min_text))
        for quote in c.source_quotes:
            if not _found(quote, self.corpus):
                return no(f"{QUOTE_REASON}: {quote[:EXCERPT_MAX]}")
        if not registry.computes_own_data(kind):
            texts = [*([c.title] if c.title else []), *([c.assumption] if c.assumption else []), *_cells(c.rows)]
            problem = self.unprovenanced(texts)
            if problem:
                return no(problem)
            problem = self.rule_hits(c.section, texts) or self.commercial(texts, c.section, c.source_quotes)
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
        if not registry.computes_own_data(kind):
            problem = self.claim_polarity(texts, c.section, c.source_quotes, candidate=c)
            if problem:
                return no(problem)
        if any(k.section == c.section and k.kind == c.kind for k in kept):
            return no("duplicate candidate")
        missing = [span for span in c.replaces if not _found(span, self.corpus)]
        if missing:
            declined.append(Declined(item=item, reason="replaced span not in the draft; the chart adds, it does not replace"))
            c = c.model_copy(update={"replaces": [span for span in c.replaces if span not in missing]})
        return c

    def pair_is_stated(self, row: dict, quotes: list[str]) -> bool:
        """A pair is stated together, or in two metric-bearing sentences with the same unit kind (P4)."""
        sentences = [sentence for quote in quotes for sentence in self.deps.sentences(quote)]
        needed = set().union(*(self.values(cell) for cell in _cells(row)))
        if any(needed <= self.values(sentence) for sentence in sentences):
            return True
        metric = set(_content_words(row["metric"]))
        unit = row["unit"].lower()

        def unit_kinds(field: str) -> set[str]:
            kinds = set()
            values = set().union(*(self.values(cell) for cell in _cells(row[field])))
            for sentence in sentences:
                if not metric.intersection(_content_words(sentence)):
                    continue
                figures = {(kind, value) for kind, value, _ in self.deps.figures(sentence)}
                for value in values.intersection(self.values(sentence)):
                    if ("percent", value) in figures:
                        kinds.add("percent")
                    elif re.search(r"(?<!\w)" + re.escape(unit) + r"(?!\w)", sentence, re.IGNORECASE):
                        kinds.add(unit)
            return kinds

        return bool(unit_kinds("current") & unit_kinds("target"))

    # -- tightened sections ------------------------------------------------------------------------------------------

    def proper_names(self, text: str) -> list[str]:
        """The capitalised words that are not the first word of their sentence, without sentence-final punctuation (ruling P31)."""
        names: list[str] = []
        for sentence in self.deps.sentences(text):
            for match in _NAME_RE.finditer(sentence):
                name = _name(match.group(0))
                if (name.split("-", 1)[0] in _DATE_HEADS or name in GENERIC_TERMS
                        or (name.endswith("s") and name[:-1] in GENERIC_TERMS)):
                    continue
                if match.start() > 0 and name and name not in names:
                    names.append(name)
        return names

    def tightened(self, t: TightenedSection, kept: list[TightenedSection]) -> tuple[TightenedSection | None, _Problem | None]:
        key = SECTION_KEYS.get(t.section)
        if key is None:
            return None, _Problem("section cannot be tightened")
        if any(k.section == t.section for k in kept):
            return None, _Problem("duplicate tightened section")
        deps = self.deps
        text = self.clean(t.text)
        must_keep = [self.clean(sentence) for sentence in t.must_keep]
        if self.has_contact([text, *must_keep]):
            return None, _Problem(UPWORK_CONTACT_REASON)
        original = self.draft_raw.get(key)
        prose, template = deps.split_prose_template(original if isinstance(original, str) else "")
        # A summary that greets its recipient on a line of their own (greeting.py) opens the same way when tightened.
        greeted = deps.greeting.leading_name(prose) if key == "executive_summary" else None
        if greeted:
            text = deps.greeting.on_own_line(text, greeted)
        template_lines = {line.strip() for line in template.splitlines() if line.strip()}
        if deps.split_prose_template(text)[1] or any(line.strip() in template_lines for line in text.splitlines()):
            return None, _Problem("tightened text repeats the section's template block")
        if len(deps.plain_text(text)) >= len(deps.plain_text(prose)):
            return None, _Problem("not shorter than the section")
        kept_values = self.values(text)
        kept_names = {_name(match.group(0)) for sentence in deps.sentences(text) for match in _NAME_RE.finditer(sentence)}
        lost = next((matched for _, value, matched in deps.figures(prose) if value not in kept_values), None)
        lost = lost or next((name for name in self.proper_names(prose) if name not in kept_names), None)
        if lost:
            return None, _Problem(f"drops a figure or name: {lost}")
        for sentence in must_keep:
            if not _found(sentence, text):
                return None, _Problem(f"must-keep sentence missing: {sentence[:60]}")
        for source in deps.sentences(prose):
            markers = {marker.lower() for marker in POLARITY_RE.findall(source)}
            if markers and any(_jaccard(source, target) >= 0.5
                               and markers != {marker.lower() for marker in POLARITY_RE.findall(target)}
                               and not _bounded_restatement_family(source, target)
                               for target in deps.sentences(text)):
                return None, _Problem(CONDITION_REASON.format(sentence60=source[:60]))
        original_licences = self.original_licences()
        commercial, numbers = deps.figure_problems(text, original_licences)
        licensed = [sentence for sentence in commercial if self.commercial_licensed(sentence, t.section)]
        commercial = [sentence for sentence in commercial if sentence not in licensed]
        for sentence in licensed:
            numbers.extend(deps.sentence_figures(sentence, original_licences))
        if commercial:
            return None, _Problem(f"commercial phrase: {deps.commitment_phrases(commercial[0])[0]}", excerpt=commercial[0][:EXCERPT_MAX])
        if numbers:
            return None, _Problem(f"new figure: {numbers[0]}")
        problem = self.rule_hits(t.section, [text])
        if problem:
            return None, problem
        return t.model_copy(update={"text": text, "must_keep": must_keep}), None

    # -- pull lines --------------------------------------------------------------------------------------------------

    def pull_line(self, p: PullLine, kept: list[PullLine]) -> tuple[PullLine | None, _Problem | None]:
        if p.section not in SECTIONS:
            return None, _Problem("unknown section")
        if any(k.section == p.section for k in kept):
            return None, _Problem("duplicate pull line")
        text = self.clean(p.text)
        if self.has_contact([text]):
            return None, _Problem(UPWORK_CONTACT_REASON)
        words = len(text.split())
        if words > LIMITS.pull_line_max_words:
            return None, _Problem(f"{words} words; a pull line has at most {LIMITS.pull_line_max_words}")
        if any(pattern.search(text) for pattern in ATTRIBUTION_RES):
            return None, _Problem("attributed quotation")
        if any(_jaccard(text, sentence) >= 0.6 for sentence in self.deps.sentences(self.section_text(p.section))):
            return None, _Problem(RESTATES_REASON)
        problem = self.unprovenanced([text]) or self.rule_hits(p.section, [text]) or self.commercial([text], p.section) or self.claim_polarity([text], p.section)
        if problem:
            return None, problem
        return p.model_copy(update={"text": text}), None

    # -- fillers -----------------------------------------------------------------------------------------------------

    def filler(self, f: FillerSection) -> tuple[FillerSection | None, list[Declined]]:
        deps = self.deps
        item = f"filler {f.key}"
        heading = FILLER_HEADINGS[f.key]
        text = self.clean(f.text)
        rows = _mapped(f.rows, self.clean)
        risks = [RiskRow.model_validate(_mapped(risk.model_dump(), self.clean)) for risk in f.risks]

        def fatal(problem: _Problem):
            return None, [Declined(item=item, reason=problem.reason, excerpt=problem.excerpt)]

        if self.has_contact([text, self.clean(f.heading), *_cells(rows), *_cells([risk.model_dump() for risk in risks])]):
            return fatal(_Problem(UPWORK_CONTACT_REASON))
        words = len(text.split())
        if not FILLER_WORDS[0] <= words <= FILLER_WORDS[1]:
            return fatal(_Problem(f"{words} words; a filler has {FILLER_WORDS[0]} to {FILLER_WORDS[1]}"))
        problem = self.commercial([text])
        if problem:
            return fatal(problem)
        declined = []
        if f.key in FILLER_ROW_KINDS:
            kind_key = FILLER_ROW_KINDS[f.key]
            try:
                deps.registry.REGISTRY[kind_key].data_schema.model_validate({"rows": rows})
            except ValidationError as exc:
                rows = []
                declined.append(Declined(item=item, reason=FILLER_ROWS_REASON.format(kind=kind_key, err=first_error(exc))))
        texts = [text, *_cells(rows), *_cells([risk.model_dump() for risk in risks])]
        problem = self.unprovenanced(texts) or self.rule_hits(heading, texts)
        if problem:
            return fatal(problem)
        if f.key == "risk_management" and len(risks) < deps.min_risks:
            declined.append(Declined(item=item, reason=RISK_FIGURE_REASON.format(n=len(risks))))
        return f.model_copy(update={"heading": heading, "text": text, "rows": rows, "risks": risks}), declined


def accept_kit(kit: LayoutKit, draft_raw: dict, corpus: str, *, upwork_safe: bool) -> tuple[LayoutKit, list[Declined]]:
    """Spec §5.5: every item of the kit is checked on its own; a failing one is dropped with a Declined, and a kit with nothing
    left raises KitRejected. corpus is the bound Markdown the export renders (the provenance of every number)."""
    kit = own_vendor_only(kit, "\n".join([corpus, *_cells(draft_raw)]))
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
            declined.append(Declined(item=f"tightened {section.section}", reason=reason.reason, excerpt=reason.excerpt))
    fillers: list[FillerSection] = []
    for filler in kit.fillers:
        if any(kept.key == filler.key for kept in fillers):
            declined.append(Declined(item=f"filler {filler.key}", reason=DUPLICATE_FILLER_REASON))
            continue
        accepted, problems = judge.filler(filler)
        declined.extend(problems)
        if accepted is not None:
            fillers.append(accepted)
    pull_lines: list[PullLine] = []
    for line in kit.pull_lines:
        accepted, reason = judge.pull_line(line, pull_lines)
        if accepted is not None:
            pull_lines.append(accepted)
        else:
            declined.append(Declined(item=f"pull line {line.section}", reason=reason.reason, excerpt=reason.excerpt))
    if not (candidates or tightened or fillers or pull_lines):
        raise KitRejected(declined)
    return kit.model_copy(update={"candidates": candidates, "tightened": tightened, "fillers": fillers, "pull_lines": pull_lines}), declined
