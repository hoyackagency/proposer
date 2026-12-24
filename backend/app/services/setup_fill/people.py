"""A person who signs is not the business. By code only.

The assistant sometimes gives the name of a person, "Dana Whitlock, Owner", as the name of the business. Such a name is
left out before anything is combined, so it is never offered, never saved, and no yes to its source makes it a known
name. It still says whose the source can be (batch._about). A firm that is named after its owner keeps its name:
"Dana Whitlock Consulting" is no person, and a sole trader says that the business is Dana Whitlock. A doubt keeps the
name, and a person is asked."""
import re
import unicodedata

from app.services.setup_fill import diff, grounding, screen
from app.services.setup_fill.grounding import normalize
from app.services.setup_fill.visible import visible

_TITLES = frozenset(("owner", "founder", "cofounder", "co", "director", "president", "ceo", "cfo", "coo", "cto", "cio", "vp", "vice",
                     "manager", "principal", "partner", "chief", "executive", "officer", "operating", "operations", "managing",
                     "general", "head", "of", "and", "the", "sales", "proprietor", "sole", "trader", "mr", "mrs", "ms", "dr",
                     "signed", "by", "signer", "business", "company"))
_BASE = r"(?:co-?)?(?:owner|founder|president|ceo|cfo|coo|cto|cio|principal|proprietor|director|manager)"
_TITLE = rf"(?:{_BASE}|(?!your )(?:[a-z]+ ){{1,2}}(?:director|manager)|managing partner|chief [a-z]+ officer|vice president|vp|head of [a-z]+)\b"
# What no person is called. A name with one of these words is a firm's, whatever stands beside it.
_FIRM = screen._GENERAL | (diff._LEGAL - {"co"}) | frozenset((
    "studio", "studios", "agency", "technology", "technologies", "tech", "systems", "software", "digital", "design", "designs", "media",
    "labs", "works", "sons", "advisors", "advisory", "it", "network", "networks", "security", "bakery", "pharmacy", "plumbing",
    "heating", "electric", "legal", "law", "shop", "shops", "store", "stores", "cafe", "restaurant", "hotel", "clinic", "school",
    "foundation", "bank", "books", "optics", "tills", "logistics", "construction", "engineering", "marketing", "training", "care"))


def _name(text):
    """The words of a name without a title before or after it."""
    words = diff._words(text, False) if isinstance(text, str) else []
    while words and words[-1] in _TITLES:
        words.pop()
    while words and words[0] in _TITLES:
        del words[0]
    return tuple(words)


def _one_person(one, other):
    """Dana Whitlock and Dana R. Whitlock."""
    return one == other or len(one) > 1 and len(other) > 1 and (one[0], one[-1]) == (other[0], other[-1])


def bare_lines(text):
    """The lines of a text with their capitals, without accents and with one blank between words."""
    text = unicodedata.normalize("NFKD", visible(text)).translate(grounding._PUNCTUATION)
    return [" ".join(line.split()) for line in "".join(c for c in text if not unicodedata.combining(c)).splitlines()]


def _signs(name, lines):
    """Whether a line gives this name as the name of a person. "Copper Finch founder Dana Whitlock" says it of Dana, and
    in a block of lines the firm stands under the title."""
    sign = re.compile(
        rf"(?i:\b(?:signed (?:off )?by|signature|signer|signatory)\b(?: is|:|,){{0,2}} {name})(?!\w)"
        rf"|(?i:(?:^|[.;!?] |\b(?:our|the|my|its|their) ){_BASE}(?: is|:)? {name})(?!\w)"
        rf"|(?i:(?<!\w){name}(?:, ?| - | \(| is | as )(?:(?:the|our|an?) )?{_TITLE})(?!:? [A-Z])"
        rf"|(?i:(?<!\w){name} (?:(?:will|can) sign|signs (?:(?:our|every|all|each|the) [a-z]|proposals|contracts|offers|quotes)))")
    return any(sign.search(line) for line in lines)


def _is_the_business(name, text):
    """Whether a text says that the business has this name."""
    firm = r"(?:business|company|firm|trading|trade|legal|registered)"
    return re.search(rf"\b{firm} name(?: is|:|,)*:? {name}(?!\w)|\b(?:trad(?:e|es|ing)|operat(?:e|es|ing)|business|dba|d/b/a)(?: as)? {name}(?!\w)"
                     rf"|\b(?:business|company|firm) is (?:just |simply )?(?:called |named )?{name}(?!\w)"
                     rf"|\bsole (?:trader|proprietor)(?: called| named|:|,)* {name}(?!\w)"
                     rf"|(?<!\w){name}(?:,| \(| is)? (?:(?:an?|the) )?sole (?:trader|proprietor)\b(?! (?:of|at)\b)", text) is not None


def without(found, read, texts, business, people):
    """The findings without a person as the name of the business, and those names per source: {source id: [names]}.
    `read` is what the assistant gave before it was checked, `business` and `people` are the names that are known."""
    named = [_name(one.value) for one in read if one.path == screen.PERSON + "full_name"] + [_name(one) for one in people if "@" not in one]
    texts = {key: texts[key] for key in {key for one in found if one.path in screen.NAMES_OF_BUSINESS for key in one.source_ids} & texts.keys()}
    plain, lines = {key: normalize(text) for key, text in texts.items()}, {key: bare_lines(text) for key, text in texts.items()}

    def person(one):
        if one.path not in screen.NAMES_OF_BUSINESS or not isinstance(one.value, str) or one.confidence == "provided":
            return False
        words, given = _name(one.value), [key for key in one.source_ids if key in plain]
        every = diff._words(one.value, False)
        if (not given or any(screen._is(own, one.value) for own in business) or set(every) & _FIRM and words
                or len(every) > 1 and every[-1] == "co"):
            return False
        pattern = r"\W{1,3}".join(map(re.escape, words))
        return not words or not any(_is_the_business(pattern, plain[key]) for key in given) and (
            any(name and _one_person(words, name) for name in named) or len(words) > 1 and any(_signs(pattern, lines[key]) for key in given))

    gone = [one for one in found if person(one)]
    left_out = {}
    for one in gone:
        for source in one.source_ids:
            left_out.setdefault(source, []).append(one.value)
    return [one for one in found if not any(one is other for other in gone)], left_out
