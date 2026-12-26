# ruff: noqa: F401,F811 -- pytest fixtures
"""What an old proposal gives, and an undo of everything that reaches the reads from before (17-48)."""
from app.services.setup_fill import screen
from tests.test_setup_fill_by_itself import (
    CLIENT_ORG,
    ROOT,
    enabled,
    fields,
    finish,
    found,
    http,
    member,
    offline,
    person,
    quote,
    reader,
    role,
    send,
    settings,
    signed_in,
    write,
)


def test_only_what_a_past_proposal_says_of_the_firm_itself_becomes_a_fact(reader, db_session):
    """17-48, 2: one yes to the file says whose it is, and not that its scope is true for every client."""
    write(db_session, "identity", prepared_by="Pinemill Networks")
    job = ["Tablets for the stores, mobile data plans, and changes to the accounting system are not included",
           "The produce ordering app includes screens for store managers and a page for the buyer", "After launch we answer questions for 30 days",
           "We visit each store once", "This proposal is valid for 30 days"]
    firm = ["Pinemill Networks was founded in 2012", "We do not subcontract field work"]
    text = "Proposal: Produce ordering app\nPrepared for: Tidemark Grocers\nPrepared by: Pinemill Networks\n" + "\n".join(line + "." for line in (*job, *firm))
    reader.answers = {"facts": {"facts": [quote(line, line) for line in (*job, *firm)]}}
    body = finish(reader.client, db_session, send(reader.client, ("old.txt", text.encode(), "text/plain"), fill_in="true"))
    reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": ["source:1"]})
    body = reader.client.get(f"{ROOT}/{body['id']}").json()
    assert settings(db_session).writer.facts == firm
    assert all(found(body, line)["hold"] and not found(body, line)["decision"] for line in job)  # each with its own Add
    # The same words in a text about the business are its own.
    reader.answers = {"facts": {"facts": [quote("We visit each store once", "We visit each store once")]}}
    finish(reader.client, db_session, send(reader.client, texts=["About us. We visit each store once."], fill_in="true"))
    assert "We visit each store once" in settings(db_session).writer.facts


def test_a_promise_that_was_answered_with_yes_is_not_asked_again_in_other_words(reader, db_session):
    write(db_session, "writer", facts=["We answer support messages within four business hours, from 7 AM to 6 PM."])
    again, other = "Support messages answered within four business hours", "We answer support messages within two business hours"
    reader.answers = {"facts": {"facts": [quote(again, again), quote(other, other)]}}
    body = finish(reader.client, db_session, send(reader.client, texts=[f"{again}. {other}."], fill_in="true"))
    assert (found(body, again)["hold"], found(body, again)["status"]) == (None, "same") and found(body, other)["hold"] == "commitment"


def test_undo_all_takes_out_what_an_earlier_read_saved_and_names_what_was_there_before(reader, db_session):
    """17-48, 3: a later source that says something else about a place hides that the first one filled it."""
    TERMS, WHERE = "services.commercial.payment_terms", "business.identity.address_lines"

    def give(percent, street, facts=()):
        said = f"{percent} percent is due at signing"
        reader.answers = {"services": {"commercial": {"payment_terms": quote({"fixed_price": {"deposit_percent": percent, "net_days": 15}}, said)}},
                          "business": {"address_lines": quote([street, "Austin, TX 78701"], f"{street}, Austin, TX 78701")},
                          "facts": {"facts": [quote(line, line) for line in facts]}}
        text = f"{said}, and invoices are due in 15 days. Pinemill Networks, {street}, Austin, TX 78701. {' '.join(line + '.' for line in facts)}"
        return finish(reader.client, db_session, send(reader.client, texts=[text], fill_in="true"))

    write(db_session, "identity", prepared_by="Pinemill Networks", website="https://pinemill.example")
    write(db_session, "commercial", validity_days=45)
    before = settings(db_session)
    give(40, "1 Oak Street", ["We work in Austin"])
    now = settings(db_session)
    assert now.commercial.payment_terms.fixed_price.deposit_percent == 40 and now.identity.address_lines[0] == "1 Oak Street"
    body = give(25, "9 Elm Street", ["We speak English"])
    assert settings(db_session).commercial.payment_terms.fixed_price.deposit_percent == 40 and found(body, "9 Elm")["hold"] == "replaces"

    said = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True}).json()
    now = settings(db_session)
    assert now.commercial.payment_terms == before.commercial.payment_terms and now.identity.address_lines == [] and now.writer.facts == []
    assert said["refused"] == [] and now.identity.website  # no read spoke of the website or of the 45 days

    undone = [path for path, field in fields(said["fill"]).items() if (field["decision"] or {}).get("state") == "undone"]
    assert reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": undone}).status_code == 200
    now = settings(db_session)
    assert now.commercial.payment_terms.fixed_price.deposit_percent == 40 and now.identity.address_lines[0] == "1 Oak Street"
    assert sorted(now.writer.facts) == ["We speak English", "We work in Austin"]

    # What a person has set since stays, is named, and can be cleared.
    write(db_session, "identity", address_lines=["5 Pine Road", "Austin, TX 78701"])
    said = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True}).json()
    assert settings(db_session).identity.address_lines[0] == "5 Pine Road" and settings(db_session).commercial.payment_terms == before.commercial.payment_terms
    assert said["refused"] == [{"path": WHERE, "message": "This was there before: address."}]
    assert reader.client.post(f"{ROOT}/{body['id']}/undo", json={"paths": [WHERE]}).status_code == 200
    assert settings(db_session).identity.address_lines == [] and TERMS in fields(said["fill"])


def test_an_answer_of_the_person_to_a_later_read_is_not_undone_behind_it(reader, db_session):
    said = "services.commercial.payment_terms"

    def give(percent):
        words = f"{percent} percent is due at signing"
        reader.answers = {"services": {"commercial": {"payment_terms": quote({"fixed_price": {"deposit_percent": percent, "net_days": 15}}, words)}}}
        return finish(reader.client, db_session, send(reader.client, texts=[f"{words}, and invoices are due in 15 days."], fill_in="true"))

    give(40)
    body = give(25)
    reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": [said]})
    answer = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True}).json()
    assert settings(db_session).commercial.payment_terms.fixed_price.deposit_percent == 25
    assert answer["refused"] == [{"path": said, "message": "This was there before: payment terms."}]


def test_a_long_run_of_signs_or_empty_lines_is_looked_at_at_once():
    """An uploaded text can be made of anything, and the look at it must not grow with the square of its length."""
    from time import monotonic

    from app.services.setup_fill import facts

    names, began = screen.Names(ours=("Pinemill Networks",)), monotonic()
    for long in ("-" * 240_000, "\n" * 240_000, "- \n" * 80_000, " ." * 120_000, "\n" * 120_000 + "*" * 120_000 + "x"):
        assert not facts.for_a_job(long) and not facts.about_firm(long, None, names) and not facts.missed_promises([], {1: long}, names)
    assert monotonic() - began < 2
    assert facts.for_a_job("\n" * 1000 + "** Prepared for: Tidemark Grocers") and not facts.for_a_job("We look after computers.\nPrepared meals are not our work.")
