"""backend/scripts/ceo_allow_estimation_tools.py adds the estimation tools to a profile's proposer allowlist."""

import subprocess
import sys
from pathlib import Path

import yaml

from tests.test_ceo_allow_script import CONFIG

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ceo_allow_estimation_tools.py"
NAMES = ["create_estimate_baseline", "list_estimate_baselines", "get_estimate_baseline", "review_estimate_baseline",
         "freeze_estimate_baseline", "supersede_estimate_baseline", "explain_engine_calculation",
         "verify_engine_run", "replay_engine_run", "list_estimate_audit", "get_engine_run_findings",
         "record_independent_check", "list_independent_checks", "reconcile_independent_check",
         "list_ai_assumptions", "list_compute_price_catalog", "create_estimate_comparison",
         "get_estimate_comparison", "list_estimate_comparisons"]


def run(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True, text=True, check=True)


def test_estimation_script_idempotent_with_backup(tmp_path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    run(config)
    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == CONFIG
    loaded = yaml.safe_load(config.read_text())
    assert loaded["mcp_servers"]["proposer"]["tools"]["include"][4:] == NAMES
    assert loaded["mcp_servers"]["other"]["tools"]["include"] == ["something_else"]
    after_first = config.read_text()
    second = run(config)
    assert config.read_text() == after_first and len(list(tmp_path.glob("config.yaml.bak-*"))) == 1
    assert "nothing to do" in second.stdout
