from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.estimation.methods.plain import Strict, plain_text


def _text(limit: int, what: str):
    def check(value):
        return plain_text(value, limit, what)
    return check


class ComputeUsage(Strict):
    usage_id: str = Field(min_length=1, max_length=120)
    kind: Literal[
        "input_tokens", "output_tokens", "cached_input_tokens", "calls", "retries", "tool_calls",
        "gpu_runtime", "storage", "egress",
    ]
    quantity: Decimal | None = Field(default=None, ge=0)
    unit: str = Field(min_length=1, max_length=40)
    price_id: str | None = Field(default=None, min_length=1, max_length=120)
    basis: str | None = None

    _basis = field_validator("basis")(_text(500, "basis"))

    @model_validator(mode="after")
    def unknown_has_basis(self) -> "ComputeUsage":
        if self.quantity is None and self.basis is None:
            raise ValueError("unknown compute quantity requires a basis note")
        return self


class ComputeBudget(Strict):
    purpose: Literal["proposal", "implementation", "operation"]
    usage: list[ComputeUsage] = []
    allowance: Decimal | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def unique_usage(self) -> "ComputeBudget":
        ids = [entry.usage_id for entry in self.usage]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate compute usage")
        return self
