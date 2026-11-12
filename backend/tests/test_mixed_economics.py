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


def synthetic_compute(purpose="implementation", *, unknown=False):
    from app.estimation.compute.schemas import ComputeBudget, ComputeUsage

    entries = [ComputeUsage(
        usage_id=f"{purpose}-input", kind="input_tokens", quantity=D("800000000"), unit="input_token",
        price_id="synthetic.input", basis="Synthetic implementation forecast",
    )]
    if unknown:
        entries.append(ComputeUsage(
            usage_id="unknown-tools", kind="tool_calls", quantity=None, unit="tool_call",
            price_id="synthetic.tool", basis="Tool volume has not been estimated",
        ))
    if isinstance(unknown, int) and unknown > 1:
        entries.append(ComputeUsage(
            usage_id="unknown-calls", kind="calls", quantity=None, unit="call",
            price_id="synthetic.call", basis="Call volume has not been estimated",
        ))
    return ComputeBudget(purpose=purpose, usage=entries)


def synthetic_catalog(currency=None):
    from dataclasses import replace
    from pathlib import Path

    from app.estimation.compute.catalog_loader import load_compute_prices

    catalog = load_compute_prices([
        Path(__file__).parent / "fixtures" / "estimation" / "compute" / "prices.yaml",
    ])
    if currency is not None:
        prices = {price_id: replace(price, currency=currency) for price_id, price in catalog.prices.items()}
        catalog = replace(catalog, prices=prices)
    return catalog


def priced_compute(budget, currency=None):
    from app.estimation.compute.budget import compute_budgets

    return compute_budgets([budget], synthetic_catalog(currency))[0]


def test_known_implementation_compute_changes_delivery_cost_margin_and_markup():
    without = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS)
    result = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS, compute=[
        priced_compute(synthetic_compute("proposal")),
        priced_compute(synthetic_compute()),
        priced_compute(synthetic_compute("operation")),
    ])
    assert D(without["delivery_cost"]) == D("3000.00")
    assert result["compute_total"] == "1000.00" and result["delivery_cost"] == "4000.00"
    assert result["margin"] == "0.2000" and result["markup"] == "0.2500"
    assert result["status"] == "calculated" and result["reason"] is None


def test_eur_implementation_against_usd_suppresses_delivery_cost_margin_and_markup():
    compute = priced_compute(synthetic_compute(), "EUR")
    result = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS, compute=compute)
    assert result["status"] == "not_calculated"
    assert result["reason"] == "implementation compute currency 'EUR' does not match economics currency 'USD'"
    assert result["compute_currency"] == "EUR" and result["compute_total"] == "1000.00"
    assert result["labor"]["total"] == "2875.00"
    assert result["delivery_cost"] is None and result["margin"] is None and result["markup"] is None


def test_matching_non_usd_implementation_currency_is_calculated_without_fx_conversion():
    result = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS,
                           compute=priced_compute(synthetic_compute(), "EUR"), currency="EUR")
    assert result["status"] == "calculated" and result["reason"] is None
    assert result["compute_currency"] == "EUR" and result["delivery_cost"] == "4000.00"
    assert result["margin"] == "0.2000" and result["markup"] == "0.2500"


def test_unknown_implementation_compute_suppresses_cost_margin_and_markup():
    result = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS,
                           compute=priced_compute(synthetic_compute(unknown=True)))
    assert result["status"] == "not_calculated"
    assert "implementation compute is not calculated" in result["reason"]
    assert "unknown-tools" in result["reason"]
    assert result["labor"]["total"] == "2875.00" and result["compute_total"] is None
    assert result["delivery_cost"] is None and result["margin"] is None and result["markup"] is None


