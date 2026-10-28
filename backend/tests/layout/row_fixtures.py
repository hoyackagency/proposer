"""Dense rows per kind from the advertised row_fields only (spec §3.1 P1 c): proof that the prompt's contract is enough."""

from app.services.layout import registry


def _value(name: str, spec: dict, i: int):
    if "enum" in spec:
        return spec["enum"][i % len(spec["enum"])]
    kind = spec["type"].split(" or ")[0]
    if kind.startswith("list of"):
        return [f"{name} {i} a", f"{name} {i} b"]   # two items: phase_gate needs 2 criteria; capability_map 3+ distinct milestones
    return {"number": float(i + 1), "integer": i + 1, "boolean": True}.get(kind, f"{name} {i}")


def dense_rows(kind: registry.ChartKind) -> list[dict]:
    fields = registry.row_fields(kind)
    return [{name: _value(name, spec, i) for name, spec in fields.items()} for i in range(kind.min_rows)]
