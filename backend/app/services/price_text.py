"""Amounts and free-of-charge wording in the text of a proposal that does not show its prices.

Pure text rules for hidden prices: the writer cleans what prints in or beside Pricing with them, the export checks
report what is left, and the review refuses to add either. Priced drafts keep exhibits.CURRENCY_RE; for them only
without_stale_prices is used, on what the AI wrote about a price the draft does not use.

An amount is the client's own (a threshold, a volume of orders, their budget) only when the words beside it say so.
Every other amount may be our price.
"""
import re
from collections.abc import Collection

_UNITS = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety"
_UNIT, _TEN = (rf"(?:{'|'.join(words.split())})" for words in (_UNITS, _TENS))
_WORD = rf"(?:{_UNIT}|{_TEN})"
_SCALE = r"(?:hundred|thousand|million|billion)"
_WORDS = rf"(?:an?\s+|half\s+a\s+|{_WORD}\s+and\s+a\s+half\s+)?(?:{_WORD}|{_SCALE})(?:[\s-]{{1,3}}(?:and\s+)?(?:{_WORD}|{_SCALE})){{0,20}}"
_WORDS_OVER_19 = rf"(?:(?:an?\s+|{_UNIT}\s+)?{_SCALE}|{_TEN})(?:[\s-]{{1,3}}(?:and\s+)?(?:{_WORD}|{_SCALE})){{0,20}}"
_DIGITS = r"\d(?:[\d,]*\d)?(?:\.\d+)?"
_THOUSANDS = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?"
_NUMBER = rf"(?:{_DIGITS}(?:\s?(?:k|m|mm|bn|{_SCALE})\b)?|{_WORDS}\b)"
_RANGE = rf"(?:[-–—]{_DIGITS}(?:\s?k\b)?|\s+to\s+{_THOUSANDS})?"  # "$3,000-5,000"
_SPACED = r"\d{1,3}(?:[ \u00a0\u202f]\d{3}){1,4}(?!\d)"  # "1 500"
# The first half of a range, or of a number with spaces, before an amount that ends in its currency: "1,500-2,000 dollars".
_FROM = (rf"(?:(?:{_THOUSANDS}|\d{{3,}}(?:\.\d+)?)(?:\s?k)?\s{{0,3}}[-–—]\s{{0,3}}|{_DIGITS}(?:\s?k)?(?:[-–—]|\s+(?:to|or)\s+)"
         rf"|{_WORDS}(?:\s{{0,3}}[-–—]\s{{0,3}}|\s+(?:to|or)\s+)|(?:\d{{1,3}}[ \u00a0\u202f]){{1,4}}(?=\d{{3}}(?!\d)))?")
_CODE = r"(?:USD|EUR|GBP|CAD|AUD|NZD|CHF|INR|JPY)"
_AFTER = r"(?=\s*(?:$|[^\w\s]|(?:for|per|an?|all|total|plus|and|to|or|flat|fixed|when|before|after|is|with|each|more|extra)\b))"
_CURRENCY = rf"(?:{_CODE}(?:(?<!CAD)|{_AFTER})|(?:(?:US|U\.S\.|Canadian|Australian)\s+)?dollars?|euros?|pounds?(?!\s+of\b)(?:\s+sterling)?|yen|bucks)\b"
_PER_HOUR = r"\s?(?:/|per\s|an?\s)\s?(?:billable\s+)?(?:hours?|hr|h)\b"
# A rate that is no price: "error rate: 5".
_PRICE_WORD = (r"(?:\b(?:price|fee|cost|charge)s?|(?<!error )(?<!frame )(?<!sample )(?<!refresh )(?<!conversion )(?<!success )(?<!failure )"
               r"(?<!response )(?<!growth )\brates?|\b(?:billed|charged|priced|bill)(?:\s+(?:at|for))?)")
_IS = r"(?:[:=]|\b(?:is|are|of|at|was|will\s+be)\b)"
_COUNTED = r"(?:hours?|hrs?|days?|weeks?|months?|years?|sites?|users?|records?|requests?|items?|units?|points?|people|rows?|files?|orders?)"
# A bare number that is a price. Another word after it is what the number counts ("cost 30 weeks"), and 2026 is a year.
_BARE_END = rf"(?![\w%]|[.,]\d|\s*%|\s*per\s+(?:second|minute)\b){_AFTER}"
_BARE = rf"(?!20[23]\d\b)\d[\d,]+(?:\.\d+)?{_BARE_END}"