def test_only_currency_less_calculated_zero_compute_is_permitted():
    from dataclasses import replace

    from app.estimation.compute.schemas import ComputeBudget, ComputeUsage

    zero = priced_compute(ComputeBudget(purpose="implementation"))
    result = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS, compute=zero)
    assert result["status"] == "calculated" and result["reason"] is None
    assert result["compute_total"] == "0.00" and result["compute_currency"] is None
    assert result["delivery_cost"] == "3000.00" and result["margin"] == "0.4000" and result["markup"] == "0.6667"

    nonzero = replace(priced_compute(synthetic_compute()), currency=None)
    mismatch = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS, compute=nonzero)
    assert mismatch["status"] == "not_calculated" and "does not match economics currency" in mismatch["reason"]
    assert mismatch["delivery_cost"] is None and mismatch["margin"] is None and mismatch["markup"] is None

    incomplete = priced_compute(ComputeBudget(purpose="implementation", usage=[ComputeUsage(
        usage_id="incomplete", kind="calls", quantity=None, unit="call", price_id=None,
        basis="Quantity and price are both unresolved",
    )]))
    unknown = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS, compute=incomplete)
    assert unknown["status"] == "not_calculated" and unknown["delivery_cost"] is None
    assert unknown["margin"] is None and unknown["markup"] is None


def test_proposal_and_operation_compute_never_enter_delivery_economics():
    baseline = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS)
    for purpose in ("proposal", "operation"):
        result = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS,
                               compute=priced_compute(synthetic_compute(purpose, unknown=True)))
        assert result == baseline


def test_no_compute_economics_shape_is_exactly_unchanged():
    result = row_economics(HOURS, D(50), D("5000"), D("100"), RATES, COSTS)
    assert "compute" not in result and "compute_total" not in result
    assert set(result) == {
        "status", "reason", "sell_unit", "labor", "external_total", "allowances_total",
        "delivery_cost", "price", "margin", "markup", "formulas", "note",
    }


def compute_run(*, unknown=False):
    data = mixed_input().model_copy(update={
        "compute": [synthetic_compute("proposal"), synthetic_compute(unknown=unknown),
                    synthetic_compute("operation")],
        "labor_cost": LaborCostBasis(rates={
            "project_management": D(60), "senior": D(80), "engineer_qa": D(50), "devops": D(70),
        }),
    })
    result = run_engines(data, compute_prices=synthetic_catalog())
    assert result.status == "complete", result.reason
    assert result.trace_error is None
    return result


def test_mixed_compute_is_internal_traced_and_only_implementation_is_costed():
    from app.estimation.trace import reconcile

    result = compute_run()
    out = result.outputs
    budgets = out["internal"]["compute"]
    assert [entry["purpose"] for entry in budgets] == ["proposal", "implementation", "operation"]
    assert [entry["display_total"] for entry in budgets] == ["1000.00", "1000.00", "1000.00"]
    economics = out["internal"]["economics"]
    assert economics and all(row["compute_total"] == "1000.00" for row in economics)
    client = json.dumps(out["client"])
    for forbidden in ("compute", "delivery_cost", "margin", "markup", "labor", "synthetic-provider",
                      "price_per_unit", "bundle_id"):
        assert forbidden not in client
    nodes = {node["node_id"]: node for node in result.trace}
    assert D(nodes["compute.implementation.usage.implementation-input"]["output"]["value"]) == D("1000")
    assert nodes["compute.implementation.known_subtotal"]["display"]["value"] == "1000.00"
    assert nodes["compute.implementation.total"]["formula_id"] == "compute.total.known_subtotal_plus_allowance.v1"
    assert "compute" not in out and all("compute" not in row for row in out["client"]["menu"])
    assert reconcile(result.trace, out) == []


def test_mixed_unknown_compute_preserves_known_trace_and_suppresses_only_economics():
    from app.estimation.trace import reconcile

    result = compute_run(unknown=True)
    implementation = next(row for row in result.outputs["internal"]["compute"]
                          if row["purpose"] == "implementation")
    assert D(implementation["known_subtotal"]) == D("1000") and implementation["total"] is None
    assert implementation["status"] == "not_calculated"
    assert all(row["delivery_cost"] is None and row["margin"] is None and row["markup"] is None
               for row in result.outputs["internal"]["economics"])
    nodes = {node["node_id"] for node in result.trace}
    assert "compute.implementation.known_subtotal" in nodes
    assert "compute.implementation.total" not in nodes
    assert result.outputs["client"]["menu"]
    assert reconcile(result.trace, result.outputs) == []


