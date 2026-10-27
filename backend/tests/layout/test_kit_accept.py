"""Task 8: the layout kit models and deterministic acceptance (spec §5.5)."""

import pytest
from pydantic import BaseModel

import app.services.layout.registry as registry_module
from app.services.layout.kit import (ChartCandidate, Declined, FillerSection, KitRejected, LayoutKit, PullLine,
                                     RiskRow, TightenedSection, accept_kit, draft_hash)
from app.services.layout.overrides import split_prose_template
from app.services.layout.registry import ChartKind, RowsData

REAL_REGISTRY = registry_module.REGISTRY   # captured at import, before the autouse fixture swaps it

OV, ISS, SOL, PRICING, EXEC = ("Overview & Objectives", "Issues You Face", "Solutions That Define Success", "Pricing",
                               "Executive Summary")
DRAFT_RAW = {
    "overview_objectives": ("Acme runs purchase-order intake by hand. Two coordinators retype supplier PDFs into the ERP and "
                            "spend 40 hours a week on it. The pilot gives Acme a reviewed intake queue in eight weeks."),
    "issues_you_face": ("Manual entry delays purchasing. About 40 percent of orders arrive as PDF attachments, and approvals "
                        "wait in personal inboxes."),
    "solutions_that_define_success": ("Human approval precedes every ERP posting. The queue shows the source page beside each "
                                      "value and posts only after a coordinator approves."),
    "scope_limitations": ["Production ERP posting is excluded from the pilot."],
    "pricing": ("| Milestone | Hours | Estimate |\n| --- | ---: | ---: |\n| M1 Discovery | 30 | $11,550 |\n"
                "| M2 Pilot | 70 | $26,950 |\n\nTotal $38,500."),
    "executive_summary": "The pilot gives Acme a reviewed intake queue in eight weeks, with every approval kept with a person.",
    "adversarial_estimate_notes": [],
}
# The provenance corpus is the bound Markdown at export; here the draft's own texts stand in for it.
CORPUS = "\n\n".join(value if isinstance(value, str) else "\n".join(f"- {item}" for item in value)
                     for key, value in DRAFT_RAW.items() if key != "adversarial_estimate_notes")


class Pair(BaseModel):
    metric: str
    before: str
    after: str


class Row(BaseModel):
    what: str
    when: str


class PairRows(BaseModel):   # the real schemas are whole-data models (ruling P29): {"rows": [...]}
    rows: list[Pair]


class RowRows(BaseModel):
    rows: list[Row]


def kind(key, sections, footprint, *, renderer="d3", data_schema=None, numeric=False):
    return ChartKind(key=key, label=key, tier=1, data_source="proposal_content", fits_sections=sections, renderer=renderer,
                     data_schema=data_schema, min_density=None, footprint=footprint, action_title_template="{title}",
                     claim="test", priority=1, numeric=numeric)


REG = {"kpi_before_after": kind("kpi_before_after", (ISS, SOL), "quarter", data_schema=PairRows),
       "pricing_bar": kind("pricing_bar", (PRICING,), "quarter", data_schema=RowsData, numeric=True),   # numeric (registry.computes_own_data): registry code computes its data
       "commitments": kind("commitments", (EXEC,), "quarter", renderer="table", data_schema=RowRows),
       "timeline": kind("timeline", (ISS, SOL), "quarter", data_schema=RowsData),                      # accepts any cell: the provenance walker's cases (P30)
       "swimlane": kind("swimlane", (OV,), "half", renderer=None)}                          # catalog-only this round


@pytest.fixture(autouse=True)
def small_registry(monkeypatch):
    monkeypatch.setattr(registry_module, "REGISTRY", REG)   # accept_kit reads registry.REGISTRY at call time (a module-level import would be a cycle)


def kit(**parts) -> LayoutKit:
    return LayoutKit(draft_hash=draft_hash(DRAFT_RAW), **parts)


def accept(k: LayoutKit, *, upwork_safe: bool = False):
    return accept_kit(k, DRAFT_RAW, CORPUS, upwork_safe=upwork_safe)


