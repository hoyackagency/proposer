"""Quantities (unknown is not zero), allowances and the dependency graph (AC-04, AC-17)."""
from decimal import Decimal as D

import pytest

from app.offer_templates.contracts import QuantityInput
from app.offer_templates.shared.dependencies import validate_graph
from app.offer_templates.shared.quantities import UnknownQuantity, excess_quantity, resolve_quantity
from tests.offer_template_fixtures import refuses

Q = {
    "users": QuantityInput(value=D(50), source="confirmed"), "devices": QuantityInput(value=D(65), source="inventory"),
    "licenses": QuantityInput(value=D(50), source="confirmed"), "printers": QuantityInput(value=D(0), source="confirmed"),
    "servers": QuantityInput(), "sites": QuantityInput(source="estimated", low=D(2), high=D(4)),
}


def brief(issues):
    return [(issue.code, issue.severity, issue.path) for issue in issues]


def test_one_device_allowance_per_user_leaves_fifteen_extra() -> None:  # AC-04
    extra = excess_quantity(resolve_quantity("devices", Q), resolve_quantity("users", Q), D(1))
    assert extra == D(15) and extra != D(65)
    assert resolve_quantity("licenses", Q) == D(50)  # licensing stays independent
    assert excess_quantity(D(40), D(50)) == D(0) and excess_quantity(D(65), D(50), D("0.5")) == D(40)


def test_unknown_is_not_zero() -> None:
    assert resolve_quantity("printers", Q) == D(0)
    for key in ("servers", "phones", "sites"):  # no value, no entry, a range without a value
        with pytest.raises(UnknownQuantity) as caught:
            resolve_quantity(key, Q)
        assert caught.value.key == key and isinstance(caught.value, LookupError)
    assert resolve_quantity("sites", Q, bound="low") == D(2) and resolve_quantity("sites", Q, bound="high") == D(4)


def test_negative_and_inverted_quantities_are_refused() -> None:  # AC-17
    with refuses("negative_quantity"):
        resolve_quantity("users", {"users": QuantityInput(value=D(-1), source="confirmed")})
    with refuses("quantity_range_invalid"):
        resolve_quantity("sites", {"sites": QuantityInput(source="estimated", low=D(4), high=D(2))}, bound="low")
    with refuses("negative_quantity"):
        excess_quantity(D(-1), D(1))


def test_cycles_are_rejected_and_named() -> None:  # AC-17
    assert validate_graph(["a", "b", "c"], {"b": ["a"], "c": ["b", "a"]}) == []
    issues = validate_graph(["rmm", "patching", "backup"], {"rmm": ["patching"], "patching": ["backup"], "backup": ["rmm"]})
    assert brief(issues) == [("dependency_cycle", "error", "components/0/depends_on")]
    assert "rmm -> patching -> backup -> rmm" in issues[0].message
    issues = validate_graph(["a", "b", "c"], {"c": ["b"], "b": ["c"]})
    assert brief(issues) == [("dependency_cycle", "error", "components/1/depends_on")] and "b -> c -> b" in issues[0].message
    issues = validate_graph(["a"], {"a": ["a"]})
    assert brief(issues) == [("dependency_cycle", "error", "components/0/depends_on")] and "a -> a" in issues[0].message


def test_unknown_references_duplicates_and_contradictory_exclusions() -> None:
    issues = validate_graph(["a", "b", "a"], {"a": ["zzz"]}, {"b": ["yyy"]}, path_prefix="config/components")
    assert brief(issues) == [
        ("duplicate_key", "error", "config/components/2/key"),
        ("unknown_dependency", "error", "config/components/0/depends_on/0"),
        ("unknown_exclusion", "error", "config/components/1/excludes/0"),
    ]
    assert brief(validate_graph(["voip", "sip", "pbx"], {"voip": ["sip"], "sip": ["pbx"]}, {"pbx": ["voip"]})) == [
        ("excludes_dependency", "error", "components/2/excludes/0")]


def test_a_selection_needs_its_dependencies_and_respects_exclusions() -> None:
    nodes, depends_on, excludes = ["network", "voip", "antivirus", "edr"], {"voip": ["network"]}, {"edr": ["antivirus"]}
    assert validate_graph(nodes, depends_on, excludes) == []
    assert validate_graph(nodes, depends_on, excludes, selected={"network", "voip", "edr"}) == []
    assert brief(validate_graph(nodes, depends_on, excludes, selected={"voip", "antivirus", "edr"})) == [
        ("dependency_not_selected", "error", "components/1"), ("excluded_together", "error", "components/3")]


def test_a_very_long_chain_is_validated_without_recursion() -> None:  # RA1-1
    nodes = [f"c{n}" for n in range(5000)]
    chain = {nodes[n]: [nodes[n + 1]] for n in range(4999)}
    assert validate_graph(nodes, chain) == []
    chain[nodes[-1]] = [nodes[0]]
    issues = validate_graph(nodes, chain)
    assert brief(issues) == [("dependency_cycle", "error", "components/0/depends_on")]
    assert issues[0].message.startswith("Dependency cycle: c0 -> c1 -> c2") and issues[0].message.endswith("c4999 -> c0.")


def test_each_closure_is_computed_once_for_many_exclusions():
    class Key(str):                                                       # counts the work: every set or dict step hashes
        hashed = 0

        def __hash__(self):
            Key.hashed += 1
            return str.__hash__(self)

    chain = [Key(f"b{n}") for n in range(2000)]
    others = [Key(f"x{n}") for n in range(2000)]
    depends_on = {k: [chain[n + 1]] for n, k in enumerate(chain[:-1])}
    excludes = {x: [chain[0]] for x in others}                            # 2,000 exclusions name one 2,000-long closure
    assert validate_graph([*chain, *others], depends_on, excludes) == []
    assert Key.hashed < 200_000                                           # about 80,000 once; about 12,000,000 per exclusion
