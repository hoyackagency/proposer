import shutil
from decimal import Decimal

import pytest
import yaml

from app.estimation.ai.catalog_loader import (
    AiCatalogError,
    catalog_paths as ai_catalog_paths,
    load_ai_catalog,
)
from app.estimation.compute.catalog_loader import (
    ComputeCatalogError,
    catalog_paths as compute_catalog_paths,
    load_compute_prices,
)
from app.estimation.methods.catalog_loader import (
    CatalogError,
    catalog_paths as method_catalog_paths,
    load_catalog,
)
from app.estimation.registry import default_paths
from app.estimation.risk.catalog_loader import (
    RiskCatalogError,
    catalog_paths as risk_catalog_paths,
    load_risk_policy,
)
from app.services.engine_runs.service import constants_hash


CONSTANTS_SHA256_AT_96FD408 = "5e153fc0ffce4c6ab98193830832120caa0ea4e104837db0fff3f46b47d7e03f"


def _copy(paths, folder):
    folder.mkdir()
    for path in paths:
        shutil.copy(str(path), folder / path.name)
    return sorted(folder.glob("*.yaml"))


def _edit(folder, name, change):
    target = folder / name
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    change(data)
    target.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _synthetic_compute(folder, change=None):
    folder.mkdir()
    data = {
        "version": "compute-prices.synthetic.v1",
        "prices": [{
            "price_id": "synthetic.input_tokens",
            "version": "synthetic.v1",
            "provider": "synthetic-provider",
            "model": "synthetic-model",
            "unit": "input_token",
            "price_per_unit": "0.00000125",
            "currency": "USD",
            "effective_from": "2026-01-01",
            "effective_to": None,
            "basis": "Synthetic test fixture only; not a provider quote or current market price.",
            "billing_role": "charged",
            "bundle_id": None,
            "note": "Synthetic arithmetic fixture; no real-world price claim.",
        }],
    }
    if change is not None:
        change(data)
    path = folder / "prices.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return [path]


def test_ai_catalog_preserves_hypotheses_and_research_limits():
    catalog = load_ai_catalog()
    assert catalog.version == "ai.v1"
    assert len(catalog.assumptions) == 4
    hypotheses = [a for a in catalog.assumptions.values() if a.evidence_status == "judgment"]
    assert {a.effect for a in hypotheses} == {Decimal("2"), Decimal("5")}
    assert all(a.parameter_type == "throughput_multiplier" for a in hypotheses)
    assert all(a.default_applicability == "unreviewed" for a in hypotheses)
    assert all("not a Hoyack measurement" in a.uncertainty for a in hypotheses)

    cui = catalog.assumptions["cui2025.pooled_throughput"]
    assert cui.effect == Decimal("1.2608")
    assert cui.original_metric == "completed pull requests per week"
    assert cui.evidence_status == "published"
    assert cui.default_applicability == "unreviewed"
    assert "10.3% standard error" in cui.uncertainty
    assert "not a direct measurement of person-hour savings" in cui.uncertainty
    assert "February 2025" in cui.study_dates

    metr = catalog.assumptions["metr2025.task_time"]
    assert metr.effect == Decimal("1.19")
    assert metr.parameter_type == "time_ratio"
    assert "16 experienced open-source developers" in metr.population
    assert "246 tasks" in metr.population
    assert "not a universal contemporary slowdown" in metr.uncertainty


def test_ai_catalog_rejects_unknown_missing_and_unquoted_values(tmp_path):
    folder = tmp_path / "unknown"
    paths = _copy(ai_catalog_paths(), folder)
    _edit(folder, "assumptions.yaml", lambda d: d["assumptions"][0].update(extra="x"))
    with pytest.raises(AiCatalogError, match="extra"):
        load_ai_catalog(paths)

    folder = tmp_path / "missing"
    paths = _copy(ai_catalog_paths(), folder)
    _edit(folder, "assumptions.yaml", lambda d: d["assumptions"][0].pop("effect"))
    with pytest.raises(AiCatalogError, match="effect"):
        load_ai_catalog(paths)

    folder = tmp_path / "numeric"
    paths = _copy(ai_catalog_paths(), folder)
    _edit(folder, "assumptions.yaml", lambda d: d["assumptions"][0].update(effect=2))
    with pytest.raises(AiCatalogError, match="quoted decimal"):
        load_ai_catalog(paths)


def test_ai_catalog_rejects_duplicate_and_nonpositive_effects(tmp_path):
    folder = tmp_path / "duplicate"
    paths = _copy(ai_catalog_paths(), folder)
    _edit(folder, "assumptions.yaml", lambda d: d["assumptions"].append(dict(d["assumptions"][0])))
    with pytest.raises(AiCatalogError, match="duplicate"):
        load_ai_catalog(paths)

    for index, effect in enumerate(("0", "-1", "NaN", "Infinity")):
        folder = tmp_path / f"effect-{index}"
        paths = _copy(ai_catalog_paths(), folder)
        _edit(folder, "assumptions.yaml", lambda d, value=effect: d["assumptions"][0].update(effect=value))
        with pytest.raises(AiCatalogError, match="effect"):
            load_ai_catalog(paths)


