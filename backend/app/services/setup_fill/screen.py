"""What in a batch may be saved without a yes: whose it is, and whether a text holds a price, a promise or a client's
name. By code only, no model and no database. `decide` asks. A doubt is always a question for the owner, never a save.

What the sources say about names comes from `about` and `near` of the batch row (batch.py), for the texts are gone."""
import re
import unicodedata
from dataclasses import dataclass, field, replace

from app.services.setup_fill import diff, grounding
from app.services.setup_fill.diff import gives_away, names_client
from app.services.setup_fill.visible import plain, visible

COMPANY = "business.identity."
PERSON = "account.person."
BUSINESS_NAMES = ("prepared_by", "legal_name")
NAMES_OF_BUSINESS = tuple(COMPANY + key for key in BUSINESS_NAMES)
# A mailbox here says nothing about who owns the site of the same name. Mail services, then internet providers by country.
# It is never complete, so nothing may rest on it alone.
MAIL_HOSTS = frozenset("""
gmail.com googlemail.com outlook.com hotmail.com live.com msn.com passport.com windowslive.com yahoo.com ymail.com rocketmail.com
myyahoo.com icloud.com me.com mac.com aol.com aim.com proton.me protonmail.com pm.me gmx.com gmx.us gmx.net gmx.de gmx.at gmx.ch
web.de mail.com email.com usa.com zoho.com zohomail.com fastmail.com fastmail.fm hey.com hushmail.com inbox.com tutanota.com
tutanota.de tuta.io tuta.com posteo.de mailbox.org mail.ru bk.ru list.ru inbox.ru rambler.ru yandex.ru yandex.com ukr.net
rediffmail.com qq.com foxmail.com 163.com 126.com sina.com naver.com daum.net hanmail.net
yahoo.co.uk yahoo.ca yahoo.com.au yahoo.co.nz yahoo.ie yahoo.de yahoo.fr yahoo.it yahoo.es yahoo.nl yahoo.se yahoo.no yahoo.dk
yahoo.pl yahoo.gr yahoo.ro yahoo.co.in yahoo.in yahoo.co.jp yahoo.com.br yahoo.com.mx yahoo.com.ar yahoo.com.sg yahoo.com.hk
yahoo.com.ph yahoo.co.id yahoo.co.za
hotmail.co.uk hotmail.ca hotmail.com.au hotmail.co.nz hotmail.de hotmail.fr hotmail.it hotmail.es hotmail.nl hotmail.be hotmail.se
hotmail.no hotmail.dk hotmail.fi hotmail.gr hotmail.com.br hotmail.com.ar hotmail.co.za
live.co.uk live.ca live.com.au live.ie live.de live.fr live.it live.nl live.be live.se live.no live.dk live.com.mx live.co.za
outlook.co.uk outlook.ie outlook.com.au outlook.de outlook.at outlook.fr outlook.it outlook.es outlook.dk outlook.com.br outlook.in
aol.co.uk aol.de aol.fr
comcast.net xfinity.com att.net sbcglobal.net bellsouth.net ameritech.net pacbell.net swbell.net nvbell.net snet.net flash.net
prodigy.net verizon.net cox.net charter.net spectrum.net rr.com twc.com roadrunner.com earthlink.net mindspring.com juno.com
netzero.net netzero.com centurylink.net embarqmail.com q.com windstream.net frontier.com frontiernet.net optonline.net optimum.net
suddenlink.net mediacombb.net cableone.net tds.net hughes.net wowway.com rcn.com zoominternet.net ptd.net atlanticbb.net gci.net
rogers.com shaw.ca telus.net bell.net sympatico.ca videotron.ca cogeco.ca eastlink.ca sasktel.net mts.net
btinternet.com btopenworld.com virginmedia.com ntlworld.com blueyonder.co.uk sky.com talktalk.net tiscali.co.uk plus.com eircom.net
bigpond.com bigpond.net.au optusnet.com.au iinet.net.au tpg.com.au westnet.com.au ozemail.com.au xtra.co.nz slingshot.co.nz
t-online.de freenet.de arcor.de online.de vodafone.de kabelmail.de aon.at chello.at bluewin.ch hispeed.ch sunrise.ch
orange.fr wanadoo.fr free.fr laposte.net sfr.fr neuf.fr bbox.fr numericable.fr libero.it virgilio.it alice.it tin.it tiscali.it
fastwebnet.it telefonica.net terra.es ono.com ziggo.nl kpnmail.nl home.nl planet.nl xs4all.nl hetnet.nl upcmail.nl casema.nl chello.nl
telenet.be skynet.be proximus.be telia.com comhem.se bredband.net online.no wp.pl o2.pl onet.pl interia.pl seznam.cz
uol.com.br bol.com.br terra.com.br ig.com.br mweb.co.za
""".split())

# ---- prices and promises ----

_WORD_NUMBER = (r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty|sixty"
                r"|seventy|eighty|ninety|hundred|thousand)")