def _any(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(patterns), re.IGNORECASE | re.MULTILINE)


AMOUNT_RE = _any(
    rf"(?:\b(?:US|CA|AU|NZ)\s?)?[$€£¥]\s?(?:{_SPACED}|{_NUMBER}){_RANGE}",
    rf"\b{_CODE}\s?(?:{_SPACED}|{_DIGITS})(?:\s?(?:k|m|mm|bn|{_SCALE})\b)?{_RANGE}",
    rf"(?<![\w.,]){_FROM}{_NUMBER}[\s-]?(?:{_CURRENCY}|[€£])",
    rf"(?<![\w.,]){_FROM}(?:\d[\d,]+(?:\.\d+)?|{_WORDS_OVER_19}){_PER_HOUR}",
    rf"(?<![\w.,])(?!(?-i:[48]K\b)){_FROM}{_DIGITS}\s?k\b(?!\s*(?:to|and|or|-|–)\s*\d){_BARE_END}",
    rf"{_PRICE_WORD}\s{{0,8}}(?:{_IS}\s{{0,8}})?{_BARE}",
    # A table row whose label is a price; a scope that ends in "cost" has its hours in the next cell.
    rf"(?:^|\|)[ \t]*(?:(?:fixed|flat|hourly|total|project|all-in|blended|billing|estimated)\s+){{0,6}}(?:price|fee|rate|cost|charge)s?(?:\s+per\s+hour)?"
    rf"[ \t]*\|[ \t]*{_DIGITS}(?=[ \t]*(?:\||$))",
    rf"(?:^|\|)[ \t]*total[ \t]*\|[ \t]*{_THOUSANDS}(?=[ \t]*(?:\||$))",
    rf"\b(?:price|fee|cost|charge)s?\s{{0,8}}{_IS}\s{{0,8}}{_THOUSANDS}(?![\w%]|\s*%|\s+(?:{_COUNTED}\b|{_CURRENCY}))",
    rf"\b(?:price|fee|deposit|retainer)s?\s{{0,8}}{_IS}\s{{0,8}}{_WORDS_OVER_19}\b(?![\s-]+(?:{_WORD}|{_SCALE}|percent|per\s+cent|{_COUNTED}|{_CURRENCY})\b)",
    rf"\btotal\s{{0,8}}(?:[:=]|is\b|comes\s+to\b)\s{{0,8}}(?:{_THOUSANDS}|\d{{4,}}){_BARE_END}",
    rf"(?<![\w.,])(?:{_THOUSANDS}|\d{{3,}})\s+(?:fixed|flat|all-in)\b(?!\s+(?!fee\b|price\b)[a-z])",
)
# A bare number is found with the word that makes it a price: "fee of 1,500".
_BARE_LEAD_RE = re.compile(rf"(?:{_PRICE_WORD}|total|deposits?|retainers?)\s{{0,8}}(?:(?:{_IS}|comes\s+to\b)\s{{0,8}})?(?=\d|{_WORDS_OVER_19})", re.IGNORECASE)
_MONEY_SIGN_RE = re.compile(rf"[$€£¥]|{_CURRENCY}|\b{_CODE}", re.IGNORECASE)
# "The API takes 500 per hour": without a currency, a number in such a sentence counts something.
_VOLUME_RE = re.compile(r"\b(?:throughput|volumes?|capacity|load\s+test(?:s|ing)?|traffic|processe?[sd]?|handles?|handled|requests?|records?|messages?|calls?|tickets?|events?|"
                        r"users?|transactions?|orders?|invoices?|emails?|rows?|tokens?|units?|parts?)\b", re.IGNORECASE)

# A clause that states our price: it goes whole.
_PRICE_CLAUSE_RE = _any(
    r"^\W*(?:the\s+)?(?:(?:fixed|flat|hourly|total|project|all-in|blended|billing)\s+)*(?:price|fee|rate|cost|total)\s*(?:is\b|[:=|])",
    r"\b(?:price|fee|rate|cost|total)\s+(?:is|will\s+be|would\s+be|comes)\b",
    r"\b(?:it|this|that|which|work|phase|milestone|job|module|project|engagement)\s+(?:will\s+|would\s+)?costs?\b",
    r"^\W*costs?\s+(?:(?:about|around|roughly|from|between|over|under|at\s+least|up\s+to)\s+)*(?=[$€£¥\d])",
    r"\b(?:billed|billable|priced|charged|costing|payable)\b",
    r"\bwe(?:['’]ll|\s+will|\s+would)?\s+(?:charge|bill|invoice)\b",
    r"\bcomes?\s+to\b",
)
# Words for our price inside a sentence about something else ("Build the portal for a fixed fee of ...").
_OUR_PRICE_RE = re.compile(
    r"\b(?:our|this|total|fixed|flat|hourly|daily|billing|blended|project|labou?r|all-in)\s+(?:(?:total|fixed|flat|hourly|project|estimated)\s+){0,4}"
    r"(?:price|fee|rate|cost|charge|quote|total|investment|budget)\b(?!\s+(?:list|book|table|file|schedule|code|cent(?:er|re)|limit|change|update)s?\b)",
    re.IGNORECASE)
