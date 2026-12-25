# ruff: noqa: F811 -- pytest fixtures
"""After a no to a file each service and project that it names is taken out whole, unless a person said yes to it, and is one
question with what the other files say. It is never saved by itself again (17-23-RECHECK2.md, T8). So what is saved depends
on the last answer for each file, on whether one of them ever got a no, and on what a person did, never on the order."""
import json
import sqlite3

import pytest
from sqlmodel import select

from app.models import Campaign
from app.schemas.offering import OfferingUpdate
from app.services import offerings, settings_store
from app.services.setup_fill import combine
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import ROOT, accept, enabled, fields, finish, past, reader, send, stored  # noqa: F401
from tests.test_setup_fill_batch import answer as sheet
from tests.test_setup_fill_extractor import quote
from tests.test_setup_fill_onecard import LEAFLET, LIST, answer, asked_anew, asking, described, read, review, settings, skip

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


@pytest.mark.parametrize("steps, asked", [
    ("n1", None), ("n1 n2", None), ("n1 y2", "bare"), ("y2 n1", "bare"), ("y1 n1 y2", "bare"), ("n1 y2 y1", "described"),
    ("y2 n1 y1", "described"), ("y2 n1 n2", None), ("y2 n1 n2 y2", "bare"), ("n1 y1", "described"), ("n2", "described"), ("y1 y2", "saved")])
def test_a_service_of_a_refused_file_is_one_question_with_what_the_other_file_says(reader, db_session, steps, asked):
    described(reader, db_session)
    workspace(db_session)
    body, _ = read(reader, db_session, ("leaflet.txt", LEAFLET.replace("Acme\n", HEAD, 1)), ("list.txt", LIST))
    assert rows(db_session)[DESK]["description"]  # it is ours: saved without a question
    found = answer(reader, body, steps)
    if asked == "saved":
        assert rows(db_session)[DESK]["description"] == "Answers small offices on weekdays" and not asked_anew(found)
        return
    again = asked_anew(found)
    assert rows(db_session) == {} and len(again) == (2 if asked else 0)
    # One question for each, and none for its details.
    assert not any(field["hold"] not in (None, "whose") and not field["decision"] for path, field in fields(found).items() if path not in again)
    if not again:
        return
    if asked == "bare":
        assert "weekdays" not in json.dumps(found["sections"]) and [fields(found)[path]["proposed"] for path in again] == [{"name": DESK}, {"name": WATCH}]
    accept(reader.client, body, *again)
    full = {DESK: ("Answers small offices on weekdays", ["a monthly report", "a call back within the hour"]), WATCH: ("Looks at your copies every night", [])}
    assert {name: (row["description"], row["deliverables"]) for name, row in rows(db_session).items()} == {
        "bare": {DESK: ("", []), WATCH: ("", [])}, "described": full}[asked]  # nothing of its old texts is left in it


# ---- every order of the answers ----

