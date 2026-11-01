"""backend/scripts/ceo_allow_cover_tools.py adds the cover tools to a profile's proposer allowlist, once, with a backup."""

import subprocess
import sys
from pathlib import Path

import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ceo_allow_cover_tools.py"  # backend/ on the host, /app in the image

CONFIG = """\
model:
  default: gpt-6
mcp_servers:
  proposer:
    command: /opt/proposer-mcp
    args: []
    env:
      PROPOSER_API_BASE: http://localhost:8000/api/v1
    enabled: true
    timeout: 1500
    tools:
      include:
      - get_visuals
      - generate_visuals
      - regenerate_visual
      - update_visual_slot
  other:
    tools:
      include:
      - something_else
platforms:
  api_server:
    enabled: true
"""


def run(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True, text=True, check=True)


def test_ceo_script_idempotent_with_backup(tmp_path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    first = run(config)
    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == CONFIG
    loaded = yaml.safe_load(config.read_text())
    assert loaded["mcp_servers"]["proposer"]["tools"]["include"] == [
        "get_visuals", "generate_visuals", "regenerate_visual", "update_visual_slot", "pick_cover", "retry_cover",
        "list_recordings", "list_sources", "review_source", "get_definition_preview", "create_definition_snapshot"]
    assert "delete_client" not in config.read_text()  # destructive tools are the owner's to grant
    assert loaded["mcp_servers"]["other"]["tools"]["include"] == ["something_else"]  # only the proposer list changed
    assert loaded["platforms"] == {"api_server": {"enabled": True}}
    assert "+      - pick_cover" in first.stdout and "+      - retry_cover" in first.stdout
    after_first = config.read_text()
    second = run(config)
    assert config.read_text() == after_first and len(list(tmp_path.glob("config.yaml.bak-*"))) == 1
    assert "nothing to do" in second.stdout


def test_ceo_script_adds_only_the_missing_tool(tmp_path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG.replace("      - update_visual_slot\n", "      - update_visual_slot\n      - pick_cover\n"))
    run(config)
    include = yaml.safe_load(config.read_text())["mcp_servers"]["proposer"]["tools"]["include"]
    assert include.count("pick_cover") == 1 and include[-1] == "create_definition_snapshot"
    assert include[include.index("update_visual_slot") + 1:] == [
        "pick_cover", "retry_cover", "list_recordings", "list_sources", "review_source", "get_definition_preview",
        "create_definition_snapshot"]


def test_ceo_script_refuses_a_config_without_the_list(tmp_path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("model:\n  default: x\n")
    done = subprocess.run([sys.executable, str(SCRIPT), str(config)], capture_output=True, text=True)
    assert done.returncode != 0 and not list(tmp_path.glob("*.bak-*")) and config.read_text() == "model:\n  default: x\n"