_CLIENT_WORDS = (r"(?:backlog|pipeline|invoices?|orders?|transactions?|revenue|sales|turnover|inventory|portfolio|ledger|purchases?|receivables?|payables?|"
                 r"grants?|loans?|claims?|deals?|threshold|approvals?|expenses?|refunds?|spend|stock|savings)")
_OVER_RE = re.compile(r"(?:(?<!\bfor )\b(?:over|above|exceed(?:s|ing)?|(?:more|greater|higher)\s+than)|\bthreshold(?:\s+(?:of|is|at))?|[>≥]=?)\s*$", re.IGNORECASE)
_UP_TO_RE = re.compile(r"(?:\b(?:below|under|(?:less|lower)\s+than|at\s+least|at\s+most|up\s+to|between(?:\s+\S+\s+and)?|"
                       r"(?:limit|minimum|maximum|cap)(?:\s+(?:of|is|at))?)|[<≤]=?)\s*$", re.IGNORECASE)
_CLIENT_WORD_RE = re.compile(rf"\b{_CLIENT_WORDS}\b", re.IGNORECASE)
_CLIENT_DATA_RE = re.compile(
    rf"^(?:\s+|-)(?:(?:in|of|worth\s+of)\s+)?(?:(?:open|unpaid|annual|yearly|monthly|weekly|daily|overdue|old|new)\s+){{0,2}}{_CLIENT_WORDS}\b", re.IGNORECASE)
_BUDGET_OWNER = r"\b(?:your|their|the\s+client['’]?s?|client['’]s|stated|\w+['’]s)\s+(?:\w+\s+){0,2}"
_BUDGET_LEAD = (r"budget(?:\s+(?:(?:of|is|was|at|to|ceiling|cap|range|figure|stated)\b|for\s+(?:\w+\s+){1,3}(?:is|of)\b)){0,6}\s{0,8}[:(|]?\s{0,8}"
                r"(?:(?:about|around|roughly|up\s+to)\s+)?$")
_BUDGET_LEAD_RE, _CLIENT_BUDGET_RE = (re.compile(owner + _BUDGET_LEAD, re.IGNORECASE) for owner in (r"\b", _BUDGET_OWNER))
_BUDGET_BEFORE_RE, _BUDGET_AFTER_RE = re.compile(_BUDGET_OWNER + "$", re.IGNORECASE), re.compile(r"^\s+(?:\w+\s+){0,2}budget\b", re.IGNORECASE)

FREE_WORDING_RE = _any(
    r"\bfree[\s-]of[\s-]charge\b",
    r"\bfor\s+free\b",
    r"\b(?:is|are|be|comes?|completely|entirely)\s+(?:(?:also|all|completely|entirely|totally)\s+)?free\b(?!-|\s+(?:of|to|from|and\s+clear)\b)",
    r"\b(?:no|without(?:\s+an?)?|zero)\s+(?:additional\s+|extra\s+|further\s+)?charges?\b",
    # The app's own sentence (commercial.PRICES_NOT_SHOWN) says when a fee is due, not that there is none.
    r"\b(?:no|without(?:\s+an?)?|zero)\s+(?:additional\s+|extra\s+|further\s+)?fees?\b"
    r"(?!\s+(?:is\s+due\s+for\s+this\s+work\s+until\s+then|schedules?|structures?|tables?)\b)",
    r"\b(?:no|without|zero)\s+(?:additional\s+|extra\s+|further\s+)?cost\b(?!\s+(?:overruns?|data|cent(?:er|re)s?|codes?|estimates?|impact)\b)",
    r"\bcosts?\s+(?:(?:you|the\s+client)\s+)?nothing\b",
    r"\bcomplimentary\b", r"\bpro[\s-]bono\b", r"\bgratis\b", r"\bon\s+the\s+house\b",
)

