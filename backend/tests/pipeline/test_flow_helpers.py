import json

import pytest

from tests.pipeline import flow


def test_wait_until_returns_the_first_matching_payload() -> None:
    seen = iter([{"status": "queued"}, {"status": "running"}, {"status": "completed", "terminal": True}])
    assert flow.wait_until(lambda: next(seen), lambda s: s.get("terminal"), budget=2, every=0)["status"] == "completed"


def test_wait_until_dumps_the_last_payload() -> None:
    with pytest.raises(TimeoutError, match="last payload: {'status': 'running'}"):
        flow.wait_until(lambda: {"status": "running"}, lambda s: False, budget=0.05, every=0.01)


def test_manifest_attests_the_gateway_cap(tmp_path) -> None:
    path = flow.write_manifest(tmp_path, {"adversary-cfo-astra": "gpt-x"}, writer="proposal-writer")
    manifest = json.loads(path.read_text())
    assert manifest["gateway"]["api_server_max_normalized_text_length"] == 1_048_576
    assert set(manifest["profiles"]) == {"adversary-cfo-astra", "proposal-writer"}
    assert manifest["profiles"]["adversary-cfo-astra"]["tools_enabled"] is False


def test_check_report_names() -> None:
    report = {"findings": [{"id": "msa_placeholder", "severity": "warn"}, {"id": "placeholder", "severity": "block"},
                           {"id": "chart_missing", "severity": "warn"}]}
    assert flow.warn_names(report) == ["chart_missing", "msa_placeholder"]
    assert flow.block_names(report) == ["placeholder"]
