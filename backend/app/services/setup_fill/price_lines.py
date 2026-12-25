"""The prices of a plain list, "Wall mount for a screen: $120", one to a line. By code only.

The assistant finds the services of such a list and often leaves out their prices, because nothing says what a price is
for. The line does: here the price goes to the service that the line names, and never makes a service of its own: the
line can name a client, a person or a sum. It waits for a yes there like every price, and the page asks one question for
the whole list (price_lists.py). A price that finds no place, or is not read whole, is named on its source.

An hourly rate is what a source gives by the hour, and nothing else. The assistant reads "$85 per user per month" as a rate
of 85 often enough: here such a price goes to the prices of its service, with the unit and the period in the source's own
words, and where the source names no unit the row says so (`by_the_hour`)."""
import logging
import math
import re
import unicodedata

from app.schemas.setup_fill import Finding
from app.services.estimates import listed
from app.services.setup_fill import diff, grounding, screen

LOG = logging.getLogger(__name__)
SERVICES, RATE = "services.offerings", "services.commercial.default_billing_rate"
_WIDE = 250  # characters. A longer line is no line of a list.
_NAME = 120
_DIGITS = 12
_MONEY = rf"(?:(?:US|CA|AU|NZ|HK|S)?[{screen._SIGNS}]\s?|\b{screen._CODES}\s?)"
_AFTER = rf"\s?(?:[{screen._SIGNS}]|(?:{screen._CODES}|dollars|euros|pounds)\b)"
_AMOUNT = re.compile(rf"{_MONEY}(?P<a>\d[\d.,]*)(?P<k>k\b)?|(?<![\w.,])(?P<b>\d[\d.,]*){_AFTER}", re.IGNORECASE)
# What goes on after an amount and makes it another one: $2m, $1 250, $2 million.
_GOES_ON = re.compile(r"[^\W_]|\s?(?:\d|(?:m|mio|mn|million|bn|billion|thousand|k)\b)", re.IGNORECASE)
_BULLET = re.compile(r"(?:[-*\u2022\u00b7\u2013]\s+|\(?\d{1,3}[.)]\s+)")
_ABOUT = re.compile(r"\b(?:from|about|only|just|starting at|up to|approx\.?|ca\.?)$|~$", re.IGNORECASE)
_BETWEEN = re.compile(r"(?::|\.{2,}|=|\s-|[\u2013\u2014|])\s?$|\t$")
_HOUR = re.compile(r"\s?(?:/|per\s|an?\s|each\s)\s?(?:hour|hr|h)\b|\s?hourly\b", re.IGNORECASE)
_BY_THE_HOUR = re.compile(r"(?:/|\bper\b|\beach\b)\s*(?:hour|hr|h)\b|\bhourly\b", re.IGNORECASE)
# After an amount with nothing between it and the name, only a unit may follow, and its period: per user per month. The
# line is a sentence otherwise.
_UNIT = re.compile(r"(?:\s?(?:(?:/|per\s|an?\s|each\b\s?)\s?(?:[a-z]+)?|hourly|monthly|yearly)){0,2}[\s.;,|)]*", re.IGNORECASE)
# A service with what it is, and its price at the end: "Help desk: phones and mail, on weekdays. $85 per user per month."
_TOLD = re.compile(r"(?P<name>[^:.!?]{2,120}):\s+\S[^:]*[.;!]\s*")
# Sums and terms of one deal, and what a client can spend. They are no price of a service.
_NO_ITEM = frozenset(("total", "totals", "subtotal", "tax", "vat", "deposit", "due", "balance", "budget", "discount", "amount", "sum", "paid",
                      "revenue", "turnover", "salary", "insurance", "rate", "price", "fee", "minimum", "payment", "worth", "value"))
_ENDS = " \t:=.,;|-\u2013\u2014"
_SHARE = 0.6
_SHOWN = 5


