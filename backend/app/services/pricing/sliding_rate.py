"""Sliding capacity rate engine (docs/pricing-engine-spec.md v1.1, sections 3-6 and 10).

Pure functions, Decimal only, no I/O beyond the constants registry. The unit
rate is computed from the client's capacity choice and the v1.4 operating plan;
it is never typed and never overridden. The float helper
``services/pricing/money.money`` is deliberately not used here.
"""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.estimation.engine.uncertainty import STATES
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


def coordination_factor(plan: Plan, resources: int) -> Decimal:
    """1 + coordination x (R - 1): the hours allowance for each resource beyond the first (sections 5.1, 5.4).
    The one place the factor is written: billed hours, milestone prices and milestone durations all use it."""
    return 1 + plan.coordination * (resources - 1)


def billed(plan: Plan, hours: Decimal, resources: int) -> Decimal:
    return hours * coordination_factor(plan, resources)


ADD_RESOURCES = "add resources"  # section 5.1: an over-pace plan gets this advice instead of a quote
PACE_ABOVE_MAXIMUM = "the pace is above the maximum hours per resource per week"
BUDGET_ABOVE_MAXIMUM = "the budget buys more hours per resource than the maximum pace"


def add_resources_advice(feasible: bool, cause: str) -> str | None:
    """The one "add resources" advice for an infeasible plan; None when the plan is feasible."""
    return None if feasible else f"{ADD_RESOURCES}: {cause}"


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
        advice=add_resources_advice(feasible, PACE_ABOVE_MAXIMUM),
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
    fee = sum of milestone prices, raised to 10 x core unit when that binds (hard term, D-P2).
    Milestone ids must be unique: prices are keyed by id, so a repeated id would drop a milestone's price.
    Every milestone must carry hours and no R-id may carry negative hours: a zero-hour milestone would issue a
    $0.00 balance invoice, or -$0.01 when it is the last milestone and absorbs the cents (section 5.5)."""
    ids = [m.milestone_id for m in milestones]
    duplicates = sorted({mid for mid in ids if ids.count(mid) > 1})
    if duplicates:
        raise SlidingRateError(f"duplicate milestone id(s): {', '.join(duplicates)}")
    for m in milestones:
        negative = [q.r_id for q in m.requirements if q.hours < 0]
        if negative:
            raise SlidingRateError(f"negative hours for {', '.join(negative)} in milestone {m.milestone_id}")
        if m.hours <= 0:
            raise SlidingRateError(f"milestone {m.milestone_id} has no hours to price")
    factor = coordination_factor(plan, resources)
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


# --- Budget mode and the capacity menu (sections 5.6, 6) ---------------------------------


def cadence_blocks(weeks: Decimal, plan: Plan) -> int:
    """max(1, ceil(round(weeks / 2, 9)))."""
    return max(1, int(roundup(weeks / plan.block_weeks)))


def _budget_fixed_point(budget: Decimal, resources: int, commitment: str, payment_terms: str, m_role: Decimal, plan: Plan, committed) -> tuple[Decimal, Decimal, bool]:
    """Steps 1-3 of section 5.6. ``committed(h)`` gives the committed hours at weekly hours h."""

    def unit_at(h: Decimal) -> Decimal:
        util = utilization(plan, h, resources, committed(h), commitment)
        return core_unit(plan, util.u, payment_terms, m_role)

    h = budget / roundup(cost(plan, plan.u_min) / (1 - plan.m_b))
    for _ in range(int(plan.budget_iterations)):
        h = budget / unit_at(h)
    unit = unit_at(h)
    h = budget / unit
    return h, unit, unit_at(h) == unit


def budget_rate(scope_hours: Decimal, capacity: CapacityPlan, plan: Plan, *, m_role: Decimal = Decimal(1), floor_weeks: Decimal | None = None) -> Rate:
    """The client sets a weekly budget for known scope; R is fixed (section 5.6).

    Feasibility is judged on the pace the budget buys, h / R before any floor: that is the budget's hpr,
    and section 5.1 makes hpr > hpr_max infeasible. This matches rate(), which judges the input pace. A floor
    lowers the average pace but cannot make an over-pace budget feasible. The floored h is never higher, so
    the post-floor check of step 5 is implied."""
    if capacity.weekly_budget is None:
        raise SlidingRateError("budget_rate() needs a weekly_budget")
    if scope_hours <= 0:
        raise SlidingRateError("scope hours must be greater than 0")
    resources = capacity.resources
    billed_hours = billed(plan, scope_hours, resources)
    h, unit, converged = _budget_fixed_point(
        capacity.weekly_budget, resources, capacity.commitment, capacity.payment_terms, m_role, plan, lambda _h: billed_hours
    )
    feasible = h / resources <= plan.hpr_max + FEASIBILITY_SLACK  # the pace the budget buys, before step 4
    weeks = billed_hours / h
    if floor_weeks is not None and floor_weeks > weeks:
        weeks = floor_weeks
        h = billed_hours / weeks
        unit = core_unit(plan, utilization(plan, h, resources, billed_hours, capacity.commitment).u, capacity.payment_terms, m_role)
    util = utilization(plan, h, resources, billed_hours, capacity.commitment)
    return Rate(
        scope_hours=scope_hours,
        billed_hours=billed_hours,
        weeks=weeks,
        hours_per_week=h,
        utilization=util,
        m_role=m_role,
        core_unit=unit,
        premium_unit=tier_unit(plan, unit, "premium"),
        standard_unit=standard_unit(plan),
        feasible=feasible,
        advice=add_resources_advice(feasible, BUDGET_ABOVE_MAXIMUM),
        flags=capacity_flags(plan, resources) + (() if converged else ("budget_did_not_converge",)),
    )


def budget_quote(milestones: list[MilestoneInput], capacity: CapacityPlan, plan: Plan, *, m_role: Decimal = Decimal(1), floor_weeks: Decimal | None = None) -> Quote:
    scope = sum((m.hours for m in milestones), Decimal(0))
    r = budget_rate(scope, capacity, plan, m_role=m_role, floor_weeks=floor_weeks)
    if not r.feasible:
        raise SlidingRateError(r.advice or "infeasible budget")
    return Quote(capacity, r, tuple(milestones), compute_fee(milestones, r, capacity.resources, plan))


def retainer_rate(weekly_budget: Decimal, resources: int, weeks: Decimal, plan: Plan, *, commitment: str = "term", payment_terms: str = "standard", m_role: Decimal = Decimal(1)) -> Rate:
    """The sheet's retainer: committed hours are h x weeks inside the fixed point."""
    h, unit, converged = _budget_fixed_point(weekly_budget, resources, commitment, payment_terms, m_role, plan, lambda x: x * weeks)
    billed_hours = h * weeks
    feasible = h / resources <= plan.hpr_max + FEASIBILITY_SLACK
    return Rate(
        scope_hours=billed_hours,
        billed_hours=billed_hours,
        weeks=weeks,
        hours_per_week=h,
        utilization=utilization(plan, h, resources, billed_hours, commitment),
        m_role=m_role,
        core_unit=unit,
        premium_unit=tier_unit(plan, unit, "premium"),
        standard_unit=standard_unit(plan),
        feasible=feasible,
        advice=add_resources_advice(feasible, BUDGET_ABOVE_MAXIMUM),
        flags=capacity_flags(plan, resources) + (() if converged else ("budget_did_not_converge",)),
    )


