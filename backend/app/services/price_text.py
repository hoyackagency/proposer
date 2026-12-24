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
_WORDS = rf"(?:an?\s+|half\s+a\s+)?(?:{_WORD}|{_SCALE})(?:[\s-]+(?:and\s+)?(?:{_WORD}|{_SCALE}))*"
_WORDS_OVER_19 = rf"(?:(?:an?\s+|{_UNIT}\s+)?{_SCALE}|{_TEN})(?:[\s-]+(?:and\s+)?(?:{_WORD}|{_SCALE}))*"
_DIGITS = r"\d[\d,]*(?:\.\d+)?"
_THOUSANDS = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?"
_NUMBER = rf"(?:{_DIGITS}(?:\s?(?:k|m|mm|bn|{_SCALE})\b)?|{_WORDS}\b)"
_RANGE = rf"(?:[-–—]{_DIGITS}(?:\s?k\b)?|\s+to\s+{_THOUSANDS})?"  # "$3,000-5,000"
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
    rf"[$€£¥]\s?{_NUMBER}{_RANGE}",
    rf"\b{_CODE}\s?{_DIGITS}(?:\s?(?:k|m|mm|bn|{_SCALE})\b)?{_RANGE}",
    rf"(?<![\w.,]){_NUMBER}[\s-]?(?:{_CURRENCY}|[€£])",
    rf"(?<![\w.,])(?:\d[\d,]+(?:\.\d+)?|{_WORDS_OVER_19}){_PER_HOUR}",
    rf"(?<![\w.,])(?!(?-i:[48]K\b)){_DIGITS}\s?k\b(?!\s*(?:to|and|or|-|–)\s*\d){_BARE_END}",
    rf"{_PRICE_WORD}\s*{_IS}?\s*{_BARE}",
    # A table row whose label is a price; a scope that ends in "cost" has its hours in the next cell.
    rf"(?:^|\|)[ \t]*(?:(?:fixed|flat|hourly|total|project|all-in|blended|billing|estimated)\s+)*(?:price|fee|rate|cost|charge)s?(?:\s+per\s+hour)?"
    rf"[ \t]*\|[ \t]*{_DIGITS}(?=[ \t]*(?:\||$))",
    rf"(?:^|\|)[ \t]*total[ \t]*\|[ \t]*{_THOUSANDS}(?=[ \t]*(?:\||$))",
    rf"\b(?:price|fee|cost|charge)s?\s*{_IS}\s*{_THOUSANDS}(?![\w%]|\s*%|\s+(?:{_COUNTED}\b|{_CURRENCY}))",
    rf"\btotal\s*(?:[:=]|is\b|comes\s+to\b)\s*(?:{_THOUSANDS}|\d{{4,}}){_BARE_END}",
    rf"(?<![\w.,])(?:{_THOUSANDS}|\d{{3,}})\s+(?:fixed|flat|all-in)\b(?!\s+(?!fee\b|price\b)[a-z])",
)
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
    r"\b(?:our|this|total|fixed|flat|hourly|daily|billing|blended|project|labou?r|all-in)\s+(?:(?:total|fixed|flat|hourly|project|estimated)\s+)*"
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
_BUDGET_LEAD = (r"budget(?:\s+(?:(?:of|is|was|at|to|ceiling|cap|range|figure|stated)\b|for\s+(?:\w+\s+){1,3}(?:is|of)\b))*\s*[:(|]?\s*"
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

_SENTENCE_END_RE = re.compile(r"(?<=[.!?;])(?<!approx\.)(?<!est\.)(?<!incl\.)(?<!ca\.)\s+|\n+", re.IGNORECASE)
_LINE_OR_SENTENCE_RE = re.compile(r"[.!?](?:\s|$)|\n")
_CLAUSE_RE = re.compile(r"(,\s+|\s+[–—-]+\s+)")
_BRACKETS_RE = re.compile(r"\s*(?:\([^()]*\)|\[[^\[\]]*\])")
# The words that lead into an amount at the end of a phrase ("..., about", "for a fixed fee of"), and the ones after it.
_LEAD_RE = re.compile(
    r"(?:[\s,;:|(\[–—-]|\b(?:for|at|about|around|roughly|approx(?:\.|imately)?|est(?:\.|imated)?|an?|the|our|of|is|to|and|or|plus|up|over|under|less|more|"
    r"than|between|fixed|flat|hourly|total|all-in|only|just|from|price[ds]?|fees?|rates?|costs?|costing|billed|budget|quote[ds]?)(?!\w))*$", re.IGNORECASE)
_TAIL_RE = re.compile(
    r"(?:[\s,]*(?:\b(?:more|extra|each|fixed|flat|total|all-in|in\s+total|fee|price|only|(?:per|an?)\s+(?:hour|hr|day|week|month|site|user))\b"
    r"|/\s?(?:hour|hr|h|day|week|wk|month|mo)\b|[)\]]))*", re.IGNORECASE)

_FEE_KIND = r"(?:(?:flat|fixed|recurring|agreed|same|service|support|subscription)\s+)*"
_FEE_NAME = rf"{_FEE_KIND}monthly\s+{_FEE_KIND}(?:fee|price|rate|charge|retainer|subscription(?!\s+(?:to|for)\b))"
_MONTHLY_FEE_BEFORE_RE = re.compile(rf"\b({_FEE_NAME})\s*(?:of|at|:|\()?\s*$", re.IGNORECASE)
_A_MONTH = r"(?:/\s?|\b(?:per|an?|each|every)\s+)mo(?:nth)?\b"
_FEE_FIGURE = r"[$€£¥]\s?\d(?:[\d,]*\d)?(?:\.\d+)?"
_FEE_WITH_AMOUNT_RE = re.compile(rf"\b({_FEE_NAME})\s*(?:(?:of|at)\s+|\()?{_FEE_FIGURE}(?:\s*{_A_MONTH})?\)?", re.IGNORECASE)
# The fee of a plan that is charged by the month, with its amount and how long it runs.
_MONTHLY_FEE_RE = re.compile(
    rf"(?:\b(?:the|an?|one|our|your|this)\s+)?\b(?:{_FEE_NAME}\b(?:\s*(?:(?:of|at)\s+|\()?{_FEE_FIGURE}(?:\s*{_A_MONTH})?\)?)?"
    rf"|{_FEE_KIND}(?:fee|price|retainer)\s+(?:of\s+{_FEE_FIGURE}\s*)?{_A_MONTH})(?:\s+for\s+(?:the\s+)?[\w-]+\s+months\b)?", re.IGNORECASE)
# A fee between others: "the vendor's monthly fee", "members pay a monthly fee".
_THEIR_FEE_RE = re.compile(
    r"\b(?:vendor|provider|supplier|carrier|customer|member|user|tenant|subscriber|patient|student|employee)"
    r"(?:['’]s|s['’])?s?\s+(?:own\s+|flat\s+)?(?:monthly|pays?|charges?|are\s+(?:billed|charged))\b", re.IGNORECASE)
_THE_PRICE = "the price"
_FOR_THE_PRICE_RE = re.compile(rf",?\s+(?:for|at)\s+{_THE_PRICE}(?=\W*$)", re.IGNORECASE)
# A clause that says nothing but how the work is paid: "billed as part of the price".
_ONLY_PAID_RE = re.compile(
    rf"^\W*(?:(?:and|all|both|this|it|work|we|you|pay|charge|is|are|covered|included|billed|charged|invoiced|priced|paid|as|part|of|by|in|within|under|for|at)\s+)*"
    rf"{_THE_PRICE}\W*$", re.IGNORECASE)


def _around(text: str, start: int, end: int) -> tuple[str, str]:
    """The rest of the sentence or table row before and after text[start:end]. A decimal point ends nothing."""
    before = list(_LINE_OR_SENTENCE_RE.finditer(text, 0, start))
    after = _LINE_OR_SENTENCE_RE.search(text, end)
    return text[before[-1].end() if before else 0:start], text[end:after.start() if after else len(text)]


def _states_our_price(sentence: str) -> bool:
    return bool(_PRICE_CLAUSE_RE.search(sentence) or _OUR_PRICE_RE.search(sentence))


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
    if _states_our_price(before + text[start:end] + after):
        return False
    return bool(_OVER_RE.search(before) or _CLIENT_DATA_RE.search(after)
                or (_UP_TO_RE.search(before) and _CLIENT_WORD_RE.search(before)))


def our_amounts(text: str) -> list[tuple[int, int]]:
    """The amounts that may be our price: all but the ones that read as the client's own."""
    return [span for span in amounts(text) if not _is_client_amount(text, *span)]


def _tidy(text: str) -> str:
    return re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"[ \t]{2,}", " ", text)).strip()


