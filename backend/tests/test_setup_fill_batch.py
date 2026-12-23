# ruff: noqa: F811 -- pytest fixtures
"""Several sources in, one review out, with the assistant's answers canned (17-08, sections 2 and 10)."""
import json
import re
from datetime import UTC, datetime, timedelta
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from sqlmodel import select

from app.core import auth
from app.core.config import get_settings
from app.models import Campaign, SetupFill
from app.services import hermes_client, settings_store, upload_guard
from app.services.setup_fill import (
    batch,
    extractor,
    fetch,
    jobs,
    retention,
    suggest,
    worker,
)
from app.services.setup_fill.suggest import Suggestions
from tests.settings_fixtures import (  # noqa: F401
    CLIENT_ORG,
    OLIVE,
    http,
    person,
    signed_in,
)
from tests.test_setup_fill_autofill import ROOT, block, member  # noqa: F401
from tests.test_setup_fill_extractor import quote
from tests.test_setup_fill_fetch import URL, mock, offline  # noqa: F401
from tests.test_setup_fill_website import HTML, page
from tests.test_setup_fill_worker import enabled  # noqa: F401

LEGAL = "business.identity.legal_name"
CSV = "name,description,target_client_profile,deliverables,exclusions,win_themes,pricing_method,billing_rate\r\n"
_FIELDS = {"account": "full_name", "business": "legal_name", "services": "offerings", "experience": "past_performance",
           "facts": "facts", "proposal": "visual_style"}


class Reader:
    """Stands in for the assistant. `answers` maps a group to an answer, or to a function of the text that was sent."""

    def __init__(self, client):
        self.client, self.answers, self.calls = client, {}, []

    def __call__(self, profile, system, user, model, **kwargs):
        name = "suggest" if model is Suggestions else next(key for key, field in _FIELDS.items() if field in model.model_fields)
        self.calls.append((name, user, kwargs["timeout"]))
        answer = self.answers.get(name, {})
        answer = answer(user) if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        return model.model_validate(answer)


@pytest.fixture
def reader(enabled, monkeypatch):
    fake = Reader(enabled)
    monkeypatch.setattr(hermes_client, "chat_json", fake)
    monkeypatch.setattr(auth, "organization_name", lambda organization_id: "Acme")
    return fake


def answer(document):
    return block({"format": "northstar-setup", "version": 1, **document})


def send(client, *files, texts=(), urls=(), code=None, **data):
    result = client.post(ROOT + "/batch", data={"texts": list(texts), "urls": list(urls), **data},
                         files=[("files", file) for file in files])
    assert code is None and result.status_code < 300 or result.status_code == code, result.text
    return result.json()


def finish(client, session, sent):
    assert worker.tick(session.bind)
    session.expire_all()
    body = client.get(f"{ROOT}/{sent['id']}").json()
    assert body["status"] == "completed", body
    return body


def fields(body):
    return {field["path"]: field for section in body["sections"] for field in section["fields"]}


def states(body):
    return [(source["name"], source["state"]) for source in body["sources"]]


def stored(session, body):
    session.expire_all()
    return session.get(SetupFill, UUID(body["id"]))


def site(monkeypatch, html=HTML):
    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    mock(monkeypatch, lambda request: page(html) if request.url.path == "/" else fetch.httpx.Response(404))


