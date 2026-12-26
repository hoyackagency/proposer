"""When monthly invoices go out: one choice of the workspace, and of each proposal made after it."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

LAST_DAY = 31  # `day` for "the last day of the month"
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_NTH = {1: "first", 2: "second", 3: "third", 4: "fourth", -1: "last"}
_EVERY = {"week": "every week", "2_weeks": "every 2 weeks", "4_weeks": "every 4 weeks"}


class InvoiceDays(BaseModel):
    """rule `first`: on the 1st of each month; the first invoice covers only the part of the month worked.
    `same_day`: on `day` of each month, 1 to 28 or 31 for the last day; none is the day of the start date.
    `repeat`: `every` week, 2 weeks or 4 weeks on `weekday` (0 Monday to 6 Sunday), or every month on its `nth`
    weekday (1 to 4, or -1 for the last).
    How a part month is charged: `time_by` for work by the hour (none: by working days) and `fee_by` for a monthly fee
    or item (none: by calendar days). The default is stored as none, so a choice made before this one reads the same."""

    model_config = ConfigDict(extra="forbid")

    rule: Literal["first", "same_day", "repeat"] = "first"
    day: int | None = Field(default=None, ge=1, le=LAST_DAY)
    every: Literal["week", "2_weeks", "4_weeks", "month"] | None = None
    weekday: int | None = Field(default=None, ge=0, le=6)
    nth: Literal[1, 2, 3, 4, -1] | None = None
    time_by: Literal["working_days", "calendar_days"] | None = None
    fee_by: Literal["calendar_days", "working_days"] | None = None

    @model_validator(mode="after")
    def _only_what_the_rule_reads(self) -> "InvoiceDays":
        if self.rule == "same_day" and self.day is not None and 28 < self.day < LAST_DAY:
            raise ValueError("Choose a day from 1 to 28, or the last day of the month.")
        if self.rule == "repeat":
            if self.every is None or self.weekday is None:
                raise ValueError("Choose how often and on which weekday.")
            if self.every == "month" and self.nth is None:
                raise ValueError("Choose which weekday of the month: the first, second, third, fourth or last.")
        if self.rule != "same_day":
            self.day = None
        if self.rule != "repeat":
            self.every = self.weekday = None
        if self.rule != "repeat" or self.every != "month":
            self.nth = None
        if self.time_by == "working_days":
            self.time_by = None
        if self.fee_by == "calendar_days":
            self.fee_by = None
        return self

    def words(self, fee: bool = False) -> str:
        """The rule as one plain sentence or two, for a page that has no dates to show. `fee`: a fixed monthly fee. How a
        part month is charged is named only where it is not the default."""
        by = ((self.fee_by if fee else self.time_by) or "").replace("_", " ")  # "calendar days", "working days" or nothing
        part = ("The first and the last one cover only their part of the month" if fee
                else "The first one covers only the part of the month worked")
        if self.rule == "first":
            return f"Invoices go out on the 1st of each month. {part}{f', by {by}' if by else ''}."
        if self.rule == "same_day":
            when = ("the same day every month, the day of the month the work starts" if self.day is None
                    else "the last day of each month" if self.day == LAST_DAY else f"day {self.day} of each month")
            return f"Invoices go out on {when}. A first period that is not a whole month is charged by its {by or 'days'}."
        each = f" A part month is charged by {by}." if by else ""
        if self.every == "month":
            return f"Invoices go out on the {_NTH[self.nth]} {WEEKDAYS[self.weekday]} of each month.{each}"
        return f"Invoices go out {_EVERY[self.every]} on {WEEKDAYS[self.weekday]}.{each}"
