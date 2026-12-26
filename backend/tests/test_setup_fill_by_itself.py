# ruff: noqa: F811 -- pytest fixtures
"""A read that fills in the setup: saved by the server when it ends, never over a person's value, and undone at once (17-44)."""
import json
import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest
from sqlmodel import select

from app.core import auth
from app.models import Campaign
from app.services import settings_store
from app.services.setup_fill import by_itself, decide, screen
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import LEGAL, ROOT, answer, fields, finish, reader, send, site, stored  # noqa: F401
from tests.test_setup_fill_extractor import quote
from tests.test_setup_fill_fetch import URL, offline  # noqa: F401
from tests.test_setup_fill_worker import enabled  # noqa: F401

RATE, KIND, SIGNER = decide.RATE, "proposal.defaults.document_profile", "account.person.full_name"
WORDS = ("Pinemill Networks looks after computers. We charge $140 an hour.\n"
         "Managed IT support: $85 per user per month\nLaptop setup: $180 per laptop\n"
         "We guarantee a reply within 15 minutes. We rebuilt the network of Birch Market, a grocer, in a weekend. Net 15. Texas law. "
         "Dana Walker, Owner, signs. Write in short sentences. We work in Austin.")


@pytest.fixture(autouse=True)
def role(reader, monkeypatch):
    held, signed_in_as = SimpleNamespace(role="owner"), auth.resolve_membership
    monkeypatch.setattr(auth, "resolve_membership", lambda *args, membership_id=None, **more: held if membership_id else signed_in_as(*args, **more))
    return held


def settings(session):
    session.expire_all()
    return settings_store.get_org_settings(session, CLIENT_ORG)


def write(session, group, **values):
    settings_store.merge_group(session, CLIENT_ORG, group, lambda _: values, actor=OLIVE)
    session.commit()


def services(session):
    session.expire_all()
    return {row.name: row for row in session.exec(select(Campaign).where(Campaign.kind == "offering"))}


def answers(rate="We charge $140 an hour"):
    return {
        "account": {"full_name": quote("Dana Walker", "Dana Walker, Owner, signs"), "title": quote("Owner", "Dana Walker, Owner, signs")},
        "business": {"prepared_by": quote("Pinemill Networks", "Pinemill Networks looks after computers")},
        "services": {"commercial": {"default_billing_rate": quote(140 if rate.startswith("We") else 85, rate)},
                     "offerings": [quote({"name": "Managed IT support"}, "Managed IT support: $85 per user per month"),
                                   quote({"name": "Laptop setup"}, "Laptop setup: $180 per laptop")]},
        "facts": {"facts": [quote("We work in Austin", "We work in Austin"),
                            quote("We guarantee a reply within 15 minutes", "We guarantee a reply within 15 minutes")],
                  "rules": [quote("Write in short sentences", "Write in short sentences")]},
        "experience": {"past_performance": [quote({"title": "Network of Birch Market", "client_name": "Birch Market", "client_type": "grocer",
                                                   "summary": "We rebuilt the network of Birch Market, a grocer, in a weekend"},
                                                  "We rebuilt the network of Birch Market, a grocer, in a weekend")]}}


def found(body, words):
    return next(field for field in fields(body).values() if words in json.dumps(field["proposed"], ensure_ascii=False))


def test_it_is_saved_when_the_read_ends_and_one_undo_takes_it_out(reader, db_session):
    """Nobody calls anything after the read: the page may be closed."""
    reader.answers = answers()
    before = settings(db_session)
    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    now = settings(db_session)
    assert (now.identity.prepared_by, now.identity.signature.name, now.identity.signature.title) == ("Pinemill Networks", "Dana Walker", "Owner")
    assert now.commercial.default_billing_rate == 140 and now.writer.policies == ["Write in short sentences"]
    assert {name: row.default_billing_rate for name, row in services(db_session).items()} == {"Managed IT support": 140, "Laptop setup": 140}
    assert "85" in services(db_session)["Managed IT support"].default_pricing_table_json  # a price for a user, and no rate
    assert now.writer.facts == ["We work in Austin"]
    project = now.writer.past_performance[0]
    assert "Birch" not in project.title + project.summary and not project.may_name_client and "the client" in project.summary
    promise = found(body, "guarantee")
    assert promise["hold"] == "commitment" and promise["decision"] is None

    assert body["filled_in"] > 5
    write(db_session, "commercial", default_billing_rate=150)  # by the person, after the read
    undone = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True}).json()
    now = settings(db_session)
    assert (now.identity.prepared_by, now.identity.signature) == (before.identity.prepared_by, None) and now.writer.facts == [] and now.writer.past_performance == [] and now.writer.policies == []
    assert now.commercial.default_billing_rate == 150 and [one["path"] for one in undone["refused"]] == [RATE]
    assert not any(row.is_active for row in services(db_session).values())
    assert undone["fill"]["filled_in"] == 0  # the changed rate is the person's own now
    reader.client.post(f"{ROOT}/{body['id']}/save-stated")  # the page that is opened again puts nothing back
    assert settings(db_session).writer.facts == []
    out = [path for path, field in fields(undone["fill"]).items() if field["decision"] and field["decision"]["state"] == "undone"]
    back = reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": out})  # "Put it back"
    assert back.status_code == 200, back.text
    now = settings(db_session)
    assert now.identity.signature.name == "Dana Walker" and now.writer.facts == ["We work in Austin"] and "Birch" not in now.writer.past_performance[0].summary
    assert all(row.is_active for row in services(db_session).values())