# No number is longer than this. Without an end, the time to look at a long row of digits grows with its square.
_FIGURE = r"\d[\d.,]{0,30}k?"
_NUMBER = rf"(?:{_FIGURE}|\b{_WORD_NUMBER}\b)"
_CODES = r"(?:usd|eur|gbp|cad|aud|nzd|chf|inr|jpy|cny|sek|nok|dkk|pln|sgd|hkd|zar|aed|mxn|brl)"
_SIGNS = "$€£¥₹₽₩₪₺₴₫฿"
_UNIT = r"(?:hours?|hrs?|h|days?|weeks?|wks?|months?|mos?|years?|yrs?|users?|seats?|devices?)\b"
_TIME = r"(?:minutes?|mins?|hours?|hrs?|days?|weeks?)\b"
_DIGITS = rf"{_FIGURE}\b(?![.,]?\d)"
_YEAR = r"(?:19|20)\d\d\b"
_NO_AMOUNT = rf"(?!\s?(?:%|per\s?cent|pct|am\b|pm\b|{_TIME}))"  # 95 %, 9 am and 30 days are no price
_COST = r"\b(?:rates?|fees?|prices?|priced|pricing|costs?|charges?|charged)"
_SOLD = r"\b(?:plans?|packages?|bundles?|tiers?|subscriptions?|memberships?|retainers?)"
_PRICE = re.compile("|".join((
    rf"[{_SIGNS}]\s?\d", rf"\d\s?k?\s?[{_SIGNS}]",
    rf"\b{_CODES}\s?\d", rf"\d\s?k?\s?{_CODES}\b",
    rf"{_NUMBER}\s*(?:dollars?|euros?|pounds?|cents?|bucks?|quid)\b",
    # 99 per user, 150/hour, 150 an hour, 1,200 all in per month
    rf"{_NUMBER}\s*(?:[a-z]+\s+){{0,3}}?(?:per\b|/|\ban?\b|\beach\b)\s*{_UNIT}",
    rf"{_DIGITS}\s*per\s+(?!cent\b)[a-z]",  # 99 per endpoint
    # 150 hourly, 99 monthly for one site. Not 12 monthly reports.
    (rf"{_FIGURE}\s*(?:hourly|daily|weekly|monthly|quarterly|yearly|annual(?:ly)?)\b"
     r"(?!\s+(?!(?:rates?|fees?|prices?|costs?|charges?|plans?|plus|for|per|and|or|with|including|in|on|billed|paid)\b)[a-z])"),
    # The monthly fee is 99, our hourly rate for shops is 150, costs 99, price: 99
    rf"{_COST}\s*(?:[a-z]+\s+){{0,4}}?(?:is|are|of|at|from|only|just|:|=)\s*(?:only\s+|just\s+|about\s+|around\s+)?{_DIGITS}{_NO_AMOUNT}",
    rf"{_COST}\s+(?!{_YEAR}){_DIGITS}{_NO_AMOUNT}",
    # Plans from 99, starting at 99, as low as 99, or "from 99" and nothing more
    rf"{_SOLD}\s+(?:start(?:s|ing)?\s+)?(?:at|from)\s+(?!{_YEAR}){_DIGITS}{_NO_AMOUNT}",
    rf"\bstart(?:s|ing)?\s+(?:at|from)\s+(?!{_YEAR}){_DIGITS}{_NO_AMOUNT}(?!:)", rf"\bas low as\s+{_DIGITS}{_NO_AMOUNT}",
    rf"\bfrom\s+(?!{_YEAR}){_DIGITS}(?=\s*(?:$|[.;!)]))",
)))
_PERCENT = re.compile(rf"{_NUMBER}\s?(?:%|per\s?cent\b|pct\b)")
# Money that a promise gives back. facts.py ranks by the same words, so what it finds is always held here too.
NO_PAY = (r"\b(?:do|does|did|will|would|shall|need|have to)(?: not|n't)\s+(?:(?:have|need)\s+to\s+)?(?:pay|owe)\b", r"\b(?:don|doesn|won|wouldn)t\s+(?:(?:have|need)\s+to\s+)?(?:pay|owe)\b",
          r"\b(?:pays?|owes?)\s+nothing\b", r"\bpenalt(?:y|ies)\b", r"\bor\s+(?:it|we|the\s+\w+)\b[^.!?;]{0,40}\bfree\b", r"\bat\s+no\s+(?:extra\s+|additional\s+)?(?:charge|cost)\b",
          r"\bmoney[\s-]?back\b", r"\brefund\w*")
