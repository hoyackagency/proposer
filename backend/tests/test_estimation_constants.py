"""The committed constants (planning-suite spec 13.1 and Appendix A)."""

from decimal import Decimal

from app.estimation.registry import CLASSES, load_registry, registry


def test_committed_registry_loads_and_every_entry_is_complete() -> None:
    reg = load_registry()
    assert len(reg.ids()) >= 80
    for cid in reg.ids():
        c = reg.constant(cid)
        assert c.provenance_class in CLASSES
        assert isinstance(c.value, Decimal)
        assert c.disclosure in {"client", "internal"}
    assert registry() is registry()


def test_key_values() -> None:
    reg = registry()
    assert reg["sfp.weight.ep"] == Decimal("4.6")
    assert reg["sfp.weight.lf"] == Decimal("7.0")
    table_7 = {row: [reg[f"pdr.t7.{row}.{q}"] for q in ("p25", "p50", "p75")] for row in ("team_1_4", "team_5_8", "team_9_plus")}
    assert table_7 == {
        "team_1_4": [Decimal("4.9"), Decimal("7.4"), Decimal("12.4")],
        "team_5_8": [Decimal("5.9"), Decimal("10.3"), Decimal("16.9")],
        "team_9_plus": [Decimal("8.8"), Decimal("16.5"), Decimal("26.9")],
    }
    assert reg.constant("pdr.t7.team_1_4.p50").extra == {"n": 157, "vintage_end": 2009}
    assert reg["repeat.are_max"] == Decimal("0.1078")
    assert reg["milestone.cut_hours"] == Decimal("600")
    assert reg["price.percentile"] == Decimal("70")


def test_ai_anchor_is_stored_as_its_formula_and_evaluated_exactly() -> None:
    c = registry().constant("ai.r.anchor")
    assert c.formula == "1 - 1 / 1.2608"
    assert c.provenance_class == "DERIVED"
    assert c.value == Decimal(1) - Decimal(1) / Decimal("1.2608")
    assert c.value.quantize(Decimal("0.0001")) == Decimal("0.2069")


def test_phase_ratio_sums_are_the_printed_sums() -> None:
    reg = registry()
    acts = ("plan", "specify", "design", "build", "test", "implement")
    assert sum(reg[f"activity.new.{a}"] for a in acts) == Decimal("100.1")
    assert sum(reg[f"activity.enh.{a}"] for a in acts) == Decimal("100.0")


def test_open_items_block_client_use() -> None:
    reg = registry()
    assert reg.client_blockers(["pdr.t7.team_1_4.p50", "ai.r.anchor", "z.p70"]) == ["ai.r.anchor", "pdr.t7.team_1_4.p50"]
    assert reg.constant("price.percentile").verification == "owner_approved"


def test_the_published_cone_is_cleared_for_clients_with_its_values_unchanged() -> None:
    reg = registry()
    values = {"cone.ic": ("0.25", "4.0"), "cone.apd": ("0.50", "2.0"), "cone.rc": ("0.67", "1.5"), "cone.uid": ("0.80", "1.25")}
    ids = [f"{phase}.{end}" for phase in values for end in ("low", "high")]
    assert reg.client_blockers(ids) == []
    assert [reg.constant(name).value for name in ids] == [Decimal(value) for pair in values.values() for value in pair]
    assert {reg.constant(name).verification for name in ids} == {"verified_secondary"}
