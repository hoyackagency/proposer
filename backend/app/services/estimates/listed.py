"""The prices a service holds in its price table, most of them read from a firm's price list in setup, as quote items.

Only where the person types the prices: by the hour that table goes on guiding the writer, and an item beside it would
count the price twice. The table stays what it is, so a price that is corrected there reaches the next proposal."""

import json
import re
from decimal import ROUND_HALF_UP, Decimal

from app.models import Campaign
from app.models.quote import QuoteLine
from app.services.price_text import amount_number

_PERIODS = (("monthly", r"month|mo\b|monthly"), ("quarterly", r"quarter"), ("annual", r"year|yr\b|yearly|annual"))
_UNCLEAR = re.compile(r"(?i)\b(?:from|about|starting at|up to|approx\.?|ca\.?|hour|hourly|hrs?|day|daily|week|weekly)\b|~|/\s?h\b")
_OTHER_MONEY = re.compile(r"[€£¥₹]|(?i:\b(?:CA|AU|NZ|HK|S)\$|\b(?:eur|gbp|cad|aud|nzd|chf|inr|jpy|euros?|pounds?)\b)")
_PER = re.compile(r"(?i)(?:/|\bper\s|\ban?\s|\beach\s)\s?([a-z]+)")
_TIME = re.compile(r"(?i)month|mo$|quarter|year|yr$")


def _billing(notes: str) -> str | None:
    """How often the price is due by its own words; None when the words leave the price open, or it is no dollar price."""
    if _UNCLEAR.search(notes) or _OTHER_MONEY.search(notes):
        return None
    return next((billing for billing, words in _PERIODS if re.search(rf"(?i)(?:/|\b)\s?(?:{words})", notes)), "one_time")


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
        unit = next((word for word in _PER.findall(notes) if not _TIME.match(word)), "each")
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