def test_a_value_of_a_person_is_never_replaced(reader, db_session):
    reader.answers = answers()
    write(db_session, "commercial", default_billing_rate=95)
    write(db_session, "identity", prepared_by="Pinemill", signature={"name": "Casey Reed", "title": "", "email": None, "phones": [], "scheduling_url": None})
    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    now = settings(db_session)
    assert (now.identity.prepared_by, now.commercial.default_billing_rate) == ("Pinemill", 95)
    assert (now.identity.signature.name, now.identity.signature.title) == ("Casey Reed", "")  # Dana's title is not Casey's
    assert fields(body)[RATE]["hold"] == "replaces" and fields(body)[RATE]["current"] == 95


def test_a_price_for_a_user_is_never_the_rate_and_the_services_wait(reader, db_session):
    reader.answers = answers("Managed IT support: $85 per user per month")
    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    assert settings(db_session).commercial.default_billing_rate is None and services(db_session) == {}
    assert found(body, "Laptop setup")["hold"] == "rate_needed"


def test_an_undo_of_everything_takes_the_waiting_services_along_and_the_same_words_can_be_read_again(reader, db_session):
    def give_rate(rate):
        now = reader.client.get("/api/v1/settings").json()
        assert reader.client.patch("/api/v1/settings/commercial", headers={"If-Match": str(now["version"])},
                                   json={**now["settings"]["commercial"], "default_billing_rate": rate}).status_code == 200

    def decided(body):
        return {field["decision"] and field["decision"]["state"] for path, field in fields(body).items()
                if field["proposed"] and path in ("services.offerings[0]", "services.offerings[1]")}

    reader.answers = answers("Managed IT support: $85 per user per month")
    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    undone = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True}).json()["fill"]
    assert decided(undone) == {"undone"} and undone["filled_in"] == 0
    give_rate(120)
    reader.client.post(f"{ROOT}/{body['id']}/save-stated")
    assert services(db_session) == {} and settings(db_session).writer.facts == []  # a rate given later brings nothing back

    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))  # and nothing holds a new read
    assert settings(db_session).writer.facts == ["We work in Austin"] and settings(db_session).commercial.default_billing_rate == 120
    assert {name: row.default_billing_rate for name, row in services(db_session).items()} == {"Managed IT support": 120, "Laptop setup": 120}
    assert decided(body) == {"saved"}


def test_waiting_services_that_were_taken_out_wait_again_when_put_back(reader, db_session):
    reader.answers = answers("Managed IT support: $85 per user per month")
    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    undone = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True}).json()["fill"]
    out = [path for path, field in fields(undone).items() if field["decision"] and field["decision"]["state"] == "undone"]
    assert reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": out}).status_code == 200
    again = reader.client.get(f"{ROOT}/{body['id']}").json()
    assert found(again, "Laptop setup")["hold"] == "rate_needed" and found(again, "Laptop setup")["decision"] is None
    assert settings(db_session).writer.facts == ["We work in Austin"]


@pytest.mark.parametrize(("amount", "words", "hourly"), [
    (140, "We charge $140 an hour", True), (140, "Hourly rate: $140.00", True), (140, "$140/hr, and $85 per user per month", True),
    (85, "$140/hr, and $85 per user per month", False), (85, "$85 per user per month", False), (180, "$180 per laptop", False),
    (1400, "$1,400 a day", False), (90, "90 dollars", False), (85, "| Managed IT | $85.00 | per user |", False),
    (250, "After-hours support $250", False), (250, "$250 after-hours support", False), (90, "24 hour support $90", False),
    (400, "8 hours of training $400", False), (400, "$400 for eight hours of training", False), (250, "On site within an hour: $250", False),
    (250, "After-hours support is $250 per hour", True), (95, "95 USD per hour", True), (140, "| Consulting | $140 | per hour |", True)])
def test_what_counts_as_a_rate_for_an_hour(amount, words, hourly):
    from app.schemas.setup_fill import SetupFieldRead

    field = SetupFieldRead(path=RATE, label="Rate", proposed=amount, status="empty", confidence="high", evidence=words)
    assert by_itself.by_the_hour(field) is hourly