def test_compute_leaf_purpose_total_and_display_tampering_are_detected():
    from app.estimation.trace import reconcile

    result = compute_run()
    for suffix in ("usage.implementation-input", "known_subtotal", "allowance", "total"):
        broken = json.loads(json.dumps(result.trace))
        node = next(node for node in broken if node["node_id"] == f"compute.implementation.{suffix}")
        node["output"]["value"] = str(D(node["output"]["value"]) + D("0.01"))
        problems = reconcile(broken, result.outputs)
        assert any(f"compute.implementation.{suffix}" in problem for problem in problems), (suffix, problems)
    broken = json.loads(json.dumps(result.trace))
    node = next(node for node in broken if node["node_id"] == "compute.implementation.total")
    node["display"]["value"] = "1000.01"
    assert any("display" in problem for problem in reconcile(broken, result.outputs))
    for field in ("quantity", "price_per_unit"):
        outputs = json.loads(json.dumps(result.outputs))
        line = outputs["internal"]["compute"][1]["lines"][0]
        line[field] = "1"
        problems = reconcile(result.trace, outputs)
        assert any(field in problem for problem in problems), (field, problems)


def test_unknown_compute_reason_tampering_is_detected():
    from app.estimation.trace import reconcile

    result = compute_run(unknown=True)
    broken = json.loads(json.dumps(result.trace))
    node = next(node for node in broken if node["node_id"] == "compute.implementation.known_subtotal")
    reason = next(item for item in node["inputs"] if item["name"] == "unknown.unknown-tools")
    reason["value"] = "Unknown reason removed"
    problems = reconcile(broken, result.outputs)
    assert any("unknown reason" in problem for problem in problems), problems


def test_fabricated_purpose_reason_list_and_currency_are_detected():
    from app.estimation.trace import reconcile

    unknown = compute_run(unknown=True)
    outputs = json.loads(json.dumps(unknown.outputs))
    outputs["internal"]["compute"][1]["reasons"] = ["fabricated reason"]
    problems = reconcile(unknown.trace, outputs)
    assert any("reason list" in problem for problem in problems), problems

    known = compute_run()
    outputs = json.loads(json.dumps(known.outputs))
    outputs["internal"]["compute"][1]["currency"] = "EUR"
    problems = reconcile(known.trace, outputs)
    assert any("purpose currency" in problem for problem in problems), problems


def test_all_serialized_archived_compute_attribution_tampering_is_detected():
    from app.estimation.trace import reconcile

    result = compute_run()
    outputs = json.loads(json.dumps(result.outputs))
    outputs["internal"]["compute"][1]["catalog_version"] = "fabricated-catalog"
    problems = reconcile(result.trace, outputs)
    assert any("catalog_version" in problem for problem in problems), problems

    fields = (
        "usage_id", "kind", "status", "reason", "quantity", "unit", "price_id", "price_version",
        "provider", "model", "price_per_unit", "currency", "effective_from", "effective_to",
        "price_basis", "billing_role", "bundle_id", "basis",
    )
    for field in fields:
        outputs = json.loads(json.dumps(result.outputs))
        outputs["internal"]["compute"][1]["lines"][0][field] = "fabricated"
        problems = reconcile(result.trace, outputs)
        assert problems, field


def test_pipeline_rejects_bundled_and_included_compute_before_estimating():
    from app.estimation.compute.schemas import ComputeBudget, ComputeUsage

    budgets = []
    for purpose, usage_id, unit, price_id in (
        ("implementation", "bundle", "bundle_call", "synthetic.bundle"),
        ("operation", "included", "included_call", "synthetic.included"),
    ):
        budgets.append(ComputeBudget(purpose=purpose, usage=[ComputeUsage(
            usage_id=usage_id, kind="calls", quantity=D(1), unit=unit, price_id=price_id,
            basis="Synthetic duplicate-billing forecast",
        )]))
    result = run_engines(mixed_input().model_copy(update={"compute": budgets}),
                         compute_prices=synthetic_catalog())
    assert result.status == "needs_review" and "duplicate bundled compute" in result.reason
    assert "estimate" not in result.outputs and "client" not in result.outputs


