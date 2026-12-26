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

_JOB_TITLE = re.compile(r"\b(?:proposal|quote|quotation|estimate|statement of work|scope of work|bid)\b", re.IGNORECASE)
# Matched at the start of one line at a time, after a few signs at most: an uploaded text can be a long run of anything.
_JOB_LINE = re.compile(r"[^\w\n]{0,20}(?:prepared for|submitted to|proposal for|quote for|quotation for|statement of work|scope of work)\b", re.IGNORECASE)
_THIS_PAPER = re.compile(r"\bthis (?:proposal|quote|quotation|offer) (?:is|expires|ends|remains)\b", re.IGNORECASE)
# What a paper for one client says of its own job.
_OF_THE_JOB = re.compile(r"\b(?:not|are|is|be) (?:\w+ )?(?:included|excluded|covered)\b|\bnot (?:in|part of)\b|\b(?:excludes?|includes?|excluding|including|out of scope|deliverables?|milestones?)\b"
                         r"|\b(?:this|the) (?:project|proposal|quote|work|job|scope|engagement|app|application|system|site|website|platform|rollout|launch|order|contract|phase|migration|installation|client|customer)\b"
                         r"|\bwill\b|\bwe['\u2019]ll\b|\b(?:after|before|at|upon) (?:launch|signing|handover|delivery|go-live|completion)\b|\b(?:stores?|your)\b"
                         r"|\b(?:invoices?|deposit|due|payable|valid|signing|total|billed|per hour|percent)\b|%"
                         rf"|\b(?:by|on|until|from|starting) {screen._DATE}", re.IGNORECASE)
_TERMS = re.compile(r"\b(?:not|are|is) (?:\w+ )?(?:included|excluded|covered)\b|\b(?:excludes?|excluding|out of scope|except|will|due|valid|signing|deposit|percent|invoices?|billed|total)\b|%|\d+\s*(?:hours?|days?|weeks?|months?)\b",
                    re.IGNORECASE)
_FIRM = re.compile(r"\b(?:since|founded|established|incorporated|started in|in business|family[- ]owned|years?(?: of|['\u2019] )? ?(?:experience|old)?|based|located|headquartered|offices?"
                   r"|employs?|employees|staff|team|our people|engineers|developers|designers|technicians|consultants|certifi\w+|accredited|licensed|insur\w+|background checks?|partners?|awards?"
                   r"|always|never|only|speciali[sz]e\w*|subcontract\w*|serves?|clients|customers|industries|businesses|companies|speak|english|spanish|weekdays?|monday|hours of|support hours|records|own)\b", re.IGNORECASE)
_NOT = re.compile(r"\b(?:not|no|never|without)\b|n['\u2019]t\b", re.IGNORECASE)
_NUMBER = re.compile(rf"\d+(?:[.,]\d+)*|\b{screen._WORD_NUMBER}\b")

_STRONG = (
    re.compile("|".join(screen.NO_PAY)),
    re.compile(r"\bguarante|\bwarrant"),
    re.compile(r"\buptime\b|\bservice[\s-]levels?\b|\bslas?\b|\bfree of charge\b|\bwithout\s+(?:extra\s+|additional\s+)?charge\b"),
)
_NO_PROMISE = re.compile(r"^\s*(?:do\s+not|don['\u2019]?t|never|avoid|always|no)\b|\?\s*$|\b(?:no|not|cannot|can['\u2019]?t|without)\s+(?:\w+\s+){0,3}(?:guarante|warrant|refund)", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"\u201c])|\n+")
_MOST, _SHORTEST, _LONGEST = 5, 20, 400  # promises for one read, and characters of one


def strength(text) -> int:
    """How much a promise costs when it is not kept: 3 for a price that is given back, 0 for no strong promise. A fact with
    any strength waits for its own yes, whoever found it and however it comes in (decide._hold, diff.own_yes)."""
    return next((3 - at for at, words in enumerate(_STRONG) if screen._found((words,), text)), 0) if isinstance(text, str) else 0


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


def for_a_job(text) -> bool:
    """Whether a text is a proposal, a quote or a statement of work: written for one client, about one job."""
    lines = [line.strip()[:_LONGEST] for line in text.splitlines() if line.strip()]
    top = lines[:8]
    # A heading, and no sentence such as "Every client gets a proposal within a day."
    return bool(_THIS_PAPER.search(text)) or any(map(_JOB_LINE.match, lines)) or any(_JOB_TITLE.search(line) and len(line.split()) <= 12 and line[-1] not in ".!?" for line in top)


def named_for_a_job(name) -> bool:
    return bool(_JOB_TITLE.search(name.replace("_", " ")))


def of_one_job(detail, value) -> bool:
    """Whether a detail of a service, from a paper about one job, belongs to that job: what was left out and delivered then is
    not what the service always leaves out and delivers. Its description stays when it holds no terms of the job."""
    return detail in ("deliverables", "exclusions") or detail == "description" and isinstance(value, str) and bool(_TERMS.search(value))


def about_firm(text, evidence, names) -> bool:
    """Whether a sentence of such a paper is about the firm itself: who we are, where, since when, how we always work. What is
    in it or not, its prices, dates and terms, and what is done for this client are no facts for the next one."""
    for said in filter(None, (text, evidence)):
        if _OF_THE_JOB.search(said) or screen.price(said):
            return False
    ours = "|".join(re.escape(name) for name in names.ours if name)
    starts = re.match(rf"\W*(?:(?:we|our|us|the (?:firm|company|team|agency))\b{'|' + ours if ours else ''})", text, re.IGNORECASE)
    return bool(_FIRM.search(text)) and (starts is not None or not re.match(r"\W*(?:the|this|that|these|each|every|after|before|during|all|any)\b", text, re.IGNORECASE))


def answered(text, lines) -> bool:
    """Whether a promise is in the saved facts already, in nearly the same words, with the same numbers and the same yes or
    no. The person has said yes to it."""
    if not isinstance(text, str) or not screen.commitment(text):
        return False
    said = _telling(text)
    return len(said) > 2 and any(_figures(text) == _figures(line) & _figures(text) and bool(_NOT.search(text)) == bool(_NOT.search(line))
                                 and len(said & _telling(line)) >= 0.75 * len(said) for line in lines)


def _figures(text):
    return set(_NUMBER.findall(text.casefold()))


def _telling(text):
    return {re.sub(r"(?:ing|ed|s)$", "", word) for word in grounding._words(grounding.normalize(text)) if word not in strangers._SMALL}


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
    source itself, so nothing is made up. Each says itself that it waits for a yes, whatever later checks make of its words."""
    known = [set(grounding._words(text)) for one in found if one.path.startswith(("facts.", "services.")) for text in _said(one.value)]
    missed = []
    for source, text in texts.items():
        for sentence in _SENTENCE.split(visible(text)):
            sentence = " ".join(sentence.strip(" \t-*\u2022#>").split())
            if not (_SHORTEST <= len(sentence) <= _LONGEST and strength(sentence)) or not screen.commitment(sentence) or _NO_PROMISE.search(sentence) or about_others(sentence, None, names):
                continue
            words = set(grounding._words(grounding.normalize(sentence)))
            if len(words) < 4 or _covered(words, known):
                continue
            known.append(words)
            missed.append(Finding(path=FACTS, value=sentence, source_ids=[source], confidence="high", evidence=sentence, hold="commitment"))
    return sorted(missed, key=lambda one: -strength(one.value))[:_MOST]
