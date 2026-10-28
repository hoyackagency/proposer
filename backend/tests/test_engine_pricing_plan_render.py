"""Plan summaries, notes and target facts in client text and the writer facts (WS6 spec A2, A3)."""

from datetime import date
from decimal import Decimal

import pytest
from sqlmodel import Session

import app.core.db as db

from app.services import engine_pricing
from app.services import engine_pricing_render as render
from tests.engine_run_fixtures import LMI_SHAPED_PLAN, SYNTHETIC_PLAN, offer_view

NOTE = "Paid before the build starts."
FIRST_NOTE, LAST_NOTE = LMI_SHAPED_PLAN[0]["note"], LMI_SHAPED_PLAN[2]["note"]
GOV_COLUMNS = ["id", "scope", "qty", "unit", "amount", "type", "notes"]
PROMPT_INTRO = ("For each milestone below, write one or two plain sentences describing the work it delivers to the client. "
                "Do not mention prices, hours, rates or dates. Use the milestone ids exactly.")
CONDITION_SENTENCE = "Each milestone's condition is printed after your sentences; keep your text consistent with it but do not repeat it."


def planned(**capacity):
    return offer_view(row_id="R1@30", milestone_plan=SYNTHETIC_PLAN, **capacity)


def lmi_shaped(**capacity):
    return offer_view(row_id="R1@30", milestone_plan=LMI_SHAPED_PLAN, **capacity)


def prompt_for(monkeypatch, view) -> str:
    import app.services.gov_writer_service as gov

    seen = {}

    def fake(prompt, model, request, *, role, **_):
        assert role == "writer"  # engine.milestones is the writer role's step (WS18)
        seen["prompt"] = prompt
        return engine_pricing.MilestoneScopes(items=[])

    monkeypatch.setattr(gov, "_call_json", fake)
    with Session(db.engine) as session:
        engine_pricing.describe_milestones(view, None, session=session)
    return seen["prompt"]


def test_milestone_summary_reads_the_plan_parts() -> None:
    m1, m2, m3 = planned().milestones
    assert render.milestone_summary(m1) == "Discovery and design: planning, specification and design of 5 requirements"
    assert render.milestone_summary(m2) == "build, testing and implementation of Accounts; Ordering; Catalog"
    assert render.milestone_summary(m3) == "build, testing and implementation of Administration; Payments"
    assert render.milestone_summary(offer_view(row_id="R1@30").milestones[0]) == "Accounts; Ordering"


def test_the_note_is_always_appended_to_the_scope() -> None:
    view = planned()
    table = render.milestone_table(view, {})
    assert f"| M1 | Discovery and design: planning, specification and design of 5 requirements. {NOTE} |" in table
    assert f"| M1 | Plans every workflow. {NOTE} |" in render.milestone_table(view, {"M1": "Plans every workflow."})
    assert f"| M1 | Plans every workflow. {NOTE} |" in render.milestone_table(view, {"M1": "Plans every workflow"})
    rows = render.gov_rows(view, {}, ["id", "scope", "qty", "unit", "amount", "type", "notes"])
    assert rows[0]["scope"].endswith(NOTE) and not rows[1]["scope"].endswith(NOTE)


def test_facts_name_the_label_parts_and_note() -> None:
    view = planned()
    facts = render.facts_block(view, "")
    amount = f"${Decimal(view.row['milestone_amounts']['M1']):,.2f}"
    assert (f"  - M1 — Discovery and design (483.7 hours, {amount}): planning, specification and design only for: "
            f"Accounts; Ordering; Catalog; Administration; Payments. {NOTE}") in facts
    assert "  - M2 (572.3 hours, " in facts


def test_key_dates_state_each_verdict() -> None:
    assert render.key_dates(offer_view(row_id="R1@30", target_date=date(2027, 3, 1))).splitlines()[-3:] == [
        "| Target date | March 1, 2027 (not achievable at any team size) |",
        "| Longest dependency chain ends | about May 17, 2027 |",
        "| Done by the target date | about 35% of the priced scope |",
    ]
    assert render.key_dates(offer_view(row_id="R1@30", resources_max=1, target_date=date(2027, 6, 30))).splitlines()[-2:] == [
        "| Target date | June 30, 2027 (not met by any team size offered) |",
        "| Done by the target date | about 71% of the priced scope |",
    ]
    assert render.key_dates(offer_view(row_id="R1@30", target_date=date(2027, 6, 30))).splitlines()[-2:] == [
        "| Target date | June 30, 2027 (not met at this team size) |",
        "| Done by the target date | about 71% of the priced scope |",
    ]
    assert render.key_dates(offer_view(row_id="R2@30", target_date=date(2027, 6, 30))).splitlines()[-1] == (
        "| Target date | June 30, 2027 (met) |")


def test_target_facts_for_the_writer() -> None:
    view = offer_view(row_id="R1@30", target_date=date(2027, 3, 1))
    end = render.day(view.row["end_date"])
    assert render.target_fact(view) == (
        "- A finish by March 1, 2027 is not achievable at any team size: the longest dependency chain alone runs to about "
        f"May 17, 2027. At this team size about 35% of the priced scope is done by March 1, 2027; estimated completion {end}.")
    assert render.target_fact(view) in render.facts_block(view, "")
    assert render.target_fact(offer_view(row_id="R2@30", target_date=date(2027, 6, 30))) == (
        "- The target date June 30, 2027 is met at this team size.")
    assert render.target_fact(offer_view(row_id="R1@30", resources_max=1, target_date=date(2027, 6, 30))).startswith(
        "- No team size offered finishes by June 30, 2027; at this team size about 71% of the priced scope is done by then;")
    assert render.target_fact(offer_view(row_id="R1@30", target_date=date(2027, 6, 30))).startswith(
        "- This team size finishes after June 30, 2027, with about 71% of the priced scope done by then;")
    assert render.target_fact(offer_view(row_id="R1@30")) is None


def test_old_views_render_exactly_as_before() -> None:
    view = offer_view(row_id="R1@30", target_date=date(2027, 3, 1))
    old = view.model_copy(update={"target": None, "row": {k: v for k, v in view.row.items() if k != "done_by_target_pct"}})
    dates = render.key_dates(old)
    assert dates.splitlines()[-1] == "| Target date | March 1, 2027 (not met at this team size) |"
    assert "dependency chain" not in dates and "Done by" not in dates
    assert render.target_fact(old) is None and "not achievable" not in render.facts_block(old, "")
    plain = offer_view(row_id="R1@30")
    assert render.milestone_table(plain, {}).splitlines()[2] == f"| M1 | Accounts; Ordering | {render.hours(plain.milestones[0]['hours'])} | " \
        f"{render.money(plain.row['milestone_amounts']['M1'])} |"


def test_describe_milestones_prompt_gives_label_parts_and_condition(monkeypatch, db_session) -> None:
    import app.services.gov_writer_service as gov

    seen = {}

    def fake(prompt, model, request, *, role, **_):
        assert role == "writer"  # engine.milestones is the writer role's step (WS18)
        seen["prompt"] = prompt
        return engine_pricing.MilestoneScopes(items=[])

    monkeypatch.setattr(gov, "_call_json", fake)
    engine_pricing.describe_milestones(planned(), None, session=db_session)
    assert ("- M1 (Discovery and design): planning, specification and design only for: Accounts; Ordering; Catalog; "
            f"Administration; Payments. Condition: {NOTE}") in seen["prompt"]
    assert "- M2: build, testing and implementation only for: Accounts; Ordering; Catalog" in seen["prompt"]
    engine_pricing.describe_milestones(offer_view(row_id="R1@30"), None, session=db_session)
    assert "- M1: Accounts; Ordering" in seen["prompt"]


# --- F1: the owner's condition prints once ---


@pytest.mark.parametrize("text", [
    f"Plans every workflow. {NOTE}",
    "Plans every workflow. paid BEFORE the build starts.",
    "Plans every workflow. Paid  before\nthe build   starts.",
    "Plans every workflow. Paid before the build starts",
    "Paid before the build starts, as agreed, and the planning follows.",
])
def test_a_note_the_text_already_carries_is_not_printed_again(text) -> None:
    assert render._with_note(text, {"note": NOTE}) == text


def test_a_note_the_text_lacks_is_appended_as_its_own_sentence() -> None:
    assert render._with_note("Plans the work", {"note": NOTE}) == f"Plans the work. {NOTE}"
    assert render._with_note("Plans the work.  ", {"note": NOTE}) == f"Plans the work. {NOTE}"
    assert render._with_note("Is it ready?", {"note": NOTE}) == f"Is it ready? {NOTE}"
    assert render._with_note("Plans the work ", {"note": None}) == "Plans the work "
    assert render._with_note("Plans the work ", {}) == "Plans the work "


def test_a_scope_that_restates_the_condition_prints_it_once_in_every_client_cell() -> None:
    view = lmi_shaped()
    loose = LAST_NOTE.lower().rstrip(".")  # the writer's own casing, without the closing full stop
    scope = {"M1": f"Plans payments and every workflow. {FIRST_NOTE}", "M3": f"Builds administration. {loose}"}
    table = render.milestone_table(view, scope)
    assert f"| M1 | {scope['M1']} |" in table and f"| M3 | {scope['M3']} |" in table
    rows = render.gov_rows(view, scope, GOV_COLUMNS)
    assert (rows[0]["scope"], rows[2]["scope"]) == (scope["M1"], scope["M3"])
    for text in (table, render.contract_fees(view, scope, "Terms."), render.standard_pricing(view, scope, "Terms.")):
        assert text.count(FIRST_NOTE) == 1 and text.lower().count(loose) == 1


def test_a_scope_without_the_condition_gets_it_once_as_its_own_sentence() -> None:
    view = lmi_shaped()
    scope = {"M1": "Plans payments and every workflow", "M3": "Builds administration."}
    table = render.milestone_table(view, scope)
    assert f"| M1 | Plans payments and every workflow. {FIRST_NOTE} |" in table
    assert f"| M3 | Builds administration. {LAST_NOTE} |" in table
    rows = render.gov_rows(view, scope, GOV_COLUMNS)
    assert (rows[0]["scope"], rows[2]["scope"]) == (f"Plans payments and every workflow. {FIRST_NOTE}", f"Builds administration. {LAST_NOTE}")
    assert table.count(FIRST_NOTE) == 1 and table.count(LAST_NOTE) == 1


def test_the_prompt_line_ends_the_parts_before_the_condition(monkeypatch) -> None:
    view = lmi_shaped()
    assert engine_pricing.describe_line(view.milestones[0]) == (
        "- M1 (Planning and feasibility): all work for: Payments | planning, specification and design only for: "
        f"Accounts; Ordering; Catalog. Condition: {FIRST_NOTE}")
    ends_in_a_stop = {"id": "M1", "r_ids": ["R-001"], "titles": ["Accounts."], "parts": [{"activities": "all", "r_ids": ["R-001"]}],
                      "note": "Paid first."}
    assert engine_pricing.describe_line(ends_in_a_stop) == "- M1: all work for: Accounts. Condition: Paid first."
    prompt = prompt_for(monkeypatch, view)
    assert ("- M1 (Planning and feasibility): all work for: Payments | planning, specification and design only for: "
            f"Accounts; Ordering; Catalog. Condition: {FIRST_NOTE}\n") in prompt
    assert "- M2: build, testing and implementation only for: Accounts; Ordering; Catalog\n" in prompt
    assert f"- M3 (Production): all work for: Administration. Condition: {LAST_NOTE}" in prompt


def test_the_prompt_says_the_condition_is_printed_after_the_writers_sentences(monkeypatch) -> None:
    for view in (planned(), lmi_shaped()):
        prompt = prompt_for(monkeypatch, view)
        lines = "\n".join(engine_pricing.describe_line(m) for m in view.milestones)
        assert prompt == f"{PROMPT_INTRO} {CONDITION_SENTENCE}\n{lines}"
    one_note = [{k: v for k, v in entry.items() if k != "note"} for entry in LMI_SHAPED_PLAN]
    one_note[2]["note"] = LAST_NOTE
    assert CONDITION_SENTENCE in prompt_for(monkeypatch, offer_view(row_id="R1@30", milestone_plan=one_note))