def test_synthetic_compute_replays_from_archived_prices_only(db, monkeypatch):  # noqa: F811
    from pathlib import Path

    from app.estimation.compute import catalog_loader
    from app.services.engine_runs import mixed as mixed_service
    from app.services.estimation_evidence import artifacts
    from app.services.estimation_evidence.replay import replay_run

    session, proposal = db
    save_profile(session, CompanyProfile(labor_cost_rates={
        "senior": 80, "engineer_qa": 50, "project_management": 60, "devops": 70,
    }))
    fixture = Path(__file__).parent / "fixtures" / "estimation" / "compute" / "prices.yaml"
    real_loader = catalog_loader.load_compute_prices
    monkeypatch.setattr(catalog_loader, "load_compute_prices",
                        lambda paths=None: synthetic_catalog() if paths is None else real_loader(paths))
    monkeypatch.setattr(artifacts, "compute_catalog_paths", lambda: [fixture])
    run = service.create_run(session, proposal.id, mixed_input().model_copy(update={
        "compute": [synthetic_compute()],
    }))
    assert run.status == "complete", run.reason

    def forbidden(*args, **kwargs):
        raise AssertionError("compute replay read the live catalog")

    monkeypatch.setattr(mixed_service, "load_compute_prices", forbidden)
    replayed = replay_run(session, proposal.id, run.id)
    assert replayed.status == "reproduced", replayed.differences
    assert replayed.recorded_sha256 == replayed.replayed_sha256 == run.outputs_sha256


def test_frozen_baseline_currency_is_authoritative_for_compute_and_replay(db, monkeypatch, tmp_path):  # noqa: F811
    from pathlib import Path

    import yaml

    from app.estimation.compute import catalog_loader
    from app.services.estimation_evidence import artifacts
    from app.services.estimation_evidence.replay import replay_run
    from tests.test_engine_run_baseline_binding import _baseline, snapshot_for

    session, proposal = db
    save_profile(session, CompanyProfile(labor_cost_rates={
        "senior": 80, "engineer_qa": 50, "project_management": 60, "devops": 70,
    }))
    data = mixed_input()
    baseline, _ = _baseline(session, proposal, data, snapshot_for(data), currency="EUR")
    fixture = Path(__file__).parent / "fixtures" / "estimation" / "compute" / "prices.yaml"
    content = yaml.safe_load(fixture.read_text(encoding="utf-8"))
    for price in content["prices"]:
        price["currency"] = "EUR"
    archived = tmp_path / "prices.yaml"
    archived.write_text(yaml.safe_dump(content, sort_keys=False), encoding="utf-8")
    real_loader = catalog_loader.load_compute_prices
    monkeypatch.setattr(
        catalog_loader, "load_compute_prices",
        lambda paths=None: synthetic_catalog("EUR") if paths is None else real_loader(paths),
    )
    monkeypatch.setattr(artifacts, "compute_catalog_paths", lambda: [archived])
    run = service.create_run(session, proposal.id, data.model_copy(update={
        "baseline_id": baseline.id, "compute": [synthetic_compute()],
    }))
    assert run.status == "complete", run.reason
    economics = json.loads(run.outputs_json)["internal"]["economics"]
    assert economics and all(row["status"] == "calculated" and row["compute_currency"] == "EUR"
                             for row in economics)
    replayed = replay_run(session, proposal.id, run.id)
    assert replayed.status == "reproduced", replayed.differences


