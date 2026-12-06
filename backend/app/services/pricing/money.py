"""Currency and hour rounding shared by every deterministic pricing engine.

``money`` must NOT be Python's ``round()``, which is banker's rounding
(half-to-even). Currency rounds half-up, and the two
disagree on exact half-cents: round(78.125, 2) is 78.12 while half-up gives
78.13. Planning hours
use the same helper so a 10.725-hour review allowance rounds to 10.73, not
10.72.
"""

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


def round_half_up(value: float | int | Decimal, places: int = 2) -> float:
    """Round half-up to ``places`` decimals through Decimal, never float round()."""
    quantum = Decimal(1).scaleb(-places)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def money(value: float | int | Decimal) -> float:
    """Round to cents, half-up."""
    return round_half_up(value, 2)


# One way to match each string: an optional "." between two digit runs that may be empty backtracks quadratically.
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_CENT = Decimal("0.01")
_FLOAT_DIGITS = 15


def to_decimal(value: float | int | str | Decimal) -> Decimal:
    """One finite, exact Decimal from a number or its text; ``ValueError`` for anything else.

    Floats go through ``str`` so ``0.1`` is ``Decimal("0.1")``. A float carrying
    binary noise (``0.1 + 0.2``) is refused: pass such a number as a string.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError(f"not a number: {value!r}")
    if isinstance(value, str) and not _NUMBER.fullmatch(value):
        raise ValueError(f"not a plain decimal number: {value!r}")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"not a number Decimal can hold: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"not a finite number: {value!r}")
    if isinstance(value, float) and len(result.normalize().as_tuple().digits) > _FLOAT_DIGITS:
        raise ValueError(f"float {value!r} carries binary noise; pass the number as a string")
    return result


def round_cents(value: Decimal) -> Decimal:
    """Round a Decimal to cents, half-up, staying Decimal."""
    if not isinstance(value, Decimal):
        raise TypeError(f"round_cents needs a Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"not a finite number: {value!r}")
    try:
        return positive_zero(value.quantize(_CENT, rounding=ROUND_HALF_UP))
    except InvalidOperation as exc:
        raise ValueError(f"too many digits to round to cents: {value!r}") from exc


def positive_zero(value: Decimal) -> Decimal:
    """``-0.00`` as ``0.00``: one zero, so one canonical form and one hash; any other value unchanged."""
    return value.copy_abs() if value.is_zero() else value


def _plain(value: Decimal) -> Decimal:
    """The same number without a positive exponent (``1E+3`` becomes ``1000``)."""
    return value.quantize(Decimal(1)) if value.as_tuple().exponent > 0 else value
