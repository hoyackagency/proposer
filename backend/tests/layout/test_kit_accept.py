"""Task 8: the layout kit models and deterministic acceptance (spec §5.5)."""

import pytest
from pydantic import ValidationError

from app.services.adversarial.revision import figures
from app.services.layout.kit import (CONDITION_REASON, DENSITY_REASON, DUPLICATE_FILLER_REASON, FILLER_HEADINGS, FILLER_ROWS_REASON,
                                     UPWORK_CONTACT_REASON, QUOTE_REASON, RESTATES_REASON, RISK_FIGURE_REASON, SCHEMA_REASON, SHADOW_REASON, ChartCandidate,
                                     Declined, FillerSection, KitRejected, LayoutKit, PullLine, RiskRow, TightenedSection, _Figures,
                                     _collapse, _stem, accept_kit, baseline_rule_hits, draft_hash, first_error)
from app.services.layout.overrides import split_prose_template
from app.services.layout.registry import REGISTRY
from tests.layout.row_fixtures import dense_rows

OV, ISS, SOL, PRICING, EXEC = ("Overview & Objectives", "Issues You Face", "Solutions That Define Success", "Pricing",
                               "Executive Summary")
SCOPE = "Scope Limitations (Phase 1)"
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


def corpus_of(draft: dict) -> str:
    return "\n\n".join(value if isinstance(value, str) else "\n".join(f"- {item}" for item in value)
                       for key, value in draft.items() if key != "adversarial_estimate_notes")


def accept_on(draft: dict, k: LayoutKit, *, upwork_safe: bool = False):
    return accept_kit(k, draft, corpus_of(draft), upwork_safe=upwork_safe)


OV_QUOTE = "The pilot gives Acme a reviewed intake queue in eight weeks."
PRICING_QUOTE = "| M2 Pilot | 70 | $26,950 |"
COMMIT_ROWS = [{"what": "Reviewed intake queue for Acme", "by_when": "M2", "milestone": "M2 Pilot"},   # backed by PRICING_QUOTE + EXEC
               {"what": "Approvals kept with a person", "by_when": "M2", "milestone": "M2 Pilot"}]
GATES = [{"phase": "Discovery", "exit_criteria": ["Intake mapped", "Queue reviewed"]},
         {"phase": "Pilot", "exit_criteria": ["Queue live", "Approvals kept"]},
         {"phase": "Handover", "exit_criteria": ["Coordinators trained", "Posting approved"]}]
RISK = RiskRow(risk="Review slots slip", likelihood="Medium", impact="High", mitigation="Hold a fixed weekly slot", owner="Hoyack")
RISK_NAMES = ("Review slots slip", "Supplier formats change", "Approvals wait", "Coordinators leave", "Queue backlog grows")

CORPUS = corpus_of(DRAFT_RAW)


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
    bad = ChartCandidate(section=ISS, kind="kpi_before_after", source_quotes=[quote], title="Cycle time falls 63%",
                         assumption="The targets depend on the pilot.",
                         rows=[{"metric": "Cycle time", "current": 40, "target": 30, "unit": "hours"},
                               {"metric": "Retyping", "current": 40, "target": 30, "unit": "hours"}])
    number_cell = ChartCandidate(section=OV, kind="phase_gate", source_quotes=[OV_QUOTE], rows=[{**GATES[0], "weeks": 9}, *GATES[1:]])
    list_cell = ChartCandidate(section=OV, kind="phase_gate", source_quotes=[OV_QUOTE],          # a list cell is walked (P30)
                               rows=[GATES[0], {**GATES[1], "exit_criteria": ["Queue live", "Live in 17 days"]}, GATES[2]])
    accepted, declined = accept(kit(candidates=[bad, number_cell, list_cell], pull_lines=[KEEP_ALIVE]))
    assert accepted.candidates == [] and len(accepted.pull_lines) == 1
    assert declined[0].item == f"candidate kpi_before_after ({ISS})" and "63%" in declined[0].reason
    assert declined[1:] == [Declined(item=f"candidate phase_gate ({OV})", reason="number 9 is not in the draft"),
                            Declined(item=f"candidate phase_gate ({OV})", reason="number 17 is not in the draft")]


def test_accept_kit_keeps_normalised_money_match() -> None:
    money = ChartCandidate(section=EXEC, kind="commitments", title="Two milestones deliver the 38.5k pilot", source_quotes=[DRAFT_RAW["pricing"]],
                           rows=[{"what": "Discovery (30 hours)", "by_when": "M1", "milestone": "M1 Discovery"},
                                 {"what": "Pilot (70 hours), total 38500", "by_when": "M2", "milestone": "M2 Pilot"}])
    computed = ChartCandidate(section=PRICING, kind="pricing_bar", rows=[{"phase": "M1", "share": "99%"}], title="M1 is 99%")
    accepted, declined = accept(kit(candidates=[money, computed]))
    assert declined == [] and [c.kind for c in accepted.candidates] == ["commitments", "pricing_bar"]
    assert accepted.candidates[1].rows is None and accepted.candidates[1].title is None   # numeric kinds never carry the kit's numbers