def test_long_digit_compute_pipeline_and_trace_reconcile_exactly():
    from dataclasses import replace

    from app.estimation.compute.schemas import ComputeBudget, ComputeUsage
    from app.estimation.trace import reconcile

    raw = "0.004" + "9" * 60
    catalog = synthetic_catalog()
    price = replace(catalog.prices["synthetic.input"], price_per_unit=D(raw))
    catalog = replace(catalog, prices={**catalog.prices, price.price_id: price})
    usage = ComputeUsage(
        usage_id="long-boundary", kind="input_tokens", quantity=D(1), unit="input_token",
        price_id="synthetic.input", basis="Synthetic long-digit rounding boundary",
    )
    data = mixed_input().model_copy(update={
        "compute": [ComputeBudget(purpose="implementation", usage=[usage])],
        "labor_cost": LaborCostBasis(rates={
            "project_management": D(60), "senior": D(80), "engineer_qa": D(50), "devops": D(70),
        }),
    })
    result = run_engines(data, compute_prices=catalog)
    assert result.status == "complete", result.reason
    budget = result.outputs["internal"]["compute"][0]
    assert budget["total"] == raw and budget["display_total"] == "0.00"
    assert all(row["compute_total"] == "0.00" for row in result.outputs["internal"]["economics"])
    assert reconcile(result.trace, result.outputs) == []


def test_multiple_unknown_usage_attribution_is_namespaced_and_each_tamper_fails():
    from app.estimation.trace import reconcile

    result = compute_run(unknown=2)
    implementation = result.outputs["internal"]["compute"][1]
    assert [line["usage_id"] for line in implementation["lines"]] == [
        "implementation-input", "unknown-tools", "unknown-calls",
    ]
    assert reconcile(result.trace, result.outputs) == []
    for index, usage_id in ((1, "unknown-tools"), (2, "unknown-calls")):
        outputs = json.loads(json.dumps(result.outputs))
        outputs["internal"]["compute"][1]["lines"][index]["provider"] = "fabricated-provider"
        problems = reconcile(result.trace, outputs)
        assert any(usage_id in problem and "provider" in problem for problem in problems), (usage_id, problems)


def test_economics_compute_total_and_currency_are_required_and_reconciled():
    from app.estimation.trace import reconcile

    result = compute_run()
    for field in ("compute_total", "compute_currency"):
        outputs = json.loads(json.dumps(result.outputs))
        del outputs["internal"]["economics"][0][field]
        problems = reconcile(result.trace, outputs)
        assert any(field in problem for problem in problems), (field, problems)

    outputs = json.loads(json.dumps(result.outputs))
    outputs["internal"]["economics"][0]["compute_currency"] = "EUR"
    problems = reconcile(result.trace, outputs)
    assert any("compute_currency" in problem for problem in problems), problems


def _economics(**commercial):
    from app.services.engine_runs.schemas import Commercial

    rates = LaborCostBasis(rates={"senior": D(80), "engineer_qa": D(50), "project_management": D(60), "devops": D(70)})
    inputs = mixed_input().model_copy(update={"commercial": Commercial(approved_rate=D("150"), **commercial), "labor_cost": rates})
    outputs = run_engines(inputs).outputs
    fees = {r["row_id"]: D(r["fee"]) for r in outputs["client"]["menu"] if r["priced"]}
    return fees, {r["row_id"]: r for r in outputs["internal"]["economics"]}


def test_approved_rate_economics_price_is_the_charged_fee():
    fees, rows = _economics()
    assert rows and all(D(rows[rid]["price"]) == fee and rows[rid]["sell_unit"] == "150.00" for rid, fee in fees.items())


def test_approved_rate_economics_are_net_of_the_upwork_fee_when_upwork_safe():
    plain_fees, plain = _economics()
    fees, rows = _economics(upwork_safe=True, upwork_fee_percent=D("10"))
    assert fees == plain_fees  # the client pays the same
    for rid, fee in fees.items():
        assert D(rows[rid]["price"]) == (fee * D("0.9")).quantize(D("0.01")) < D(plain[rid]["price"])
        assert rows[rid]["sell_unit"] == "135.00"
        assert D(rows[rid]["margin"]) < D(plain[rid]["margin"])  # the old gross-up-free figure overstated margin