@dataclass(frozen=True)
class MenuRow:
    option_id: str
    capacity: CapacityPlan
    quote: Quote | None
    selectable: bool
    subject_to_hiring: bool = False
    advice: str | None = None
    vs_standard_pct: Decimal | None = None
    fee_per_block: Decimal | None = None


def _row_floor_weeks(capacity: CapacityPlan, milestones: list[MilestoneInput], plan: Plan, m_role: Decimal,
                     critical_path_hours: Decimal | None) -> Decimal | None:
    """Section 5.1: critical_path_floor_weeks = critical-path hours / hpr, at this row's own pace.
    A budget row's hpr is the pace its budget buys before any floor: h / R (section 5.6 steps 1-3).
    When that pace is above hpr_max, budget_rate() marks the plan infeasible whatever the floor and
    budget_quote() refuses it, so _row() shows an unselectable "add resources" row: a critical path never
    turns that refusal into a selectable row."""
    if critical_path_hours is None:
        return None
    if capacity.hours_per_resource_week is not None:
        return critical_path_hours / capacity.hours_per_resource_week
    scope = sum((m.hours for m in milestones), Decimal(0))
    hpr = budget_rate(scope, capacity, plan, m_role=m_role).hours_per_week / capacity.resources
    return critical_path_hours / hpr


