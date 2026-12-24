"""Check that the quoted supporting text occurs in the supplied source, and for a batch that the value does too.

A batch saves values nobody looked at, so `verify` tests every answer against its own source before the answers are
combined. Values that code read (a structured reply, company details from a website) do not go through it."""
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from app.schemas import setup_fill as schema
from app.services.setup_fill import diff, targets
from app.services.setup_fill.visible import visible

_PUNCTUATION = str.maketrans("‘’“”‐‑–—", "''\"\"----")


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", visible(text)).casefold().translate(_PUNCTUATION).split())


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


WORDING = "Suggested wording. The source does not say it in these words."
CHARGING = "The source does not clearly say how this is charged."
MARKED = "The source marks this as a guess."
UNPROVEN = "The quote was not found in the source."
LONG_WORD = 4  # letters. Shorter words say little about what a text means.
SHARE = 0.8  # of the longer words of a text that must be in the source

_GUESS_MARK = re.compile(r"\bguess\W{0,3}:[^\r\n]*", re.IGNORECASE)  # also "**Guess**: ..."
_NUMBER = re.compile(r"\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?!\d)|\d+(?:[.,]\d+)*")
# Ways of charging have fixed names in our format, so the source is checked for words that mean them. English only:
# in another language the way of charging becomes a question.
WAYS = {
    "t_and_m": r"hourly|per hour|an hour|by the hour|/ ?hr|/ ?hour|hours worked|day rate|daily rate|per day|by the day"
               r"|time (?:and|&) materials?|t ?& ?m",
    "fixed_price": r"(?:fixed|flat|set)[ -](?:price|fee|cost|rate|quote|sum)[sd]?"
                   r"|fixed(?=\W*$|\s*[,;:.)/|])|one price"
                   r"|lump sum|per project|by the project|project price",
    "subscription": r"subscriptions?|retainers?|monthly|per month|a month|each month|every month|/ ?mo|/ ?month|yearly"
                    r"|annual(?:ly)?|per year|a year|quarterly|weekly|per week|recurring|by the (?:week|month|quarter|year)",
    "license": r"licen[cs](?:e|es|ed|ing)",
    "value_pricing": r"value[ -](?:based|pricing|priced)|(?:outcome|performance|results?)[ -]based"
                     r"|based on (?:the )?(?:value|outcomes?|results?)|(?:success|performance) fee",
}
_WAYS = {way: re.compile(rf"(?<!\w)(?:{words})(?!\w)") for way, words in WAYS.items()}


def _words(text):
    return re.findall(r"[^\W_]+", text)


