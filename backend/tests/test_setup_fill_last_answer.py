# ruff: noqa: F811 -- pytest fixtures
"""After a no to a file nothing that only this file said is active, whatever else was answered before or after it
(17-23-RECHECK2.md, T8). What setup has saved in the end depends on the last answer for each file, never on the order."""
import json
import sqlite3

import pytest
from sqlmodel import select

from app.models import Campaign
from app.services import settings_store
from app.services.setup_fill import combine
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import ROOT, accept, enabled, fields, past, reader, send, stored  # noqa: F401
from tests.test_setup_fill_batch import answer as sheet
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
                "projects": [{"title": "Shop network", "client_type": "Grocer", "summary": "We rebuilt the shop network for a grocer", "tags": ["cables"]}],
                "facts": ["We answer every call in person", "We work in the whole county"], "terms": 45},
    "three.txt": {"services": [{"name": DESK, "description": "Answers small offices", "deliverables": ["a spare laptop"]}],
                  "projects": [], "facts": ["We work in the whole county"], "terms": 30},
}


def says(reader, every=SAID):
    def of(key, build):
        return lambda text: {key: [one for name, said in every.items() if name in text for one in build(said)]}

    def line(item):
        return " ".join(str(part) for part in item.values() if isinstance(part, str))

    reader.answers = {
        "services": of("offerings", lambda said: [quote(item, line(item)) for item in said["services"]]),
        "experience": of("past_performance", lambda said: [quote({key: [quote(one, one) for one in part] if key == "outcomes" else part
                                                                           for key, part in item.items()}, line(item)) for item in said["projects"]]),
        "facts": of("facts", lambda said: [quote(one, one) for one in said["facts"]])}


def text_of(name, every=SAID):
    said = every[name]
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
            "allowed": sorted(entry.title for entry in writer.past_performance if entry.may_name_client),
            "facts": sorted(writer.facts), "asks": sorted(one["name"] for one in found["sources"] if one["asks"]), "questions": questions}


def files(*names, every=SAID):
    return [(name, (HEAD if name == "one.txt" else "Acme\n") + text_of(name, every)) for name in names or every]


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


def start(reader, session, *names, every=SAID):
    workspace(session)
    says(reader, every)
    return read(reader, session, *files(*names, every=every))[1]


def same(ends):
    """Each last answer has one end state, whatever the order was."""
    for key, group in ends.items():
        assert len(group) == 1, (key, [(orders[:3], json.loads(end)) for end, orders in group.items()])
    return {key: json.loads(next(iter(group))) for key, group in ends.items()}


def test_the_end_state_depends_only_on_the_last_answer_for_each_file(reader, db_session):
    ends = same(walk(reader, db_session, start(reader, db_session), answers(1, 2, 3), 3))
    assert len(ends) == 26
    assert ends["n1 n2 n3"] == {"services": {}, "projects": {}, "allowed": [], "facts": [], "asks": [], "questions": []}
    for key, end in ends.items():
        text = json.dumps(end)
        if "n1" in key:  # only this file says these
            assert not any(one in text for one in ("weekdays", "every night", "monthly", "within the hour", "60", "care homes", "small grocer", "tills"))
        if "n2" in key:
            assert not any(one in text for one in ("Small offices", "45", "cables"))
        if "n3" in key:
            assert "laptop" not in text and "Answers small offices\"" not in text
    end = ends["n1 y2"]
    assert end["services"][DESK]["exclusions"] == ["Printers"] and end["services"][DESK]["for"] == "Small offices"  # both said the first
    assert end["projects"] == {"Shop network": ["Grocer", "We rebuilt the shop network for a grocer", [], ["cables"]]}
    assert "We answer every call in person" in end["facts"]
    assert ends["y1"]["services"][DESK]["description"] and ends["y1"]["projects"]["Shop network"][3] == ["tills"]


def test_a_second_read_makes_no_difference_to_what_a_no_takes_back(reader, db_session):
    found = start(reader, db_session, "one.txt", "two.txt")
    again = {"r": lambda found: read(reader, db_session, *files("three.txt"))[1]}
    ends = same(walk(reader, db_session, found, [*answers(1, 2, 3), "r"], 3, again))
    assert "r n1 y2" in ends and "weekdays" not in json.dumps(ends["r n1 y2"]) and "Small offices" in json.dumps(ends["r n1 y2"]["services"])


