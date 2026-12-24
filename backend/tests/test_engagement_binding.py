"""WS12 Task 4: render-time binding of the engagement schedule and its charts on both pricing paths."""

import json

import pytest

import app.services.document_service as docs
from app.models import AgentRun, Campaign
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft
from app.services import charts, engagement_binding
from app.services.engagement_binding import bind, insert_markers
from app.services.engine_pricing import bind_gov, bind_standard
from app.services.proposal_writer_service import _render_pricing_model_markdown, _structured_payment_terms
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engine_pricing_gov import generate, offer, seed, session  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401
from tests.visual_fixtures import seed_standard, visual_db  # noqa: F401

TERMS = PaymentTerms(type="deposit_monthly", advance_percent=25, net_days=15)
MODEL = PricingCostModel(
    billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=12, total_hours=240, total_budget=36000,
    milestones=[dict(milestone="M1 Discovery", scope="Map", hours=40, estimate=6000),
                dict(milestone="M2 Build", scope="Build", hours=140, estimate=21000),
                dict(milestone="M3 Launch", scope="Launch", hours=60, estimate=9000)],
)
PRICING_WITH_TABLES = _render_pricing_model_markdown(MODEL, _structured_payment_terms(TERMS))
STANDARD = ProposalDraft(
    overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=["Hosting is excluded."],
    pricing=PRICING_WITH_TABLES, executive_summary="e", adversarial_estimate_notes=[], pricing_model=MODEL,
)


@pytest.fixture
def standard_bound(visual_db, monkeypatch):
    """A standard proposal with a stored three-milestone draft priced by the writer's model, deposit_monthly terms and
    the MSA-2026 contract with its Statement of Work (the WS10 pipeline's template)."""
    import app.services.msa_template_service as msa_service

    monkeypatch.setattr(msa_service, "DOCS_DIR", visual_db.tmp_path)
    (visual_db.tmp_path / "MSA-2026.md").write_text(TEMPLATE, encoding="utf-8")
    s = visual_db.session
    proposal = seed_standard(s, draft=STANDARD)
    proposal.payment_terms_json = TERMS.model_dump_json()
    s.add(proposal); s.commit(); s.refresh(proposal)
    return s, proposal, visual_db.tmp_path


def _latest(s, proposal):
    return docs.latest_proposal_draft(s, proposal.id)


def test_model_path_markers_after_first_table() -> None:
    out = insert_markers(PRICING_WITH_TABLES, ("phases", "hours"))
    assert out.index("<!-- chart:phases -->") > out.index("| Milestone |")
    assert out.index("<!-- chart:hours -->") < out.index("| Pricing Summary |")
    assert out.index("<!-- chart:phases -->") < out.index("<!-- chart:hours -->")
    assert "\n\n<!-- chart:phases -->\n\n<!-- chart:hours -->\n\n| Pricing Summary |" in out
    assert out.replace("<!-- chart:phases -->\n\n<!-- chart:hours -->\n\n", "") == PRICING_WITH_TABLES


def test_markers_appended_when_no_table() -> None:
    text = "Prose only.\n\n- a list item"
    out = insert_markers(text, ("phases",))
    assert out.endswith("<!-- chart:phases -->")
    assert "\n- a list item\n" in out and out.startswith(text)


def test_markers_after_a_table_that_ends_the_text() -> None:
    text = "Intro.\n\n| A | B |\n| --- | --- |\n| 1 | 2 |"
    out = insert_markers(text, ("phases",))
    assert out == text + "\n\n<!-- chart:phases -->"
    assert insert_markers(text, ()) == text


def test_bind_model_path_renders_two(fake_render, standard_bound) -> None:
    s, proposal, _ = standard_bound
    d = bind(s, proposal, bind_standard(s, proposal, _latest(s, proposal), charts=True), charts=True)
    assert set(d.engine_charts["images"]) == {"phases", "investment"}
    assert d.engagement["schedule"].basis == "model"
    assert "<!-- chart:phases -->" in d.pricing and "<!-- chart:hours -->" not in d.pricing
    assert "<!-- chart:investment -->" not in d.pricing  # the glance page carries it (Task 6)
    assert len(d.engine_charts["images"]) <= charts.MAX_CHARTS
    assert "engagement" not in d.model_dump() and "engine_charts" not in d.model_dump()


