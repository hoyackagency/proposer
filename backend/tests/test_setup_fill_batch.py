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
             "We rewired the harbor hall. hello@acme.example")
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
    assert set(names) == {"Network care (shops)", "Network care (schools)", "Backup checks"}
    assert names["Network care (shops)"]["source_ids"] == [1] and names["Network care (schools)"]["source_ids"] == [3]
    row = stored(db_session, sent)
    assert row.source_text is None and "work" not in row.result_json
    pages = [text for name, text, _ in reader.calls if "teaching materials" in text]
    assert pages and not any(about in text or notes in text for text in pages)

    saved = fields(reader.client.post(f"{ROOT}/{sent['id']}/save-stated").json())
    assert saved[LEGAL]["decision"]["state"] == "saved" and saved[LEGAL]["proposed"] == "Acme LLC"  # the page waits for its answer
    services_now = {field["proposed"]["name"]: field for path, field in saved.items() if re.fullmatch(r"services\.offerings\[\d\]", path)}
    assert services_now["Backup checks"]["hold"] == "rate_needed"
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
    facts = [field["proposed"] for path, field in fields(finish(reader.client, db_session, body)).items() if path.startswith("facts")]
    assert facts == ["We work in English."]  # only the one from before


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


# ---- after the review of 17-08, each from the reading to the saving ----

RATE, SERVICE, PROJECT = "services.commercial.default_billing_rate", "services.offerings[0]", "experience.past_performance[0]"


def save(client, body):
    result = client.post(f"{ROOT}/{body['id']}/save-stated")
    assert result.status_code == 200, result.text
    return fields(result.json())


def accept(client, body, *paths, code=200, edits=None):
    result = client.post(f"{ROOT}/{body['id']}/apply", json={"accept": list(paths), "edits": edits or {}})
    assert result.status_code == code, result.text
    return result.json()


def state(found, path):
    field = found[path]
    return field["decision"]["state"] if field["decision"] else field["hold"]


def past(session):
    session.expire_all()
    return {entry.title: entry for entry in settings_store.get_org_settings(session, CLIENT_ORG).writer.past_performance}


WORK = {"title": "Shop network", "client_name": "Birch Market", "client_type": "Grocer", "summary": "We rebuilt the shop network"}


def test_a_complete_project_is_saved_without_a_click(reader, db_session):
    body = send(reader.client, texts=[answer({"experience": {"past_performance": [WORK]}})])
    assert state(save(reader.client, body), PROJECT) == "saved" and past(db_session)["Shop network"].summary == WORK["summary"]
    text = "We rebuilt the till system for a grocer."
    reader.answers = {"experience": {"past_performance": [quote({"title": "Till system", "client_type": "grocer", "summary": text}, text)]}}
    body = finish(reader.client, db_session, send(reader.client, texts=[text]))
    found = save(reader.client, body)
    assert "Till system" in past(db_session) and not any(
        field["hold"] for path, field in found.items() if path.startswith("experience"))


def test_the_client_rules_hold_from_the_reading_to_the_undo(reader, db_session):
    """Findings 2 to 5 of 17-08, 13."""
    named = "Birch Market trusts us with every shop."
    body = send(reader.client, texts=[answer({
        "experience": {"past_performance": [{**WORK, "may_name_client": True, "outcomes": ["Birch Market now has one network."]},
                                            {**WORK, "title": "Till repair", "summary": "New tills for Birch Market."}]},
        "facts": {"facts": [named]}})])
    permission, outcome, other = PROJECT + ".may_name_client", PROJECT + ".outcomes[0]", "experience.past_performance[1]"
    found = save(reader.client, body)
    assert [state(found, path) for path in (PROJECT, permission, outcome, other, "facts.facts[0]")] == [
        "saved", "permission", "client_named", "client_named", "client_named"]
    assert not past(db_session)["Shop network"].may_name_client
    accept(reader.client, body, permission)
    found = fields(reader.client.get(f"{ROOT}/{body['id']}").json())
    assert [state(found, path) for path in (outcome, other, "facts.facts[0]")] == ["saved", "client_named", "client_named"]
    undone = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"paths": [permission]})
    assert undone.status_code == 200 and undone.json()["refused"] == []
    entry = past(db_session)["Shop network"]
    assert (entry.may_name_client, entry.outcomes) == (False, [])
    # A permission that is saved already frees no text of a later read.
    accept(reader.client, body, permission)
    body = send(reader.client, texts=[answer({"facts": {"facts": [named, "Birch Market likes our tills."]}})])
    found = save(reader.client, body)
    assert {state(found, path) for path in found if path.startswith("facts")} == {"client_named"}


SIGNER = {"full_name": "Owner Person", "title": "Director", "email": "owner@acme.test"}


def signature(session):
    session.expire_all()
    return settings_store.get_org_settings(session, CLIENT_ORG).identity.signature