def test_risk_policy_is_versioned_provisional_policy():
    policy = load_risk_policy()
    assert policy.version == "risk.v1"
    assert policy.algorithm == "splitmix64-acklam-v1"
    assert policy.default_trials == 10000
    assert policy.default_trials % policy.convergence_batches == 0
    assert policy.max_trials == 50000
    assert policy.quantile_rule == "sorted_linear.v1"
    assert policy.convergence_batches == 10
    assert policy.convergence_rule == "ten_batch_relative_spread.v1"
    assert policy.convergence_threshold == Decimal("0.05")
    assert policy.allocation_rule == "variance_contribution.v1"
    assert policy.quote_version == "quote.v1"
    assert policy.default_quote_percentile == 70
    assert "not calibrated" in policy.uncertainty_display
    assert "not assessed" in policy.uncertainty_display
    positional = type(policy)(
        "risk.v1", "splitmix64-acklam-v1", 10000, 50000, "sorted_linear.v1", 10,
        Decimal("0.05"), "variance_contribution.v1", "quote.v1", 70,
    )
    assert positional.convergence_rule == policy.convergence_rule
    assert positional.uncertainty_display == policy.uncertainty_display


def test_risk_policy_rejects_unknown_missing_and_unquoted_values(tmp_path):
    folder = tmp_path / "unknown"
    paths = _copy(risk_catalog_paths(), folder)
    _edit(folder, "policy.yaml", lambda d: d.update(extra="x"))
    with pytest.raises(RiskCatalogError, match="extra"):
        load_risk_policy(paths)

    folder = tmp_path / "missing"
    paths = _copy(risk_catalog_paths(), folder)
    _edit(folder, "policy.yaml", lambda d: d.pop("default_trials"))
    with pytest.raises(RiskCatalogError, match="default_trials"):
        load_risk_policy(paths)

    for index, (key, value) in enumerate((("default_trials", 10000), ("convergence_threshold", 0.05))):
        folder = tmp_path / f"numeric-{index}"
        paths = _copy(risk_catalog_paths(), folder)
        _edit(folder, "policy.yaml", lambda d, k=key, v=value: d.update({k: v}))
        with pytest.raises(RiskCatalogError, match="quoted"):
            load_risk_policy(paths)


def test_production_compute_catalog_has_no_asserted_prices():
    catalog = load_compute_prices()
    assert catalog.version == "compute-prices.v1"
    assert catalog.prices == {}


def test_synthetic_compute_price_loads_typed_decimal_and_metadata(tmp_path):
    catalog = load_compute_prices(_synthetic_compute(tmp_path / "synthetic"))
    price = catalog.prices["synthetic.input_tokens"]
    assert price.price_per_unit == Decimal("0.00000125")
    assert price.currency == "USD"
    assert price.effective_from == "2026-01-01"
    assert price.effective_to is None
    assert price.billing_role == "charged"
    assert price.bundle_id is None
    assert "Synthetic" in price.basis


def test_compute_catalog_rejects_unknown_missing_and_unquoted_values(tmp_path):
    paths = _synthetic_compute(tmp_path / "unknown", lambda d: d["prices"][0].update(extra="x"))
    with pytest.raises(ComputeCatalogError, match="extra"):
        load_compute_prices(paths)

    paths = _synthetic_compute(tmp_path / "missing", lambda d: d["prices"][0].pop("price_per_unit"))
    with pytest.raises(ComputeCatalogError, match="price_per_unit"):
        load_compute_prices(paths)

    paths = _synthetic_compute(tmp_path / "numeric", lambda d: d["prices"][0].update(price_per_unit=0.1))
    with pytest.raises(ComputeCatalogError, match="quoted decimal"):
        load_compute_prices(paths)


def test_live_cohorts_explicitly_mark_ai_inclusion_unknown():
    catalog = load_catalog()
    assert catalog.version == "methods.v1+coverage.v1+cohorts.v2+conversions.v1"
    assert all(c.ai_inclusion == "unknown" for c in catalog.cohorts)
    assert all(c.ai_inclusion_basis and c.ai_inclusion_basis != "not assessed" for c in catalog.cohorts)


def test_archived_phase2_cohorts_default_ai_inclusion_metadata(tmp_path):
    folder = tmp_path / "methods"
    paths = _copy(method_catalog_paths(), folder)

    def remove_phase3_metadata(data):
        data["version"] = "cohorts.v1"
        for cohort in data["cohorts"]:
            cohort.pop("ai_inclusion", None)
            cohort.pop("ai_inclusion_basis", None)

    _edit(folder, "cohorts.yaml", remove_phase3_metadata)
    catalog = load_catalog(paths)
    assert catalog.version == "methods.v1+coverage.v1+cohorts.v1+conversions.v1"
    assert all(c.ai_inclusion == "unknown" for c in catalog.cohorts)
    assert all(c.ai_inclusion_basis == "not assessed" for c in catalog.cohorts)


def test_partial_cohort_ai_inclusion_metadata_is_rejected(tmp_path):
    folder = tmp_path / "methods"
    paths = _copy(method_catalog_paths(), folder)
    _edit(folder, "cohorts.yaml", lambda d: d["cohorts"][0].pop("ai_inclusion_basis"))
    with pytest.raises(CatalogError, match="ai_inclusion"):
        load_catalog(paths)


def test_phase3_catalogs_stay_outside_constants_hash():
    phase3_names = {
        path.name
        for paths in (ai_catalog_paths(), risk_catalog_paths(), compute_catalog_paths())
        for path in paths
    }
    assert not phase3_names & {path.name for path in default_paths()}
    assert constants_hash() == CONSTANTS_SHA256_AT_96FD408