def _row(option_id: str, capacity: CapacityPlan, milestones: list[MilestoneInput], plan: Plan, m_role: Decimal,
         critical_path_hours: Decimal | None, depth: str, available_resources: int | None) -> MenuRow:
    if depth == "estimate" and capacity.resources > 1:
        return MenuRow(option_id, capacity, None, False, advice="two or more resources need full depth (critical-path floor)")
    try:
        floor_weeks = _row_floor_weeks(capacity, milestones, plan, m_role, critical_path_hours)
        q = (budget_quote if capacity.weekly_budget is not None else quote)(milestones, capacity, plan, m_role=m_role, floor_weeks=floor_weeks)
    except SlidingRateError as exc:
        return MenuRow(option_id, capacity, None, False, advice=str(exc))
    hiring = available_resources is not None and capacity.resources > available_resources
    review = "team_over_4" in q.rate.flags
    vs_standard = ((q.rate.core_unit / q.rate.standard_unit - 1) * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    per_block = money(q.fee.fee / cadence_blocks(q.rate.weeks, plan))
    if hiring:
        advice = "subject to hiring: needs owner approval before signature"
    elif review:
        advice = "more than 4 resources: needs owner review before signature (ISBSG row held at 1-4)"
    else:
        advice = None
    return MenuRow(option_id, capacity, q, not (hiring or review), hiring, advice, vs_standard, per_block)


MENU_DEPTHS = ("estimate", "full")


def capacity_menu(
    milestones: list[MilestoneInput],
    plan: Plan,
    *,
    depth: Literal["estimate", "full"],
    m_role: Decimal = Decimal(1),
    requested: CapacityPlan | None = None,
    available_resources: int | None = None,
    critical_path_hours: Decimal | None = None,
    invoice_schedule: Literal["cadence", "milestone"] = "cadence",
) -> list[MenuRow]:
    """R = 1, 2, 3 at the default pace, term, standard terms (R = 1 only at estimate depth),
    then the client's requested option (a pace row or a budget row), if any (section 6).

    ``critical_path_hours`` is the longest dependency path in story hours at the priced percentile
    (none at estimate depth). Each row's floor in weeks is derived from it at that row's own pace
    (section 5.1), so it cannot bind at R = 1, where billed hours >= critical-path hours.

    ``depth`` must be "estimate" or "full"; anything else raises SlidingRateError. At depth "full", phase-2
    callers must pass ``critical_path_hours`` (Decimal(0) when there are no dependencies): without it the
    R >= 2 rows are priced with no critical-path floor. That requirement is not enforced yet."""
    if depth not in MENU_DEPTHS:
        raise SlidingRateError(f"unknown menu depth {depth!r}: use one of {', '.join(MENU_DEPTHS)}")
    rows = []
    defaults = []
    for resources in ((1,) if depth == "estimate" else (1, 2, 3)):
        cap = CapacityPlan(resources=resources, hours_per_resource_week=plan.hpr_default, invoice_schedule=invoice_schedule)
        defaults.append(cap)
        rows.append(_row(f"R{resources}", cap, milestones, plan, m_role, critical_path_hours, depth, available_resources))
    if requested is not None and requested not in defaults:
        option_id = "budget" if requested.weekly_budget is not None else "requested"
        rows.append(_row(option_id, requested, milestones, plan, m_role, critical_path_hours, depth, available_resources))
    return rows


# --- Invoice schedules, reductions and the unit schedule (sections 5.5, 5.7, 7.3) ----------

REDUCTIONS_ENABLED = False  # O-P1: ships behind a flag until reprice_on_reduction is available
UNIT_SCHEDULE_TOLERANCE = Decimal("1E-12")
UNIT_SCHEDULE_PLACES = Decimal("0.000001")


@dataclass(frozen=True)
class Invoice:
    label: str
    amount: Decimal
    due: str


def _split_equal(total: Decimal, n: int) -> list[Decimal]:
    each = money(total / n)
    return [each] * (n - 1) + [total - each * (n - 1)]


def invoice_schedule(q: Quote, plan: Plan, schedule: str | None = None) -> list[Invoice]:
    """20% deposit at signature, then the balance by cadence or by milestone; prepaid is one invoice.
    Every schedule sums to the fee to the cent."""
    schedule = schedule or q.capacity.invoice_schedule
    fee = q.fee.fee
    if q.capacity.payment_terms == "prepaid":
        return [Invoice("Prepaid fee", fee, "signature")]
    deposit = money(plan.deposit * fee)
    balance = fee - deposit
    invoices = [Invoice("Deposit", deposit, "signature")]
    if schedule == "cadence":
        n = cadence_blocks(q.rate.weeks, plan)
        invoices += [Invoice(f"Block {k}", amount, f"start of block {k}") for k, amount in enumerate(_split_equal(balance, n), start=1)]
        return invoices
    if schedule != "milestone":
        raise SlidingRateError(f"unknown invoice schedule {schedule!r}")
    ids = list(q.fee.milestone_prices)
    balances = [money((1 - plan.deposit) * q.fee.milestone_prices[mid]) for mid in ids[:-1]]
    balances.append(balance - sum(balances, Decimal(0)))
    factor = coordination_factor(plan, q.capacity.resources)
    for m, amount in zip(q.milestones, balances):
        weeks = m.hours * factor / q.rate.hours_per_week
        if weeks <= plan.milestone_short_weeks:
            invoices.append(Invoice(f"{m.milestone_id} balance", amount, f"acceptance of {m.milestone_id}"))
            continue
        final = money(plan.milestone_final_share * amount)
        progress = _split_equal(amount - final, cadence_blocks(weeks, plan))
        invoices += [Invoice(f"{m.milestone_id} progress {k}", part, f"{m.milestone_id} block {k}") for k, part in enumerate(progress, start=1)]
        invoices.append(Invoice(f"{m.milestone_id} acceptance", final, f"acceptance of {m.milestone_id}"))
    return invoices


def milestone_balances(invoices: list[Invoice], milestone_ids: list[str]) -> dict[str, Decimal]:
    return {mid: sum((i.amount for i in invoices if i.label.startswith(f"{mid} ")), Decimal(0)) for mid in milestone_ids}


def reduction_true_up(unit_frozen: Decimal, unit_requoted: Decimal, delivered_billed_hours: Decimal, *, enabled: bool | None = None) -> Decimal:
    """max(0, (re-quoted unit - frozen unit) x delivered billed hours); only when the client changes
    the committed capacity plan itself. Disabled until O-P1 closes: ``enabled`` defaults to the module's
    REDUCTIONS_ENABLED flag, read at call time."""
    if enabled is None:
        enabled = REDUCTIONS_ENABLED
    if not enabled:
        raise SlidingRateError("capacity-reduction true-up is disabled until O-P1 closes")
    return money(max(Decimal(0), (unit_requoted - unit_frozen) * delivered_billed_hours))


@dataclass(frozen=True)
class UnitStep:
    unit: Decimal
    u_from: Decimal
    u_to: Decimal


def unit_schedule(plan: Plan, payment_terms: str = "standard", tier: str = "core", m_role: Decimal = Decimal(1)) -> list[UnitStep]:
    """unit_schedule.csv rows: the utilization interval that yields each whole-dollar unit.
    Boundaries are bisected to 1e-12 and stored rounded up to 1e-6, so the unit at u_from is the row's unit."""

    def unit_at(u: Decimal) -> Decimal:
        return tier_unit(plan, core_unit(plan, u, payment_terms, m_role), tier)

    steps: list[UnitStep] = []
    start, current = plan.u_min, unit_at(plan.u_min)
    while unit_at(plan.u_max) != current:
        low, high = start, plan.u_max
        while high - low > UNIT_SCHEDULE_TOLERANCE:
            mid = (low + high) / 2
            if unit_at(mid) < current:
                high = mid
            else:
                low = mid
        boundary = high.quantize(UNIT_SCHEDULE_PLACES, rounding=ROUND_CEILING)
        steps.append(UnitStep(current, start, boundary))
        start, current = boundary, unit_at(boundary)
    steps.append(UnitStep(current, start, plan.u_max))
    return steps


# --- Client and internal projections, Initial Concept (sections 6, 7.2, 8) ----------------

INTERNAL_KEYS = frozenset({"cost_per_hour", "margin", "gross_margin", "stress_margin", "m_u", "m_eff", "advisory_flags", "distance_from_proven_price"})
NO_PRICE_STATES = frozenset({"ic"})  # planning-suite 6.7.2 and 9.1: no fixed price and no not-to-exceed at IC
# planning-suite 4.1 and 6.7.2: the priced state is a recorded state other than IC, or rc_on_signature
PRICED_STATES = (frozenset(STATES) - NO_PRICE_STATES) | {"rc_on_signature"}
PERCENT = Decimal("0.0001")


def _s(value: Decimal) -> str:
    return str(value)


@dataclass(frozen=True)
class BudgetaryRange:
    low_hours: Decimal
    high_hours: Decimal
    standard_unit: Decimal
    low: Decimal
    high: Decimal
    label: str = "budgetary"


def budgetary_range(p20_hours: Decimal, p80_hours: Decimal, plan: Plan) -> BudgetaryRange:
    """Initial Concept: only the displayed P20-P80 hours at the standard unit, labelled budgetary."""
    unit = standard_unit(plan)
    return BudgetaryRange(p20_hours, p80_hours, unit, money(p20_hours * unit), money(p80_hours * unit))


def client_view(q: Quote, plan: Plan) -> dict[str, Any]:
    """What may appear in client output and pricing.json: never cost, margin, stress or advisories."""
    schedules = ["prepaid"] if q.capacity.payment_terms == "prepaid" else ["cadence", "milestone"]
    r = q.rate
    return {
        "plan_version": "v1.4",
        "capacity": q.capacity.model_dump(mode="json"),
        "scope_hours": _s(r.scope_hours),
        "billed_hours": _s(r.billed_hours),
        "weeks": _s(r.weeks.quantize(CENT, rounding=ROUND_HALF_UP)),
        "hours_per_week": _s(r.hours_per_week.quantize(CENT, rounding=ROUND_HALF_UP)),
        "fill": _s(r.utilization.fill.quantize(PERCENT, rounding=ROUND_HALF_UP)),
        "scale": _s(r.utilization.scale.quantize(PERCENT, rounding=ROUND_HALF_UP)),
        "term": _s(r.utilization.term.quantize(PERCENT, rounding=ROUND_HALF_UP)),
        "utilization": _s(r.utilization.u.quantize(PERCENT, rounding=ROUND_HALF_UP)),
        "m_role": _s(r.m_role.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)),
        "standard_unit": _s(r.standard_unit),
        "unit": _s(r.core_unit),
        "premium_unit": _s(r.premium_unit),
        "milestone_prices": {k: _s(v) for k, v in q.fee.milestone_prices.items()},
        "minimum_fee_line": _s(q.fee.minimum_fee_line),
        "fee": _s(q.fee.fee),
        "flags": list(r.flags),
        "invoices": {
            name: [{"label": i.label, "amount": _s(i.amount), "due": i.due} for i in invoice_schedule(q, plan, None if name == "prepaid" else name)]
            for name in schedules
        },
    }