def test_without_a_note_the_prompt_is_exactly_what_it_was(monkeypatch) -> None:
    plain = offer_view(row_id="R1@30")
    assert prompt_for(monkeypatch, plain) == PROMPT_INTRO + "\n- M1: Accounts; Ordering\n- M2: Catalog; Administration\n- M3: Payments"
    no_notes = [{k: v for k, v in entry.items() if k != "note"} for entry in LMI_SHAPED_PLAN]
    view = offer_view(row_id="R1@30", milestone_plan=no_notes)
    lines = "\n".join(engine_pricing.describe_line(m) for m in view.milestones)
    assert prompt_for(monkeypatch, view) == f"{PROMPT_INTRO}\n{lines}" and "Condition" not in lines


# --- F2: the writer facts name every requirement, in the wording of the prompt ---


def facts_head(view, m, label="") -> str:
    return f"  - {m['id']}{label} ({render.hours(m['hours'])} hours, {render.money(view.row['milestone_amounts'][m['id']])}): "


def test_facts_name_every_requirement_of_every_part() -> None:
    view = lmi_shaped()
    lines = render.facts_block(view, "").splitlines()
    first, rule, last = view.milestones
    assert (facts_head(view, first, " — Planning and feasibility") + "all work for: Payments | planning, specification and design "
            f"only for: Accounts; Ordering; Catalog. {FIRST_NOTE}") in lines
    assert facts_head(view, rule) + "build, testing and implementation only for: Accounts; Ordering; Catalog" in lines
    assert facts_head(view, last, " — Production") + f"all work for: Administration. {LAST_NOTE}" in lines


def test_facts_do_not_cut_a_long_part_to_a_count_but_client_cells_do() -> None:
    view = offer_view(row_id="R1@30")
    r_ids = ["R-001", "R-002", "R-003", "R-004", "R-005"]
    long = {**view.milestones[0], "r_ids": r_ids, "titles": ["Accounts", "Ordering", "Catalog", "Administration", "Payments"],
            "parts": [{"activities": "all", "r_ids": r_ids}], "label": None, "note": None}
    changed = view.model_copy(update={"milestones": [long, *view.milestones[1:]]})
    lines = render.facts_block(changed, "").splitlines()
    assert facts_head(changed, long) + "all work for: Accounts; Ordering; Catalog; Administration; Payments" in lines
    assert not [line for line in lines if "5 requirements" in line]
    assert "| M1 | 5 requirements (all work) |" in render.milestone_table(changed, {})
    assert render.gov_rows(changed, {}, GOV_COLUMNS)[0]["scope"] == "5 requirements (all work)"


def test_the_prompt_and_the_facts_share_one_parts_wording() -> None:
    for view in (planned(), lmi_shaped()):
        facts = render.facts_block(view, "")
        for m in view.milestones:
            assert render.parts_detail(m) in engine_pricing.describe_line(m) and render.parts_detail(m) in facts
    plain = offer_view(row_id="R1@30")
    assert [render.parts_detail(m) for m in plain.milestones] == ["; ".join(m["titles"]) for m in plain.milestones]


def test_a_milestone_without_parts_keeps_its_facts_line() -> None:
    view = offer_view(row_id="R1@30")
    lines = render.facts_block(view, "").splitlines()
    assert all(facts_head(view, m) + "; ".join(m["titles"]) in lines for m in view.milestones)
    assert facts_head(view, view.milestones[0]) + "Accounts; Ordering" in lines


# --- F5: a plan milestone's fallback cell starts with a capital ---


def test_a_plan_milestones_fallback_cell_starts_with_a_capital() -> None:
    view = lmi_shaped()
    rule = "Build, testing and implementation of Accounts; Ordering; Catalog"
    assert render.milestone_summary(view.milestones[1]) == "build, testing and implementation of Accounts; Ordering; Catalog"
    for table in (render.milestone_table(view, {}), render.milestone_table(view, {"M2": "  ", "M9": "ignored"}),
                  render.contract_fees(view, {}, "Terms."), render.standard_pricing(view, {}, "Terms.")):
        assert f"| M2 | {rule} |" in table
    assert render.gov_rows(view, {}, GOV_COLUMNS)[1]["scope"] == rule
    table = render.milestone_table(view, {})
    assert ("| M1 | Planning and feasibility: Payments; planning, specification and design of Accounts; Ordering; Catalog. "
            f"{FIRST_NOTE} |") in table
    assert f"| M3 | Production: Administration. {LAST_NOTE} |" in table
    lower_label = {**view.milestones[1], "label": "hand-off"}
    assert render._scope(view, {}, lower_label) == "Hand-off: build, testing and implementation of Accounts; Ordering; Catalog"