def test_accept_kit_kpi_pair_needs_one_quoted_sentence() -> None:
    """Spec §5.8 item 2: a KPI pair stands only when one quoted draft sentence states both its figures. Each figure below is in the
    draft and every quote is verbatim, but no single sentence holds both, so the pairs are declined (the joined quotes would have
    held both); once one sentence states both, the same pair is kept."""
    hours = "Two coordinators retype supplier PDFs into the ERP and spend 40 hours a week on it."   # figures(): 40
    m1_row = "| M1 Discovery | 30 | $11,550 |"                                                     # figures(): M1, 30, $11,550
    rows = [{"metric": "Retyping hours a week", "current": 40, "target": 30, "unit": "hours"},
            {"metric": "Weekly retyping effort", "current": 40, "target": 30, "unit": "hours"}]                    # the pair's figures: 40 and 30
    two_quotes = ChartCandidate(section=ISS, kind="kpi_before_after", rows=rows, source_quotes=[hours, m1_row], assumption="The targets depend on the pilot.")
    # one verbatim quote of two Pricing lines, which sentences() splits: {M1, 30, $11,550} and {M2, 70, $26,950}
    one_quote = ChartCandidate(section=SOL, kind="kpi_before_after", rows=[{"metric": "Hours per milestone", "current": 30, "target": 70, "unit": "hours"}] * 2,
                               assumption="The targets depend on the pilot.",
                               source_quotes=["| M1 Discovery | 30 | $11,550 |\n| M2 Pilot | 70 | $26,950 |"])
    accepted, declined = accept(kit(candidates=[two_quotes, one_quote], pull_lines=[PullLine(section=OV, text="Measure twice, cut once.")]))
    assert accepted.candidates == [] and declined == [Declined(item=f"candidate kpi_before_after ({s})", reason="KPI pair is not stated by the quoted sentence")
                                                      for s in (ISS, SOL)]
    stated = "Retyping takes 40 hours a week today; the pilot brings it to 30."                   # figures(): 40 and 30, one sentence
    draft = {**DRAFT_RAW, "issues_you_face": f"{DRAFT_RAW['issues_you_face']} {stated}"}
    kept, declined = accept_kit(kit(candidates=[two_quotes.model_copy(update={"source_quotes": [stated]})]), draft, f"{CORPUS}\n\n{stated}",
                                upwork_safe=False)
    assert declined == [] and [c.source_quotes for c in kept.candidates] == [[stated]]


def test_accept_kit_validates_a_candidate_as_choose_does() -> None:
    """Ruling P29: the real schemas are whole-data models, so acceptance validates {"rows": ..., "assumption": ...} as registry.choose does."""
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
    assert declined == [Declined(item=f"candidate kpi_before_after ({SOL})", reason=f"{SCHEMA_REASON}: rows: List should have at least 2 items after validation, not 1"),
                        Declined(item=f"candidate kpi_before_after ({EXEC})", reason=f"{SCHEMA_REASON}: assumption: Field required")]
    assert accepted.candidates[0].rows == pair                                                    # the kit's rows are carried as written


TIGHT_OK = ("Acme runs purchase-order intake by hand: two coordinators retype supplier PDFs into the ERP, 40 hours a week. "
            "The pilot gives Acme a reviewed intake queue in eight weeks.")
KEEP = "The pilot gives Acme a reviewed intake queue in eight weeks."


def test_accept_kit_drops_tightened_that_loses_a_figure() -> None:
    lost = ("Acme runs purchase-order intake by hand. Two coordinators retype supplier PDFs into the ERP. "
            "The pilot gives Acme a reviewed intake queue in eight weeks.")             # the 40 hours are gone
    accepted, declined = accept(kit(tightened=[TightenedSection(section=OV, text=lost, must_keep=[KEEP])], pull_lines=[KEEP_ALIVE]))
    assert accepted.tightened == [] and declined[0].item == f"tightened {OV}" and "40" in declined[0].reason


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


def test_accept_kit_tightened_summary_keeps_the_recipient_greeting_line() -> None:
    """The Executive Summary opens with the recipient's name on a line of its own (owner 2026-11-17). A tightened summary that
    dropped that line, or folded it into its first sentence, gets it back: the PDF opens as the other formats do."""
    tight = "The pilot gives Acme a reviewed intake queue in eight weeks, with every approval kept with a person."
    original = (f"James,\n\nThank you for the time you gave this. {tight} I can start as soon as the kickoff is confirmed.\n\n"
                "-Brandon Cross\nCEO, Hoyack LLC")
    draft = {**DRAFT_RAW, "executive_summary": original}
    for written in (tight, f"James, the pilot{tight[9:]}", f"James,\n\n{tight}"):
        accepted, declined = accept_kit(kit(tightened=[TightenedSection(section=EXEC, text=written, must_keep=[tight])], pull_lines=[KEEP_ALIVE]),
                                        draft, corpus_of(draft), upwork_safe=False)
        assert declined == [] and accepted.tightened[0].text == f"James,\n\n{tight}"
    # A summary written before the rule (the greeting inside its first sentence) is tightened as before.
    older = {**DRAFT_RAW, "executive_summary": original.replace("James,\n\nThank", "James, thank")}
    accepted, declined = accept_kit(kit(tightened=[TightenedSection(section=EXEC, text=tight, must_keep=[tight])], pull_lines=[KEEP_ALIVE]),
                                    older, corpus_of(older), upwork_safe=False)
    assert declined == [] and accepted.tightened[0].text == tight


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
    kept = ChartCandidate(section=EXEC, kind="commitments", title="Pilot  live  in eight weeks", rows=[{"what": "Pilot  queue", "by_when": "M2", "milestone": "M2  Pilot"}, COMMIT_ROWS[1]],
                          source_quotes=["| M2 Pilot | 70 | $26,950 |"])   # F1: authored rows carry a quote that backs them
    accepted, declined = accept(kit(tightened=[TightenedSection(section=OV, text=spaced, must_keep=["The pilot gives Acme a reviewed intake queue  in eight weeks."])],
                                    pull_lines=[line], candidates=[kept]))
    assert declined == [] and accepted.tightened[0].text == TIGHT_OK and accepted.pull_lines[0].text == "Measure twice, cut once."
    assert accepted.candidates[0].title == "Pilot live in eight weeks" and accepted.candidates[0].rows == [{"what": "Pilot queue", "by_when": "M2", "milestone": "M2 Pilot"}, COMMIT_ROWS[1]]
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
    new_number = FillerSection(key="engagement_cadence", heading="x", text=text, rows=[{"meeting": "Status", "frequency": "Every 5 days", "attendees": "Acme coordinators"}])
    new_risk_number = FillerSection(key="phase_gates", heading="x", text=text,
                                    risks=[risk.model_copy(update={"mitigation": "Escalate within 11 days"})])
    accepted, declined = accept(kit(fillers=[ok, new_number, new_risk_number]))
    assert [f.heading for f in accepted.fillers] == ["How we manage risk"]
    assert declined == [Declined(item="filler risk_management", reason=RISK_FIGURE_REASON.format(n=1)),
                        Declined(item="filler engagement_cadence", reason="number 5 is not in the draft"),
                        Declined(item="filler phase_gates", reason="number 11 is not in the draft")]
    dollars = FillerSection(key="engagement_cadence", heading="x", text=f"{text} Budget $5.")
    promise = FillerSection(key="phase_gates", heading="x", text=f"{text} We guarantee delivery.")
    accepted, declined = accept(kit(fillers=[ok, dollars, promise]))
    assert [(d.item, d.reason) for d in declined] == [("filler risk_management", RISK_FIGURE_REASON.format(n=1)),
        ("filler engagement_cadence", "number $5 is not in the draft"), ("filler phase_gates", "commercial phrase: guarantee")]


