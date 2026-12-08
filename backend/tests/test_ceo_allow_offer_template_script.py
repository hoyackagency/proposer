"""backend/scripts/ceo_allow_offer_template_tools.py adds the commercial-template tools to a profile's allowlist."""
import ast
import re
import subprocess
import sys
from pathlib import Path

import yaml

from tests.test_ceo_allow_script import CONFIG
from tests.test_offer_template_mcp_parity import MCP_ROUTES

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ceo_allow_offer_template_tools.py"
# The MCP tool module: beside backend/ in the repository, inside the backend root (/app) in the test image.
MCP_TOOLS = next(p for p in (Path(__file__).resolve().parents[n] / "mcp-server" / "proposer_mcp" / "tools" /
                             "offer_templates.py" for n in (2, 1)) if p.is_file())
NAMES = ["list_offering_templates", "get_offering_template", "list_sample_offerings", "list_offering_blueprints",
         "get_offering_blueprint", "import_sample_offering", "clone_offering", "get_offering_commercial", "update_offering_commercial", "validate_offering",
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
    assert len(NAMES) == 17 and loaded["mcp_servers"]["proposer"]["tools"]["include"][4:] == NAMES
    assert loaded["mcp_servers"]["other"]["tools"]["include"] == ["something_else"]
    assert "+      - simulate_offering_margin" in first.stdout
    after_first = config.read_text()
    second = run(config)
    assert config.read_text() == after_first and len(list(tmp_path.glob("config.yaml.bak-*"))) == 1
    assert "nothing to do" in second.stdout


def test_a_profile_that_allows_the_first_fifteen_gains_the_two_blueprint_tools(tmp_path) -> None:
    """The ceo profile ran the script when it listed fifteen tools: a second run adds only the two new ones."""
    blueprint_tools = ["list_offering_blueprints", "get_offering_blueprint"]
    fifteen = [name for name in NAMES if name not in blueprint_tools]
    config = tmp_path / "config.yaml"
    before = yaml.safe_load(CONFIG)
    before["mcp_servers"]["proposer"]["tools"]["include"] += fifteen
    config.write_text(yaml.safe_dump(before, sort_keys=False))
    out = run(config).stdout
    include = yaml.safe_load(config.read_text())["mcp_servers"]["proposer"]["tools"]["include"]
    assert include[-2:] == blueprint_tools and sorted(include[4:]) == sorted(NAMES) and len(include) == len(set(include))
    assert f"added: {', '.join(blueprint_tools)}." in out and "nothing to do" in run(config).stdout


def test_allowlist_names_are_the_registered_mcp_tools() -> None:
    tree = ast.parse(SCRIPT.read_text())
    tools = next(ast.literal_eval(node.value) for node in tree.body
                 if isinstance(node, ast.Assign) and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["TOOLS"])
    registered = re.findall(r"@mcp\.tool\(\)\s+def (\w+)\(", MCP_TOOLS.read_text())
    assert list(tools) == NAMES == registered == list(MCP_ROUTES)