def test_the_whole_path(reader, db_session, monkeypatch):
    """Files, texts and a page in. Separate services out, guesses labelled, safe values saved, the rest skipped."""
    site(monkeypatch)
    about = ("Acme LLC. We run Network care on a monthly plan for shops. Backup checks for shops. We answer every call in person. "
             "We rewired the harbor hall.")
    notes = "Acme sells Network care for schools: we tidy cabling. Acme prefers plain covers."

    def services(text):
        if about in text and notes in text:
            return {"offerings": [
                quote({"name": "Network care", "description": "Network care for shops", "target_client_profile": "shops",
                       "default_pricing_method": "subscription"}, "Network care on a monthly plan for shops"),
                quote({"name": "Backup checks", "description": "Backup checks for shops"}, "Backup checks for shops"),
                quote({"name": "Network care", "description": "tidy cabling for schools", "target_client_profile": "schools"},
                      "Network care for schools: we tidy cabling")]}
        return {}

    reader.answers = {
        "business": {"legal_name": quote("Acme LLC", "Acme LLC")}, "services": services,
        "facts": lambda text: {"facts": [quote("We answer every call in person", "We answer every call in person")]}
        if about in text else {},
        "experience": lambda text: {"past_performance": [quote({"title": "Harbor hall", "summary": "We rewired the harbor hall"},
                                                               "We rewired the harbor hall")]} if about in text else {},
        "suggest": lambda text: {"services": [{"value": {"name": "Rewiring"}, "reason": "You wrote that you did this once.",
                                              "quotes": ["We rewired the harbor hall"]}]}}
    sent = send(reader.client, ("about.txt", about.encode()), ("photo.xlsx", b"x"), texts=[notes], urls=[URL])
    assert sent["path"] == "batch" and sent["status"] == "queued" and sent["source_name"] == "4 sources"
    assert states(sent) == [("about.txt", "waiting"), ("photo.xlsx", "failed"), ("Pasted text 1", "waiting"),
                            ("brightline.example", "waiting")]
    row = stored(db_session, sent)
    assert [item["id"] for item in json.loads(row.source_text)] == [1, 3, 4] and row.result_json["reads"] == 4
    body = finish(reader.client, db_session, sent)
    assert states(body)[0] == ("about.txt", "read") and states(body)[3] == ("brightline.example", "read")
    found = fields(body)
    names = {field["proposed"]["name"]: field for path, field in found.items() if path.startswith("services.offerings")}
    assert set(names) == {"Network care (shops)", "Network care (schools)", "Backup checks", "Rewiring"}
    assert names["Rewiring"]["origin"] == names["Rewiring"]["hold"] == "guess"
    assert names["Rewiring"]["basis"] == ["We rewired the harbor hall"]
    assert names["Network care (shops)"]["source_ids"] == [1] and names["Network care (schools)"]["source_ids"] == [3]
    row = stored(db_session, sent)
    assert row.source_text is None and "work" not in row.result_json
    pages = [text for name, text, _ in reader.calls if "teaching materials" in text]
    assert pages and not any(about in text or notes in text for text in pages)

    saved = fields(reader.client.post(f"{ROOT}/{sent['id']}/save-stated").json())
    legal = saved[LEGAL]
    assert legal["hold"] == "conflict" and {tuple(side["source_ids"]) for side in legal["options"]} == {(1,), (4,)}
    services_now = {field["proposed"]["name"]: field for path, field in saved.items() if re.fullmatch(r"services\.offerings\[\d\]", path)}
    assert services_now["Backup checks"]["hold"] == "rate_needed" and services_now["Rewiring"]["decision"] is None
    assert db_session.exec(select(Campaign).where(Campaign.kind == "offering")).all() == []
    fact = next(field for path, field in saved.items() if path.startswith("facts.facts"))
    assert fact["decision"]["state"] == "saved" and fact["decision"]["automatic"]
    reader.client.post(f"{ROOT}/{sent['id']}/skip", json={"all": True})
    done = reader.client.post(f"{ROOT}/{sent['id']}/apply", json={"accept": ["services.commercial.default_billing_rate"],
                               "edits": {"services.commercial.default_billing_rate": 90}})
    assert done.status_code == 200, done.text
    db_session.expire_all()
    assert {row.name for row in db_session.exec(select(Campaign).where(Campaign.kind == "offering"))} == {
        "Network care (shops)", "Network care (schools)", "Backup checks"}
    again = fields(reader.client.get(ROOT + "/latest").json())
    guess = next(field for field in again.values() if field["origin"] == "guess" and field["path"].startswith("services"))
    assert guess["decision"]["state"] == "skipped"


