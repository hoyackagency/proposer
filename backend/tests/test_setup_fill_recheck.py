# ruff: noqa: F811 -- pytest fixtures
"""What the live recheck of December 24, 2026 found (17-19-RECHECK.md)."""
import pytest

from app.services import settings_store
from app.services.setup_fill import batch
from tests.settings_fixtures import CLIENT_ORG, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import LEGAL, ROOT, accept, fields, finish, reader, save, send, state  # noqa: F401
from tests.test_setup_fill_extractor import quote
from tests.test_setup_fill_worker import enabled  # noqa: F401

BUSINESS, FACT = "business.identity.prepared_by", "facts.facts[0]"


def settings(session):
    session.expire_all()
    return settings_store.get_org_settings(session, CLIENT_ORG)


def read(reader, session, *files, texts=()):
    body = finish(reader.client, session, send(reader.client, *((name, text.encode()) for name, text in files), texts=texts))
    return body, save(reader.client, body)


def skip(reader, body, *paths):
    result = reader.client.post(f"{ROOT}/{body['id']}/skip", json={"paths": list(paths)})
    assert result.status_code == 200, result.text
    return fields(result.json())


# ---- a person is not the business ----

@pytest.mark.parametrize("text, name, signer", [
    ("Proposals are signed by Dana Whitlock.", "Dana Whitlock", None),
    ("Proposals are signed by Dana Whitlock, Director.", "Dana Whitlock", "Dana Whitlock"),
    ("Signed by: Priya Holloway, Owner", "Priya Holloway, Owner", None),
    ("Lena Marsh is our owner and signs every proposal.", "Lena Marsh", None),
    ("Morgan R. Reyes will send you the papers.", "Morgan Reyes", "Morgan R. Reyes")])
@pytest.mark.parametrize("as_file", [False, True])
def test_a_person_who_signs_is_never_offered_as_the_business(reader, db_session, text, name, signer, as_file):
    text = f"We repair tills. {text} {name}"
    reader.answers = {"business": {"prepared_by": [quote(name, name)], "legal_name": [quote(name, name)]},
                      "account": {"full_name": [quote(signer, signer)]} if signer else {},
                      "facts": {"facts": [quote("We repair tills", "We repair tills")]}}
    body, found = read(reader, db_session, *([("about.txt", text)] if as_file else []), texts=[] if as_file else [text])
    assert not {BUSINESS, LEGAL} & set(found) and all(name not in about["business"] for about in _about(db_session, body))
    if as_file:
        accept(reader.client, body, "source:1")
    identity = settings(db_session).identity
    assert name not in (identity.prepared_by, identity.legal_name)


def _about(session, body):
    from tests.test_setup_fill_batch import stored
    return stored(session, body).result_json["about"].values()


@pytest.mark.parametrize("text, name", [
    ("Dana Whitlock Consulting repairs tills. Signed by Dana Whitlock, Owner.", "Dana Whitlock Consulting"),
    ("Dana Whitlock LLC repairs tills. Signed by Dana Whitlock, Owner.", "Dana Whitlock LLC"),
    ("I am a sole trader and my business is called Dana Whitlock. Signed by Dana Whitlock.", "Dana Whitlock"),
    ("Business name: Dana Whitlock. Signed by Dana Whitlock, Owner.", "Dana Whitlock"),
    ("Dana Whitlock is a sole trader in Leeds. Signed by Dana Whitlock.", "Dana Whitlock")])
def test_a_firm_named_after_its_owner_keeps_its_name(reader, db_session, text, name):
    reader.answers = {"business": {"legal_name": [quote(name, name)]}, "account": {"full_name": [quote("Dana Whitlock", "Dana Whitlock")]}}
    _, found = read(reader, db_session, texts=[text])
    assert found[LEGAL]["proposed"] == name


def test_a_name_left_after_a_no_is_shown_before_it_is_saved(reader, db_session):
    one, two = "Copper Finch Ltd works in Leeds.", "Velvet Heron Ltd works in York."
    reader.answers = {"business": lambda text: {"legal_name": [quote(name, name) for name in ("Copper Finch Ltd", "Velvet Heron Ltd") if name in text]}}
    body, found = read(reader, db_session, ("one.txt", one), ("two.txt", two))
    accept(reader.client, body, "source:1")
    found = skip(reader, body, "source:2")
    assert (state(found, LEGAL), found[LEGAL]["proposed"]) == ("unsure", "Copper Finch Ltd")
    assert settings(db_session).identity.legal_name != "Copper Finch Ltd"