_COMMITMENT = re.compile("|".join((
    *NO_PAY,
    r"\bguarantee(?:s|d|ing)?\b", r"\bwarrant(?:y|ies|ied|s)\b", r"\brefund\w*", r"\bmoney[\s-]?back\b", r"\bfree of charge\b",
    r"\brisk[\s-]free\b", r"\bfree\s+(?:first\b|for\s+(?:the|your|a|an|one|all|new|\d+)\b)", rf"\b{_TIME}\s+(?:is\s+|are\s+)?free\b",
    r"\b(?:months?|years?)\s+(?:is\s+|are\s+)?free\b", r"\b(?:no|without)\s+(?:extra\s+|additional\s+)?(?:charges?|costs?)\b",
    r"\bnever\b", r"\balways\b(?!-on\b)", r"\bzero[\s-]downtime\b",
    r"\bno[\s-]obligations?\b", r"\bcancel\w*\s+(?:\w+\s+){0,3}?any\s?time\b",
    r"\b24\s?(?:/|x|-)\s?7\b",
    rf"\bwithin\s+(?:an?\b|the\b|{_NUMBER})\s*(?:\w+\s+)?{_TIME}", rf"\bon[\s-]?site\s+in\s+(?:an?\b|{_NUMBER})\s*{_TIME}",
    r"\bwe\s+(?:also\s+)?promise\b", r"\blifetime\s+(?:support|updates?|access|maintenance)\b",
    r"\b(?:only\s+pay|pay\s+only)\s+(?:if|when)\b",
    r"\bservice[\s-]levels?\b", r"\bslas?\b",
    r"\bminimum\s+(?:\w+\s+){0,2}term\b", r"\bnotice\s+periods?\b", rf"{_NUMBER}[\s-]*{_TIME}'?\s+notice\b",
    r"\bdeposits?\b", r"\bpayments?\s+(?:is\s+|are\s+)?(?:due\s+)?within\b", r"\bnet[\s-]?\d+\b",
)))
# What the business gives away or sells for less. Said once in a source, it would stand in every later proposal.
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?"
          r"|nov(?:ember)?|dec(?:ember)?)\b")
_WEEKDAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day\b"
_DATE = rf"(?:{_MONTH}\s+\d{{1,2}}|\d{{1,2}}\s+{_MONTH}|{_WEEKDAY}|\d{{1,2}}/\d{{1,2}})"
_GIVEN = (r"(?:assessments?|audits?|check-?ups?|consultations?|trials?|reviews?|onboarding|set-?up|installations?|migrations?"
          r"|quotes?|estimates?|months?|weeks?|days?|hours?|sessions?|workshops?|demos?|training"
          r"|support|hosting|maintenance|delivery|shipping|advice|updates?|upgrades?|visits?)\b")