def test_bind_model_path_trivial_schedule_draws_no_phase_charts(fake_render, standard_bound) -> None:
    s, proposal, _ = standard_bound
    one = MODEL.model_copy(update={"milestones": MODEL.milestones[:1], "timeline_weeks": 12})
    d = bind(s, proposal, STANDARD.model_copy(update={"pricing_model": one}), charts=True)
    assert set(d.engine_charts["images"]) == {"investment"} and d.engine_charts["omitted"] == []
    assert "<!-- chart:" not in d.pricing and d.engagement is not None


def test_bind_engine_path_renders_four(fake_render, offered) -> None:
    s, proposal, run, tmp_path = offered
    d = bind(s, proposal, bind_standard(s, proposal, _latest(s, proposal), charts=True), charts=True)
    assert set(d.engine_charts["images"]) == {"heatmap", "timeline", "cone", "investment"}
    assert len(d.engine_charts["images"]) <= charts.MAX_CHARTS
    assert d.engagement["schedule"].basis == "engine"
    assert "<!-- chart:investment -->" not in d.pricing and "<!-- chart:phases -->" not in d.pricing


def test_include_charts_false_keeps_schedule(fake_render, standard_bound, monkeypatch) -> None:
    s, proposal, _ = standard_bound
    proposal.include_charts = False
    s.add(proposal); s.commit()
    monkeypatch.setattr(charts.render, "render_chart", lambda *a, **k: (_ for _ in ()).throw(AssertionError("rendered")))
    d = bind(s, proposal, bind_standard(s, proposal, _latest(s, proposal), charts=True), charts=True)
    assert d.engine_charts is None and d.engagement is not None and "<!-- chart:" not in d.pricing


def test_charts_false_sets_schedule_without_rendering(standard_bound, monkeypatch) -> None:
    s, proposal, _ = standard_bound
    monkeypatch.setattr(charts.render, "render_chart", lambda *a, **k: (_ for _ in ()).throw(AssertionError("rendered")))
    d = bind(s, proposal, _latest(s, proposal), charts=False)
    assert d.engine_charts is None and d.engagement["schedule"].total_price == 36000 and "<!-- chart:" not in d.pricing


@pytest.mark.parametrize("basis", ["model", "engine"])
def test_exact_scope_payment_duplicate_is_removed_only_from_render_copy(basis, request):
    from app.services.engine_pricing import payment_terms_text

    s, proposal = request.getfixturevalue("standard_bound" if basis == "model" else "offered")[:2]
    draft = bind_standard(s, proposal, _latest(s, proposal))
    terms = payment_terms_text(s, proposal) if basis == "engine" else _structured_payment_terms(TERMS)
    distinct = terms + " Hardware is purchased directly by the client."
    draft = draft.model_copy(update={"scope_limitations": ["Hosting is excluded.", terms.replace(" ", "\n"), distinct]})
    before = draft.model_dump_json()
    rendered = bind(s, proposal, draft, charts=False)
    assert rendered.scope_limitations == ["Hosting is excluded.", distinct]
    assert terms in rendered.pricing
    assert draft.model_dump_json() == before


def test_scope_terms_are_preserved_if_pricing_does_not_repeat_them(standard_bound):
    s, proposal, _ = standard_bound
    terms = _structured_payment_terms(TERMS)
    draft = _latest(s, proposal).model_copy(update={"scope_limitations": [terms],
                                                  "pricing": "Payment terms: Payment timing needs review."})
    assert bind(s, proposal, draft, charts=False).scope_limitations == [terms]


def test_degenerate_schedule_leaves_the_draft(fake_render, standard_bound) -> None:
    s, proposal, _ = standard_bound
    draft = STANDARD.model_copy(update={"pricing_model": None})
    assert bind(s, proposal, draft, charts=True) is draft
    empty = STANDARD.model_copy(update={"pricing_model": PricingCostModel()})
    assert bind(s, proposal, empty, charts=True) is empty


