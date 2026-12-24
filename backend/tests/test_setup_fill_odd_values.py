# ruff: noqa: F811 -- pytest fixtures
"""An odd value in a ready-made answer spoils only itself: never the upload, never a read that is stored, and not what is good
beside it (17-23-RECHECK2.md, T9). A list goes on without it, or the review says that the value could not be read."""
import json
from copy import deepcopy

import pytest

from app.services.setup_fill import parse
from tests.settings_fixtures import http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import ROOT, accept, enabled, fields, finish, reader, send, stored  # noqa: F401
from tests.test_setup_fill_batch import answer as sheet
from tests.test_setup_fill_onecard import asked_anew, review, skip  # noqa: F401

GOOD = {
    "account": {"person": {"full_name": "Olive Marsh", "phones": [{"label": "Desk", "number": "+1 409 555 0148"}]}},
    "business": {"identity": {"legal_name": "Acme LLC", "address_lines": ["12 Dock Road", "Salem"]}},
    "services": {"offerings": [{"name": "Backup watch", "description": "Looks at your copies", "deliverables": ["a monthly report"], "win_themes": ["We answer fast"],
                                "exclusions": ["Printers"], "match_criteria": {"include_signals": ["backup"]},
                                "pricing_table": [{"milestone": "Setup", "estimate": 1200}]}, {"name": "Second thing"}],
                 "commercial": {"default_billing_rate": 90, "payment_terms": {"hourly": {"net_days": 15}}}},
    "experience": {"past_performance": [{"title": "Shop network", "client_type": "Grocer", "summary": "We rebuilt it", "offerings": ["Backup watch"], "outcomes": ["One network"], "tags": ["tills"]}]},
    "facts": {"facts": ["We answer every call"], "rules": ["Never promise a date"]}}
LISTS = [("account", "person", "phones"), ("business", "identity", "address_lines"), ("facts", "facts"), ("facts", "rules"), ("services", "offerings"),
         ("experience", "past_performance"), *(("services", "offerings", 0, key) for key in ("deliverables", "win_themes", "exclusions", "pricing_table")),
         ("services", "offerings", 0, "match_criteria", "include_signals"), *(("experience", "past_performance", 0, key) for key in ("outcomes", "tags"))]
ODD = {"number": 5, "null": None, "true": True, "false": False, "nested": [["x"]], "empty": {}, "strange": {"a": 1}, "long": "word " * 6000, "huge": 10 ** 400}


def at(document, path):
    for key in path:
        document = document[key]
    return document


def put(path, value):
    document = deepcopy(GOOD)
    at(document, path[:-1])[path[-1]] = value
    return document


def sent(reader, way, document):
    text = sheet(document)
    if way == "file":
        return reader.client.post(ROOT + "/batch", data={"texts": [], "urls": []}, files=[("files", ("answer.txt", text.encode()))])
    if way == "text":
        return reader.client.post(ROOT + "/batch", data={"texts": [text], "urls": []})
    if way == "one":  # the page's own box, and the way of the chat and the MCP server for all of it
        return reader.client.post(ROOT, data={"text": text})
    step = next(step for step in document if document[step] != GOOD[step])
    return reader.client.post(ROOT.replace("autofill", "interview/answer"), json={"section": step, "text": sheet({step: document[step]})})


def opened(reader, way, document):
    """The read can be opened, saved and answered. All that it shows at first."""
    answer = sent(reader, way, document)
    assert answer.status_code in (200, 201, 202), answer.text[:300]
    body = answer.json()
    body = body.get("fill") or body
    found = reader.client.get(f"{ROOT}/{body['id']}")
    assert found.status_code == 200, found.text[:300]
    if way in ("file", "text"):
        assert reader.client.post(f"{ROOT}/{body['id']}/save-stated").status_code == 200
        assert reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": ["source:1"], "edits": {}}).status_code == 200
        assert reader.client.post(f"{ROOT}/{body['id']}/skip", json={"paths": ["source:1"]}).status_code == 200
        assert reader.client.get(f"{ROOT}/{body['id']}").status_code == 200
    return found.json()