def without_said(session, found):
    """The read as it was stored before it was kept what each source says."""
    row = stored(session, found)
    row.result_json = {key: value for key, value in row.result_json.items() if key != "said"}
    session.add(row)
    session.commit()
    return found


@pytest.mark.parametrize("later", [False, True])
def test_a_read_from_before_loses_the_refused_words_too(reader, db_session, later):
    found = start(reader, db_session, "one.txt", "two.txt")
    without_said(db_session, found)
    more = {"r": lambda found: read(reader, db_session, *files("three.txt"))[1]} if later else {}
    ends = same(walk(reader, db_session, found, [*answers(1, 2), *more], 3, more))
    for key, end in ends.items():
        if "n1" in key:  # the words were those of the file that was ours without a question
            assert not any(one in json.dumps([end["services"], end["projects"], end["facts"]]) for one in ("weekdays", "every night", "monthly", "small grocer"))


def row_of(session, name=DESK):
    session.expire_all()
    return next((row for row in session.exec(select(Campaign).where(Campaign.kind == "offering")) if row.name == name and row.is_active), None)


def by_hand(session, **values):
    """A person changes the service in the catalog."""
    def change(found):
        if (row := row_of(session)) is None:
            return None
        for key, value in values.items():
            setattr(row, key, value)
        session.add(row)
        session.commit()
        return found
    return change


def test_what_a_person_wrote_stays_in_every_order(reader, db_session):
    found = start(reader, db_session, "one.txt", "two.txt")
    ends = same(walk(reader, db_session, found, [*answers(1, 2), "h"], 3, {"h": by_hand(db_session, description="Written by hand")}))
    assert all(end["services"][DESK]["description"] == "Written by hand" for key, end in ends.items() if key.startswith("h"))
    assert ends["h n1 n2"]["services"] == {DESK: {"description": "Written by hand", "deliverables": [], "exclusions": [], "prices": [], "way": "auto", "for": ""}}


def test_a_service_that_was_changed_by_hand_gets_nothing_new_without_a_yes(reader, db_session):
    """What the no leaves of it rests on a file that still waits. It cannot be taken out, so only the refused words go."""
    found = answer(reader, start(reader, db_session, "one.txt", "two.txt"), "y1")
    by_hand(db_session, description="Written by hand")(found)
    found = answer(reader, found, "n1")
    now = rows(db_session)[DESK]
    assert now["description"] == "Written by hand" and now["for"] == "" and now["deliverables"] == []
    assert "Small offices" in json.dumps([field["proposed"] for field in fields(found).values() if field["decision"] is None])
    answer(reader, found, "y2")
    assert rows(db_session)[DESK]["for"] == "Small offices" and rows(db_session)[DESK]["description"] == "Written by hand"


# ---- the name of a client ----

NAMED = {
    "one.txt": {"services": [{"name": DESK, "description": "Answers small offices on weekdays"}], "facts": [],
                "projects": [{"title": "Shop network", "client_name": "Birch Market", "client_type": "Grocer", "summary": "We rebuilt the shop network for a grocer"}]},
    "two.txt": {"services": [{"name": DESK, "description": "Runs at Birch Market every day"}], "facts": ["Birch Market calls us first"],
                "projects": [{"title": "Shop network", "client_type": "Grocer", "summary": "We rebuilt the shops of Birch Market"}]},
    "three.txt": {"services": [], "projects": [], "facts": ["We fixed the tills of Birch Market"]}}


@pytest.mark.parametrize("later", [False, True])
def test_the_name_of_a_client_stays_one_when_its_file_is_refused(reader, db_session, later):
    found = start(reader, db_session, "one.txt", "two.txt", *([] if later else ["three.txt"]), every=NAMED)
    more = {"r": lambda found: read(reader, db_session, *files("three.txt", every=NAMED))[1]} if later else {}

    ends = same(walk(reader, db_session, found, [*answers(1, 2, 3), *more], 3, more))
    for key, end in ends.items():
        assert "Birch" not in json.dumps([end["services"], end["facts"]]), key  # held back, in a service and in a fact
    asked = json.dumps(ends["r n1 y2" if later else "n1 y2"]["questions"])
    assert "Runs at Birch Market every day" in asked and "Birch Market calls us first" in asked


