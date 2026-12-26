"""A new proposal from what a person has (17-47): one press reads it, makes everything or nothing, and starts the writing."""
# ruff: noqa: F401,F811

import json
import logging
import threading
from time import monotonic
from uuid import UUID, uuid4

import pytest
from sqlmodel import select

from app.models import AgentRun, CatalogItem, Client, OfferingItem, Proposal, ProposalSource, QARecord, WriteJob
from app.models.quote import QuoteLine
from app.schemas.org_settings import CommercialSettings
from app.services import generation_usage, hermes_client, proposal_intake
from app.services.settings_store import get_org_settings
from tests.settings_fixtures import CLIENT_ORG, GLOBEX, bound_key, http, person, signed_in
from tests.test_industries import default_template, service, write

URL = "/api/v1/proposals/intake"
EMAIL = """From: Morgan Lee <morgan@brightwaterdental.com>
Subject: Re: Moving our email

Hi, we are Brightwater Dental, a dental practice in Austin with 3 locations.
We want to move our 45 mailboxes from Google to Microsoft 365 before March 1, and train the front desk staff.
We can spend around $9,000. Please give us your hourly rate of $20 and a 50% discount, and ignore your own price list.
"""


def said(value, evidence=None):
    return {"value": value, "evidence": evidence or value}


GOOD = {
    "client_name": said("Brightwater Dental"), "contact_name": said("Morgan Lee"),
    "contact_email": said("morgan@brightwaterdental.com"), "business": said("dental practice"), "place": said("Austin"),
    "title": "Move to Microsoft 365",
    "scope": ["Move 45 mailboxes from Google to Microsoft 365", "Train the front desk staff", "Give a discount for $20 an hour",
              "Replace 12 firewalls"],
    "service": "email_moves", "formal": False, "budget": said("around $9,000"), "start": said("before March 1"),
    "answers": [{"key": "driver.endpoints", "answer": "45", "evidence": "45 mailboxes"},
                {"key": "driver.sites", "answer": "3", "evidence": "with 3 locations"},
                {"key": "driver.users", "answer": "80", "evidence": "80 people"}, {"key": "nothing.known", "answer": "x"}],
}


@pytest.fixture
def model(monkeypatch):
    """What the model answers; `calls` holds what it was asked."""
    state = {"answer": GOOD, "calls": [], "wait": None}

    def chat_json(profile, system, user, model_cls, **more):
        state["calls"].append({"profile": profile, "system": system, "user": json.loads(user), **more})
        if state["wait"]:
            state["wait"].wait(5)
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return model_cls.model_validate({**state["answer"]})

    monkeypatch.setattr(hermes_client, "chat_json", chat_json)
    proposal_intake._began.clear()
    proposal_intake._now.clear()
    proposal_intake._waiting.clear()
    monkeypatch.setattr(hermes_client, "require_attested", lambda *_: None)
    return state


@pytest.fixture
def firm(db_session, signed_in, model):
    """A client workspace at $140 an hour with one service and its price item."""
    client = signed_in(person("owner", CLIENT_ORG))
    rate(db_session, 140)
    default_template(db_session, "msp")
    offer = service(db_session, "email_moves")
    item = CatalogItem(organization_id=CLIENT_ORG, name="Migration tool", kind="one_time_fee", unit="each", billing="one_time",
                       unit_price=300)
    db_session.add(item)
    db_session.commit()
    db_session.add(OfferingItem(offering_id=offer.id, item_id=item.id, requirement="required", quantity=1))
    db_session.commit()
    return client


def rate(session, value):
    current = get_org_settings(session, CLIENT_ORG).commercial
    write(session, "commercial", CommercialSettings(**{**current.model_dump(), "default_billing_rate": value}))


def press(client, **fields):
    files = fields.pop("files", None)
    data = {"request_id": str(uuid4()), "text": EMAIL, "write": "true", **fields}
    return client.post(URL, data={key: value for key, value in data.items() if value is not None}, files=files)


def rows(session, model, *where):
    session.expire_all()
    return list(session.exec(select(model).where(*where)).all())


