import pytest

from app.services import charts
from app.services import engine_pricing_render as render
from app.services.charts.render import ChartImage
from app.services.engine_pricing import bind_gov, bind_standard
from tests.test_engine_pricing_gov import generate, offer, seed, session  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401


@pytest.fixture
def fake_render(monkeypatch, tmp_path):
    from PIL import Image

    def fake(spec, cache_dir=None):
        png = tmp_path / f"{spec['kind']}.png"
        Image.new("RGB", (10, 10), "white").save(png)
        return ChartImage(kind=spec["kind"],
                          svg=f'<svg class="{spec["kind"]}"><title>{spec["title"]}</title>'
                              f'<text x="1" y="2">$12,345</text><text x="1" y="9">40%</text></svg>',
                          png_path=png, title=spec["title"], caption=spec["caption"], alt=spec["alt"],
                          width=spec["width"], height=spec["height"])

    monkeypatch.setattr(charts.render, "render_chart", fake)


def latest(s, proposal):
    import app.services.document_service as docs
    return docs.latest_proposal_draft(s, proposal.id)


def test_markers_and_charts_on_the_bound_draft(offered, fake_render) -> None:
    s, proposal, run, tmp_path = offered
    bound_draft = bind_standard(s, proposal, latest(s, proposal), charts=True)
    for kind in ("heatmap", "timeline", "cone"):
        assert render.chart_marker(kind) in bound_draft.pricing
    assert set(bound_draft.engine_charts["images"]) == {"heatmap", "timeline", "cone"}
    assert "chart:" not in bound_draft.engine_contract["fees"] + bound_draft.engine_contract["schedule"]
    assert "engine_charts" not in bound_draft.model_dump()
    order = [bound_draft.pricing.index(render.chart_marker(k)) for k in ("heatmap", "timeline", "cone")]
    assert order == sorted(order)


def test_switch_off_or_no_offer_emits_nothing(offered, fake_render) -> None:
    s, proposal, run, tmp_path = offered
    proposal.include_charts = False
    s.add(proposal); s.commit()
    bound_draft = bind_standard(s, proposal, latest(s, proposal), charts=True)
    assert "chart:" not in bound_draft.pricing and bound_draft.engine_charts is None


def test_omitted_chart_has_no_marker(offered, monkeypatch, fake_render) -> None:
    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(charts.data, "heatmap_spec", lambda *a: (_ for _ in ()).throw(charts.data.ChartOmitted("only one team size is available")))
    bound_draft = bind_standard(s, proposal, latest(s, proposal), charts=True)
    assert render.chart_marker("heatmap") not in bound_draft.pricing
    assert ("heatmap", "only one team size is available") in bound_draft.engine_charts["omitted"]


