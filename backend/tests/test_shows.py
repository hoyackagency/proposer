"""17-15 step 3: a person chooses what one proposal shows; the cone of uncertainty and its words."""
import json
import re
import zipfile
from pathlib import Path

import pytest

import app.services.document_service as docs
from app.models import Proposal
from app.schemas.defaults_snapshot import DefaultsSnapshot
from app.services import defaults_snapshot, shows
from app.services.charts import choices, data, ranges, uncertainty
from app.services.engine_pricing import bind_standard, engine_offer_view
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_charts_render import needs_chromium
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401
from tests.test_story_point_offer import adopt_story_run

FOUR = [("Discovery and plan", "1", 16, 20, 27), ("Design", "2", 42, 52, 71), ("Build and test", "4", 88, 108, 151), ("Release", "5", 98, 120, 170)]


def typed(basis="each", rows=FOUR, unit="milestone", with_ai=None) -> dict:
    return {"basis": basis, "unit": unit, "with_ai": with_ai, "trials": None, "steps": [
        {"id": f"M{i}", "label": label, "week": week, "low": str(low), "likely": str(likely), "high": str(high)}
        for i, (label, week, low, likely, high) in enumerate(rows, 1)]}


def show(session, proposal, graphs, *, notes=None, drawings="new"):
    snapshot = proposal.defaults_snapshot or defaults_snapshot.current_defaults(session, proposal.organization_id).model_dump(mode="json")
    chosen = {"v": 1, "drawings": drawings, "graphs": graphs, "cover": None, **({} if notes is None else {"notes": notes})}
    proposal.defaults_snapshot = {**snapshot, "shows": chosen}
    session.add(proposal); session.commit(); session.refresh(proposal)


def printed(session, proposal, tmp_path) -> tuple[str, str, str]:
    record = docs.generate_markdown(session, proposal.id, force=True, output_dir=tmp_path / "md")
    markdown = (tmp_path / "md" / record.storage_key).read_text(encoding="utf-8")
    record = docs.generate_docx(session, proposal.id, force=True, output_dir=tmp_path / "docx")
    xml = zipfile.ZipFile(tmp_path / "docx" / record.storage_key).read("word/document.xml").decode()
    return markdown, xml, docs.render_preview_html(session, proposal.id)


def test_the_cone_uses_the_typed_figures_and_nothing_else() -> None:
    spec = uncertainty.spec({**typed(), "priced": True})
    assert [(s["low"], s["likely"], s["high"]) for s in spec["steps"]] == [(16, 20, 27), (42, 52, 71), (88, 108, 151), (98, 120, 170)]
    assert "between 98 and 170 hours" in spec["caption"] and "8 in 10" not in spec["caption"]
    assert spec["notes"][-1] == "The price stays the same if this takes longer." and "McConnell" not in spec["source"]
    assert "Release, week 5: 120 hours expected, 22 less to 50 more" in spec["alt"]
    assert not re.search(r"[%$]|\d{4}-\d\d", json.dumps(spec))


def test_the_published_range_is_named_and_only_a_guide() -> None:
    spec = uncertainty.spec({**typed("published", with_ai=["design", "build"]), "priced": False})
    assert "McConnell, Construx Software, 2010" in spec["source"] and "only a guide" in spec["notes"][1]
    assert spec["caption"].endswith("This counts on working with AI for design and build.")


@pytest.mark.parametrize(("rows", "reason"), [
    (FOUR[:1], ranges.TOO_FEW),
    ([("A", None, 10, 10, 10), ("B", None, 20, 20, 20)], ranges.NO_RANGE),
    ([("A", None, 10, 20, 60), ("B", None, 30, 40, 70)], "In the trials the range gets narrower after A, so there is no cone to show."),
])
def test_a_range_that_makes_no_cone_says_why(rows, reason) -> None:
    with pytest.raises(data.ChartOmitted, match=re.escape(reason)):
        ranges.check(typed(rows=rows))


def test_nothing_chosen_prints_the_older_drawings(offered, fake_render) -> None:
    session, proposal, *_ = offered
    adopt_story_run(session, proposal)
    proposal.defaults_snapshot = {k: v for k, v in (proposal.defaults_snapshot or {}).items() if k != "shows"} or None
    session.add(proposal); session.commit()
    draft = bind_standard(session, proposal, docs.latest_proposal_draft(session, proposal.id), charts=True)
    assert set(draft.engine_charts["images"]) == {"heatmap", "timeline", "cone", "story_points"}


