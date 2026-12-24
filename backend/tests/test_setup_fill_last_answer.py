# ruff: noqa: F811 -- pytest fixtures
"""After a no to a file nothing that only this file said is active, whatever else was answered before or after it
(17-23-RECHECK2.md, T8). What setup has saved in the end depends on the last answer for each file, never on the order."""
import json
import sqlite3

import pytest
from sqlmodel import select

from app.models import Campaign
from app.services import offerings, settings_store
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import accept, enabled, fields, past, reader, stored  # noqa: F401
from tests.test_setup_fill_extractor import quote
from tests.test_setup_fill_onecard import LEAFLET, LIST, answer, described, read, review, settings, skip

OURS = {"website": "https://acme.com", "address_lines": ["12 Dock Road", "Salem"]}
HEAD = "Acme\nhello@acme.com\n12 Dock Road, Salem\n"  # a file with this on top is ours without the question
DESK, WATCH = "Managed help desk", "Backup watch"


def workspace(session, rate=90):
    settings_store.merge_group(session, CLIENT_ORG, "identity", lambda _: OURS, actor=OLIVE)
    settings_store.merge_group(session, CLIENT_ORG, "commercial", lambda _: {"default_billing_rate": rate}, actor=OLIVE)
    session.commit()


def rows(session):
    """The services that are on, each with what setup writes on it."""
    session.expire_all()
    return {row.name: {"description": row.description or "", "deliverables": json.loads(row.default_deliverables_json or "[]"),
                       "exclusions": json.loads(row.default_exclusions_json or "[]"),
                       "prices": [line["estimate"] for line in json.loads(row.default_pricing_table_json or "[]")],
                       "way": row.default_pricing_method, "for": row.target_client_profile or ""}
            for row in session.exec(select(Campaign).where(Campaign.kind == "offering")) if row.is_active}


@pytest.mark.parametrize("steps, wanted", [
    ("n1", None), ("n1 n2", None), ("n1 y2", "bare"), ("y2 n1", "bare"), ("y1 n1 y2", "bare"), ("n1 y2 y1", "described"),
    ("y2 n1 y1", "described"), ("y2 n1 n2", None), ("y2 n1 n2 y2", "bare"), ("n2", "described")])
def test_a_service_that_another_file_names_too_keeps_nothing_of_the_refused_file(reader, db_session, steps, wanted):
    described(reader, db_session)
    workspace(db_session)
    body, _ = read(reader, db_session, ("leaflet.txt", LEAFLET.replace("Acme\n", HEAD, 1)), ("list.txt", LIST))
    assert rows(db_session)[DESK]["description"]  # it is ours: saved without a question
    found = answer(reader, body, steps)
    on = {name: (row["description"], row["deliverables"]) for name, row in rows(db_session).items()}
    assert on == {None: {}, "bare": {DESK: ("", []), WATCH: ("", [])},
                  "described": {DESK: ("Answers small offices on weekdays", ["a monthly report"]), WATCH: ("Looks at your copies every night", [])}}[wanted]
    if wanted == "bare":  # and nothing of it is offered or shown
        assert "weekdays" not in json.dumps(found["sections"]) or all(
            field["decision"]["state"] == "skipped" for field in fields(found).values() if "weekdays" in json.dumps(field))


# ---- every order of the answers ----

SAID = {  # what each file says. Something is in one file, something in several, and one detail in all of them
    "one.txt": {"services": [{"name": DESK, "description": "Answers small offices on weekdays", "deliverables": ["a monthly report", "a call back within the hour"],
                              "exclusions": ["Printers"], "pricing_table": [{"milestone": DESK, "estimate": 60}]},
                             {"name": WATCH, "description": "Looks at your copies every night"}],
                "projects": [{"title": "Shop network", "client_type": "Grocer", "summary": "We rebuilt the shop network for a small grocer", "outcomes": ["One network for all tills"], "tags": ["tills"]}],
                "facts": ["We repair tills for care homes", "We answer every call in person"], "terms": 30},
    "two.txt": {"services": [{"name": DESK, "exclusions": ["Printers"], "target_client_profile": "Small offices"}, {"name": WATCH, "pricing_table": [{"milestone": WATCH, "estimate": 45}]}],
                "projects": [{"title": "Shop network", "client_type": "Grocer", "summary": "We rebuilt the shop network for a grocer", "outcomes": [], "tags": ["cables"]}],
                "facts": ["We answer every call in person", "We work in the whole county"], "terms": 45},
    "three.txt": {"services": [{"name": DESK, "description": "Answers small offices", "deliverables": ["a spare laptop"]}],
                  "projects": [], "facts": ["We work in the whole county"], "terms": 30},
}