KEEP_ALIVE = PullLine(section=SOL, text="Measure twice, cut once.")   # a kit with nothing left raises KitRejected (P28)


def test_draft_hash_stable_under_key_order() -> None:
    a = draft_hash({"overview_objectives": "o", "pricing_model": {"total_budget": 15000, "milestones": [{"hours": 30}]}})
    b = draft_hash({"pricing_model": {"milestones": [{"hours": 30}], "total_budget": 15000}, "overview_objectives": "o"})
    assert a == b and len(a) == 64 and a != draft_hash({"overview_objectives": "o", "pricing_model": {"total_budget": 15001}})


def test_layout_kit_images_is_render_time_only() -> None:
    k = kit(pull_lines=[KEEP_ALIVE]).model_copy(update={"images": {"kpi_before_after": "image"}})
    assert "images" not in LayoutKit.model_json_schema()["properties"]
    assert "images" not in k.model_dump() and "images" not in k.model_dump_json()
    accepted, _ = accept(k)
    assert accepted.images == {"kpi_before_after": "image"}   # accept_kit never reads it, and carries it through


def test_accept_kit_drops_unprovenanced_number() -> None:
    quote = "Two coordinators retype supplier PDFs into the ERP and spend 40 hours a week on it."
    bad = ChartCandidate(section=ISS, kind="kpi_before_after", rows=[{"metric": "Cycle time", "before": "63%", "after": "40%"}],
                         source_quotes=[quote], title="Cycle time falls 63%")
    number_cell = ChartCandidate(section=ISS, kind="timeline", rows=[{"phase": "Pilot", "weeks": 9}])          # a number cell goes through str (P30)
    list_cell = ChartCandidate(section=SOL, kind="timeline", rows=[{"phase": "Pilot", "steps": ["Kickoff", {"note": "Live in 17 days"}]}])
    accepted, declined = accept(kit(candidates=[bad, number_cell, list_cell], pull_lines=[PullLine(section=OV, text="Measure twice, cut once.")]))
    assert accepted.candidates == [] and len(accepted.pull_lines) == 1
    assert declined[0].item == f"candidate kpi_before_after ({ISS})" and "63%" in declined[0].reason
    assert declined[1] == Declined(item=f"candidate timeline ({ISS})", reason="number 9 is not in the draft")
    assert declined[2] == Declined(item=f"candidate timeline ({SOL})", reason="number 17 is not in the draft")


def test_accept_kit_keeps_normalised_money_match() -> None:
    quote = "About 40 percent of orders arrive as PDF attachments, and approvals wait in personal inboxes."
    # F1: an authored table restates its quotes (here the Pricing rows), so the rows carry their quote
    money = ChartCandidate(section=EXEC, kind="commitments", title="Two milestones deliver the 38.5k pilot",
                           source_quotes=[DRAFT_RAW["pricing"]],
                           rows=[{"what": "Discovery (30 hours)", "when": "M1"}, {"what": "Pilot (70 hours), total 38500", "when": "M2"}])
    percent = ChartCandidate(section=ISS, kind="kpi_before_after", rows=[{"metric": "PDF orders", "before": "40%", "after": "40 percent"}],
                             source_quotes=[quote])
    computed = ChartCandidate(section=PRICING, kind="pricing_bar", rows=[{"phase": "M1", "share": "99%"}], title="M1 is 99%")
    accepted, declined = accept(kit(candidates=[money, percent, computed]))
    assert declined == []
    assert [c.kind for c in accepted.candidates] == ["commitments", "kpi_before_after", "pricing_bar"]
    assert accepted.candidates[2].rows is None and accepted.candidates[2].title is None   # the kit never carries numbers for numeric kinds


def test_accept_kit_kpi_pair_needs_one_quoted_sentence() -> None:
    """Spec §5.8 item 2: a KPI pair stands only when one quoted draft sentence states both its figures. Each figure below is in the
    draft and every quote is verbatim, but no single sentence holds both, so the pairs are declined (the joined quotes would have
    held both); once one sentence states both, the same pair is kept."""
    hours = "Two coordinators retype supplier PDFs into the ERP and spend 40 hours a week on it."   # figures(): 40
    m1_row = "| M1 Discovery | 30 | $11,550 |"                                                     # figures(): M1, 30, $11,550
    rows = [{"metric": "Retyping hours a week", "before": "40", "after": "30"}]                    # the pair's figures: 40 and 30
    two_quotes = ChartCandidate(section=ISS, kind="kpi_before_after", rows=rows, source_quotes=[hours, m1_row])
    # one verbatim quote of two Pricing lines, which sentences() splits: {M1, 30, $11,550} and {M2, 70, $26,950}
    one_quote = ChartCandidate(section=SOL, kind="kpi_before_after", rows=[{"metric": "Hours per milestone", "before": "30", "after": "70"}],
                               source_quotes=["| M1 Discovery | 30 | $11,550 |\n| M2 Pilot | 70 | $26,950 |"])
    accepted, declined = accept(kit(candidates=[two_quotes, one_quote], pull_lines=[PullLine(section=OV, text="Measure twice, cut once.")]))
    assert accepted.candidates == [] and declined == [Declined(item=f"candidate kpi_before_after ({s})", reason="KPI pair is not stated by the quoted sentence")
                                                      for s in (ISS, SOL)]
    stated = "Retyping takes 40 hours a week today; the pilot brings it to 30."                   # figures(): 40 and 30, one sentence
    draft = {**DRAFT_RAW, "issues_you_face": f"{DRAFT_RAW['issues_you_face']} {stated}"}
    kept, declined = accept_kit(kit(candidates=[two_quotes.model_copy(update={"source_quotes": [stated]})]), draft, f"{CORPUS}\n\n{stated}",
                                upwork_safe=False)
    assert declined == [] and [c.source_quotes for c in kept.candidates] == [[stated]]


def test_accept_kit_validates_a_candidate_as_choose_does(monkeypatch) -> None:
    """Ruling P29: the real schemas are whole-data models, so acceptance validates {"rows": ..., "assumption": ...} as registry.choose does."""
    monkeypatch.setattr(registry_module, "REGISTRY", REAL_REGISTRY)
    stated = "Retyping takes 40 hours a week today; the pilot brings it to 30."
    draft = {**DRAFT_RAW, "issues_you_face": f"{DRAFT_RAW['issues_you_face']} {stated}"}
    corpus = f"{CORPUS}\n\n{stated}"
    pair = [{"metric": "Retyping hours a week", "current": 40, "target": 30, "unit": "hours/week"},
            {"metric": "Weekly retyping effort", "current": 40, "target": 30, "unit": "hours"}]
    good = ChartCandidate(section=ISS, kind="kpi_before_after", rows=pair, source_quotes=[stated], assumption="Figures from the discovery notes")
    one_row = good.model_copy(update={"section": SOL, "rows": pair[:1]})                          # KpiData needs at least two pairs
    no_assumption = good.model_copy(update={"section": EXEC, "assumption": None})                 # and an assumption
    accepted, declined = accept_kit(kit(candidates=[good, one_row, no_assumption]), draft, corpus, upwork_safe=False)
    assert [(c.section, c.kind) for c in accepted.candidates] == [(ISS, "kpi_before_after")]
    assert declined == [Declined(item=f"candidate kpi_before_after ({s})", reason="rows do not match the kind's schema") for s in (SOL, EXEC)]
    assert accepted.candidates[0].rows == pair                                                    # the kit's rows are carried as written


TIGHT_OK = ("Acme runs purchase-order intake by hand: two coordinators retype supplier PDFs into the ERP, 40 hours a week. "
            "The pilot gives Acme a reviewed intake queue in eight weeks.")
KEEP = "The pilot gives Acme a reviewed intake queue in eight weeks."


def test_accept_kit_drops_tightened_that_loses_a_figure() -> None:
    lost = ("Acme runs purchase-order intake by hand. Two coordinators retype supplier PDFs into the ERP. "
            "The pilot gives Acme a reviewed intake queue in eight weeks.")             # the 40 hours are gone
    accepted, declined = accept(kit(tightened=[TightenedSection(section=OV, text=lost, must_keep=[KEEP])], pull_lines=[KEEP_ALIVE]))
    assert accepted.tightened == [] and declined[0].item == f"tightened {OV}" and "40" in declined[0].reason