_SENTENCE_END_RE = re.compile(r"(?<=[.!?;])(?<!approx\.)(?<!est\.)(?<!incl\.)(?<!ca\.)(?<!i\.e\.)(?<!e\.g\.)\s+|\n+", re.IGNORECASE)
_LINE_OR_SENTENCE_RE = re.compile(r"[.!?](?:\s|$)|\n")
_CLAUSE_RE = re.compile(r"(,\s{1,8}|\s{1,8}[–—-]{1,8}\s{1,8})")
_BRACKETS_RE = re.compile(r"\s{0,8}(?:\([^()]*\)|\[[^\[\]]*\])")
# The words that lead into an amount at the end of a phrase ("..., about", "for a fixed fee of"), and the ones after it.
_LEAD_RE = re.compile(
    r"(?:[\s,;:|(\[–—-]|\b(?:for|at|about|around|roughly|approx(?:\.|imately)?|est(?:\.|imated)?|an?|the|our|of|is|to|and|or|plus|up|over|under|less|minus|through|thru|i\.e\.|e\.g\.|more|"
    r"than|between|fixed|flat|hourly|total|all-in|only|just|from|price[ds]?|fees?|rates?|costs?|costing|billed|budget|quote[ds]?|US)(?!\w))*$", re.IGNORECASE)
_HOW = r"(?:monthly|weekly|yearly|annually|hourly|pcm|net|gross|or\s+so|and\s+up|plus\s+(?:tax|vat))"
_TAIL_RE = re.compile(
    rf"(?:[\s,]*(?:\b(?:more|extra|each|fixed|flat|total|all-in|in\s+total|fee|price|only|{_CODE}|dollars|{_HOW}|(?:per|an?)\s+(?:calendar\s+)?(?:hour|hr|day|week|month|quarter|year|site|user))\b"
    r"|/\s?(?:hour|hr|h|day|week|wk|month|mo)\b|[)\]]))*", re.IGNORECASE)

# How far the words beside an amount reach. Everything that looks around an amount looks no further, so the time a text
# takes grows with its length only.
_NEAR = 300
_NAMES = (r"(?:(?:price|fee|retainer|deposit|(?:down\s+)?payment|instal?lment|subscription|surcharge|rate)s?|cost|charge|quote|estimate|total|investment)")
_KIND = (r"(?:the|an?|own|flat|fixed|recurring|agreed|same|monthly|annual|yearly|one-time|set-?up|licen[cs]e|hosting|service|support|subscription|usage|"
         r"processing|transaction|current|standard|list)")
# A price between others: "the vendor's monthly fee", "members pay a monthly fee".
_THEIRS = (r"\b(?:(?:vendor|provider|supplier|carrier|manufacturer|third[\s-]party)(?:['’]s|s['’])?|(?:customer|member|user|tenant|subscriber|patient|student|employee)(?:['’]s|s['’])"
           r"|(?:vendor|provider|supplier|carrier|manufacturer|customer|member|user|tenant|subscriber|patient|student|employee)s?\s+(?:pays?|charges?|(?:is|are)\s+(?:billed|charged)))"
           rf"\s+(?:{_KIND}\s+){{0,4}}")
_THEIR_PRICE_RE = re.compile(rf"{_THEIRS}{_NAMES}\b", re.IGNORECASE)
# The name of a price right before its amount: "the monthly fee of about ", "the deposit (".
_NAMED_RE = re.compile(
    rf"(?P<theirs>{_THEIRS})?\b(?P<name>{_NAMES})\b(?P<link>\s{{0,3}}[,(:]\s{{0,3}}|\s{{1,3}}(?:of|at)\s{{1,3}})"
    r"(?:(?:just|only|about|around|roughly|approximately|approx\.?|est\.?|some|nearly|almost|up\s+to|from|between)\s{1,3}){0,3}[~≈]?\s?$", re.IGNORECASE)
_MONTHLY_BEFORE_RE = re.compile(rf"\bmonthly\s+(?:{_KIND}\s+){{0,3}}$", re.IGNORECASE)
# What belongs to an amount after it, and what shows that a part of the figure still follows ("-2,000", "to $1,200", "k").
_UNIT_RE = re.compile(
    rf"(?:\s{{0,3}}(?:{_CODE}|dollars)\b)?(?P<unit>\s{{0,3}}(?:/\s?|\b(?:per|an?|each|every)\s+)(?:calendar\s+)?(?P<period>hour|hr|h|day|week|wk|mo(?:nth)?|quarter|year|yr|site|user)\b)?"
    rf"(?:\s{{1,3}}(?:flat|fixed|in\s+total|all-in|only|each|more|extra|(?P<how>{_HOW}))\b)?", re.IGNORECASE)