def test_the_own_website_needs_no_question_and_a_file_of_another_firm_does(reader, db_session, monkeypatch):
    site(monkeypatch)
    paper = "Larkfield Till Company\nQuote for Acme\nWe repair tills for care homes."
    reader.answers = {"business": lambda text: {"prepared_by": quote("Larkfield Till Company", "Larkfield Till Company")} if "Larkfield" in text else {},
                      "facts": lambda text: {"facts": [quote("We repair tills for care homes", "We repair tills for care homes")]} if "tills" in text else {}}
    body = finish(reader.client, db_session, send(reader.client, ("quote.txt", paper.encode()), urls=[URL], fill_in="true"))
    assert [one["asks"] for one in body["sources"]] == ["now", None]
    now = settings(db_session)
    assert now.identity.website and now.identity.prepared_by not in ("Larkfield Till Company", settings_store.NEUTRAL_SETTINGS.identity.prepared_by)
    assert now.writer.facts == []
    reader.client.post(f"{ROOT}/{body['id']}/skip", json={"paths": ["source:1"]})
    assert settings(db_session).writer.facts == []


def test_a_file_without_a_sign_of_another_firm_is_the_persons_own(reader, db_session):
    reader.answers = {"facts": {"facts": [quote("We check backups on Fridays", "We check backups on Fridays")]}}
    body = finish(reader.client, db_session, send(reader.client, ("notes.txt", b"We check backups on Fridays."), fill_in="true"))
    assert body["sources"][0]["asks"] is None and settings(db_session).writer.facts == ["We check backups on Fridays"]


@pytest.mark.parametrize("pasted", [True, False])
def test_a_rule_for_the_writer_is_saved_only_from_the_persons_own_text(reader, db_session, pasted):
    words = "We work in Austin. Write in short sentences."
    reader.answers = {"facts": {"facts": [quote("We work in Austin", "We work in Austin")],
                                "rules": [quote("Write in short sentences", "Write in short sentences")]}}
    given = {"texts": [words]} if pasted else {}
    body = finish(reader.client, db_session, send(reader.client, *([] if pasted else [("notes.txt", words.encode())]), fill_in="true", **given))
    now = settings(db_session).writer
    assert now.facts == ["We work in Austin"] and now.policies == (["Write in short sentences"] if pasted else [])
    rule = found(body, "short sentences")
    assert pasted or rule["hold"] == "rule" and rule["decision"] is None
    if not pasted:  # the yes saves it
        assert reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": [rule["path"]]}).status_code == 200
        assert settings(db_session).writer.policies == ["Write in short sentences"]


@pytest.mark.parametrize(("part", "text"), [
    ("title", "Network of Birch Market and Larkfield Till"), ("summary", "Birch Market left Larkfield Till for us"),
    ("client_type", "a neighbor of Larkfield Till"), ("outcomes", ["Birch Market pays less than Larkfield Till"]),
    ("summary", "For Birch Market we guarantee a reply within 15 minutes")])
def test_a_project_that_still_names_a_client_or_promises_waits(part, text):
    item = {"title": "Network of Birch Market", "client_name": "Birch Market", "client_type": "grocer", "summary": "A new network"}
    names = screen.Names(ours=("Pinemill Networks",), clients=("Birch Market", "Larkfield Till"))
    assert by_itself.without_client(item, "Birch Market", names)["title"] == "Network of the client"
    assert by_itself.without_client({**item, part: text}, "Birch Market", names) is None


@pytest.mark.parametrize(("headed", "signed", "strangers", "ours"), [
    (True, True, ["Larkfield Till"], True), (True, False, ["Larkfield Till"], False), (False, True, ["Larkfield Till"], False),
    (False, False, [], True)])
def test_a_file_that_names_strangers_is_ours_only_when_headed_and_signed(headed, signed, strangers, ours):
    source = SimpleNamespace(id=1, kind="file", ours=False)
    about = {"written_to": {"Pinemill Networks": False}, "headed": {"Pinemill Networks": headed}, "signed": signed,
             "business": ["Pinemill Networks"], "others": strangers}
    assert screen.Whose(business=("Pinemill Networks",), about={"1": about}, given=frozenset({1})).ours(source) is ours


def test_a_ready_answer_is_saved_in_the_request(reader, db_session):
    send(reader.client, texts=[answer({"proposal": {"defaults": {"document_profile": "msp"}}, "contracts": {"details": {"governing_law_state": "Texas"}},
                                       "services": {"commercial": {"default_billing_rate": 120, "validity_days": 45}}})], fill_in="true")
    now = settings(db_session)
    assert (now.document_defaults.document_profile, now.commercial.default_billing_rate, now.commercial.validity_days) == ("msp", 120, 45)
    assert now.contract.msa_field_defaults.governing_law_state == "Texas"


def test_nothing_is_saved_for_somebody_who_is_no_owner_any_more(reader, db_session, role):
    reader.answers = answers()
    sent = send(reader.client, texts=[WORDS], fill_in="true")
    role.role = "member"
    body = finish(reader.client, db_session, sent)
    assert body["filled_in"] == 0 and settings(db_session).commercial.default_billing_rate is None


