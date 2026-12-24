"""Facts that say nothing but what a read found as a detail of the company, the signer or a service.

Such a detail has a place of its own, and often a question. A copy of it among the facts would be saved without that
question, and would stay when the detail is undone. By code only, and with a doubt the fact stays: one service with its
own words and prices has to say all of it, or the company and the signer together. A word more ("not", "since 2014",
"11 engineers", "in Galveston") and it is a fact. So it is when it puts words of several details together."""
import re

from app.services.setup_fill import diff, grounding

COMPANY, PERSON, SERVICE, RATE = ("business.identity.", "account.person.", "services.offerings",
                                  "services.commercial.default_billing_rate")
_SMALL = frozenset(("the", "and", "for", "our", "your", "you", "we", "us", "with", "of", "to", "in", "on", "at", "a", "an", "is",
                    "are", "or", "by", "as", "it", "its", "that", "this", "they", "can", "be", "from", "s"))
_LISTING = frozenset(("the", "and", "our", "we", "a", "an", "or"))  # between the names of several services
# What a detail is called when it is written as a sentence. The words for a service count only beside its name.
_IDENTITY = frozenset((
    "legal", "registered", "company", "business", "firm", "name", "named", "called", "address", "office", "located", "based",
    "headquartered", "headquarter", "find", "email", "mail", "e", "website", "phone", "telephone", "tel",
    "contact", "reach", "signer", "signatory", "sign", "signed", "proposal"))
_OFFERED = frozenset(("offer", "offered", "provide", "provided", "sell", "sold", "service"))
_PRICED = frozenset(("bill", "billed", "price", "priced", "cost", "charge", "charged", "rate", "fee", "usd", "dollar"))
_SAME = {"limited": "ltd", "incorporated": "inc", "corporation": "corp", "street": "st", "avenue": "ave", "road": "rd", "suite": "ste"}


def _one(word):
    """Repair and repairs are one word here, and so are Limited and Ltd."""
    word = _SAME.get(word, word)
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _words(text):
    return [_one(word) for word in diff._words(text, False)]


def _telling(words):
    return [word for word in words if word not in _SMALL]


def _pairs(words):
    return set(zip(words, words[1:], strict=False))


def _at(part, words):
    """Where a row of words stands in another one, or None."""
    return next((at for at in range(len(words) - len(part) + 1) if words[at:at + len(part)] == part), None) if part else None


def _without(part, words):
    """The words without a row of words, wherever it stands. None when it stands nowhere."""
    found = None
    while (at := _at(part, words)) is not None:
        words = found = [*words[:at], *words[at + len(part):]]
    return found


def _texts(value):
    """Every text in a value, in its order."""
    if isinstance(value, dict):
        value = [part for key, part in value.items() if key not in ("id", "default_pricing_method", "sold_as")]
    if isinstance(value, list):
        return [text for part in value for text in _texts(part)]
    return [value] if isinstance(value, str) else []


class _Service:
    """What one service says of itself, or one row of its price table: its names, its other words, its prices, and the
    ways it is charged."""

    def __init__(self, names, value, prices, ways):
        self.names = [_words(name) for name in names if isinstance(name, str) and _words(name)]
        self.words = _telling([word for text in _texts(value) for word in _words(text)])
        self.prices = {float(price) for price in prices if isinstance(price, (int, float)) and not isinstance(price, bool)}
        self.ways = {way for way in ways if way in grounding.WAYS}

    def says(self, text):
        """Whether it says all of a text, which may leave out what it does not need."""
        priced = False

        def price(match):
            nonlocal priced
            if not grounding._amounts(match[0]) & self.prices:
                return match[0]
            priced = True
            return " "

        text = grounding._NUMBER.sub(price, text) if self.prices else text
        named = any(_at(name, _words(text)) is not None for name in self.names)
        for way in (self.ways if priced or named else set()) | ({"t_and_m"} if priced else set()):
            text = grounding._WAYS[way].sub(" ", text)
        words = _words(text)
        named = next((left for name in self.names if (left := _without(name, words)) is not None), None)
        left = _telling(words if named is None else named)
        if priced or named is not None:
            left = [word for word in left if word not in _PRICED]
        if named is not None:
            left = [word for word in left if word not in _OFFERED]
        if not left:
            return named is not None or priced and not self.names
        # One word alone, such as "laptops", is not what the service says of itself.
        return (named is not None or len(left) > 1) and _at(left, self.words) is not None


