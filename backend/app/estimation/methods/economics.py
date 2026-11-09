# backend/app/estimation/methods/economics.py
"""Internal economics of a priced row (ECO-01): Hoyack's labor cost, kept distinct from the sell rate.

Labor cost splits the row's billed hours across roles by the share of each role in the base role hours, then prices each
role at Hoyack's own cost rate. Implementation compute joins labor only when its currency exactly matches the run's
economics currency; a calculated zero without a currency is the sole exception, and there is no FX conversion. External
costs and allowances are separate, and other compute purposes never join delivery cost. Margin = (price - cost) / price;
markup = (price - cost) / cost. Missing cost data gives
``not_calculated`` and a reason, never an invented margin. Everything here is internal: nothing reaches the client block."""

from decimal import ROUND_HALF_UP, Decimal

from app.estimation.methods.packages import CostInputs

CENT = Decimal("0.01")
RATIO = Decimal("0.0001")
ECONOMICS_CURRENCY = "USD"
ECONOMICS_NOTE = ("price is the engine fee before the Upwork platform gross-up, which is a platform fee and not Hoyack "
                  "revenue; sell_unit is the engine or floor unit before that gross-up")
FORMULAS = {
    "labor_cost": "labor_cost.billed_hours_by_role_share.v1",
    "delivery_cost": "delivery_cost.sum.v1",
    "margin": "margin.price_minus_cost_over_price.v1",
    "markup": "markup.price_minus_cost_over_cost.v1",
}


def _money(value: Decimal | None) -> str | None:
    return None if value is None else str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _ratio(value: Decimal) -> str:
    return str(value.quantize(RATIO, rounding=ROUND_HALF_UP))


def row_economics(role_hours: dict[str, Decimal], billed_hours: Decimal, engine_fee: Decimal, sell_unit: Decimal,
                  rates: dict[str, Decimal] | None, costs: CostInputs | None, compute=None,
                  currency: str = ECONOMICS_CURRENCY) -> dict:
    def value(entry, name):
        return entry.get(name) if isinstance(entry, dict) else getattr(entry, name, None)

    entries = compute if isinstance(compute, (list, tuple)) else [compute]
    implementation = next((entry for entry in entries if entry is not None and value(entry, "purpose") == "implementation"),
                          None)
    def field(name):
        return value(implementation, name)

    compute_currency = None if implementation is None else field("currency")
    compute_total = None if implementation is None else field("total")
    if compute_total is not None and not isinstance(compute_total, Decimal):
        compute_total = Decimal(compute_total)
    external = sum((item.amount for item in costs.external), Decimal(0)) if costs else Decimal(0)
    allowances = sum((item.amount for item in costs.allowances), Decimal(0)) if costs else Decimal(0)
    total_hours = sum(role_hours.values(), Decimal(0))
    shares = {role: hours / total_hours for role, hours in role_hours.items() if hours > 0} if total_hours > 0 else {}
    by_role = {role: {"hours": _money(billed_hours * share), "rate": None, "cost": None} for role, share in shares.items()}
    result = {
        "status": "not_calculated", "reason": None, "sell_unit": _money(sell_unit),
        "labor": {"by_role": by_role, "total": None},
        "external_total": _money(external), "allowances_total": _money(allowances),
        "delivery_cost": None, "price": _money(engine_fee), "margin": None, "markup": None,
        "formulas": dict(FORMULAS), "note": ECONOMICS_NOTE,
    }
    if implementation is not None:
        result["compute_total"] = _money(compute_total)
        result["compute_currency"] = compute_currency
    if not rates:
        result["reason"] = "no labor cost rates on the company profile"
        return result
    for role in by_role:
        if role not in rates:
            result["reason"] = f"no labor cost rate for {role}"
            return result
    labor = Decimal(0)
    for role, share in shares.items():
        cost = billed_hours * share * rates[role]
        by_role[role]["rate"] = _money(rates[role])
        by_role[role]["cost"] = _money(cost)
        labor += cost
    result["labor"]["total"] = _money(labor)
    if implementation is not None and compute_total is None:
        detail = "; ".join(field("reasons") or ()) or "the implementation purpose total is unknown"
        result["reason"] = f"implementation compute is not calculated: {detail}"
        return result
    currency_less_zero = (implementation is not None and field("status") == "calculated"
                          and compute_currency is None and compute_total == 0)
    if implementation is not None and compute_currency != currency and not currency_less_zero:
        result["reason"] = (f"implementation compute currency {compute_currency!r} does not match "
                            f"economics currency {currency!r}")
        return result
    delivery = labor + external + allowances
    if compute_total is not None:
        delivery += compute_total
    result["delivery_cost"] = _money(delivery)
    result["status"] = "calculated"
    if engine_fee > 0:
        result["margin"] = _ratio((engine_fee - delivery) / engine_fee)
    else:
        result["reason"] = "price is zero, so margin is not defined"
    if delivery > 0:
        result["markup"] = _ratio((engine_fee - delivery) / delivery)
    else:
        result["reason"] = "delivery cost is zero, so markup is not defined"
    return result
