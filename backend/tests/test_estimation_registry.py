"""Constants registry contract (planning-suite spec 13.1-13.2)."""

import ast
from decimal import ROUND_DOWN, Decimal, DivisionByZero, localcontext
from pathlib import Path

import pytest

from app.estimation.registry import RegistryError, evaluate_formula, load_registry

BACKEND = Path(__file__).resolve().parents[1]

GOOD = """
defaults:
  source_id: test-source
  disclosure: client
constants:
  - id: a.value
    value: "7.4"
    class: RESEARCH
    verification: verified_primary
    client_facing_allowed: true
    n: 157
  - id: a.formula
    formula: "1 - 1 / 1.2608"
    class: DERIVED
    verification: verified_primary
    open_item: O6
    client_facing_allowed: false
  - id: a.policy
    value: "600"
    class: POLICY
    verification: owner_approved
    approved_by: Brandon Cross
    approved_on: "2026-10-11"
    plan_version: v1.4
    client_facing_allowed: true
    disclosure: internal
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "constants.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _one(body: str) -> str:
    return "constants:\n  - id: x\n" + "".join(f"    {line}\n" for line in body.strip().splitlines())


BASE = 'class: RESEARCH\nverification: verified_primary\nclient_facing_allowed: false\ndisclosure: client\n'


def test_loads_quoted_decimals_formulas_and_metadata(tmp_path: Path) -> None:
    reg = load_registry([_write(tmp_path, GOOD)])
    assert reg["a.value"] == Decimal("7.4")
    assert isinstance(reg["a.value"], Decimal)
    assert reg.constant("a.value").extra["n"] == 157
    assert reg["a.formula"] == Decimal(1) - Decimal(1) / Decimal("1.2608")
    assert str(reg["a.formula"]).startswith("0.2068527918781725888324873")
    assert reg.constant("a.formula").formula == "1 - 1 / 1.2608"
    assert reg.constant("a.policy").disclosure == "internal"


@pytest.mark.parametrize("raw", ["7.4", "7", "true", "null", "0.5"])
def test_unquoted_values_are_rejected(tmp_path: Path, raw: str) -> None:
    with pytest.raises(RegistryError, match="quoted decimal string"):
        load_registry([_write(tmp_path, _one(f"value: {raw}\n" + BASE))])


def test_unknown_class_raises(tmp_path: Path) -> None:
    text = _one('value: "1"\n' + BASE.replace("RESEARCH", "GUESS"))
    with pytest.raises(RegistryError, match="unknown provenance class"):
        load_registry([_write(tmp_path, text)])


def test_missing_class_raises(tmp_path: Path) -> None:
    text = _one('value: "1"\n' + BASE.replace("class: RESEARCH\n", ""))
    with pytest.raises(RegistryError, match="missing class"):
        load_registry([_write(tmp_path, text)])


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('value: "1"\nclass: RESEARCH\nverification: unverified\nclient_facing_allowed: true\ndisclosure: client', "unverified"),
        ('value: "1"\nclass: RESEARCH\nverification: verified_primary\nopen_item: O4\nclient_facing_allowed: true\ndisclosure: client', "open item"),
        ('value: "1"\nclass: RESEARCH\nverification: verified_secondary\nclient_facing_allowed: true\ndisclosure: client', "secondary_source"),
        ('value: "1"\nclass: RESEARCH\nverification: owner_approved\nclient_facing_allowed: false\ndisclosure: client', "only to POLICY"),
        ('value: "1"\nclass: POLICY\nverification: owner_approved\nclient_facing_allowed: true\ndisclosure: client', "approved_by"),
        ('value: "1"\nclass: RESEARCH\nverification: maybe\nclient_facing_allowed: false\ndisclosure: client', "unknown verification"),
        ('value: "1"\nclass: RESEARCH\nverification: unverified\nclient_facing_allowed: false\ndisclosure: public', "unknown disclosure"),
        ('formula: "1 - 1 / 2"\nclass: RESEARCH\nverification: unverified\nclient_facing_allowed: false\ndisclosure: client', "only DERIVED"),
        ('value: "1"\nformula: "1"\nclass: DERIVED\nverification: unverified\nclient_facing_allowed: false\ndisclosure: client', "exactly one"),
        ('value: "abc"\nclass: RESEARCH\nverification: unverified\nclient_facing_allowed: false\ndisclosure: client', "not a decimal"),
        ('value: "NaN"\nclass: RESEARCH\nverification: unverified\nclient_facing_allowed: false\ndisclosure: client', "not finite"),
    ],
)
def test_contract_violations_raise(tmp_path: Path, body: str, message: str) -> None:
    with pytest.raises(RegistryError, match=message):
        load_registry([_write(tmp_path, _one(body))])


def test_duplicate_ids_raise(tmp_path: Path) -> None:
    first = _write(tmp_path, _one('value: "1"\n' + BASE))
    second = tmp_path / "other.yaml"
    second.write_text(_one('value: "2"\n' + BASE), encoding="utf-8")
    with pytest.raises(RegistryError, match="duplicate"):
        load_registry([first, second])


@pytest.mark.parametrize("formula", ["__import__('os')", "2 ** 3", "a + 1", "1 +"])
def test_formula_rejects_anything_but_arithmetic(formula: str) -> None:
    with pytest.raises(RegistryError):
        evaluate_formula(formula)


R_ANCHOR = Decimal("0.2068527918781725888324873096")


@pytest.mark.parametrize(
    ("prec", "rounding"),
    [(6, None), (60, ROUND_DOWN)],
    ids=["prec6", "prec60-round-down"],
)
def test_formula_result_ignores_caller_decimal_context(prec: int, rounding: str | None) -> None:
    """2.4 determinism: the cached registry must not depend on the first caller's context."""
    outside = evaluate_formula("1 - 1 / 1.2608")
    assert str(outside) == str(R_ANCHOR)
    with localcontext() as ctx:
        ctx.prec = prec
        if rounding is not None:
            ctx.rounding = rounding
        inside = evaluate_formula("1 - 1 / 1.2608")
    assert str(inside) == str(R_ANCHOR)


def test_formula_traps_ignore_caller_decimal_context() -> None:
    """A caller that silences DivisionByZero must not turn a bad formula into Infinity."""
    with localcontext() as ctx:
        ctx.traps[DivisionByZero] = False
        with pytest.raises((RegistryError, ArithmeticError)):
            evaluate_formula("1 / 0")


def test_client_gate_and_projection(tmp_path: Path) -> None:
    reg = load_registry([_write(tmp_path, GOOD)])
    assert reg.client_blockers(["a.value", "a.policy"]) == []
    assert reg.client_blockers(["a.value", "a.formula"]) == ["a.formula"]
    projected = {row["id"] for row in reg.client_projection()}
    assert projected == {"a.value", "a.formula"}
    with pytest.raises(RegistryError, match="unknown constant"):
        reg["missing"]


def test_no_float_literals_in_engine_code() -> None:
    """Decimal-only arithmetic: a float literal in engine code is a bug."""
    roots = [BACKEND / "app" / "estimation", BACKEND / "app" / "services" / "pricing" / "sliding_rate.py"]
    files = [p for root in roots if root.exists() for p in ([root] if root.is_file() else root.rglob("*.py"))]
    offenders = []
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, float):
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []
