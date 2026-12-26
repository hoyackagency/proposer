# ruff: noqa: F401,F811 -- pytest fixtures
"""What one past proposal says stays with that job, a yes counts for its own file, and what is still set after an undo (17-50)."""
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

TERMS, VALID = "services.commercial.payment_terms", "services.commercial.validity_days"
OUT = ["Tablets for the stores", "mobile data plans", "changes to the accounting system"]
JOB = ("Proposal: Produce ordering app\nPrepared for: Tidemark Grocers\nPrepared by: Pinemill Networks\n"
       "Produce ordering app: screens for store managers and a nightly order file. $160 per hour, 120 hours, $19,200.\nStore rollout support: we visit each store once. $135 per hour, 40 hours, $5,400.\n"
       "Not included: " + ", ".join(OUT) + ".\n30 percent is due at signing. Invoices are due in 15 days. This proposal is valid for 30 days.\n")


def job_answers():
    def service(name, rate, hours, made):
        return quote({"name": name, "description": f"A {name.lower()}", "deliverables": [made], "exclusions": OUT, "default_billing_rate": rate,
                      "pricing_table": [{"milestone": name, "hours": hours, "estimate": rate * hours}]}, f"{name}: {made}")
    return {"services": {"commercial": {"payment_terms": quote({"fixed_price": {"deposit_percent": 30, "net_days": 15}}, "30 percent is due at signing"),
                                        "validity_days": quote(30, "valid for 30 days")},
                         "offerings": [service("Produce ordering app", 160, 120, "screens for store managers"), service("Store rollout support", 135, 40, "we visit each store once")]}}


def saved_services(session):
    from sqlmodel import select

    from app.models import Campaign

    session.expire_all()
    return {row.name: row for row in session.exec(select(Campaign).where(Campaign.kind == "offering", Campaign.is_active.is_(True)))}


def status(reader, body):
    return reader.client.get(f"{ROOT}/{body['id']}").json()


def test_a_service_from_one_past_proposal_brings_its_name_and_not_the_terms_of_that_job(reader, db_session):
    write(db_session, "identity", prepared_by="Pinemill Networks")
    write(db_session, "commercial", default_billing_rate=150)
    before = settings(db_session)
    reader.answers = job_answers()
    body = finish(reader.client, db_session, send(reader.client, ("old-proposal.txt", JOB.encode(), "text/plain"), fill_in="true"))
    reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": ["source:1"]})
    body, made = status(reader, body), saved_services(db_session)
    assert sorted(made) == ["Produce ordering app", "Store rollout support"] and made["Store rollout support"].description
    for row in made.values():
        text = repr(row.model_dump())
        assert not any(line in text for line in (*OUT, "screens for store managers", "we visit each store once", "19200", "5400")) and row.default_billing_rate == 150
    assert settings(db_session).commercial == before.commercial  # no 30 days, no 30 percent
    waiting = [(path, field["proposed"]) for path, field in fields(body).items() if field["hold"] and not field["decision"]]
    for at in (0, 1):  # each with its own Add, for each service
        assert [value for path, value in waiting if path.startswith(f"services.offerings[{at}].exclusions")] == OUT
        assert {path.rpartition(".")[2].partition("[")[0] for path, _ in waiting if path.startswith(f"services.offerings[{at}].")} == {
            "exclusions", "deliverables", "default_billing_rate", "pricing_table"}
    assert {(fields(body)[path]["hold"], fields(body)[path]["decision"]) for path in (TERMS, VALID)} == {("unsure", None)}
    path = next(path for path, value in waiting if value == "mobile data plans" and path.startswith("services.offerings[0]"))
    reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": [path, VALID]})
    made = saved_services(db_session)
    assert "mobile data plans" in repr(made["Produce ordering app"].model_dump()) and "mobile data plans" not in repr(made["Store rollout support"].model_dump())
    assert settings(db_session).commercial.validity_days == 30


def test_what_the_website_says_of_the_same_service_is_saved_as_before(reader, db_session):
    said = "Laptop setup: we install and label each laptop. Not included: the laptop itself."
    reader.answers = {"services": {"commercial": {"default_billing_rate": quote(140, "We charge $140 an hour")}, "offerings": [
        quote({"name": "Laptop setup", "deliverables": ["we install and label each laptop"], "exclusions": ["the laptop itself"]}, said)]}}
    finish(reader.client, db_session, send(reader.client, texts=[f"We charge $140 an hour. {said}"], fill_in="true"))
    assert "the laptop itself" in repr(saved_services(db_session)["Laptop setup"].model_dump())


def test_a_yes_counts_for_its_own_file_and_for_the_same_content_only(reader, db_session):
    ours = ["We do not subcontract field work", "We own our vans"]
    first, second = (f"Proposal: Ordering app\nPrepared by: Pinemill Networks\n{line}.\n".encode() for line in ours)

    def give(file, data):
        reader.answers = {"business": {"prepared_by": quote("Pinemill Networks", "Prepared by: Pinemill Networks")},
                          "facts": lambda text: {"facts": [quote(line, line) for line in ours if line in text]}}
        body = finish(reader.client, db_session, send(reader.client, (file, data, "text/plain"), fill_in="true"))
        return body, {source["name"]: source["asks"] for source in body["sources"]}

    body, asks = give("a.txt", first)
    assert asks == {"a.txt": "now"}
    reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": ["source:1"]})
    assert settings(db_session).identity.prepared_by == "Pinemill Networks"
    assert give("b.txt", first)[1] == {"b.txt": None}  # the very same content under another name
    assert settings(db_session).writer.facts == ours[:1]
    assert give("c.txt", second)[1] == {"c.txt": "now", "b.txt": None} and settings(db_session).writer.facts == ours[:1]


def test_a_value_that_is_typed_answers_its_question_at_the_next_look(reader, db_session):
    def side(percent):
        return quote({"fixed_price": {"deposit_percent": percent, "net_days": 15}}, f"{percent} percent is due at signing")
    reader.answers = {"services": lambda text: {"commercial": {"payment_terms": side(40 if "40 percent" in text else 35)}}}
    body = finish(reader.client, db_session, send(reader.client, texts=["40 percent is due at signing, in 15 days."], fill_in="true"))
    body = finish(reader.client, db_session, send(reader.client, texts=["35 percent is due at signing, in 15 days."], fill_in="true"))
    assert fields(body)[TERMS]["hold"] in ("conflict", "replaces")
    now = settings(db_session).commercial.payment_terms.model_dump()
    write(db_session, "commercial", payment_terms={**now, "fixed_price": {"deposit_percent": 25, "net_days": 15}})
    body = reader.client.post(f"{ROOT}/{body['id']}/save-stated").json()  # what the page does after a save of its own
    assert fields(body)[TERMS]["decision"]["state"] == "skipped" and settings(db_session).commercial.payment_terms.fixed_price.deposit_percent == 25


def test_a_value_that_is_emptied_does_not_come_back_by_itself(reader, db_session):
    street = ["1 Oak Street", "Austin, TX 78701"]
    write(db_session, "identity", address_lines=street)
    reader.answers = {"business": {"address_lines": quote(street, "1 Oak Street, Austin, TX 78701")}}
    body = finish(reader.client, db_session, send(reader.client, texts=["Find us at 1 Oak Street, Austin, TX 78701."], fill_in="true"))
    write(db_session, "identity", address_lines=[])
    reader.client.post(f"{ROOT}/{body['id']}/save-stated")
    assert settings(db_session).identity.address_lines == []


def test_after_an_undo_the_page_is_told_what_is_still_set_and_why(reader, db_session):
    write(db_session, "identity", prepared_by="Pinemill Networks", legal_name="Pinemill LLC", signature={"name": "Dana Walker", "title": "Owner", "email": "dana@pinemill.example", "phones": [], "scheduling_url": None})
    write(db_session, "writer", facts=["We like dogs."])
    write(db_session, "commercial", validity_days=60)
    reader.answers = {"services": {"commercial": {"payment_terms": quote({"fixed_price": {"deposit_percent": 40, "net_days": 15}}, "40 percent is due at signing"), "validity_days": quote(45, "valid for 45 days")}},
                      "business": {"address_lines": quote(["1 Oak Street", "Austin, TX 78701"], "1 Oak Street, Austin, TX 78701")}}
    body = finish(reader.client, db_session, send(reader.client, texts=["40 percent is due at signing, in 15 days. Offers are valid for 45 days. 1 Oak Street, Austin, TX 78701."], fill_in="true"))
    assert "still_set" not in body
    now = settings(db_session).commercial.payment_terms.model_dump()
    write(db_session, "commercial", payment_terms={**now, "fixed_price": {"deposit_percent": 25, "net_days": 15}})  # typed over what was filled in
    reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True})
    told = reader.client.get(f"{ROOT}/latest").json()["still_set"]  # also after a reload
    assert {(one["label"], one["why"], one["clear"]) for one in told} == {
        ("business name", "yours", True), ("legal name", "yours", True), ("who signs", "yours", True), ("payment terms", "yours", True),
        ("days a proposal is valid", "before", True), ("1 fact", "before", False)}
    for path in (TERMS, "account.person.full_name", VALID):
        told = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"paths": [path]}).json()["fill"]["still_set"]
        assert path not in [one["path"] for one in told]
    now = settings(db_session)
    assert now.identity.signature is None and now.commercial.validity_days is None and now.commercial.payment_terms.fixed_price.deposit_percent != 25


def test_payment_terms_a_person_typed_beside_what_a_read_offered_are_theirs_after_an_undo(reader, db_session):
    """17-50, round after the fix: 35 percent was typed into the box while the file's 30 percent stood under "Also found".
    After "Undo all of it" the page said "There before, and we cannot say who set it: ... payment terms"."""
    now = settings(db_session).commercial.payment_terms.model_dump()
    write(db_session, "commercial", payment_terms={**now, "fixed_price": {"deposit_percent": 25, "net_days": 15}})
    reader.answers = {"services": {"commercial": {"payment_terms": quote({"fixed_price": {"deposit_percent": 30, "net_days": 15}}, "30 percent is due at signing")}},
                      "business": {"address_lines": quote(["1 Oak Street", "Austin, TX 78701"], "1 Oak Street, Austin, TX 78701")}}
    body = finish(reader.client, db_session, send(reader.client, texts=["30 percent is due at signing, in 15 days. 1 Oak Street, Austin, TX 78701."], fill_in="true"))
    assert fields(body)[TERMS]["decision"] is None and settings(db_session).commercial.payment_terms.fixed_price.deposit_percent == 25
    write(db_session, "commercial", payment_terms={**now, "fixed_price": {"deposit_percent": 35, "net_days": 15}})  # typed into the box
    reader.client.post(f"{ROOT}/{body['id']}/save-stated")  # what the page does after a save of its own
    told = reader.client.post(f"{ROOT}/{body['id']}/undo", json={"all": True}).json()["fill"]["still_set"]
    assert ("payment terms", "yours") in {(one["label"], one["why"]) for one in told}
    assert settings(db_session).commercial.payment_terms.fixed_price.deposit_percent == 35
