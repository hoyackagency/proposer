import subprocess
import sys
from pathlib import Path

import pytest

from app.offer_templates.contracts import OfferTemplate
from app.offer_templates.registry import (
    BUILTIN_MODULES,
    UnknownTemplate,
    get_template,
    list_templates,
)
from app.offer_templates.software_development import TEMPLATE_VERSION
from app.offer_templates.software_development.template import (
    SoftwareDevelopmentTemplate,
)
from tests.sd_fixtures import hoyack_config

T = SoftwareDevelopmentTemplate()


def test_registered_and_listed():
    got = get_template("software_development")
    assert isinstance(got, OfferTemplate) and got.version == TEMPLATE_VERSION == "1.0.0"
    assert got.name == "Software development" and got.estimation_model == "planning_catalog"
    assert [t.key for t in list_templates()] == ["managed_services", "software_development"]
    assert BUILTIN_MODULES[-1] == "app.offer_templates.software_development.template"
    with pytest.raises(UnknownTemplate):
        get_template("software_development", "9.9.9")


def test_registered_from_a_fresh_process():
    code = 'from app.offer_templates.registry import get_template; print(get_template("software_development").version)'
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=Path(__file__).resolve().parents[1])
    assert out.stdout.strip() == "1.0.0"


def test_config_summary_counts():
    assert T.config_summary(hoyack_config()) == {"planning_items": 16, "roles": 2, "capacity_blocks": 1, "time_and_materials": 1}


def test_blank_config_unsets_numbers_keeps_method():
    blank = T.blank_config(hoyack_config())
    assert all(r.get("bill_rate") is None for r in blank["roles"])
    block = blank["capacity_blocks"][0]
    assert not {"included_hours", "block_price", "overage_rate"} & set(block) or all(block.get(k) is None for k in ("included_hours", "block_price", "overage_rate"))
    parsed = T.parse_config(blank)
    assert parsed.planning.rules == hoyack_config().planning.rules
    assert parsed.planning.items == hoyack_config().planning.items
    assert T.blank_config(parsed) == blank


def test_cost_keys_are_role_keys():
    assert {r.allocation_key for r in T.cost_keys(hoyack_config())} == {"role:delivery_lead", "role:engineer"}
