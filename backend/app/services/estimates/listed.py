"""The prices a service holds in its price table, most of them read from a firm's price list in setup, as quote items.

A yes of a person makes them price items of the service (app.services.price_items), and then they come from there. Without
an answer they come along only where the person types the prices: by the hour that table goes on guiding the writer, and
an item beside it would count the price twice."""

import json
import re
from collections.abc import Collection
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.models import Campaign
from app.models.quote import QuoteLine
from app.services.price_text import amount_number
from app.services.quote_quantity import basis_of

# A period says how often the price is due only where it belongs to the price: "$25 per user per month", "$99, billed
# monthly", "Monthly fee: $99". "Delivered in 2 months" and "a monthly report" say something else.
_PERIODS = (("monthly", r"month|\bmo\b"), ("quarterly", r"quarter|\bqtr\b"), ("annual", r"year|\byr\b|annu"))
_PERIOD = re.compile("(?i)" + "|".join(words for _, words in _PERIODS))
_AMOUNT = r"(?:\$\s?\d+(?:[.,]\d+)*(?:\s?k\b)?(?:\s?(?:usd|dollars)\b)?|\b\d+(?:[.,]\d+)*\s?(?:usd|dollars)\b)"
_ADVERB = r"(?:monthly|quarterly|yearly|annual(?:ly)?)\b"
_FEE = r"(?:fee|price|charge|rate|cost)\b"
_OF_PRICE = re.compile(
    rf"(?i)(?:^\s*(?!an?\s|each\s|every\s)|{_AMOUNT})(?:\s?(?:/|per\s|an?\s|each\s)\s?[a-z]+(?:\s[a-z]+)?)?"
    rf"(?:\s?(?:/|per\s|an?\s|each\s|every\s)\s?(?:month|mo|quarter|qtr|year|yr|annum)\b"
    rf"|,?\s*(?:(?:billed|paid|charged|invoiced)\s)?{_ADVERB}(?!\s+(?!{_FEE}|(?:per|for|plus|and|or)\b)[a-z]))"
    rf"|(?<![\w-]){_ADVERB}(?:\s{_FEE})?(?:\s(?:of|is))?\s?:?\s?(?={_AMOUNT})")
_UNCLEAR = re.compile(r"(?i)\b(?:from|about|starting at|up to|approx\.?|ca\.?|hour|hourly|hrs?|day|daily|week|weekly)\b|~|/\s?h\b")
_OTHER_MONEY = re.compile(r"[€£¥₹]|(?i:\b(?:CA|AU|NZ|HK|S)\$|\b(?:eur|gbp|cad|aud|nzd|chf|inr|jpy|euros?|pounds?)\b)")
_PER = re.compile(r"(?i)\s?(?:(?:monthly|quarterly|yearly|annually)\s)?(?:/|per\s|an?\s|each\s)\s?([a-z]+)")
_ELSEWHERE = re.compile(r"(?i)\bper\s([a-z]+)")
# A price that is not one firm price: "from $300", "$100 to $200", "$500+", "$900 and up".
_ABOUT = (r"(?:from|about|around|roughly|between|over|under|as\s+low\s+as|up\s+to|at\s+least|start(?:s|ing)?(?:\s+(?:at|from))?"
          r"|min(?:imum|\.)?(?:\s+of)?|max(?:imum|\.)?(?:\s+of)?|approx(?:imately|\.)?|ca\.?)")
OPEN = re.compile(rf"(?i)(?:\b{_ABOUT}|[~≈<>≥≤])\s*:?\s*{_AMOUNT}|{_AMOUNT}\s*(?:\+|and\s+up\b|and\s+more\b|or\s+more\b|up(?:wards?)?\b|onwards?\b)"
                  rf"|{_AMOUNT}\s*(?:[-–—]|to|or)\s*\$?\s?\d")
# A row that is the price of time, whatever its amount: it is the hourly rate, and that is in the hours already.
_TIME = re.compile(r"(?i)\bhourly\b(?!\s+(?:back-?ups?|checks?|reports?|scans?))|(?:/|\bper\s|\ban\s)\s?(?:hours?|hrs?|h)\b|\b(?:day|daily|weekly)\s+rate\b"
                   r"|(?:/|\bper\s)\s?(?:day|week)\b")
_BY_THE_HOUR = re.compile(rf"(?i)\bhourly\s+rate\b|{_AMOUNT}\s?(?:/|per\s|an\s)\s?(?:hour|hr|h)\b")


def _amounts(text: str) -> set:
    return {amount_number(found) for found in re.findall(_AMOUNT, text, re.IGNORECASE)}


def _billing(notes: str) -> str | None:
    """How often the price is due by its own words; None when the words leave the price open, or it is no dollar price.
    A period that stands anywhere but with the price leaves it open too, and so do two different ones, and a second
    amount: "$500 setup, $50 per month"."""
    if _UNCLEAR.search(notes) or _OTHER_MONEY.search(notes) or OPEN.search(notes) or len(_amounts(notes)) > 1:
        return None
    if _PERIOD.search(_OF_PRICE.sub(" ", notes)):
        return None
    of_price = " ".join(found[0] for found in _OF_PRICE.finditer(notes))
    due = [billing for billing, words in _PERIODS if re.search(words, of_price, re.IGNORECASE)]
    if len(due) > 1 or due and len(re.findall(_AMOUNT, notes, re.IGNORECASE)) > 1:
        return None
    return due[0] if due else "one_time"