def test_accept_kit_drops_tightened_that_loses_a_name() -> None:
    lost = "Two coordinators retype supplier PDFs, 40 hours a week. The pilot gives Acme a reviewed intake queue in eight weeks."   # ERP is gone
    accepted, declined = accept(kit(tightened=[TightenedSection(section=OV, text=lost, must_keep=[KEEP])], pull_lines=[KEEP_ALIVE]))
    assert accepted.tightened == [] and declined[0] == Declined(item=f"tightened {OV}", reason="drops a figure or name: ERP")


def test_accept_kit_tightened_names_ignore_sentence_final_punctuation() -> None:
    """Ruling P31: a name moved into (or out of) sentence-final position is the same name."""
    original = ("Acme runs purchase-order intake by hand. Two coordinators retype supplier PDFs into the ERP and spend 40 hours a week "
                "on it. The pilot gives Acme a reviewed intake queue in eight weeks. Every value stays traceable to its source page.")
    # "ERP" and "Acme" now close their sentences, and "Acme" opens one: the same names, punctuation aside
    moved = "Two coordinators retype supplier PDFs into the ERP. 40 hours a week go on it. The pilot gives a reviewed intake queue to Acme."
    draft = {**DRAFT_RAW, "overview_objectives": original}
    accepted, declined = accept_kit(kit(tightened=[TightenedSection(section=OV, text=moved, must_keep=[])], pull_lines=[KEEP_ALIVE]),
                                    draft, CORPUS, upwork_safe=False)
    assert declined == [] and accepted.tightened[0].text == moved


def test_accept_kit_drops_tightened_that_is_not_shorter() -> None:
    longer = DRAFT_RAW["overview_objectives"] + " Every value stays traceable to its source page."
    accepted, declined = accept(kit(tightened=[TightenedSection(section=OV, text=longer, must_keep=[])], pull_lines=[KEEP_ALIVE]))
    assert accepted.tightened == [] and declined[0].reason == "not shorter than the section"


def test_accept_kit_keeps_tightened_with_must_keep_verbatim() -> None:
    accepted, declined = accept(kit(tightened=[TightenedSection(section=OV, text=TIGHT_OK, must_keep=[KEEP])]))
    assert declined == [] and accepted.tightened[0].text == TIGHT_OK
    paraphrased = TightenedSection(section=OV, text=TIGHT_OK, must_keep=["The pilot gives Acme a reviewed queue in eight weeks."])
    accepted, declined = accept(kit(tightened=[paraphrased], pull_lines=[KEEP_ALIVE]))
    assert accepted.tightened == [] and declined[0].reason.startswith("must-keep sentence missing")


def test_accept_kit_tightened_is_prose_only_and_declines_the_template_block() -> None:
    """Ruling P72: the signature block is template, not section prose. Preservation compares prose only, and a tightened text that
    repeats the template (it would print twice after the replacement) is declined."""
    signature = "-Brandon Cross\nCEO, Hoyack LLC\nbrandon@hoyack.com\n\nSchedule a meeting:\nhttps://calendly.com/hoyack"
    draft = {**DRAFT_RAW, "executive_summary": f"{DRAFT_RAW['executive_summary']}\n\n{signature}"}
    short = "The pilot gives Acme a reviewed intake queue in eight weeks."
    accepted, declined = accept_kit(kit(tightened=[TightenedSection(section=EXEC, text=short, must_keep=[short])], pull_lines=[KEEP_ALIVE]),
                                    draft, CORPUS, upwork_safe=False)
    assert declined == [] and accepted.tightened[0].text == short                  # no Brandon Cross / email / link forced into the text
    for repeated in (f"{short}\n\n{signature}", f"{short}\n\nCEO, Hoyack LLC"):
        accepted, declined = accept_kit(kit(tightened=[TightenedSection(section=EXEC, text=repeated, must_keep=[])], pull_lines=[KEEP_ALIVE]),
                                        draft, CORPUS, upwork_safe=False)
        assert accepted.tightened == [] and declined == [Declined(item=f"tightened {EXEC}", reason="tightened text repeats the section's template block")]