def test_a_ready_answer_and_a_csv_need_no_assistant(reader, db_session):
    reply = answer({"business": {"identity": {"legal_name": "Acme LLC", "website": "https://acme.test"}},
                    "facts": {"facts": ["We work in English."]}})
    body = send(reader.client, ("services.csv", (CSV + "Backup checks,We check backups,Shops,Report,,,fixed_price,\r\n").encode()),
                texts=[reply])
    assert body["status"] == "completed" and reader.calls == []
    assert [(source["ours"], source["from_ai"]) for source in body["sources"]] == [(True, False), (True, True)]
    row = stored(db_session, body)
    assert row.result_json["reads"] == 0 and row.source_text is None
    saved = fields(reader.client.post(f"{ROOT}/{body['id']}/save-stated").json())
    assert saved[LEGAL]["decision"]["state"] == saved["business.identity.website"]["decision"]["state"] == "saved"
    assert saved["services.offerings[0]"]["hold"] == "rate_needed"


def test_an_answer_in_an_uploaded_file_waits_and_in_a_page_is_plain_text(reader, db_session, monkeypatch):
    reply = answer({"facts": {"facts": ["We work in English."]}})
    body = send(reader.client, ("reply.md", reply.encode()))
    assert body["status"] == "completed" and body["sources"][0]["from_ai"] and not body["sources"][0]["ours"]
    saved = fields(reader.client.post(f"{ROOT}/{body['id']}/save-stated").json())
    assert saved["facts.facts[0]"]["hold"] == "whose" and saved["facts.facts[0]"]["decision"] is None
    reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": ["source:1"]})
    assert fields(reader.client.get(f"{ROOT}/{body['id']}").json())["facts.facts[0]"]["decision"]["state"] == "saved"

    site(monkeypatch, HTML.replace("<h1>", "<pre>" + reply + "</pre><h1>"))
    body = send(reader.client, urls=[URL])
    assert body["status"] == "queued" and not any(path.startswith("facts") for path in fields(body))
    assert not any(path.startswith("facts") for path in fields(finish(reader.client, db_session, body)))


def test_one_bad_value_keeps_its_neighbors(reader):
    body = send(reader.client, texts=[answer({"business": {"identity": {"legal_name": "Acme LLC", "colors": {"primary": "red"}}},
                                             "facts": {"facts": ["We work in English.", "x" * 5000]}})])
    found = fields(body)
    assert found[LEGAL]["status"] == "empty" and found["business.identity.colors"]["status"] == "invalid"
    assert found["facts.facts[0]"]["status"] == "new_item"
    assert sum(field["status"] == "invalid" for path, field in found.items() if path.startswith("facts")) == 1


def test_one_source_fails_or_all_of_them(reader, db_session):
    body = send(reader.client, ("sheet.xlsx", b"x"), texts=["Acme LLC"])
    assert body["sources"][0]["message"] == "Save the sheet as CSV and upload that." and body["status"] == "queued"
    detail = send(reader.client, ("sheet.xlsx", b"x"), ("empty.txt", b"  "), code=422)["detail"]
    assert detail["message"].startswith("None of this could be read. sheet.xlsx: Save the sheet")
    assert [source["name"] for source in detail["sources"]] == ["sheet.xlsx", "empty.txt"]
    assert len(db_session.exec(select(SetupFill)).all()) == 1


def test_counts_and_sizes_are_refused_before_anything_is_read(reader, db_session, monkeypatch):
    monkeypatch.setattr(batch.sources, "text_of", lambda *_: pytest.fail("Nothing is read"))
    assert send(reader.client, texts=["a"] * 11, code=422)["detail"] == "Add up to 10 files and texts at once."
    assert send(reader.client, urls=["a.test"] * 4, code=422)["detail"] == "Add up to 3 web addresses at once."
    assert send(reader.client, texts=["  "], code=422)["detail"] == "Add a file, some text or a web address."
    monkeypatch.setattr(batch, "MAX_BYTES", 5)
    assert "at once" in send(reader.client, texts=["123456"], code=413)["detail"]
    assert db_session.exec(select(SetupFill)).all() == []


