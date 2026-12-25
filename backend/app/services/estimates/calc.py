"""The arithmetic of a method (17-14 section 2.2). Pure: no database, no model.

Always in this order: each item as entered; percent-of-the-rest items from those hours; the ticked kinds of work divided
by the AI number, once; the allowance; the total rounded once to 0.1 hour; times the rate, to the cent. The largest item
takes what rounding leaves, so the items add up to the total. Hours typed in the Prices table are not rounded to 0.1.

Typed hours may have a rate of their own on a line. Then each line's price is its hours at its rate, to the cent, and the
total is their sum."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.schemas.estimation_method import EstimateItem, EstimationMethod

TENTH, CENT = Decimal("0.1"), Decimal("0.01")
# The key of the method that holds the hours a person typed in the Prices table, one item a line: no groups, no allowance,
# no AI. A method somebody names cannot get it: such a key never starts with an underscore.
TYPED_HOURS = "_typed_hours"


class Missing(ValueError):
    """Numbers a person still has to fill in; never counted as 0."""

    def __init__(self, names: list[str]):
        self.names = names
        super().__init__(f"{len(names)} number{'s are' if len(names) != 1 else ' is'} missing: {', '.join(names)}.")


@dataclass(frozen=True)
class Side:
    """The job without AI, or with it."""

    items: dict[str, Decimal]  # item key -> hours (or price), adding up to the total
    hours: Decimal | None
    price: Decimal | None
    weeks: Decimal | None


@dataclass(frozen=True)
class Result:
    without_ai: Side | None  # None: the hours already include AI, and no job without it is claimed
    with_ai: Side | None  # None: no AI speed-up
    entered: Decimal  # hours before the allowance and before AI

    @property
    def offer(self) -> Side:
        return self.with_ai or self.without_ai


def _round(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, ROUND_HALF_UP)


def _spread(raw: dict[str, Decimal], total: Decimal, step: Decimal) -> dict[str, Decimal]:
    out = {key: _round(value, step) for key, value in raw.items()}
    if out:
        largest = max(raw, key=lambda key: raw[key])
        out[largest] += total - sum(out.values(), Decimal(0))
    return out


def own_rates(method: EstimationMethod, items: list[EstimateItem]) -> bool:
    """Whether lines have hourly rates of their own. Only typed hours can: a method prices all its work at one rate."""
    return method.key == TYPED_HOURS and any(item.rate is not None for item in items)


def line_price(item: EstimateItem, rate: Decimal) -> Decimal:
    return _round(item.quantity * (item.rate or rate), CENT)


def _entered(method: EstimationMethod, items: list[EstimateItem]) -> dict[str, Decimal]:
    lines = {line.key: line for line in method.lines}
    if unknown := [item.name for item in items if item.line not in lines]:
        raise ValueError(f"{unknown[0]} uses a size that {method.name} does not have.")
    missing: list[str] = []
    for item in items:
        line = lines[item.line]
        names = [line.name] if line.value is None else []
        if line.of is not None and lines[line.of].value is None:
            names.append(lines[line.of].name)
        if item.quantity is None:
            names.append(item.name)
        missing += [name for name in names if name not in missing]
    if missing:
        raise Missing(missing)

    def one(line) -> Decimal:
        return line.value if line.rule == "each" else line.value * lines[line.of].value / 100

    raw = {item.key: item.quantity * one(lines[item.line]) for item in items if lines[item.line].rule != "of_rest"}
    rest = sum(raw.values(), Decimal(0))
    raw |= {item.key: item.quantity * rest * lines[item.line].value / 100 for item in items if lines[item.line].rule == "of_rest"}
    return {item.key: raw[item.key] for item in items}


def calculate(method: EstimationMethod, items: list[EstimateItem], rate: Decimal | None) -> Result:
    """`rate` None or 0: hours and weeks, no price. A method that gives prices has no hours."""
    if len({item.key for item in items}) != len(items):
        raise ValueError("Two items have the same key.")
    raw = _entered(method, items)
    entered = sum(raw.values(), Decimal(0))
    grown = 1 + method.allowance_percent / 100
    if method.gives == "price":
        total = _round(entered * grown, CENT)
        return Result(Side(_spread({k: v * grown for k, v in raw.items()}, total, CENT), None, total, None), None, entered)

    step = CENT if method.key == TYPED_HOURS else TENTH

    def side(hours: dict[str, Decimal]) -> Side:
        total = _round(sum(hours.values(), Decimal(0)) * grown, step)
        spread = _spread({k: v * grown for k, v in hours.items()}, total, step)
        price = (None if not rate else _round(total * rate, CENT) if not own_rates(method, items) else
                 sum((line_price(item, rate) for item in items), Decimal(0)))
        return Side(spread, total, price, _round(total / method.hours_per_week, TENTH))

    ai = method.ai
    if ai is not None and ai.included:
        return Result(None, side(raw), entered)
    if ai is None or ai.times is None or ai.times == 1 or not ai.kinds:
        return Result(side(raw), None, entered)
    kinds = {item.key: item.kind for item in items}
    faster = {key: hours / ai.times if kinds[key] in ai.kinds else hours for key, hours in raw.items()}
    if ai.check_hours:
        faster["ai_check"] = ai.check_hours  # its own row, counted only with AI
    return Result(side(raw), side(faster), entered)