def test_what_the_page_itself_says_shows_while_it_is_read(reader, db_session, monkeypatch):
    site(monkeypatch)
    sent = send(reader.client, urls=[URL], fill_in="true")
    shown = fields(sent)
    assert sent["status"] == "queued" and shown["business.identity.website"]["proposed"] and shown["business.identity.website"]["decision"] is None
    assert settings(db_session).identity.website == settings_store.NEUTRAL_SETTINGS.identity.website


def give(client, group, **values):
    """What a person saves by hand."""
    now = client.get("/api/v1/settings").json()
    said = client.patch(f"/api/v1/settings/{group}", headers={"If-Match": str(now["version"])}, json={**now["settings"][group], **values})
    assert said.status_code == 200, said.text


def undo_all(reader, body):
    said = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True})
    assert said.status_code == 200, said.text
    return said.json()


def put_back(reader, body):
    """As the page does: a yes to all that was taken out."""
    out = [path for path, field in fields(body).items() if field["decision"] and field["decision"]["state"] == "undone"]
    said = reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": out})
    assert said.status_code == 200, said.text
    return reader.client.get(f"{ROOT}/{body['id']}").json()


def is_empty(session):
    now, neutral = settings(session), settings_store.NEUTRAL_SETTINGS
    return (now.identity.prepared_by == neutral.identity.prepared_by and now.identity.signature is None and now.commercial.default_billing_rate is None
            and now.writer.facts == now.writer.policies == now.writer.past_performance == [] and not any(row.is_active for row in services(session).values()))


@pytest.mark.parametrize("before_this_release", [False, True])
def test_undo_all_takes_out_what_every_read_filled_in(reader, db_session, before_this_release):
    reader.answers = answers()
    first = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    if before_this_release:  # a read from Settings, whose decisions say nothing of the read
        row = stored(db_session, first)
        row.result_json = {key: value for key, value in row.result_json.items() if key != "fill_in"}
        db_session.add(row)
        db_session.commit()
    reader.answers = {"facts": {"facts": [quote("We answer on Sundays", "We answer on Sundays")]}}
    body = finish(reader.client, db_session, send(reader.client, texts=["We answer on Sundays."], fill_in="true"))
    assert settings(db_session).writer.facts == ["We work in Austin", "We answer on Sundays"]
    assert body["filled_in"] == first["filled_in"] + 1
    undone = undo_all(reader, body)
    assert is_empty(db_session) and undone["refused"] == [] and undone["fill"]["filled_in"] == 0
    assert put_back(reader, undone["fill"])["filled_in"] == body["filled_in"]  # and all of it can be taken out once more
    assert not is_empty(db_session)
    undo_all(reader, body)
    assert is_empty(db_session)


def test_services_that_an_undo_switched_off_come_back_as_new_ones(reader, db_session):
    def rates():
        return {name: (row.is_active, row.default_billing_rate) for name, row in services(db_session).items()}

    reader.answers = answers()
    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    keys = {row.offering_key for row in services(db_session).values()}
    undone = undo_all(reader, body)["fill"]
    # Read again, with another rate and another price.
    corrected = WORDS.replace("$140", "$95").replace("$85", "$75")
    reader.answers = answers("We charge $140 an hour")
    reader.answers["services"]["commercial"]["default_billing_rate"] = quote(95, "We charge $95 an hour")
    reader.answers["services"]["offerings"][0] = quote({"name": "Managed IT support"}, "Managed IT support: $75 per user per month")
    body = finish(reader.client, db_session, send(reader.client, texts=[corrected], fill_in="true"))
    assert rates() == {"Managed IT support": (True, 95), "Laptop setup": (True, 95)}
    assert "75" in services(db_session)["Managed IT support"].default_pricing_table_json
    assert {row.offering_key for row in services(db_session).values()} == keys  # the same ones, for proposals may use them

    # Put back after the person set a rate: theirs stays, and the services take it.
    undone = undo_all(reader, body)["fill"]
    give(reader.client, "commercial", default_billing_rate=110)
    put_back(reader, undone)
    assert settings(db_session).commercial.default_billing_rate == 110 and set(rates().values()) == {(True, 110)}

    # Typed by hand.
    undo_all(reader, body)
    said = reader.client.post("/api/v1/offerings", json={"name": "Managed IT support", "profile": {"key": "managed_it_support"}})
    assert said.status_code == 201, said.text
    row = services(db_session)["Managed IT support"]
    assert (row.is_active, row.default_billing_rate, row.default_pricing_table_json) == (True, 110, "[]")
    assert not services(db_session)["Laptop setup"].is_active


def test_a_service_that_a_person_switched_off_stays_off(reader, db_session):
    reader.answers = answers()
    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    key = services(db_session)["Laptop setup"].offering_key
    assert reader.client.patch(f"/api/v1/offerings/{key}", json={"is_active": False}).status_code == 200
    undone = undo_all(reader, body)
    assert undone["refused"] == []  # it is out already
    put_back(reader, undone["fill"])
    assert {name: row.is_active for name, row in services(db_session).items()} == {"Managed IT support": True, "Laptop setup": False}
    undo_all(reader, body)
    finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    assert not services(db_session)["Laptop setup"].is_active