def taken(*lengths, kinds="p"):
    result = []
    for number, length in enumerate(lengths, 1):
        one = batch._Taken(number, {"p": "paste", "u": "url"}[kinds[(number - 1) % len(kinds)]], str(number))
        one.text, one.model = "x" * length, True
        result.append(one)
    return result


def test_windows():
    assert len(batch._windows(taken(*[900] * 10))) == 1  # ten notes are one read
    assert batch._windows(taken(41_000))[1]["parts"] == [[1, 39_000, 41_000]]
    for sources in (taken(160_000, 160_000), taken(*[24_000] * 10, kinds="pu"), taken(120_001, 119_999, kinds="pu"),
                    taken(*[17_000] * 13, kinds="puu")):
        windows = batch._windows(sources)
        assert len(windows) <= 8
        kinds = {one.read.id: one.read.kind for one in sources}
        for window in windows:
            assert sum(end - start for _, start, end in window["parts"]) <= extractor.WINDOW
            assert {kinds[key] == "url" for key, _, _ in window["parts"]} == {window["page"]}
        for one in sources:
            seen = {at for window in windows for key, start, end in window["parts"] if key == one.read.id for at in range(start, end)}
            assert len(seen) == len(one.text)
    cut = taken(170_000, 100_000, 10)
    batch._windows(cut)
    assert [len(one.text) for one in cut] == [160_000, 80_000, 0]
    assert cut[0].read.message == "Only the first 160,000 characters were read." and cut[1].read.state == "partly"
    assert cut[2].read.state == "failed" and cut[2].read.message == batch.NOT_REACHED


def used(session, reads, **more):
    now = datetime.now(UTC)
    session.add(SetupFill(id=uuid4(), organization_id=CLIENT_ORG, membership_id=uuid4(), path="batch", status="completed",
                          source_kind="paste", source_sha256="1" * 64, source_chars=1, scope=["master"], warnings=[],
                          result_json={"sections": [], "reads": reads}, created_at=now, updated_at=now, **more))
    session.commit()


def test_reads_are_counted_by_their_work(reader, db_session):
    used(db_session, 36)
    body = send(reader.client, texts=["Acme LLC"])  # a window and its suggestions
    assert stored(db_session, body).result_json["reads"] == 2
    message = send(reader.client, texts=["Acme " + "x" * 90_000], code=429)["detail"]["message"]
    assert message == ("This is more than we can read today. There is room for about 40,000 more characters. "
                       "Remove something, or try again tomorrow.")
    used(db_session, 2)
    assert "used today's file reads" in send(reader.client, texts=["Something else"], code=429)["detail"]["message"]


def test_without_a_plan_only_the_assistant_is_missing(reader, monkeypatch):
    monkeypatch.setattr(auth, "organization_entitlement", lambda org: None)
    assert send(reader.client, texts=["Acme LLC"], code=402)["detail"]["code"] == "plan_required"
    body = send(reader.client, texts=[answer({"facts": {"facts": ["We work in English."]}}), "Acme LLC"])
    assert body["status"] == "completed" and states(body) == [("Pasted text 1", "read"), ("Pasted text 2", "failed")]
    assert "Choose a plan" in body["sources"][1]["message"]


def test_the_same_request_twice_is_one_read(reader, db_session):
    first = send(reader.client, texts=["Acme LLC"])
    assert send(reader.client, texts=["Acme LLC"])["id"] == first["id"]
    assert send(reader.client, texts=["Acme LLC."])["id"] != first["id"]


def test_no_reader(member):
    detail = send(member, texts=["Acme LLC"], code=422)["detail"]
    assert detail["message"] == "Pasted text 1: " + jobs.NO_READER


