"""The nine kinds of work: the file loads, every example can be saved, and a broken file is refused."""

import json
import re
from copy import deepcopy

import pytest
import yaml

from app.services.industries import content
from app.services.planning_documents.templates import READY_MADE
from app.services.setup_fill.diff import own_yes

DATA = yaml.safe_load(content.CONTENT_FILE.read_text(encoding="utf-8"))


def entry(data, key="mssp"):
    return next(item for item in data["industries"] if item["key"] == key)


def test_all_nine_load_in_the_owners_order():
    assert tuple(content.INDUSTRIES) == content.KEYS and len(content.KEYS) == 9
    assert [READY_MADE[key].name for key in content.KEYS] == [
        "Software development", "Managed IT services (MSP)", "Managed security services (MSSP)",
        "IT consulting and systems integration", "Cloud and DevOps", "AI automation", "Data engineering", "ERP and CRM",
        "Business consulting"]
    assert [key for key, item in content.INDUSTRIES.items() if not item.technical] == ["consulting"]


def test_every_example_can_be_saved_and_makes_nothing_by_itself():
    keys = set()
    for key, industry in content.INDUSTRIES.items():
        for starter in industry.starters:
            service = content.service_of(starter, industry, READY_MADE[key])
            planning = service.profile.planning
            assert planning.enabled and planning.generate == "off" and planning.document_profile == key
            assert json.loads(service.default_deliverables_json) == list(starter.deliverables)
            assert ("jira_plan" in planning.kinds) or planning.methodology != "story_points"
            assert "default_billing_rate" not in service.model_fields_set  # the workspace's rate applies
            keys.add(service.profile.key)
    assert len(keys) == sum(len(industry.starters) for industry in content.INDUSTRIES.values()) == 36


def test_no_two_kinds_of_work_read_the_same():
    notes = [re.split(r"(?<=[.])\s", industry.note) for industry in content.INDUSTRIES.values()]
    for i, one in enumerate(notes):
        for other in notes[i + 1:]:
            assert len(set(one) & set(other)) <= 1
    asked = [{q.key for q in industry.questions} | {d.key for d in industry.drivers}
             for industry in content.INDUSTRIES.values()]
    assert all(one != other and len(one & other) < 6 for i, one in enumerate(asked) for other in asked[i + 1:])


def test_nobody_is_told_to_enter_a_zero():
    texts = [text for industry in content.INDUSTRIES.values()
             for text in (industry.setup.services, industry.setup.facts, industry.choose_when)]
    assert not [text for text in texts if re.search(r"(?<![\d.,])0(?![\d.,])", text)]


def test_an_example_fact_is_no_promise_that_waits_for_a_yes_of_its_own():
    for key, industry in content.INDUSTRIES.items():
        for fact in re.split(r"(?<=[.])\s", industry.setup.facts):
            assert not own_yes("facts.facts", "facts.facts[0]", fact), (key, fact)


def test_a_one_time_job_lists_no_paper_for_monthly_clients_and_no_fixed_stages():
    for key, industry in content.INDUSTRIES.items():
        plan = next(doc for doc in READY_MADE[key].documents if doc.kind == "delivery_plan") if key != "software_development" else None
        if key in ("msp", "mssp"):
            assert [s.name for s in industry.starters if "delivery_plan" in s.documents and s.charge != "monthly"] == (
                ["IT onboarding"] if key == "msp" else [])
        elif plan and key != "consulting":
            assert plan.guidance.startswith("Use only the stages that are part of this job")


def test_american_spelling():
    assert not re.search("licence|organis|colour|programme", json.dumps(DATA, default=str), re.IGNORECASE)


def first(data):
    return entry(data)["starters"][0]


def monthly(data):
    return entry(data)["starters"][3]


