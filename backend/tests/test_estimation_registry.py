"""Constants registry contract (planning-suite spec 13.1-13.2)."""

import ast
import copy
import json
import pickle
from collections.abc import MutableMapping
from decimal import ROUND_DOWN, Decimal, DivisionByZero, localcontext
from pathlib import Path

import pytest

from app.estimation.registry import Constant, RegistryError, evaluate_formula, load_registry, registry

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


NESTED = """
constants:
  - id: n.value
    value: "2"
    class: RESEARCH
    verification: verified_primary
    client_facing_allowed: true
    disclosure: client
    n: 157
    tags: [alpha, beta]
    meta: {rows: [1, 2]}
"""


def test_constant_extra_is_read_only(tmp_path: Path) -> None:
    """C28: registry() is cached per process, so a writable extra would change every later estimate."""
    reg = load_registry([_write(tmp_path, NESTED)])
    extra = reg.constant("n.value").extra
    with pytest.raises(TypeError):
        extra["n"] = 2024
    with pytest.raises(TypeError):
        del extra["n"]
    with pytest.raises(TypeError):
        extra["meta"]["rows"] = []
    with pytest.raises(AttributeError):
        extra["tags"].append("gamma")
    assert reg.constant("n.value").extra == {"n": 157, "tags": ("alpha", "beta"), "meta": {"rows": (1, 2)}}


def test_cached_registry_extra_is_not_a_mutable_mapping() -> None:
    """The path the review probed: pdr.py reads extra['vintage_end'] to decide whether AI applies."""
    extra = registry().constant("pdr.t7.team_1_4.p50").extra
    assert not isinstance(extra, MutableMapping)
    assert extra["vintage_end"] == 2009


def test_constant_copies_the_extra_it_is_given() -> None:
    source = {"n": 1, "tags": ["a"]}
    constant = Constant(
        id="x", value=Decimal("1"), provenance_class="RESEARCH", verification="unverified",
        client_facing_allowed=False, disclosure="client", extra=source,
    )
    source["n"] = 2
    source["tags"].append("b")
    assert constant.extra == {"n": 1, "tags": ("a",)}


def test_projection_of_a_frozen_extra_is_plain_json(tmp_path: Path) -> None:
    """as_dict and client_projection hand back plain dicts and lists, so JSON output is unchanged."""
    reg = load_registry([_write(tmp_path, NESTED)])
    projected = reg.client_projection()
    row = projected[0]
    assert type(row) is dict and type(row["meta"]) is dict and type(row["tags"]) is list
    assert row["n"] == 157 and row["tags"] == ["alpha", "beta"] and row["meta"] == {"rows": [1, 2]}
    assert json.loads(json.dumps(projected)) == projected
    assert json.dumps(registry().client_projection())
    row["tags"].append("gamma")
    row["meta"]["rows"].append(3)
    assert reg.constant("n.value").extra["tags"] == ("alpha", "beta")
    assert reg.constant("n.value").as_dict()["meta"] == {"rows": [1, 2]}


def test_frozen_constant_survives_copy_and_pickle(tmp_path: Path) -> None:
    constant = load_registry([_write(tmp_path, NESTED)]).constant("n.value")
    for clone in (copy.copy(constant), copy.deepcopy(constant), pickle.loads(pickle.dumps(constant))):
        assert clone == constant
        with pytest.raises(TypeError):
            clone.extra["n"] = 1


FLOAT_GUARD_ROOTS = (
    BACKEND / "app" / "estimation",
    BACKEND / "app" / "services" / "pricing" / "sliding_rate.py",
    BACKEND / "app" / "offer_templates",
)


def _float_guard_files(roots: tuple[Path, ...]) -> list[Path]:
    """Every root must exist, so the Decimal-only guard (2.1) cannot lapse when a file moves."""
    missing = [str(root) for root in roots if not root.exists()]
    assert missing == [], f"float-literal guard root(s) missing: {missing}"
    return [p for root in roots for p in ([root] if root.is_file() else sorted(root.rglob("*.py")))]


def test_float_guard_refuses_a_missing_root(tmp_path: Path) -> None:
    """C45: a moved or renamed root must fail the guard, not silently shrink what it scans."""
    with pytest.raises(AssertionError, match="missing"):
        _float_guard_files((BACKEND / "app" / "estimation", tmp_path / "sliding_rate.py"))


def _float_offenders(source: str) -> list[int]:
    """Lines with a float literal or a call to float(); the / operator stays (Decimal divides exactly enough)."""
    return [node.lineno for node in ast.walk(ast.parse(source))
            if (isinstance(node, ast.Constant) and isinstance(node.value, float))
            or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float")]


def test_the_float_guard_sees_literals_and_conversions() -> None:
    for bad in ("x = 0.5", "x = 1e3", "x = float(amount)", "x = float('0.1')"):
        assert _float_offenders(bad) == [1], bad
    for fine in ("x = a / b", "x = Decimal('0.5')", "ok = isinstance(v, float)", "x = 1"):
        assert _float_offenders(fine) == [], fine


def test_no_float_literals_in_engine_code() -> None:
    """Decimal-only arithmetic: a float literal or a float() conversion in engine code is a bug."""
    files = _float_guard_files(FLOAT_GUARD_ROOTS)
    assert FLOAT_GUARD_ROOTS[1] in files and BACKEND / "app" / "estimation" / "registry.py" in files and BACKEND / "app" / "offer_templates" / "contracts.py" in files
    offenders = [f"{path.name}:{line}" for path in files for line in _float_offenders(path.read_text(encoding="utf-8"))]
    assert offenders == []