def test_a_restart_keeps_what_was_read(reader, db_session, monkeypatch):
    body = send(reader.client, texts=["Acme LLC. We answer every call in person."])
    reader.answers = {"business": {"legal_name": quote("Acme LLC", "Acme LLC")}}
    save, saves = batch._save, []

    def stop(session, row, **more):
        save(session, row, **more)
        saves.append(1)
        if len(saves) == 6:
            raise KeyboardInterrupt  # the process ends

    monkeypatch.setattr(batch, "_save", stop)
    with pytest.raises(KeyboardInterrupt):
        worker.tick(db_session.bind)
    monkeypatch.setattr(batch, "_save", save)
    row = stored(db_session, body)
    assert row.status == "running" and len(row.result_json["work"]["done"]) == 6
    # As if only the first three had been kept before the stop.
    work = row.result_json["work"]
    kept = [key for key in work["done"] if key[1] != 4]
    row.result_json = {**row.result_json, "work": {**work, "done": kept}}
    db_session.commit()
    worker.recover(db_session.bind)
    reader.calls.clear()
    reader.answers["facts"] = {"facts": [quote("We answer every call in person", "We answer every call in person")]}
    found = fields(finish(reader.client, db_session, body))
    assert [name for name, _, _ in reader.calls if name != "suggest"] == ["facts"]
    assert found[LEGAL]["proposed"] == "Acme LLC" and "facts.facts[0]" in found
    assert stored(db_session, body).result_json["reads"] == 2


def test_text_is_cleared_when_everything_fails_and_errors_stay_private(reader, db_session, caplog):
    body = send(reader.client, texts=["Private words"])
    reader.answers = dict.fromkeys([*_FIELDS, "suggest"], hermes_client.HermesError("Private words"))
    worker.tick(db_session.bind)
    row = stored(db_session, body)
    assert row.status == "failed" and row.source_text is None and "work" not in row.result_json
    assert "Private words" not in reader.client.get(f"{ROOT}/{body['id']}").text + caplog.text
    assert reader.client.get(ROOT + "/latest").status_code == 404
    assert [name for name, _, _ in reader.calls].count("suggest") == 0


def test_one_failed_call_leaves_its_source_partly_read(reader, db_session):
    reader.answers = {"services": hermes_client.HermesError("x"), "business": {"legal_name": quote("Acme LLC", "Acme LLC")}}
    body = finish(reader.client, db_session, send(reader.client, texts=["Acme LLC"]))
    assert states(body) == [("Pasted text 1", "partly")] and body["sources"][0]["message"] == batch.PART_FAILED
    assert fields(body)[LEGAL]["proposed"] == "Acme LLC"


def test_a_quote_across_two_sources_is_not_a_quote(reader, db_session):
    reader.answers = {"facts": {"facts": [quote("We work in English daily", "in English daily"),
                                          quote("We work nights", "We work nights")]}}
    body = finish(reader.client, db_session, send(reader.client, texts=["We work nights. We work in English", "daily we do"]))
    assert [field["proposed"] for path, field in fields(body).items() if path.startswith("facts")] == ["We work nights"]


def test_the_time_for_a_read_is_limited(reader, db_session, monkeypatch):
    monkeypatch.setattr(batch, "READ_SECONDS", 4.5)

    def slow(text):
        sleep(2.8)
        return {"legal_name": quote("Acme LLC", "Acme LLC")}

    reader.answers = {name: (lambda text: sleep(2.8) or {}) for name in _FIELDS} | {"business": slow}
    began = monotonic()
    body = finish(reader.client, db_session, send(reader.client, texts=["Acme LLC"]))
    assert monotonic() - began < 6 and body["sources"][0]["message"] == batch.OUT_OF_TIME
    assert states(body) == [("Pasted text 1", "partly")] and LEGAL in fields(body)
    assert len(reader.calls) == 3 and all(limit <= 2.25 for _, _, limit in reader.calls)