_REST_RE = re.compile(
    rf"[^\s,.;:!?)\]|]|[.,:]\S|,?\s+(?:[^\w\s\"“'‘–—-]|[–—-]+\s*[^\w\s]|(?:[–—-]+\s*)?(?:(?:to|or|and|plus|minus|less|through|thru|up\s+to|by|times)\s+)?(?:(?:about|around|another|an?)\s+)?"
    rf"(?:\d|[$€£¥]|(?:US|{_WORD}|{_SCALE}|k|m|mm|bn|x|{_CODE}|{_HOW}|dollars?|euros?|pounds?|cents?|percent|less|minus|through|thru|times|i\.e|e\.g|that\s+is)\b))", re.IGNORECASE)
_FOR_OR_AT_RE = re.compile(r"\b(?:for|at)\s{1,3}(?:(?:about|around|roughly|approximately|approx\.?|est\.?|some|nearly|almost|only|just|up\s+to|from|between)\s{1,3}){0,2}[~≈]?\s?$", re.IGNORECASE)
# Words for our price beside an amount that no rule could cut out.
_PRICE_TALK_RE = re.compile(
    r"\b(?:(?:price|fee|retainer|deposit|down\s+payment|instal?lment|subscription|surcharge)s?|(?:the|an?|our|your|this|one|monthly|hourly|daily|yearly|annual|total)\s+"
    r"(?:rate|cost|charge|quote|estimate|total|payment|investment)|you(?:['’]ll|\s+will|\s+would)?\s+pay)\b", re.IGNORECASE)

_FEE_KIND = r"(?:(?:flat|fixed|recurring|agreed|same|service|support|subscription)\s+){0,4}"
_FEE_NAME = rf"{_FEE_KIND}monthly\s+{_FEE_KIND}(?:fee|price|rate|charge|retainer|subscription(?!\s+(?:to|for)\b))"
_A_MONTH = r"(?:/\s?|\b(?:per|an?|each|every)\s+)mo(?:nth)?\b"
# The fee of a plan that is charged by the month, with how long it runs; its amount is cut first.
_MONTHLY_FEE_RE = re.compile(
    rf"(?:\b(?:the|an?|one|our|your|this)\s+)?\b(?:{_FEE_NAME}\b|{_FEE_KIND}(?:fee|price|retainer)\s+{_A_MONTH})(?:\s+for\s+(?:the\s+)?[\w-]+\s+months\b)?", re.IGNORECASE)
_THE_PRICE = "the price"
_FOR_THE_PRICE_RE = re.compile(rf",?\s{{1,3}}(?:for|at)\s{{1,3}}{_THE_PRICE}(?=\W{{0,8}}$)", re.IGNORECASE)
# A clause that says nothing but how the work is paid: "billed as part of the price".
_ONLY_PAID_RE = re.compile(
    rf"^\W*(?:(?:and|all|both|this|it|work|we|you|pay|charge|is|are|covered|included|billed|charged|invoiced|priced|paid|as|part|of|by|in|within|under|for|at)\s+)*"
    rf"{_THE_PRICE}\W*$", re.IGNORECASE)


def _around(text: str, start: int, end: int) -> tuple[str, str]:
    """The rest of the sentence or table row before and after text[start:end]. A decimal point ends nothing."""
    low, high = max(0, start - _NEAR), min(len(text), end + _NEAR)
    before = list(_LINE_OR_SENTENCE_RE.finditer(text, low, start))
    after = _LINE_OR_SENTENCE_RE.search(text, end, high)
    return text[before[-1].end() if before else low:start], text[end:after.start() if after else high]


def _states_our_price(sentence: str) -> bool:
    return bool(_PRICE_CLAUSE_RE.search(sentence) or _OUR_PRICE_RE.search(sentence))


def amount_number(amount: str) -> float | None:
    """The number an amount states: "$4,000" is 4000, "$4k" and "USD 4 thousand" too. None when it states no single one."""
    digits = re.sub(r"[^\d.]", "", amount).strip(".")
    if not digits or digits.count(".") > 1:
        return None
    unit = re.search(r"(?i)\d\s*(k|thousand|m|million)\b", amount)
    return round(float(digits) * ({"k": 1000, "t": 1000, "m": 1_000_000}[unit[1][0].lower()] if unit else 1), 2)


