"""Internal economics (ECO-01): labor cost kept distinct from the sell rate, internal only, mixed path only."""
import json
from decimal import Decimal as D

from app.estimation.methods.economics import row_economics
from app.estimation.methods.packages import CostInputs, LaborCostBasis
from app.schemas.company_profile import CompanyProfile
from app.services.company_profile import save_profile
from app.services.engine_runs import service
from app.services.engine_runs.pipeline import run_engines
from tests.engine_run_fixtures import synthetic_input
from tests.test_mixed_pipeline import db, mixed_input  # noqa: F401  (db is a fixture)

HOURS = {"project_management": D(0), "senior": D(10), "engineer_qa": D(30), "devops": D(0)}
RATES = {"senior": D(80), "engineer_qa": D(50)}
COSTS = CostInputs.model_validate({"external": [{"label": "Licences", "amount": "125", "basis": {"status": "judgment", "note": "quote"}}]})


def test_hand_example():
    e = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS)
    assert e["status"] == "calculated" and e["reason"] is None
    assert e["labor"]["by_role"] == {"senior": {"hours": "12.50", "rate": "80.00", "cost": "1000.00"},
                                     "engineer_qa": {"hours": "37.50", "rate": "50.00", "cost": "1875.00"}}
    assert e["labor"]["total"] == "2875.00" and e["external_total"] == "125.00" and e["allowances_total"] == "0.00"
    assert e["delivery_cost"] == "3000.00" and e["price"] == "5000.00" and e["sell_unit"] == "100.00"
    assert (e["margin"], e["markup"]) == ("0.4000", "0.6667")
    assert set(e["formulas"].values()) == {"labor_cost.billed_hours_by_role_share.v1", "delivery_cost.sum.v1",
                                           "margin.price_minus_cost_over_price.v1", "markup.price_minus_cost_over_cost.v1"}


def test_no_rates_not_calculated():
    for rates in (None, {}):
        e = row_economics(HOURS, D(50), D("5000"), D("100"), rates, None)
        assert e["status"] == "not_calculated" and e["reason"] == "no labor cost rates on the company profile"
        assert e["margin"] is None and e["markup"] is None and e["delivery_cost"] is None


def test_missing_role_rate_not_calculated():
    e = row_economics(HOURS, D(50), D("5000"), D("100"), {"engineer_qa": D(50)}, None)
    assert e["status"] == "not_calculated" and e["reason"] == "no labor cost rate for senior"
    assert e["margin"] is None and e["markup"] is None


def test_zero_cost_markup_not_calculated():
    e = row_economics(HOURS, D(50), D("5000"), D("100"), {"senior": D(0), "engineer_qa": D(0)}, None)
    assert e["delivery_cost"] == "0.00" and e["margin"] == "1.0000" and e["markup"] is None
    assert "markup" in e["reason"]


def test_caller_labor_cost_is_overwritten(db):  # noqa: F811
    session, proposal = db
    save_profile(session, CompanyProfile(labor_cost_rates={"senior": 80, "engineer_qa": 50, "project_management": 60, "devops": 70}))
    forged = mixed_input().model_copy(update={"labor_cost": LaborCostBasis(rates={"senior": D(1)})})
    run = service.create_run(session, proposal.id, forged)
    stored = json.loads(run.inputs_json)["labor_cost"]["rates"]
    assert {k: D(v) for k, v in stored.items()} == {"senior": D(80), "engineer_qa": D(50), "project_management": D(60), "devops": D(70)}
    economics = json.loads(run.outputs_json)["internal"]["economics"]
    assert economics and all(r["status"] == "calculated" and r["margin"] is not None for r in economics)


def test_legacy_input_cannot_inject_labor_cost(db):  # noqa: F811
    session, proposal = db
    forged = synthetic_input().model_copy(update={"labor_cost": LaborCostBasis(rates={"senior": D(1)})})
    run = service.create_run(session, proposal.id, forged)
    assert json.loads(run.inputs_json)["labor_cost"] is None
    assert "economics" not in json.loads(run.outputs_json)["internal"]


def test_client_block_has_no_cost_fields(db):  # noqa: F811
    session, proposal = db
    save_profile(session, CompanyProfile(labor_cost_rates={"senior": 80, "engineer_qa": 50, "project_management": 60, "devops": 70}))
    outputs = json.loads(service.create_run(session, proposal.id, mixed_input()).outputs_json)
    text = json.dumps(outputs["client"])
    for word in ("labor", "margin", "markup", "cost", "delivery_cost"):
        assert word not in text


def test_unpriced_profile_gives_not_calculated_rows(db):  # noqa: F811
    session, proposal = db
    outputs = json.loads(service.create_run(session, proposal.id, mixed_input()).outputs_json)
    rows = outputs["internal"]["economics"]
    assert rows and all(r["status"] == "not_calculated" and r["margin"] is None for r in rows)
    priced = [r for r in outputs["client"]["menu"] if r["priced"]]
    assert [r["row_id"] for r in rows] == [r["row_id"] for r in priced]
    assert "Upwork platform gross-up" in outputs["internal"]["economics_note"]


def test_legacy_run_has_no_economics():
    out = run_engines(synthetic_input()).outputs
    assert "economics" not in out["internal"] and "economics_note" not in out["internal"]