def _amounts(token):
    """Every number a written one can mean: 1,200 and 1.200 are 1200, or 1.2 where the comma or dot is a decimal."""
    token = re.sub(r"\s", "", token)
    forms = {token.replace(",", ""), token.replace(".", "").replace(",", "."), token.replace(",", "."),
             re.sub("[.,]", "", token) if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", token) else token.replace(",", "")}
    result = set()
    for form in forms:
        try:
            result.add(float(form))
        except ValueError:
            pass  # 1.2.3 is a version or a date, compared by its parts
    return result or {float(part) for part in re.findall(r"\d+", token)}


class Text:
    """One text, prepared once for many checks."""

    def __init__(self, raw: str):
        self.plain = normalize(raw)
        words = _words(self.plain)
        self.words = set(words)
        self.run = f" {' '.join(words)} "
        # "10 500" may be one number or two that stand side by side, so its parts count as well.
        self.numbers = set().union(*map(_amounts, _NUMBER.findall(self.plain) + re.findall(r"\d+(?:[.,]\d+)*", self.plain)))
        self.phones = self.plain.replace("(0)", "")


def _text(source):
    return source if isinstance(source, Text) else Text(source)


def _numbers_in(value, source):
    return all(_amounts(token) & source.numbers for token in _NUMBER.findall(normalize(value)))


def numbers_supported(value, source) -> bool:
    """Whether every number anywhere in a value is in the source."""
    if isinstance(value, dict):
        return all(numbers_supported(item, source) for item in value.values())
    if isinstance(value, list):
        return all(numbers_supported(item, source) for item in value)
    if isinstance(value, bool) or value is None:
        return True
    if isinstance(value, (int, float)):
        return float(value) in _text(source).numbers
    return _numbers_in(value, _text(source))


def _exact(value, source):
    words = " ".join(_words(normalize(value)))
    return bool(words) and f" {words} " in source.run


def _wording(value, source):
    if not _numbers_in(value, source):
        return False
    words = _words(normalize(value))
    longer = [word for word in words if len(word) >= LONG_WORD and not word.isdigit()]
    if not longer:
        return bool(words) and _exact(value, source)
    return sum(word in source.words for word in longer) >= SHARE * len(longer)


def _email(value, source):
    return re.search(rf"(?<![\w.+-]){re.escape(normalize(value))}(?![\w-])(?!\.\w)", source.plain) is not None


def web_address(value: str) -> str:
    """An address as it is compared: no case, scheme, www or trailing slash."""
    return re.sub(r"^(?:https?://)?(?:www\.)?", "", normalize(value)).rstrip("/")


def _address(value, source):
    bare = web_address(value)
    # Not the end of an email address or of a longer host, nor the start of one.
    return bool(bare) and re.search(rf"(?<![\w.@-])(?:www\.)?{re.escape(bare)}(?![\w-])(?!\.\w)", source.plain) is not None


def _phone(value, source):
    digits = re.findall(r"\d", normalize(value).replace("(0)", ""))
    return len(digits) >= 5 and any(
        re.search(r"(?<!\d)" + r"[\s().\-/+]*".join(digits) + r"(?!\d)", text) for text in (source.phones, source.plain))


def _way(value, source):
    return value in _WAYS and _WAYS[value].search(source.plain) is not None


_CHECKS = {"exact": _exact, "wording": _wording, "email": _email, "url": _address, "phone": _phone, "way": _way}
# How a detail is checked, by its own name. Any other text is wording, and any number must be in the source.
_KINDS = {
    **dict.fromkeys(("full_name", "prepared_by", "legal_name", "name", "client_name", "address_lines", "label",
                     "primary", "accent", "highlight", "offerings"), "exact"),
    **dict.fromkeys(("default_pricing_method", "pricing_method"), "way"),
    "email": "email", "website": "url", "scheduling_url": "url", "number": "phone",
}
# Choices with fixed names in our format. Their words are not the source's, so only the quote can be checked.
_CHOICES = frozenset(("renewal", "deposit_basis", "deposit_period", "proposal_template", "document_profile",
                      "bidding_methodology"))


def supported(value, source, detail: str = "") -> bool:
    """Whether a source supports a whole value. `detail` is the value's own name in the setup format, such as email."""
    source = _text(source)
    if isinstance(value, dict):
        return all(supported(item, source, key) for key, item in value.items())
    if isinstance(value, list):
        return all(supported(item, source, detail) for item in value)
    if value is None or isinstance(value, bool) or detail in _CHOICES:
        return True
    if isinstance(value, (int, float)):
        return float(value) in source.numbers
    return _CHECKS[_KINDS.get(detail, "wording")](value, source)


@dataclass
class _Source:
    raw: str
    full: Text = field(init=False)
    sure: Text = field(init=False)  # without what the source itself marks as a guess

    def __post_init__(self):
        self.full = Text(self.raw)
        rest = _GUESS_MARK.sub("\n", self.raw)
        self.sure = self.full if rest == self.raw else Text(rest)


def _keep(value, source, detail):
    """The part of a detail the source supports, or None. An address counts only as a whole: half of one is wrong."""
    if detail == "phones":
        lines = []
        for line in value:
            if line.get("number") and supported(line["number"], source, "number"):
                label = line.get("label")
                lines.append({key: item for key, item in line.items()
                              if key != "label" or label and supported(label, source, "label")})
        return lines or None
    if isinstance(value, list) and detail != "address_lines":
        # An empty text in a row, such as a column the source does not have, says nothing and must not lose the row.
        rows = [{key: part for key, part in item.items() if not (isinstance(part, str) and not part.strip())}
                if isinstance(item, dict) else item for item in value]
        return [item for item in rows if item != {} and supported(item, source, detail)] or None
    if isinstance(value, dict):
        kept = {key: part for key, item in value.items() if (part := _keep(item, source, key)) is not None}
        return kept or None
    return value if supported(value, source, detail) else None


# What may be offered as a guess when the source does not support it as it stands. Contact details, legal names,
# prices, terms and clients may not: a wrong one is left out. Nor may labels such as tags, which nobody misses.
_WORDED = {
    "services.offerings": ("description", "target_client_profile", "deliverables", "exclusions", "win_themes",
                           "default_pricing_method"),
    "experience.past_performance": ("client_type", "summary", "outcomes"),
}
_WORDED_ALONE = frozenset(("business.identity.prepared_by", "business.identity.footer", "proposal.visual_style",
                           "proposal.defaults.pricing_method", "facts.facts", "facts.rules"))
_NAMED = {"services.offerings": "name", "experience.past_performance": "title"}


def _guess(finding, value, note):
    return finding.model_copy(update={
        "value": value, "origin": "guess", "confidence": "low", "note": note, "hold": "guess",
        "basis": [finding.evidence] if finding.evidence else []})


_CHARGED = ("default_pricing_method", "pricing_method")


def _said(value, source, quote):
    """Whether a quote that is in the source says this way of charging. The words of another service nearby do not."""
    return bool(quote) and normalize(quote) in source.plain and _way(value, Text(quote))


def _stated(key, value, source, quote):
    """The part of a detail that a source states."""
    if key in _CHARGED:
        return value if _said(value, source, quote) else None
    return _keep(value, source, key)


def _charged(finding, ways, source):
    """What of `sold_as` is said by a quote of its own, or else by the quote of the item."""
    kept = []
    for way in ways or ():
        way = way if isinstance(way, dict) else {"value": way, "evidence": None}
        if _said(way.get("value"), source, way.get("evidence") or finding.evidence):
            kept.append(way)
    return kept


def _offer(value, source, key, worded):
    """What may be offered as a guess of a detail the source does not state as it stands, or None."""
    if value == "auto":
        return None  # our own word for "not chosen"
    if (part := _keep(value, source.full, key)) is not None:
        return part
    return value if worded and numbers_supported(value, source.full) else None


def restrict(item, name):
    """A project whose text still holds the name of a client that was taken out of it. The name goes back in and
    proposals may not use it: without it the text would pass as naming nobody."""
    return {**item, "client_name": name, "may_name_client": False} if diff.printed_with(name, item) else item


def _item(finding, source, quoted, dropped):
    """One service or project: what is stated, then what is only a guess. A client's name the source does not support
    is taken out like any other detail, and added to `dropped`: it still says what no text may hold."""
    result = _parts(finding, source, quoted)
    client = finding.value.get("client_name")
    if client and not any(one.value.get("client_name") for one in result):
        dropped.add(client)
        result = [one.model_copy(update={"value": restrict(one.value, client)}) for one in result]
    return result


def _parts(finding, source, quoted):
    naming, worded = _NAMED[finding.path], _WORDED[finding.path]
    value = {key: item for key, item in finding.value.items() if key != "sold_as"}
    ways = _charged(finding, finding.value.get("sold_as"), source.sure)
    if targets.blank(value.get(naming)):
        value.pop(naming, None)
    name = value.get(naming)
    if not quoted or name and not supported(name, source.sure, naming):
        # Not stated at all. What the source holds nowhere, such as a number, does not reach the guess either.
        if not name or not numbers_supported(name, source.full):
            return []
        kept = {key: part for key, item in value.items()
                if key != naming and (part := _offer(item, source, key, key in worded)) is not None}
        if ways := _charged(finding, finding.value.get("sold_as"), source.full):
            kept["sold_as"] = ways
        marked = not quoted or supported(name, source.full, naming)
        return [_guess(finding, {naming: name, **kept}, MARKED if marked else WORDING)]
    stated, guessed = {}, {}
    for key, item in value.items():
        part = item if key == naming else _stated(key, item, source.sure, finding.evidence)
        if part is not None:
            stated[key] = part
        elif key == "default_pricing_method" and ways:
            pass  # sold_as says it, with a quote of its own
        elif (part := _offer(item, source, key, key in worded)) is not None:
            guessed[key] = part
    if ways:
        stated["sold_as"] = ways
    result = [finding.model_copy(update={"value": stated})] if stated else []
    if guessed and name:
        note = (MARKED if any(_stated(key, item, source.full, finding.evidence) is not None for key, item in guessed.items())
                else CHARGING if set(guessed) == {"default_pricing_method"} else WORDING)
        result.append(_guess(finding, {naming: name, **guessed}, note))
    return result


def _single(finding, source, quoted):
    detail = finding.path.rsplit(".", 1)[-1]
    if detail == "sold_as":  # how the whole business charges: each way has a quote of its own
        ways = _charged(finding, finding.value, source.sure)
        return [finding.model_copy(update={"value": ways})] if ways else []
    if quoted and (part := _stated(detail, finding.value, source.sure, finding.evidence)) is not None:
        return [finding.model_copy(update={"value": part})]
    part = _offer(finding.value, source, detail, finding.path in _WORDED_ALONE)
    if part is None:
        return []
    marked = _stated(detail, part, source.full, finding.evidence) is not None
    return [_guess(finding, part, MARKED if marked else CHARGING if detail == "pricing_method" else WORDING)]


def locate(evidence: str | None, texts: dict[int, Any]) -> list[int]:
    """The sources that hold a whole quote, each looked at alone."""
    quote = normalize(evidence or "")
    return [key for key, text in texts.items()
            if quote and quote in (text.plain if isinstance(text, Text) else normalize(text))]


def verify(findings: list[schema.Finding], texts: dict[int, str], dropped: set[str] | None = None) -> list[schema.Finding]:
    """What each source supports of the answers a model gave. Call it before combining, with the raw texts.

    A finding is judged once for each of its sources. A detail its source does not support is taken out, and offered
    as a guess where a guess is allowed. A number that is not in the source is never kept. What follows "guess:" on a
    line of the source is a guess. Findings of confidence "provided" had no quote to check and pass unchanged.

    `dropped` is given the client names that were taken out. They still have to be looked for in every other text.

    A service may carry `sold_as`: [{"value": way of charging, "evidence": its quote}]. combine turns it into the
    service's way of charging, or into one service for each way."""
    sources = {}
    result = []
    dropped = set() if dropped is None else dropped
    for finding in findings:
        if finding.confidence == "provided":
            result.append(finding)
            continue
        for key in finding.source_ids:
            source = sources.get(key) or sources.setdefault(key, _Source(texts[key]))
            one = finding.model_copy(update={"source_ids": [key]})
            quote = normalize(finding.evidence or "")
            if not quote or quote not in source.full.plain:
                # Nothing shows where it came from. Kept if the value is there, for the owner to look at.
                one = one.model_copy(update={"confidence": "low", "note": UNPROVEN})
                quoted = True
            else:
                quoted = quote in source.sure.plain
            result.extend(_item(one, source, quoted, dropped) if finding.path in _NAMED and isinstance(finding.value, dict)
                          else _single(one, source, quoted))
    return result
