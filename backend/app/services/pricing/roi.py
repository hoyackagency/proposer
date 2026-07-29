"""Python port of Thunderstaff's shared/roi-economics.ts primitives.

The TypeScript source parses untrusted report input with parseRoiInputs, which
applies no coercion and no defaults -- bad input yields null. That strictness is
the point: an ROI table with invented inputs is worse than no ROI table. This
port mirrors it, returning None so the caller omits the section with a note.
"""

from app.schemas.thunderstaff import ThunderstaffRoi
from app.services.pricing.thunderstaff import money

WORK_DAYS_PER_MONTH = 20
ANNUAL_HOURS = 2080
BURDEN_MULTIPLIER = 1.3

# Bounds mirrored from roi-economics.ts.
MAX_HOURLY_RATE = 1_000
MIN_SALARY_RATE = 2_080
MAX_SALARY_RATE = 2_080_000
MAX_EMPLOYEES = 1_000
MAX_WASTED_HOURS_PER_DAY = 6


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def compute_roi(
    basis: str,
    rate: float,
    employees: int,
    wasted_hrs_per_day: float,
    monthly_cost: float,
    setup_fee: float,
    already_burdened: bool = False,
) -> ThunderstaffRoi | None:
    """Labor-savings ROI, or None when discovery did not supply valid inputs."""
    if basis not in ("hourly", "salary"):
        return None
    if not _is_number(rate) or not _is_number(monthly_cost) or not _is_number(setup_fee):
        return None
    if basis == "hourly" and not (0 < rate <= MAX_HOURLY_RATE):
        return None
    if basis == "salary" and not (MIN_SALARY_RATE <= rate <= MAX_SALARY_RATE):
        return None
    if isinstance(employees, bool) or not isinstance(employees, int) or not (0 < employees <= MAX_EMPLOYEES):
        return None
    if not _is_number(wasted_hrs_per_day) or not (0 < wasted_hrs_per_day <= MAX_WASTED_HOURS_PER_DAY):
        return None
    if monthly_cost < 0 or setup_fee < 0:
        return None

    hourly = rate / ANNUAL_HOURS if basis == "salary" else rate
    burdened_hourly = money(hourly if already_burdened else hourly * BURDEN_MULTIPLIER)

    recaptured_hrs_month = employees * wasted_hrs_per_day * WORK_DAYS_PER_MONTH
    monthly_savings = money(recaptured_hrs_month * burdened_hourly)
    net_monthly = money(monthly_savings - monthly_cost)
    annual_savings = money(net_monthly * 12)
    payback_months = money(setup_fee / net_monthly) if net_monthly > 0 else None

    return ThunderstaffRoi(
        basis=basis,
        burdened_hourly=burdened_hourly,
        employees=employees,
        wasted_hrs_per_day=float(wasted_hrs_per_day),
        recaptured_hrs_month=float(recaptured_hrs_month),
        monthly_savings=monthly_savings,
        monthly_cost=money(monthly_cost),
        net_monthly=net_monthly,
        annual_savings=annual_savings,
        payback_months=payback_months,
    )