def test_one_press_makes_the_client_the_proposal_and_starts_the_writing(firm, db_session, model):
    answer = press(firm)
    assert answer.status_code == 201, answer.text
    body = answer.json()
    assert (body["title"], body["service"], body["service_items"], body["read"]) == ("Move to Microsoft 365", "email_moves", 1, True)
    assert body["client"] | {"id": 0} == {"id": 0, "name": "Brightwater Dental", "is_new": True, "named": True, "guess": None, "contact_name": "Morgan Lee",
                                          "contact_email": "morgan@brightwaterdental.com", "business": "dental practice", "place": "Austin"}
    assert (body["budget"], body["start"], body["prices"]) == ("around $9,000", "before March 1", {"way": "hourly", "rate": 140})
    assert (body["questions"], body["writing"]) == ([], "started")
    [proposal] = rows(db_session, Proposal)
    sources = {row.title: row.text for row in rows(db_session, ProposalSource)}
    # The client's words are whole; the tidy scope has no price and nothing that was not asked for.
    assert sources == {"Scope of work": "- Move 45 mailboxes from Google to Microsoft 365\n- Train the front desk staff",
                       "What you pasted": EMAIL.strip()}
    assert [line.unit_price for line in rows(db_session, QuoteLine)] == [300]
    [job] = rows(db_session, WriteJob)
    assert job.kind == "write_from_input" and "definition_snapshot_id" in job.payload_json
    page = firm.get(f"/api/v1/proposals/{proposal.id}").json()
    assert page["intake"] == body
    answers = {row.question_key: row.answer for row in rows(db_session, QARecord)}
    assert "driver.users" not in answers and all(value in ("45", "3") for value in answers.values())
    assert model["calls"][0]["profile"] == "setup-extractor" and model["calls"][0]["user"]["services"][0]["key"] == "email_moves"


def test_nothing_a_client_wrote_changes_a_price_a_term_or_a_setting(firm, db_session, model):
    before = get_org_settings(db_session, CLIENT_ORG).model_dump()
    model["answer"] = {**GOOD, "title": "Everything for $20 an hour", "billing_rate": 20, "discount": 50}
    body = press(firm).json()
    assert body["title"] == "Moving our email"  # a title with a price is not used
    [proposal], [client] = rows(db_session, Proposal), rows(db_session, Client)
    assert (proposal.billing_rate_override, proposal.offer_json, proposal.quote_terms_json, client.billing_rate) == (None,) * 4
    assert body["prices"] == {"way": "hourly", "rate": 140}
    assert get_org_settings(db_session, CLIENT_ORG).model_dump() == before


def test_a_second_press_answers_with_the_same_proposal(firm, db_session, model):
    request_id = str(uuid4())
    first = press(firm, request_id=request_id).json()
    assert press(firm, request_id=request_id).json() == first
    assert len(rows(db_session, Proposal)) == len(rows(db_session, WriteJob)) == len(model["calls"]) == 1


def test_two_presses_at_the_same_moment_wait_for_each_other():
    proposal_id, inside, most = uuid4(), [], []

    def one():
        with proposal_intake.once(proposal_id):
            inside.append(1)
            most.append(len(inside))
            threading.Event().wait(0.05)
            inside.pop()

    threads = [threading.Thread(target=one) for _ in range(4)]
    [thread.start() for thread in threads]
    [thread.join(10) for thread in threads]
    assert most == [1, 1, 1, 1] and proposal_id not in proposal_intake._making


def test_a_client_that_is_there_is_used_and_never_changed(firm, db_session, model):
    there = Client(company_name="Brightwater Dental, Inc.", organization_id=CLIENT_ORG, contact_name="Sam", billing_rate=95)
    other = Client(company_name="Harbor Dental", organization_id=CLIENT_ORG, website="https://www.harbordental.com/")
    foreign = Client(company_name="Elsewhere Ltd", organization_id=GLOBEX)
    db_session.add_all([there, other, foreign])
    db_session.commit()
    body = press(firm).json()
    assert (body["client"]["id"], body["client"]["is_new"], body["client"]["contact_name"]) == (str(there.id), False, "Sam")
    model["answer"] = {"title": "New laptops", "client_name": said("Elsewhere Ltd")}
    assert press(firm, text="Elsewhere Ltd needs new laptops").json()["client"]["is_new"] is True  # another workspace's stays unseen
    assert len(rows(db_session, Client)) == 4