def test_accept_kit_applies_export_text_rules() -> None:
    dollars = ChartCandidate(section=EXEC, kind="commitments", title="Pilot live for $38,500",
                             rows=COMMIT_ROWS)
    unknown = ChartCandidate(section=OV, kind="swimlane_roadmap")
    wrong_section = ChartCandidate(section=OV, kind="kpi_before_after", rows=[{"metric": "Hours", "current": 40, "target": 30, "unit": "hours"}] * 2)
    accepted, declined = accept(kit(candidates=[dollars, unknown, wrong_section],
                                    tightened=[TightenedSection(section=OV, text="Acme runs intake by hand; we guarantee it. Two coordinators spend 40 hours a week on PDFs for the ERP; Acme gets a queue in eight weeks.", must_keep=[])],
                                    pull_lines=[PullLine(section=ISS, text="Kickoff on TBD."),
                                                PullLine(section=SOL, text="Measure twice, cut once.")]))   # one clean item keeps the kit alive
    reasons = {d.item: d.reason for d in declined}
    assert "Dollar amount $38,500 outside Pricing" in reasons[f"candidate commitments ({EXEC})"]
    assert reasons[f"candidate swimlane_roadmap ({OV})"] == "kind has no renderer this round"
    assert reasons[f"candidate kpi_before_after ({OV})"] == "kind does not fit this section"
    assert "guarantee" in reasons[f"tightened {OV}"]
    assert "Unfilled placeholder 'TBD'" in reasons[f"pull line {ISS}"]
    assert accepted.candidates == [] and accepted.tightened == [] and [p.section for p in accepted.pull_lines] == [SOL]


def test_accept_kit_drops_duplicates_unknown_kinds_and_unreplaceable_spans() -> None:
    first = ChartCandidate(section=EXEC, kind="commitments", rows=COMMIT_ROWS, source_quotes=[PRICING_QUOTE],
                           replaces=[DRAFT_RAW["executive_summary"], "A sentence the draft never had."])
    second = first.model_copy(update={"replaces": []})
    nope = ChartCandidate(section=ISS, kind="nope")
    bad_quote = first.model_copy(update={"source_quotes": ["Not in the draft."], "replaces": []})
    accepted, declined = accept(kit(candidates=[first, second, nope, bad_quote], pull_lines=[KEEP_ALIVE]))
    assert [(c.section, c.replaces) for c in accepted.candidates] == [(EXEC, [DRAFT_RAW["executive_summary"]])]
    assert declined == [
        Declined(item=f"candidate commitments ({EXEC})", reason="replaced span not in the draft; the chart adds, it does not replace"),
        Declined(item=f"candidate commitments ({EXEC})", reason="duplicate candidate"),
        Declined(item=f"candidate nope ({ISS})", reason="unknown chart kind"),
        Declined(item=f"candidate commitments ({EXEC})", reason=f"{QUOTE_REASON}: Not in the draft.")]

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


def test_accept_kit_upwork_safe_declines_contact_text() -> None:
    line = PullLine(section=OV, text="Write to brandon@hoyack.com before www.hoyack.com changes")
    accepted, declined = accept(kit(pull_lines=[line, KEEP_ALIVE]), upwork_safe=True)
    assert [p.section for p in accepted.pull_lines] == [SOL]
    assert declined == [Declined(item=f"pull line {OV}", reason=UPWORK_CONTACT_REASON)]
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



def test_accept_kit_authored_rows_need_a_source_quote() -> None:
    """F1 (design §5.5, Q2 = b): an authored table prints without the proposed label, so its rows restate the draft. A candidate with
    no source quote is declined (the reviewer's probe), and so is one whose row cells the quotes and the section text do not back."""
    probe = ChartCandidate(section=EXEC, kind="commitments", rows=[{"what": "Dedicated on-site engineer at every Acme plant", "by_when": "M2", "milestone": "M2 Pilot"},
                                                                   {"what": "Unlimited revisions after go-live", "by_when": "M2", "milestone": "M2 Pilot"}])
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
                            rows=[{"what": "Reviewed intake queue for Acme", "by_when": "M2", "milestone": "M2 Pilot"}, {"what": "Approvals kept with a person", "by_when": "M2", "milestone": "M2 Pilot"}])
    figure_elsewhere = backed.model_copy(update={"section": EXEC, "rows": [{"what": "Reviewed intake queue", "by_when": "M1", "milestone": "M2 Pilot"}, COMMIT_ROWS[1]]})   # M1 is in Pricing, not the quote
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
                          rows=[{"what": "Pilot queue at no charge", "by_when": "M2", "milestone": "M2 Pilot"}, {"what": "Reviewed intake queue", "by_when": "M2", "milestone": "M2 Pilot"}])
    titled = ChartCandidate(section=EXEC, kind="commitments", title="Complimentary pilot", rows=COMMIT_ROWS, source_quotes=[PRICING_QUOTE])
    accepted, declined = accept(kit(candidates=[cell, titled], pull_lines=[line, KEEP_ALIVE]))
    assert accepted.candidates == [] and [p.section for p in accepted.pull_lines] == [SOL]
    assert declined == [Declined(item=f"candidate commitments ({EXEC})", reason="commercial phrase: no charge", excerpt="Pilot queue at no charge"),
                        Declined(item=f"candidate commitments ({EXEC})", reason="commercial phrase: complimentary", excerpt="Complimentary pilot"),
                        Declined(item=f"pull line {ISS}", reason="commercial phrase: no charge", excerpt="No charge for revisions after launch.")]


def test_layout_kit_omitted_is_render_time_only() -> None:
    k = kit(pull_lines=[KEEP_ALIVE]).model_copy(update={"omitted": {"timeline": "engine charts print only with an adopted offer"}})
    assert "omitted" not in LayoutKit.model_json_schema()["properties"]
    assert "omitted" not in k.model_dump() and "omitted" not in k.model_dump_json()
    accepted, _ = accept(k)
    assert accepted.omitted == {"timeline": "engine charts print only with an adopted offer"}


def test_first_error_names_the_field() -> None:
    with pytest.raises(ValidationError) as caught:
        REGISTRY["phase_gate"].data_schema.model_validate({"rows": [{"phase": "Pilot"}]})
    assert first_error(caught.value) == "rows.0.exit_criteria: Field required"


def test_accept_kit_schema_and_density_reasons_on_real_kinds() -> None:
    """P2 + P7: guessed field names decline with the schema reason and its first error; a 2-row scope table declines on density."""
    guessed = ChartCandidate(section=SCOPE, kind="scope_table", source_quotes=[OV_QUOTE],
                             rows=[{"item": "Reviewed intake queue", "status": "in"}] * 3)
    thin = ChartCandidate(section=SCOPE, kind="scope_table", source_quotes=[OV_QUOTE],
                          rows=[{"in_scope": "Reviewed intake queue", "out_of_scope": "Production ERP posting"}] * 2)
    no_criteria = ChartCandidate(section=OV, kind="phase_gate", source_quotes=[OV_QUOTE],
                                 rows=[{"phase": "Discovery", "weeks": 2}, *GATES[1:]])
    accepted, declined = accept(kit(candidates=[guessed, thin, no_criteria], pull_lines=[KEEP_ALIVE]))
    assert accepted.candidates == []
    assert declined == [
        Declined(item=f"candidate scope_table ({SCOPE})", reason=f"{SCHEMA_REASON}: rows.0.item: Extra inputs are not permitted"),
        Declined(item=f"candidate scope_table ({SCOPE})", reason=DENSITY_REASON.format(min_text="≥ 3 items per column")),
        Declined(item=f"candidate phase_gate ({OV})", reason=f"{SCHEMA_REASON}: rows.0.exit_criteria: Field required")]


def test_accept_kit_source_quote_reason_carries_the_quote() -> None:
    quote = "Production ERP posting is excluded from the pilot. " * 3               # spans two bullets' worth: not in the corpus
    bad = ChartCandidate(section=EXEC, kind="commitments", rows=COMMIT_ROWS, source_quotes=[PRICING_QUOTE, quote])
    _, declined = accept(kit(candidates=[bad], pull_lines=[KEEP_ALIVE]))
    assert declined == [Declined(item=f"candidate commitments ({EXEC})", reason=f"{QUOTE_REASON}: {quote[:80]}")]


def test_accept_kit_text_rule_decline_carries_an_excerpt() -> None:
    line = PullLine(section=OV, text="We guarantee the queue in eight weeks.")
    _, declined = accept(kit(pull_lines=[line, KEEP_ALIVE]))
    assert declined == [Declined(item=f"pull line {OV}", reason="This promises a guarantee or a warranty. Keep it only if your scope or your rules say so.",
                                 excerpt="We guarantee the queue in eight weeks.")]


AUTHORED_BODY = {key: next(s for s in kind.fits_sections if s not in FILLER_HEADINGS.values())
                 for key, kind in REGISTRY.items()
                 if kind.renderer and not kind.numeric and any(s not in FILLER_HEADINGS.values() for s in kind.fits_sections)}


def test_authored_body_kinds_are_the_seven() -> None:
    assert sorted(AUTHORED_BODY) == ["capability_map", "commitments", "current_future", "kpi_before_after", "phase_gate", "phase_gates",
                                     "scope_table"]


@pytest.mark.parametrize("key", sorted(AUTHORED_BODY))
def test_dense_rows_pass_schema_and_density_at_acceptance(key) -> None:
    """Task 2's advertised fields, filled densely, never fail the kind's schema or density at acceptance (they may fail backing)."""
    c = ChartCandidate(section=AUTHORED_BODY[key], kind=key, rows=dense_rows(REGISTRY[key]), source_quotes=[OV_QUOTE],
                       assumption="The targets depend on the pilot." if key == "kpi_before_after" else None)
    _, declined = accept(kit(candidates=[c], pull_lines=[KEEP_ALIVE]))
    assert not [d.reason for d in declined if d.reason.startswith((SCHEMA_REASON, "below the kind's density"))]


def test_accept_kit_declines_candidates_aimed_at_filler_headings() -> None:
    """P9: an editor candidate in a filler heading would shadow the filler's own figure."""
    gates = ChartCandidate(section="Phase gates", kind="phase_gates", rows=[{"phase": "Pilot", "exit_criteria": "Queue live", "decision": "Go"}] * 2)
    cadence = ChartCandidate(section="How we run the engagement", kind="cadence", rows=[])
    _, declined = accept(kit(candidates=[gates, cadence], pull_lines=[KEEP_ALIVE]))
    assert declined == [Declined(item="candidate phase_gates (Phase gates)", reason=SHADOW_REASON),
                        Declined(item="candidate cadence (How we run the engagement)", reason=SHADOW_REASON)]


@pytest.mark.parametrize("words", [("reassess", "reassessed", "reassesses"), ("process", "processes", "processed"),
                                   ("pass", "passed", "passes")])
def test_stem_keeps_a_double_s(words) -> None:
    assert len({_stem(word) for word in words}) == 1


NIMBUS_ISSUES = ("You reported seven beta users charged twice in September. Manual refunds after webhook retries will keep creating "
                 "duplicate charges and duplicate subscriptions.")
NIMBUS_SOLUTIONS = ("We will reconcile current application subscriptions against Stripe; customer communications, refunds and other "
                    "financial actions require your approval.")
NIMBUS = {**DRAFT_RAW, "issues_you_face": NIMBUS_ISSUES, "solutions_that_define_success": NIMBUS_SOLUTIONS}


def test_accept_kit_current_future_backed_across_sections() -> None:
    """P3: the future cells come only from a Solutions quote; the Issues candidate is kept (quotes back words wherever they come from)."""
    rows = [{"current": "Duplicate charges", "future": "Financial actions with your approval"},
            {"current": "Duplicate subscriptions", "future": "Subscriptions reconciled against Stripe"},
            {"current": "Beta users charged twice", "future": "Customer communications with your approval"},
            {"current": "Webhook retries", "future": "Current application subscriptions"}]
    c = ChartCandidate(section=ISS, kind="current_future", rows=rows, source_quotes=[NIMBUS_SOLUTIONS])
    accepted, declined = accept_on(NIMBUS, kit(candidates=[c]))
    assert declined == [] and accepted.candidates[0].rows == rows


def test_accept_kit_synonym_stays_unbacked() -> None:
    """F1 strict (P93): "excluded" never stands for "not included"."""
    draft = {**DRAFT_RAW, "scope_limitations": ["Production ERP posting is not included in the pilot.",
                                                "Supplier onboarding is not included in the pilot.",
                                                "Mobile approval screens are not included in the pilot."]}
    quotes = [OV_QUOTE, "Human approval precedes every ERP posting.",
              "The queue shows the source page beside each value and posts only after a coordinator approves."]
    rows = [{"in_scope": "Reviewed intake queue", "out_of_scope": "Production ERP posting not included"},
            {"in_scope": "Human approval of every ERP posting", "out_of_scope": "Supplier onboarding not included"},
            {"in_scope": "Source page beside each value", "out_of_scope": "Mobile approval screens excluded"}]
    accepted, declined = accept_on(draft, kit(candidates=[ChartCandidate(section=SCOPE, kind="scope_table", rows=rows, source_quotes=quotes)],
                                              pull_lines=[KEEP_ALIVE]))
    assert accepted.candidates == [] and declined == [Declined(item=f"candidate scope_table ({SCOPE})",
                                                               reason="row not backed by its source quotes or the section: Mobile approval screens excluded")]
    rows[2]["out_of_scope"] = "Mobile approval screens not included"
    accepted, declined = accept_on(draft, kit(candidates=[ChartCandidate(section=SCOPE, kind="scope_table", rows=rows, source_quotes=quotes)]))
    assert declined == [] and len(accepted.candidates) == 1


KPI_ISSUES = "Mobile conversion of 0.9% trails desktop at 2.6%. Booking abandonment is 81% at the payment step."
KPI_SOLUTIONS = "Mobile conversion of 2.0% and abandonment of 70% or better are the targets. Page load falls from 6.2 seconds to 2.5 seconds."
KPI_DRAFT = {**DRAFT_RAW, "issues_you_face": KPI_ISSUES, "solutions_that_define_success": KPI_SOLUTIONS}
S_ISSUE, S_ABANDON = "Mobile conversion of 0.9% trails desktop at 2.6%.", "Booking abandonment is 81% at the payment step."
S_TARGET, S_LOAD = "Mobile conversion of 2.0% and abandonment of 70% or better are the targets.", "Page load falls from 6.2 seconds to 2.5 seconds."


def kpi(metric: str, current: float, quotes: list[str]) -> ChartCandidate:
    return ChartCandidate(section=SOL, kind="kpi_before_after", source_quotes=quotes, assumption="The targets depend on the new mobile checkout.",
                          rows=[{"metric": metric, "current": current, "target": 2.0, "unit": "%"},
                                {"metric": "Page load", "current": 6.2, "target": 2.5, "unit": "seconds"}])   # one sentence states this pair


def test_accept_kit_kpi_pair_across_two_sentences() -> None:
    """P4 (bid 22): current and target in two quoted sentences, each holding a content word of the metric and the same unit kind."""
    kept = kpi("Mobile conversion", 0.9, [S_ISSUE, S_TARGET, S_LOAD])
    wrong_metric = kpi("Abandonment", 0.9, [S_ISSUE, S_TARGET, S_LOAD])            # the 0.9% sentence never names abandonment
    other_measure = kpi("Mobile conversion", 81, [S_ABANDON, S_TARGET, S_LOAD])     # 81% is about abandonment, not conversion
    accepted, declined = accept_on(KPI_DRAFT, kit(candidates=[kept, wrong_metric, other_measure]))
    assert [c.rows[0]["metric"] for c in accepted.candidates] == ["Mobile conversion"]
    assert declined == [Declined(item=f"candidate kpi_before_after ({SOL})", reason="KPI pair is not stated by the quoted sentence")] * 2


