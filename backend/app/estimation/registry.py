"""Constants registry (planning-suite spec 13.1-13.2).

Every number the estimator or the pricing engine uses lives in a committed YAML
file as a quoted decimal string with a provenance class, a verification status,
a client-facing flag and a disclosure value. The loader refuses anything else:
float or int values, unknown classes, missing fields, duplicate ids, and
client-facing flags that the verification status does not support.
"""

from __future__ import annotations

import ast
import operator
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable

import yaml

CLASSES = frozenset({"STANDARD", "RESEARCH", "MEASURED", "POLICY", "DERIVED"})
VERIFICATIONS = frozenset({"verified_primary", "verified_secondary", "unverified", "owner_approved"})
DISCLOSURES = frozenset({"client", "internal"})
REQUIRED_KEYS = ("id", "class", "verification", "client_facing_allowed", "disclosure")
OWNER_APPROVAL_KEYS = ("approved_by", "approved_on", "plan_version")
FORMULA_PRECISION = 50
# Fixed contexts, independent of the caller's ambient decimal context, so a formula
# constant has one value per process no matter who loads the registry first (2.4).
FORMULA_CONTEXT = Context(prec=FORMULA_PRECISION, rounding=ROUND_HALF_EVEN)
RESULT_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


class RegistryError(ValueError):
    """A constants file breaks the registry contract; never fall back to a guess."""