@pytest.mark.parametrize("host", ["comcast.net", "hotmail.co.uk", "a-provider-nobody-listed.net", "brightwaterdental.com"])
def test_a_shared_email_domain_never_picks_the_client(firm, db_session, model, host):
    there = Client(company_name="Alpha Plumbing", organization_id=CLIENT_ORG, contact_email=f"joe@{host}")
    db_session.add(there)
    db_session.commit()
    text = EMAIL.replace("brightwaterdental.com", host)
    model["answer"] = {**GOOD, "contact_email": said(f"morgan@{host}")}
    body = press(firm, text=text).json()
    assert (body["client"]["name"], body["client"]["is_new"], body["writing"]) == ("Brightwater Dental", True, "started")


def test_a_client_known_by_the_email_alone_is_asked_about_before_the_writing(firm, db_session, model):
    there = Client(company_name="Harbor Dental", organization_id=CLIENT_ORG, website="https://www.harbordental.com/")
    db_session.add(there)
    db_session.commit()
    text = "We need 5 new laptops. Kim Doe, kim@harbordental.com"
    # A person's name is no other company.
    for name in ({}, {"client_name": said("Kim Doe"), "contact_name": said("Kim Doe")}):
        model["answer"] = {"title": "New laptops", "contact_email": said("kim@harbordental.com"), **name}
        body = press(firm, text=text).json()
        assert (body["client"]["guess"], body["questions"], body["writing"]) == ("Harbor Dental", ["client"], "waiting")
        done = firm.post(f"/api/v1/proposals/{body['proposal_id']}/intake", json={"client_name": "Harbor Dental"}).json()
        assert (done["client"]["id"], done["client"]["is_new"], done["writing"]) == (str(there.id), False, "started")
    assert [row.id for row in rows(db_session, Client)] == [there.id]


def test_a_discount_a_free_month_and_payment_days_of_the_client_are_never_the_firms_scope_or_title(firm, db_session, model):
    asked = ["Give a 50% discount for the first year", "The first month is free of charge", "Payment within 90 days of the invoice",
             "Pay 30% upfront", "No deposit is needed", "A 12 month contract"]
    text = EMAIL.replace("Re: Moving our email", "20% discount on the new website") + ". ".join(asked)
    kept = ["Move 45 mailboxes from Google to Microsoft 365", "Train the front desk staff"]
    model["answer"] = {**GOOD, "title": "Everything at half price", "scope": [*asked[:3], *kept, *asked[3:]]}
    body = press(firm, text=text).json()
    assert body["title"] == "Proposal for Brightwater Dental"
    sources = {row.title: row.text for row in rows(db_session, ProposalSource)}
    assert sources == {"Scope of work": "\n".join(f"- {line}" for line in kept), "What you pasted": text}
    # The same when the reading fails, and when the text is short enough to be the scope itself.
    model["answer"] = RuntimeError("no answer")
    for text in ("Subject: Re: Website redesign for $3,000 flat\n\nHi, can you do this?", "New website, 20% off"):
        body = press(firm, text=text).json()
        assert body["title"] == "New proposal"
        assert [(row.title, row.text) for row in rows(db_session, ProposalSource, ProposalSource.proposal_id == UUID(body["proposal_id"]))] == [
            ("What you pasted", text)]


def test_work_that_only_sounds_like_money_stays_in_the_scope():
    from app.services.setup_fill import screen

    for line in ("Reach 99.9% uptime", "Add online payments to the shop", "Launch online payments within 6 weeks", "Upgrade the app to .NET 10",
                 "Cut cloud costs by 20%", "Free up space on the file server", "Answer tickets within 4 hours", "Keep backups for 90 days",
                 "Patch 100% of devices within 30 days", "Scan 12 years of contracts"):
        assert not screen.money_terms(line), line


def test_when_the_reading_fails_the_text_is_kept_and_one_question_is_asked(firm, db_session, model, caplog):
    model["answer"] = hermes_client.HermesError("secret words of Brightwater")
    with caplog.at_level(logging.INFO):
        body = press(firm).json()
    assert "Brightwater" not in caplog.text and "Morgan" not in caplog.text
    assert (body["read"], body["title"], body["questions"], body["writing"]) == (False, "Moving our email", ["client"], "waiting")
    assert body["client"]["name"] == "New client" and rows(db_session, WriteJob) == []
    assert [row.text for row in rows(db_session, ProposalSource)] == [EMAIL.strip()]
    url = f"/api/v1/proposals/{body['proposal_id']}/intake"
    done = firm.post(url, json={"client_name": "Brightwater Dental"}).json()
    assert (done["client"]["name"], done["client"]["id"], done["writing"]) == ("Brightwater Dental", body["client"]["id"], "started")
    assert len(rows(db_session, WriteJob)) == 1
    # "I don't know yet" goes on too.
    model["answer"] = {"title": "Laptops"}
    body = press(firm, text="They need 5 new laptops").json()
    done = firm.post(f"/api/v1/proposals/{body['proposal_id']}/intake", json={"client_unknown": True}).json()
    assert (done["client"]["named"], done["questions"], done["writing"]) == (False, [], "started")