def _number(text, thousand):
    """What a written amount means, or None where that is not certain."""
    text = text.rstrip(".,")
    if sum(map(str.isdigit, text)) > _DIGITS:
        return None
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?", text):
        cents = re.search(r"[.,](\d{1,2})$", text)
        whole = re.sub("[.,]", "", text[:cents.start()] if cents else text)
        text = f"{whole}.{cents[1]}" if cents else whole
    elif not re.fullmatch(r"\d+(?:[.,]\d{1,2})?", text):
        return None
    amount = float(text.replace(",", ".")) * (1000 if thousand else 1)
    return amount if math.isfinite(amount) else None


def has_amount(line) -> bool:
    return _AMOUNT.search(line[:_WIDE]) is not None


def lines(text):
    """[(name, amount or None where it is not certain, what the line says of the price, whether the line is clearly one
    of a list)]"""
    result, above = [], ""
    for whole in unicodedata.normalize("NFKC", text).splitlines():
        line = re.sub(r"[ \t]{2,}|\t", "\t", whole.strip()).strip("|\t ")
        found = list(_AMOUNT.finditer(line)) if len(line) <= _WIDE else []
        if not found:
            above = line if len(line) <= _NAME else ""
            continue
        first, bullet = found[0], _BULLET.match(line)
        before, said = line[bullet.end() if bullet and bullet.end() <= first.start() else 0:first.start()], line[first.start():]
        rest, sure = line[first.end():], not _GOES_ON.match(line, first.end())
        if re.search(r"\d\s$", before):  # 1 250 EUR
            before, sure = before.rstrip("0123456789 "), False
        before = before.rstrip("([")
        if about := _ABOUT.search(before.rstrip()):
            before, said = before[:about.start()], f"{about[0]} {said}"
        clear = _BETWEEN.search(before)
        name = (before[:clear.start()] if clear else before).strip(_ENDS)
        if not clear and (told := _TOLD.fullmatch(before)):
            name = told["name"].strip(_ENDS)
        if not clear:
            if not name:  # "$75 Till repair", or an amount under the name
                name, rest, said = (above, rest, said) if _UNIT.fullmatch(rest) else (rest.strip(_ENDS), "", first[0])
            if not _UNIT.fullmatch(rest):
                name = ""
        above = ""
        name = " ".join(re.split(r"\t|\s?\|\s?", name)[0].split())
        if not re.match(r"[^\W_]", name) or len(name) > _NAME or _NO_ITEM & set(diff._words(name, False)):
            continue
        said = " ".join(said.replace("|", " ").split()).rstrip(" .;," if "(" in said else " .;,)")  # $85 | per user per month
        amount = _number(first["a"] or first["b"], first["k"]) if sure else None
        by_hour = _HOUR.match(line, first.end())
        if by_hour and (len(found) > 1 or about and about[0].casefold() not in ("only", "just")) or not by_hour and _BY_THE_HOUR.search(said):
            amount = None  # a rate has no room for "from" or for a second amount
        if amount != 0:
            result.append((name, amount, said, clear is not None))
    return result


# ---- what a price is for ----

NOT_STATED = "unit not stated"
_FIGURE = re.compile(r"(?<![\w.,])(?P<n>\d[\d.,]*)(?P<k>k\b)?", re.IGNORECASE)
_PER_HOUR = re.compile(rf"(?:\s?(?:[-\u2013\u2014]|to)\s?{_MONEY}?\d[\d.,]*(?:{_AFTER})?)?"  # $120 to $150 per hour
                       r"\s?\(?(?:for\s)?(?:(?:/|per\s|an?\s|each\s|every\s)\s?(?:billable\s)?(?:hours?|hrs?|h)\b|hourly\b)", re.IGNORECASE)
# Before the amount, or over the list it stands in: Hourly rate, Rates per hour. Not hourly backups.
_HOURS = re.compile(r"\bhourly\b(?!\s+(?:back-?ups?|checks?|reports?|scans?))|\b(?:per|by\s+the|an|each)\s+(?:billable\s+)?hour\b|/\s?(?:hour|hr)\b",
                    re.IGNORECASE)
