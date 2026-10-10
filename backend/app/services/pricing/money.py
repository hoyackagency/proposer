"""Currency and hour rounding shared by every deterministic pricing engine.

``money`` must NOT be Python's ``round()``, which is banker's rounding
(half-to-even). Thunderstaff's ``roundCurrency`` is half-up, and the two
disagree on exact half-cents: round(78.125, 2) is 78.12 while the site shows
78.13 -- the amortized monthly on the canonical 24-month deal. Planning hours
use the same helper so a 10.725-hour review allowance rounds to 10.73, not
10.72.
"""

from decimal import ROUND_HALF_UP, Decimal


def round_half_up(value: float | int | Decimal, places: int = 2) -> float:
    """Round half-up to ``places`` decimals through Decimal, never float round()."""
    quantum = Decimal(1).scaleb(-places)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def money(value: float | int | Decimal) -> float:
    """Round to cents, half-up."""
    return round_half_up(value, 2)