def amounts(text: str) -> list[tuple[int, int]]:
    """Every amount of money in the text, as (start, end)."""
    found = []
    for match in AMOUNT_RE.finditer(text):
        if not _MONEY_SIGN_RE.search(match.group(0)):
            sentence = match.group(0).join(_around(text, *match.span()))
            if _VOLUME_RE.search(sentence) and not _states_our_price(sentence):
                continue
        found.append(match.span())
    return found


def is_client_budget(text: str, start: int, end: int, *, known: bool = False) -> bool:
    """Whether the words beside the amount call it the client's budget ("Your budget of $55,000"). `known`: it equals the
    budget the client gave, so "the $55,000 budget" is enough."""
    before, after = _around(text, start, end)
    if _BUDGET_BEFORE_RE.search(before) and _BUDGET_AFTER_RE.search(after) or _CLIENT_BUDGET_RE.search(before):
        return True
    return (known and not _states_our_price(before + text[start:end] + after)
            and bool(_BUDGET_LEAD_RE.search(before) or _BUDGET_AFTER_RE.search(after)))


def _is_client_amount(text: str, start: int, end: int) -> bool:
    """Whether the words beside the amount make it the client's own: their budget, a threshold or their data."""
    if is_client_budget(text, start, end):
        return True
    before, after = _around(text, start, end)
    theirs = (_OVER_RE.search(before) or _CLIENT_DATA_RE.search(after)
              or (_UP_TO_RE.search(before) and _CLIENT_WORD_RE.search(before)))
    return bool(theirs) and not _states_our_price(before + text[start:end] + after)


def our_amounts(text: str) -> list[tuple[int, int]]:
    """The amounts that may be our price: all but the ones that read as the client's own."""
    return [span for span in amounts(text) if not _is_client_amount(text, *span)]


def _tidy(text: str) -> str:
    text = re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"[ \t]{2,}", " ", text)).strip()
    return re.sub(r",(?: ?,)+", ",", text)


def _without_brackets(text: str) -> str:
    """The text without the brackets that state our price: "(about $3,600)"."""
    return _BRACKETS_RE.sub(lambda match: "" if our_amounts(match.group(0).strip(" ()[]")) else match.group(0), text)


def _named(text: str, start: int) -> tuple[re.Match[str], int, bool] | None:
    """The name of the price right before the amount at `start`, where that name ends, and whether it is a monthly one."""
    low = max(0, start - _NEAR)
    match = _NAMED_RE.search(text, low, start)
    if match is None:
        return None
    return match, match.end("name"), bool(_MONTHLY_BEFORE_RE.search(text, low, match.start("name")))


def _without_ending(text: str, *, ours: bool = True) -> str:
    """The text without the phrase at its end that states our price: ", about $4,000 more", "for a fixed fee of $3,600".
    "" when only a part of an amount that is `ours` could be cut."""
    for start, end in reversed(our_amounts(text)):
        if end > len(text):  # cut with the one after it
            continue
        after = _TAIL_RE.match(text, end).end()
        rest = text[after:]
        if rest.strip(" .;,!"):
            if ours and _REST_RE.match(text, after) and _FOR_OR_AT_RE.search(text, max(0, start - _NEAR), start):
                return ""  # "for $900 to $1,200": no cut takes all of it
            break
        named, low = _named(text, start), max(0, start - _NEAR)
        # "Covered by the monthly fee of $900" keeps its fee.
        kept = text[:named[1] if named and named[2] else _LEAD_RE.search(text, low, start).start()]
        text = kept + (rest.strip(" ,") if kept else "")
    return text


def _without_named_amounts(text: str, figures: Collection[float] | None = None, *, monthly: bool = False) -> str:
    """The text without the amounts that follow the name of our price: "The monthly fee of $900 covers restores" says what
    the fee pays for. "" when a part of a figure would be left, as in "$900 to $1,200". With `figures` only those are cut;
    with `monthly` only a fee by the month, and one that is so by its unit alone ("a fee of $900 a month") keeps the unit."""
    pieces, at = [], 0
    for start, end in our_amounts(text):
        if bare := _BARE_LEAD_RE.match(text, start, end):
            start = bare.end()
        named = _named(text, start)
        if named is None or named[0]["theirs"] or named[1] < at or (figures is not None and not _is_one_of(text[start:end], figures)):
            continue
        unit = _UNIT_RE.match(text, end)
        by_unit = monthly and not named[2]
        if by_unit and not ((unit["period"] or "").lower().startswith("mo") or (unit["how"] or "").lower() in ("monthly", "pcm")):
            continue
        after, link = unit.end(), named[0]["link"].strip()
        if link in (",", "("):  # "the fee, $900, covers", "the fee ($900) covers"
            closing = re.compile(r"\s{0,3}" + (r"\)" if link == "(" else ",")).match(text, after)
            if closing is None:
                return ""
            after = closing.end()
        if _REST_RE.match(text, after):
            return ""
        pieces += [text[at:named[1]], " a month" if by_unit else ""]
        at = after
    return "".join([*pieces, text[at:]])


