"""Facts that say nothing but what a read found as a detail of the company, the signer or a service.

Such a detail has a place of its own, and often a question. A copy of it among the facts would be saved without that
question, and would stay when the detail is undone. By code only: every word and number of the fact has to be in the
details it repeats. A word more ("not", "since 2014", "11 engineers") and it stays a fact."""
import re

from app.services.setup_fill import diff, grounding

COMPANY, PERSON, SERVICE, RATE = ("business.identity.", "account.person.", "services.offerings",
                                  "services.commercial.default_billing_rate")
_SMALL = frozenset(("the", "and", "for", "our", "your", "you", "we", "us", "with", "of", "to", "in", "on", "at", "a", "an", "is",
                    "are", "or", "by", "as", "it", "its", "that", "this", "they", "can", "be", "from", "s"))
# What a detail is called when it is written as a sentence.
_LABELS = frozenset((
    "legal", "registered", "company", "business", "firm", "name", "named", "called", "address", "office", "located", "based",
    "headquartered", "headquarter", "main", "email", "mail", "e", "website", "web", "site", "phone", "telephone", "tel",
    "contact", "reach", "signer", "signatory", "sign", "signed", "proposal", "offer", "offered", "provide", "provided", "sell",
    "sold", "service", "price", "priced", "cost", "charge", "charged", "rate", "fee", "usd", "dollar", "per", "each"))
_SAME = {"limited": "ltd", "incorporated": "inc", "corporation": "corp"}


def _one(word):
    """Repair and repairs are one word here, and so are Limited and Ltd."""
    word = _SAME.get(word, word)
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _words(text):
    return [_one(word) for word in diff._words(text, False)]


def _pairs(words):
    return set(zip(words, words[1:], strict=False))


def _parts(value):
    """Every text and every number in a value."""
    if isinstance(value, dict):
        value = [part for key, part in value.items() if key not in ("id", "default_pricing_method", "sold_as")]
    if isinstance(value, list):
        return [part for item in value for part in _parts(item)]
    return [value] if isinstance(value, (str, int, float)) and not isinstance(value, bool) else []


class _Detail:
    """The words, the prices and the ways of charging of one service, or of the company and the signer together."""

    def __init__(self, name="", parts=(), ways=()):
        texts = [_words(part) for part in parts if isinstance(part, str)]
        self.name = frozenset(_words(name))
        self.words = {word for text in texts for word in text}
        self.pairs = {pair for text in texts for pair in _pairs(text)}
        self.prices = {float(part) for part in parts if not isinstance(part, str)}
        self.ways = {way for way in ways if way in grounding.WAYS}


class Details:
    """`found` is (path, value) of the details. Paths of anything else are left aside."""

    def __init__(self, found):
        known, self.exact, self.services, self.rate = [], [], [], None
        for path, value in found:
            leaf = path.rpartition(".")[2]
            if path.startswith(SERVICE) and isinstance(value, dict) and isinstance(value.get("name"), str):
                ways = [value.get("default_pricing_method"), *(way.get("value") for way in value.get("sold_as") or () if isinstance(way, dict))]
                ways += ["t_and_m"] if value.get("default_billing_rate") else []
                self.services.append(_Detail(value["name"], _parts(value), ways))
            elif path == RATE and value:
                self.rate = _Detail(parts=_parts(value), ways=("t_and_m",))
            elif path.startswith((COMPANY, PERSON)) and leaf in ("email", "website", "scheduling_url", "phones"):
                self.exact += _patterns(leaf, value)
            elif path.startswith((COMPANY, PERSON)) and leaf not in ("colors", "logo_light"):
                # The lines of an address are read as one text, so that its numbers have their neighbors.
                known.append(" ".join(map(str, value)) if isinstance(value, list) else value)
        self.known = _Detail(parts=[part for part in known if isinstance(part, str)])

    def repeated(self, fact) -> bool:
        """Whether a fact only repeats these details."""
        if not isinstance(fact, str):
            return False
        text, covered = grounding.normalize(fact), False
        for pattern in self.exact:
            text, count = pattern.subn(" ", text)
            covered = covered or count > 0
        said = set(_words(text))
        if named := [service for service in self.services if service.name and service.name <= said]:
            return self._only(text, named, covered)
        return any(self._only(text, [one], covered) for one in (*self.services, *([self.rate] if self.rate else []), _Detail()))

    def _only(self, text, details, covered):
        prices = {price for one in details for price in one.prices}

        def priced(match):
            nonlocal covered
            if not grounding._amounts(match[0]) & prices:
                return match[0]
            covered = True
            return " "

        text = grounding._NUMBER.sub(priced, text) if prices else text
        for way in {way for one in details for way in one.ways}:
            text = grounding._WAYS[way].sub(" ", text)
        details = [self.known, *details]
        told, pairs = {word for one in details for word in one.words}, {pair for one in details for pair in one.pairs}
        words = _words(text)
        for before, word, after in zip([None, *words], words, [*words[1:], None], strict=False):
            if word.isdigit():  # the 2 of "Suite 2" is not the 2 of "2 offices"
                if (before, word) not in pairs and (word, after) not in pairs:
                    return False
            elif word in told:
                covered = covered or word not in _SMALL and word not in _LABELS
            elif word not in _SMALL and word not in _LABELS:
                return False
        return covered


def _patterns(leaf, value):
    """How an address on the web, an email address or a phone number is found in a text, in any way of writing it."""
    if leaf == "phones":
        digits = [re.findall(r"\d", str(line.get("number") or "")) for line in value or () if isinstance(line, dict)]
        return [re.compile(r"\+?(?<!\d)\(?" + r"[\s().\-/+]*".join(one) + r"(?!\d)") for one in digits if len(one) >= 5]
    if not isinstance(value, str) or not value.strip():
        return []
    if leaf == "email":
        return [re.compile(rf"(?<![\w.+-]){re.escape(grounding.normalize(value))}(?![\w-])(?!\.\w)")]
    return [re.compile(rf"(?:https?://)?(?<![\w.@-])(?:www\.)?{re.escape(grounding.web_address(value))}/?(?![\w-])(?!\.\w)")]
