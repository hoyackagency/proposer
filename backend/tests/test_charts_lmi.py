import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.models.engine_run import EngineRun
from app.services import charts
from app.services.charts import render
from app.services.charts.render import find_chromium
from app.services.engine_pricing import _view
from app.services.engine_runs.pipeline import run_engines
from tests.engine_run_fixtures import lmi_available, lmi_input

pytestmark = pytest.mark.skipif(not lmi_available() or find_chromium() is None, reason="needs LMI mechanics and Chromium")
OUT = Path.home() / ".cache" / "proposer-chart-tests" / "lmi"


def test_lmi_charts_render(monkeypatch) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(render, "_default_dir", lambda: OUT)
    inputs = lmi_input()
    result = run_engines(inputs)
    run = EngineRun(proposal_id=uuid4(), status=result.status, inputs_json=inputs.model_dump_json(),
                    outputs_json=json.dumps(result.outputs), versions_json="{}", adopted=True)
    client = result.outputs["client"]
    view = _view(run, next(r for r in client["menu"] if r["row_id"] == "R3@30"), client)
    out = charts.resolve(view, run)
    assert set(out["images"]) == {"heatmap", "timeline", "cone"}, out["omitted"]
    print("\n".join(str(img.png_path) for img in out["images"].values()))
