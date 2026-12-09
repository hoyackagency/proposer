"""Plan 2b fields that a stored configuration never had are left out of a dump while they hold their default, so the
content hash of a configuration saved before 2b stays what it was."""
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
            if name in out and out[name] == default and type(out[name]) is type(default):
                del out[name]
        return out
