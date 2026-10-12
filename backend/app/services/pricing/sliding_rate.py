"""Sliding capacity rate engine (docs/pricing-engine-spec.md v1.1, sections 3-6 and 10).

Pure functions, Decimal only, no I/O beyond the constants registry. The unit
rate is computed from the client's capacity choice and the v1.4 operating plan;
it is never typed and never overridden. The float helper
``services/pricing/money.money`` is deliberately not used here.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.estimation.registry import Registry, registry

PaymentTerms = Literal["standard", "prepaid", "net30", "net45", "net60"]
Tier = Literal["core", "premium"]
CENT = Decimal("0.01")
NINE_PLACES = Decimal("1E-9")
FEASIBILITY_SLACK = Decimal("1E-9")
ROLES = ("project_management", "senior", "engineer_qa", "devops")
PLAN_PREFIX = "plan.v1_4."


class SlidingRateError(ValueError):
    """Raised instead of returning a guessed price."""


def money(value: Decimal) -> Decimal:
    """Cents, half-up."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def roundup(value: Decimal) -> Decimal:
    """The sheet's ROUNDUP(x, 0) after its 9-place rounding: ceil(round(x, 9))."""
    return value.quantize(NINE_PLACES, rounding=ROUND_HALF_UP).to_integral_value(rounding=ROUND_CEILING)


