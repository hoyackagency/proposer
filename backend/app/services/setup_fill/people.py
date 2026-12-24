"""A person who signs is not the business. By code only.

The assistant sometimes gives the name of a person, "Dana Whitlock, Owner", as the name of the business. Such a name is
left out before anything is combined, so it is never offered, never saved, and no yes to its source makes it a known
name. A firm that is named after its owner keeps its name: "Dana Whitlock Consulting" is no person, and a sole trader
says that the business is Dana Whitlock."""
import re

from app.services.setup_fill import diff, screen
from app.services.setup_fill.grounding import normalize

_TITLES = frozenset(("owner", "founder", "cofounder", "co", "director", "president", "ceo", "cfo", "coo", "cto", "cio", "vp", "vice",
                     "manager", "principal", "partner", "chief", "executive", "officer", "operating", "operations", "managing",
                     "general", "head", "of", "and", "the", "sales", "proprietor", "sole", "trader", "mr", "mrs", "ms", "dr",
                     "signed", "by", "signer", "business", "company"))
_TITLE = (r"(?:co-?)?(?:owners?|founders?|directors?|president|ceo|cfo|coo|cto|principal|proprietor|partner|(?:[a-z]+ ){0,2}manager"
          r"|managing [a-z]+|chief [a-z]+ officer|vice president|vp|head of)\b")
_FIRM = screen._GENERAL | frozenset(("studio", "studios", "agency", "company", "technology", "technologies", "tech", "systems", "software",
                                     "digital", "design", "designs", "media", "labs", "works", "sons", "advisors", "advisory", "it"))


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


def _signs(name, text):
    """Whether a text gives this name as the name of a person."""
    return re.search(rf"\b(?:signed|signature|signer|signatory|sign off|owner|founder|director|president|ceo|contact|attn)\b(?: is| by|:|,)*:? {name}(?!\w)"
                     rf"|(?<!\w){name}(?:,| -| \(| is| as)? (?:(?:the|our|an?) )?{_TITLE}"
                     rf"|(?<!\w){name} (?:signs|will sign|can sign|signed)\b", text) is not None


def _is_the_business(name, text):
    """Whether a text says that the business has this name."""
    firm = r"(?:business|company|firm|trading|trade|legal|registered)"
    return re.search(rf"\b{firm} name(?: is|:|,)*:? {name}(?!\w)|\b(?:trad(?:e|es|ing)|operat(?:e|es|ing)|business|dba|d/b/a)(?: as)? {name}(?!\w)"
                     rf"|\b(?:business|company|firm) is (?:just |simply )?(?:called |named )?{name}(?!\w)"
                     rf"|\bsole (?:trader|proprietor)(?: called| named|:|,)* {name}(?!\w)"
                     rf"|(?<!\w){name}(?:,| \(| is)? (?:(?:an?|the) )?sole (?:trader|proprietor)\b(?! (?:of|at)\b)", text) is not None


def without(found, read, texts, business, people):
    """The findings without a person as the name of the business. `read` is what the assistant gave before it was checked,
    `business` and `people` are the names that are known."""
    named = [_name(one.value) for one in read if one.path == screen.PERSON + "full_name"] + [_name(one) for one in people if "@" not in one]
    plain = {key: normalize(text) for key, text in texts.items()}

    def person(one):
        if one.path not in screen.NAMES_OF_BUSINESS or not isinstance(one.value, str) or one.confidence == "provided":
            return False
        words, given = _name(one.value), [plain[key] for key in one.source_ids if key in plain]
        if not given or any(screen._is(own, one.value) for own in business) or set(words) & _FIRM:
            return False
        pattern = r"\W+".join(map(re.escape, words))
        return not words or not any(_is_the_business(pattern, text) for text in given) and (
            any(name and _one_person(words, name) for name in named) or len(words) > 1 and any(_signs(pattern, text) for text in given))

    return [one for one in found if not person(one)]