def _cut_sentence(sentence: str, figures: Collection[float] | None = None, *, named: bool = True) -> str:
    """The sentence without our price in it; "" when it says nothing else or a part of the price would be left, and unchanged
    when nothing says whose the amount is. Without `named`, an amount beside the name of a price is left too."""
    if not our_amounts(sentence):
        return sentence
    parts = _CLAUSE_RE.split(_without_brackets(sentence))  # clause, separator, clause, ...
    pieces = [parts[0]]
    for separator, clause in zip(parts[1::2], parts[2::2]):
        if our_amounts(clause) and _PRICE_CLAUSE_RE.search(clause):
            pieces.append(clause[len(clause.rstrip(".;!?")):])
        else:
            pieces += [separator, clause]
    shorter = "".join(pieces)
    if not _PRICE_CLAUSE_RE.search(shorter):
        shorter = _without_ending(shorter, ours=named)
    if named:
        shorter = _without_named_amounts(shorter, figures)
    if left := our_amounts(shorter):
        if _states_our_price(shorter):
            return ""
        if not named or figures is not None:
            return sentence
        ours = [name for start, _ in left if not ((name := _named(shorter, start)) and name[0]["theirs"])]
        if ours and _PRICE_TALK_RE.search(shorter) and (any(ours) or not _THEIR_PRICE_RE.search(shorter)):
            return ""
        return sentence if len(left) == len(our_amounts(sentence)) else _tidy(shorter)
    return _tidy(shorter) if re.search(r"\w", shorter) else ""


def without_prices(text: str, *, keep_something: bool = False) -> str:
    """Text that prints in or beside a Pricing that shows no price, without what it says of our price.

    A phrase that states an amount is cut from its sentence; a sentence about our price goes whole. The client's own
    amounts stay, and so do the price of someone else and an amount nothing explains, always whole: the export check asks
    the owner about them. With keep_something,
    text that says nothing but a price is returned as it is, for the same check."""
    if not our_amounts(text):
        return text
    kept = [cut for sentence in _SENTENCE_END_RE.split(text) if (cut := _cut_sentence(sentence).strip())]
    return " ".join(kept) if kept or not keep_something else text


_SCALES = {"k": 1e3, "thousand": 1e3, "hundred": 100, "m": 1e6, "mm": 1e6, "million": 1e6, "bn": 1e9, "billion": 1e9}
_VALUES = {**{word: value for value, word in enumerate(_UNITS.split(), 1)}, **{word: 10 * value for value, word in enumerate(_TENS.split(), 2)}, "half": .5}
_FIGURE_RE = re.compile(rf"({_SPACED}|{_DIGITS})(?:\s?({'|'.join(_SCALES)})\b)?", re.IGNORECASE)


def _values(amount: str) -> list[float]:
    """The numbers an amount states, in digits or in words; both ends of a range."""
    if found := _FIGURE_RE.findall(amount):
        return [float(re.sub(r"[^\d.]", "", number)) * _SCALES.get(scale.lower(), 1) for number, scale in found]
    values = []
    for part in re.split(r"\b(?:to|or)\b", amount.lower()):
        total = group = 0
        for word in re.findall(r"[a-z]+", part):
            if word == "hundred":
                group = (group or 1) * 100
            elif word in _SCALES:
                total, group = total + (group or 1) * _SCALES[word], 0
            else:
                group += _VALUES.get(word, 0)
        values.append(total + group)
    return values


def _is_one_of(amount: str, figures: Collection[float]) -> bool:
    """Whether the amount states one of `figures`, give or take the rounding of "$18k"."""
    return any(abs(value - figure) <= 0.02 * figure for value in _values(amount) for figure in figures)


def _states_one_of(text: str, figures: Collection[float]) -> bool:
    return any(_is_one_of(text[start:end], figures) for start, end in our_amounts(text))


