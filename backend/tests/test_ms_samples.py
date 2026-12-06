import re
from decimal import Decimal as D
from pathlib import Path

import pytest

from app.offer_templates.contracts import CostEntry, CostSnapshot, sample_item_placeholder
from app.offer_templates.managed_services import template
from app.offer_templates.managed_services.template import ManagedServicesTemplate
from app.offer_templates.managed_services.validation import NOT_CONFIGURED_CODES
from app.schemas.quote import check_kind_billing
from tests import managed_services_fixtures as fx
from tests.test_commercial_literals_gone import DELETED
from tests.test_identity_literals import FORBIDDEN

T = ManagedServicesTemplate()
SAMPLES = {s.sample_key: s for s in T.samples()}
FILES = sorted((Path(template.__file__).parent / "samples").glob("*.json"))
VENDORS = ("microsoft", "google", "amazon", "aws", "azure", "cisco", "datto", "kaseya", "connectwise", "datadog", "zoom")
EMPTY = CostSnapshot(as_of=fx.AS_OF, entries={})


def test_both_samples_load_in_file_order():
    assert [f.name for f in FILES] == ["managed_devops.json", "managed_it.json"]
    assert [(s.sample_key, s.name) for s in T.samples()] == [("managed_devops", "Managed DevOps"), ("managed_it", "Managed IT Services")]
    skus = [e["sku"] for s in T.samples() for e in s.catalog]
    assert len(skus) == len(set(skus)) == 5                                # a sku is unique in an organization's catalog


@pytest.mark.parametrize("key", ["managed_it", "managed_devops"])
def test_sample_parses_with_every_tenant_number_null_and_only_not_configured_errors(key):
    s = SAMPLES[key]; c = T.parse_config(s.config)                         # parses as shipped (record 9.4)
    assert (s.commercial_template, s.template_version) == ("managed_services", "1.0.0")
    assert set(s.offering) == {"name", "description", "deliverables", "exclusions"}
    assert (s.offering["name"], s.offering["description"]) == (s.name, s.description)
    assert fx.numbers(s.config) and all(v is None for v in fx.numbers(s.config))
    assert c.policies.margin_floor is None and c.terms.customer_term_months is None and c.terms.service_window == ""
    errors = {i.code for i in T.validate_offer(c, EMPTY).issues if i.severity == "error"}
    assert "price_not_configured" in errors and errors <= set(NOT_CONFIGURED_CODES)
    for entry in s.catalog:
        assert set(entry) == {"sample_item_key", "name", "kind", "unit", "billing", "sku"}
        assert entry["sku"] == f"SAMPLE-{entry['sample_item_key'].upper()}"
        check_kind_billing(entry["kind"], entry["billing"])
    used = {x.cost.catalog_item_id for x in c.components if x.cost.kind == "catalog"}
    assert used == {sample_item_placeholder(key, e["sample_item_key"]) for e in s.catalog}


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_sample_text_has_no_forbidden_literal_or_vendor_name(path):
    text = path.read_text(encoding="utf-8")
    assert [n for n in (*FORBIDDEN, *DELETED) if n in text] == []
    assert [v for v in VENDORS if re.search(rf"\b{v}\b", text, re.I)] == [] and "thunderstaff" not in text.lower()


def test_m1_follows_specification_6_6():
    s = SAMPLES["managed_it"]; c = T.parse_config(s.config)
    assert [d.key for d in c.drivers] == ["users", "workstations", "servers", "network_devices", "sites",
                                          "productivity_licenses", "printers", "phone_seats", "onsite_visits"]
    assert [x.key for x in c.components if x.requirement == "required"] == [
        "helpdesk", "rmm", "antivirus", "patching", "network_maintenance", "server_maintenance", "backup_checks",
        "reporting", "extra_endpoints"]
    assert [x.key for x in c.components if x.requirement == "optional"] == [
        "productivity_licenses", "printer_support", "voip", "onsite_support", "onboarding"]
    extra = next(x for x in c.components if x.key == "extra_endpoints").quantity
    assert (extra.driver, extra.allowance_driver, extra.allowance_per_unit) == ("workstations", "users", D("1"))
    assert c.package.price.kind == "unit_rates" and [r.driver for r in c.package.price.rates] == ["users", "sites"]
    assert c.terms.exclusions == s.offering["exclusions"] == [
        "Major migrations", "Hardware purchases", "Unsupported legacy systems", "Dedicated security operations center",
        "Physical security", "After-hours support that has not been approved"]
    assert list(T.discovery_schema(c, [])["properties"]) == ["users", "workstations", "servers", "network_devices", "sites"]
    assert "phone_seats" in T.discovery_schema(c, ["voip"])["properties"]


def test_ac11_m2_prices_a_retainer_plus_resources_usage_and_role_hours_without_a_workstation_driver():
    s = SAMPLES["managed_devops"]; c = T.parse_config(fx.fill_numbers(s.config))
    assert [d.key for d in c.drivers] == ["cloud_accounts", "environments", "clusters", "workloads", "repositories",
                                          "pipelines", "databases", "observability_gb", "incidents_per_month", "releases_per_month"]
    assert {d.classification for d in c.drivers} == {"resource", "usage"}
    assert c.terms.exclusions == ["Feature development", "Major replatforming", "24/7 coverage without confirmed capacity",
                                  "Dedicated security operations"]
    entries = [fx.role("platform_engineer", "80"), fx.role("site_reliability_engineer", "90"), fx.role("devops_engineer", "70"),
               CostEntry(allocation_key="observability", unit_cost=D("0.3"), currency="USD", source="cost_version")]
    request = fx.request(selected_optional=["environment_operations", "observability"],
                         quantities=fx.qty(cloud_accounts=2, repositories=12, incidents_per_month=6, environments=4, observability_gb=200))
    r = T.calculate_quote(request, c, fx.costs(*entries))
    by_key = {l.key: l for l in r.lines}
    assert r.state == "calculated" and [i for i in r.issues if i.severity == "error"] == []
    assert (by_key["package"].name, by_key["package"].amount, by_key["package"].cost) == ("Platform operations retainer", D("4000"), D("3580"))
    assert (by_key["environment_operations"].quantity, by_key["environment_operations"].amount) == (D("4"), D("400"))
    assert (by_key["observability"].billing, by_key["observability"].cost, by_key["observability"].amount) == ("usage", D("60"), D("75"))
    assert (by_key["cloud_spend"].amount, by_key["cloud_administration"].included_in) == (D("0"), "package")
    assert (r.totals.recurring_monthly, r.totals.usage_estimate_monthly, r.totals.one_time) == (D("4400"), D("75"), D("0"))
    assert r.workload.hours_by_role == {"platform_engineer": D("20"), "site_reliability_engineer": D("22")}