def test_what_an_earlier_read_asked_is_still_asked(reader, db_session):
    """Read from Settings, where a price, a rule and a name wait for a yes. Then one more sentence on the setup page."""
    reader.answers = answers()
    reader.answers["services"]["commercial"]["payment_terms"] = quote({"hourly": {"net_days": 15}}, "Net 15")
    before = settings(db_session)
    asked = finish(reader.client, db_session, send(reader.client, texts=[WORDS]))
    asked = reader.client.post(f"{ROOT}/{asked['id']}/save-stated").json()
    def questions(read):
        return {json.dumps(field["proposed"]): field["hold"] for field in fields(read).values() if field["hold"]}

    holds = {path: field["hold"] for path, field in fields(asked).items()}
    assert [holds[path] for path in ("business.identity.prepared_by", SIGNER, RATE, "facts.rules[0]", "services.commercial.payment_terms")] == [
        "whose", "whose", "price", "rule", "commitment"]
    reader.answers = {"facts": {"facts": [quote("We answer on Sundays", "We answer on Sundays")]}}
    body = finish(reader.client, db_session, send(reader.client, texts=["We answer on Sundays."], fill_in="true"))
    now = settings(db_session)
    assert now.writer.facts == ["We work in Austin", "We answer on Sundays"]
    assert (now.identity, now.commercial, now.writer.policies, now.writer.past_performance) == (
        before.identity, before.commercial, [], []) and services(db_session) == {}
    assert questions(body) == questions(asked)
    # Said here as well, it is no question any more.
    reader.answers = answers()
    finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    now = settings(db_session)
    assert (now.identity.prepared_by, now.identity.signature.name, now.commercial.default_billing_rate) == ("Pinemill Networks", "Dana Walker", 140)


def test_each_detail_of_the_signer_is_taken_out_on_its_own(reader, db_session):
    reader.answers = answers()
    phones = [{"number": "512-555-0148", "label": ""}]
    reader.answers["account"]["phones"] = quote(phones, "Call 512-555-0148")
    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS + " Call 512-555-0148."], fill_in="true"))
    signature = settings(db_session).identity.signature.model_dump(mode="json")
    assert (signature["name"], signature["title"], signature["phones"]) == ("Dana Walker", "Owner", phones)
    give(reader.client, "identity", signature={**signature, "title": "Managing Partner"})
    undone = undo_all(reader, body)
    left = settings(db_session).identity.signature
    assert (left.name, left.title, left.phones, left.email) == ("Dana Walker", "Managing Partner", [], None)
    assert {one["path"]: one["message"] for one in undone["refused"]} == {
        "account.person.title": decide.CHANGED, SIGNER: decide.SIGNS}
    assert undone["fill"]["filled_in"] == 0


def test_the_status_says_what_is_missing_and_what_is_held_back_in_words(reader, db_session):
    """17-46, 2 and 3: "is it ready?" has one answer, and a held back value names both sides."""
    def status():
        return reader.client.get(ROOT.removesuffix("/autofill") + "/status").json()

    assert [(one["id"], one["part"], one["missing"]) for one in status()["needed"]] == [
        ("account", "Who signs", ["name", "title", "email"]), ("business", "Your business", ["business name"]),
        ("services", "Your services", ["service"]), ("prices", "How you set your prices", ["hourly rate or another way"])]
    reader.answers = {"services": {"commercial": {"default_billing_rate": quote(140, "We charge $140 an hour")}}}
    first = finish(reader.client, db_session, send(reader.client, texts=["We charge $140 an hour."], fill_in="true"))
    assert "prices" not in [one["id"] for one in status()["needed"]] and status()["held"] == [] and first["filled_in"] == 1
    reader.answers = {"services": {"commercial": {"default_billing_rate": quote(125, "Our hourly rate is 125 dollars")}}}
    body = finish(reader.client, db_session, send(reader.client, texts=["Our hourly rate is 125 dollars."], fill_in="true"))
    now = status()
    assert now["ready"] is False
    assert [(one["part"], one["found"], one["saved"], one["sources"]) for one in now["held"]] == [
        ("How you set your prices", "$125 an hour", "$140 an hour", ["Pasted text 1"])]
    saved = reader.client.post(f"{ROOT}/{body['id']}/save-stated").json()
    assert [one["id"] for one in saved["needed"]] == ["account", "business", "services"]


OLD = ("Proposal: Produce ordering app for Tidemark Grocers\nPrepared for: Tidemark Grocers, 77 Harbor Row, Galveston, TX 77550\nPrepared by: Pinemill Networks\n"
       "Tidemark Grocers runs nine stores. Store managers order produce by phone and lose about six hours a week.\n"
       "Produce ordering app: screens for store managers.\nWe do not subcontract field work. We answer questions for 30 days.\n")


