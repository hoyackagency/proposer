# backend/tests/test_engine_run_pricing.py
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import pytest

from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import Commercial
from tests.engine_run_fixtures import lmi_available, lmi_input, synthetic_input

DENY = ("utiliz", "margin", "engine", "floor", "gross", "cost")


def row(result, row_id):
    return next(r for r in result.outputs["client"]["menu"] if r["row_id"] == row_id)


def internal(result, row_id):
    return next(r for r in result.outputs["internal"]["rows"] if r["row_id"] == row_id)


def keys(value, found=None):
    found = set() if found is None else found
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(key)
            keys(item, found)
    elif isinstance(value, list):
        for item in value:
            keys(item, found)
    return found


def test_menu_has_one_row_per_resource_count_and_pace() -> None:
    result = run_engines(synthetic_input(paces=[Decimal("30"), Decimal("34")], resources_max=2))
    assert result.status == "complete", result.reason
    assert [r["row_id"] for r in result.outputs["client"]["menu"]] == ["R1@30", "R2@30", "R1@34", "R2@34"]


def test_floor_binds_when_the_engine_unit_is_lower() -> None:
    low = run_engines(synthetic_input().model_copy(update={"commercial": Commercial(rate_floor=Decimal("175"))}))
    assert row(low, "R1@30")["unit"] == "175" or Decimal(row(low, "R1@30")["unit"]) >= 175
    data = internal(low, "R1@30")
    assert data["floor_bound"] is (Decimal(data["engine_unit"]) < 175)
    none = run_engines(synthetic_input().model_copy(update={"commercial": Commercial(rate_floor=Decimal("0"))}))
    assert internal(none, "R1@30")["floor_bound"] is False
    assert Decimal(row(none, "R1@30")["unit"]) == Decimal(internal(none, "R1@30")["engine_unit"])


def test_gross_up_applies_only_when_upwork_safe_and_amounts_tie_out() -> None:
    plain = run_engines(synthetic_input())
    safe = run_engines(synthetic_input().model_copy(update={"commercial": Commercial(upwork_safe=True, upwork_fee_percent=Decimal("10"))}))
    p, s = row(plain, "R1@30"), row(safe, "R1@30")
    assert Decimal(s["fee"]) == (Decimal(p["fee"]) / Decimal("0.9")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    for r in (p, s):
        assert sum(Decimal(v) for v in r["milestone_amounts"].values()) == Decimal(r["fee"])
        assert sum(Decimal(i["advance"]) + Decimal(i["balance"]) for i in r["invoices"]) == Decimal(r["fee"])
        assert all(Decimal(i["advance"]) == (Decimal(r["milestone_amounts"][i["milestone"]]) * Decimal("0.2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for i in r["invoices"])


def test_end_dates_and_recommended_row() -> None:
    result = run_engines(synthetic_input(resources_max=3, target_date=date(2027, 12, 31)))
    menu = result.outputs["client"]["menu"]
    assert all(date.fromisoformat(r["end_date"]) >= date(2026, 11, 2) for r in menu if r["priced"])
    meeting = [r for r in menu if r["priced"] and r["selectable"] and r["meets_target"]]
    cheapest = min(meeting, key=lambda r: Decimal(r["fee"]))
    assert result.outputs["client"]["recommended"] == cheapest["row_id"] and cheapest["recommended"] is True
    assert run_engines(synthetic_input()).outputs["client"]["recommended"] is None  # no target date


def test_infeasible_pace_rows_are_unselectable_and_never_recommended() -> None:
    result = run_engines(synthetic_input(paces=[Decimal("30"), Decimal("60")], target_date=date(2030, 1, 1)))
    assert result.status == "complete", result.reason
    fast = row(result, "R1@60")
    assert fast["priced"] is False and fast["selectable"] is False and fast["advice"]
    assert result.outputs["client"]["recommended"] != "R1@60"


def test_client_view_holds_no_internal_keys() -> None:
    result = run_engines(synthetic_input().model_copy(update={"commercial": Commercial(upwork_safe=True)}))
    leaked = sorted(k for k in keys(result.outputs["client"]) if any(d in k.lower() for d in DENY) or k.lower() == "are")
    assert leaked == []


@pytest.mark.skipif(not lmi_available(), reason="LMI v1 mechanics are not on this machine (docs/ is gitignored)")
def test_lmi_v1_engine_units_are_reproduced() -> None:
    result = run_engines(lmi_input())
    assert result.status == "complete", result.reason
    units = {r: internal(result, r)["engine_unit"] for r in ("R1@30", "R2@30", "R3@30")}
    assert units == {"R1@30": "148", "R2@30": "145", "R3@30": "144"}
    assert all(internal(result, r)["floor_bound"] for r in units)  # $175 floor binds above every LMI unit
    assert Decimal(result.outputs["critical_path"]["hours"]) > 0  # requirement-level chain; v1's story-level was 766.08


@pytest.mark.parametrize("terms, unit, grossed", [("net60", "181", "201.11"), ("net30", "177", "196.67"), ("standard", "175", "194.44")])
def test_payment_terms_surcharge_loads_the_floor(terms, unit, grossed) -> None:
    data = synthetic_input(payment_terms=terms)
    plain = run_engines(data.model_copy(update={"commercial": Commercial(rate_floor=Decimal("175"))}))
    safe = run_engines(data.model_copy(update={"commercial": Commercial(rate_floor=Decimal("175"), upwork_safe=True)}))
    assert internal(plain, "R1@30")["floor_bound"] is True
    assert internal(plain, "R1@30")["loaded_floor"] == unit
    assert Decimal(row(plain, "R1@30")["unit"]) == Decimal(unit) and row(safe, "R1@30")["unit"] == grossed


def test_engine_unit_wins_over_a_lower_loaded_floor() -> None:
    result = run_engines(synthetic_input(payment_terms="net60").model_copy(update={"commercial": Commercial(rate_floor=Decimal("100"))}))
    data = internal(result, "R1@30")
    assert data["loaded_floor"] == "103" and data["floor_bound"] is False
    assert Decimal(row(result, "R1@30")["unit"]) == Decimal(data["engine_unit"])
