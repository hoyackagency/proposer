"""The prices of a plain list, "Wall mount for a screen: $120", one to a line. By code only.

The assistant finds the services of such a list and often leaves out their prices, because nothing says what a price is
for. The line does: here the price goes to the service that the line names, and never makes a service of its own: the
line can name a client, a person or a sum. It waits for a yes there like every price, and the page asks one question for
the whole list (price_lists.py). A price that finds no place, or is not read whole, is named on its source."""
import logging
import math
import re
import unicodedata

from app.schemas.setup_fill import Finding
from app.services.estimates import listed
from app.services.setup_fill import diff, grounding, screen

LOG = logging.getLogger(__name__)
SERVICES = "services.offerings"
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
# After an amount with nothing between it and the name, only a unit may follow. The line is a sentence otherwise.
_UNIT = re.compile(r"\s?(?:(?:/|per\s|an?\s|each\b\s?)\s?(?:[a-z]+)?|hourly|monthly|yearly)?[\s.;,|)]*", re.IGNORECASE)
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
        if not clear:
            if not name:  # "$75 Till repair", or an amount under the name
                name, rest, said = (above, rest, said) if _UNIT.fullmatch(rest) else (rest.strip(_ENDS), "", first[0])
            if not _UNIT.fullmatch(rest):
                name = ""
        above = ""
        name = " ".join(re.split(r"\t|\s?\|\s?", name)[0].split())
        if not re.match(r"[^\W_]", name) or len(name) > _NAME or _NO_ITEM & set(diff._words(name, False)):
            continue
        said = " ".join(said.split()).rstrip(" .;,|" if "(" in said else " .;,|)")
        amount = _number(first["a"] or first["b"], first["k"]) if sure else None
        by_hour = _HOUR.match(line, first.end())
        if by_hour and (len(found) > 1 or about and about[0].casefold() not in ("only", "just")) or not by_hour and _BY_THE_HOUR.search(said):
            amount = None  # a rate has no room for "from" or for a second amount
        if amount != 0:
            result.append((name, amount, said, clear is not None))
    return result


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