def test_split_prose_template_follows_the_parsers_split() -> None:
    text = ("Opening paragraph.\n\n<!-- chart:phases -->\n\nSecond paragraph.\n\nWarm regards,\n\n-Brandon Cross\nCEO, Hoyack LLC\n\n"
            "Schedule a meeting:\nhttps://calendly.com/hoyack\n\n---")
    prose, template = split_prose_template(text)
    assert prose == "Opening paragraph.\n\n\nSecond paragraph.\n\nWarm regards,"
    assert template.splitlines()[0] == "<!-- chart:phases -->" and "-Brandon Cross" in template and template.endswith("---")
    assert "Schedule a meeting:" in template and "Second paragraph" not in template


def test_accept_kit_collapses_runs_of_spaces() -> None:
    """Ruling P77: prose_html turns a run of two spaces into a line break, so accepted kit text never carries one."""
    spaced = TIGHT_OK.replace("by hand: ", "by hand:  ").replace("40 hours", "40  hours")
    line = PullLine(section=OV, text="Measure twice,  cut once.")
    kept = ChartCandidate(section=EXEC, kind="commitments", title="Pilot  live  in eight weeks", rows=[{"what": "Pilot  queue", "when": "M2"}],
                          source_quotes=["| M2 Pilot | 70 | $26,950 |"])   # F1: authored rows carry a quote that backs them
    accepted, declined = accept(kit(tightened=[TightenedSection(section=OV, text=spaced, must_keep=["The pilot gives Acme a reviewed intake queue  in eight weeks."])],
                                    pull_lines=[line], candidates=[kept]))
    assert declined == [] and accepted.tightened[0].text == TIGHT_OK and accepted.pull_lines[0].text == "Measure twice, cut once."
    assert accepted.candidates[0].title == "Pilot live in eight weeks" and accepted.candidates[0].rows == [{"what": "Pilot queue", "when": "M2"}]
    assert accepted.tightened[0].must_keep == [KEEP]                            # compared after the same collapse, and stored collapsed


def test_accept_kit_drops_attributed_quote() -> None:
    lines = [PullLine(section=OV, text="Measure twice, cut once. — Benjamin Franklin"),
             PullLine(section=ISS, text="As Franklin said, haste makes waste."),
             PullLine(section=SOL, text="Measure twice, cut once.")]
    accepted, declined = accept(kit(pull_lines=lines))
    assert [p.section for p in accepted.pull_lines] == [SOL]
    assert [d.item for d in declined] == [f"pull line {OV}", f"pull line {ISS}"]
    assert all("attributed" in d.reason for d in declined)


def test_accept_kit_drops_long_pull_line() -> None:
    long_line = " ".join(["steady"] * 19)
    fits = " ".join(["steady"] * 18)
    accepted, declined = accept(kit(pull_lines=[PullLine(section=OV, text=long_line), PullLine(section=ISS, text=fits)]))
    assert [p.text for p in accepted.pull_lines] == [fits]
    assert declined == [Declined(item=f"pull line {OV}", reason="19 words; a pull line has at most 18")]


@pytest.mark.parametrize("words,kept", [(119, False), (120, True), (220, True), (221, False)])
def test_accept_kit_filler_word_count_bounds(words, kept) -> None:
    filler = FillerSection(key="engagement_cadence", heading="Anything the model wrote", text=" ".join(["cadence"] * words),
                           rows=[{"meeting": "Weekly status", "frequency": "Weekly", "attendees": "Acme coordinators, Hoyack"}])
    accepted, declined = accept(kit(fillers=[filler], pull_lines=[PullLine(section=OV, text="Measure twice, cut once.")]))
    assert (len(accepted.fillers) == 1) is kept
    if kept:
        assert accepted.fillers[0].heading == "How we run the engagement"       # the fixed heading of the key
    else:
        assert declined == [Declined(item="filler engagement_cadence", reason=f"{words} words; a filler has 120 to 220")]


