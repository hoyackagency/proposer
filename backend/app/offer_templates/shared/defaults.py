"""Plan 2b fields that a stored configuration never had are left out of a dump while they hold their default, so the
content hash of a configuration saved before 2b stays what it was."""
from decimal import Decimal
from typing import Any, ClassVar

from pydantic import model_serializer

from app.schemas.gov import StrictModel


class OmitsDefaults(StrictModel):
    """Base for a model with 2b fields. `omit_when` maps a field name to the value at which it is dropped from a dump."""

    omit_when: ClassVar[dict[str, Any]] = {}

    @model_serializer(mode="wrap")
    def _omit_defaults(self, handler):
        out = handler(self)
        for name, default in self.omit_when.items():
            if name in out and _at_default(out[name], default):
                del out[name]
        return out


def _at_default(value: Any, default: Any) -> bool:
    if isinstance(default, Decimal) and isinstance(value, str):  # a JSON dump holds a Decimal as its string
        try:
            return Decimal(value) == default
        except ArithmeticError:
            return False
    return value == default and type(value) is type(default)