def test_the_signers_details_are_saved_with_the_name(reader, db_session):
    text = "Owner Person, Director, owner@acme.test"
    reader.answers = {"account": {key: quote(value, value) for key, value in SIGNER.items()}}
    body = finish(reader.client, db_session, send(reader.client, texts=[text]))
    assert {field["status"] for field in fields(body).values()} == {"empty"}
    found = save(reader.client, body)
    assert {state(found, f"account.person.{key}") for key in SIGNER} == {"saved"}
    saved = signature(db_session)
    assert (saved.name, saved.title, saved.email) == tuple(SIGNER.values())


def test_a_yes_to_the_whole_signer_card(reader, db_session):
    phones = [{"number": "503 555 0188", "label": "Office"}]
    body = send(reader.client, ("reply.md", answer({"account": {"person": {**SIGNER, "phones": phones, "scheduling_url": "call me"}}}).encode()))
    found = save(reader.client, body)
    paths = [f"account.person.{key}" for key in ("full_name", "title", "phones")]
    assert [state(found, path) for path in paths] == ["whose"] * 3 and signature(db_session) is None
    assert found["account.person.scheduling_url"]["status"] == "invalid"
    assert "full name" not in found["account.person.scheduling_url"]["invalid_reason"].lower()
    accept(reader.client, body, *paths)
    saved = signature(db_session)
    assert (saved.name, saved.title, saved.phones[0].number) == ("Owner Person", "Director", "503 555 0188")


def test_a_signer_without_a_name_is_asked_for_it(reader, db_session):
    body = send(reader.client, texts=[answer({"account": {"person": {"title": "Director"}}})])
    found = save(reader.client, body)
    assert found["account.person.title"]["status"] == "empty" and found["account.person.title"]["proposed"] == "Director"
    assert "account.person.full_name" not in found and state(found, "account.person.title") == "whose"
    assert found["account.person.title"]["invalid_reason"] == "Add the name of the person who signs proposals to save these."  # the card asks for the name as well
    assert "name" in str(accept(reader.client, body, "account.person.title", code=422)["detail"])
    accept(reader.client, body, "account.person.full_name", "account.person.title", edits={"account.person.full_name": "Owner Person"})
    saved = signature(db_session)
    assert (saved.name, saved.title) == ("Owner Person", "Director")


def test_the_name_for_details_that_are_the_owners_own_can_be_given_on_the_card(reader, db_session):
    reader.answers = {"account": {"email": quote("owner@acme.test", "owner@acme.test")}}
    body = finish(reader.client, db_session, send(reader.client, texts=["Write to owner@acme.test"]))
    found = save(reader.client, body)
    assert state(found, "account.person.email") == "detail" and "account.person.full_name" not in found
    accept(reader.client, body, "account.person.full_name", "account.person.email", edits={"account.person.full_name": "Owner Person"})
    saved = signature(db_session)
    assert (saved.name, saved.email) == ("Owner Person", "owner@acme.test")
    assert state(save(reader.client, body), "account.person.email") == "saved"


def test_details_of_another_business_beside_ours_wait(reader, db_session):
    text = ("Dear Acme,\nour offer is below.\nKind regards,\nBirch IT\nTwo Oak St\nSalem, OR 97301\nhttps://birch.test")
    reader.answers = {"business": {"address_lines": quote(["Two Oak St", "Salem, OR 97301"], "Two Oak St\nSalem, OR 97301"),
                                   "website": quote("https://birch.test", "https://birch.test")}}
    found = save(reader.client, finish(reader.client, db_session, send(reader.client, ("offer.txt", text.encode()))))
    company = [field for path, field in found.items() if path.startswith("business.identity")]
    assert company and not any(field["decision"] for field in company)
    db_session.expire_all()
    identity = settings_store.get_org_settings(db_session, CLIENT_ORG).identity
    assert not identity.address_lines and not identity.website


@pytest.mark.parametrize("ending", ["From: Dana Reed <dana@birch.test>", "Vendor: Birch IT", "Kind regards,\nDana Reed\nBirch IT"])
def test_a_sender_that_is_not_ours_counts_as_another_business(reader, db_session, ending):
    text = f"For Acme.\nTwo Oak St\nSalem, OR 97301\n{ending}"
    reader.answers = {"business": {"address_lines": quote(["Two Oak St", "Salem, OR 97301"], "Two Oak St\nSalem, OR 97301")}}
    found = save(reader.client, finish(reader.client, db_session, send(reader.client, texts=[text])))
    assert state(found, "business.identity.address_lines") == "whose"


def test_our_own_letter_is_not_another_business(reader, db_session):
    text = "Two Oak St\nSalem, OR 97301\nKind regards,\nDana Reed\nAcme"
    reader.answers = {"business": {"address_lines": quote(["Two Oak St", "Salem, OR 97301"], "Two Oak St\nSalem, OR 97301")}}
    found = save(reader.client, finish(reader.client, db_session, send(reader.client, texts=[text])))
    assert state(found, "business.identity.address_lines") == "saved"


