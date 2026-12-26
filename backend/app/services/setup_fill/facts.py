"""Which sentences are facts about the business itself, and which promises a source makes that no reader gave.

Every proposal may use a fact as it stands. So a sentence about a client, a competitor or another firm is none, however true
it is and whoever says yes to its file: it is listed, and only its own yes adds it. A doubt is about somebody else.

By code only, no model and no database."""
import re

from app.schemas.setup_fill import Finding
from app.services.setup_fill import grounding, screen, strangers
from app.services.setup_fill.visible import visible

FACTS = "facts.facts"
_RIVAL = re.compile(r"\b(?:competitors?|rivals?|(?:the|our|your) competition|competes?\s+(?:with|against))\b"
                    r"|\b(?:an)?other\s+(?:firm|company|agency|vendor|provider|supplier|consultancy|shop)\b", re.IGNORECASE)
_DOES = (r"(?:runs?|operates?|has|have|had|employs?|needs?|wants?|wanted|sells?|serves?|uses?|loses?|manages?|plans?|asked|makes?|ships?|opened|is|are|was|were"
         r"|currently|today|now|already|grew|started|buys?|orders?|spends?|owns?|works?|relies|rely|struggles?|expects?|handles?|moves?|stores?|tracks?)\b")
# "The client owns the code" and "the client has the final say" are our terms, and "You get a named engineer" is what we do.
_CLIENT = re.compile(r"^(?:(?:the|this|our|your)\s+(?:client|customer|buyer)|client|they|you)\s+(?!owns?\b|gets?\b|have\s+(?:one|a|an|the)\b|has\s+the\b|(?:is|are|was|were)\s+(?!an?\b|in\b|based\b))"
                     + _DOES, re.IGNORECASE)
# What a firm works with. It is named beside its work, and is no client of it.
_WORKS_WITH = frozenset((
    "microsoft google amazon aws azure office windows apple mac macos ios android linux cisco meraki salesforce hubspot quickbooks intuit xero shopify wordpress slack "
    "teams dynamics sap oracle netsuite jira atlassian github gitlab fortinet dell hp lenovo vmware okta zoom openai anthropic claude chatgpt snowflake databricks "
    "kubernetes docker stripe acronis veeam datto sentinelone crowdstrike ubiquiti sophos adobe figma python java react node postgres postgresql mysql mongodb "
    "terraform odoo zoho zapier twilio cloudflare hipaa soc pci iso nist gdpr cmmc comptia english spanish french german").split())

_STRONG = (
    re.compile(r"\b(?:do(?:es)?\s+not|don['\u2019]?t|doesn['\u2019]?t|never|no\s+need\s+to)\s+pay\b|\bpays?\s+nothing\b|\bmoney[\s-]?back\b|\brefund|\bpenalt|\bor\s+(?:it|we)\b[^.]{0,40}\bfree\b", re.IGNORECASE),
    re.compile(r"\bguarante|\bwarrant", re.IGNORECASE),
    re.compile(r"\buptime\b|\bservice[\s-]levels?\b|\bslas?\b|\bfree of charge\b|\bwithout\s+(?:extra\s+|additional\s+)?charge\b", re.IGNORECASE),
)
_NO_PROMISE = re.compile(r"^\s*(?:do\s+not|don['\u2019]?t|never|avoid|always|no)\b|\?\s*$|\b(?:no|not|cannot|can['\u2019]?t|without)\s+(?:\w+\s+){0,3}(?:guarante|warrant|refund)", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"\u201c])|\n+")
_MOST, _SHORTEST, _LONGEST = 5, 20, 400  # promises for one read, and characters of one


def strength(text) -> int:
    """How much a promise costs when it is not kept: 3 for a price that is given back, 0 for no strong promise."""
    return next((3 - at for at, words in enumerate(_STRONG) if words.search(text)), 0) if isinstance(text, str) else 0