def _without_brackets(text: str) -> str:
    """The text without the brackets that state our price: "(about $3,600)"."""
    for match in reversed(list(_BRACKETS_RE.finditer(text))):
        if our_amounts(match.group(0).strip(" ()[]")):
            text = text[:match.start()] + text[match.end():]
    return text


def _without_ending(text: str) -> str:
    """The text without the phrase at its end that states our price: ", about $4,000 more", "for a fixed fee of $3,600"."""
    while spans := our_amounts(text):
        start, end = spans[-1]
        rest = text[_TAIL_RE.match(text, end).end():]
        if rest.strip(" .;,!"):
            break
        named = _MONTHLY_FEE_BEFORE_RE.search(text, 0, start)  # "covered by the monthly fee of $900" keeps its fee
        kept = text[:named.end(1) if named else _LEAD_RE.search(text, 0, start).start()]
        text = kept + (rest.strip(" ,") if kept else "")
    return text


def _without_fee_amount(sentence: str) -> str:
    """"The monthly fee of $900 covers restores" without the amount: what our fee pays for is no price."""
    return sentence if _THEIR_FEE_RE.search(sentence) else _FEE_WITH_AMOUNT_RE.sub(r"\1", sentence)


def _cut_sentence(sentence: str) -> str:
    """The sentence without our price in it; "" when it says nothing else, and unchanged when nothing says whose the amount is."""
    if not our_amounts(sentence):
        return sentence
    parts = _CLAUSE_RE.split(_without_brackets(sentence))  # clause, separator, clause, ...
    shorter = parts[0]
    for separator, clause in zip(parts[1::2], parts[2::2]):
        if our_amounts(clause) and _PRICE_CLAUSE_RE.search(clause):
            shorter += clause[len(clause.rstrip(".;!?")):]
        else:
            shorter += separator + clause
    if not _PRICE_CLAUSE_RE.search(shorter):
        shorter = _without_ending(shorter)
    if our_amounts(shorter):
        return "" if _states_our_price(shorter) else sentence
    return _tidy(shorter) if re.search(r"\w", shorter) else ""