REFUSED = {
    "a field nobody knows": (lambda d: entry(d).update(contract_kinds=["msa"]), "Extra inputs"),
    "a figure in a note": (lambda d: entry(d).update(note=entry(d)["note"] + " We keep 99.9% uptime."), "no number"),
    "money in an example": (lambda d: first(d).update(description="A review of the client's security for $500."), "no number"),
    "layout words in a note": (lambda d: entry(d).update(note=entry(d)["note"] + " Use short headings."), "not how to lay it out"),
    "a note that is too long": (lambda d: entry(d).update(note=entry(d)["note"] * 2), "at most 900"),
    "a note that is too short": (lambda d: entry(d).update(note="Say what is watched."), "200 to 900"),
    "an internal name": (lambda d: first(d).update(description="Uses assessment_scope to review the client."), "'_' is not allowed"),
    "a promise word": (lambda d: first(d).update(description="A certified review of the client's security."), "is not allowed"),
    "industry standard": (lambda d: entry(d)["own_checks"].__setitem__(0, "Does it meet the industry standard?"), "is not allowed"),
    "a check that asks nothing": (lambda d: entry(d)["own_checks"].__setitem__(0, "Say who acts."), "one question"),
    "an unknown quantity": (lambda d: entry(d)["drivers"][5].update(key="servers"), "unknown quantity servers"),
    "a quantity twice": (lambda d: entry(d)["drivers"][5].update(key="endpoints"), "listed twice"),
    "a condition on an unknown answer": (
        lambda d: entry(d)["drivers"][1].update(only_if={"who_monitors": ["nobody"]}), "unknown answer"),
    "an unknown check": (lambda d: entry(d)["checks"].__setitem__(0, "nope"), "unknown check"),
    "an unknown fact": (lambda d: entry(d)["facts"].__setitem__(0, "nope"), "unknown fact"),
    "too many needed": (lambda d: [item.update(needed=True) for item in entry(d)["questions"] + entry(d)["drivers"]], "use 2 to 5"),
    "other words for the same question": (
        lambda d: entry(d, "it_integration")["questions"][1].update(ask="How long may it be down?"), "other words"),
    "too many monthly examples": (
        lambda d: [s.update(charge="monthly", items=[{"name": "Fee", "billing": "monthly"}]) for s in entry(d)["starters"][:3]],
        "must not be monthly"),
    "a monthly example without an item": (lambda d: monthly(d).update(items=[]), "repeating item"),
    "an item on a fixed price": (lambda d: first(d).update(items=[{"name": "Fee", "billing": "monthly"}]), "only a monthly one"),
    "a price": (lambda d: monthly(d)["items"][0].update(unit_price=12), "Extra inputs"),
    "a price per something else": (lambda d: monthly(d)["items"][0].update(per="users"), "not one of its quantities"),
    "a document that is not in the template": (lambda d: first(d).update(documents=["brd"]), "not in the planning template"),
    "service levels": (lambda d: monthly(d).update(documents=["service_levels"]), "own facts"),
    "story points without the work plan": (lambda d: first(d).update(suggested_method="story_points"), "would not save it"),
    "an unknown method": (lambda d: entry(d).update(suggested_method="monte_carlo"), "Input should be"),
    "the same name twice": (lambda d: first(d).update(name="IT assessment"), "same name as in msp"),
    "a kind of work we do not have": (lambda d: entry(d).update(key="agency"), "once each and in this order"),
    "a kind of work that is missing": (lambda d: d["industries"].pop(), "once each and in this order"),
    "a technical business consultant": (lambda d: entry(d, "consulting").update(technical=True), "not technical"),
    "a services example without a rate": (
        lambda d: entry(d)["setup"].update(services="Security reviews for small firms."), "hourly rate"),
    "a quantity nobody uses": (
        lambda d: d["shared"]["drivers"].update(cars={"label": "Cars", "unit": "car", "ask": "How many cars are there?"}),
        "nobody uses: cars"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_a_broken_file_is_refused(case):
    change, reason = REFUSED[case]
    data = deepcopy(DATA)
    change(data)
    with pytest.raises(ValueError, match=re.escape(reason)):
        content.parse_content(data)