def test_accept_kit_filler_rows_validated_and_risks_counted() -> None:
    """P6 seam: filler rows are checked against the cadence / phase_gates schema (cleared on failure, prose kept); a risk filler
    under 5 risks keeps its prose with a non-fatal decline; 5 risks give none."""
    text = " ".join(["cadence"] * 130)
    guessed = FillerSection(key="engagement_cadence", heading="x", text=text,
                            rows=[{"touchpoint": "Weekly working review", "focus": "Decisions", "participants": "Acme coordinators"}])
    gates = FillerSection(key="phase_gates", heading="x", text=text,
                          rows=[{"phase": "Pilot", "exit_criteria": "Queue live", "decision": "Go to handover"}])
    four = FillerSection(key="risk_management", heading="x", text=text,
                         risks=[RISK.model_copy(update={"risk": name}) for name in RISK_NAMES[:4]])
    accepted, declined = accept(kit(fillers=[guessed, gates, four]))
    assert [f.key for f in accepted.fillers] == ["engagement_cadence", "phase_gates", "risk_management"]
    assert accepted.fillers[0].rows == [] and accepted.fillers[1].rows == gates.rows and len(accepted.fillers[2].risks) == 4
    assert declined == [Declined(item="filler engagement_cadence",
                                 reason=FILLER_ROWS_REASON.format(kind="cadence", err="rows.0.meeting: Field required")),
                        Declined(item="filler risk_management", reason=RISK_FIGURE_REASON.format(n=4))]
    five = four.model_copy(update={"risks": [RISK.model_copy(update={"risk": name}) for name in RISK_NAMES]})
    _, declined = accept(kit(fillers=[five]))
    assert declined == []


def test_accept_kit_declines_a_duplicate_filler_key() -> None:
    cadence = FillerSection(key="engagement_cadence", heading="x", text=" ".join(["cadence"] * 130))
    accepted, declined = accept(kit(fillers=[cadence, cadence]))
    assert len(accepted.fillers) == 1 and declined == [Declined(item="filler engagement_cadence", reason=DUPLICATE_FILLER_REASON)]


def test_collapse_keeps_the_leading_indent() -> None:
    """LC6: a nested list item keeps its indent; inner runs collapse and trailing spaces go."""
    assert _collapse("  - nested  item  \nnext   line ") == "  - nested item\nnext line"


SHAPES = {   # bid: (draft key, heading, the section as drafted, the kit's tightened text); every one was declined in rounds 3-4
    "nimbus-17": ("issues_you_face", ISS, NIMBUS_ISSUES, "Seven beta users were charged twice in September; manual refunds after "
                                                          "webhook retries will keep creating duplicate charges."),
    "spokehouse-25": ("issues_you_face", ISS, "Each cancellation brings a customer call and a refund, and the support queue grows every week.",
                      "Cancellations bring customer calls and refunds."),
    "saltmarsh-22": ("solutions_that_define_success", SOL, "Assess savings alongside the member discount, and keep the direct offer "
                                                           "simple for returning guests.", "Assess savings alongside member discounts."),
    "ironbridge-24": ("issues_you_face", ISS, "Raj's view that inconsistent discounting loses 4% to 6% of revenue remains a hypothesis "
                                             "that the pilot data must test.",
                      "Raj's view that inconsistent discounting loses 4% to 6% of revenue remains a hypothesis."),
}


@pytest.mark.parametrize("bid", sorted(SHAPES))
def test_commercial_licence_accepts_the_pool_shapes(bid) -> None:
    key, heading, original, tightened = SHAPES[bid]
    accepted, declined = accept_on({**DRAFT_RAW, key: original}, kit(tightened=[TightenedSection(section=heading, text=tightened, must_keep=[])]))
    assert declined == [] and [t.text for t in accepted.tightened] == [tightened]


def test_commercial_licence_keeps_a_current_future_cell_quoting_refunds() -> None:
    rows = [{"current": "Manual refunds after webhook retries", "future": "Refunds with your approval"},
            {"current": "Duplicate charges", "future": "Financial actions with your approval"},
            {"current": "Duplicate subscriptions", "future": "Subscriptions reconciled against Stripe"},
            {"current": "Beta users charged twice", "future": "Customer communications with your approval"}]
    quotes = ["Manual refunds after webhook retries will keep creating duplicate charges and duplicate subscriptions.", NIMBUS_SOLUTIONS]
    accepted, declined = accept_on(NIMBUS, kit(candidates=[ChartCandidate(section=ISS, kind="current_future", rows=rows, source_quotes=quotes)]))
    assert declined == [] and len(accepted.candidates) == 1


def test_commercial_licence_allows_an_actor_the_section_uses() -> None:
    """Nimbus Solutions: the refunds sentence itself says "We will reconcile ...", so "we" is licensed there."""
    line = PullLine(section=SOL, text="We will reconcile subscriptions; refunds require your approval.")
    accepted, declined = accept_on(NIMBUS, kit(pull_lines=[line]))
    assert declined == [] and accepted.pull_lines[0].text == line.text


@pytest.mark.parametrize("section,text,phrase", [
    (ISS, "Hoyack refunds the deposit if the pilot fails.", "refunds"),   # (b) words the section never states
    (ISS, "We will refund duplicate charges.", "refund"),                 # (c) "we" is in no refunds sentence of Issues
    (OV, "Discounted intake for Acme.", "discounted")])                   # (a) Overview never uses the family