_ONCE = re.compile(r"\s?,?\s?(?:one[\s-]?time|once|one[\s-]off|flat|fixed)\b", re.IGNORECASE)
# A table can give the unit in the cell after the amount, or in the head of its column: Price per user per month.
_NEXT_CELL = re.compile(r"\s*[|\t]\s*(?=(?:/|per\s|each\s|every\s|hourly\b|monthly\b|quarterly\b|yearly\b|annual|one[\s-]?(?:time|off)\b|once\b))",
                        re.IGNORECASE)
_OF_COLUMN = re.compile(r"(?:/\s?|\b(?:per|each|every)\s)[a-z]+(?:\s?(?:/\s?|\sper\s)[a-z]+)?|\b(?:monthly|quarterly|yearly|annual(?:ly)?)\b", re.IGNORECASE)
_HEAD = 80  # characters. A longer line over a list is a sentence, and so is one that ends like one.


def _figures(line):
    """[(start, end, amount or None)] of every number of a line, each with its currency."""
    found = [(one.start(), one.end(), _number(one["a"] or one["b"], one["k"])) for one in _AMOUNT.finditer(line)]
    bare = [(one.start(), one.end(), _number(one["n"], one["k"])) for one in _FIGURE.finditer(line)
            if not any(start <= one.start() < end for start, end, _ in found)]
    return sorted(found + bare)


def _unit(place, lines, heads):
    """What one place says its amount is for: True for an hour, its own words for anything else, None where it says nothing."""
    at, start, end, since = place
    line, (top, over) = lines[at], heads[at]
    cell = _NEXT_CELL.match(line, end)
    rest = " " + re.sub(r"\s*[|\t]\s*", " ", line[cell.end():]) if cell else line[end:]
    if _PER_HOUR.match(rest):
        return True
    tail = listed._TAIL.match(rest)
    once = _ONCE.match(rest, tail.end() if tail else 0)
    if tail or once:
        return " ".join((line[start:end] + rest[:(once or tail).end()]).split())
    if _HOURS.search(line[since:start]):
        return True
    cells = re.split(r"[|\t]", top)
    column = len(re.findall(r"[|\t]", line[:start]))
    named = cells[column] if top and column < len(cells) else ""
    if not _HOURS.search(named) and (said := _OF_COLUMN.search(named)):
        return f"{line[start:end].strip()} {said[0]}"
    return True if _HOURS.search(over) else None


def _places(text):
    """A text as it is looked at for what its prices are for, made once for all that was read from it: its lines, where
    each amount stands in them, {amount: [(line, start, end, end of the amount before)]}, and for each line the head of
    its table and all it stands under: that head and the nearest line above that gives no price."""
    lines, where, heads = unicodedata.normalize("NFKC", text).splitlines(), {}, []
    # The last line without a price, the same outside a table, and the head of the table that is being read.
    above = outside = top = ""
    for at, line in enumerate(lines):
        table = bool(re.search(r"[|\t]", line))
        over = (top, outside) if table else (above,)
        heads.append((top if table else "", " ".join(head for head in over if len(head) <= _HEAD and not head.rstrip().endswith((".", "!", "?")))))
        if re.search(r"[^\W\d_]", line):  # not an empty line, nor the rule under the head of a table
            priced = has_amount(line)
            top = (top or ("" if priced else line)) if table else ""
            above = above if priced else line
            outside = outside if priced or table else line
        since = 0
        for start, end, value in _figures(line):
            if value is not None:
                where.setdefault(value, []).append((at, start, end, since))
            since = end
    return lines, where, heads