def test_a_writers_scope_keeps_its_own_first_letter() -> None:
    assert "| M2 | builds the ordering flow. |" in render.milestone_table(lmi_shaped(), {"M2": "builds the ordering flow."})
    assert render.gov_rows(lmi_shaped(), {"M2": " builds it "}, GOV_COLUMNS)[1]["scope"] == "builds it"


def test_a_cell_without_a_plan_keeps_a_lower_case_title() -> None:
    view = offer_view(row_id="R1@30")
    lowered = view.model_copy(update={"milestones": [{**view.milestones[0], "titles": ["accounts", "Ordering"]}, *view.milestones[1:]]})
    assert render.milestone_table(lowered, {}).splitlines()[2].startswith("| M1 | accounts; Ordering | ")
    assert render.gov_rows(lowered, {}, GOV_COLUMNS)[0]["scope"] == "accounts; Ordering"
    assert render.contract_fees(lowered, {}, "Terms.").splitlines()[2].startswith("| M1 | accounts; Ordering | ")


# --- F3: the "all" parts an LMI-shaped plan renders (WS6 final review) ---


def test_the_pipeline_marks_whole_requirement_parts_all() -> None:
    first, rule, last = lmi_shaped().milestones
    assert first["parts"] == [{"activities": "all", "r_ids": ["R-005"]},
                              {"activities": "plan+specify+design", "r_ids": ["R-001", "R-002", "R-003"]}]
    assert rule["parts"] == [{"activities": "build+test+implement", "r_ids": ["R-001", "R-002", "R-003"]}]
    assert last["parts"] == [{"activities": "all", "r_ids": ["R-004"]}]
    assert [(m["label"], m["note"]) for m in (first, rule, last)] == [
        ("Planning and feasibility", FIRST_NOTE), (None, None), ("Production", LAST_NOTE)]


def test_a_summary_joins_an_all_part_to_the_partial_part() -> None:
    first, rule, last = lmi_shaped().milestones
    assert render.parts_text(first) == "Payments; planning, specification and design of Accounts; Ordering; Catalog"
    assert render.milestone_summary(first) == (
        "Planning and feasibility: Payments; planning, specification and design of Accounts; Ordering; Catalog")
    assert render.milestone_summary(last) == "Production: Administration"


def test_an_all_part_with_more_than_three_requirements_is_counted() -> None:
    r_ids, names = ["R-001", "R-002", "R-003", "R-004"], ["Accounts", "Ordering", "Catalog", "Administration"]

    def milestone(count: int, **more) -> dict:
        return {"id": "M1", "r_ids": r_ids[:count], "titles": names[:count], "hours": "10.0", "label": None, "note": None,
                "parts": [{"activities": "all", "r_ids": r_ids[:count]}], **more}

    assert render.parts_text(milestone(3)) == "Accounts; Ordering; Catalog"
    assert render.parts_text(milestone(4)) == "4 requirements (all work)"
    assert render.milestone_summary(milestone(4, label="Everything")) == "Everything: 4 requirements (all work)"
    mixed = milestone(4, parts=[{"activities": "all", "r_ids": r_ids}, {"activities": "build+test", "r_ids": ["R-001"]}])
    assert render.parts_text(mixed) == "4 requirements (all work); build and testing of Accounts"
    assert render.parts_detail(mixed) == "all work for: Accounts; Ordering; Catalog; Administration | build and testing only for: Accounts"


@pytest.mark.parametrize("text, note, expected", [("Adds an optional reporting module", "Optional.", "Adds an optional reporting module. Optional."),
                                                  ("Includes a fixed fee component", "Fixed fee.", "Includes a fixed fee component. Fixed fee.")])
def test_a_short_note_inside_other_words_is_still_appended(text, note, expected) -> None:
    assert render._with_note(text, {"note": note}) == expected