def test_commercial_licence_declines(section, text, phrase) -> None:
    _, declined = accept_on(NIMBUS, kit(pull_lines=[PullLine(section=section, text=text), KEEP_ALIVE]))
    assert declined == [Declined(item=f"pull line {section}", reason=f"commercial phrase: {phrase}", excerpt=text)]


def test_filler_commercial_stays_strict() -> None:
    draft = {**DRAFT_RAW, "solutions_that_define_success": SHAPES["saltmarsh-22"][2]}
    filler = FillerSection(key="engagement_cadence", heading="x", text=" ".join(["cadence"] * 130) + " Member discounts stay with the hotel.")
    accepted, declined = accept_on(draft, kit(fillers=[filler], pull_lines=[KEEP_ALIVE]))
    assert accepted.fillers == [] and [(d.item, d.reason) for d in declined] == [("filler engagement_cadence", "commercial phrase: discounts")]


SALT = {**DRAFT_RAW, "overview_objectives": "The agency commissions cost $3.9 million a year and the build budget is $70,000.",
        "executive_summary": ("Agency commissions cost $3.9 million a year, and direct booking is the way to keep more of that money "
                              "with the hotels.")}


def test_rule_baseline_licenses_the_sections_own_dollars() -> None:
    keep = TightenedSection(section=EXEC, text="Agency commissions cost $3.9 million a year; direct booking keeps more of it.", must_keep=[])
    once = PullLine(section=EXEC, text="Commissions cost $3.9 million a year.")
    accepted, declined = accept_on(SALT, kit(tightened=[keep], pull_lines=[once]))
    assert declined == [] and len(accepted.tightened) == 1 and len(accepted.pull_lines) == 1


def test_rule_baseline_still_declines_new_and_repeated_dollars() -> None:
    added = TightenedSection(section=EXEC, text="Agency commissions cost $3.9 million a year; a $70,000 build keeps more of it.", must_keep=[])
    twice = PullLine(section=EXEC, text="Commissions cost $3.9 million a year, $3.9 million a year too many.")
    _, declined = accept_on(SALT, kit(tightened=[added], pull_lines=[twice, KEEP_ALIVE]))
    assert [(d.item, d.reason) for d in declined] == [
        (f"tightened {EXEC}", "Dollar amount $70,000 outside Pricing and the contract"),
        (f"pull line {EXEC}", "Dollar amount $3.9 million outside Pricing and the contract")]


def test_baseline_rule_hits_counts_occurrences() -> None:
    assert baseline_rule_hits(EXEC, "$3.9 million and $70,000", "Costs $3.9 million.") == ["Dollar amount $70,000 outside Pricing and the contract"]
    assert baseline_rule_hits(EXEC, "$3.9 million, $3.9 million", "Costs $3.9 million.") == ["Dollar amount $3.9 million outside Pricing and the contract"]
    assert baseline_rule_hits(EXEC, "Kickoff on TBD.", "") == ["Unfilled placeholder 'TBD'"]


NAMED_OV = ("Acme runs purchase-order intake by hand. Two coordinators move records from Access through to QuickBooks Online and "
            "spend 40 hours a week on it. The pilot gives Acme a reviewed intake queue in eight weeks.")


@pytest.mark.parametrize("lost,name", [
    ("Two coordinators move records to QuickBooks Online, 40 hours a week. The pilot gives Acme a reviewed intake queue in eight weeks.", "Access"),
    ("Two coordinators move records from Access, 40 hours a week. The pilot gives Acme a reviewed intake queue in eight weeks.", "QuickBooks")])
def test_accept_kit_drops_tightened_that_loses_a_name(lost, name) -> None:
    accepted, declined = accept_on({**DRAFT_RAW, "overview_objectives": NAMED_OV},
                                   kit(tightened=[TightenedSection(section=OV, text=lost, must_keep=[KEEP])], pull_lines=[KEEP_ALIVE]))
    assert accepted.tightened == [] and declined == [Declined(item=f"tightened {OV}", reason=f"drops a figure or name: {name}")]


def test_accept_kit_tightened_may_drop_generic_terms_and_dates() -> None:
    """§3.5 item 4: API, ERP, PDFs, weekday and month heads ("Saturday-night") are not names."""
    erp = "Two coordinators retype supplier PDFs, 40 hours a week. The pilot gives Acme a reviewed intake queue in eight weeks."
    accepted, declined = accept(kit(tightened=[TightenedSection(section=OV, text=erp, must_keep=[KEEP])]))
    assert declined == [] and accepted.tightened[0].text == erp
    issues = ("Bookings fail after the API connection drops. A Saturday-night outage stayed unnoticed until Monday morning. "
              "Guests then call the front desk.")
    shorter = "Bookings fail after the connection drops; an outage stayed unnoticed until morning. Guests then call the front desk."
    accepted, declined = accept_on({**DRAFT_RAW, "issues_you_face": issues}, kit(tightened=[TightenedSection(section=ISS, text=shorter, must_keep=[])]))
    assert declined == [] and accepted.tightened[0].text == shorter


POLAR_OV = ("Acme approves every posting today. Hoyack does not post any invoice to QuickBooks without Acme approval. "
            "The pilot runs for eight weeks.")


def test_tightened_that_flips_a_condition_is_declined() -> None:
    """LC1 (e): the probe that turned "does not post ... without Acme approval" into "posts ... without Acme approval"."""
    source = "Hoyack does not post any invoice to QuickBooks without Acme approval."
    flipped = "Acme approves every posting today. Hoyack posts invoices to QuickBooks without Acme approval. The pilot runs for eight weeks."
    kept = "Acme approves every posting. Hoyack does not post invoices to QuickBooks without Acme approval. The pilot runs for eight weeks."
    draft = {**DRAFT_RAW, "overview_objectives": POLAR_OV}
    accepted, declined = accept_on(draft, kit(tightened=[TightenedSection(section=OV, text=flipped, must_keep=[])], pull_lines=[KEEP_ALIVE]))
    assert accepted.tightened == [] and declined == [Declined(item=f"tightened {OV}", reason=CONDITION_REASON.format(sentence60=source[:60]))]
    accepted, declined = accept_on(draft, kit(tightened=[TightenedSection(section=OV, text=kept, must_keep=[])]))
    assert declined == [] and accepted.tightened[0].text == kept