def _stated(amount, name, places, quote=""):
    """What a source says an amount is for: in the quote it was read from, or else where the source names the service, and
    anywhere else only when it stands at neither. Another unit than the hour wins: such a price is never an hourly rate."""
    words, said = set(re.findall(r"[^\W_]{3,}", name.casefold())), grounding.normalize(quote)
    lines, where, heads = places
    there = where.get(amount, ())
    quoted = [place for place in there if (line := grounding.normalize(lines[place[0]])) and (line in said or said in line)] if said else []
    chosen = quoted or [place for place in there if words & set(re.findall(r"[^\W_]{3,}", lines[place[0]].casefold()))] or there
    units = [_unit(place, lines, heads) for place in chosen]
    return next((unit for unit in units if isinstance(unit, str)), True if True in units else None)


def by_the_hour(value: dict, text: str, quote: str = "", places=None) -> dict:
    """A service with an hourly rate only where its source gives that amount by the hour. Any other price becomes a row of
    its prices, which can go on quotes and changes no rate: "$85 per user per month" with those words in its notes, and
    an amount without a unit with a note that says so. Nobody assumes hours."""
    rate = value.get("default_billing_rate")
    if not _is_amount(rate):
        return value
    said = _stated(float(rate), str(value.get("name") or ""), places or _places(text), quote)
    if said is True:
        return value
    table = [row for row in value.get("pricing_table") or () if isinstance(row, dict)]
    if not any(row.get("estimate") == rate for row in table):
        named = {"milestone": value["name"]} if isinstance(value.get("name"), str) and value["name"].strip() else {}
        table.append({**named, "estimate": rate, "notes": said or NOT_STATED})
    return {**{key: part for key, part in value.items() if key != "default_billing_rate"}, "pricing_table": table}


def _hours_only(found, source, text):
    """The findings of one source with no hourly rate that its text gives for something else. The rate of the whole
    business is left out then: the price stays with the service or the fact that says it, and the page asks for the rate."""
    kept, places = [], None
    for one in found:
        if source in one.source_ids and one.confidence != "provided":
            rated = one.path == SERVICES and isinstance(one.value, dict) and _is_amount(one.value.get("default_billing_rate"))
            if rated or one.path == RATE and _is_amount(one.value):
                places = places or _places(text)
            if rated:
                one = one.model_copy(update={"value": by_the_hour(one.value, text, one.evidence or "", places)})
            elif one.path == RATE and _is_amount(one.value) and isinstance(_stated(float(one.value), "", places, one.evidence or ""), str):
                continue
        kept.append(one)
    return kept


def _amounts(value):
    rows = [row.get("estimate") for row in value.get("pricing_table") or () if isinstance(row, dict)]
    return {float(one) for one in (*rows, value.get("default_billing_rate")) if isinstance(one, (int, float)) and one}


def _of(found, source):
    return [one for one in found if one.path == SERVICES and source in one.source_ids and isinstance(one.value, dict)]


def _name(one):
    return diff._words(str(one.value.get("name") or ""), False)


def _named(name, services):
    """The services a line is about: those of that name, or else the only one with nearly that name."""
    words = diff._words(name, False)
    if same := [one for one in services if _name(one) == words]:
        return same
    near = [one for one in services if (theirs := set(_name(one)))
            and (theirs <= set(words) or set(words) <= theirs) and len(theirs & set(words)) >= _SHARE * max(len(theirs), len(set(words)))]
    return near if len({grounding.normalize(one.value["name"]) for one in near}) == 1 else []


def _elsewhere(name, found, source):
    """A service of the other sources that a line is about, and the line's own name for it."""
    services = [one for one in found if one.path == SERVICES and one.origin == "stated" and isinstance(one.value, dict)
                and source not in one.source_ids]
    return next(((one[0], own) for own in (name, name.split(",")[0]) if (one := _named(own, services))), None)


