"""render_samples.py: the --break-rules, --layout and --layout-report switches, with the renderer faked."""
import json
import types

import pytest
from sqlalchemy.pool import StaticPool

import app.core.db as db
from app.services import design_tokens, document_service
from scripts import render_samples

PID = "0f1e2d3c-4b5a-4978-8d6e-5f4a3b2c1d0e"
REPORT = {"kit_state": "absent", "renders": 3,
          "pages": [{"page": 1, "fill": 1.0, "sections": ["Engagement at a Glance"]},
                    {"page": 2, "fill": 0.31, "sections": ["Overview & Objectives"]}],
          "repairs": [{"page": 2, "section": "Overview & Objectives", "rung": "move_up",
                       "detail": "Issues You Face packed onto page 2", "kind": None}],
          "declined": [], "kinds_used": [], "left": [{"page": 2, "fill": 0.31, "reason": "medium hole; kit absent"}], "wording": []}


@pytest.fixture
def faked(monkeypatch, tmp_path):
    """generate_pdf writes a stub PDF and records the two switches as it saw them; no Postgres, no Chromium."""
    seen = {}
    real_make_engine = db.make_engine
    monkeypatch.setattr(db, "make_engine", lambda url, **kw: real_make_engine("sqlite://", poolclass=StaticPool))

    def fake_generate_pdf(session, proposal_id, *, output_dir, persist, **kw):
        assert persist is False and str(proposal_id) == PID
        seen.update(break_rules=design_tokens.BREAK_RULES_ENABLED, layout=document_service.LAYOUT_PASS_ENABLED)
        (output_dir / "sample-1.0-0f1e2d3c.pdf").write_bytes(b"%PDF-1.7 stub")
        layout = REPORT if document_service.LAYOUT_PASS_ENABLED else None
        report = {"format": "pdf", "forced": False, "findings": [], "overridden": [], "layout": layout}
        return types.SimpleNamespace(storage_key="sample-1.0-0f1e2d3c.pdf", check_report_json=json.dumps(report))

    monkeypatch.setattr(document_service, "generate_pdf", fake_generate_pdf)
    monkeypatch.setattr(design_tokens, "BREAK_RULES_ENABLED", True)   # AttributeError until Step 3 adds the flags
    monkeypatch.setattr(document_service, "LAYOUT_PASS_ENABLED", True)
    return seen, tmp_path / "out"


def test_switches_default_on_and_off_turns_both_flags_off(faked):
    seen, out = faked
    assert render_samples.main([PID, "--out", str(out), "--pdf"]) == 0
    assert seen == {"break_rules": True, "layout": True}
    assert render_samples.main([PID, "--out", str(out), "--pdf", "--break-rules", "off", "--layout", "off"]) == 0
    assert seen == {"break_rules": False, "layout": False}


def test_switch_values_are_on_or_off_only(faked, capsys):
    _, out = faked
    with pytest.raises(SystemExit) as exc:
        render_samples.main([PID, "--out", str(out), "--pdf", "--layout", "maybe"])
    assert exc.value.code == 2 and "invalid choice: 'maybe'" in capsys.readouterr().err


def test_layout_report_prints_the_block_and_writes_layout_json(faked, capsys):
    _, out = faked
    assert render_samples.main([PID, "--out", str(out), "--pdf", "--layout-report"]) == 0
    assert json.loads((out / "layout.json").read_text()) == REPORT
    captured = capsys.readouterr()
    assert "layout: kit_state=absent renders=3 pages=2 repairs=1 left=1 kinds=-" in captured.err
    assert "  page  2 fill 0.31  Overview & Objectives" in captured.err
    assert "  repair p2 Overview & Objectives move_up: Issues You Face packed onto page 2" in captured.err
    assert "  left   p2 fill 0.31: medium hole; kit absent" in captured.err
    assert any(line.endswith("/layout.json") for line in captured.out.splitlines())  # listed with the written files


def test_layout_report_with_layout_off_says_so_and_writes_no_file(faked, capsys):
    _, out = faked
    assert render_samples.main([PID, "--out", str(out), "--pdf", "--layout", "off", "--layout-report"]) == 0
    assert "layout: none (layout pass off, or a Gov export)" in capsys.readouterr().err
    assert not (out / "layout.json").exists()



@pytest.mark.parametrize("chopped_kept", [False, True])
def test_capture_scanner_uses_only_final_kept_kit_figure(faked, monkeypatch, chopped_kept):
    from app.services.charts import render as chart_render
    from scripts.layout_before_after import kept_label_cuts

    _, out = faked
    def renderer(spec, **kwargs):
        return chart_render.ChartImage("phase_gate", f"<svg><text>{'discarde' if spec['title'] == 'discarded readiness' else ('launc' if chopped_kept else spec['title'])}</text></svg>", out / "x.png", "Plan", "", "")
    monkeypatch.setattr(chart_render, "render_chart", renderer)
    real = document_service.generate_pdf
    def pdf(*args, capture_print, **kwargs):
        chart_render.render_chart({"title": "discarded readiness"})
        spec = {"title": "launch readiness"}
        kept = chart_render.render_chart(spec)
        # The renderer may mutate input after capture: the retained spec is a deep copy.
        spec["title"] = "mutated"
        capture_print('<html><figure class="kit-insert">' + kept.svg + '</figure><p>Final TOC 6</p></html>')
        return real(*args, **kwargs)
    monkeypatch.setattr(document_service, "generate_pdf", pdf)
    assert render_samples.main([PID, "--out", str(out), "--pdf", "--print-html", "--chart-specs"]) == 0
    assert [s['title'] for s in json.loads((out / "chart_specs.json").read_text())] == ["launch readiness"]
    assert (out / "kept-print.html").read_text().endswith('<p>Final TOC 6</p></html>')
    assert bool(kept_label_cuts(out)) is chopped_kept
    assert chart_render.render_chart is renderer


def test_capture_restores_renderer_on_missing_capture_or_export_failure(faked, monkeypatch):
    from app.services.charts import render as chart_render
    _, out = faked
    original = chart_render.render_chart
    with pytest.raises(RuntimeError, match="Missing required kept"):
        render_samples.main([PID, "--out", str(out), "--chart-specs"])
    assert chart_render.render_chart is original
    def fail(*args, **kwargs):
        raise RuntimeError("export failed")
    monkeypatch.setattr(document_service, "generate_pdf", fail)
    with pytest.raises(RuntimeError, match="export failed"):
        render_samples.main([PID, "--out", str(out), "--chart-specs"])
    assert chart_render.render_chart is original