def test_accept_kit_filler_checks_rows_and_risks() -> None:
    text = " ".join(["cadence"] * 130)
    risk = RiskRow(risk="Review slots slip", likelihood="Medium", impact="High", mitigation="Hold a fixed weekly slot", owner="Hoyack")
    ok = FillerSection(key="risk_management", heading="x", text=text, risks=[risk])
    new_number = FillerSection(key="engagement_cadence", heading="x", text=text, rows=[{"meeting": "Status", "frequency": "Every 5 days"}])
    new_risk_number = FillerSection(key="phase_gates", heading="x", text=text,
                                    risks=[risk.model_copy(update={"mitigation": "Escalate within 11 days"})])
    accepted, declined = accept(kit(fillers=[ok, new_number, new_risk_number]))
    assert [f.heading for f in accepted.fillers] == ["How we manage risk"]
    assert declined == [Declined(item="filler engagement_cadence", reason="number 5 is not in the draft"),
                        Declined(item="filler phase_gates", reason="number 11 is not in the draft")]
    dollars = FillerSection(key="risk_management", heading="x", text=f"{text} Budget $5.")
    promise = FillerSection(key="phase_gates", heading="x", text=f"{text} We guarantee delivery.")
    accepted, declined = accept(kit(fillers=[ok, dollars, promise]))
    assert [d.item for d in declined] == ["filler risk_management", "filler phase_gates"]
    assert "Dollar amount $5" in declined[0].reason or "number $5" in declined[0].reason
    assert "guarantee" in declined[1].reason


def test_accept_kit_applies_export_text_rules() -> None:
    dollars = ChartCandidate(section=EXEC, kind="commitments", title="Pilot live for $38,500",
                             rows=[{"what": "Pilot live", "when": "M2"}])
    unknown = ChartCandidate(section=OV, kind="swimlane")
    wrong_section = ChartCandidate(section=OV, kind="kpi_before_after", rows=[{"metric": "Hours", "before": "40", "after": "30"}])
    accepted, declined = accept(kit(candidates=[dollars, unknown, wrong_section],
                                    tightened=[TightenedSection(section=OV, text="Acme runs intake by hand; we guarantee it. Two coordinators spend 40 hours a week on PDFs for the ERP; Acme gets a queue in eight weeks.", must_keep=[])],
                                    pull_lines=[PullLine(section=ISS, text="Kickoff on TBD."),
                                                PullLine(section=SOL, text="Measure twice, cut once.")]))   # one clean item keeps the kit alive
    reasons = {d.item: d.reason for d in declined}
    assert "Dollar amount $38,500 outside Pricing" in reasons[f"candidate commitments ({EXEC})"]
    assert reasons[f"candidate swimlane ({OV})"] == "kind has no renderer this round"
    assert reasons[f"candidate kpi_before_after ({OV})"] == "kind does not fit this section"
    assert "guarantee" in reasons[f"tightened {OV}"]
    assert "Unfilled placeholder 'TBD'" in reasons[f"pull line {ISS}"]
    assert accepted.candidates == [] and accepted.tightened == [] and [p.section for p in accepted.pull_lines] == [SOL]


def test_accept_kit_drops_duplicates_unknown_kinds_and_unreplaceable_spans() -> None:
    quote = "About 40 percent of orders arrive as PDF attachments, and approvals wait in personal inboxes."
    rows = [{"metric": "PDF orders", "before": "40%", "after": "40 percent"}]
    first = ChartCandidate(section=ISS, kind="kpi_before_after", rows=rows, source_quotes=[quote], replaces=[quote, "A sentence the draft never had."])
    second = first.model_copy(update={"replaces": []})
    nope = ChartCandidate(section=ISS, kind="nope")
    bad_quote = first.model_copy(update={"section": SOL, "source_quotes": ["Not in the draft."], "replaces": []})
    accepted, declined = accept(kit(candidates=[first, second, nope, bad_quote], pull_lines=[KEEP_ALIVE]))
    assert [(c.section, c.replaces) for c in accepted.candidates] == [(ISS, [quote])]
    assert declined == [
        Declined(item=f"candidate kpi_before_after ({ISS})", reason="replaced span not in the draft; the chart adds, it does not replace"),
        Declined(item=f"candidate kpi_before_after ({ISS})", reason="duplicate candidate"),
        Declined(item=f"candidate nope ({ISS})", reason="unknown chart kind"),
        Declined(item=f"candidate kpi_before_after ({SOL})", reason="source quote not in the draft")]