def test_each_graph_and_note_prints_only_when_chosen(offered, fake_render) -> None:
    session, proposal, _, tmp_path = offered
    adopt_story_run(session, proposal)
    show(session, proposal, ["cone_published", "timeline", "team_sizes", "points"])
    markdown, xml, html = printed(session, proposal, tmp_path)
    for kind in ("uncertainty_cone", "phases", "team_options", "story_points"):
        assert f'<svg class="{kind}">' in html, kind
    assert "Hours above or below what we expect, by the end of each milestone." in markdown and "by the end of each milestone" in xml
    assert "Chance of finishing" not in markdown + html and "Week 7 (estimated)" in markdown
    assert not re.search(r"(January|February) \d+, 2027", markdown.split("### Schedule and key dates")[1].split("\n## ")[0])

    show(session, proposal, ["points"], notes=[])
    markdown, _, html = printed(session, proposal, tmp_path)
    assert '<svg class="story_points">' in html
    assert not any(f'<svg class="{kind}">' in html for kind in ("uncertainty_cone", "phases", "timeline", "team_options"))
    assert "Other team sizes" not in markdown and "The price covers" not in markdown


def test_the_published_range_never_comes_by_itself(offered) -> None:
    session, proposal, *_ = offered
    adopt_story_run(session, proposal)
    show(session, proposal, ["cone", "timeline", "payments"])
    row = next(g for g in shows.read(session, proposal).graphs if g.name == "cone")
    assert (row.state, row.reason, row.add_as) == ("add_first", ranges.ASK_PUBLISHED, "cone_published")


def test_a_word_file_carries_no_note_about_a_graph_that_the_card_explains(offered, fake_render, tmp_path, monkeypatch) -> None:
    session, proposal, *_ = offered
    adopt_story_run(session, proposal)
    show(session, proposal, ["cone", "timeline", "payments"])
    seen, real = [], docs.standard_facts
    monkeypatch.setattr(docs, "standard_facts", lambda *a, **k: seen.append(list(k["chart_omissions"])) or real(*a, **k))
    printed(session, proposal, tmp_path)
    assert seen and not any(seen)


def test_own_figures_stand_alone_only_where_the_price_answers_who_pays(offered, monkeypatch) -> None:
    session, proposal, *_ = offered
    adopt_story_run(session, proposal)
    monkeypatch.setattr(ranges, "OWN", [lambda session, proposal: typed()])
    show(session, proposal, ["cone"])
    view = engine_offer_view(session, proposal)
    proposal.pricing_method = "auto"
    with pytest.raises(data.ChartOmitted, match="who pays"):
        ranges.for_proposal(session, proposal, view)
    assert ranges.for_proposal(session, proposal, view, prices_hidden=True)["priced"] is False
    proposal.pricing_method = "fixed_price"
    assert ranges.for_proposal(session, proposal, view)["priced"] is True
    proposal.pricing_method = "auto"
    show(session, proposal, ["cone_added"])
    assert ranges.for_proposal(session, proposal, view)["basis"] == "each"


def test_the_card_saves_a_choice_and_a_sent_proposal_refuses_it(offered) -> None:
    session, proposal, *_ = offered
    adopt_story_run(session, proposal)
    show(session, proposal, ["timeline"])
    shows.save(session, proposal.id, shows.ShowsUpdate(graphs=["timeline", "points"], notes=["hours"], include_glance=False))
    session.refresh(proposal)
    stored = proposal.defaults_snapshot["shows"]
    assert stored["graphs"] == ["timeline", "points"] and stored["notes"] == ["hours"] and proposal.include_glance is False
    read = shows.read(session, proposal)
    assert [g.name for g in read.graphs if g.on] == ["timeline", "points"] and [n.name for n in read.notes if n.on] == ["hours"]
    shows.save(session, proposal.id, shows.ShowsUpdate(graphs=[]))
    session.refresh(proposal)
    assert proposal.include_charts is False
    proposal.status = "sent"; session.add(proposal); session.commit()
    with pytest.raises(ValueError, match="was sent"):
        shows.save(session, proposal.id, shows.ShowsUpdate(graphs=["timeline"]))