def evaluate_formula(text: str) -> Decimal:
    """Evaluate +, -, *, / and parentheses over decimal literals, exactly as written.

    Literals are read from the source text, never through float. The arithmetic
    runs at ``FORMULA_PRECISION`` (50) significant digits in ``FORMULA_CONTEXT`` and
    the result is rounded once to 28 significant digits (half-even) by
    ``RESULT_CONTEXT``; neither step reads the caller's decimal context, so
    ``1 - 1 / 1.2608`` is always ``0.2068527918781725888324873096``.
    """
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise RegistryError(f"formula {text!r} is not an arithmetic expression") from exc

    def ev(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -ev(node.operand)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Decimal(ast.get_source_segment(text, node))
        raise RegistryError(f"formula {text!r} may only use numbers, + - * / and parentheses")

    with localcontext(FORMULA_CONTEXT):
        result = ev(tree)
    return RESULT_CONTEXT.plus(result)


def _freeze(value: Any) -> Any:
    """A read-only copy of a YAML value: mappings become mapping proxies, lists tuples."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    """The plain dict-and-list form of a frozen value, so JSON output is unchanged."""
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


@dataclass(frozen=True)
class Constant:
    id: str
    value: Decimal
    provenance_class: str
    verification: str
    client_facing_allowed: bool
    disclosure: str
    open_item: str | None = None
    formula: str | None = None
    unit: str | None = None
    source_id: str | None = None
    locator: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # registry() is shared by every caller in the process and the engine reads extra
        # (pdr.py: vintage_end decides whether the AI adjustment applies), so extra is a
        # read-only copy: a caller that writes to it gets a TypeError, not a changed estimate.
        object.__setattr__(self, "extra", _freeze(self.extra))

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        # A mapping proxy cannot be pickled or deep-copied; rebuild through __init__ instead.
        args = (_thaw(self.extra) if f.name == "extra" else getattr(self, f.name) for f in fields(self))
        return (type(self), tuple(args))

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "value": str(self.value),
            "class": self.provenance_class,
            "verification": self.verification,
            "client_facing_allowed": self.client_facing_allowed,
            "disclosure": self.disclosure,
            "open_item": self.open_item,
        }
        for key in ("formula", "unit", "source_id", "locator"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        out.update(_thaw(self.extra))
        return out


def _parse_value(entry_id: str, raw: Any) -> Decimal:
    if not isinstance(raw, str):
        raise RegistryError(
            f"{entry_id}: value must be a quoted decimal string, got {type(raw).__name__} {raw!r}"
        )
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise RegistryError(f"{entry_id}: value {raw!r} is not a decimal") from exc
    if not value.is_finite():
        raise RegistryError(f"{entry_id}: value {raw!r} is not finite")
    return value


def _build_constant(entry: dict[str, Any], origin: str) -> Constant:
    missing = [key for key in REQUIRED_KEYS if key not in entry]
    if missing:
        raise RegistryError(f"{origin}: entry {entry.get('id', '?')} is missing {', '.join(missing)}")
    entry_id = str(entry["id"])
    cls = entry["class"]
    if cls not in CLASSES:
        raise RegistryError(f"{entry_id}: unknown provenance class {cls!r}")
    verification = entry["verification"]
    if verification not in VERIFICATIONS:
        raise RegistryError(f"{entry_id}: unknown verification {verification!r}")
    disclosure = entry["disclosure"]
    if disclosure not in DISCLOSURES:
        raise RegistryError(f"{entry_id}: unknown disclosure {disclosure!r}")
    client_facing = entry["client_facing_allowed"]
    if not isinstance(client_facing, bool):
        raise RegistryError(f"{entry_id}: client_facing_allowed must be true or false")
    has_value, has_formula = "value" in entry, "formula" in entry
    if has_value == has_formula:
        raise RegistryError(f"{entry_id}: give exactly one of value or formula")
    if has_formula:
        if cls != "DERIVED":
            raise RegistryError(f"{entry_id}: only DERIVED constants may be stored as a formula")
        if not isinstance(entry["formula"], str):
            raise RegistryError(f"{entry_id}: formula must be a string")
        value = evaluate_formula(entry["formula"])
    else:
        value = _parse_value(entry_id, entry["value"])
    if verification == "owner_approved":
        if cls != "POLICY":
            raise RegistryError(f"{entry_id}: owner_approved applies only to POLICY constants")
        absent = [key for key in OWNER_APPROVAL_KEYS if not entry.get(key)]
        if absent:
            raise RegistryError(f"{entry_id}: owner_approved needs {', '.join(absent)}")
    open_item = entry.get("open_item")
    if client_facing:
        if open_item is not None:
            raise RegistryError(f"{entry_id}: client_facing_allowed with open item {open_item}")
        if verification == "unverified":
            raise RegistryError(f"{entry_id}: client_facing_allowed on an unverified constant")
        if verification == "verified_secondary" and not entry.get("secondary_source"):
            raise RegistryError(f"{entry_id}: verified_secondary needs secondary_source")
    known = set(REQUIRED_KEYS) | {"value", "formula", "open_item", "unit", "source_id", "locator"}
    return Constant(
        id=entry_id,
        value=value,
        provenance_class=cls,
        verification=verification,
        client_facing_allowed=client_facing,
        disclosure=disclosure,
        open_item=open_item,
        formula=entry.get("formula"),
        unit=entry.get("unit"),
        source_id=entry.get("source_id"),
        locator=entry.get("locator"),
        extra={k: v for k, v in entry.items() if k not in known},
    )


class Registry:
    def __init__(self, constants: dict[str, Constant]):
        self._constants = dict(constants)

    def __getitem__(self, constant_id: str) -> Decimal:
        return self.constant(constant_id).value

    def __contains__(self, constant_id: object) -> bool:
        return constant_id in self._constants

    def constant(self, constant_id: str) -> Constant:
        try:
            return self._constants[constant_id]
        except KeyError:
            raise RegistryError(f"unknown constant {constant_id!r}") from None

    def ids(self) -> list[str]:
        return sorted(self._constants)

    def client_blockers(self, constant_ids: Iterable[str]) -> list[str]:
        """Ids that a client-facing run may not use (13.2); empty means the gate passes."""
        return sorted({cid for cid in constant_ids if not self.constant(cid).client_facing_allowed})

    def client_projection(self) -> list[dict[str, Any]]:
        """``constants_registry.json`` for client attachments: disclosure ``client`` only."""
        return [self._constants[cid].as_dict() for cid in self.ids() if self._constants[cid].disclosure == "client"]


def _entries_from_file(path: Path | Any) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict) or not isinstance(data.get("constants"), list):
        raise RegistryError(f"{path}: expected a mapping with a 'constants' list")
    defaults = data.get("defaults") or {}
    if "value" in defaults or "formula" in defaults or "id" in defaults:
        raise RegistryError(f"{path}: defaults may not set id, value or formula")
    return [{**defaults, **entry} for entry in data["constants"]]


def default_paths() -> list[Any]:
    folders = (
        resources.files("app.estimation").joinpath("constants"),
        resources.files("app.services.pricing").joinpath("plan"),
    )
    files = [p for folder in folders if folder.is_dir() for p in folder.iterdir() if p.name.endswith(".yaml")]
    return sorted(files, key=str)


def load_registry(paths: Iterable[Path | Any] | None = None) -> Registry:
    constants: dict[str, Constant] = {}
    for path in default_paths() if paths is None else paths:
        for entry in _entries_from_file(path):
            constant = _build_constant(entry, str(path))
            if constant.id in constants:
                raise RegistryError(f"duplicate constant id {constant.id!r} in {path}")
            constants[constant.id] = constant
    return Registry(constants)


_DEFAULT: Registry | None = None


def registry() -> Registry:
    """The committed registry, loaded once per process."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = load_registry()
    return _DEFAULT