def test_accept_kit_one_tightened_and_one_pull_line_per_section() -> None:
    twice = [TightenedSection(section=OV, text=TIGHT_OK, must_keep=[KEEP]), TightenedSection(section=OV, text=TIGHT_OK, must_keep=[KEEP]),
             TightenedSection(section=PRICING, text="x", must_keep=[])]
    lines = [KEEP_ALIVE, KEEP_ALIVE, PullLine(section="Nowhere", text="Fine words.")]
    accepted, declined = accept(kit(tightened=twice, pull_lines=lines))
    assert len(accepted.tightened) == 1 and len(accepted.pull_lines) == 1
    assert declined == [Declined(item=f"tightened {OV}", reason="duplicate tightened section"),
                        Declined(item=f"tightened {PRICING}", reason="section cannot be tightened"),
                        Declined(item=f"pull line {SOL}", reason="duplicate pull line"),
                        Declined(item="pull line Nowhere", reason="unknown section")]


def test_accept_kit_upwork_safe_masks_text() -> None:
    line = PullLine(section=OV, text="Write to brandon@hoyack.com before www.hoyack.com changes")
    accepted, declined = accept(kit(pull_lines=[line]), upwork_safe=True)
    assert declined == [] and accepted.pull_lines[0].text == "Write to ########## before ########## changes"
    untouched, _ = accept(kit(pull_lines=[line]), upwork_safe=False)
    assert untouched.pull_lines[0].text == line.text


def test_accept_kit_all_failed_is_failed() -> None:
    only_bad = kit(pull_lines=[PullLine(section=OV, text=" ".join(["steady"] * 19))])
    with pytest.raises(KitRejected) as caught:
        accept(only_bad)
    assert [d.item for d in caught.value.declined] == [f"pull line {OV}"] and "19 words" in caught.value.declined[0].reason
    with pytest.raises(KitRejected):
        accept(kit())                                                            # nothing offered is nothing left


# --- final fix wave (F1, F3, F6, F9) -------------------------------------------------------------------------------------------

PRICING_QUOTE = "| M2 Pilot | 70 | $26,950 |"


def test_accept_kit_authored_rows_need_a_source_quote() -> None:
    """F1 (design §5.5, Q2 = b): an authored table prints without the proposed label, so its rows restate the draft. A candidate with
    no source quote is declined (the reviewer's probe), and so is one whose row cells the quotes and the section text do not back."""
    probe = ChartCandidate(section=EXEC, kind="commitments", rows=[{"what": "Dedicated on-site engineer at every Acme plant", "when": "M2"},
                                                                   {"what": "Unlimited revisions after go-live", "when": "M2"}])
    unbacked = probe.model_copy(update={"section": EXEC, "source_quotes": [PRICING_QUOTE]})
    accepted, declined = accept(kit(candidates=[probe], pull_lines=[KEEP_ALIVE]))
    assert accepted.candidates == [] and declined == [Declined(item=f"candidate commitments ({EXEC})",
                                                               reason="authored rows need a source quote")]
    accepted, declined = accept(kit(candidates=[unbacked], pull_lines=[KEEP_ALIVE]))
    assert accepted.candidates == [] and len(declined) == 1
    assert declined[0].reason == "row not backed by its source quotes or the section: Dedicated on-site engineer at every Acme plant"