# ---- a no to a file holds ----

STREET = "business.identity.address_lines"
THEIRS = ("Juniper Quay Optics Ltd asks Acme for a quote. Juniper Quay Optics Ltd, 14 Lantern Row, York. "
          "Juniper Quay grinds lenses for schools.")
OURS = "Acme Networks LLC, 3 Beacon Steps, Salem. Acme Networks LLC wires offices."
OTHER = "Alder Row Pharmacy Ltd, 9 Mill Lane, Leeds. Alder Row fills prescriptions."


def _firms(reader):
    firms = {THEIRS: ("Juniper Quay Optics Ltd", ["14 Lantern Row", "York"], "Juniper Quay grinds lenses for schools"),
             OURS: ("Acme Networks LLC", ["3 Beacon Steps", "Salem"], "Acme Networks LLC wires offices"),
             OTHER: ("Alder Row Pharmacy Ltd", ["9 Mill Lane", "Leeds"], "Alder Row fills prescriptions")}
    reader.answers = {
        "business": lambda text: {"legal_name": [quote(name, name) for said, (name, _, _) in firms.items() if said in text],
                                  "address_lines": [quote(lines, ", ".join(lines)) for said, (_, lines, _) in firms.items() if said in text]},
        "facts": lambda text: {"facts": [quote(fact, fact) for said, (_, _, fact) in firms.items() if said in text]}}


def _shown(found):
    """Everything that is offered or saved."""
    return str([(field["proposed"], field["options"]) for path, field in found.items() if state(found, path) != "skipped"])


@pytest.mark.parametrize("together", [False, True])  # with another firm's file, so that its name is one side of a dispute
def test_a_refused_file_gives_nothing_when_it_is_read_again(reader, db_session, together):
    _firms(reader)
    files = [("request.txt", THEIRS), *([("alder.txt", OTHER)] if together else [])]
    body, _ = read(reader, db_session, *files)
    assert "Juniper" not in _shown(skip(reader, body, "source:1"))
    again, found = read(reader, db_session, ("request-copy.txt", THEIRS))
    assert "Juniper" not in _shown(found) and "Lantern" not in _shown(found)
    source = next(one for one in again["sources"] if one["name"] == "request-copy.txt")
    assert source["ours"] is False and source["message"] == batch.REFUSED
    third, found = read(reader, db_session, ("ours.txt", OURS))
    assert "Juniper" not in _shown(found) and "Lantern" not in _shown(found) and "3 Beacon Steps" in _shown(found)
    if not together:  # the person changes their mind
        source = next(one["id"] for one in third["sources"] if one["name"] == "request-copy.txt")
        accept(reader.client, third, f"source:{source}")
        found = save(reader.client, third)
        assert "Juniper Quay grinds" in _shown(found) and "3 Beacon Steps" in _shown(found)  # our own address stays the answer
        body = reader.client.get(f"{ROOT}/{third['id']}").json()
        assert next(one for one in body["sources"] if one["id"] == source)["message"] is None


def test_a_refused_file_read_with_our_own_is_no_side_of_a_question(reader, db_session):
    _firms(reader)
    body, _ = read(reader, db_session, ("request.txt", THEIRS))
    skip(reader, body, "source:1")
    body, found = read(reader, db_session, ("request.txt", THEIRS), ("ours.txt", OURS))
    assert "Juniper" not in _shown(found) and "Lantern" not in _shown(found)
    assert found[LEGAL]["proposed"] == "Acme Networks LLC" and not found[LEGAL]["options"]
    assert not any("Juniper" in fact for fact in settings(db_session).writer.facts)


def test_a_no_given_while_the_file_is_read_again_holds_too(reader, db_session):
    _firms(reader)
    body, _ = read(reader, db_session, ("request.txt", THEIRS))
    sent = send(reader.client, ("request.txt", THEIRS.encode()), ("ours.txt", OURS.encode()))

    def suggest(text):
        skip(reader, body, "source:1")
        return {}

    reader.answers["suggest"] = suggest
    found = save(reader.client, finish(reader.client, db_session, sent))
    assert "Juniper" not in _shown(found) and "3 Beacon Steps" in _shown(found)


