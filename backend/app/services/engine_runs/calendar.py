# backend/app/services/engine_runs/calendar.py
"""Engine weeks to calendar dates: 5 working days per engine week, Monday to Friday, minus holidays."""

from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal


def end_date(start: date, weeks: Decimal, holidays: frozenset[date] = frozenset()) -> date:
    """The last working day when work of ``weeks`` engine weeks starts on ``start`` (a weekend start begins Monday)."""
    needed = max(1, int((weeks * 5).to_integral_value(rounding=ROUND_CEILING)))
    day, counted = start, 0
    while True:
        if day.weekday() < 5 and day not in holidays:
            counted += 1
            if counted >= needed:
                return day
        day += timedelta(days=1)


def working_weeks(start: date, end: date, holidays: frozenset[date] = frozenset()) -> Decimal:
    """Working days from ``start`` through ``end`` inclusive (Monday to Friday, minus holidays), in engine weeks of
    five days. An ``end`` before ``start`` gives 0."""
    days, day = 0, start
    while day <= end:
        if day.weekday() < 5 and day not in holidays:
            days += 1
        day += timedelta(days=1)
    return Decimal(days) / 5
