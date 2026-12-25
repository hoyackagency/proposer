"""A way to estimate: a small record a person fills in and names (17-14 section 2). Code does the arithmetic with fixed
rules (app.services.estimates.calc); there are no free formulas, and no model supplies a number."""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, StringConstraints, WithJsonSchema, model_validator

_STRICT = ConfigDict(extra="forbid")
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,60}$")]
# Exact in the arithmetic, a plain number in JSON, and the same schema for what is sent and what is read.
Num = Annotated[Decimal, PlainSerializer(float, return_type=float, when_used="json"), WithJsonSchema({"type": "number"})]
Based = Literal["story_points", "tshirt", "counted", "stages", "fixed_time", "own"]


class MethodLine(BaseModel):
    """each: `value` hours (or a price) for one. of_line: `value` percent of the line `of`. of_rest: `value` percent of
    everything in the estimate that is not itself such a line. A `value` of None is not filled in yet."""

    model_config = _STRICT

    key: Key
    name: Name
    rule: Literal["each", "of_line", "of_rest"] = "each"
    value: Num | None = Field(default=None, ge=0, le=1_000_000, max_digits=12, decimal_places=4)
    of: Key | None = None


class MethodAI(BaseModel):
    """`times` 3: three hours of work take one. It is the firm's own number, so nothing fills it in, and it counts only
    for the `kinds` of work a person ticked. `included`: the hours already include AI, and nothing is divided."""

    model_config = _STRICT

    times: Num | None = Field(default=None, ge=1, le=20, max_digits=4, decimal_places=2)
    kinds: list[Name] = Field(default_factory=list, max_length=20)
    included: bool = False
    check_hours: Num = Field(default_factory=lambda: Decimal(0), ge=0, le=10_000, max_digits=7, decimal_places=2)


class EstimationMethod(BaseModel):
    model_config = _STRICT

    key: Key
    name: Name
    version: int = Field(default=1, ge=1)
    based_on: Based = "own"
    archived: bool = False
    gives: Literal["hours", "price"] = "hours"
    lines: list[MethodLine] = Field(min_length=1, max_length=40)
    source: Literal["starting", "judgment", "measured"] = "judgment"  # starting: Northstar's 4 hours a point
    allowance_percent: Num = Field(default_factory=lambda: Decimal(0), ge=0, le=200, max_digits=6, decimal_places=2)
    hours_per_week: Num = Field(default_factory=lambda: Decimal(30), gt=0, le=1_000, max_digits=6, decimal_places=2)
    ai: MethodAI | None = None
    explanation: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def _lines_fit(self) -> "EstimationMethod":
        lines = {line.key: line for line in self.lines}
        if len(lines) != len(self.lines):
            raise ValueError("Give each line its own name.")
        for line in self.lines:
            if (line.rule == "of_line") != (line.of is not None):
                raise ValueError(f"Choose the size that {line.name} is a percent of.")
            if line.of is not None and (line.of not in lines or lines[line.of].rule != "each"):
                raise ValueError(f"{line.name} must be a percent of a line that has its own number.")
        if self.gives == "price" and self.ai is not None:
            raise ValueError("An AI speed-up needs hours. This method gives prices.")
        return self


class EstimateItem(BaseModel):
    """One piece of work: a task with its points, a deliverable with its size, or a counted thing."""

    model_config = _STRICT

    key: str = Field(min_length=1, max_length=200)
    name: Name
    line: Key
    quantity: Num | None = Field(default=None, ge=0, le=1_000_000, max_digits=12, decimal_places=2)
    kind: Name | None = None  # kind of work, for the AI speed-up
    group: str | None = Field(default=None, max_length=200)  # the milestone or block it stands in
    # What a person set on one line of the Prices table: an hourly rate of its own (None: the proposal's), and the words
    # its milestone keeps.
    rate: Num | None = Field(default=None, gt=0, le=10_000, max_digits=7, decimal_places=2)
    scope: str | None = Field(default=None, max_length=4000)
    notes: str | None = Field(default=None, max_length=2000)