def without_prices(text: str, *, keep_something: bool = False) -> str:
    """Text that prints in or beside a Pricing that shows no price, without what it says of our price.

    A phrase that states an amount is cut from its sentence; a sentence about our price goes whole. The client's own
    amounts stay, and so does an amount nothing explains: the export check asks the owner about it. With keep_something,
    text that says nothing but a price is returned as it is, for the same check."""
    if not our_amounts(text):
        return text
    kept = [cut for sentence in _SENTENCE_END_RE.split(text) if (cut := _cut_sentence(_without_fee_amount(sentence)).strip())]
    return " ".join(kept) if kept or not keep_something else text


def _states_one_of(text: str, figures: Collection[float]) -> bool:
    """Whether one of our amounts in the text is one of `figures`, give or take the rounding of "$18k"."""
    said = [float(number.replace(",", "")) * (1000 if thousands else 1)
            for start, end in our_amounts(text)
            for number, thousands in re.findall(rf"({_DIGITS})\s?(k\b|thousand\b)?", text[start:end], re.IGNORECASE)]
    return any(abs(value - figure) <= 0.02 * figure for value in said for figure in figures)


def without_stale_prices(text: str, figures: Collection[float]) -> str:
    """Text written for a price that no longer holds, without what it says of that price: `figures` are its rate, totals
    and estimates. A sentence that still states one of them goes whole, and so does the stump of a cut one ("Estimate
    assumes."). Other amounts stay, such as a cost the client pays to someone else."""
    sentences = [sentence.strip() for sentence in _SENTENCE_END_RE.split(text)]
    kept = []
    for sentence in sentences:
        cut = _cut_sentence(_without_fee_amount(sentence) if _states_one_of(sentence, figures) else sentence).strip()
        stump = cut != sentence and cut.endswith((".", "!", "?", ";")) and len(cut.split()) < 4
        if cut and not stump and not _states_one_of(cut, figures):
            kept.append(cut)
    return text if kept == [sentence for sentence in sentences if sentence] else re.sub(r";$", ".", " ".join(kept))


def name_without_price(name: str, fallback: str) -> str:
    """A milestone or task name without our price in it; `fallback` when nothing else is left."""
    if not our_amounts(name):
        return name
    shorter = _without_ending(_without_brackets(name))
    for start, end in reversed(our_amounts(shorter)):
        shorter = shorter[:start] + shorter[_TAIL_RE.match(shorter, end).end():]
    shorter = _tidy(shorter).strip(" ,;:|–—-")
    return shorter if re.search(r"\w", shorter) else fallback


def _names_monthly_fee(text: str, figures: Collection[float]) -> bool:
    ours = "month" in text.lower() and _states_one_of(text, figures)
    return ours or (bool(_MONTHLY_FEE_RE.search(text)) and not _THEIR_FEE_RE.search(text))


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
            parts = _CLAUSE_RE.split(_MONTHLY_FEE_RE.sub(_the_price, said))
            clauses = [(separator, _FOR_THE_PRICE_RE.sub("", clause)) for separator, clause in [("", parts[0]), *zip(parts[1::2], parts[2::2])]
                       if not _ONLY_PAID_RE.match(clause)]
            left = "".join(separator + clause for separator, clause in clauses).strip(" ,–—-")
            left = left and left + end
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