def test_a_slow_file_ends_at_the_deadline_and_the_rest_is_kept(reader, monkeypatch):
    real = batch.sources.text_of

    def text_of(name, data):
        if name == "slow.txt":
            sleep(1.2)
            raise batch.HTTPException(422, "This file is too complex.")
        return real(name, data)

    monkeypatch.setattr(batch.sources, "text_of", text_of)
    monkeypatch.setattr(batch, "TAKE_IN_SECONDS", 1)
    body = send(reader.client, ("first.csv", (CSV + "Backup checks,We check backups,Shops,Report,,,fixed_price,\r\n").encode()),
                ("slow.txt", b"a"), ("later.txt", b"b"))
    assert states(body) == [("first.csv", "read"), ("slow.txt", "failed"), ("later.txt", "failed")]
    assert {source["message"] for source in body["sources"][1:]} == {batch.TOO_LONG}


def test_one_deadline_for_every_document():
    slots = [upload_guard._PARSE_SLOTS.acquire(blocking=False) for _ in range(upload_guard.PARSE_MAX_CONCURRENT)]
    try:
        with upload_guard.read_by(monotonic() + 1.6):
            began = monotonic()
            with pytest.raises(upload_guard.ParserBusy):
                upload_guard.run_parse_worker(b"{}", {"mode": "setup", "max_chars": 10}, too_complex="x", not_now="y")
            assert monotonic() - began > 1.4  # longer than the usual second: a busy parser is waited for
    finally:
        for held in slots:
            if held:
                upload_guard._PARSE_SLOTS.release()
    assert upload_guard._READ_BY.get() is None
    with upload_guard.read_by(monotonic() - 1), pytest.raises(upload_guard.UploadRejected):
        upload_guard.run_parse_worker(b"text", {"mode": "setup", "max_chars": 10}, too_complex="x", not_now="y")


def test_a_page_gives_guesses_and_no_company_details_from_its_text(reader, db_session, monkeypatch):
    site(monkeypatch, "<html><head><title>Brightline Print | Home</title></head><body><p>" + "We print posters. " * 20
         + "</p></body></html>")
    body = finish(reader.client, db_session, send(reader.client, urls=[URL + "?token=private"]))
    assert "business" not in [name for name, _, _ in reader.calls]
    name = fields(body)["business.identity.prepared_by"]
    assert name["origin"] == name["hold"] == "guess" and not name["default_accept"] and name["note"].startswith("From your page title")
    row = stored(db_session, body)
    assert body["sources"][0]["name"] == "brightline.example" and "private" not in json.dumps(row.result_json)


def test_what_is_near_a_detail_names_everyone_there(reader, db_session):
    text = ("Acme LLC, One Elm St, Salem\n" + "." * 1200 + "\nPrepared for: Jane Smith\nOwner Person, Director, 503 555 0188, "
            "bob.jones@birch.test\n" + "." * 1200 + "\nBirch IT, Two Oak St, Salem")
    reader.answers = {"business": {"legal_name": quote("Acme LLC", "Acme LLC"), "address_lines": quote(["Two Oak St", "Salem"], "Two Oak St, Salem"),
                                   "prepared_by": quote("Birch IT", "Birch IT")},
                      "account": {"title": quote("Director", "Director")}}
    row = stored(db_session, finish(reader.client, db_session, send(reader.client, ("mixed.txt", text.encode()))))
    near = row.result_json["near"]
    assert near["business.identity.address_lines"][0]["names"] == ["Birch IT"]
    assert near["account.person.title"][0]["names"] == ["Owner Person", "Jane Smith", "bob jones"]
    assert set(row.result_json["about"]["1"]["mentions"]) == {"Acme", "Acme LLC", "Birch IT", "Owner Person"}