def test_stored_draft_unchanged(fake_render, standard_bound) -> None:
    from sqlmodel import select
    s, proposal, tmp_path = standard_bound

    def stored():
        return [r.output_json for r in s.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).all()]

    before = stored()
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "md")
    docs.render_preview_html(s, proposal.id)
    assert stored() == before and "chart:" not in json.dumps(before)
    text = open(tmp_path / "md" / record.storage_key, encoding="utf-8").read()
    assert "chart:" not in text
    assert "# **Master Services Agreement**" in text and "# **Exhibit A Statement of Work**" in text
    contract = text.split("# **Master Services Agreement**", 1)[1]
    assert "Figure:" not in contract and "chart:" not in contract
    assert docs.GLANCE_HEADING not in contract and "Cumulative" not in contract and "| When |" not in contract
    assert "milestones, about" not in contract  # the glance summary sentence


def test_exports_bind_the_schedule_charts(fake_render, standard_bound) -> None:
    import re
    s, proposal, tmp_path = standard_bound
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "md")
    text = open(tmp_path / "md" / record.storage_key, encoding="utf-8").read()
    figures = re.findall(r"^\*Figure: (.+)\*$", text, re.M)
    assert len(figures) == 2 and re.match(r"\d+% of the fee is invoiced at |\d+ payments; the largest, ", figures[0])  # the glance page comes first
    assert figures[1].startswith("Milestones over time") and "Estimated hours" not in text
    html = docs.render_preview_html(s, proposal.id)
    assert html.count('<figure class="chart">') == 2  # investment on the glance page; phases in Pricing


def test_msa_fees_never_carry_chart_markers(fake_render, bound) -> None:
    from app.models import Client
    from app.services.msa_fields import msa_field_values

    http, s, proposal, draft, tmp_path = bound
    marked = draft.model_copy(update={"pricing": insert_markers(draft.pricing, ("phases", "hours"))})
    values = msa_field_values(proposal, s.get(Client, proposal.client_id), marked)
    assert "chart:" not in json.dumps(values)


def test_gov_planning_thunderstaff_untouched(fake_render, session, offered, monkeypatch) -> None:  # noqa: F811
    import app.services.proposal_writer_service as writer

    gov_proposal = seed(session, context=False)
    _, gov_draft = generate(session, gov_proposal)
    offer(session, gov_proposal)
    gov_bound = bind_gov(session, gov_proposal, gov_draft, charts=True)
    assert bind(session, gov_proposal, gov_bound, charts=True) is gov_bound

    s, proposal, run, tmp_path = offered
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"engagement_kind": "greenfield"}),
                   output_json=STANDARD.model_dump_json()))
    s.commit()
    planning = _latest(s, proposal)
    assert bind(s, proposal, planning, charts=True) is planning

    monkeypatch.setattr(writer, "_proposal_campaigns", lambda p: [Campaign(name="T", variant="thunderstaff_subscription")])
    thunder = STANDARD.model_copy()
    assert bind(s, proposal, thunder, charts=True) is thunder


def test_review_packet_has_no_markers(standard_bound, monkeypatch) -> None:
    from app.services.adversarial.packet import build_packet

    s, proposal, _ = standard_bound
    monkeypatch.setattr(charts.render, "render_chart", lambda *a, **k: (_ for _ in ()).throw(AssertionError("rendered")))
    calls = []
    real = engagement_binding.bind
    monkeypatch.setattr(engagement_binding, "bind", lambda *a, **k: calls.append(k) or real(*a, **k))
    packet = build_packet(s, proposal, STANDARD.model_dump(), "rev")
    assert calls == [{"charts": False}]
    assert "<!-- chart:" not in str(packet) and "<svg" not in str(packet)


def test_wanted_standard_no_longer_needs_an_offer(standard_bound) -> None:
    s, proposal, _ = standard_bound
    assert charts.wanted(s, proposal, _latest(s, proposal)) is True
    proposal.include_charts = False
    assert charts.wanted(s, proposal, _latest(s, proposal)) is False


def test_wanted_gov_keeps_the_engine_rule(session) -> None:  # noqa: F811
    proposal = seed(session, context=False)
    _, draft = generate(session, proposal)
    assert charts.wanted(session, proposal, draft) is False
    offer(session, proposal)
    assert charts.wanted(session, proposal, draft) is True