def test_pull_line_that_restates_a_sentence_is_declined() -> None:
    """Bid 23 p. 10: content-word Jaccard 8/13 = 0.615 with the section's sentence; the paraphrase scores 3/13."""
    draft = {**DRAFT_RAW, "solutions_that_define_success": ("Make the files easier to work with and harder to lose, without introducing a "
                                                            "custom system. Every record stays in the archive the team already uses.")}
    repeat = PullLine(section=SOL, text="Make project files easier to use and harder to lose without adding a custom system.")
    accepted, declined = accept_on(draft, kit(pull_lines=[repeat, KEEP_ALIVE.model_copy(update={"section": OV})]))
    assert declined == [Declined(item=f"pull line {SOL}", reason=RESTATES_REASON)]
    paraphrase = PullLine(section=SOL, text="Every file stays findable without a new system.")
    accepted, declined = accept_on(draft, kit(pull_lines=[paraphrase]))
    assert declined == [] and accepted.pull_lines[0].text == paraphrase.text


@pytest.mark.parametrize("text,kept", [("As Raj put it, discounting loses revenue.", False), ("Raj notes that discounting loses revenue.", False),
                                       ("Raj says discounting loses revenue.", False), ("The notes stay with every build.", True)])
def test_pull_line_attribution_patterns(text, kept) -> None:
    accepted, declined = accept(kit(pull_lines=[PullLine(section=ISS, text=text), KEEP_ALIVE]))
    assert (len(accepted.pull_lines) == 2) is kept
    if not kept:
        assert declined == [Declined(item=f"pull line {ISS}", reason="attributed quotation")]


def test_money_plain_backs_a_dollar_figure() -> None:
    """LC3: a "$" figure stands on a plain corpus number only when that number is money-shaped."""
    for corpus in ("55,000 USD", "a 55,000 budget", "The budget is 55,000 in USD.", "USD budget: 55000"):
        assert _Figures(figures, corpus).missing(["$55,000"]) is None, corpus
    assert _Figures(figures, "The pilot takes 70 hours.").missing(["$70"]) == "$70"


@pytest.mark.parametrize("corpus,stated", [
    ("70, in USD", True),
    ("USD pilot budget: 70", True),
    ("USD budget for pilot: 70", False),
    ("70 is the pilot budget in USD", False),
    ("70 hours; the budget is 170 USD", False),
    ("70 hours; the budget is 1,070 USD", False),
    ("70 hours; the budget is 70.5 USD", False),
    ("70 hours; the budget is 70k USD", False),
    ("70 hours; the budget is 70K USD", False),
    ("70 hours; the budget is 70M USD", False),
    ("70 hours; the budget is 70mm USD", False),
    ("70 hours; the budget is 70bn USD", False),
    ("70 hours; the budget is 70 k USD", False),
    ("70 hours; the budget is 70 thousand USD", False),
    ("70 hours; the budget is 70 million USD", False),
    ("70 hours; the budget is 70 billion USD", False),
])
def test_money_plain_currency_context_has_three_token_and_number_boundaries(corpus, stated) -> None:
    assert (_Figures(figures, corpus).missing(["$70"]) is None) is stated


def test_licensed_commercial_sentence_still_checks_new_figures() -> None:
    original = "The pilot refunds 4% to 6% of requests while the queue records each reviewed duplicate charge carefully."
    text = "The pilot refunds 4% to 6% and 99% of requests."
    accepted, declined = accept_on({**DRAFT_RAW, "issues_you_face": original},
                                   kit(tightened=[TightenedSection(section=ISS, text=text, must_keep=[])], pull_lines=[KEEP_ALIVE]))
    assert accepted.tightened == [] and len(declined) == 1
    assert declined[0].item == f"tightened {ISS}"
    assert declined[0].reason.startswith("new figure: 99")


@pytest.mark.parametrize("field", ["text", "must_keep"])
def test_upwork_safe_declines_tightened_contacts_through_accept_kit(field):
    tightened = TightenedSection(section=OV, text=TIGHT_OK, must_keep=[KEEP])
    tightened = tightened.model_copy(update={field: TIGHT_OK + " Mail brandon@hoyack.com." if field == "text" else [KEEP, "Mail brandon@hoyack.com."]})
    accepted, declined = accept(kit(tightened=[tightened], pull_lines=[KEEP_ALIVE]), upwork_safe=True)
    assert accepted.tightened == []
    assert declined == [Declined(item=f"tightened {OV}", reason=UPWORK_CONTACT_REASON)]


@pytest.mark.parametrize("path", ["candidate", "filler"])
def test_upwork_safe_contact_rejection_precedes_other_item_rules(path):
    if path == "candidate":
        parts = {"candidates": [ChartCandidate(section=SOL, kind="current_future", rows=[{"current": "brandon@hoyack.com", "future": "Queue"}])]}
        item = f"candidate current_future ({SOL})"
    else:
        parts = {"fillers": [FillerSection(key="risk_management", heading="How we manage risk", text="Mail brandon@hoyack.com")]}
        item = "filler risk_management"
    accepted, declined = accept(kit(**parts, pull_lines=[KEEP_ALIVE]), upwork_safe=True)
    assert not accepted.candidates and not accepted.fillers
    assert declined == [Declined(item=item, reason=UPWORK_CONTACT_REASON)]
