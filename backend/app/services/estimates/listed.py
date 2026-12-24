"""The prices a service holds in its price table, most of them read from a firm's price list in setup, as quote items.

Only where the person types the prices: by the hour that table goes on guiding the writer, and an item beside it would
count the price twice. The table stays what it is, so a price that is corrected there reaches the next proposal."""

import json
import re
from decimal import ROUND_HALF_UP, Decimal

from app.models import Campaign
from app.models.quote import QuoteLine
from app.services.price_text import amount_number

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
_PER = re.compile(r"(?i)(?:/|\bper\s|\ban?\s|\beach\s)\s?([a-z]+)")


def _billing(notes: str) -> str | None:
    """How often the price is due by its own words; None when the words leave the price open, or it is no dollar price.
    A period that stands anywhere but with the price leaves it open too, and so do two different ones, and a second
    amount beside a period: "$500 setup, $50 per month"."""
    if _UNCLEAR.search(notes) or _OTHER_MONEY.search(notes):
        return None
    if _PERIOD.search(_OF_PRICE.sub(" ", notes)):
        return None
    of_price = " ".join(found[0] for found in _OF_PRICE.finditer(notes))
    due = [billing for billing, words in _PERIODS if re.search(words, of_price, re.IGNORECASE)]
    if len(due) > 1 or due and len(re.findall(_AMOUNT, notes, re.IGNORECASE)) > 1:
        return None
    return due[0] if due else "one_time"


def lines(offering: Campaign) -> list[dict]:
    """The rows with one clear price, as the fields of a quote line. A row with no amount, or 0, gives none."""
    try:
        rows = json.loads(offering.default_pricing_table_json or "[]")
    except ValueError:
        return []
    out = []
    for row in rows if isinstance(rows, list) else []:
        amount = row.get("estimate") if isinstance(row, dict) else None
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount < 1_000_000_000:
            continue
        notes = str(row.get("notes") or "")
        billing = _billing(notes)
        said = re.search(r"\$\s?[\d.,]+\s?k?\b", notes)
        if billing is None or said and amount_number(said[0]) not in (None, round(float(amount), 2)):
            continue
        name = " ".join(str(row.get("milestone") or offering.name).split())[:200]
        unit = next((word for word in _PER.findall(notes) if not _PERIOD.match(word)), "each")
        out.append(dict(name=name, description=str(row.get("scope") or ""), unit=unit[:40].lower(), billing=billing,
                        kind="one_time_fee" if billing == "one_time" else "recurring_service",
                        unit_price=Decimal(str(amount)).quantize(Decimal("0.01"), ROUND_HALF_UP),
                        quantity_basis=f"offering:{offering.offering_key}", scope_ref=f"{offering.name}: {name}"[:500]))
    return out


def add_lines(session, proposal, offering: Campaign, held_names: set[str], position: int) -> list[QuoteLine]:
    """Adds them to the session, without a commit, unless the proposal has a line of that name already."""
    from app.services.estimates.store import types_prices

    added = []
    for fields in lines(offering) if types_prices(proposal, session) else []:
        if fields["name"].casefold() in held_names:
            continue
        held_names.add(fields["name"].casefold())
        added.append(QuoteLine(proposal_id=proposal.id, position=position + len(added), **fields))
    session.add_all(added)
    return added
