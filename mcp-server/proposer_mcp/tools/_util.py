"""Small helpers shared by the tool modules."""

from __future__ import annotations

from typing import Any


def compact(**kwargs: Any) -> dict[str, Any]:
    """Return only the keyword arguments that are not None.

    Used to build PATCH/POST bodies so unset optional tool arguments are omitted
    rather than overwriting server-side values with null.
    """
    return {key: value for key, value in kwargs.items() if value is not None}