@pytest.mark.parametrize("summary, client", [("We rebuilt the shops of Birch Market", "Birch Market"), ("We rebuilt the shops of a grocer", None)])
def test_a_project_that_still_names_its_client_may_not_name_it(summary, client):
    """The file that gave the client's name is refused, and the words of the other one hold it or not."""
    left = {"value": {"title": "Shop network", "client_type": "Grocer", "summary": summary}, "source_ids": [2], "evidence": None, "confidence": "high"}
    value = combine.again("experience.past_performance", [left], {2}, ["Birch Market"]).value
    assert value.get("client_name") == client and not value.get("may_name_client")


# ---- the newest thing that a person did by hand ----

PRICE, PERMISSION = f"Service: {DESK}: Default pricing table", "Past project: Shop network: Client may be named"
ALLOWED = {"experience": {"past_performance": [{"title": "Shop network", "client_name": "Birch Market", "client_type": "Grocer",
                                                "summary": "We rebuilt the shop network", "may_name_client": True}]}}


def path_of(found, label):
    return next((path for path, field in fields(found).items() if field["label"] == label), None)


def hand(reader, label):
    """A yes, a no and an undo of one detail, and "Skip all". None where the page does not offer it."""
    def saved(found, path):
        return ((fields(found)[path]["decision"] or {}).get("state") == "saved") if path else None

    def yes(found):
        path = path_of(found, label)
        if saved(found, path) is not False:
            return None
        done = reader.client.post(f"{ROOT}/{found['id']}/apply", json={"accept": [path], "edits": {}})
        return review(reader, found) if done.status_code == 200 else None  # its item is not there

    def no(found):
        path = path_of(found, label)
        return skip(reader, found, paths=[path]) and review(reader, found) if saved(found, path) is False else None

    def undo(found):
        if (path := path_of(found, label)) is None:
            return None
        assert reader.client.post(f"{ROOT}/{found['id']}/undo", json={"paths": [path]}).status_code == 200
        return review(reader, found)

    return {"yes": yes, "no": no, "undo": undo, "all": lambda found: skip(reader, found, all=True) and review(reader, found)}


def wanted(steps):
    """What the detail is at the end: "yes", "no", or "asked" again. A second yes for its file changes nothing of it."""
    now, there = "asked", True
    for step in steps.split():
        if step in ("y1", "n1"):
            there = step == "y1"
        elif step in ("yes", "no"):
            now = step
        elif step == "undo" and now == "yes":
            now = "no"
        elif step == "all" and now == ("asked" if there else "yes"):
            now = "no" if there else "asked"
    return now if there else "gone"


@pytest.mark.parametrize("label", [PRICE, PERMISSION])
def test_a_yes_to_a_detail_never_comes_back_over_something_newer(reader, db_session, label):
    if label == PRICE:
        found = start(reader, db_session, "one.txt")
    else:  # only a ready-made answer can say this
        workspace(db_session)
        found = answer(reader, send(reader.client, ("one.txt", (HEAD + sheet(ALLOWED)).encode())), "y1")
    steps, before, seen = hand(reader, label), "yes n1", set()  # a yes to the detail, and then its file is no longer ours
    found = answer(reader, steps["yes"](found), "n1")
    ends = walk(reader, db_session, found, ["y1", "n1", *steps], 3, steps)
    for group in ends.values():
        for text, orders in group.items():
            end = json.loads(text)
            on = bool(end["services"].get(DESK, {}).get("prices") or end["allowed"])
            state = "yes" if on else "asked" if any(one[0] == label for one in end["questions"]) else "no"
            for order in orders:
                want = wanted(f"{before} {order}")
                assert not (on or end["services"] or end["projects"]) if want == "gone" else state == want, (order, want, end)
                seen.add(want)
    assert seen == {"yes", "no", "asked", "gone"}