# WS12 final fix 2: on the model basis with no stored or default terms, the glance caption is Pricing's own
# "Payment terms: ..." paragraph, verbatim, for every template the writer can print (structured and free text).
FREE_TEXT_CONSTRAINTS = (
    "Payments go through Upwork escrow with a 20% advance; 5 business days to review each delivery.",
    "Funds are held in escrow, 30% upfront.",
    "All milestones funded in escrow, no deposit.",
    "Upwork escrow only.",
    "No deposit; invoice at substantial completion, net 45.",
    "Invoice at substantial completion, net 30.",
)


def _pricing_terms_text(constraints: str) -> str:
    from app.schemas.proposal_writer import ProposalWriterRequest
    from app.services.proposal_writer_service import _payment_terms_for_request
    from tests.settings_fixtures import HOYACK_SETTINGS

    return _payment_terms_for_request(ProposalWriterRequest(adversarial_constraints=constraints), HOYACK_SETTINGS.commercial)


@pytest.mark.parametrize("constraints", FREE_TEXT_CONSTRAINTS)
def test_model_caption_is_pricing_paragraph_for_free_text_terms(standard_bound, constraints) -> None:
    from app.services.engagement import terms_from_pricing_text

    s, proposal, _ = standard_bound
    proposal.payment_terms_json = None
    s.add(proposal); s.commit(); s.refresh(proposal)
    paragraph = _pricing_terms_text(constraints)
    assert terms_from_pricing_text(paragraph) is not None  # every template here is one the parser reads back
    draft = STANDARD.model_copy(update={"pricing": _render_pricing_model_markdown(MODEL, paragraph)})
    d = bind(s, proposal, draft, charts=False)
    assert d.engagement["terms_text"] == paragraph and d.engagement["schedule"].invoices


def test_escrow_caption_keeps_pricing_words(standard_bound) -> None:
    s, proposal, _ = standard_bound
    proposal.payment_terms_json = None
    s.add(proposal); s.commit(); s.refresh(proposal)
    paragraph = _pricing_terms_text("Funds are held in escrow, 30% upfront.")
    d = bind(s, proposal, STANDARD.model_copy(update={"pricing": _render_pricing_model_markdown(MODEL, paragraph)}), charts=False)
    assert "funded in escrow" in d.engagement["terms_text"] and "Upwork" not in d.engagement["terms_text"]


def test_model_caption_from_stored_terms_is_rendered(standard_bound) -> None:
    s, proposal, _ = standard_bound
    d = bind(s, proposal, _latest(s, proposal), charts=False)
    assert d.engagement["terms_text"] == _structured_payment_terms(TERMS)


@pytest.mark.parametrize("rewritten", [True, False])
def test_the_glance_of_a_short_plan_says_what_its_pricing_says(standard_bound, rewritten) -> None:
    """Three weeks: a deposit and one final invoice. A draft written before the short wording keeps its own words."""
    s, proposal, _ = standard_bound
    short = MODEL.model_copy(update={"timeline_weeks": 3})
    words = _structured_payment_terms(TERMS)
    pricing = _render_pricing_model_markdown(short if rewritten else MODEL, words)
    draft = STANDARD.model_copy(update={"pricing": pricing, "pricing_model": short})
    d = bind(s, proposal, draft, charts=False)
    assert [i.label for i in d.engagement["schedule"].invoices] == ["Deposit", "Final"]
    assert d.engagement["terms_text"] in pricing
    assert ("invoice monthly" in d.engagement["terms_text"]) is not rewritten
    # The writer was given the monthly sentence, so a scope bullet may repeat it: it goes in both cases.
    repeated = draft.model_copy(update={"scope_limitations": ["Hosting is excluded.", words]})
    assert bind(s, proposal, repeated, charts=False).scope_limitations == ["Hosting is excluded."]


def test_unparsed_pricing_terms_give_no_caption(standard_bound) -> None:
    s, proposal, _ = standard_bound
    proposal.payment_terms_json = None
    s.add(proposal); s.commit(); s.refresh(proposal)
    paragraph = _pricing_terms_text("No deposit for this one.")
    d = bind(s, proposal, STANDARD.model_copy(update={"pricing": _render_pricing_model_markdown(MODEL, paragraph)}), charts=False)
    assert d.engagement["terms_text"] is None and d.engagement["schedule"].invoices == []