@pytest.mark.parametrize("as_file", [True, False])
def test_a_client_of_a_past_proposal_never_becomes_a_fact_not_even_with_a_yes_to_the_file(reader, db_session, as_file):
    write(db_session, "identity", prepared_by="Pinemill Networks")
    said = {"Tidemark Grocers runs nine stores": "Tidemark Grocers runs nine stores", "Runs nine stores": "Tidemark Grocers runs nine stores",
            "We do not subcontract field work": "We do not subcontract field work"}
    reader.answers = {"facts": {"facts": [quote(value, evidence) for value, evidence in said.items()]}}
    files = [("old-proposal.txt", OLD.encode(), "text/plain")] if as_file else []
    body = finish(reader.client, db_session, send(reader.client, *files, texts=[] if as_file else [OLD], fill_in="true"))
    if as_file:
        assert body["sources"][0]["asks"] == "now" and settings(db_session).writer.facts == []
        reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": ["source:1"]})
        body = reader.client.get(f"{ROOT}/{body['id']}").json()
    assert settings(db_session).writer.facts == ["We do not subcontract field work"]
    assert {found(body, words)["hold"] for words in ("Tidemark Grocers runs", "Runs nine")} == {"unsure"}  # listed, each with its own yes
    path = found(body, "Tidemark Grocers runs")["path"]
    reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": [path]})
    assert "Tidemark Grocers runs nine stores" in settings(db_session).writer.facts


@pytest.mark.parametrize(("text", "ours"), [
    ("Competitor is example.com", False), ("Our competitor is example.com.", False), ("We compete with Birch Networks", False),
    ("Tidemark Grocers is a grocer in Galveston", False), ("The client runs nine stores", False), ("They have nine stores", False),
    ("The client owns the code", True), ("You get a named engineer", True), ("Pinemill Networks runs two offices", True),
    ("Microsoft 365 is what we set up most", True), ("Two of our engineers hold a CWNA certificate", True), ("Drawings are handed over as PDF", True),
    ("The client has the final say", True), ("Invoices are sent on Monday", True), ("Based in Austin", True)])
def test_a_fact_is_about_the_business_itself(text, ours):
    from app.services.setup_fill import facts

    assert facts.about_others(text, None, screen.Names(ours=("Pinemill Networks",))) is not ours


def test_a_competitor_is_no_fact(reader, db_session):
    reader.answers = {"facts": {"facts": [quote("Competitor is example.com", "our competitor is example.com"), quote("We work in Austin", "We work in Austin")]}}
    body = finish(reader.client, db_session, send(reader.client, texts=["We work in Austin, and our competitor is example.com."], fill_in="true"))
    assert settings(db_session).writer.facts == ["We work in Austin"] and found(body, "Competitor")["hold"] == "unsure"


def test_a_strong_promise_that_the_reader_leaves_out_is_asked(reader, db_session):
    text = ("Pinemill Networks looks after computers. We work in Austin. Do not promise a date before the visit.\n"
            "We repair faults in our own work for 90 days after handover without charge.\n"
            "We guarantee 99.99 percent uptime for every network we design, or the client does not pay for that month.\n"
            "We answer support messages within four business hours.")
    weak = "We answer support messages within four business hours"
    reader.answers = {"facts": {"facts": [quote("We work in Austin", "We work in Austin"), quote(weak, weak)]}}
    body = finish(reader.client, db_session, send(reader.client, texts=[text], fill_in="true"))
    asked = [field["proposed"] for field in fields(body).values() if field["hold"] == "commitment"]
    assert asked[0].startswith("We guarantee 99.99 percent uptime") and asked[1].startswith("We repair faults") and asked[2] == weak and len(asked) == 3
    assert settings(db_session).writer.facts == ["We work in Austin"]


def test_a_website_whose_main_pages_were_read_has_no_warning():
    from app.services.setup_fill import batch

    services, facts, contracts = ("services.offerings",), ("facts.facts",), ("contracts.library",)
    tasks = {(0, 0): (services, {1: "x"}), (0, 1): (facts, {1: "x"}), (0, 2): (contracts, {1: "x"}), (1, 0): (services, {1: "y"})}
    assert batch._mostly_read(1, tasks, {(0, 0), (0, 1)}) and not batch._mostly_read(1, tasks, {(0, 1), (0, 2), (1, 0)})
    assert not batch._mostly_read(1, tasks, set()) and "on its own" not in batch.PART_FAILED


PAID_BACK = ("99.99 percent uptime or the client does not pay for that month", "If we are late, you pay nothing for the week",
             "We pay a penalty of one invoice for each day we are late", "Every job is done by Friday or the visit is free", "Pay $90 a visit, and you pay nothing if we are late", "You don\u2019t pay until it works")