def says(reader):
    def of(key, build):
        return lambda text: {key: [one for name, said in SAID.items() if name in text for one in build(said)]}

    def line(item):
        return " ".join(str(part) for part in item.values() if isinstance(part, str))

    reader.answers = {
        "services": of("offerings", lambda said: [quote(item, line(item)) for item in said["services"]]),
        "experience": of("past_performance", lambda said: [quote({**item, "outcomes": [quote(one, one) for one in item["outcomes"]]}, line(item)) for item in said["projects"]]),
        "facts": of("facts", lambda said: [quote(one, one) for one in said["facts"]])}


def text_of(name):
    said = SAID[name]
    lines = [" ".join(str(part) for part in item.values() if isinstance(part, str)) for item in (*said["services"], *said["projects"])]
    more = [str(one) for item in (*said["services"], *said["projects"]) for part in item.values() if isinstance(part, list)
            for one in part if isinstance(one, str)]
    prices = [f"{line['milestone']}: ${line['estimate']}" for item in said["services"] for line in item.get("pricing_table", ())]
    return "\n".join([name, *lines, *more, *said["facts"], *prices])


def end_state(session, found):
    """All that is saved, and what is still asked."""
    questions = sorted([field["label"], field["hold"], json.dumps(field["proposed"], sort_keys=True), *(json.dumps(one["value"]) for one in field["options"])]
                       for field in fields(found).values() if field["decision"] is None and field["hold"])
    writer = settings(session).writer
    return {"services": {name: {key: sorted(part) if isinstance(part, list) else part for key, part in row.items()} for name, row in rows(session).items()},
            "projects": {entry.title: (entry.client_type, entry.summary, sorted(entry.outcomes), sorted(entry.tags)) for entry in writer.past_performance},
            "facts": sorted(writer.facts), "asks": sorted(one["name"] for one in found["sources"] if one["asks"]), "questions": questions}


def files(*names):
    return [(name, (HEAD if name == "one.txt" else "Acme\n") + text_of(name)) for name in names or SAID]


NUMBER = {str(at): name for at, name in enumerate(SAID, 1)}


def last(steps):
    """The last answer for each file, and what was done by hand. Nothing of the order they came in."""
    return " ".join(sorted({step[1:] or step: step for step in steps}.values(), key=lambda step: (step[1:], step)))


def walk(reader, session, found, steps, longest, more=None):
    """The end state after every order of up to so many of these steps: "y1" and "n1" answer the first file, any other
    step is a function in `more`. The database is copied before each step and put back after it."""
    raw, result = session.connection().connection.driver_connection, {}

    def do(step, found):
        if step in (more or {}):
            return more[step](found)
        source, = [one["id"] for one in found["sources"] if one["name"] == NUMBER[step[1:]]]
        return answer(reader, found, f"{step[0]}{source}")

    def go(done, found):
        if done:
            result.setdefault(last(done), {}).setdefault(json.dumps(end_state(session, found), sort_keys=True), []).append(" ".join(done))
        if len(done) == longest:
            return
        session.rollback()
        copy = sqlite3.connect(":memory:")
        raw.backup(copy)
        there = {one["name"] for one in found["sources"]}
        for step in steps:
            if step in done if step in (more or {}) else NUMBER[step[1:]] not in there or step in last(done).split():
                continue  # it would change nothing, or that file is not read yet
            now = do(step, found)
            if now is not None:
                go([*done, step], now)
            session.rollback()
            session.expire_all()
            copy.backup(raw)
        copy.close()

    go([], found)
    return result


def answers(*numbers):
    return [f"{word}{number}" for number in numbers for word in "yn"]