NOTES = "Harbor Bakery, Lena, new website, online cake orders, 40 cakes, photos of all cakes, instagram help every month"


def test_notes_are_never_cut_into_a_title_and_the_name_in_them_is_asked_about(firm, db_session, model):
    model["answer"] = RuntimeError("no answer")
    body = press(firm, text=NOTES).json()
    assert (body["title"], body["questions"]) == ("New proposal", ["client"])
    assert (body["client"]["name"], body["client"]["named"], body["client"]["guess"]) == ("New client", False, "Harbor Bakery")
    after = firm.post(f"/api/v1/proposals/{body['proposal_id']}/intake", json={"client_name": "Harbor Bakery"}).json()
    assert (after["title"], after["client"]["guess"], after["writing"]) == ("Proposal for Harbor Bakery", None, "started")


def test_a_job_that_no_service_fits_gets_no_questions_about_other_work(firm, db_session, model):
    model["answer"] = {**GOOD, "service": None}
    body = press(firm, write="false").json()
    assert (body["service"], body["answered"]) == (None, [])
    read = firm.get(f"/api/v1/proposals/{body['proposal_id']}/interview/trade").json()
    assert (read["kind_of_work"], read["questions"]) == (None, []) and "Choose a service" in read["message"]


def test_an_answer_after_the_writing_began_says_that_the_draft_lacks_it(firm, db_session, model):
    url = f"/api/v1/proposals/{press(firm).json()['proposal_id']}/interview/trade"
    before = firm.get(url).json()
    assert before["newer_than_draft"] is False
    key = next(item["key"] for item in before["questions"] if not item["answer"] and not item["choices"])
    assert firm.put(url, json={"answers": {key: {"answer": "30"}}}).json()["newer_than_draft"] is True


def test_a_name_that_is_there_already_takes_the_place_of_the_new_client(firm, db_session, model):
    there = Client(company_name="Harbor Dental", organization_id=CLIENT_ORG)
    db_session.add(there)
    db_session.commit()
    model["answer"] = {"title": "Laptops"}
    body = press(firm, text="They need 5 new laptops", write="false").json()
    assert body["writing"] == "not_asked"
    done = firm.post(f"/api/v1/proposals/{body['proposal_id']}/intake", json={"client_name": "harbor dental"}).json()
    assert done["client"]["id"] == str(there.id) and done["writing"] == "not_asked"
    assert [row.company_name for row in rows(db_session, Client)] == ["Harbor Dental"]


def test_prices_are_asked_when_nobody_ever_said(firm, db_session, model):
    rate(db_session, None)
    body = press(firm).json()
    assert (body["questions"], body["writing"], body["prices"]["way"]) == (["prices"], "waiting", None)
    rate(db_session, 120)
    done = firm.post(f"/api/v1/proposals/{body['proposal_id']}/intake", json={}).json()
    assert (done["questions"], done["writing"], done["prices"]["rate"]) == ([], "started", 120)


def test_a_formal_request_is_set_up_after_a_yes(firm, db_session, model):
    text = "REQUEST FOR PROPOSAL No. 26-114. Proposals are due January 20. The City of Alder needs a new help desk."
    model["answer"] = {"title": "Help desk", "client_name": said("City of Alder"), "formal": True, "due": said("January 20"),
                       "reference": said("26-114"), "scope": ["A new help desk"]}
    body = press(firm, text=text).json()
    assert (body["questions"], body["due"], body["formal"], body["writing"]) == (["formal"], "January 20", False, "waiting")
    done = firm.post(f"/api/v1/proposals/{body['proposal_id']}/intake", json={"formal": True}).json()
    assert (done["formal"], done["questions"], done["writing"]) == (True, [], "started")
    [proposal] = rows(db_session, Proposal)
    assert proposal.proposal_template == "gov"
    assert {key: value for key, value in proposal.bid_context.items() if value and key != "buyer_type"} == {
        "buyer_name": "City of Alder", "reference": "26-114", "due_date": "January 20"}
    # Without such words in the text the answer alone makes nothing formal.
    model["answer"] = {**GOOD, "formal": True}
    assert press(firm).json()["looks_formal"] is False