def menu_row_view(row: MenuRow, plan: Plan) -> dict[str, Any]:
    """One capacity-menu row as the client sees it (section 6)."""
    return {
        "option_id": row.option_id,
        "capacity": row.capacity.model_dump(mode="json"),
        "selectable": row.selectable,
        "subject_to_hiring": row.subject_to_hiring,
        "advice": row.advice,
        "vs_standard_pct": None if row.vs_standard_pct is None else _s(row.vs_standard_pct),
        "fee_per_block": None if row.fee_per_block is None else _s(row.fee_per_block),
        "quote": None if row.quote is None else client_view(row.quote, plan),
    }


def internal_view(q: Quote, plan: Plan) -> dict[str, Any]:
    """Owner-only view (section 8). Never attached, never returned without internal=true."""
    u = q.rate.utilization.u
    unit = q.rate.core_unit
    c = cost(plan, u)
    direct = plan.D_fix / (plan.C * u) + plan.V / (plan.C * plan.u_target)
    margin = 1 - c / unit
    stress = 1 - cost(plan, u - plan.stress_haircut) / unit
    m_u = 1 - c / p_star(plan, u)
    m_eff = 1 - (1 - m_u) / (1 + plan.surcharge(q.capacity.payment_terms))
    flags = []
    if margin < plan.values["advisory.survivable_margin"]:
        flags.append("margin_below_survivable")
    if stress < plan.values["advisory.stress_margin"]:
        flags.append("stress_margin_low")
    if q.fee.subtotal < plan.values["advisory.min_engagement_units"] * unit:
        flags.append("below_minimum_engagement_suggest_bundling")
    if unit > plan.values["advisory.upwork_expert_top"]:
        flags.append("above_upwork_expert_top")
    if not plan.values["advisory.market_slot_low"] <= unit <= plan.values["advisory.market_slot_high"]:
        flags.append("outside_market_slot")
    return {
        "cost_per_hour": _s(c.quantize(CENT, rounding=ROUND_HALF_UP)),
        "margin": _s(margin.quantize(PERCENT, rounding=ROUND_HALF_UP)),
        "gross_margin": _s((1 - direct / unit).quantize(PERCENT, rounding=ROUND_HALF_UP)),
        "stress_margin": _s(stress.quantize(PERCENT, rounding=ROUND_HALF_UP)),
        "m_u": _s(m_u.quantize(PERCENT, rounding=ROUND_HALF_UP)),
        "m_eff": _s(m_eff.quantize(PERCENT, rounding=ROUND_HALF_UP)),
        "advisory_flags": flags,
        "distance_from_proven_price": _s(unit - plan.values["advisory.proven_price"]),
    }