def without_stale_prices(text: str, figures: Collection[float]) -> str:
    """Text written for a price that no longer holds, without what it says of that price: `figures` are its rate, totals
    and estimates. A sentence that still states one of them goes whole, and so does the stump of a cut one ("Estimate
    assumes."). Other amounts stay, such as a cost the client pays to someone else."""
    sentences = [sentence.strip() for sentence in _SENTENCE_END_RE.split(text)]
    kept = []
    for sentence in sentences:
        cut = _cut_sentence(sentence, figures, named=_states_one_of(sentence, figures)).strip()
        stump = cut != sentence and cut.endswith((".", "!", "?", ";")) and len(cut.split()) < 4
        if cut and not stump and not _states_one_of(cut, figures):
            kept.append(cut)
    return text if kept == [sentence for sentence in sentences if sentence] else re.sub(r";$", ".", " ".join(kept))


def name_without_price(name: str, fallback: str) -> str:
    """A milestone or task name without our price in it; `fallback` when nothing else is left."""
    if not our_amounts(name):
        return name
    shorter = _without_ending(_without_brackets(name))
    pieces, at = [], 0
    for start, end in our_amounts(shorter):
        after = _TAIL_RE.match(shorter, end).end()
        if _REST_RE.match(shorter, after):  # a part of the figure would be left
            return fallback
        pieces.append(shorter[at:start])
        at = after
    shorter = _tidy("".join([*pieces, shorter[at:]])).strip(" ,;:|–—-")
    return shorter if re.search(r"\w", shorter) else fallback


def _names_monthly_fee(text: str, figures: Collection[float]) -> bool:
    if re.search(r"month|\bpcm\b", text, re.IGNORECASE) is None:
        return False
    if _states_one_of(text, figures):
        return True
    unpriced = _without_named_amounts(text, monthly=True)
    return (not unpriced or bool(_MONTHLY_FEE_RE.search(unpriced))) and not _THEIR_PRICE_RE.search(text)


def _the_price(match: re.Match[str]) -> str:
    before = match.string[:match.start()]
    if re.search(r"(?:['’]s?|\b(?:their|its|any|each|every))\s+$", before):
        return "price"
    return _THE_PRICE


def _capital(text: str, like: str) -> str:
    """The text with a capital at its start when `like` has one: what stood before it may be cut."""
    return text[:1].upper() + text[1:] if like[:1].isupper() else text


def without_monthly_fee(text: str, figures: Collection[float]) -> str:
    """Text of a plan that is no longer charged by the month, without its monthly fee: `figures` holds that fee, when it is
    known. What the fee paid for stays ("The price covers backups."); a clause or sentence that says no more than how the
    work is paid goes. A fee between others stays, such as the one a vendor charges."""
    sentences = [sentence.strip() for sentence in _SENTENCE_END_RE.split(text)]
    kept = []
    for sentence in sentences:
        if _names_monthly_fee(sentence, figures):
            said, end = sentence.rstrip(".;!?"), sentence[len(sentence.rstrip(".;!?")):]
            unpriced = _without_named_amounts(said, monthly=True)
            parts = _CLAUSE_RE.split(_MONTHLY_FEE_RE.sub(_the_price, unpriced))
            clauses = [(separator, _FOR_THE_PRICE_RE.sub("", clause)) for separator, clause in [("", parts[0]), *zip(parts[1::2], parts[2::2])]
                       if not _ONLY_PAID_RE.match(clause)]
            left = "".join(separator + clause for separator, clause in clauses).strip(" ,–—-")
            left = left and left + end
            # "The price is $900", or a second amount of the fee: it no longer holds.
            if our_amounts(left) and (unpriced != said or _PRICE_CLAUSE_RE.search(left)):
                left = ""
            sentence = _capital(without_stale_prices(left, figures) if _states_one_of(left, figures) else left, said)
        if sentence:
            kept.append(sentence)
    return text if kept == [sentence for sentence in sentences if sentence] else re.sub(r";$", ".", " ".join(kept))


def name_without_monthly_fee(name: str, fallback: str, figures: Collection[float]) -> str:
    """A name in such a plan without the monthly fee; `fallback` when nothing else is left."""
    if not _names_monthly_fee(name, figures):
        return name
    shorter = re.sub(r"\(\s*\)|\[\s*\]", "", _MONTHLY_FEE_RE.sub("", name_without_price(name, fallback)))
    shorter = _tidy(shorter).strip(" ,;:|–—-")
    return _capital(shorter, name) if re.search(r"\w", shorter) else fallback