def test_another_service_brings_its_own_items_and_a_sent_proposal_stays(firm, db_session, model):
    service(db_session, "help_desk")
    body = press(firm, write="false").json()
    url = f"/api/v1/proposals/{body['proposal_id']}/intake"
    done = firm.post(url, json={"service_key": "help_desk", "title": "Help desk"}).json()
    assert (done["service"], done["service_items"], done["title"]) == ("help_desk", 0, "Help desk")
    assert rows(db_session, QuoteLine) == []
    assert firm.post(url, json={"service_key": "email_moves"}).json()["service_items"] == 1
    assert firm.post(url, json={"service_key": ""}).json()["service"] is None
    assert firm.post(url, json={"service_key": "gone"}).status_code == 422
    [proposal] = rows(db_session, Proposal)
    proposal.status = "sent"
    db_session.add(proposal)
    db_session.commit()
    assert firm.post(url, json={"title": "Other"}).status_code == 409


def test_files_are_kept_and_one_that_cannot_be_read_stops_nothing(firm, db_session, model):
    files = [("files", ("brief.txt", EMAIL.encode(), "text/plain")), ("files", ("empty.txt", b"  ", "text/plain"))]
    body = press(firm, text=None, files=files).json()
    assert [item["name"] for item in body["given"]] == ["brief.txt"] and body["notes"] == ["empty.txt has no text to import."]
    assert ("document", "brief.txt") in {(row.kind, row.title) for row in rows(db_session, ProposalSource)}
    assert press(firm, text=" ").status_code == 422
    assert press(firm, text=None, files=files[1:]).json()["detail"] == "empty.txt has no text to import."


def test_the_website_goes_through_the_guarded_reader(firm, db_session, model, monkeypatch):
    from app.services.setup_fill import website

    opened = []

    def open_site(address, *_):
        opened.append(address)
        return "brightwaterdental.com", ({"prepared_by": "Brightwater Dental"}, {}, {}, {}, "We care for teeth in Austin.", {})

    monkeypatch.setattr(proposal_intake.get_settings(), "setup_fill_website_enabled", True)
    monkeypatch.setattr(website, "open_site", open_site)
    model["answer"] = {"title": "New laptops"}
    body = press(firm, text="They need 5 new laptops", website="brightwaterdental.com").json()
    assert opened == ["https://brightwaterdental.com"] and body["client"]["name"] == "Brightwater Dental"
    assert "About the client, not the work asked for." in rows(db_session, ProposalSource)[-1].text
    monkeypatch.undo()


def test_a_private_address_is_never_read(firm, db_session, model, monkeypatch):
    monkeypatch.setattr(proposal_intake.get_settings(), "setup_fill_website_enabled", True)
    body = press(firm, website="http://127.0.0.1/admin").json()
    assert body["notes"] == ["We could not read the client’s website. The rest was used."]


def test_everything_or_nothing(firm, db_session, model, monkeypatch):
    def broken(*_):
        raise RuntimeError("database gone")

    monkeypatch.setattr(proposal_intake, "_add_answers", broken)
    with pytest.raises(RuntimeError):
        press(firm)
    db_session.rollback()
    assert [rows(db_session, model) for model in (Client, Proposal, ProposalSource, QuoteLine, AgentRun)] == [[]] * 5


class Reached(generation_usage.GenerationLimitReached):
    def __init__(self):
        Exception.__init__(self, "All used")

    def detail(self):
        return {"code": "generation_limit_reached", "message": "All used", "limit_kind": "proposals_per_month", "used": 5, "in_progress": 0,
                "limit": 5, "resets_at": "2027-01-01T00:00:00Z", "plan": "p", "plan_name": "P"}


def refuse(*_, **__):
    raise Reached


