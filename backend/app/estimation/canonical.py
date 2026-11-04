"""Canonical JSON and SHA-256 for estimation payloads (stable across key order and whitespace).

Decimal scale IS significant: a Decimal is written as ``str(value)``, so Decimal("1.5") and Decimal("1.50") hash
differently. Normalise values before hashing when two scales must compare equal.
"""

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any


def _convert(value: Any) -> Any:
    if value is None or isinstance(value, (bool, str)):  # bool before int: it is an int subclass
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        raise TypeError("float is not allowed in canonical JSON; use Decimal")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise TypeError(f"non-finite Decimal is not allowed: {value}")
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, "model_dump"):
        return _convert(value.model_dump(mode="json"))
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"dict key must be str, got {type(k).__name__}")
            out[k] = _convert(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_convert(v) for v in value]
    raise TypeError(f"cannot canonicalise {type(value).__name__}")


def canonical_json(value: Any) -> str:
    return json.dumps(_convert(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_of(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