def test_the_distance_is_counted_from_the_value_not_from_its_quote(reader, db_session):
    text = "Acme works in Salem.\n" + "." * 1500 + "\nBirch IT, Two Oak St, Salem"
    reader.answers = {"business": {"address_lines": quote(["Two Oak St", "Salem"], "Salem")}}
    body = finish(reader.client, db_session, send(reader.client, texts=[text]))
    assert state(save(reader.client, body), "business.identity.address_lines") == "whose"
    text = "Acme, One Elm St, Salem\n" + "." * 1500 + "\nBirch IT, One Elm St, Salem"
    reader.answers = {"business": {"address_lines": quote(["One Elm St", "Salem"], "One Elm St, Salem")}}
    body = finish(reader.client, db_session, send(reader.client, texts=[text]))
    assert len(stored(db_session, body).result_json["near"]["business.identity.address_lines"]) >= 2


@pytest.mark.parametrize("document", [
    {"services": {"offerings": ["Managed IT"]}}, {"services": {"offerings": "Managed IT"}},
    {"experience": {"past_performance": ["x"]}}, {"contracts": {"library": ["x"]}},
    {"account": {"person": {"full_name": "Owner Person", "phones": ["555 0100"]}}}, {"account": {"person": {"phones": [1]}}},
    {"experience": {"past_performance": [{**WORK, "client_name": ["Birch Market"]}]}},
    {"services": {"offerings": [{"name": "Audits", "default_pricing_method": ["fixed_price"]}]}},
    {"business": {"identity": {"legal_name": ["Acme LLC"]}}},
])
@pytest.mark.parametrize("together", [False, True])
def test_a_wrong_shape_spoils_only_itself(reader, document, together):
    if not together:
        alone = send(reader.client, texts=[answer(document)])
        assert alone["status"] == "completed" and "invalid" in {field["status"] for field in fields(alone).values()}
        return
    body = send(reader.client, texts=[answer({"facts": {"facts": ["We work in English."]}}), answer(document) + " "])
    assert body["status"] == "completed" and states(body) == [("Pasted text 1", "read"), ("Pasted text 2", "read")]
    assert state(save(reader.client, body), "facts.facts[0]") == "saved"


def test_a_source_that_cannot_be_combined_is_left_out_alone(reader, monkeypatch, caplog):
    combine = batch.combine.combine

    def odd(found, **more):
        if any(one.value == "Private words" for one in found):
            raise TypeError("Private words")
        return combine(found, **more)

    monkeypatch.setattr(batch.combine, "combine", odd)
    body = send(reader.client, texts=[answer({"facts": {"facts": ["We work in English."]}}), answer({"facts": {"facts": ["Private words"]}})])
    assert states(body) == [("Pasted text 1", "read"), ("Pasted text 2", "failed")] and body["sources"][1]["message"] == batch.NOT_USED
    assert [field["proposed"] for field in fields(body).values()] == ["We work in English."] and "Private words" not in caplog.text


def test_unseen_characters_are_not_stored(reader, db_session):
    body = send(reader.client, texts=[answer({"facts": {"facts": ["We work in Eng\u200blish.", "Guar\u00adanteed results", "A visit is $\u200b90"]}})])
    found = save(reader.client, body)
    assert [(field["proposed"], state(found, path)) for path, field in found.items()] == [
        ("We work in English.", "saved"), ("Guaranteed results", "commitment"), ("A visit is $90", "price")]


def test_a_page_with_little_text_says_so_at_its_own_row(reader, db_session, monkeypatch):
    site(monkeypatch, "<html><head><title>Brightline Print</title></head><body><p>Hello there</p></body></html>")
    body = finish(reader.client, db_session, send(reader.client, urls=[URL], texts=["Acme LLC"]))
    page_row = next(source for source in body["sources"] if source["kind"] == "url")
    assert page_row["state"] == "partly" and page_row["message"] and page_row["message"] not in body["warnings"]


def test_a_second_restart_without_progress_ends_with_what_was_read(reader, db_session):
    body = send(reader.client, texts=["Acme LLC. We answer every call in person."])
    reader.answers = {"business": {"legal_name": quote("Acme LLC", "Acme LLC")}}
    row = stored(db_session, body)
    finding = {"path": LEGAL, "value": "Acme LLC", "evidence": "Acme LLC", "source_ids": [1], "confidence": "high"}

    def stop(done, **more):
        """The process ends in the middle of a start."""
        work = row.result_json["work"]
        row.result_json = {**row.result_json, "work": {**work, "done": done, "found": [finding], **more}}
        row.status = "running"
        db_session.commit()
        worker.recover(db_session.bind)
        db_session.refresh(row)
        return row.status, row.attempts, row.result_json["work"].get("last", False)

    assert stop([[0, 0]], started=0) == ("queued", 1, False)
    assert stop([[0, 0], [0, 1]], started=1) == ("queued", 1, False)  # it got further, so it may try again
    assert stop([[0, 0], [0, 1]], started=2) == ("queued", 1, True)
    reader.calls.clear()
    body = finish(reader.client, db_session, body)
    assert reader.calls == [] and states(body) == [("Pasted text 1", "partly")] and fields(body)[LEGAL]["proposed"] == "Acme LLC"