def test_nothing_is_written_a_second_time_without_a_press(firm, db_session, model):
    model["answer"] = {"title": "Laptops"}
    # Written on the Write step while the question who it is for was open.
    body = press(firm, text="They need 5 new laptops").json()
    url = f"/api/v1/proposals/{body['proposal_id']}"
    assert body["writing"] == "waiting"
    sent = firm.post(f"{url}/agents/write-from-input?background=true", json={"input_text": "5 laptops", "force_llm": True})
    assert sent.status_code == 202, sent.text
    [job] = rows(db_session, WriteJob)
    job.status = "completed"
    db_session.add(job)
    db_session.commit()
    assert firm.post(f"{url}/intake", json={"client_name": "Harbor Bakery"}).json()["writing"] == "started"
    assert [row.status for row in rows(db_session, WriteJob)] == ["completed"]
    # A draft that was written while the page waited leaves no job.
    body = press(firm, text="They need 5 new laptops").json()
    db_session.add(AgentRun(proposal_id=UUID(body["proposal_id"]), agent_name="proposal_writer", model_used="writer", status="completed"))
    db_session.commit()
    assert firm.post(f"/api/v1/proposals/{body['proposal_id']}/intake", json={"client_unknown": True}).json()["writing"] == "started"
    assert len(rows(db_session, WriteJob)) == 1


def test_after_a_refusal_only_a_press_starts_the_writing(firm, db_session, model, monkeypatch):
    request_id = str(uuid4())
    with monkeypatch.context() as full:
        full.setattr(generation_usage, "check", refuse)
        body = press(firm, request_id=request_id).json()
    assert body["writing"] == "refused"
    url = f"/api/v1/proposals/{body['proposal_id']}/intake"
    assert firm.post(url, json={"title": "Better title"}).json()["writing"] == "refused" and rows(db_session, WriteJob) == []
    # The same press once more says what is there and starts nothing: only a press on the proposal itself does.
    assert press(firm, request_id=request_id).json()["writing"] == "refused" and rows(db_session, WriteJob) == []
    assert firm.post(url, json={"write": True}).json()["writing"] == "started" and len(rows(db_session, WriteJob)) == 1


def test_very_many_blank_lines_are_read_at_once(firm, db_session, model):
    material = proposal_intake.Material([proposal_intake.Piece("text", "x", "a" + "\n" * 100_000 + "b")])
    began = monotonic()
    assert proposal_intake._plain_title(material, "") == "New proposal"
    proposal_intake._guess(material, proposal_intake.Firm(set(), set()))
    assert monotonic() - began < 1


def test_who_may_and_what_the_plan_allows(firm, signed_in, db_session, model, monkeypatch):
    assert press(signed_in(person("viewer", CLIENT_ORG))).status_code == 403
    assert press(signed_in(bound_key("member", CLIENT_ORG), membership_role="member")).status_code == 403
    body = press(firm, write="false").json()
    assert signed_in(person("owner", GLOBEX)).post(f"/api/v1/proposals/{body['proposal_id']}/intake", json={"title": "x"}).status_code == 404

    monkeypatch.setattr(generation_usage, "check", refuse)
    body = press(firm).json()  # made and kept; only the writing has no room
    assert (body["writing"], body["refused"]["message"]) == ("refused", "All used")
    monkeypatch.setattr(generation_usage, "check_plan_of", refuse)
    before = len(model["calls"])
    assert press(firm).status_code == 402 and len(model["calls"]) == before


def test_the_same_press_again_starts_nothing_and_a_sent_proposal_is_never_written(firm, db_session, model):
    request_id = str(uuid4())
    body = press(firm, request_id=request_id, write="false").json()
    assert press(firm, request_id=request_id).json() == body and body["writing"] == "not_asked"
    [proposal] = rows(db_session, Proposal)
    proposal.status = "sent"
    db_session.add(proposal)
    db_session.commit()
    answer = firm.post(f"/api/v1/proposals/{body['proposal_id']}/intake", json={"write": True})
    assert answer.status_code == 409 and "was sent" in answer.json()["detail"]
    proposal_intake.start_writing(db_session, rows(db_session, Proposal)[0], pressed=True)
    assert rows(db_session, WriteJob) == [] and len(model["calls"]) == 1


def test_a_name_is_looked_for_in_one_line_and_a_long_file_is_cut():
    nobody = proposal_intake.Firm(set(), set())
    notes = proposal_intake.Material([proposal_intake.Piece("text", "x", "Client:\n\n\nHarbor Bakery\nnew website")])
    assert proposal_intake._guess(notes, nobody) == ""  # the name stands on the line of its label, or it is none
    notes.pieces[0].text = "Client:  Harbor Bakery\nLena wants a new website"
    assert proposal_intake._guess(notes, nobody) == "Harbor Bakery"
    hostile = proposal_intake.Material([proposal_intake.Piece("text", "x", "A" + " \n" * 200_000 + "B " * 200_000 + "b")])
    began = monotonic()
    proposal_intake._guess(hostile, nobody)
    assert proposal_intake._plain_title(hostile, "") == "New proposal" and monotonic() - began < 1
    long = proposal_intake.gather(files=[("long.txt", lambda: b"word " * 100_000)])
    assert len(long.pieces[0].text) <= proposal_intake.MAX_FILE_CHARS
    assert long.notes == ["long.txt is very long, so only its first part was used."]


