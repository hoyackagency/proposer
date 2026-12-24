"""Whether a file is the paper of a business: headed with its name, and written to nobody. By code only.

A stranger's letter, request or quote can have our name in its first lines too, as the one it is for. So any sign that
somebody else wrote it counts against it: a greeting, a sender, a request. Our name on top is never enough by itself:
the reader has to name us, or something else in it is ours, and nobody else may be named (strangers.py, screen.Whose).
Worked out while the text is there, for every name of the read (batch._about)."""
import re

from app.services.setup_fill import diff

TOP = 4  # lines
_WIDE = 250  # characters looked at in one line
_SHORT = 12  # words. A longer line is a sentence and no heading.
# What may stand before the name in a heading, or on a line above it.
BEFORE = frozenset(("welcome", "to", "about", "us", "we", "are", "is", "this", "the", "price", "prices", "pricing", "list", "of", "brochure",
                     "services", "service", "by", "at", "our", "company", "profile", "overview", "capabilities", "capability", "statement",
                     "hello", "from", "who", "what", "do", "page", "catalog", "catalogue", "rates", "rate", "card", "sheet", "facts", "flyer",
                     "guide", "handbook", "menu", "and", "all", "new", "spring", "summer", "autumn", "winter", "january", "confidential"))
_PAPER = re.compile(r"\b(?:quotes?|quotation|requests?|rf[pqi]|tender|invoice|estimate|(?:purchase |work )?order|bid|letter|proposal|enquiry|inquiry"
                    r"|application|complaint|reminder|offer (?:no|number|for|to|\d))\b")
# These look at the start of one line at a time. Over line ends, the time grows with the square of the empty lines.
_START = r"\W{0,20}"
_GREETING = re.compile(_START + r"(?:dear|hi|hello|good (?:morning|day|afternoon|evening)|to whom)\b(?!@| from\b)")
_SIGN_OFF = re.compile(_START + r"(?:(?:kind|best|warm|many)\s+)?(?:regards|wishes|sincerely|yours|thanks|thank you|cheers)\b[^\n]{0,20}$")
_LABEL = re.compile(_START + r"(?:to|attn|attention|from|sender|subject|re|cc|prepared (?:for|by)|submitted (?:to|by)|client|customer|buyer|vendor"
                    r"|supplier|contractor|bill to|ship to)[ \t]*:")
_REQUEST = re.compile("|".join((
    r"\b(?:we|i) (?:also |now |would |urgently )*(?:need|require|want|would like) (?:an?|you|your|someone|some|help|new|two|three|four|five|\d+|to (?:buy|replace|order))\b",
    r"\b(?:we|i)(?: are| am|'re|'m) (?:looking for|seeking|searching for)\b",
    r"\bplease (?:quote|(?:send|give|provide|submit) (?:us|me|your)|reply|respond)\b",
    r"\b(?:could|can|would|will) you (?:please )?(?:send|quote|give|provide|offer|come|repair|replace|deliver|help us)\b")))
_YOURS = re.compile(r"\b(?:your (?:quote|quotation|bid|offer|proposal|best price|reply|letter|visit|e-?mail|message|request|order)|thank you for)\b")


def _top(text):
    return [line[:_WIDE] for one in text.splitlines() if (line := one.strip(" \t#*_=-|>\u2022"))]


def _any(signs, lines):
    return any(sign.match(line.casefold().replace("\u2019", "'")) for line in lines for sign in signs)


def requests(text) -> bool:
    """Whether whoever wrote it asks for something to be done or sent."""
    return _REQUEST.search(text.casefold().replace("\u2019", "'")) is not None


def _at(core, line):
    words = diff._words(line, False)
    return next((at for at in range(len(words)) if words[at:at + len(core)] == core), None), words


def _heads(core, lines):
    """Whether one of the first lines is a heading with this name, with nothing but words like "price list of" before it."""
    for line in lines[:TOP]:
        at, words = _at(core, line)
        if at is not None:
            return (all(word in BEFORE or word.isdigit() for word in words[:at])
                    and (at + len(core) == len(words) or words[at + len(core)] not in ("and", "asks", "ask", "needs", "please")))
        if len(words) > _SHORT or not all(word in BEFORE or word.isdigit() for word in words):
            return False
    return False


def headed(names, text) -> dict[str, bool]:
    """{name: whether the text is a paper headed with it and written to nobody}"""
    lines = _top(text)
    if (requests(text) or _any((_GREETING, _SIGN_OFF, _LABEL), lines) or _YOURS.search(text.casefold())
            or any(_PAPER.search(line.casefold()) for line in lines[:TOP] if len(line.split()) <= _SHORT)):
        return dict.fromkeys(names, False)
    return {name: bool(core := diff._known_by(name, False)) and _heads(core, lines) for name in names}


def unclear(names, text) -> dict[str, bool]:
    """{name: whether it stands in the first lines of a letter, a quote or the like that it does not sign}. The assistant
    may take it for the sender's then, and it can be the one the paper is for."""
    lines = _top(text)
    first = [line for line in lines[:TOP] if len(line.split()) <= _SHORT]
    if not (_any((_GREETING, _SIGN_OFF), lines) or any(_PAPER.search(line.casefold()) for line in first)):
        return dict.fromkeys(names, False)
    result = {}
    for name in names:
        core, words = diff._known_by(name, False), diff._words(text, False)
        by = any(words[at - 1] in ("by", "from") and words[at:at + len(core)] == core for at in range(1, len(words)))
        result[name] = bool(core) and not by and any(_at(core, line)[0] is not None for line in first) and all(
            _at(core, line)[0] is None for line in lines[TOP:][-3:])
    return result


def products(names, known, services, text) -> list[str]:
    """The names a reader gave as the business's that are something it sells: a service of the same text, or what stands
    right after the name of the business in its heading, "Acme Night Watch"."""
    offered, lines = {tuple(diff._words(name, False)) for name in services}, _top(text)[:TOP]
    cores = [core for name in known if (core := diff._known_by(name, False))]
    result = []
    for name in names:
        words = diff._words(name, False)
        if words and words == diff._known_by(name, False) and (tuple(words) in offered or any(
                _at([*core, *words], line)[0] is not None for core in cores for line in lines)):
            result.append(name)
    return result
