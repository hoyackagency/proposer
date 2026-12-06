"""backend/scripts/ceo_allow_offer_template_tools.py adds the commercial-template tools to a profile's allowlist."""
import subprocess
import sys
from pathlib import Path

import yaml

from tests.test_ceo_allow_script import CONFIG

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ceo_allow_offer_template_tools.py"
NAMES = ["list_offering_templates", "get_offering_template", "list_sample_offerings", "import_sample_offering",
         "clone_offering", "get_offering_commercial", "update_offering_commercial", "validate_offering",
         "list_offering_versions", "get_offering_version", "get_offering_discovery_requirements",
         "calculate_offering_price", "simulate_offering_margin", "list_labor_roles", "list_catalog_cost_versions"]


def run(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True, text=True, check=True)


def test_offer_template_script_idempotent_with_backup(tmp_path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    first = run(config)
    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == CONFIG
    loaded = yaml.safe_load(config.read_text())
    assert len(NAMES) == 15 and loaded["mcp_servers"]["proposer"]["tools"]["include"][4:] == NAMES
    assert loaded["mcp_servers"]["other"]["tools"]["include"] == ["something_else"]
    assert "+      - simulate_offering_margin" in first.stdout
    after_first = config.read_text()
    second = run(config)
    assert config.read_text() == after_first and len(list(tmp_path.glob("config.yaml.bak-*"))) == 1
    assert "nothing to do" in second.stdout
