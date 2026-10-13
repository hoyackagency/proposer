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

    png = tmp_path / "c.png"
    Image.new("RGB", (10, 10), "white").save(png)

    def fake(spec, cache_dir=None):
        return ChartImage(kind=spec["kind"], svg=f'<svg class="{spec["kind"]}"><title>{spec["title"]}</title></svg>',
                          png_path=png, title=spec["title"], caption=spec["caption"], alt=spec["alt"])

    monkeypatch.setattr(charts.render, "render_chart", fake)


def latest(s, proposal):
    import app.services.document_service as docs
    return docs.latest_proposal_draft(s, proposal.id)


def test_markers_and_charts_on_the_bound_draft(offered, fake_render) -> None:
    s, proposal, run, tmp_path = offered
    bound_draft = bind_standard(s, proposal, latest(s, proposal))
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
    bound_draft = bind_standard(s, proposal, latest(s, proposal))
    assert "chart:" not in bound_draft.pricing and bound_draft.engine_charts is None


def test_omitted_chart_has_no_marker(offered, monkeypatch, fake_render) -> None:
    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(charts.data, "heatmap_spec", lambda *a: (_ for _ in ()).throw(charts.data.ChartOmitted("only one team size is available")))
    bound_draft = bind_standard(s, proposal, latest(s, proposal))
    assert render.chart_marker("heatmap") not in bound_draft.pricing
    assert ("heatmap", "only one team size is available") in bound_draft.engine_charts["omitted"]


def test_render_failure_never_raises(offered, monkeypatch) -> None:
    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(charts.render, "render_chart", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    bound_draft = bind_standard(s, proposal, latest(s, proposal))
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
    bound_draft = bind_gov(session, proposal, draft)
    content = next(s for s in bound_draft.sections if s.id == "price_cost").content
    order = [content.index(render.chart_marker(k)) for k in ("timeline", "heatmap", "cone")]
    assert order == sorted(order)
    assert set(bound_draft.engine_charts["images"]) == {"heatmap", "timeline", "cone"}
    assert "engine_charts" not in bound_draft.model_dump()
    proposal.include_charts = False
    session.add(proposal); session.commit()
    off = bind_gov(session, proposal, draft)
    assert off.engine_charts is None and "chart:" not in next(s for s in off.sections if s.id == "price_cost").content