# ---- a new read keeps what the last one left open ----

def test_a_second_read_does_not_ask_for_a_rate_that_was_skipped(reader, db_session):
    first = send(reader.client, texts=[answer({"services": {"offerings": [{"name": "Managed IT"}]}})])
    save(reader.client, first)
    assert reader.client.post(f"{ROOT}/{first['id']}/skip", json={"paths": [RATE]}).status_code == 200
    second = send(reader.client, texts=[answer({"services": {"offerings": [{"name": "Backups"}]}})])
    found = save(reader.client, second)
    assert state(found, RATE) == "skipped" and found[RATE]["proposed"] is None
    accept(reader.client, second, RATE, edits={RATE: 80})  # it can still be given
    db_session.expire_all()
    assert {row.name for row in db_session.exec(select(Campaign).where(Campaign.kind == "offering"))} == {"Managed IT", "Backups"}


def test_a_second_read_keeps_open_questions_and_waiting_services(reader, db_session):
    first = send(reader.client, texts=[answer({"services": {"offerings": [{"name": "Managed IT"}, {"name": "Audits"}]},
                                               "facts": {"facts": ["Reviews cost $90.", "We work in English."]}})])
    found = save(reader.client, first)
    assert [state(found, path) for path in (SERVICE, RATE, "facts.facts[0]", "facts.facts[1]")] == [
        "rate_needed", "rate_needed", "price", "saved"]
    second = send(reader.client, texts=[answer({"services": {"offerings": [{"name": "Backups"}]}, "facts": {"facts": ["We work in Salem."]}})])
    found = save(reader.client, second)
    assert reader.client.get(ROOT + "/latest").json()["id"] == second["id"]
    names = {field["proposed"]["name"] for path, field in found.items() if path.startswith("services.offerings")}
    assert names == {"Managed IT", "Audits", "Backups"} and len(second["sources"]) == 2
    facts = {field["proposed"]: state(found, path) for path, field in found.items() if path.startswith("facts")}
    assert facts == {"We work in Salem.": "saved", "Reviews cost $90.": "price", "We work in English.": "saved"}
    # The read that was carried on answers no more, and says why.
    moved = accept(reader.client, first, RATE, code=409, edits={RATE: 80})
    assert moved["detail"]["code"] == "fill_moved"
    accept(reader.client, second, RATE, edits={RATE: 80})
    db_session.expire_all()
    assert {row.name for row in db_session.exec(select(Campaign).where(Campaign.kind == "offering"))} == names
    english = next(path for path, field in found.items() if field["proposed"] == "We work in English.")
    undone = reader.client.post(f"{ROOT}/{second['id']}/undo", json={"paths": [english]})
    assert undone.json()["refused"] == []
    db_session.expire_all()
    assert settings_store.get_org_settings(db_session, CLIENT_ORG).writer.facts == ["We work in Salem."]


def test_reading_one_source_again_adds_to_the_read_it_belongs_to(reader, db_session):
    good, bad = "Reviews cost $90.", "We tidy cabling for shops."
    reader.answers = {"facts": lambda text: {"facts": [quote(good, good)]} if good in text else hermes_client.HermesError("x"),
                      "services": lambda text: hermes_client.HermesError("x") if bad in text else {}}
    first = finish(reader.client, db_session, send(reader.client, ("a.txt", b"Acme, hello@acme.example. " + good.encode()), ("b.txt", bad.encode())))
    assert "partly" in dict(states(first)).values()
    save(reader.client, first)
    reader.answers = {"services": {"offerings": [quote({"name": "Cabling", "description": bad}, bad)]}}
    again = finish(reader.client, db_session, send(reader.client, ("b.txt", bad.encode())))
    found = save(reader.client, again)
    assert sorted(states(again)) == [("a.txt", "partly"), ("b.txt", "read")]  # one call held both, so a.txt still lacks a part
    fact = next(path for path, field in found.items() if field["proposed"] == good)
    assert state(found, fact) == "price"  # that file is headed with our name and holds our address, and a price waits all the same
    service = next(field for path, field in found.items() if path == SERVICE)
    assert service["proposed"]["name"] == "Cabling" and service["hold"] in ("rate_needed", "whose")
    source = next(one["id"] for one in again["sources"] if one["name"] == "b.txt")
    assert service["source_ids"] == [source]


def test_an_answer_is_not_asked_for_twice(reader, db_session):
    document = {"services": {"offerings": [{"name": "Managed IT"}]}, "facts": {"facts": ["Reviews cost $90.", "Audits cost $80."]}}
    first = send(reader.client, texts=[answer(document)])
    save(reader.client, first)
    reader.client.post(f"{ROOT}/{first['id']}/skip", json={"paths": ["facts.facts[0]"]})
    second = send(reader.client, texts=[answer(document), "Acme LLC"])
    found = save(reader.client, finish(reader.client, db_session, second))
    facts = sorted((field["proposed"], state(found, path)) for path, field in found.items() if path.startswith("facts"))
    assert facts == [("Audits cost $80.", "price"), ("Reviews cost $90.", "skipped")]
    assert sum(path.startswith("services.offerings") for path in found) == 1