def _kept(name, amount, services):
    """Whether this price is on a service already, also as one row of its prices: Small office under Network care."""
    words = set(diff._words(name, False))
    for one in services:
        rows = [row for row in one.value.get("pricing_table") or () if isinstance(row, dict)]
        names = [set(_name(one)), *(set(diff._words(str(row.get("milestone") or ""), False)) for row in rows)]
        if amount in _amounts(one.value) and any(them and (them <= words or words <= them) for them in names):
            return True
    return False


def _priced(name, amount, said):
    if _HOUR.match(said, _AMOUNT.search(said).end()):
        return {"default_billing_rate": amount}
    plain = _AMOUNT.fullmatch(said) and re.search(r"\$|usd|dollars", said, re.IGNORECASE)
    return {"pricing_table": [{"milestone": name, "estimate": amount, **({} if plain else {"notes": said})}]}


def _add(found, read, source, text):
    left = []
    for name, amount, said, clear in lines(text):
        services = [one for one in _of(found, source) if one.origin == "stated"]
        same = _named(name, services) or _named(name.split(",")[0], services)
        if not same and amount is not None and (there := _elsewhere(name, found, source)):
            # Another file gives the service. This one names it too, with its price: combine.py brings them together when
            # the name is the same, and the price waits like all that this file says. The name is the one of this file:
            # a similar one can be a stranger's.
            one, own = there
            found.append(one.model_copy(update={"value": {"name": own, **_priced(name, amount, said)},
                                                "source_ids": [source], "evidence": said, "note": None}))
            continue
        unpriced = same and not any(_amounts(one.value) for one in same)
        if unpriced and amount is not None:
            for one in same:
                at = next(at for at, other in enumerate(found) if other is one)
                found[at] = one.model_copy(update={"value": {**one.value, **_priced(name, amount, said)}})
        elif (unpriced or clear) and (amount is None or not _kept(name, amount, services)):
            left.append(name)
    given = _of(read, source)
    kept, numbers = set().union(*(_amounts(one.value) for one in _of(found, source))), grounding.Text(text).numbers
    left += [one.value["name"] for one in given if (_amounts(one.value) & numbers) - kept and isinstance(one.value.get("name"), str)]
    return list(dict.fromkeys(left)) if given else []


def add(found: list[Finding], read: list[Finding], texts):
    """The findings with the prices of the lines, and {source id: names of what has a price that found no place}.
    `read` is what the assistant gave before it was checked: a price in it that the source holds is not lost either."""
    found, left = list(found), {}
    for source, text in texts.items():
        tried = list(found)
        try:
            tried = _hours_only(tried, source, text)
            names = _add(tried, read, source, text)
        except Exception as exc:  # noqa: BLE001 -- one source must not lose the others, and its text is never logged
            LOG.warning("The price lines of a setup source could not be read (%s).", type(exc).__name__)
            continue
        found = tried
        if names:
            left[source] = names
    return found, left


def with_words(found: list[Finding], texts) -> list[Finding]:
    """The findings with what the source says around each price in its notes: a reader can keep the number and lose
    "from", or "per month". A price can go on quotes, and there those words are what it means."""
    result = []
    for one in found:
        table = one.value.get("pricing_table") if one.path == SERVICES and one.confidence != "provided" and isinstance(one.value, dict) else None
        if isinstance(table, list):
            text = "\n".join(texts.get(key, "") for key in one.source_ids)
            rows = [{**row, "notes": notes} if isinstance(row, dict) and _is_amount(row.get("estimate")) and (notes := listed.with_words(
                        str(row.get("notes") or ""), listed.said_of(float(row["estimate"]), str(row.get("milestone") or one.value.get("name") or ""), text)))
                    else row for row in table]
            one = one.model_copy(update={"value": {**one.value, "pricing_table": rows}})
        result.append(one)
    return result


def _is_amount(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def message(names):
    shown = ", ".join(names[:_SHOWN]) + (f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else "")
    return f"{'A price was' if len(names) == 1 else f'{len(names)} prices were'} left out: {shown}. Add {'it' if len(names) == 1 else 'them'} in Catalog, under Offerings."