_HEAD = re.compile(r"^(?:our )?(?:services?|offerings?|past (?:work|projects?|performance)|projects?|experience) ?: ?")
_WORKS = "experience.past_performance"


class Details:
    """`found` is (path, value) of the details. Paths of anything else are left aside."""

    def __init__(self, found):
        self.exact, self.services, self.names, known, title = [], [], [], [], []
        self.companies, self.person, self.works = [], set(), []
        for path, value in found:
            leaf = path.rpartition(".")[2]
            if path.startswith(SERVICE) and isinstance(value, dict) and isinstance(value.get("name"), str):
                self._add_service(value)
            elif path.startswith(_WORKS) and isinstance(value, dict):
                self.works.append({word for part in _texts({key: value.get(key) for key in ("title", "client_type", "client_name", "summary",
                                                                                            "outcomes")}) for word in _words(part)})
            elif path == RATE and value:
                self.services.append(_Service((), None, [value], ()))
            elif path.startswith((COMPANY, PERSON)) and leaf in ("email", "website", "scheduling_url", "phones"):
                self.exact += _patterns(leaf, value)
            elif path.startswith((COMPANY, PERSON)) and leaf not in ("colors", "logo_light"):
                # The lines of an address are read as one text, so that its numbers have their neighbors.
                text = " ".join(map(str, value)) if isinstance(value, list) else value
                if not isinstance(text, str):
                    continue
                (title if leaf == "title" else known).append(_words(text))
                if leaf in ("prepared_by", "legal_name"):
                    self.companies.append(_words(text))
                elif leaf == "full_name":
                    self.person.update(_words(text))
        self.companies.sort(key=len, reverse=True)
        self.known, self.title = {word for words in known for word in words}, {word for words in title for word in words}
        self.pairs = {pair for words in known for pair in _pairs(words)}

    def _add_service(self, value):
        name, rows = value["name"], [row for row in value.get("pricing_table") or () if isinstance(row, dict)]
        ways = {value.get("default_pricing_method"), *(way.get("value") for way in value.get("sold_as") or () if isinstance(way, dict))}
        self.names.append(_words(name))
        rest = {key: part for key, part in value.items() if key not in ("name", "pricing_table")}
        # The price of one row is the price of the whole service only when there is no other row.
        single = [row.get("estimate") for row in rows] if len(rows) == 1 else []
        self.services.append(_Service([name], [rest, rows], [value.get("default_billing_rate"), *single], ways))
        self.services += [_Service([row.get("milestone")], [row, name], [row.get("estimate")], ways) for row in rows]

    def repeated(self, fact) -> bool:
        """Whether a fact only repeats these details."""
        if not isinstance(fact, str):
            return False
        text, exact = _HEAD.sub("", grounding.normalize(fact)), False
        for pattern in self.exact:
            text, count = pattern.subn(" ", text)
            exact = exact or count > 0
        told = {word for word in _words(text) if word not in _SMALL}
        return (self._who(_words(text), exact) or not exact and self._offered(text)
                or not exact and len(told) > 2 and any(told <= work for work in self.works))

    def _who(self, words, exact):
        """Whether it says who the company and the signer are, and nothing more."""
        known = self.known | (self.title if self.person & set(words) else set())  # an owner without a name can be any
        covered = exact
        for before, word, after in zip([None, *words], words, [*words[1:], None], strict=False):
            if word.isdigit():  # the 2 of "Suite 2" is not the 2 of "2 offices"
                if (before, word) not in self.pairs and (word, after) not in self.pairs:
                    return False
            elif word not in known and word not in _SMALL and word not in _IDENTITY:
                return False
            covered = covered or word in known and word not in _SMALL and word not in _IDENTITY
        return covered

    def _offered(self, text):
        """Whether it says what one service says of itself, or only names several of them."""
        for name in self.companies:  # "Harbor Lane offers" is "we offer"
            text = re.sub(rf"(?<!\w){r'\W+'.join(map(re.escape, name))}s?(?!\w)", " ", text)
        if any(service.says(text) for service in self.services):
            return True
        words, named = _words(text), 0
        for name in sorted(self.names, key=len, reverse=True):
            if name and (left := _without(name, words)) is not None:
                words, named = left, named + 1
        return named > 1 and all(word in _LISTING or word in _OFFERED for word in words)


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