def _check_states(by_state: dict[str, Any], argument: str) -> None:
    refused = sorted(set(by_state) & NO_PRICE_STATES)
    if refused:
        raise SlidingRateError(f"no price is issued at Initial Concept ({', '.join(refused)}); use budgetary_range()")
    unknown = sorted(repr(state) for state in set(by_state) - PRICED_STATES)
    if unknown:
        raise SlidingRateError(
            f"unknown maturity state(s) {', '.join(unknown)} in {argument}: priced states are {', '.join(sorted(PRICED_STATES))}; "
            "Initial Concept is never priced (use budgetary_range())"
        )


def _keys(obj: Any) -> Iterator[Any]:
    """Every dict key in a JSON-like document, at any depth."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from _keys(value)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            yield from _keys(value)


def pricing_documents(
    quotes_by_state: dict[str, Quote],
    plan: Plan,
    *,
    menus_by_state: dict[str, list[MenuRow]] | None = None,
    budgetary: BudgetaryRange | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(pricing.json, pricing_internal.json): one complete quote per offered maturity state, with its menu.
    State keys are allow-listed to PRICED_STATES: a state in NO_PRICE_STATES is refused, because Initial
    Concept gets only the budgetary range, and so is any other key, so no other spelling of IC is priced.
    The client document is checked at run time for INTERNAL_KEYS at any depth (pricing-engine 7.2), and the
    internal document holds a copy of each client quote, so editing one document never changes the other."""
    _check_states(quotes_by_state, "quotes_by_state")
    _check_states(menus_by_state or {}, "menus_by_state")
    client: dict[str, Any] = {"plan_version": "v1.4", "quotes": {}}
    for state, q in quotes_by_state.items():
        view = client_view(q, plan)
        if menus_by_state and state in menus_by_state:
            view["menu"] = [menu_row_view(row, plan) for row in menus_by_state[state]]
        client["quotes"][state] = view
    if budgetary is not None:
        client["budgetary"] = {
            "label": budgetary.label,
            "low_hours": _s(budgetary.low_hours),
            "high_hours": _s(budgetary.high_hours),
            "standard_unit": _s(budgetary.standard_unit),
            "low": _s(budgetary.low),
            "high": _s(budgetary.high),
        }
    leaked = sorted(set(_keys(client)) & INTERNAL_KEYS)
    if leaked:
        raise SlidingRateError(f"internal field(s) in client pricing output: {', '.join(leaked)}")
    internal = {
        "plan_version": "v1.4",
        "quotes": {state: {"client": deepcopy(client["quotes"][state]), "internal": internal_view(q, plan)} for state, q in quotes_by_state.items()},
    }
    return client, internal