SAID = {  # what each file says. Something is in one file, something in several, and one detail in all of them
    "one.txt": {"services": [{"name": DESK, "description": "Answers small offices on weekdays", "deliverables": ["a monthly report", "a call back within the hour"],
                              "exclusions": ["Printers"], "pricing_table": [{"milestone": DESK, "estimate": 60}]},
                             {"name": WATCH, "description": "Looks at your copies every night"}],
                "projects": [{"title": "Shop network", "client_type": "Grocer", "summary": "We rebuilt the shop network for a small grocer", "outcomes": ["One network for all tills"], "tags": ["tills"]}],
                "facts": ["We repair tills for care homes", "We answer every call in person"]},
    "two.txt": {"services": [{"name": DESK, "exclusions": ["Printers"], "target_client_profile": "Small offices"}, {"name": WATCH, "pricing_table": [{"milestone": WATCH, "estimate": 45}]}],
                "projects": [{"title": "Shop network", "client_type": "Grocer", "summary": "We rebuilt the shop network for a grocer", "tags": ["cables"]}],
                "facts": ["We answer every call in person", "We work in the whole county"]},
    "three.txt": {"services": [{"name": DESK, "description": "Answers small offices", "deliverables": ["a spare laptop"]}],
                  "projects": [], "facts": ["We work in the whole county"]},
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
    questions = sorted([field["label"], "unsure" if field["hold"] == "same_name" else field["hold"], json.dumps(field["proposed"], sort_keys=True), *(json.dumps(one["value"]) for one in field["options"])]
                       for field in fields(found).values() if field["decision"] is None and field["hold"])
    writer = settings(session).writer
    return {"services": {name: {key: sorted(part) if isinstance(part, list) else part for key, part in row.items()} for name, row in rows(session).items()},
            "projects": {entry.title: (entry.client_type, entry.summary, sorted(entry.outcomes), sorted(entry.tags)) for entry in writer.past_performance},
            "allowed": sorted(entry.title for entry in writer.past_performance if entry.may_name_client),
            "facts": sorted(writer.facts), "asks": sorted(one["name"] for one in found["sources"] if one["asks"]), "questions": questions}


def files(*names, every=SAID):
    return [(name, (HEAD if name == "one.txt" else "Acme\n") + text_of(name, every)) for name in names or every]


NUMBER = {str(at): name for at, name in enumerate(SAID, 1)}


def walk(reader, session, found, steps, longest, more=None):
    """What there is after every order of up to so many of these steps: "y1" and "n1" answer the first file, any other step
    is a function in `more`, None where it cannot be done. The database is copied before each step and put back after it."""
    raw, result = session.connection().connection.driver_connection, []

    def go(done, found):
        if done:
            result.append((done, end_state(session, found)))
        if len(done) == longest:
            return
        session.rollback()
        copy = sqlite3.connect(":memory:")
        raw.backup(copy)
        there = {one["name"]: one["id"] for one in found["sources"]}
        for step in steps:
            if step in (more or {}):
                now = None if step in done else more[step](found)
            else:
                same = next((one for one in reversed(done) if one[0] in "yn" and one[1:] == step[1:]), None) == step
                now = None if same or NUMBER[step[1:]] not in there else answer(reader, found, f"{step[0]}{there[NUMBER[step[1:]]]}")
            if now is not None:
                go((*done, step), now)
            session.rollback()
            session.expire_all()
            copy.backup(raw)
        copy.close()

    go((), found)
    return result


def answers(*numbers):
    return [f"{word}{number}" for number in numbers for word in "yn"]


def start(reader, session, *names, every=SAID):
    workspace(session)
    says(reader, every)
    return read(reader, session, *files(*names, every=every))[1]


def key_of(steps):
    """The last answer for each file, the files that ever got a no, and the steps that are no answers. Not their order."""
    given = {step[1:]: step for step in steps if step[1:] in NUMBER}
    return (" ".join(sorted(given.values(), key=lambda step: step[1:])), "".join(sorted({step[1:] for step in steps if step[0] == "n" and step[1:] in NUMBER})),
            " ".join(sorted(step for step in steps if step[1:] not in NUMBER)))


def same(ends):
    """The one end state for each of these, whatever the order was."""
    result, first = {}, {}
    for steps, end in ends:
        key = key_of(steps)
        assert result.setdefault(key, end) == end, (first[key], steps, result[key], end)
        first.setdefault(key, steps)
    return result


ONLY = {"n1": ("weekdays", "every night", "monthly", "within the hour", "60", "care homes", "small grocer", "tills"),
        "n2": ("Small offices", "45", "cables"), "n3": ("laptop", 'Answers small offices"')}
NAMES = {"1": {DESK, WATCH, "Shop network"}, "2": {DESK, WATCH, "Shop network"}, "3": {DESK}}


def check(key, end):
    """Nothing that only a refused file says is saved, or asked about. What it names is not saved by itself, also later."""
    for step in key[0].split():
        assert not any(one in json.dumps(end) for one in ONLY.get(step, ())), (key, end)
    for number in key[1]:
        assert not NAMES[number] & {*end["services"], *end["projects"]}, (key, end)


def yes_to_all(reader, found):
    """A yes to all that is still asked, until nothing is."""
    for _ in range(4):
        if not (open_ := [path for path, field in fields(found).items() if field["hold"] and not field["decision"] and field["hold"] != "whose"]):
            break
        edits = {path: fields(found)[path]["options"][0]["value"] for path in open_ if fields(found)[path]["options"]}
        accept(reader.client, found, *open_, edits=edits)
        found = review(reader, found)
    return found


def test_the_end_state_depends_only_on_the_last_answers_and_on_a_no(reader, db_session):
    ends = same(walk(reader, db_session, start(reader, db_session), answers(1, 2, 3), 3))
    assert len(ends) == 41
    for key, end in ends.items():
        check(key, end)
    assert ends["n1 n2 n3", "123", ""] == {"services": {}, "projects": {}, "allowed": [], "facts": [], "asks": [], "questions": []}
    end = ends["n1 y2", "1", ""]
    assert "We answer every call in person" in end["facts"] and "We repair tills for care homes" not in end["facts"]  # both files say the first
    # One question for each service and project, not one for each detail.
    assert [question[0] for question in end["questions"]] == ["Past project: Shop network", f"Service: {WATCH}", f"Service: {DESK}"]


def test_a_yes_to_all_that_is_asked_ends_the_same_in_every_order(reader, db_session):
    more = {"a": lambda found: yes_to_all(reader, found)}
    ends = walk(reader, db_session, start(reader, db_session, "one.txt", "two.txt"), [*answers(1, 2), "a"], 3, more)
    seen = {}
    for steps, end in ends:
        if steps[-1] == "a" and "n" in "".join(steps):
            last = key_of(steps)[0]
            assert seen.setdefault(last, end) == end, (last, steps, seen[last], end)
            check((last, "", ""), end)
    now = seen["n1 y2"]
    assert now["services"][DESK] == {"description": "", "deliverables": [], "exclusions": ["Printers"], "prices": [], "way": "auto", "for": "Small offices"}
    assert now["services"][WATCH]["prices"] == [45] and now["projects"] == {"Shop network": ("Grocer", "We rebuilt the shop network for a grocer", [], ["cables"])}
    assert seen["y1 n2"]["services"][DESK]["prices"] == [60] and "within the hour" in json.dumps(seen["y1 n2"]["services"])


def test_a_second_read_makes_no_difference(reader, db_session):
    """A no to a file of the first read, with a later file that names the same service, before it or after it."""
    more = {"r": lambda found: read(reader, db_session, *files("three.txt"))[1]}
    ends = same(walk(reader, db_session, start(reader, db_session, "one.txt", "two.txt"), [*answers(1, 2, 3), "r"], 3, more))
    for key, end in ends.items():
        check(key, end)
    assert DESK not in ends["n1 y3", "1", "r"]["services"]  # also the third file's own service of this name is asked about


def without_said(session, found):
    """The read as it was stored before it was kept what each source says."""
    row = stored(session, found)
    row.result_json = {key: value for key, value in row.result_json.items() if key not in ("said", "again")}
    session.add(row)
    session.commit()
    return found


@pytest.mark.parametrize("later", [False, True])
def test_a_read_from_before_shows_only_what_is_known_of_the_other_file(reader, db_session, later):
    found = without_said(db_session, start(reader, db_session, "one.txt", "two.txt"))
    more = {"r": lambda found: read(reader, db_session, *files("three.txt"))[1]} if later else {}
    ends = walk(reader, db_session, found, [*answers(1, 2), *more], 3, more)
    same((steps, {**end, "questions": None}) for steps, end in ends)  # how much a question shows depends on what is known by then
    ends = {key_of(steps): end for steps, end in reversed(ends)}
    for key, end in ends.items():
        check(key, end)
    asked = [question[2] for question in ends["n1 y2", "1", "r" if later else ""]["questions"] if question[0] == f"Service: {DESK}"]
    assert asked and "Printers" not in json.dumps(asked)  # both files say it, but that is not known


# ---- what a person did by hand ----

def row_of(session, name=DESK):
    session.expire_all()
    return next((row for row in session.exec(select(Campaign).where(Campaign.kind == "offering")) if row.name == name and row.is_active), None)


def path_of(found, label):
    """Where it stands, a saved one or one that is asked first."""
    paths = [path for path, field in fields(found).items() if field["label"] == label]
    return min(paths, key=lambda path: (fields(found)[path]["decision"] or {}).get("state") == "skipped", default=None)


def hand(reader, session, label):
    """What a person can do with one value: yes, no, undo, "Skip all", or change its service in the catalog."""
    def state(found):
        path = path_of(found, label)
        return path, path and (fields(found)[path]["decision"] or {}).get("state")

    def yes(found):
        path, now = state(found)
        done = path and now != "saved" and reader.client.post(f"{ROOT}/{found['id']}/apply", json={"accept": [path], "edits": {}})
        return review(reader, found) if done and done.status_code == 200 else None

    def no(found):
        path, now = state(found)
        return (skip(reader, found, paths=[path]) and review(reader, found)) if path and now != "saved" else None

    def undo(found):
        path, now = state(found)
        if now != "saved":
            return None
        assert reader.client.post(f"{ROOT}/{found['id']}/undo", json={"paths": [path]}).status_code == 200
        return review(reader, found)

    def edit(found):
        if (row := row_of(session)) is None:
            return None
        row.description = "Written by hand"
        session.add(row)
        session.commit()
        return found

    return {"yes": yes, "no": no, "undo": undo, "all": lambda found: skip(reader, found, all=True) and review(reader, found), "edit": edit}


def test_what_a_person_wrote_or_accepted_stays_whatever_is_answered(reader, db_session):
    found = start(reader, db_session, "one.txt", "two.txt")
    steps = {name: act for name, act in hand(reader, db_session, f"Service: {DESK}").items() if name in ("yes", "edit")}
    ends = {done: end["services"].get(DESK) for done, end in walk(reader, db_session, found, [*answers(1, 2), *steps], 4, steps)}
    for done, now in ends.items():
        mine = [at for at, step in enumerate(done, 1) if step in steps]
        if mine and "edit" in done:
            then = ends[done[:max(done.index("edit") + 1, next((at for at, step in enumerate(done) if step[0] == "n"), len(done)))]]
            assert now["description"] == "Written by hand" and all(now[key] in (then[key], "", []) for key in now), done  # nothing is added
        elif mine:
            assert now == ends[done[:mine[0]]] and now, done
    assert ends["n1", "y2", "yes"] == {"description": "", "deliverables": [], "exclusions": ["Printers"], "prices": [], "way": "auto", "for": "Small offices"}


def test_the_no_of_a_person_is_the_last_word(reader, db_session):
    """Also to a service that is off already, because its file got a no, and to one that a later file names again."""
    found = start(reader, db_session, "one.txt", "two.txt")
    steps = {"no": lambda found: skip(reader, found, paths=[  # there are two of this name after a second read
        path for path, field in fields(found).items() if field["label"] == f"Service: {DESK}"]) and review(reader, found), "r": lambda found: read(reader, db_session, *files("three.txt"))[1]}
    ends = walk(reader, db_session, answer(reader, found, "n1"), [*answers(1, 2, 3), *steps], 3, steps)
    ends = [(done, end) for done, end in ends if "no" in done]
    assert len(ends) > 20
    for done, end in ends:
        assert DESK not in end["services"] and not any(question[0].startswith(f"Service: {DESK}") for question in end["questions"]), (done, end)


PRICE, PERMISSION = f"Service: {DESK}: Default pricing table", "Past project: Shop network: Client may be named"
ALLOWED = {"experience": {"past_performance": [{"title": "Shop network", "client_name": "Birch Market", "client_type": "Grocer",
                                                "summary": "We rebuilt the shop network", "may_name_client": True}]}}


@pytest.mark.parametrize("label, item", [(PRICE, f"Service: {DESK}"), (PERMISSION, "Past project: Shop network")])
def test_a_yes_to_a_detail_never_comes_back(reader, db_session, label, item):
    """A price or a permission is only on when the last thing that happened to it was the yes of a person."""
    if label == PRICE:
        found = start(reader, db_session, "one.txt")
    else:  # only a ready-made answer can say this
        workspace(db_session)
        found = answer(reader, send(reader.client, ("one.txt", (HEAD + sheet(ALLOWED)).encode())), "y1")
    steps = {name: act for name, act in hand(reader, db_session, label).items() if name != "edit"} | {"item": hand(reader, db_session, item)["yes"]}
    ends = walk(reader, db_session, answer(reader, steps["yes"](found), "n1"), ["y1", "n1", *steps], 4, steps)
    seen = set()
    for done, end in ends:
        mine, on = False, False  # whether a person said yes to the item, and what the detail must be
        for step in done:
            mine = mine or step == "item"
            on = step == "yes" or on and step not in ("no", "undo") and (mine or step != "n1")
        assert bool(end["services"].get(DESK, {}).get("prices") or end["allowed"]) == (on and mine), (done, end)
        assert mine or not end["services"] and not end["projects"], (done, end)
        seen.add((mine, on))
    assert seen >= {(False, False), (True, False), (True, True)}


# ---- a service that a no switched off ----

RATED = {"one.txt": {"services": [{"name": DESK, "description": "Answers small offices on weekdays", "default_billing_rate": 120, "win_themes": ["We answer fast"],
                                   "match_criteria": {"include_signals": ["help desk"]}, "deliverables": ["a monthly report"]}], "projects": [], "facts": []},
         "two.txt": {"services": [{"name": DESK, "target_client_profile": "Small offices"}], "projects": [], "facts": []}}


def rated(reader, session):
    """Two files that name one service. The first is a ready-made answer, for only that gives all of its details."""
    says(reader, RATED)
    first = (HEAD + sheet({"services": {"offerings": RATED["one.txt"]["services"]}})).encode()
    body = send(reader.client, ("one.txt", first), *((name, text.encode()) for name, text in files("two.txt", every=RATED)))
    finish(reader.client, session, body)
    return answer(reader, body, "y1") if "source:1" in asking(review(reader, body)) else review(reader, body)


def switched_off(session, name=DESK):
    session.expire_all()
    return session.exec(select(Campaign).where(Campaign.name == name)).one()


@pytest.mark.parametrize("workspace_rate", [90, None])
def test_a_yes_fills_all_of_a_service_that_a_no_switched_off(reader, db_session, workspace_rate):
    """It is only switched off by the no. Its rate, lists and signals of before are gone once a person says yes to it."""
    if workspace_rate:
        workspace(db_session, workspace_rate)
    else:
        settings_store.merge_group(db_session, CLIENT_ORG, "identity", lambda _: OURS, actor=OLIVE)
        db_session.commit()
    body = found = rated(reader, db_session)
    path = path_of(found, f"Service: {DESK}")
    accept(reader.client, body, f"{path}.default_billing_rate")
    row = switched_off(db_session)
    assert row.is_active and row.default_billing_rate == 120 and "help desk" in row.match_criteria_json
    found = answer(reader, body, "n1 y2")
    off = switched_off(db_session)
    assert not off.is_active and off.description  # nothing in it is written
    accept(reader.client, body, path)
    if not workspace_rate:
        assert not switched_off(db_session).is_active  # it waits for the rate, for no file that is ours gives one
        accept(reader.client, body, "services.commercial.default_billing_rate", edits={"services.commercial.default_billing_rate": 80})
    now = switched_off(db_session)
    assert now.is_active and now.default_billing_rate == (workspace_rate or 80) and now.target_client_profile == "Small offices"
    assert (now.description, now.win_themes_json, now.default_deliverables_json) == (None, "[]", "[]") and "help desk" not in now.match_criteria_json


@pytest.mark.parametrize("when", ["before the no", "after the no", "after the yes to the file", "between the card and the yes", "switched on"])
def test_what_a_person_writes_in_that_service_is_never_written_over(reader, db_session, when):
    workspace(db_session)
    found = rated(reader, db_session)
    path = path_of(found, f"Service: {DESK}")

    def write(**values):
        offerings.update_offering(db_session, switched_off(db_session).offering_key, OfferingUpdate(**values))

    if when == "before the no":
        write(description="Written by hand")
    found = answer(reader, found, "n1")
    if when == "after the no":
        write(description="Written by hand")
    found = answer(reader, found, "y2")
    if when == "after the yes to the file":
        write(description="Written by hand")
    if when == "switched on":
        write(is_active=True)
    texts = lambda row: [getattr(row, key) for key in ("description", "default_deliverables_json", "win_themes_json", "is_active", "default_billing_rate")]  # noqa: E731
    before = texts(switched_off(db_session))
    if when == "before the no":  # it is the person's
        assert before[0] == "Written by hand" and before[3] and fields(found)[path]["decision"]["state"] == "saved"
        return
    if when == "between the card and the yes":
        write(description="Written by hand")
        before = texts(switched_off(db_session))
        accept(reader.client, found, path)
    assert texts(switched_off(db_session)) == before
    found = review(reader, found)
    assert fields(found)[path]["hold"] == "replaces" and fields(found)[path]["decision"] is None
    assert texts(switched_off(db_session)) == before


@pytest.mark.parametrize("when", ["before the no", "after the no", "between the card and the yes"])
def test_what_a_person_writes_in_a_project_is_never_written_over(reader, db_session, when):
    found = start(reader, db_session, "one.txt", "two.txt")
    path = path_of(found, "Past project: Shop network")
    entry = settings(db_session).writer.past_performance[0].model_dump(mode="json")

    def write():
        settings_store.merge_group(db_session, CLIENT_ORG, "writer", lambda _: {"past_performance": [{**entry, "summary": "Written by hand"}]}, actor=OLIVE)
        db_session.commit()

    if when == "before the no":
        write()
    found = answer(reader, found, "n1")
    if when == "after the no":
        assert settings(db_session).writer.past_performance == []
        write()
    found = answer(reader, found, "y2")
    if when == "between the card and the yes":
        write()
        reader.client.post(f"{ROOT}/{found['id']}/apply", json={"accept": [path], "edits": {}})
    review(reader, found)
    db_session.expire_all()
    assert [one.summary for one in settings(db_session).writer.past_performance] == ["Written by hand"]


# ---- who said a detail, and the name of a client ----

def test_a_detail_goes_with_the_file_that_said_it(reader, db_session):
    """Two files name a service, and only one of them gives its price and what is delivered. A person said yes to the service."""
    given = {"one.txt": {**SAID["one.txt"], "projects": [], "facts": []}, "two.txt": {**SAID["two.txt"], "projects": [], "facts": []}}
    workspace(db_session)
    says(reader, given)
    body, found = read(reader, db_session, *files("two.txt", every=given), texts=(HEAD + text_of("one.txt", given),))
    two = next(one["id"] for one in found["sources"] if one["name"] == "two.txt")
    one = next(one["id"] for one in found["sources"] if one["id"] != two)
    found = answer(reader, body, f"y{two}")
    says_it = {field["label"]: field["source_ids"] for path, field in fields(found).items() if "]." in path}
    assert says_it[PRICE] == [one] and says_it[f"Service: {WATCH}: Default pricing table"] == [two]
    found = answer(reader, skip(reader, body, paths=[f"source:{one}"]), f"n{one}")
    assert "monthly" not in json.dumps(end_state(db_session, found)) and "60" not in json.dumps(end_state(db_session, found))


NAMED = {
    "one.txt": {"services": [{"name": DESK, "description": "Answers small offices on weekdays"}], "facts": [],
                "projects": [{"title": "Shop network", "client_name": "Birch Market", "client_type": "Grocer", "summary": "We rebuilt the shop network for a grocer"}]},
    "two.txt": {"services": [{"name": DESK, "description": "Runs at Birch Market every day"}], "facts": ["Birch Market calls us first"],
                "projects": [{"title": "Shop network", "client_type": "Grocer", "summary": "We rebuilt the shops of Birch Market"}]},
    "three.txt": {"services": [], "facts": ["We fixed the tills of Birch Market"],  # its project repeats the first one
                  "projects": [{"title": "Shop network", "client_name": "Birch Market", "client_type": "Grocer", "summary": "We rebuilt the shop network for a grocer"}]}}


@pytest.mark.parametrize("later", [False, True])
def test_the_name_of_a_client_stays_one_whatever_is_answered(reader, db_session, later):
    found = start(reader, db_session, "one.txt", "two.txt", *([] if later else ["three.txt"]), every=NAMED)
    more = {"r": lambda found: read(reader, db_session, *files("three.txt", every=NAMED))[1]} if later else {}
    ends = same(walk(reader, db_session, found, [*answers(1, 2, 3), *more], 3, more))
    for key, end in ends.items():
        assert "Birch" not in json.dumps([end["services"], end["facts"]]) and not end["allowed"], key  # held back, in a service and in a fact
    asked = json.dumps(ends["n1 y2", "1", "r" if later else ""]["questions"])
    assert "Runs at Birch Market every day" in asked and "Birch Market calls us first" in asked


@pytest.mark.parametrize("summary, client", [("We rebuilt the shops of Birch Market", "Birch Market"), ("We rebuilt the shops of a grocer", None)])
def test_a_project_that_still_names_its_client_may_not_name_it(summary, client):
    """The file that gave the client's name is refused, and the words of the other one hold it or not."""
    left = {"value": {"title": "Shop network", "client_type": "Grocer", "summary": summary}, "source_ids": [2], "evidence": None, "confidence": "high"}
    value = combine.again("experience.past_performance", [left], {2}, ["Birch Market"]).value
    assert value.get("client_name") == client and not value.get("may_name_client")


def test_answers_from_two_tabs(reader, db_session):
    """A tab that was opened before the no still shows all, and each answer can come twice."""
    before = start(reader, db_session, "one.txt", "two.txt")
    found = answer(reader, answer(reader, before, "n1"), "y2")
    end = end_state(db_session, found)
    assert end_state(db_session, answer(reader, answer(reader, before, "n1"), "y2")) == end == end_state(db_session, answer(reader, before, "y2 n1"))
    raw, copy = db_session.connection().connection.driver_connection, sqlite3.connect(":memory:")
    db_session.rollback()
    raw.backup(copy)
    for path in fields(before):  # what the older tab offers: a yes, a no and an undo of each
        for do, data in (("apply", {"accept": [path], "edits": {}}), ("skip", {"paths": [path]}), ("undo", {"paths": [path]})):
            assert reader.client.post(f"{ROOT}/{before['id']}/{do}", json=data).status_code < 500, (path, do)
            now = end_state(db_session, review(reader, before))
            for one in ONLY["n1"] if do != "apply" else ():
                assert one not in json.dumps([now["services"], now["projects"]]), (path, do, one)
            db_session.rollback()
            db_session.expire_all()
            copy.backup(raw)


@pytest.mark.parametrize("on", [True, False])
def test_a_service_that_was_in_the_catalog_before_stays_as_it_was(reader, db_session, on):
    """Neither a yes nor a no to a file touches it, also when it is switched off. Only a yes to the question about it does."""
    db_session.add(Campaign(organization_id=CLIENT_ORG, name=DESK, kind="offering", offering_key="by_hand", description="Written by hand", default_billing_rate=75, is_active=on))
    db_session.commit()
    found = start(reader, db_session, "one.txt", "two.txt")

    def its_row():
        db_session.expire_all()
        return [one.model_dump(exclude={"updated_at"}) for one in db_session.exec(select(Campaign).where(Campaign.name == DESK))]

    before, seen = its_row(), []
    more = {"look": lambda found: seen.append(its_row()) or found}
    ends = walk(reader, db_session, found, [*answers(1, 2), "look"], 3, more)
    assert len(before) == 1 and len(seen) > 10 and all(one == before for one in seen)
    for steps, end in ends:
        for step in {one[1:]: one for one in steps if one != "look"}.values():
            assert not any(one in json.dumps(end) for one in ONLY.get(step, ())), (steps, end)


@pytest.mark.parametrize("off_by", ["the no", "an undo"])
@pytest.mark.parametrize("steps", ["n1", "y1 n1", "n2", "y1 y2 n1 n2"])
def test_a_no_does_not_erase_what_a_person_wrote_in_a_switched_off_service(reader, db_session, steps, off_by):
    """It was switched off by an earlier no or by the person's own undo, and written in since. The no can come from a second tab."""
    workspace(db_session)
    before = rated(reader, db_session)
    if off_by == "the no":
        answer(reader, before, "n1")
    else:
        assert reader.client.post(f"{ROOT}/{before['id']}/undo", json={"paths": [path_of(before, f"Service: {DESK}")]}).status_code == 200
    offerings.update_offering(db_session, switched_off(db_session).offering_key, OfferingUpdate(description="Written by hand", default_billing_rate=33))
    for found in (before, review(reader, before)):  # the older tab, and one that is up to date
        answer(reader, found, steps)
        row = switched_off(db_session)
        assert (row.description, row.default_billing_rate, row.is_active) == ("Written by hand", 33, False)