def test_a_dropped_clients_name_still_restricts_every_text(reader, db_session):
    """Findings 2 and 3 of 17-08, 13, from the reading to the saving."""
    text = "We rebuilt the network for a grocer. Birch Market is happy with us."
    reader.answers = {
        "experience": {"past_performance": [quote({"title": "Shop network", "client_type": "Grocer", "client_name": "Birch Market Holdings",
                                                   "summary": "We rebuilt the network"}, "We rebuilt the network for a grocer")]},
        "facts": {"facts": [quote("Birch Market Holdings is happy with us", "is happy with us"),
                            quote("Birch Market is happy with us", "Birch Market is happy with us")]}}
    body = finish(reader.client, db_session, send(reader.client, texts=[text]))
    assert stored(db_session, body).result_json["clients"] == ["Birch Market Holdings"]
    reader.answers["experience"]["past_performance"][0]["value"]["client_name"] = "Birch Market Inc"
    body = finish(reader.client, db_session, send(reader.client, texts=[text + " "]))
    saved = fields(reader.client.post(f"{ROOT}/{body['id']}/save-stated").json())
    assert next(field for path, field in saved.items() if path.startswith("facts"))["hold"] == "client_named"


def test_a_batch_is_its_members_own(reader, signed_in, db_session):
    body = send(reader.client, texts=[answer({"facts": {"facts": ["We work in English."]}})])
    other = signed_in(person("owner", CLIENT_ORG))
    assert other.get(f"{ROOT}/{body['id']}").status_code == other.get(ROOT + "/latest").status_code == 404
    assert other.post(f"{ROOT}/{body['id']}/apply", json={"accept": ["facts.facts[0]"]}).status_code == 404
    assert reader.client.get(ROOT + "/latest").json()["id"] == body["id"]


def test_the_logo_of_a_batch_is_cleaned_up(db_session):
    old = datetime.now(UTC) - timedelta(days=8)
    used(db_session, 1, attachment=b"png", attachment_type="image/png", finished_at=old)
    row = db_session.exec(select(SetupFill)).one()
    row.result_json = {"sections": [{"id": "business.identity", "step": "business", "title": "x", "state": "ready", "fields": [
        {"path": retention.LOGO, "label": "x", "status": "empty", "confidence": "high", "preview": "data:x"}]}], "reads": 1}
    db_session.commit()
    assert retention.sweep(db_session) == 1
    db_session.expire_all()
    row = db_session.exec(select(SetupFill)).one()
    assert row.attachment is None and row.result_json["sections"][0]["fields"][0]["preview"] is None and row.result_json["reads"] == 1


def test_suggestions_never_mix_a_file_and_a_page(reader, db_session, monkeypatch):
    """Finding 1 of 17-08, 13: a project that only a file names is not in the call about pages, and the other way round."""
    site(monkeypatch)
    title = {"about.txt": "Harbor cabling", "page": "Practical teaching materials"}

    def projects(text):
        name = title["about.txt"] if "Harbor" in text else title["page"]
        return {"past_performance": [quote({"title": name, "summary": name}, name)]}

    reader.answers = {"experience": projects}
    finish(reader.client, db_session, send(reader.client, ("about.txt", b"Acme did Harbor cabling last year."), urls=[URL]))
    own, pages = [text for name, text, _ in reader.calls if name == "suggest"]
    assert title["about.txt"] in own and title["page"] not in own
    assert title["page"] in pages and title["about.txt"] not in pages
    for text in (own, pages):
        assert not any(name in text.split("Already known")[0] for name in title.values())  # untrusted, so below our words


def test_settings_are_read_for_the_right_workspace(reader, db_session):
    settings_store.merge_group(db_session, CLIENT_ORG, "identity", lambda _: {"legal_name": "Acme LLC"}, actor=OLIVE)
    db_session.commit()
    body = send(reader.client, texts=[answer({"business": {"identity": {"legal_name": "Acme LLC"}}})])
    assert fields(body)[LEGAL]["status"] == "same" and suggest.MAX_GUESSES == 12