def test_a_note_alone_does_not_turn_the_graphs_back_on(offered) -> None:
    session, proposal, *_ = offered
    adopt_story_run(session, proposal)
    show(session, proposal, ["timeline", "team_sizes"])
    proposal.include_charts = False
    session.add(proposal); session.commit()
    saved = shows.save(session, proposal.id, shows.ShowsUpdate(notes=["hours"]))
    assert saved.include_charts is False and saved.defaults_snapshot["shows"]["notes"] == ["hours"]
    assert shows.read(session, saved).chosen == []
    assert shows.save(session, proposal.id, shows.ShowsUpdate(graphs=["timeline"])).include_charts is True


def test_an_automatic_price_without_a_start_date_prints_the_payments_graph(offered, fake_render) -> None:
    session, proposal, *_ = offered
    adopt_story_run(session, proposal)
    proposal.include_glance = True
    show(session, proposal, ["payments"])
    row = next(g for g in shows.read(session, proposal).graphs if g.name == "payments")
    assert (row.on, row.state, row.reason) == (True, "ready", None)
    assert '<svg class="investment">' in docs.render_preview_html(session, proposal.id)


def test_an_older_proposal_loses_only_what_is_removed_until_the_new_graphs_are_asked_for(offered) -> None:
    session, proposal, *_ = offered
    proposal.defaults_snapshot = {k: v for k, v in (proposal.defaults_snapshot or {}).items() if k != "shows"} or None
    session.add(proposal); session.commit()
    assert shows.read(session, proposal).older
    keep = [name for name in choices.PRINTS if name != "team_sizes"]
    saved = shows.save(session, proposal.id, shows.ShowsUpdate(graphs=keep))
    assert choices.engine_kinds(saved, data.ENGINE_KINDS) == ("timeline", "cone")
    saved = shows.save(session, proposal.id, shows.ShowsUpdate(use_new_graphs=True))
    assert choices.new_drawings(saved) and "uncertainty_cone" in choices.engine_kinds(saved, data.ENGINE_KINDS)


def test_a_new_proposal_starts_with_the_workspaces_list(offered) -> None:
    session, proposal, *_ = offered
    new = Proposal(client_id=proposal.client_id, title="Example", organization_id=proposal.organization_id)
    defaults_snapshot.stamp_new_proposal(session, new)
    assert new.defaults_snapshot["shows"]["graphs"] == choices.starting(new.organization_id)
    assert DefaultsSnapshot.model_validate(new.defaults_snapshot).shows.drawings == "new"


@needs_chromium
def test_the_pictures(offered) -> None:
    """Every new drawing in a real PDF and Word file."""
    session, proposal, *_ = offered
    adopt_story_run(session, proposal)
    show(session, proposal, ["cone_published", "timeline", "payments", "team_sizes", "points"])
    output = Path.home() / ".cache" / "proposer-chart-tests" / "shows"
    prints = []
    pdf = docs.generate_pdf(session, proposal.id, force=True, output_dir=output, capture_print=prints.append)
    word = docs.generate_docx(session, proposal.id, force=True, output_dir=output)
    assert "The further ahead we look" in prints[0] and "How big each block" not in prints[0].split("<style")[0]
    assert len([n for n in zipfile.ZipFile(output / word.storage_key).namelist() if n.startswith("word/media/")]) >= 4
    print("FILES", output / pdf.storage_key, output / word.storage_key)


def test_the_routes(api, bound) -> None:  # noqa: F811
    http, _, proposal, _, _ = bound
    start = http.get("/api/v1/settings/proposal-graphs").json()["graphs"]
    assert {"cone", "timeline", "payments"} <= set(start) and "cone_published" not in start
    url = f"/api/v1/proposals/{proposal.id}/shows"
    assert http.get(url).status_code == 200
    changed = http.patch(url, json={"graphs": ["timeline"]})
    assert changed.status_code == 200 and [g["name"] for g in changed.json()["graphs"] if g["on"]] == ["timeline"]
    assert http.patch(url, json={"graphs": ["pie"]}).status_code == 422
