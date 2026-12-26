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
    weekday (1 to 4, or -1 for the last)."""

    model_config = ConfigDict(extra="forbid")

    rule: Literal["first", "same_day", "repeat"] = "first"
    day: int | None = Field(default=None, ge=1, le=LAST_DAY)
    every: Literal["week", "2_weeks", "4_weeks", "month"] | None = None
    weekday: int | None = Field(default=None, ge=0, le=6)
    nth: Literal[1, 2, 3, 4, -1] | None = None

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
        return self

    def words(self, fee: bool = False) -> str:
        """The rule as one plain sentence or two, for a page that has no dates to show. `fee`: a fixed monthly fee."""
        part = ("The first and the last one cover only their part of the month." if fee
                else "The first one covers only the part of the month worked.")
        if self.rule == "first":
            return f"Invoices go out on the 1st of each month. {part}"
        if self.rule == "same_day":
            when = ("the same day every month, the day of the month the work starts" if self.day is None
                    else "the last day of each month" if self.day == LAST_DAY else f"day {self.day} of each month")
            return f"Invoices go out on {when}. A first period that is not a whole month is charged by its days."
        if self.every == "month":
            return f"Invoices go out on the {_NTH[self.nth]} {WEEKDAYS[self.weekday]} of each month."
        return f"Invoices go out {_EVERY[self.every]} on {WEEKDAYS[self.weekday]}."