_FREE = r"(?<!-)\bfree"  # not hassle-free
_OFFER = re.compile("|".join((
    r"\bdiscount(?:s|ed)?\b(?!\s+(?:retail|store|shop|brand|broker|airline|chain|supermarket|grocer)\w*)",
    r"\bhalf[\s-](?:the\s+)?(?:price|off)\b", r"\bon sale\b", r"\bcomplimentary\b", r"\bwaiv(?:e|es|ed|ing)\b",
    r"\b(?:two|2|three|3)[\s-]for[\s-](?:one|1|two|2)\b", r"\bfor the price of\b",
    r"\bget\s+(?:one|two|\d+|a|an|another|the)\b[^.!?]{0,30}\bfree\b",
    rf"{_FREE}\s+(?:(?!and\b|or\b|up\b|your\b|our\b|their\b|the\b)\w+\s+){{0,2}}{_GIVEN}", rf"{_FREE}\s+(?:until|till|through)\b",
    # Our audits are free. Not: free to choose, free of defects, free and open source.
    r"\b(?:is|are|comes?)\s+(?:\w+ly\s+|always\s+)?free\b(?!-|\s+(?:to|of|from|and open)\b)",
    (rf"{_FREE}\s+(?!(?:and|or|up|to|of|from|time|your|our|their|the|you|them|open)\b)(?:\w+\s+){{1,3}}"
     rf"(?:for\s+(?:an?|one|the|your|all|every|new|life|{_NUMBER})|with\s+(?:an?|the|your|all|any|each|every))\b"),
    rf"\b{_GIVEN}\s+(?:is\s+|are\s+)?on\s+(?:us|the house)\b", r"\bon the house\b",
    rf"\bpay\s+(?:only\s+)?for\s+{_NUMBER}[^.!?]{{0,20}}\bget\b", r"\bprice[\s-]match\w*",
    r"\breduced\s+(?:rates?|prices?|fees?)\b", rf"\bsave\s+(?:up\s+to\s+)?{_FIGURE}\s+(?:when|if|with|off)\b",
    r"\b(?:no|without|zero)\s+(?:an?\s+|any\s+)?(?:[a-z-]+\s+){0,2}fees?\b",
    r"\b(?:special|limited[\s-]time|introductory|seasonal)\s+(?:offers?|prices?|rates?|deals?)\b",
    (r"\b(?:offers?|deals?|sale|prices?|promotions?)\b[^.!?]{0,30}\b(?:ends?|ending|expires?|expiring)\s+(?:on\s+|in\s+)?"
     rf"(?:{_MONTH}|{_WEEKDAY}|\d|soon\b|today\b|tomorrow\b|tonight\b|this\b|next\b)"),
)))
# What a client asks for or lays down about money: in the firm's own scope or title it would read as the firm's offer.
_SHARE = rf"{_NUMBER}\s?(?:%|per\s?cent\b|pct\b)"
_PRICED = r"\b(?:prices?|fees?|quotes?|invoices?|bills?|(?:hourly|daily|day|your)\s+rates?|pay|pays|paid|payable|payments?|up-?\s?front|in advance)\b"
_PAY = r"\b(?:pay|pays|paid|payable|payments?)\b"
_COUNT_DAYS = rf"{_NUMBER}[\s-]*(?:(?:business|working|calendar)\s+)?days?\b"
_LENGTH = rf"{_NUMBER}[\s-]*(?:months?|years?)\b"
_BOUND = r"(?:contracts?|agreements?|commitments?|terms?)\b"
_MONEY_TERMS = re.compile("|".join((
    rf"{_SHARE}[^.!?;]{{0,40}}?{_PRICED}", rf"{_PRICED}[^.!?;]{{0,40}}?{_SHARE}", rf"{_SHARE}\s+(?:off|less|cheaper)\b",
    rf"{_SHARE}\s+(?:is\s+)?(?:due\s+)?(?:on|at|upon|before|after)\s+(?:signing|signature|delivery|completion|acceptance|the\s+start|start)\b",
    r"\bfree of charge\b", rf"{_FREE}\s+(?:first|for)\b", r"\b(?:hours?|days?|weeks?|months?|years?)\s+(?:is\s+|are\s+)?free\b",
    r"\b(?:at\s+no|no|without)\s+(?:extra\s+|additional\s+)?(?:charges?|costs?)\b",
    rf"(?:{_PAY}|\binvoices?\b)[^.!?;]{{0,60}}?{_COUNT_DAYS}", rf"{_COUNT_DAYS}[^.!?;]{{0,40}}?(?:{_PAY}|\binvoices?\b)",
    rf"\b(?:pay|pays|paid|payable|payment)\s+(?:(?:is|are|due|made|only)\s+){{0,3}}(?:within|in|after|over)\s+{_NUMBER}[\s-]*(?:weeks?|months?|years?)\b",
    rf"{_PAY}[^.!?;]{{0,30}}?\b(?:up-?\s?front|in advance|in arrears|in instal\w+|(?:on|upon|after)\s+(?:signing|delivery|completion|acceptance))\b",
    r"\bpayment\s+terms?\b", r"(?<!\.)\bnet[\s-]?\d{2,3}\b(?!\.\d)", r"\bdeposits?\b", r"\bdown[\s-]?payments?\b",
    rf"{_LENGTH}[\s-]+(?:(?!of\b)\w+\s+)?{_BOUND}", r"\bmonth[\s-]to[\s-]month\b",
    rf"\b{_BOUND}\s+(?:(?:length|period|is|of|for|to|be|should|must|runs?|lasts?|at least)\s+){{0,4}}{_LENGTH}",
    r"\b(?:minimum|long[\s-]term|fixed[\s-]term)\s+(?:\w+\s+)?" + _BOUND, r"\bcancel\w*\s+(?:\w+\s+){0,3}?any\s?time\b",
    r"\bnotice\s+periods?\b", rf"{_NUMBER}[\s-]*(?:days?|weeks?|months?)'?\s+notice\b",
)))
_BY_DATE = re.compile(rf"(?<!day )\b(?:until|till|through|before|by)\s+{_DATE}")
_SPEED = r"\b(?:respon(?:se|ses|d|ds|ding)|repl(?:y|ies|ying)|repairs?|repaired|uptime)\b"
_WHEN = rf"(?:\d|\b{_WORD_NUMBER}\b|\b(?:minutes?|hours?|days?|same[\s-]day|next[\s-]day|immediate(?:ly)?|overnight)\b)"
_PROMISED = re.compile(rf"{_SPEED}[^.!?;\n]{{0,40}}?{_WHEN}|{_WHEN}[^.!?;\n]{{0,40}}?{_SPEED}")


TOO_LONG = 5_000  # characters, more than any field that is looked at holds. Such a text waits, and no pattern reads it.


_CONTACT = re.compile(
    r"[\w.+-]+@[\w-]+\.\w|\b(?:phones?|tel|telephone|mobile|cell|fax|call|ring|reach us|text us)\b(?: (?:us|at|on|number|no|is)\b)*[\s:.]*"
    r"\+?(?=(?:[\s().-]{0,3}\d){6})\(?\d|\+\d[\d\s().-]{7,}\d|(?<!\d)\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)"
    r"|(?<![\d-])0\d{2,4}[\s-]\d{3,4}[\s-]?\d{3,4}(?!\d)|\(0\)\s?\d{2,4}[\s-]?\d{4}"
    # 555-0147, but not 250-1000 square feet
    r"|(?<![\d-])(?!(?:(?:19|20)\d\d|\d{3}-\d000|\d{3}-(?:19|20)\d\d) [a-z])[2-9]\d\d-\d{4}(?![\d-])")