def test_render_failure_never_raises(offered, monkeypatch) -> None:
    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(charts.render, "render_chart", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    bound_draft = bind_standard(s, proposal, latest(s, proposal), charts=True)
    assert "chart:" not in bound_draft.pricing and len(bound_draft.engine_charts["omitted"]) == 3


def test_include_charts_defaults_true_and_is_patchable(api) -> None:
    http, s, proposal = api
    body = http.get(f"/api/v1/proposals/{proposal.id}").json()
    assert body["include_charts"] is True
    assert http.patch(f"/api/v1/proposals/{proposal.id}", json={"include_charts": False}).json()["include_charts"] is False


def test_gov_price_section_carries_markers_in_gov_order(session, fake_render) -> None:
    proposal = seed(session, context=False)
    _, draft = generate(session, proposal)
    offer(session, proposal)
    bound_draft = bind_gov(session, proposal, draft, charts=True)
    content = next(s for s in bound_draft.sections if s.id == "price_cost").content
    order = [content.index(render.chart_marker(k)) for k in ("timeline", "heatmap", "cone")]
    assert order == sorted(order)
    assert set(bound_draft.engine_charts["images"]) == {"heatmap", "timeline", "cone"}
    assert "engine_charts" not in bound_draft.model_dump()
    proposal.include_charts = False
    session.add(proposal); session.commit()
    off = bind_gov(session, proposal, draft, charts=True)
    assert off.engine_charts is None and "chart:" not in next(s for s in off.sections if s.id == "price_cost").content


def test_non_chart_callers_never_render(offered, monkeypatch) -> None:
    from app.services import engine_pricing
    from app.services.adversarial import revision
    from app.services.adversarial.packet import build_packet

    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(charts.render, "render_chart", lambda *a, **k: (_ for _ in ()).throw(AssertionError("rendered")))
    draft = latest(s, proposal)
    assert engine_pricing.bind_standard(s, proposal, draft).engine_charts is None
    raw = draft.model_dump()
    out = revision._engine_raw(s, proposal, None, raw)
    assert out is not None and "chart:" not in str(out)
    packet = build_packet(s, proposal, raw, "rev")
    assert "chart:" not in str(packet)


def test_msa_fields_route_never_renders(offered, monkeypatch) -> None:
    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(charts.render, "render_chart", lambda *a, **k: (_ for _ in ()).throw(AssertionError("rendered")))
    from fastapi.testclient import TestClient
    from app.main import app
    response = TestClient(app).get(f"/api/v1/proposals/{proposal.id}/msa-fields")
    assert response.status_code == 200 and "chart:" not in response.text


def test_resolve_charts_with_missing_run_omits(offered, monkeypatch) -> None:
    from app.services import engine_pricing
    s, proposal, run, tmp_path = offered
    view = engine_pricing.engine_offer_view(s, proposal)
    monkeypatch.setattr(charts.render, "render_chart", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no spec should render")))
    monkeypatch.setattr(charts, "wanted", lambda *a: True)
    monkeypatch.setattr(s, "get", lambda *a, **k: None)
    result = engine_pricing._resolve_charts(s, proposal, latest(s, proposal), view)
    assert result["images"] == {} and len(result["omitted"]) == 3


def test_resolve_kit_builds_kit_kinds_from_rows_and_schedule(fake_render, tmp_path) -> None:
    from app.services.layout.kit import ChartCandidate
    from tests.test_charts_data import ASSUMPTION, KPI_PAIRS, RISKS, _uneven_schedule

    schedule = _uneven_schedule()
    candidates = [ChartCandidate(section="Pricing", kind="pricing_bar"),
                  ChartCandidate(section="Issues You Face", kind="kpi_before_after", rows=KPI_PAIRS, assumption=ASSUMPTION),
                  ChartCandidate(section="How we manage risk", kind="risk_heatmap", rows=RISKS),
                  ChartCandidate(section="Pricing", kind="pricing_bar"),  # a second nomination of a kind is ignored
                  ChartCandidate(section="Pricing", kind="cone"),
                  ChartCandidate(section="Executive Summary", kind="commitments", rows=[{"what": "w", "by_when": "b", "milestone": "M1"}]),
                  ChartCandidate(section="Overview & Objectives", kind="phases"),
                  ChartCandidate(section="Executive Summary", kind="milestone")]   # numeric: drawn from the schedule like phases
    result = charts.resolve_kit(candidates, schedule, cache_dir=tmp_path)
    assert set(result["images"]) == {"pricing_bar", "kpi_before_after", "risk_heatmap", "phases", "milestone"}
    assert result["images"]["pricing_bar"].title == "M2 Build is 58% of the $36,000 investment"
    assert [p["share"] for p in result["rows"]["pricing_bar"]] == [17, 58, 25] and len(result["rows"]["phases"]) == 3 == len(result["rows"]["milestone"])
    assert result["images"]["kpi_before_after"].width == 624 and result["images"]["kpi_before_after"].height == 72 + 30 * 2
    assert ("cone", "engine charts print only with an adopted offer") in result["omitted"]
    assert "commitments" not in result["images"] and "commitments" not in {k for k, _ in result["omitted"]}  # tables are HTML-stage
    thin = charts.resolve_kit([ChartCandidate(section="How we manage risk", kind="risk_heatmap", rows=RISKS[:4])], None, cache_dir=tmp_path)
    assert thin["images"] == {} and thin["omitted"] == [("risk_heatmap", "fewer than five risks")]
    no_schedule = charts.resolve_kit([ChartCandidate(section="Pricing", kind="pricing_bar")], None, cache_dir=tmp_path)
    assert no_schedule["omitted"] == [("pricing_bar", "the engagement schedule is unavailable")]
    # A6: a mask runs over every spec string before the render, so the SVG itself carries the masked text (Task 9 passes _upwork_safe_text).
    masked = charts.resolve_kit([ChartCandidate(section="Issues You Face", kind="kpi_before_after", assumption="Mail brandon@hoyack.com for the study",
                                                rows=[{**KPI_PAIRS[0], "metric": "Hours spent on www.hoyack.com forms"}, KPI_PAIRS[1]])],
                                schedule, cache_dir=tmp_path, mask=lambda s: s.replace("brandon@hoyack.com", "##########").replace("www.hoyack.com", "##########"))
    assert masked["images"]["kpi_before_after"].alt.endswith("Assumption: Mail ########## for the study") and "hoyack.com" not in masked["images"]["kpi_before_after"].svg
    assert "Hours spent on ########## forms" in masked["images"]["kpi_before_after"].title and masked["rows"]["kpi_before_after"][0]["label"].startswith("Hours spent on ##########")