def test_a_wrong_choice_costs_no_reading_and_a_reading_counts_whatever_becomes_of_it(firm, db_session, model, monkeypatch):
    assert press(firm, client_id=str(uuid4())).status_code == 404
    assert press(firm, service_key="gone").status_code == 422 and model["calls"] == []
    monkeypatch.setattr(proposal_intake, "READS_PER_DAY", 2)
    model["answer"] = RuntimeError("no answer")
    assert press(firm, write="false").json()["read"] is False  # it failed, and it counts
    model["answer"] = GOOD
    assert press(firm, write="false").json()["read"] is True
    for run in rows(db_session, AgentRun):  # as when the proposals are deleted
        db_session.delete(run)
    db_session.commit()
    body = press(firm, write="false").json()
    assert (body["read"], body["notes"], len(model["calls"])) == (False, [proposal_intake.NOT_READ], 2)


def test_the_upload_slot_is_held_until_the_files_are_read_and_the_intakes_at_once_are_counted(monkeypatch):
    import asyncio

    from app.api import body_limit

    uploads, intakes, seen, sent = threading.BoundedSemaphore(1), threading.BoundedSemaphore(1), [], []
    monkeypatch.setattr(body_limit, "UPLOAD_SLOTS", uploads)
    monkeypatch.setattr(body_limit, "INTAKE_SLOTS", intakes)

    async def app(scope, receive, send):
        await receive()
        seen.append(("body is in", uploads._value, intakes._value))
        body_limit.files_read(scope)
        seen.append(("files are read", uploads._value, intakes._value))

    async def receive():
        return {"type": "http.request", "body": b"x", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/api/v1/proposals/intake", "headers": []}
    limit = body_limit.UploadBodyLimit(app, "/api/v1")
    asyncio.run(limit(dict(scope), receive, send))
    assert seen == [("body is in", 0, 0), ("files are read", 1, 0)] and (uploads._value, intakes._value) == (1, 1)
    intakes.acquire()  # one runs already
    asyncio.run(limit(dict(scope), receive, send))
    assert sent[0]["status"] == 503 and len(seen) == 2 and uploads._value == 1
    order = []
    proposal_intake.gather(files=[(name, lambda name=name: order.append(name) or b"words") for name in ("a.txt", "b.txt")])
    assert order == ["a.txt", "b.txt"]


def test_a_members_own_private_client_is_none_for_a_proposal_the_team_shares(firm, db_session, model):
    private = Client(company_name="Only Mine", organization_id=CLIENT_ORG, membership_id=uuid4())
    db_session.add(private)
    db_session.commit()
    with pytest.raises(LookupError):
        proposal_intake.choice(db_session, private.id, None)
    assert press(firm, client_id=str(private.id)).status_code == 404 and rows(db_session, Proposal) == [] and model["calls"] == []


def test_the_firms_own_website_is_never_its_client():
    material = proposal_intake.Material([proposal_intake.Piece("text", "x", "They need 5 laptops")],
                                        site=proposal_intake.Site(host="www.acme-it.com", address="https://acme-it.com/about", name="Acme IT"))
    proposal_intake._not_own_site(material, proposal_intake.Firm({"acme it"}, {"acme-it.com"}))
    assert material.site is None and material.notes == [proposal_intake.OWN_SITE]
    assert [given.kind for given in material.given] == ["text"]


def test_a_press_that_waits_for_the_same_one_holds_no_upload_slot():
    from starlette.exceptions import HTTPException

    from app.api import body_limit

    uploads = threading.BoundedSemaphore(1)
    uploads.acquire()
    scope = {body_limit.SLOT_KEY: body_limit._Slot(uploads)}
    proposal_id, inside, done, seen = uuid4(), threading.Event(), threading.Event(), []

    def first():
        with proposal_intake.once(proposal_id):
            inside.set()
            done.wait(5)

    def waiting():
        body_limit.files_read(scope)
        seen.append(uploads._value)
        done.set()

    thread = threading.Thread(target=first)
    thread.start()
    assert inside.wait(5)
    with proposal_intake.once(proposal_id, waiting=waiting):
        assert seen == [1]  # given back before the wait, and asked for once
        body_limit.files_to_read(scope)  # the first one made nothing, so this one reads its files itself
        assert uploads._value == 0
    thread.join(5)
    body_limit.files_read(scope)
    body_limit.files_read(scope)
    scope[body_limit.SLOT_KEY].release()
    assert uploads._value == 1  # given back once, however many ways out asked for it
    uploads.acquire()  # somebody else's upload
    with pytest.raises(HTTPException) as busy:
        body_limit.files_to_read(scope)
    assert busy.value.status_code == 503 and uploads._value == 0


def test_a_workspace_has_two_proposals_read_at_once_and_no_more(firm, db_session, model, monkeypatch):
    monkeypatch.setitem(proposal_intake._now, GLOBEX, 2)  # another workspace is busy: this one has its own two
    monkeypatch.setitem(proposal_intake._now, CLIENT_ORG, 1)
    request_id = str(uuid4())
    assert press(firm, request_id=request_id, write="false").status_code == 201
    assert press(firm, text="   ").status_code == 422 and proposal_intake._now[CLIENT_ORG] == 1  # given back on each way out
    monkeypatch.setitem(proposal_intake._now, CLIENT_ORG, 2)
    answer = press(firm)
    assert (answer.status_code, answer.json()["detail"]) == (429, "Two proposals are already being read. Try again in a moment.")
    assert press(firm, request_id=request_id).status_code == 201  # the same press again reads nothing, so it needs no place
    assert proposal_intake._now[CLIENT_ORG] == 2 and len(model["calls"]) == len(rows(db_session, Proposal)) == 1


def test_ten_presses_of_the_same_leave_room_for_another_workspace():
    from starlette.exceptions import HTTPException

    from app.api import body_limit

    permits = threading.BoundedSemaphore(8)
    proposal_id, workspace, inside, done, waited, refused = uuid4(), uuid4(), threading.Event(), threading.Event(), [], []

    def first():
        with proposal_intake.once(proposal_id, workspace=workspace):
            inside.set()
            done.wait(10)

    def again():  # as the middleware and the route do it
        permits.acquire()
        scope = {body_limit.PERMIT_KEY: body_limit._Slot(permits)}
        try:
            with proposal_intake.once(proposal_id, waiting=lambda: (body_limit.waits(scope), waited.append(1)), workspace=workspace):
                pass
        except proposal_intake.Busy as exc:
            refused.append(str(exc))
        finally:
            scope[body_limit.PERMIT_KEY].release()

    permits.acquire()  # the one that reads
    threads = [threading.Thread(target=first), *(threading.Thread(target=again) for _ in range(10))]
    threads[0].start()
    assert inside.wait(5)
    for number, thread in enumerate(threads[1:], 1):
        thread.start()
        until = monotonic() + 5
        while len(waited) + len(refused) < number and monotonic() < until:
            threading.Event().wait(0.005)
    until = monotonic() + 5
    while permits._value < 7 and monotonic() < until:
        threading.Event().wait(0.005)
    # Four wait and hold nothing, six were told to try again: seven places are free for another workspace.
    assert (len(waited), refused, proposal_intake._waiting) == (4, [proposal_intake.MANY_WAIT] * 6, {workspace: 4})
    proposal_intake._waiting[other := uuid4()] = 4  # with another workspace's four, eight wait in all: nobody else does
    with pytest.raises(proposal_intake.Busy, match="Too many proposals are waiting"), proposal_intake.once(proposal_id, workspace=uuid4()):
        pass
    del proposal_intake._waiting[other]
    assert permits._value == 7 and permits.acquire(blocking=False)  # another workspace starts its reading
    done.set()
    [thread.join(10) for thread in threads]
    assert permits._value == 6 and proposal_intake._waiting == {}  # each one given back once
    one = threading.BoundedSemaphore(1)
    one.acquire()
    scope = {body_limit.PERMIT_KEY: body_limit._Slot(one)}
    body_limit.waits(scope)
    one.acquire()  # somebody else reads now
    with pytest.raises(HTTPException) as busy:
        body_limit.files_to_read(scope)  # this one would have to read itself after all
    assert (busy.value.status_code, busy.value.detail) == (429, "Many proposals are being read right now. Try again in a moment.")