def test_an_earlier_read_that_cannot_be_carried_on_does_not_spoil_the_new_one(reader, monkeypatch, caplog):
    send(reader.client, texts=[answer({"facts": {"facts": ["Reviews cost $90."]}})])
    monkeypatch.setattr(batch.carry, "merge", lambda *args, **more: 1 / 0)
    body = send(reader.client, texts=[answer({"facts": {"facts": ["We work in Salem."]}})])
    assert body["status"] == "completed" and [field["proposed"] for field in fields(body).values()] == ["We work in Salem."]
    assert "ZeroDivisionError" in caplog.text


def test_two_reads_that_disagree_ask_which_is_right(reader, db_session):
    save(reader.client, send(reader.client, ("a.md", answer({"business": {"identity": {"legal_name": "Acme LLC"}}}).encode())))
    body = send(reader.client, ("b.md", answer({"business": {"identity": {"legal_name": "Acme Holdings Inc"}}}).encode()))
    assert save(reader.client, body)[LEGAL]["hold"] == "whose"
    accept(reader.client, body, "source:1", "source:2")
    field = save(reader.client, body)[LEGAL]
    assert field["hold"] == "conflict" and [side["value"] for side in field["options"]] == ["Acme Holdings Inc", "Acme LLC"]
    assert [side["source_ids"] for side in field["options"]] == [[1], [2]]
    assert states(body) == [("b.md", "read"), ("a.md", "read")]


def test_names_without_latin_letters_do_not_replace_each_other(reader, db_session):
    settings_store.merge_group(db_session, CLIENT_ORG, "commercial", lambda _: {"default_billing_rate": 90}, actor=OLIVE)
    db_session.commit()
    names, titles = ("\u4fee\u7406", "\u6e05\u6383"), ("\u5e97\u8217", "\u5b66\u6821")
    for name, title in zip(names, titles, strict=True):
        body = send(reader.client, texts=[answer({"services": {"offerings": [{"name": name}]},
                                                  "experience": {"past_performance": [{**WORK, "title": title}]}})])
        assert {field["status"] for field in fields(body).values() if field["proposed"] in ({"name": name},)} <= {"new_item"}
        found = save(reader.client, body)
        assert not any(field["hold"] for field in found.values()), found
    db_session.expire_all()
    rows = db_session.exec(select(Campaign).where(Campaign.kind == "offering")).all()
    assert {row.name for row in rows} == set(names) and len({row.offering_key for row in rows}) == 2
    assert set(past(db_session)) == set(titles)


# ---- two texts of one call that disagree ----

ONE = "Acme LLC, One Elm St, Salem, OR 97301. Signed by Jane Reed, Director."
TWO = "Acme Holdings Inc, Two Oak St, Boise, ID 83702. Signed by Bob Stone, Owner."
STREET, SIGNER_NAME = "business.identity.address_lines", "account.person.full_name"


def _both(text):
    """What the assistant finds in each text that is in the call."""
    here = [name for name in (ONE, TWO) if name in text]
    said = {ONE: ("Acme LLC", ["One Elm St", "Salem, OR 97301"], "Jane Reed", "Director"),
            TWO: ("Acme Holdings Inc", ["Two Oak St", "Boise, ID 83702"], "Bob Stone", "Owner")}
    return [said[one] for one in here]


def _two_firms(reader):
    reader.answers = {
        "business": lambda text: {"legal_name": [quote(name, name) for name, *_ in _both(text)],
                                  "address_lines": [quote(lines, ", ".join(lines)) for _, lines, *_ in _both(text)]},
        "account": lambda text: {"full_name": [quote(name, name) for *_, name, _ in _both(text)],
                                 "title": [quote(title, title) for *_, title in _both(text)]}}


@pytest.mark.parametrize("files", [False, True])
def test_two_texts_that_disagree_ask_which_is_right(reader, db_session, files):
    _two_firms(reader)
    sent = send(reader.client, ("one.txt", ONE.encode()), ("two.txt", TWO.encode())) if files else send(reader.client, texts=[ONE, TWO])
    body = finish(reader.client, db_session, sent)
    found = save(reader.client, body)
    assert len([name for name, _, _ in reader.calls if name == "business"]) == 1  # both were in one call
    if files:
        assert {state(found, path) for path in (LEGAL, SIGNER_NAME, STREET, "account.person.title")} == {"whose"}
        accept(reader.client, body, "source:1", "source:2")
        found = save(reader.client, body)
    for path, sides in ((LEGAL, ["Acme LLC", "Acme Holdings Inc"]), (SIGNER_NAME, ["Jane Reed", "Bob Stone"]),
                        (STREET, [["One Elm St", "Salem, OR 97301"], ["Two Oak St", "Boise, ID 83702"]]),
                        ("account.person.title", ["Director", "Owner"])):
        assert state(found, path) == "conflict", path
        assert [(side["value"], side["source_ids"]) for side in found[path]["options"]] == [(sides[0], [1]), (sides[1], [2])]
    db_session.expire_all()
    identity = settings_store.get_org_settings(db_session, CLIENT_ORG).identity
    assert not identity.address_lines and identity.signature is None