@pytest.mark.parametrize("promise", PAID_BACK)
@pytest.mark.parametrize("way", ["paste", "missed", "file", "website", "structured", "answer"])
def test_a_promise_with_money_behind_it_waits_for_its_own_yes_whoever_found_it(reader, db_session, monkeypatch, way, promise):
    """Finding and holding go by the same words (screen.NO_PAY): one that was found is never saved by itself."""
    from app.services.setup_fill import facts

    assert facts.strength(promise) == 3 and "guarantee" not in promise and "refund" not in promise
    write(db_session, "identity", prepared_by="Pinemill Networks")
    text = f"Pinemill Networks looks after computers.\n{promise}.\nWe work in Austin."
    reader.answers = {} if way == "missed" else {"facts": {"facts": [quote(promise, promise), quote("We work in Austin", "We work in Austin")]}}
    if way == "answer":  # one question at a time: a review that nobody has said yes to
        body = reader.client.post(ROOT.removesuffix("/autofill") + "/interview/answer", json={"section": "facts", "text": answer({"facts": {"facts": [promise]}})}).json()
        field = found(body, promise)
        assert field["own_yes"] and not field["default_accept"] and settings(db_session).writer.facts == []
        return
    if way == "website":
        site(monkeypatch, f"<html><head><title>Pinemill Networks</title></head><body><p>{'</p><p>'.join(text.splitlines())}</p></body></html>")
    given = {"file": {"files": [("about.txt", text.encode(), "text/plain")]}, "website": {"urls": [URL]},
             "structured": {"texts": [answer({"facts": {"facts": [promise]}})]}}.get(way, {"texts": [text]})
    body = send(reader.client, *given.pop("files", ()), fill_in="true", **given)
    body = body if body["status"] == "completed" else finish(reader.client, db_session, body)
    for source in body["sources"]:
        if source["asks"]:
            reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": [f"source:{source['id']}"]})
    body = reader.client.post(f"{ROOT}/{body['id']}/save-stated").json()
    assert found(body, promise)["hold"] in (("price", "commitment") if "$" in promise else ("commitment",)) and not any(promise in line for line in settings(db_session).writer.facts)


def test_a_promise_that_was_once_saved_by_itself_is_a_question_when_all_is_put_back(reader, db_session, monkeypatch):
    from app.services.setup_fill import facts

    text = f"Pinemill Networks looks after computers. {PAID_BACK[0]}. We work in Austin."
    reader.answers = {"facts": {"facts": [quote(PAID_BACK[0], PAID_BACK[0]), quote("We work in Austin", "We work in Austin")]}}
    with monkeypatch.context() as before:  # the rules from before
        before.setattr(facts, "strength", lambda text: 0)
        before.setattr(screen, "commitment", lambda text, result=False: False)
        before.setattr(screen, "percentage", lambda text: False)
        body = finish(reader.client, db_session, send(reader.client, texts=[text], fill_in="true"))
        assert len(settings(db_session).writer.facts) == 2
        body = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True}).json()["fill"]
    undone = [path for path, field in fields(body).items() if (field["decision"] or {}).get("state") == "undone"]
    assert len(undone) == 2 and settings(db_session).writer.facts == []
    assert reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": undone}).status_code == 200
    body = reader.client.get(f"{ROOT}/{body['id']}").json()
    assert settings(db_session).writer.facts == ["We work in Austin"] and found(body, "99.99")["hold"] == "commitment" and found(body, "99.99")["decision"] is None


def _mcp_tool():
    """The code of the MCP server that tells what a read did. The backend has no "mcp" package, and this needs none."""
    names = ["mcp", "mcp.server", "mcp.server.mcpserver", "mcp.server.mcpserver.exceptions"]
    stubs = {name: ModuleType(name) for name in names}
    stubs[names[-1]].ToolError = type("ToolError", (Exception,), {})
    with patch.dict(sys.modules, stubs), patch.object(sys, "path", [*sys.path, str(Path(__file__).parents[2] / "mcp-server")]):
        return import_module("proposer_mcp.tools.setup_source")


def _posted(reader, path, more):
    assert "?" not in path  # as our real client: it refuses a query in a path
    return reader.client.post(f"/api/v1{path}", **more).json()


def chat_says(reader, session, words, answers, *, plain):
    """One message to the chat, read and carried on as in the app, and told by the code of our MCP tool."""
    source = _mcp_tool()
    reader.answers = answers
    body = finish(reader.client, session, send(reader.client, texts=[words], fill_in="true", chat="words" if plain else "message"))
    client = SimpleNamespace(post=lambda path, **more: _posted(reader, path, more))
    return body, source._told(client, body, 1)


def open_paths(body):
    return {field["path"]: (field["hold"], field["proposed"]) for field in fields(body).values()
            if field["decision"] is None and field["status"] != "same"}