# ---- a plain list of prices ----

ITEMS = ["Wall mount for a screen: $120", "Desk phone: $25 per phone", "Printer setup: $80", "Router swap: $1,150", "Tablet lease: $15 per tablet",
         "Cable run - $60", "Door camera: 240 USD", "Shop audit: from $300", "On-site help: $95 per hour", "Till repair\t$75", "Backup check .... $45", "4. New laptop: $99.50"]
NAMES = ["Wall mount for a screen", "Desk phone", "Printer setup", "Router swap", "Tablet lease", "Cable run", "Door camera", "Shop audit",
         "On-site help", "Till repair", "Backup check", "New laptop"]
PRICES = [120, 25, 80, 1150, 15, 60, 240, 300, 95, 75, 45, 99.5]


def _services(names, **more):
    return {"services": {"offerings": [quote({"name": name, **more}, name) for name in names]}}


def _prices(found):
    values = [field["proposed"] for path, field in found.items() if path.endswith((".pricing_table", ".default_billing_rate"))
              and path.startswith("services.offerings") and field["proposed"] is not None]
    return sorted(value[0]["estimate"] if isinstance(value, list) else value for value in values)


@pytest.mark.parametrize("missing", [0, 2])  # the reader may miss some of the services too
def test_every_price_of_a_plain_list_is_kept_with_one_question(reader, db_session, missing):
    text = "Acme price list\n" + "\n".join(ITEMS)
    reader.answers = _services(NAMES[missing:])
    body, found = read(reader, db_session, texts=[text])
    assert _prices(found) == sorted(PRICES)
    body = reader.client.get(f"{ROOT}/{body['id']}").json()
    question, = body["price_questions"]
    assert [one["prices"] for one in question["lists"]] == [12] and body["sources"][0]["message"] is None
    assert all(state(found, path) == "price" for path in question["paths"])


def test_a_price_that_finds_no_place_is_named_on_its_source(reader, db_session):
    text = "Acme repairs tills.\nTill repair: $75\nTill repair: $90\nPaper rolls: $4\nTotal: $169"
    reader.answers = _services(["Till repair"])
    body, found = read(reader, db_session, texts=[text])
    assert _prices(found) == [75]
    assert body["sources"][0]["message"] == "2 prices were left out: Till repair, Paper rolls. Add them in Offerings."


def test_a_price_the_check_took_out_is_named_too(reader, db_session):
    reader.answers = _services(["Till repair"], pricing_table=[{"milestone": "Yearly inspection", "estimate": 75}])
    body, _ = read(reader, db_session, texts=["Till repair costs 75 dollars"])
    assert body["sources"][0]["message"] == "A price was left out: Till repair. Add it in Offerings."


# ---- our own paper, and the paper of somebody else ----

WE = "We repair tills for shops"
OWN = ["Acme\nPrice list 2026\n{}.\nTill repair: $75", "ACME LLC\n3 Beacon Steps, Salem\nhello@acme.example\n{}.", "# Acme | IT for small shops\n\n{}.",
       "Price list\nAcme\n{}.", "Welcome to Acme.\n{}.", "Acme Night Watch\n{}. A guard looks after the screens at night.",
       "About Acme\nAcme works in Salem. {}. We rebuilt the network of Birch Market.", "Acme - our promise\n{}. You always reach a person.",
       "Company profile\nAcme\n\n{}.\nCall us, or write to acme.shop@gmail.com", "Acme Networks\nServices\n{}.\nCable run: $60"]
OTHERS = ["Acme\n3 Beacon Steps\nSalem\n\nDear Sir or Madam,\n{}. Our tills are broken.\n\nMary Finch", "Acme\nQuote 1182\n{}. 12 tills, $300 each\nBrass Otter",
          "Acme\n3 Beacon Steps\n\n{}. We need a new network by May.\nFinch Holdings", "Request for Acme\n{}.", "Acme, please quote us for ten tills.\n{}.",
          "Brass Otter Bakery\nAcme\nTills for March\n{}.", "Acme\n{}. We are looking for a partner in Salem.", "Acme\nInvoice 77\n{}.\nPay within 30 days",
          "Acme\nTills for the harbor shop\n{}.\norders@brassotter.example", "Acme\n{}.\nThank you for your visit on Monday.\nRegards,\nMary Finch",
          "To: Acme\nFrom: Finch\n{}.", "Acme and Finch Holdings\nWorking together\n{}.", "Acme\nTills for March\n{}.\nBrass Otter Bakery Ltd, York"]


