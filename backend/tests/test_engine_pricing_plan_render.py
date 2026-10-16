"""Plan summaries, notes and target facts in client text and the writer facts (WS6 spec A2, A3)."""

from datetime import date
from decimal import Decimal

from app.services import engine_pricing
from app.services import engine_pricing_render as render
from tests.engine_run_fixtures import SYNTHETIC_PLAN, offer_view

NOTE = "Paid before the build starts."


def planned(**capacity):
    return offer_view(row_id="R1@30", milestone_plan=SYNTHETIC_PLAN, **capacity)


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
    assert (f"  - M1 — Discovery and design (483.7 hours, {amount}): planning, specification and design of 5 requirements. "
            f"{NOTE}") in facts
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


def test_describe_milestones_prompt_gives_label_parts_and_condition(monkeypatch) -> None:
    import app.services.gov_writer_service as gov

    seen = {}

    def fake(prompt, model, request):
        seen["prompt"] = prompt
        return engine_pricing.MilestoneScopes(items=[])

    monkeypatch.setattr(gov, "_call_json", fake)
    engine_pricing.describe_milestones(planned(), None)
    assert ("- M1 (Discovery and design): planning, specification and design only for: Accounts; Ordering; Catalog; "
            f"Administration; Payments Condition: {NOTE}") in seen["prompt"]
    assert "- M2: build, testing and implementation only for: Accounts; Ordering; Catalog" in seen["prompt"]
    engine_pricing.describe_milestones(offer_view(row_id="R1@30"), None)
    assert "- M1: Accounts; Ordering" in seen["prompt"]