def contact(text: str) -> bool:
    """Whether a text holds a phone number or an email address. It waits for a yes like the same detail on its own card."""
    return _found((_CONTACT,), text)


def _ways(text):
    """A text as it is, and a plain copy in which no letter only looks like another."""
    return {grounding.normalize(text), grounding.normalize(plain(text))}


def _found(patterns, text):
    return any(pattern.search(way) for way in _ways(text) for pattern in patterns)


def price(text: str) -> bool:
    return _found((_PRICE,), text)


def percentage(text: str) -> bool:
    return _found((_PERCENT,), text)


def money_terms(text: str) -> bool:
    """A discount, something for free, a share of the price, or when and how it is paid, a deposit or a contract's length."""
    return _found((_OFFER, _MONEY_TERMS), text)


def commitment(text: str, *, result: bool = False) -> bool:
    """A promise or an offer. A date counts too, except in the result of finished work: there it is when it happened."""
    return _found((_COMMITMENT, _PROMISED, _OFFER) if result else (_COMMITMENT, _PROMISED, _OFFER, _BY_DATE), text)


# Alphabets with letters that look alike. Japanese words mix scripts as a matter of course, and are none of these.
_ALIKE = frozenset(("LATIN", "CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "COPTIC"))


def mixed_alphabets(text: str) -> bool:
    """Whether one word is written in two alphabets that look alike, so that it reads as a word the checks do not see."""
    for word in re.findall(r"[^\W\d_]{2,}", unicodedata.normalize("NFKC", visible(text)).replace("\u03bcm", "")):
        if not word.isascii() and len(_ALIKE.intersection(unicodedata.name(char, "").split(" ")[0] for char in word)) > 1:
            return True
    return False


# ---- names of clients ----

_BEFORE_A_NAME = frozenset(("for", "with", "at", "to", "client", "clients", "customer", "customers"))
_BETWEEN = frozenset(("the", "a", "an", "our"))
# Written in capitals and never a client.
_NO_CLIENT = frozenset(("i", "it", "hr", "ai", "pr", "seo", "crm", "erp", "voip", "saas", "api", "pdf", "faq", "ceo", "cfo",
                        "cto", "cio", "us", "usa", "uk", "eu"))
_SHORT_FOR_IS = frozenset(("it", "that", "what", "here", "there", "who", "he", "she", "where", "how", "let", "when", "this"))
_EDGE = "\"'()[]{}<>*_,;:.!?"
_LONGEST = 8  # words in a name


def _bare(token):
    return token.strip(_EDGE)


def _capital(token):
    word = _bare(token)
    return bool(word) and word[0].isupper()


def _unclear_names(text):
    """Capitalized names where a client's name usually stands. Rough on purpose: a harmless one becomes a question."""
    tokens = unicodedata.normalize("NFKC", visible(text)).replace("’", "'").split()
    for at, token in enumerate(tokens):
        word = _bare(token)
        owner = re.fullmatch(r"(.+?)(?:'s|(?<=s)')", token.strip(_EDGE.replace("'", "")))
        if owner and _capital(token) and owner[1].casefold() not in _SHORT_FOR_IS:
            start = at
            while start and at - start < _LONGEST and _capital(tokens[start - 1]) and tokens[start - 1][-1] not in ",;:.!?":
                start -= 1
            name = " ".join([*map(_bare, tokens[start:at]), _bare(owner[1])])
            yield name
        if word.casefold() not in _BEFORE_A_NAME or token[-1] in ",;.!?)":
            continue
        start = at + 1
        if start < len(tokens) and _bare(tokens[start]).casefold() in _BETWEEN:
            start += 1
        end = start
        while end < min(len(tokens), start + _LONGEST) and (_capital(tokens[end]) or end > start and tokens[end] in ("&", "and", "of")
                                     and end + 1 < len(tokens) and _capital(tokens[end + 1])):
            end += 1
            if tokens[end - 1][-1] in ",;:.!?)":
                break
        if end > start:
            yield re.sub(r"'s?$", "", " ".join(map(_bare, tokens[start:end])))


def _is(name, other):
    """The same name, with the same legal ending in any way of writing it, or with one on one side only."""
    if not isinstance(name, str) or not isinstance(other, str):
        return False
    return (bool(diff._known_by(name, False)) and diff.company_words(name) == diff.company_words(other)
            or names_client(name, other, whole=True) or names_client(other, name, whole=True))


# Often left out when a company is spoken of: "Birch Market" for Birch Market Group.
_GENERAL = frozenset(("group", "holding", "holdings", "partner", "partners", "service", "services", "solution", "solutions",
                      "international", "global", "worldwide", "enterprises", "industries", "associates", "consulting"))


def _short_forms(client):
    """How else a client may be called: without a general last word, and by its first two words. The value says whether
    the form counts only where it is written in capitals, for it may be made of ordinary words."""
    words = diff._words(client, False) if isinstance(client, str) else []
    while len(words) > 1 and words[-1] in diff._LEGAL:
        words.pop()
    if len(words) > 1 and words[0] == "the":
        del words[0]
    core = list(words)
    while len(core) > 1 and core[-1] in _GENERAL:
        core.pop()
    forms = {" ".join(words[:2]): True} if len(words) > 2 else {}
    return forms | ({" ".join(core): len(core) == 1} if core != words else {})


def _in_capitals(name, text):
    """Whether a text holds a short name with every word written as in a name."""
    words, tokens = name.split(), [_bare(token) for token in unicodedata.normalize("NFKC", visible(text)).split()]
    tokens = [re.sub(r"['\u2019]s?$", "", token) for token in tokens]
    return any(all(token[:1].isupper() or token[:1].isdigit() for token in tokens[at:at + len(words)])
               and diff._words(" ".join(tokens[at:at + len(words)]), False) == words for at in range(len(tokens)))


@dataclass
class Names:
    """Every name this read knows. `ours` are the business and its people."""
    ours: tuple = ()
    clients: tuple = ()
    services: tuple = ()

    def allowing(self, client):
        """The names for one project whose own client proposals may name. The same client stays unnamed anywhere else."""
        return replace(self, ours=(*self.ours, client, *_short_forms(client))) if client else self


def _in_one_word(name, text):
    """Whether a text holds a short name as one word that is no ordinary one: HarborPoint, #harborpoint or
    harborpoint.example, and not a datacenter for Data Center Experts."""
    joined = name.replace(" ", "")
    return any(joined in diff._words(token, False) for token in unicodedata.normalize("NFKC", visible(text)).split()
               if "#" in token or "@" in token or "." in _bare(token) or any(map(str.isupper, _bare(token)[1:])))


def mentions(client, text, names: Names) -> bool:
    """Whether a text names this client, in full or in short, also as one word."""
    ours, ways = [*names.ours, *names.services], {text, plain(text)} if isinstance(text, str) else ()
    return gives_away(client, text) or any(
        any(_in_capitals(short, way) or _in_one_word(short, way) for way in ways) if capitals else gives_away(short, text)
        for short, capitals in _short_forms(client).items() if not any(_is(own, short) for own in ours))


def client_named(text: str, names: Names) -> bool:
    ours = [*names.ours, *names.services]
    if any(mentions(client, text, names) for client in names.clients if not any(_is(own, client) for own in ours)):
        return True
    return any(name.casefold() not in _NO_CLIENT and not any(_is(own, name) for own in ours) for name in _unclear_names(text))


def wording(text, *, result: bool = False):
    """Why the words of a text need a yes, whoever they name, or None. Every way of setup asks this. A percentage
    counts, except in the result of finished work."""
    if not isinstance(text, str) or not text.strip():
        return None
    if len(text) > TOO_LONG:
        return "unsure"
    if price(text):
        return "price"
    if commitment(text, result=result):
        return "commitment"
    if percentage(text) and not result:
        return "price"
    return "unsure" if mixed_alphabets(text) else None


def hit(text, names: Names, *, result: bool = False):
    """Why a text needs a yes before it is used, or None."""
    if not isinstance(text, str) or not text.strip():
        return None
    return wording(text, result=result) or ("client_named" if client_named(text, names) else None)


# ---- the details of one service or project ----

SERVICES = "services.offerings"
PROJECTS = "experience.past_performance"
# The other texts that are looked at. Each may stand in a proposal, or tells the writer what to say.
SCREENED = ("business.identity.footer", "facts.facts", "facts.rules", "proposal.visual_style", "proposal.brief")
_WHOLE = {SERVICES: ("name",), PROJECTS: ("title", "client_type", "summary")}  # a hit here holds the whole item
_TEXTS = {SERVICES: ("description", "target_client_profile", "match_criteria.description"), PROJECTS: ()}
_LISTS = {SERVICES: ("deliverables", "exclusions", "win_themes", "match_criteria.include_signals",
                     "match_criteria.exclude_signals", "match_criteria.example_titles"),
          PROJECTS: ("outcomes", "tags")}
_RESULTS = ("summary", "outcomes")  # what happened, not an offer
# Never saved without a yes, whatever they say.
_ALWAYS = {SERVICES: {"default_billing_rate": "price", "pricing_table": "price"}, PROJECTS: {"may_name_client": "permission"}}


def listed(section, detail) -> bool:
    return detail in _LISTS[section]


def get(item, detail):
    for key in detail.split("."):
        item = item.get(key) if isinstance(item, dict) else None
    return item


def put(item, detail, value):
    """A copy of the item with one detail set, or taken out with None."""
    key, _, rest = detail.partition(".")
    if rest:
        value = put(item.get(key) or {}, rest, value) or None
    result = {name: part for name, part in item.items() if name != key}
    return result if value is None else {**result, key: value}


def _texts(section, path, value):
    """The texts of a value that are looked at, each with whether it says how finished work went."""
    if section not in _WHOLE:
        return [(value, False)] if section in SCREENED or path in SCREENED else []
    if not isinstance(value, dict):  # one detail: services.offerings[0].deliverables[2]
        return [(value, path.partition("].")[2].partition("[")[0] in _RESULTS)]
    parts = [(detail, get(value, detail)) for detail in (*_WHOLE[section], *_TEXTS[section], *_LISTS[section])]
    return [(text, detail in _RESULTS) for detail, part in parts for text in (part if isinstance(part, list) else [part])]


def asks(section, path, value) -> bool:
    """Whether the words of a value need a yes of its own in a review that is applied as a whole."""
    return any(wording(text, result=result) for text, result in _texts(section, path, value))


def also_promises(path, value) -> bool:
    """Whether what waits as a price holds a promise or an offer as well, in any of its texts."""
    if isinstance(value, (dict, list)):
        return any(also_promises(path, part) for part in (value.values() if isinstance(value, dict) else value))
    return isinstance(value, str) and commitment(value, result=path.partition("].")[2].partition("[")[0] in _RESULTS)


def names_any(section, path, value, clients) -> bool:
    """Whether a text of a value names one of these clients."""
    return any(mentions(client, text, Names()) for text, _ in _texts(section, path, value) if text for client in clients)


def detail_hit(section, detail, value, names: Names):
    """Why one detail waits on its own, or None. `detail` has no position: deliverables, not deliverables[2]."""
    return _ALWAYS[section].get(detail) or hit(value, names, result=detail in _RESULTS)


def whole_hit(section, item, names: Names):
    return next((why for key in _WHOLE[section] if (why := hit(item.get(key), names, result=key in _RESULTS))), None)


@dataclass
class Divided:
    item: dict
    held: list = field(default_factory=list)  # (detail, position in its list or None, value, why)


def always_held(section, detail) -> bool:
    return detail in _ALWAYS[section]


def divide(section, item, names: Names, allowed=(), *, texts=True, job=None) -> Divided:
    """The part of an item that may be saved, and each detail that needs a yes of its own.
    `allowed` holds (detail, value) pairs that have one. Without `texts`, only what is never part of a yes to the item:
    its rate, its prices and the permission to name a client. `job(detail, value)` says whether only a paper about one job
    gives a detail: that waits as well, however plain its words are."""
    result = Divided(dict(item))
    for detail in _ALWAYS[section]:
        value = get(item, detail)
        # A rate of 0 is a rate too. An empty price table and a permission that was not given are nothing to ask about.
        if (value is not None if detail == "default_billing_rate" else value) and (detail, value) not in allowed:
            result.held.append((detail, None, value, detail_hit(section, detail, value, names)))
            result.item = put(result.item, detail, None)
    if not texts and not job:
        return result
    why_not = lambda detail, value: texts and detail_hit(section, detail, value, names) or (job and job(detail, value) and "unsure") or None  # noqa: E731
    for detail in _TEXTS[section]:
        value = get(item, detail)
        if (detail, value) not in allowed and (why := why_not(detail, value)):
            result.held.append((detail, None, value, why))
            result.item = put(result.item, detail, None)
    for detail in _LISTS[section]:
        kept = []
        for at, value in enumerate(get(item, detail) or ()):
            if (detail, value) not in allowed and (why := why_not(detail, value)):
                result.held.append((detail, at, value, why))
            else:
                kept.append(value)
        if get(item, detail) is not None:
            result.item = put(result.item, detail, kept or None)
    return result


# ---- whose is it ----

@dataclass
class Whose:
    """Who the business and its owner are, and what the sources of one read say about them."""
    business: tuple = ()  # names of the business that are certain
    people: tuple = ()  # names and email addresses of the owner and the saved signer
    email: str | None = None  # of the signed-in owner
    about: dict = field(default_factory=dict)  # as batch.py stores them
    near: dict = field(default_factory=dict)
    yes: frozenset = frozenset()  # sources the owner said are about the business
    no: frozenset = frozenset()
    told: frozenset = frozenset()  # texts the person gave as their own words about the business
    # Names of the business that only a file with a yes gave. That yes is for the file: another one of that name is asked.
    confirmed: frozenset = frozenset()
    given: frozenset = frozenset()  # given to fill in the setup: such a file is asked about only when it points to another firm

    def business_is(self, name):
        return any(_is(own, name) for own in self.business)

    def person_is(self, value):
        return any(own.casefold() == value.casefold() if "@" in own or "@" in value else _is(own, value)
                   for own in self.people)

    def _about(self, source):
        return self.about.get(str(source.id), {})

    def _places(self, path, source):
        """The names beside a detail, for each place in one source where it stands."""
        return [one["names"] for one in self.near.get(path, ()) if one["source_id"] == source.id]

    def _own_site(self, source):
        domain = (self.email or "").rpartition("@")[2].casefold()
        host = (self._about(source).get("domain") or "").casefold().rstrip(".")
        return (source.kind == "url" and bool(domain) and domain not in MAIL_HOSTS
                and (host == domain or host.endswith("." + domain)))

    def ours(self, source) -> bool:
        if source.id in self.no:
            return False
        if source.id in self.yes:
            return True
        if source.kind == "file" and self.confirmed:
            return replace(self, business=tuple(name for name in self.business if name not in self.confirmed), confirmed=frozenset()).ours(source)
        about = self._about(source)
        if about.get("structured"):
            return False  # a document that carries our format asks to be trusted, so a person must say yes
        if source.ours or source.kind == "paste" or self._own_site(source):
            return True
        if source.id in self.given and source.kind == "file" and about.get("written_to") is not None:
            return not self._another_firm(about)
        written = about.get("written_to")  # not known of a read from before this was kept: then a person says it
        if source.kind != "url" and (written is None or any(to and self.business_is(name) for name, to in written.items())):
            return False  # it is written to the business, and so by somebody else
        names = about.get("business", ())
        if source.kind == "url":
            return any(map(self.business_is, names))
        # A client's or a supplier's paper names the business too, and a form may name nobody else. So a file is ours only
        # when it is headed with our name, something else in it is ours as well, and it names nobody else.
        return (bool(about.get("signed")) and any(it and self.business_is(name) for name, it in about.get("headed", {}).items())
                and all(map(self._longer_name, names))
                and all(self._longer_name(name) or self.person_is(name) for name in about.get("others", ())))

    def _another_firm(self, about) -> bool:
        """Whether a file seems to be somebody else's: it is written to the business, it gives another name as the business's
        own, or it names strangers and is not both headed with our name and signed by us. One of the two is in a client's or
        a supplier's paper as well."""
        if any(to and self.business_is(name) for name, to in about["written_to"].items()):
            return True
        if not all(map(self._longer_name, about.get("business", ()))):
            return True
        headed = any(it and self.business_is(name) for name, it in about.get("headed", {}).items())
        strangers = [name for name in about.get("others", ()) if not self._longer_name(name) and not self.person_is(name)]
        return bool(strangers) and not (headed and about.get("signed"))

    def _longer_name(self, name):
        """The business's name, or one that starts with it: Harbor Lane Technology LLC for Harbor Lane."""
        words = diff._words(name, False)
        return self.business_is(name) or any(core and words[:len(core)] == core for core in (diff._known_by(own, False) for own in self.business))

    def company(self, item, sources) -> bool:
        """Whether a company detail is about the business: in one of its sources, it stands beside a known name of the
        business wherever it stands, and never beside the name of another one. It could be either's then."""
        if item.path in NAMES_OF_BUSINESS and self.business_is(item.proposed or ""):
            return any(source.id not in self.no for source in sources)
        for source in sources:
            if source.id in self.no:
                continue
            if source.id in self.yes or self._own_site(source):
                return True
            if source.kind == "url":
                if any(map(self.business_is, self._about(source).get("business", ()))):
                    return True
            elif item.path not in NAMES_OF_BUSINESS:  # another name beside ours is not ours
                places = self._places(item.path, source)
                if places and all(names and all(map(self.business_is, names)) for names in places):
                    return True
        return False

    def _could_be_the_owner(self, name):
        """The owner's sign-in may carry no name, or a shorter one than the one they sign with."""
        words = set(grounding.normalize(name).split())
        names = [set(grounding.normalize(own).split()) for own in self.people if "@" not in own and own.strip()]
        return not names or any(own <= words or words <= own for own in names)

    def signer(self, item, sources) -> bool:
        """Whether a signer's detail is the owner's or the saved signer's own. Never pieced together from two people."""
        sources = [source for source in sources if source.id not in self.no]
        if any(source.id in self.told for source in sources):
            return True  # "Dana Walker signs", in the person's own words
        naming = item.path == PERSON + "full_name"
        if (naming or item.path == PERSON + "email") and isinstance(item.proposed, str) and self.person_is(item.proposed):
            return bool(sources)
        if naming and not (isinstance(item.proposed or "", str) and self._could_be_the_owner(item.proposed or "")):
            return False
        for source in sources:
            names = [name for place in self._places(item.path, source) for name in place]
            # With someone else's name beside it as well, a detail could be either's.
            others = [name for name in names if "@" not in name and not self._could_be_the_owner(name)]
            if any(map(self.person_is, names)) and not others:
                return True
        return False