@pytest.mark.parametrize("given", [None, "product"])
@pytest.mark.parametrize("text", OWN)
def test_our_own_paper_is_read_without_the_question(reader, db_session, text, given):
    text, name = text.format(WE), "Till care"
    reader.answers = {"facts": {"facts": [quote(WE, WE)]}}
    if given:
        text += f" {name} is our plan."
        name = "Night Watch" if "Night Watch" in text else name
        reader.answers |= {"business": {"prepared_by": [quote(name, name)]}, **_services([name])}
    _, found = read(reader, db_session, ("own.txt", text))
    assert state(found, FACT) == "saved" and WE in settings(db_session).writer.facts
    assert settings(db_session).identity.prepared_by != name and BUSINESS not in found


@pytest.mark.parametrize("given", [None, "Acme"])  # the reader may take the name in the first line for the sender's
@pytest.mark.parametrize("text", OTHERS)
def test_the_paper_of_somebody_else_still_asks(reader, db_session, text, given):
    text = text.format(WE)
    if given and text.endswith(("York", ".example")) or given and ("and Finch" in text or text.startswith("Brass")):
        given = "Brass Otter Bakery" if "Brass" in text else "Finch Holdings"  # these name their sender clearly
    reader.answers = {"facts": {"facts": [quote(WE, WE)]}, "business": {"prepared_by": [quote(given, given)]} if given else {}}
    _, found = read(reader, db_session, ("paper.txt", text))
    assert state(found, FACT) == "whose" and settings(db_session).writer.facts == []


# ---- facts ----

@pytest.mark.parametrize("fact", ["Phone 555-0147", "Call us at (512) 555-0147", "Write to desk@acme.example", "Tel: +44 20 7946 0958"])
def test_a_phone_number_or_mail_address_waits_for_a_yes(reader, db_session, fact):
    reader.answers = {"facts": {"facts": [quote(fact, fact), quote("We work from 2024-2026 plans", "We work from 2024-2026 plans")]}}
    _, found = read(reader, db_session, texts=[f"Acme. {fact}. We work from 2024-2026 plans."])
    assert [state(found, f"facts.facts[{at}]") for at in (0, 1)] == ["unsure", "saved"]
    assert settings(db_session).writer.facts == ["We work from 2024-2026 plans"]


def test_a_fact_that_repeats_a_service_or_past_work_is_left_out(reader, db_session):
    said = ["Help desk for computer and printer problems, billed by the hour", "We moved the harbor office over one weekend in March"]
    repeated = [f"Service: {said[0]}", "Past work: moved the harbor office over one weekend"]
    reader.answers = {
        "services": {"offerings": [quote({"name": "Help desk", "description": "Help desk for computer and printer problems",
                                          "default_pricing_method": "t_and_m"}, said[0])]},
        "experience": {"past_performance": [quote({"title": "harbor office", "summary": said[1]}, said[1])]},
        "facts": {"facts": [*(quote(fact, said[at]) for at, fact in enumerate(repeated)), quote("We answer in Spanish", "We answer in Spanish")]}}
    _, found = read(reader, db_session, texts=[". ".join([*said, *repeated, "We answer in Spanish"])])
    assert [field["proposed"] for path, field in found.items() if path.startswith("facts.")] == ["We answer in Spanish"]


def test_questions_that_were_skipped_stay_away_with_the_next_read(reader, db_session):
    text = "Acme. Dell laptops cost $900. Phone 555-0147."
    reader.answers = {"facts": {"facts": [quote("Phone 555-0147", "Phone 555-0147")]},
                      "services": {"offerings": [quote({"name": "Dell laptops", "pricing_table": [{"milestone": "Dell laptops", "estimate": 900}]},
                                                       "Dell laptops cost $900")]}}
    body, _ = read(reader, db_session, texts=[text])
    assert reader.client.post(f"{ROOT}/{body['id']}/skip", json={"all": True}).status_code == 200
    reader.answers = {"facts": {"facts": [quote("We answer in Spanish", "We answer in Spanish")]}}
    _, found = read(reader, db_session, texts=["Acme. We answer in Spanish."])
    assert not [path for path in found if state(found, path) not in ("saved", "skipped", "rate_needed", None)]