def test_a_message_in_the_chat_wins_over_an_earlier_text_and_brings_only_itself(reader, db_session):
    """Live, December 25, 2026: eight facts of an old text were saved and counted, and the new rate was called a conflict."""
    write(db_session, "commercial", default_billing_rate=140)
    old = answers("We charge $85")
    old["services"]["commercial"]["default_billing_rate"] = quote(155, "Our standard rate is $155 an hour")
    old["facts"]["facts"] += [quote("We answer the phone in person", "We answer the phone in person")]
    text = f"{WORDS} Our standard rate is $155 an hour. We answer the phone in person."
    reader.answers = old
    first = finish(reader.client, db_session, send(reader.client, texts=[text]))  # not given to fill in: all of it is still open
    waiting = open_paths(first)
    assert waiting[RATE][1] == 155 and len(waiting) > 6
    facts = settings(db_session).writer.facts

    words = "Our hourly rate is 130 dollars"
    rate = {"services": {"commercial": {"default_billing_rate": quote(130, words)}}}
    body, told = chat_says(reader, db_session, words, rate, plain=True)
    assert told["filled"] == [] and [(row["path"], row["why"], row["found"], row["saved"]) for row in told["held"]] == [
        (RATE, "replaces", "$130 an hour", "$140 an hour")]
    url = f"{ROOT}/{body['id']}"
    reader.client.post(url + "/apply", json={"accept": [RATE], "edits": {}, "own": True})
    now = settings(db_session)
    assert now.commercial.default_billing_rate == 130 and now.writer.facts == facts
    # The question about the rate of the old text is closed, and everything else is as open as before.
    after = fields(reader.client.get(url).json())
    assert {path for path, field in after.items() if field["decision"]} == {RATE} and not services(db_session)
    assert {row["proposed"] for path, row in after.items() if path.startswith("facts.")} >= {
        value for path, (_, value) in waiting.items() if path.startswith("facts.")}
    assert reader.client.post(url + "/undo", json={"paths": [RATE]}).json()["refused"] == []
    assert settings(db_session).commercial.default_billing_rate == 140
    # Said once more after the undo, it counts again. An answer of before does not hide it.
    body, told = chat_says(reader, db_session, words + ".", rate, plain=True)
    assert [row["found"] for row in told["held"]] == ["$130 an hour"]

    # Another message saves its own fact and none of the old ones, also when somebody asks if it is ready.
    words = "We are based in Austin and answer within four hours"
    said = {"facts": {"facts": [quote("Based in Austin", words), quote("We answer within four hours", words)]}}
    body, told = chat_says(reader, db_session, words, said, plain=True)
    assert [row["value"] for row in told["filled"]] == ["Based in Austin"]
    assert [(row["value"], row["why"]) for row in told["held"]] == [("We answer within four hours", "commitment")]
    assert settings(db_session).writer.facts == [*facts, "Based in Austin"]
    # A new rate and a new fact in one message: nothing of the old text comes with them, and one undo takes back both.
    words, before = "Our hourly rate is 165 dollars and we have an office in Houston.", settings(db_session)
    said = {"services": {"commercial": {"default_billing_rate": quote(165, "Our hourly rate is 165 dollars")}},
            "facts": {"facts": [quote("We have an office in Houston", "we have an office in Houston")]}}
    body, told = chat_says(reader, db_session, words, said, plain=True)
    assert [row["value"] for row in told["filled"]] == ["We have an office in Houston"]
    assert [(row["found"], row["saved"]) for row in told["held"]] == [("$165 an hour", "$140 an hour")]
    reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": [RATE], "edits": {}, "own": True})
    assert settings(db_session).commercial.default_billing_rate == 165
    tools = SimpleNamespace(tool=lambda: lambda made: setattr(tools, made.__name__, made))
    _mcp_tool().register(tools, SimpleNamespace(post=lambda path, **more: _posted(reader, path, more)))
    earlier = next(path for path, field in fields(body).items() if field["proposed"] == "Based in Austin")
    mine = [RATE, told["filled"][0]["path"]]
    done = tools.undo_filled_setup(body["id"], [*mine, earlier])
    assert done["undone"] == mine and [row["path"] for row in done["refused"]] == [earlier]
    now = settings(db_session)
    assert now.commercial == before.commercial and now.writer.facts == before.writer.facts == [*facts, "Based in Austin"]
    # The same sentence once more after the undo: both count again.
    body, told = chat_says(reader, db_session, words, said, plain=True)
    assert [row["value"] for row in told["filled"]] == ["We have an office in Houston"] and [row["found"] for row in told["held"]] == ["$165 an hour"]
    tools.undo_filled_setup(body["id"], [told["filled"][0]["path"]])
    # A longer text is no such statement: its rate is asked about, and the one that is saved stays.
    body, told = chat_says(reader, db_session, "Rates of the firm. Our rate is $170 an hour.",
                           {"services": {"commercial": {"default_billing_rate": quote(170, "Our rate is $170 an hour")}}}, plain=False)
    assert [row["path"] for row in told["held"]] == [RATE] and settings(db_session).commercial.default_billing_rate == 140


def test_a_value_that_is_typed_on_the_page_closes_the_question_about_it(reader, db_session):
    write(db_session, "commercial", default_billing_rate=150)
    reader.answers = answers()
    body = finish(reader.client, db_session, send(reader.client, texts=[WORDS], fill_in="true"))
    assert open_paths(body)[RATE] == ("replaces", 140)
    write(db_session, "commercial", default_billing_rate=160)
    body = reader.client.post(f"{ROOT}/{body['id']}/save-stated").json()
    assert RATE not in open_paths(body) and settings(db_session).commercial.default_billing_rate == 160