_TAIL = re.compile(rf"(?i)(?:\s?(?:/|per\s|an?\s|each\s|every\s)\s?[a-z]+(?:\s[a-z]+(?=\s?(?:/|per\s)))?|,?\s?(?:(?:billed|paid|charged|invoiced)\s)?{_ADVERB})+")


def said_of(price: float, name: str, text: str) -> str:
    """The words a source has around a price, "from $300" or "$25 per user per month", so that a reader who kept only the
    number does not make a firm price of it, or a single one of a monthly one. Empty where the source has the bare amount."""
    words, there = set(re.findall(r"[^\W_]{3,}", name.casefold())), []
    for line in text.splitlines():
        for found in re.finditer(_AMOUNT, line, re.IGNORECASE):
            if amount_number(found[0]) != price:
                continue
            open_ = next((one for one in OPEN.finditer(line) if one.start() <= found.start() and found.end() <= one.end()), None)
            start, end = (min(found.start(), open_.start()), max(found.end(), open_.end())) if open_ else found.span()
            if open_:
                end = re.compile(r"[\d.,]*\d|").match(line, end).end()  # the whole second amount of a range
            if tail := _TAIL.match(line, end):
                end = tail.end()
            there.append((bool(words & set(re.findall(r"[^\W_]{3,}", line.casefold()))), open_ is not None, line[start:end], end - start > len(found[0])))
    named = [one for one in there if one[0]] or there
    # One place that leaves the price open is enough to leave it open.
    return next((said for _, open_, said, _ in named if open_), next((said for _, _, said, more in named if more), ""))


def with_words(notes: str, said: str) -> str:
    """The notes of a row with what its source says of the price, where they do not say it."""
    if not said or (_billing(notes), _unit(notes)) == (_billing(said), _unit(said)):
        return notes
    if OPEN.search(notes) or not OPEN.search(said) and (_PERIOD.search(notes) or _unit(notes) != "each"):
        return notes
    return f"{said}. {notes}" if notes else said


def restated(notes: str, said: str, amount: str) -> str:
    """The notes with `said` in the place of what they say of the price and how often it is due, or in front where they
    say neither. The other words of the person stay."""
    spans = [found.span() for found in _OF_PRICE.finditer(notes)]
    for found in re.finditer(_AMOUNT, notes, re.IGNORECASE):
        end = found.end()
        while step := _PER.match(notes, end):
            end = step.end()
        spans.append((found.start(), end))
    if not spans:
        return f"{said}. {notes}" if notes.strip() else said
    start, end = min(spans)
    for next_start, next_end in sorted(spans):
        if next_start <= end:
            end = max(end, next_end)
    return notes[:start] + said + re.sub(_AMOUNT, lambda _: amount, notes[end:], flags=re.IGNORECASE)


def _unit(notes: str) -> str:
    """What the price is for one of: "$25 per user per month" is for a user."""
    found = re.search(_AMOUNT, notes, re.IGNORECASE)
    rest = notes[found.end():] if found else notes
    while step := _PER.match(rest):
        if not _PERIOD.match(step[1]):
            return step[1][:40].lower()
        rest = rest[step.end():]
    return next((word[:40].lower() for word in _ELSEWHERE.findall(notes) if not _PERIOD.match(word)), "each")


@dataclass(frozen=True)
class Row:
    """A row of a price table that has an amount. `billing` is None where it is not one firm price in dollars."""

    name: str
    scope: str
    price: Decimal
    unit: str
    billing: str | None
    timed: bool  # it says its hours, so by the hour it is in the hours already
    at: int  # where it stands in the table


def read(table, service: str) -> list[Row]:
    """The rows with an amount above 0. `table` is the stored list, or its JSON."""
    if isinstance(table, str):
        try:
            table = json.loads(table or "[]")
        except ValueError:
            table = []
    out = []
    for at, row in enumerate(table if isinstance(table, list) else []):
        amount = row.get("estimate") if isinstance(row, dict) else None
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount < 1_000_000_000:
            continue
        name = " ".join(str(row.get("milestone") or service).split())[:200]
        scope, notes = str(row.get("scope") or ""), str(row.get("notes") or "")
        price = Decimal(str(amount)).quantize(Decimal("0.01"), ROUND_HALF_UP)
        billing = _billing(notes)
        if (_amounts(notes) - {None, float(price)} or _TIME.search(name) or OPEN.search(name) or _BY_THE_HOUR.search(scope)
                or OPEN.search(scope)):
            billing = None
        out.append(Row(name, scope, price, _unit(notes), billing, bool(row.get("hours")), at))
    return out


def kind(billing: str) -> str:
    return "one_time_fee" if billing == "one_time" else "recurring_service"


def add_lines(session, proposal, offering: Campaign, held_names: Collection[str], position: int) -> list[QuoteLine]:
    """Lines for the prices that nobody answered about, where the person types the prices. Without adding them to the
    session, and none for a name that the proposal has a line of already."""
    from app.services import price_items
    from app.services.estimates.store import types_prices

    said = price_items.answer(offering)
    if said.says == "no" or not types_prices(proposal, session):
        return []
    held, out = {*held_names, *said.prices}, []
    for row in read(offering.default_pricing_table_json, offering.name):
        if row.billing is None or row.name.casefold() in held:
            continue
        held.add(row.name.casefold())
        out.append(QuoteLine(
            proposal_id=proposal.id, position=position + len(out), name=row.name, description=row.scope, unit=row.unit, billing=row.billing,
            kind=kind(row.billing), unit_price=row.price, quantity_basis=basis_of(offering.offering_key),
            scope_ref=f"{offering.name}: {row.name}"[:500]))
    return out