def _tool(name):
    words = [re.sub(r"\W+$", "", word).casefold() for word in name.split()]
    return bool(words) and words[0] in _WORKS_WITH


def _ours(name, names):
    return any(screen._is(own, name) or screen.names_client(own, name) or screen.names_client(name, own) for own in (*names.ours, *names.services))


def _subject(text):
    """The name that a sentence starts with: "Tidemark Grocers" runs nine stores. One capital word opens every sentence, so
    it takes two."""
    run, tokens = [], text.split()
    for at, token in enumerate(tokens):
        word = token.strip(strangers._EDGE)
        if not word[:1].isupper() and not (run and token in ("&", "of", "and") and at + 1 < len(tokens) and tokens[at + 1][:1].isupper()):
            return " ".join(run) if len(run) > 1 and run[0].casefold() not in strangers._SMALL and re.match(_DOES, " ".join(tokens[at:]), re.IGNORECASE) else None
        run.append(word)
        if token[-1] in ",;:.!?)":
            return None
    return None


def about_others(text, evidence, names, others=()) -> bool:
    """Whether a fact speaks of a client, a competitor or another firm. `evidence`: the words it was read from, for a reader
    leaves the name out: "Runs nine stores". `others`: the names in its sources that are not ours (strangers.names)."""
    strange = [name for name in others if not _tool(name) and not _ours(name, names)]
    firsts = {words[0].casefold() for name in strange if len(words := name.split()) > 1 and len(words[0]) > 3 and words[0].casefold() not in strangers._ORDINARY}
    for said in dict.fromkeys(filter(None, (text, evidence))):
        if _RIVAL.search(said) or _CLIENT.search(said):
            return True
        # A quote can be longer than the fact, and name somebody after it. Then only its start says whom it is about.
        if (name := _subject(said)) and not _tool(name) and not _ours(name, names):
            return True
        if (first := re.match(r"\W*([^\W\d_]+)", said)) and first[1].casefold() in firsts and re.match(r"\W*\S+\s+" + _DOES, said, re.IGNORECASE):
            return True
    # Two real words: "PM Central" stands in a line of opening hours.
    return any(sum(len(word) > 2 for word in name.split()) > 1 and screen.mentions(name, text, names) for name in strange)


def names_somebody(text, names) -> bool:
    """Whether a name stands where a client's does, and it is no tool that the business works with."""
    return any(name.casefold() not in screen._NO_CLIENT and not _tool(name) and not _ours(name, names) for name in screen._unclear_names(text))


def _said(value):
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [text for one in value for text in _said(one)]
    return [grounding.normalize(value)] if isinstance(value, str) else []


def _covered(words, texts):
    """Whether one text of the review says it already, in these or nearly these words."""
    return any(sum(word in there for word in words) >= 0.7 * len(words) for there in texts)


def missed_promises(found, texts, names) -> list[Finding]:
    """The strong promises of the sources that nothing in the review says, as facts, the strongest first. The words of the
    source itself, so nothing is made up. They are promises to every check, so each of them is asked and none is saved."""
    known = [set(grounding._words(text)) for one in found if one.path.startswith(("facts.", "services.")) for text in _said(one.value)]
    missed = []
    for source, text in texts.items():
        for sentence in _SENTENCE.split(visible(text)):
            sentence = " ".join(sentence.strip(" \t-*\u2022#>").split())
            if not (_SHORTEST <= len(sentence) <= _LONGEST and strength(sentence)) or not screen.commitment(sentence) and strength(sentence) < 3 or _NO_PROMISE.search(sentence) or about_others(sentence, None, names):
                continue
            words = set(grounding._words(grounding.normalize(sentence)))
            if len(words) < 4 or _covered(words, known):
                continue
            known.append(words)
            missed.append(Finding(path=FACTS, value=sentence, source_ids=[source], confidence="high", evidence=sentence))
    return sorted(missed, key=lambda one: -strength(one.value))[:_MOST]