def test_accept_kit_keeps_authored_rows_the_quotes_and_section_back() -> None:
    """Backed = every word of a cell (ignoring case, a possessive and simple inflection) and every figure of it is in the candidate's
    quotes or its section's draft text."""
    backed = ChartCandidate(section=EXEC, kind="commitments", source_quotes=[PRICING_QUOTE],
                            rows=[{"what": "Reviewed intake queue for Acme", "when": "M2"}, {"what": "Approvals kept with a person", "when": "M2"}])
    figure_elsewhere = backed.model_copy(update={"section": EXEC, "rows": [{"what": "Reviewed intake queue", "when": "M1"}]})   # M1 is in Pricing, not the quote
    accepted, declined = accept(kit(candidates=[backed]))
    assert declined == [] and [c.kind for c in accepted.candidates] == ["commitments"]
    accepted, declined = accept(kit(candidates=[figure_elsewhere], pull_lines=[KEEP_ALIVE]))
    assert accepted.candidates == [] and declined[0].reason == "row not backed by its source quotes or the section: M1"


def test_accept_kit_percent_provenance_keeps_its_unit() -> None:
    """F3: "70" is in the draft as hours, never as a percent; a fabricated 70% is declined. Money stays format-insensitive."""
    fabricated = PullLine(section=ISS, text="Acme cuts purchasing delays by 70%.")
    stated = PullLine(section=OV, text="About 40% of orders arrive as PDFs.")              # 40 percent is in the draft
    money = PullLine(section=SOL, text="A 38.5k pilot, 38500 all in.")                    # both are the draft's $38,500 (no $ outside Pricing)
    accepted, declined = accept(kit(pull_lines=[fabricated, stated, money]))
    assert [p.section for p in accepted.pull_lines] == [OV, SOL]
    assert declined == [Declined(item=f"pull line {ISS}", reason="number 70% is not in the draft")]
    hours_as_money = PullLine(section=ISS, text="The pilot costs $70.")
    accepted, declined = accept(kit(pull_lines=[hours_as_money, KEEP_ALIVE]))
    assert declined == [Declined(item=f"pull line {ISS}", reason="number $70 is not in the draft")]


@pytest.mark.parametrize("original_tail,tightened_tail", [("for Acme's coordinators.", "for Acme coordinators."),
                                                          ("for the Acme coordinators.", "for Acme's coordinators."),
                                                          ("for the Acme coordinators.", "for Acme’s coordinators.")])
def test_accept_kit_tightened_possessive_names_are_the_same_name(original_tail, tightened_tail) -> None:
    """F6: "Acme's" and "Acme" are one name in either direction (straight or curly apostrophe)."""
    original = (f"Two coordinators retype supplier PDFs into the ERP and spend 40 hours a week on it. The pilot gives a reviewed "
                f"intake queue in eight weeks {original_tail} Every value stays traceable to its source page.")
    tightened = f"Two coordinators retype supplier PDFs into the ERP, 40 hours a week. A reviewed queue in eight weeks {tightened_tail}"
    draft = {**DRAFT_RAW, "overview_objectives": original}
    accepted, declined = accept_kit(kit(tightened=[TightenedSection(section=OV, text=tightened, must_keep=[])], pull_lines=[KEEP_ALIVE]),
                                    draft, CORPUS, upwork_safe=False)
    assert declined == [] and len(accepted.tightened) == 1


def test_accept_kit_commercial_phrases_in_pull_lines_and_candidates() -> None:
    """F9: the commercial-phrase rule fillers and tightened text get applies to pull lines and candidate text too."""
    line = PullLine(section=ISS, text="No charge for revisions after launch.")
    cell = ChartCandidate(section=EXEC, kind="commitments", source_quotes=[PRICING_QUOTE],
                          rows=[{"what": "Pilot queue at no charge", "when": "M2"}, {"what": "Reviewed intake queue", "when": "M2"}])
    titled = ChartCandidate(section=ISS, kind="timeline", title="Complimentary pilot", rows=[{"phase": "Pilot"}], source_quotes=[PRICING_QUOTE])
    accepted, declined = accept(kit(candidates=[cell, titled], pull_lines=[line, KEEP_ALIVE]))
    assert accepted.candidates == [] and [p.section for p in accepted.pull_lines] == [SOL]
    assert declined == [Declined(item=f"candidate commitments ({EXEC})", reason="commercial phrase: no charge"),
                        Declined(item=f"candidate timeline ({ISS})", reason="commercial phrase: complimentary"),
                        Declined(item=f"pull line {ISS}", reason="commercial phrase: no charge")]