def round_tenth(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


class CapacityPlan(BaseModel):
    """What the client commits (pricing engine section 3)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    resources: int = Field(default=1, ge=1)
    hours_per_resource_week: Decimal | None = Decimal("30")
    weekly_budget: Decimal | None = None
    commitment: Literal["term", "none"] = "term"
    payment_terms: PaymentTerms = "standard"
    invoice_schedule: Literal["cadence", "milestone"] = "cadence"

    @model_validator(mode="before")
    @classmethod
    def _budget_replaces_pace(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("weekly_budget") is not None and "hours_per_resource_week" not in data:
            data = {**data, "hours_per_resource_week": None}
        return data

    @model_validator(mode="after")
    def _exactly_one_of_pace_and_budget(self) -> "CapacityPlan":
        if (self.hours_per_resource_week is None) == (self.weekly_budget is None):
            raise ValueError("give exactly one of hours_per_resource_week and weekly_budget")
        if self.hours_per_resource_week is not None and self.hours_per_resource_week <= 0:
            raise ValueError("hours_per_resource_week must be greater than 0")
        if self.weekly_budget is not None and self.weekly_budget <= 0:
            raise ValueError("weekly_budget must be greater than 0")
        return self


@dataclass(frozen=True)
class Plan:
    """The v1.4 operating plan, loaded from the registry as Decimal."""

    values: dict[str, Decimal]

    def __getattr__(self, name: str) -> Decimal:
        values = self.__dict__.get("values")
        if values is None or name not in values:
            raise AttributeError(name)
        return values[name]

    def surcharge(self, terms: str) -> Decimal:
        return self.values[f"surcharge.{terms}"]


def load_plan(reg: Registry | None = None) -> Plan:
    reg = reg or registry()
    values = {cid[len(PLAN_PREFIX):]: reg[cid] for cid in reg.ids() if cid.startswith(PLAN_PREFIX)}
    values["team_class_max"] = reg["pdr.team_class_max"]  # K-TEAM: one constant for the estimate and the quote
    return Plan(values)


def capacity_flags(plan: Plan, resources: int) -> tuple[str, ...]:
    """Planning-suite 6.4.1: a plan with more resources than the ISBSG team class (1-4) is flagged for owner review."""
    return ("team_over_4",) if resources > plan.team_class_max else ()


@dataclass(frozen=True)
class Utilization:
    u: Decimal
    fill: Decimal
    scale: Decimal
    term: Decimal


def utilization(plan: Plan, hours_per_week: Decimal, resources: int, billed_hours: Decimal, commitment: str) -> Utilization:
    """u = u_min + (u_max - u_min)(w_fill fill + w_scale scale + w_term term) (section 5.2)."""
    one = Decimal(1)
    fill = min(one, hours_per_week / (resources * plan.fill_full))
    scale = min(one, hours_per_week / plan.fte_hours / plan.scale_full)
    term = min(one, billed_hours / plan.term_full) * (plan.none_multiplier if commitment == "none" else one)
    u = plan.u_min + (plan.u_max - plan.u_min) * (plan.w_fill * fill + plan.w_scale * scale + plan.w_term * term)
    return Utilization(u, fill, scale, term)


def cost(plan: Plan, u: Decimal) -> Decimal:
    """F / (C u) + V / (C u_target): cost per billable hour."""
    return plan.F / (plan.C * u) + plan.V / (plan.C * plan.u_target)


def p_star(plan: Plan, u: Decimal) -> Decimal:
    """Rising-margin price (section 5.3)."""
    p_b = cost(plan, plan.u_base) / (1 - plan.m_b)
    if u <= plan.u_base:
        return cost(plan, u) / (1 - plan.m_b)
    return p_b - (1 - plan.k) * (cost(plan, plan.u_base) - cost(plan, u))


def standard_unit(plan: Plan) -> Decimal:
    return roundup(p_star(plan, plan.u_base))


def core_unit(plan: Plan, u: Decimal, payment_terms: str, m_role: Decimal = Decimal(1)) -> Decimal:
    return roundup(p_star(plan, u) * (1 + plan.surcharge(payment_terms)) * m_role)


def tier_unit(plan: Plan, core: Decimal, tier: str) -> Decimal:
    return roundup(core * plan.premium) if tier == "premium" else core


@dataclass(frozen=True)
class Rate:
    scope_hours: Decimal
    billed_hours: Decimal
    weeks: Decimal
    hours_per_week: Decimal
    utilization: Utilization
    m_role: Decimal
    core_unit: Decimal
    premium_unit: Decimal
    standard_unit: Decimal
    feasible: bool
    advice: str | None = None
    flags: tuple[str, ...] = ()


def billed(plan: Plan, hours: Decimal, resources: int) -> Decimal:
    return hours * (1 + plan.coordination * (resources - 1))


def rate(
    scope_hours: Decimal,
    capacity: CapacityPlan,
    plan: Plan,
    *,
    m_role: Decimal = Decimal(1),
    floor_weeks: Decimal | None = None,
) -> Rate:
    """Pace mode (sections 5.1-5.3). ``floor_weeks`` is the critical-path floor (none at estimate depth)."""
    if capacity.hours_per_resource_week is None:
        raise SlidingRateError("rate() prices pace mode; use budget_rate() for a weekly budget")
    if scope_hours <= 0:
        raise SlidingRateError("scope hours must be greater than 0")
    hpr = capacity.hours_per_resource_week
    r = capacity.resources
    billed_hours = billed(plan, scope_hours, r)
    weeks = billed_hours / (r * hpr)
    if floor_weeks is not None and floor_weeks > weeks:
        weeks = floor_weeks
    hours_per_week = billed_hours / weeks
    util = utilization(plan, hours_per_week, r, billed_hours, capacity.commitment)
    core = core_unit(plan, util.u, capacity.payment_terms, m_role)
    feasible = hpr <= plan.hpr_max + FEASIBILITY_SLACK
    return Rate(
        scope_hours=scope_hours,
        billed_hours=billed_hours,
        weeks=weeks,
        hours_per_week=hours_per_week,
        utilization=util,
        m_role=m_role,
        core_unit=core,
        premium_unit=tier_unit(plan, core, "premium"),
        standard_unit=standard_unit(plan),
        feasible=feasible,
        advice=None if feasible else "add resources: the pace is above the maximum hours per resource per week",
        flags=capacity_flags(plan, r),
    )


# --- Role mix, fee and change orders (sections 5.3-5.4, 5.7) -----------------------------


def m_role(role_hours: dict[str, Decimal], plan: Plan) -> Decimal:
    """sum share_r (1 + w_r) / sum standard_share_r (1 + w_r): the standard mix gives exactly 1."""
    total = sum((role_hours.get(r, Decimal(0)) for r in ROLES), Decimal(0))
    if total <= 0:
        raise SlidingRateError("role mix needs positive base activity hours")
    job = sum((role_hours.get(r, Decimal(0)) / total * (1 + plan.values[f"role.{r}"]) for r in ROLES), Decimal(0))
    standard = sum((plan.values[f"role_standard.{r}"] * (1 + plan.values[f"role.{r}"]) for r in ROLES), Decimal(0))
    return job / standard


@dataclass(frozen=True)
class RequirementHours:
    r_id: str
    hours: Decimal               # displayed hours at the priced percentile (owner lines included)
    premium: bool = False


@dataclass(frozen=True)
class MilestoneInput:
    milestone_id: str
    requirements: tuple[RequirementHours, ...]

    @property
    def hours(self) -> Decimal:
        return sum((r.hours for r in self.requirements), Decimal(0))


def milestone_inputs(groups: list[tuple[str, list[tuple[str, Decimal]]]], premium_r_ids: frozenset[str] = frozenset()) -> list[MilestoneInput]:
    """Adapter from displayed milestone -> (R-id, hours) groups to engine input."""
    return [
        MilestoneInput(mid, tuple(RequirementHours(r, h, r in premium_r_ids) for r, h in reqs))
        for mid, reqs in groups
    ]


def single_milestone(hours: Decimal) -> list[MilestoneInput]:
    """A job without milestones: fee = money(unit x billed hours)."""
    return [MilestoneInput("M1", (RequirementHours("ALL", hours),))]


@dataclass(frozen=True)
class Fee:
    milestone_prices: dict[str, Decimal]
    subtotal: Decimal
    minimum_fee_line: Decimal
    fee: Decimal


def compute_fee(milestones: list[MilestoneInput], r: Rate, resources: int, plan: Plan) -> Fee:
    """Milestone price = money(sum_R unit(tier_R) x displayed R hours x coordination factor);
    fee = sum of milestone prices, raised to 10 x core unit when that binds (hard term, D-P2)."""
    factor = 1 + plan.coordination * (resources - 1)
    prices = {
        m.milestone_id: money(sum(((r.premium_unit if q.premium else r.core_unit) * q.hours * factor for q in m.requirements), Decimal(0)))
        for m in milestones
    }
    subtotal = sum(prices.values(), Decimal(0))
    minimum = plan.minimum_fee_units * r.core_unit
    line = max(Decimal(0), minimum - subtotal)
    return Fee(prices, subtotal, line, subtotal + line)


def change_order_price(hours: Decimal, resources_frozen: int, unit_frozen: Decimal, plan: Plan) -> Decimal:
    """money(round_half_up(hours x (1 + coordination x (R_frozen - 1)), 0.1) x unit_frozen)."""
    return money(round_tenth(billed(plan, hours, resources_frozen)) * unit_frozen)


def removal_credit_after_start(credit: Decimal, logged_hours: Decimal, unit_frozen: Decimal) -> Decimal:
    """Planning-suite 9.3 item 3: the item-1 credit minus logged actual hours x the frozen unit, floored at 0."""
    return max(Decimal(0), credit - money(logged_hours * unit_frozen))


@dataclass(frozen=True)
class Quote:
    capacity: CapacityPlan
    rate: Rate
    milestones: tuple[MilestoneInput, ...]
    fee: Fee


def quote(
    milestones: list[MilestoneInput],
    capacity: CapacityPlan,
    plan: Plan,
    *,
    m_role: Decimal = Decimal(1),
    floor_weeks: Decimal | None = None,
) -> Quote:
    """One complete pace-mode quote. Raises SlidingRateError when the pace is infeasible."""
    if capacity.weekly_budget is not None:
        raise SlidingRateError("weekly-budget plans are quoted by budget_quote()")
    scope = sum((m.hours for m in milestones), Decimal(0))
    r = rate(scope, capacity, plan, m_role=m_role, floor_weeks=floor_weeks)
    if not r.feasible:
        raise SlidingRateError(r.advice or "infeasible capacity plan")
    return Quote(capacity, r, tuple(milestones), compute_fee(milestones, r, capacity.resources, plan))
