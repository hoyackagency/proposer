"""The prices of a plain list, "Wall mount for a screen: $120", one to a line. By code only.

The assistant finds the services of such a list and often leaves out their prices, because nothing says what a price is
for. The line does: here the price goes to the service that the line names. It waits for a yes there like every price,
and the page asks one question for the whole list (price_lists.py). A price that finds no place is named on its source."""
import re

from app.schemas.setup_fill import Finding
from app.services.setup_fill import diff, grounding, screen

SERVICES = "services.offerings"
_AMOUNT = rf"(?:[{screen._SIGNS}]\s?(?P<a>\d[\d.,]*)(?P<k>k\b)?|(?P<b>\d[\d.,]*)\s?(?:[{screen._SIGNS}]|(?:{screen._CODES}|dollars|euros|pounds)\b))"
_LINE = re.compile(rf"\s*(?:[-*\u2022\u00b7\u2013]\s+|\(?\d{{1,3}}[.)]\s+)?(?P<name>[^\W_][^\n:{screen._SIGNS}]{{0,118}}?)\s*"
                   rf"(?::|\t|\.{{2,}}|=|\s[-\u2013\u2014|]\s|\s{{2,}})\s*(?P<said>(?:(?:from|about|only|just|starting at)\s+)?{_AMOUNT}[^\n]{{0,60}})", re.IGNORECASE)
# Sums and terms of one deal, and what a client can spend. They are no price of a service.
_NO_ITEM = frozenset(("total", "subtotal", "tax", "vat", "deposit", "due", "balance", "budget", "discount", "amount", "sum", "paid",
                      "revenue", "turnover", "salary", "insurance", "rate", "price", "fee", "minimum", "payment", "worth", "value"))
_HOUR = re.compile(r"(?:/|\bper\b|\ban?\b|\beach\b)\s*(?:hour|hr|h)\b|\bhourly\b", re.IGNORECASE)
_SHARE = 0.6
_SHOWN = 5


def _number(text, thousand):
    text = text.rstrip(".,")
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", text):
        text = re.sub("[.,]", "", text)
    elif re.search(r",\d{1,2}$", text):
        text = text.replace(".", "").replace(",", ".")
    try:
        return float(text.replace(",", "")) * (1000 if thousand else 1)
    except ValueError:
        return None


def lines(text):
    """[(name, amount, what the line says of the price, the line)]"""
    result = []
    for line in text.splitlines():
        match = _LINE.fullmatch(line.rstrip())
        amount = match and _number(match["a"] or match["b"], match["k"])
        if amount and not _NO_ITEM & set(diff._words(match["name"], False)):
            result.append((" ".join(match["name"].split()), amount, " ".join(match["said"].split()).rstrip(" .;,"), line.strip()))
    return result


def _amounts(value):
    rows = [row.get("estimate") for row in value.get("pricing_table") or () if isinstance(row, dict)]
    return {float(one) for one in (*rows, value.get("default_billing_rate")) if isinstance(one, (int, float)) and one}


def _of(found, source):
    return [one for one in found if one.path == SERVICES and source in one.source_ids and isinstance(one.value, dict)]


def _named(name, services):
    """The services a line is about: those of that name, or else the only one with nearly that name."""
    words = diff._words(name, False)
    if same := [one for one in services if diff._words(str(one.value.get("name") or ""), False) == words]:
        return same
    near = [one for one in services if (theirs := set(diff._words(str(one.value.get("name") or ""), False)))
            and (theirs <= set(words) or set(words) <= theirs) and len(theirs & set(words)) >= _SHARE * max(len(theirs), len(set(words)))]
    return near if len({grounding.normalize(one.value["name"]) for one in near}) == 1 else []


def _priced(name, amount, said):
    if _HOUR.search(said):
        return {"default_billing_rate": amount}
    plain = re.fullmatch(_AMOUNT, said, re.IGNORECASE)
    return {"pricing_table": [{"milestone": name, "estimate": amount, **({} if plain else {"notes": said})}]}


def add(found, read, texts):
    """The findings with the prices of the lines, and {source id: names of what has a price that found no place}.
    `read` is what the assistant gave before it was checked: a price in it that the source holds is not lost either."""
    found, left = list(found), {}
    for source, text in texts.items():
        listed, homeless, taken = lines(text), [], 0
        for name, amount, said, line in listed:
            same = _named(name, [one for one in _of(found, source) if one.origin == "stated"])
            if any(amount in _amounts(one.value) for one in same):
                taken += 1
            elif same and not any(_amounts(one.value) for one in same):
                taken += 1
                for one in same:
                    at = next(at for at, other in enumerate(found) if other is one)
                    found[at] = one.model_copy(update={"value": {**one.value, **_priced(name, amount, said)}})
            else:
                homeless.append((name, amount, said, line, bool(same)))
        for name, amount, said, line, known in homeless:
            if not known and 2 * taken >= len(listed) and len(listed) > 2:  # the others of the list are services, and so is this one
                found.append(Finding(path=SERVICES, value={"name": name, **_priced(name, amount, said)}, source_ids=[source],
                                     confidence="medium", evidence=line))
            elif _of(read, source):
                left.setdefault(source, []).append(name)
        kept, numbers = set().union(*(_amounts(one.value) for one in _of(found, source))), grounding.Text(text).numbers
        for one in _of(read, source):
            if (_amounts(one.value) & numbers) - kept and one.value.get("name"):
                left.setdefault(source, []).append(one.value["name"])
    return found, {source: list(dict.fromkeys(names)) for source, names in left.items()}


def message(names):
    shown = ", ".join(names[:_SHOWN]) + (f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else "")
    return f"{'A price was' if len(names) == 1 else f'{len(names)} prices were'} left out: {shown}. Add {'it' if len(names) == 1 else 'them'} in Offerings."