@pytest.mark.parametrize("way", ["file", "text", "one", "chat"])
@pytest.mark.parametrize("odd", [odd for odd in ODD if odd != "long"])  # the review says of which list a text is too long
def test_an_odd_value_in_a_list_does_not_take_the_good_ones_with_it(reader, monkeypatch, way, odd):
    monkeypatch.setattr(parse, "_read", lambda data, templates=None: json.loads(json.dumps(parse.read_setup(data, templates))))  # not in a child
    document = deepcopy(GOOD)
    for path in sorted(LISTS, key=len, reverse=True):  # in every list at once, before and after what is good
        at(document, path[:-1])[path[-1]] = [ODD[odd], *at(document, path), ODD[odd]]
    for step in GOOD if way == "chat" else (None,):  # the chat asks for one step at a time
        part = {**GOOD, step: document[step]} if step else document
        shown = json.dumps([field["proposed"] for field in fields(opened(reader, way, part)).values()])
        for path in (path for path in LISTS if step in (None, path[0])):
            for one in at(GOOD, path):
                text = one if isinstance(one, str) else one.get("number") or one.get("milestone") or one.get("name") or one["title"]
                assert json.dumps(text)[1:-1] in shown, (path, odd)


@pytest.mark.parametrize("way, odd", [*((way, odd) for way in ("file", "one") for odd in ("number", "true", "nested", "strange", "huge", "text")), *((way, odd) for way in ("file", "one", "text", "chat") for odd in ("null", "long" if way == "one" else "empty"))])
def test_an_odd_value_in_any_place_can_be_opened(reader, monkeypatch, way, odd):
    """In place of a list, of its only entry, of one detail and of a whole section."""
    monkeypatch.setattr(parse, "_read", lambda data, templates=None: json.loads(json.dumps(parse.read_setup(data, templates))))
    places = [*LISTS, *((*path, 0) for path in LISTS), ("services", "offerings", 0, "name"), ("services", "offerings", 0, "match_criteria"),
              ("services", "offerings", 0, "pricing_table", 0, "estimate"), ("services", "offerings", 0, "pricing_table", 0, "milestone"),
              ("experience", "past_performance", 0, "client_name"), ("experience", "past_performance", 0, "may_name_client"), ("experience", "past_performance", 0, "title"), ("account", "person"),
              ("account", "person", "phones", 0, "number"), ("account", "person", "full_name"), ("services", "commercial", "default_billing_rate"), ("services", "offerings", 0, "default_billing_rate"), ("business", "identity"), ("services", "commercial", "payment_terms", "hourly")]
    for path in places:
        if way == "chat" and odd == "null" and len(path) == 2 and len(GOOD[path[0]]) == 1:
            continue  # nothing is left to read then, and the chat says so
        shown = json.dumps(list(fields(opened(reader, way, put(path, ODD.get(odd, "call us")))).values()))
        # What stands beside it is there. In the place of all services there is no other one.
        assert way == "chat" or ("Second thing" if path != ("services", "offerings") else "Shop network") in shown, (path, odd)


@pytest.mark.parametrize("number", ["NaN", "Infinity", "1e999", "9" * 5000])
def test_a_number_that_is_none_is_refused_with_a_sentence(reader, number):
    text = sheet(GOOD).replace("1200", number)
    assert sent(reader, "one", GOOD).status_code in (200, 201)
    answer = reader.client.post(ROOT, data={"text": text})
    assert answer.status_code == 422 and isinstance(answer.json()["detail"], str)


@pytest.mark.parametrize("path, value", [
    (("services", "offerings", 0, "pricing_table"), [5, None, True, ["x"], {"milestone": "Setup", "estimate": True}, {"milestone": 5, "estimate": 5}, {"milestone": "Setup", "estimate": "call us"}]),
    (("services", "offerings", 0, "deliverables"), [5, None, {"a": 1}]), (("business", "identity", "address_lines"), [None, 5]),
    (("facts", "facts"), [5]), (("experience", "past_performance", 0, "client_name"), ["Birch Market"])])
def test_a_read_that_is_stored_with_an_odd_value_opens_again(reader, db_session, monkeypatch, path, value):
    """As it was stored before such values were left out."""
    monkeypatch.setattr(parse, "_tidy", lambda value, example: value, raising=False)
    body = send(reader.client, ("answer.txt", sheet(put(path, value)).encode()), code=None)
    for _ in range(2):
        assert reader.client.get(f"{ROOT}/{body['id']}").status_code == 200
        assert reader.client.post(f"{ROOT}/{body['id']}/save-stated").status_code == 200
    skip(reader, body, paths=["source:1"])
    accept(reader.client, body, "source:1")
    again = asked_anew(review(reader, body))
    assert all(reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": [one], "edits": {}}).status_code < 500 for one in again)
    assert reader.client.get(f"{ROOT}/{body['id']}").status_code == 200


def test_a_price_as_text_is_still_a_price(reader):
    document = put(("services", "offerings", 0, "pricing_table"), [{"milestone": "Setup", "estimate": "1200"}])
    assert "1200" in json.dumps(opened(reader, "file", document)["sections"])