def test_a_new_answer_beside_the_saved_one_is_asked_and_only_once(reader, db_session):
    _two_firms(reader)
    first = save(reader.client, finish(reader.client, db_session, send(reader.client, texts=[ONE])))
    assert state(first, LEGAL) == "saved"
    body = finish(reader.client, db_session, send(reader.client, texts=[ONE + " ", TWO]))
    found = save(reader.client, body)
    assert state(found, LEGAL) == "conflict" and [side["value"] for side in found[LEGAL]["options"]] == ["Acme LLC", "Acme Holdings Inc"]

    def legal():
        db_session.expire_all()
        return settings_store.get_org_settings(db_session, CLIENT_ORG).identity.legal_name

    assert legal() == "Acme LLC"  # what is saved stays until a yes
    accept(reader.client, body, LEGAL, edits={LEGAL: "Acme Holdings Inc"})
    assert legal() == "Acme Holdings Inc"
    again = save(reader.client, finish(reader.client, db_session, send(reader.client, texts=[ONE + " ", TWO])))
    assert state(again, LEGAL) == "saved" and legal() == "Acme Holdings Inc"


def test_a_choice_typed_in_settings_answers_the_question_too(reader, db_session):
    _two_firms(reader)
    body = finish(reader.client, db_session, send(reader.client, texts=[ONE, TWO]))
    assert state(save(reader.client, body), LEGAL) == "conflict"
    settings_store.merge_group(db_session, CLIENT_ORG, "identity", lambda _: {"legal_name": "Acme LLC"}, actor=OLIVE)
    db_session.commit()
    for _ in range(2):
        assert state(save(reader.client, body), LEGAL) is None


@pytest.mark.parametrize("apart", [False, True])
def test_the_page_is_told_whether_the_answers_come_from_different_sources(reader, db_session, apart):
    ways = ("We bill hourly", "We bill a flat fee")
    reader.answers = {"proposal": lambda text: {"defaults": {"sold_as": [
        {"value": way, "evidence": said} for way, said in zip(("t_and_m", "fixed_price"), ways, strict=True) if said in text]}}}
    body = finish(reader.client, db_session, send(reader.client, texts=list(ways) if apart else [". ".join(ways)]))
    field = save(reader.client, body)["proposal.defaults.pricing_method"]
    assert field["hold"] == "conflict" and [side["source_ids"] for side in field["options"]] == ([[1], [2]] if apart else [[1], [1]])
    assert field["sources_disagree"] is apart
    assert all("sources_disagree" not in other for other in fields(body).values() if not other.get("options"))


# ---- a source that was read before ----

TEAM, AGAIN = "Team of 11 engineers based in Oregon", "Team has 11 engineers, all based in Oregon"


def _fact(values):
    """The assistant words a fact its own way each time, over the same quote."""
    return lambda text: {"facts": [quote(value, said) for value, said in values if said in text]}


def test_a_fact_of_a_source_read_before_is_not_added_in_other_words(reader, db_session):
    old, new = f"Acme. {TEAM}.", "Acme. We work in Salem."
    reader.answers = {"facts": _fact([(TEAM, TEAM)])}
    save(reader.client, finish(reader.client, db_session, send(reader.client, texts=[old])))
    reader.answers = {"facts": _fact([(AGAIN, TEAM), ("We work in Salem", "We work in Salem")])}
    body = finish(reader.client, db_session, send(reader.client, texts=[old, new]))
    save(reader.client, body)
    db_session.expire_all()
    assert settings_store.get_org_settings(db_session, CLIENT_ORG).writer.facts == [TEAM, "We work in Salem"]
    assert sorted(field["proposed"] for path, field in fields(body).items() if path.startswith("facts")) == [TEAM, "We work in Salem"]
    assert states(body) == [("Pasted text 1", "read"), ("Pasted text 2", "read")]


def test_a_source_that_was_read_fully_stays_read_when_a_later_read_fails(reader, db_session):
    old, new = f"Acme. {TEAM}.", "Acme. We work in Salem."
    reader.answers = {"facts": _fact([(TEAM, TEAM)])}
    save(reader.client, finish(reader.client, db_session, send(reader.client, ("old.txt", old.encode()))))
    reader.answers = {"facts": hermes_client.HermesError("x")}
    body = finish(reader.client, db_session, send(reader.client, ("old.txt", old.encode()), ("new.txt", new.encode())))
    assert states(body) == [("old.txt", "read"), ("new.txt", "partly")]
    assert [source["message"] for source in body["sources"]] == [None, batch.PART_FAILED]


def test_a_detail_that_waits_for_a_yes_is_not_saved_as_a_fact(reader, db_session):
    street, said = "410 Harbor Street, Suite 2, Galveston, TX 77550", "Avery Walker, Owner"
    text = f"{street}. {said}. Laptop setup: $95. Team of 11 engineers."
    reader.answers = {
        "business": {"address_lines": [quote(["410 Harbor Street, Suite 2", "Galveston, TX 77550"], street)]},
        "account": {"full_name": [quote("Avery Walker", said)], "title": [quote("Owner", said)]},
        "services": {"offerings": [quote({"name": "Laptop setup", "pricing_table": [{"milestone": "Laptop setup", "estimate": 95}]},
                                         "Laptop setup: $95")]},
        "facts": {"facts": [quote(value, value) for value in (street, said, "Laptop setup: $95", "Team of 11 engineers")]}}
    found = save(reader.client, finish(reader.client, db_session, send(reader.client, texts=[text])))
    assert state(found, STREET) == "whose" and state(found, SIGNER_NAME) == "whose"
    assert [field["proposed"] for path, field in found.items() if path.startswith("facts")] == ["Team of 11 engineers"]
    db_session.expire_all()
    assert settings_store.get_org_settings(db_session, CLIENT_ORG).writer.facts == ["Team of 11 engineers"]


def test_a_file_that_only_mentions_the_workspace_gives_nothing_before_a_yes(reader, db_session):
    name, fact = "Alder Row Pharmacy Limited", "Alder Row fills prescriptions for care homes"
    text = f"Request for Acme. The registered company name is {name}. {fact}."
    reader.answers = {"business": {"legal_name": [quote(name, name)]}, "facts": {"facts": [quote(fact, fact)]}}
    body = finish(reader.client, db_session, send(reader.client, ("quote-request.txt", text.encode())))
    found = save(reader.client, body)
    assert {path: state(found, path) for path in found} == {LEGAL: "whose", "facts.facts[0]": "whose"}
    db_session.expire_all()
    assert settings_store.get_org_settings(db_session, CLIENT_ORG).writer.facts == []


@pytest.mark.parametrize("kind", ["text and file", "two files", "two texts"])
def test_our_short_address_does_not_vouch_for_a_strangers_long_one(reader, db_session, kind):
    """What a request adds to our street or to our signer's name is never saved as ours."""
    ours = "Acme, 410 Harbor Street. Signed by Owner Person."
    theirs = "Request of Finch Holdings to Acme. 410 Harbor Street, Finch Holdings, Leeds. Signed by Owner Person Finch."
    street, long = ["410 Harbor Street"], ["410 Harbor Street", "Finch Holdings", "Leeds"]
    reader.answers = {
        "business": lambda text: {
            "prepared_by": [quote(name, name) for name, said in (("Acme", ours), ("Finch Holdings", theirs)) if said in text],
            "address_lines": [quote(lines, ", ".join(lines)) for lines, said in ((street, ours), (long, theirs)) if said in text]},
        "account": lambda text: {"full_name": [quote(name, name) for name, said in (
            ("Owner Person", ours), ("Owner Person Finch", theirs)) if said in text]}}
    files = {"text and file": [("request.txt", theirs)], "two files": [("ours.txt", ours), ("request.txt", theirs)], "two texts": []}[kind]
    texts = {"text and file": [ours], "two files": [], "two texts": [ours, theirs]}[kind]
    body = finish(reader.client, db_session, send(reader.client, *((name, text.encode()) for name, text in files), texts=texts))
    found = save(reader.client, body)
    if kind != "two texts":  # while the request waits, our own text stands. After a yes it is asked which is right.
        assert state(found, STREET) == state(found, SIGNER_NAME) == "saved"
        assert (found[STREET]["proposed"], found[SIGNER_NAME]["proposed"]) == (street, "Owner Person")
        accept(reader.client, body, "source:1" if kind == "text and file" else "source:2")
        found = save(reader.client, body)
    db_session.expire_all()
    identity = settings_store.get_org_settings(db_session, CLIENT_ORG).identity
    assert not identity.address_lines and identity.signature is None
    request = 1 if kind == "text and file" else 2  # files come before texts
    assert state(found, SIGNER_NAME) == "conflict" and [(side["value"], side["source_ids"]) for side in found[SIGNER_NAME]["options"]] == [
        ("Owner Person", [1, 2]), ("Owner Person Finch", [request])]  # the short one stands in both
    if kind == "two texts":  # a pasted text counts as ours, but the address stands beside the name of another business
        assert (state(found, STREET), found[STREET]["proposed"], found[STREET]["source_ids"]) == ("whose", long, [request])
    else:
        assert (state(found, STREET), found[STREET]["proposed"]) == ("conflict", street)
        assert [side["value"] for side in found[STREET]["options"]] == [street, long]


@pytest.mark.parametrize("text", [
    "To: Harbor Lane LLC\nWe need a website.", "To the Harbor Lane team,\nAlder Row needs a website.",
    "Dear friends at Harbor Lane,\nAlder Row needs a website. Harbor Lane is well known.", "For the attention of Harbor Lane. Harbor Lane did well.",
    "To Harbor Lane,\nAlder Row needs a website. We hope Harbor Lane can start in May.",
    "From: Alder Row To: Harbor Lane Subject: a website. Harbor Lane may answer by mail.",
    "Quote prepared for the Harbor Lane team by Alder Row. Harbor Lane pays in 30 days.", "Client: Harbor Lane LLC\nHarbor Lane pays in 30 days."])
def test_one_place_that_writes_to_us_is_enough(text):
    assert batch._written_to(["Harbor Lane LLC", "Birch IT"], text) == {"Harbor Lane LLC": True, "Birch IT": False}


@pytest.mark.parametrize("text", [
    "Harbor Lane LLC\n12 Quay Street\nWe build websites.", "Welcome to Harbor Lane.\nHarbor Lane builds websites.",
    "Their old shop was slow, so they came\nto Harbor Lane for help. Harbor Lane rebuilt it.", "Hello from Harbor Lane. We build websites.",
    "A quote from Harbor Lane\nTo: Alder Row Pharmacy\nHarbor Lane will build a website.",
    "Quote prepared by Harbor Lane for Alder Row. Why people come back to Harbor Lane: we answer."])
def test_our_own_paper_is_not_written_to_us(text):
    assert batch._written_to(["Harbor Lane"], text) == {"Harbor Lane": False}


@pytest.mark.parametrize("name, text", [("M\u00fcller Bau", "To Mueller Bau"), ("Mueller Bau", "Dear M\u00fcller Bau"), ("M\u00fcller Bau", "Dear Muller Bau")])
def test_a_name_with_an_umlaut_is_found_in_either_spelling(name, text):
    assert batch._written_to([name], text + "\nWe need a website.") == {name: True}


def test_a_name_that_opens_with_a_word_between_is_found():
    assert batch._written_to(["All Staff Co", "The Team Works"], "To All Staff Co\nFor: The Team Works") == {
        "All Staff Co": True, "The Team Works": True}


def test_a_letter_to_a_name_confirmed_later_is_not_ours(reader, db_session):
    """When the letter is read, nobody knows yet that Harbor Lane is this workspace."""
    fact, name = "We repair tills for care homes", "Harbor Lane IT Services Inc."
    text = f"To the {name} team. {fact}. We hope {name} can help."
    reader.answers = {"business": {"legal_name": [quote(name, name)]}, "facts": {"facts": [quote(fact, fact)]}}
    body = finish(reader.client, db_session, send(reader.client, ("letter.txt", text.encode())))
    settings_store.merge_group(db_session, CLIENT_ORG, "identity", lambda _: {"legal_name": name}, actor=OLIVE)
    db_session.commit()
    found = save(reader.client, body)
    db_session.expire_all()
    assert settings_store.get_org_settings(db_session, CLIENT_ORG).writer.facts == [] and state(found, "facts.facts[0]") == "whose"


@pytest.mark.parametrize("opening", ["Request to Acme from Finch Holdings", "Dear Acme, we are Finch Holdings", "Prepared for: ACME LLC",
                                     "Finch Holdings asks Acme for a quote. Acme may answer until Friday. We hope Acme can help"])
def test_a_file_that_is_only_addressed_to_us_is_not_ours(reader, db_session, opening):
    """The assistant may give our name alone, and the quote for it from our own text stands in the request as well."""
    ours, fact = "Acme, 410 Harbor Street.", "We repair tills for care homes"
    long = ["410 Harbor Street", "Finch Holdings", "Leeds"]
    theirs = f"{opening}. {', '.join(long)}. {fact}."
    reader.answers = {
        "business": lambda text: {"prepared_by": [quote("Acme", "Acme")], "address_lines": [quote(lines, ", ".join(lines)) for lines, said in (
            (["410 Harbor Street"], ours), (long, theirs)) if said in text]},
        "facts": lambda text: {"facts": [quote(fact, fact)] if theirs in text else []}}
    body = finish(reader.client, db_session, send(reader.client, ("request.txt", theirs.encode()), texts=[ours]))
    found = save(reader.client, body)
    db_session.expire_all()
    settings = settings_store.get_org_settings(db_session, CLIENT_ORG)
    assert settings.identity.address_lines == ["410 Harbor Street"] and settings.writer.facts == []  # ours, and nothing of theirs
    assert (state(found, STREET), found[STREET]["options"], state(found, "facts.facts[0]")) == ("saved", [], "whose")
    # Our own paper speaks of us in other places too.
    own = f"Welcome to Acme. Acme LLC works in Salem. {fact}. Write to hello@acme.example."
    reader.answers = {"business": {"prepared_by": [quote("Acme", "Acme")]}, "facts": {"facts": [quote(fact, fact)]}}
    found = save(reader.client, finish(reader.client, db_session, send(reader.client, ("own.txt", own.encode()))))
    assert "saved" in {state(found, path) for path in found if path.startswith("facts")}
