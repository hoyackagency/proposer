# ruff: noqa: F811 -- pytest fixtures
"""One question for whose the files are, and nothing of a file before its yes (17-23-RECHECK2.md, T1 to T7)."""
import io
import json
import time
from itertools import permutations

import pytest
from PIL import Image
from sqlmodel import select

from app.core.config import get_settings
from app.models import Campaign
from app.services import settings_store
from app.services.setup_fill import fetch, heading, price_lines, strangers
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import LEGAL, ROOT, accept, fields, finish, reader, save, send, state, stored  # noqa: F401
from tests.test_setup_fill_extractor import quote
from tests.test_setup_fill_fetch import mock
from tests.test_setup_fill_website import page
from tests.test_setup_fill_worker import enabled  # noqa: F401

BUSINESS, STREET, SIGNER = "business.identity.prepared_by", "business.identity.address_lines", "account.person.full_name"
NEUTRAL = settings_store.NEUTRAL_SETTINGS.identity.prepared_by  # what Settings keeps for an emptied name
FACT = "We repair tills for care homes"


def settings(session):
    session.expire_all()
    return settings_store.get_org_settings(session, CLIENT_ORG)


def read(reader, session, *files, texts=()):
    body = finish(reader.client, session, send(reader.client, *((name, text.encode()) for name, text in files), texts=texts))
    return body, review(reader, body)


def review(reader, body):
    answer = reader.client.post(f"{ROOT}/{body['id']}/save-stated")
    assert answer.status_code == 200, answer.text
    return answer.json()


def asking(found):
    return [f"source:{one['id']}" for one in found["sources"] if one["asks"]]


def skip(reader, body, **data):
    answer = reader.client.post(f"{ROOT}/{body['id']}/skip", json=data)
    assert answer.status_code == 200, answer.text
    return answer.json()


# ---- papers of strangers: nothing is saved before a yes, whatever names the reader gives ----

STRANGERS = {
    "supplier quote": ("Quote for Acme\nLarkfield Till Company\nFACT.\nTotal 400 dollars, valid two weeks.", "Larkfield Till Company"),
    "mail": ("From: Rosa Finch\nTo: Acme\nHello,\nFACT.\nBest, Rosa", "Rosa Finch"),
    "invoice": ("INVOICE 2231\nBill to: Acme\nFACT.\nPay Larkfield Tills within 30 days.", "Larkfield Tills"),
    "review": ("Supplier review: Acme\nWritten by the buying team of Birch Hospital.\nFACT.", "Birch Hospital"),
    "agreement": ("Services agreement between Acme and Finch Holdings\nFACT.", "Finch Holdings"),
    "nda": ("Mutual NDA\nAcme and Marlow Dental Group agree as follows.\nFACT.", "Marlow Dental Group"),
    "minutes": ("Minutes, 4 March\nPresent: Rosa Finch, Tom Birch, Acme\nFACT.", "Tom Birch"),
    "directory": ("Local suppliers\nAcme, 12 Dock Road\nLarkfield Tills, 4 Mill Lane\nFACT.", "Larkfield Tills"),
    "press": ("Birch Gazette\nAcme opened a second shop. Larkfield said: FACT.", "Birch Gazette"),
    "tender": ("Request for proposal\nIssued by Harwood County Schools\nBidders: Acme and others\nFACT.", "Harwood County Schools"),
    "purchase order": ("Purchase order 88\nSupplier: Acme\nBuyer: Harwood Schools\nFACT.", "Harwood Schools"),
    "reference": ("To whom it may concern,\nAcme worked for us in 2024. FACT.\nTom Birch, Birch Hospital", "Birch Hospital"),
    "complaint": ("Complaint about Acme\nThe van came late. FACT.\nT. Birch", "T. Birch"),
    "ticket": ("Ticket 4411, customer Acme\nFACT.\nAgent: Rosa", "Rosa"),
    "statement": ("Statement of account\nCustomer: Acme\nLarkfield Bank\nFACT.", "Larkfield Bank"),
    "lease": ("Lease\nTenant: Acme\nLandlord: Mill Lane Estates\nFACT.", "Mill Lane Estates"),
    "newsletter": ("Larkfield News\nThis month we visited Acme. FACT.", "Larkfield News"),
    "letter below": ("Larkfield Tills\nAcme\nDear team, FACT.", "Larkfield Tills"),
    "chat": ("rosa: did Acme answer?\ntom: not yet. FACT", "rosa"),
    "job ad": ("Acme is a client of ours. We are Finch Staffing. FACT.", "Finch Staffing"),
    "questionnaire": ("Acme\nVendor questionnaire\nFACT.\nPlease return this form.", "Vendor"),
    "plan": ("Rollout plan for Acme by Larkfield Tills\nFACT.", "Larkfield Tills"),
    "lower case": ("notes about Acme, written at birch bakery. FACT.", "birch bakery"),
    "german": ("Angebot für Acme\nLarkfield Kassen GmbH\nFACT.", "Larkfield Kassen GmbH"),
}


@pytest.mark.parametrize("names", ["none", "us", "theirs", "wrong"])
@pytest.mark.parametrize("label", STRANGERS)
def test_a_strangers_paper_saves_nothing_before_a_yes(reader, db_session, label, names):
    text, theirs = STRANGERS[label]
    text = text.replace("FACT", FACT)
    word = text.split()[0].strip(",:")  # a heading taken for a name
    given = {"none": {}, "us": {"prepared_by": "Acme", "legal_name": "Acme"}, "theirs": {"prepared_by": theirs},
             "wrong": {"prepared_by": word, "legal_name": theirs}}[names]
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}, "business": {key: [quote(name, name)] for key, name in given.items()},
                      "account": {"full_name": [quote(theirs, theirs)]},
                      "services": {"offerings": [quote({"name": "Till repair"}, "repair tills")]}}
    settings_store.merge_group(db_session, CLIENT_ORG, "commercial", lambda _: {"default_billing_rate": 90}, actor=OLIVE)
    db_session.commit()
    before = settings(db_session).model_dump()
    _, found = read(reader, db_session, ("paper.txt", text))
    assert settings(db_session).model_dump() == before
    assert db_session.exec(select(Campaign).where(Campaign.kind == "offering")).all() == []
    assert {state(fields(found), path) for path in fields(found)} <= {"whose", None} and asking(found) == ["source:1"]
    assert found["sources"][0]["says"] and not found["price_questions"]


@pytest.mark.parametrize("form", ["Acme\nVendor questionnaire\n1. {}.\n2. How many people work for you?", "Acme\n3 Beacon Steps, Salem\nSupplier: Acme\n{}."])
@pytest.mark.parametrize("given", [None, "Acme"])
def test_a_form_with_only_our_name_asks(reader, db_session, form, given):
    settings_store.merge_group(db_session, CLIENT_ORG, "identity", lambda _: {"address_lines": ["3 Beacon Steps", "Salem"]}, actor=OLIVE)
    db_session.commit()
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}, "business": {"prepared_by": [quote(given, given)]} if given else {}}
    _, found = read(reader, db_session, ("form.txt", form.format(FACT)))
    assert settings(db_session).writer.facts == [] and asking(found) == ["source:1"]


# Papers about us that nobody signs with a name we can tell: each holds our address or our owner as well.
UNSIGNED = {
    "acronym on top": "KPMG audit of Acme\nHERE\nFACT.", "acronym after by": "Prepared by KPMG\nabout Acme, HERE\nFACT.",
    "acronym below": "Acme\nHERE\nTill audit by KPMG\nFACT.", "acronym at the end": "Acme\nHERE\nFACT.\nKPMG",
    "acronym second": "Acme\nNHS approved in 2024\nHERE\nFACT.", "record": "Acme\nSupplier record\nHERE\nFACT.",
    "vendor form": "Vendor questionnaire\n1. Name: Acme\n2. Contact: HERE\n3. FACT.", "supplier review": "Supplier review\nAcme, HERE\nScore 4 of 5\nFACT.",
    "account": "Account statement\nAcme\nHERE\nFACT.\nPay within 30 days.", "account below": "Acme\nHERE\nAccount statement\nFACT.",
    "reply": "HERE wrote: does your shop help Acme?\nyes we do. FACT.", "website message": "New message from our website\nHERE of Acme asks for a visit.\nFACT.",
    "our lease": "Lease of a shop\nThe tenant is Acme, HERE.\nFACT.", "harbor news": "This month in the harbor news: Acme and HERE.\nFACT.",
    "attn": "Attn. HERE\nAcme\nFACT.", "asked": "HERE at Acme asked us for a price.\nFACT.", "small letters": "birch bakery\nacme supplier notes: Acme, HERE\nFACT."}


@pytest.mark.parametrize("here", ["3 Beacon Steps, Salem", "Owner Person"])
@pytest.mark.parametrize("label", [*UNSIGNED, *STRANGERS])
def test_our_address_or_our_owner_in_a_strangers_paper_is_no_yes(reader, db_session, label, here):
    settings_store.merge_group(db_session, CLIENT_ORG, "identity", lambda _: {"address_lines": ["3 Beacon Steps", "Salem"]}, actor=OLIVE)
    db_session.commit()
    text = UNSIGNED[label].replace("HERE", here) if label in UNSIGNED else STRANGERS[label][0].replace("Acme", f"Acme, {here}", 1)
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}, "business": {"prepared_by": [quote("Acme", "Acme")]}}
    _, found = read(reader, db_session, ("paper.txt", text.replace("FACT", FACT)))
    assert settings(db_session).writer.facts == [] and asking(found) == ["source:1"]


def test_an_owner_who_signs_in_with_the_name_of_the_business_is_no_second_sign(reader, db_session, signed_in):
    owner = person("owner", CLIENT_ORG)
    object.__setattr__(owner.person, "display_name", "Acme")
    reader.client = signed_in(owner)
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}}
    _, found = read(reader, db_session, ("about.txt", f"Acme\n{FACT}."))
    assert settings(db_session).writer.facts == [] and asking(found) == ["source:1"]


@pytest.mark.parametrize("domain, ours", [("harbor.example", False), ("harborlane.example", False), ("harborlaneit.example", True)])
def test_a_mail_domain_is_ours_only_with_our_whole_name(reader, db_session, domain, ours):
    settings_store.merge_group(db_session, CLIENT_ORG, "identity", lambda _: {"prepared_by": "Harbor Lane IT"}, actor=OLIVE)
    db_session.commit()
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}}
    _, found = read(reader, db_session, ("about.txt", f"About Harbor Lane IT\n{FACT}.\nsales@{domain}"))
    assert (settings(db_session).writer.facts == [FACT], asking(found) == []) == (ours, ours)


# ---- our own papers ----

@pytest.mark.parametrize("given", [None, "Acme"])
def test_our_own_paper_with_a_street_and_a_signer_is_read_without_the_question(reader, db_session, given):
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}, "business": {"prepared_by": [quote(given, given)]} if given else {}}
    _, found = read(reader, db_session, ("letterhead.txt", f"Acme LLC\n12 Dock Road, Salem\n{FACT}.\nSigned by Owner Person, Director"))
    assert settings(db_session).writer.facts == [FACT] and asking(found) == []


BROCHURE = "Acme\nManaged help desk for small offices.\nOffice network setup in two days.\nBackup watch every night.\nCall us for a visit."
PRICES = "Acme price list\nManaged help desk: $60\nOffice network setup: $1,200\nBackup watch: $45\nVirus cleanup: $150\nLaptop repair: $95"
ABOUT = "About Acme\nAcme was founded in 2009.\nWe answer every call in person."
LETTER = "Acme LLC\n12 Dock Road, Salem\nWe work in the whole county."
FOUR = (("brochure.txt", BROCHURE), ("prices.txt", PRICES), ("about.txt", ABOUT), ("letterhead.txt", LETTER))
WANTED = {"Managed help desk": 60, "Office network setup": 1200, "Backup watch": 45, "Virus cleanup": 150, "Laptop repair": 95}


def new_firm(reader, session):
    def given(said):
        return lambda text: {"offerings": [quote({"name": name}, name) for name, file in said if file in text]}

    reader.answers = {
        "services": given([*((name, BROCHURE) for name in list(WANTED)[:3]), *((name, PRICES) for name in list(WANTED)[3:])]),
        "business": lambda text: {"prepared_by": [quote("Acme", "Acme")], "legal_name": [quote("Acme", "Acme")]},
        "facts": lambda text: {"facts": [quote(one, one) for one in ("We answer every call in person", "We work in the whole county") if one in text]}}
    settings_store.merge_group(session, CLIENT_ORG, "commercial", lambda _: {"default_billing_rate": 90}, actor=OLIVE)
    session.commit()


def saved_prices(session):
    session.expire_all()
    return {row.name: [line["estimate"] for line in json.loads(row.default_pricing_table_json or "[]")]
            for row in session.exec(select(Campaign).where(Campaign.kind == "offering"))}


ORDERS = [[f"source:{at}" for at in order] for order in permutations((1, 2, 3, 4))]


@pytest.mark.parametrize("order", [["all"], *ORDERS], ids=lambda order: "".join(order).replace("source:", ""))
def test_four_papers_of_a_new_firm_in_every_order(reader, db_session, order):
    new_firm(reader, db_session)
    body, found = read(reader, db_session, *FOUR)
    assert asking(found) == ["source:1", "source:2", "source:3", "source:4"] and all(one["says"] for one in found["sources"])
    assert not any(one["message"] for one in found["sources"])  # no price is called left out
    assert {state(fields(found), path) for path in fields(found)} == {"whose"} and not found["price_questions"]
    assert settings(db_session).writer.facts == [] and saved_prices(db_session) == {}
    for paths in ([asking(found)] if order == ["all"] else [[path] for path in order]):
        if set(paths) <= set(asking(found)):  # all that the brochure says stands in the price list too: then it has nothing to ask
            accept(reader.client, body, *paths)
            found = review(reader, body)
        for question in found["price_questions"]:  # answered as soon as they come
            accept(reader.client, body, *question["lists"][0]["paths"], edits=question["lists"][0]["edits"])
            found = review(reader, body)
    assert asking(found) == [] and found["price_questions"] == []
    assert saved_prices(db_session) == {name: [price] for name, price in WANTED.items()}
    now = settings(db_session)
    assert (now.identity.prepared_by, now.identity.legal_name) == ("Acme", "Acme LLC")
    assert sorted(now.writer.facts) == ["We answer every call in person", "We work in the whole county"]
    # Nothing else is left to ask.
    assert [path for path, field in fields(found).items() if not field["decision"] and field["hold"]] == []


def asked_anew(found):
    """The services that a no to one of their files took out. Each is one question."""
    return [path for path, field in fields(found).items() if state(fields(found), path) == "unsure" and path.endswith("]") and path.startswith("services.")]


def test_the_prices_of_our_list_stay_when_the_other_file_is_refused(reader, db_session):
    new_firm(reader, db_session)
    body, _ = read(reader, db_session, *FOUR)
    found = skip(reader, body, paths=["source:1"])
    accept(reader.client, body, "source:2")
    found = review(reader, body)
    question, = found["price_questions"]
    accept(reader.client, body, *question["lists"][0]["paths"])
    accept(reader.client, body, *asked_anew(review(reader, body)))  # the refused file names these too
    question, = review(reader, body)["price_questions"]  # and the price of each comes with its service
    accept(reader.client, body, *question["lists"][0]["paths"])
    assert saved_prices(db_session) == {name: [price] for name, price in WANTED.items()}
    assert "source:1" not in asking(review(reader, body))


def offering(names, *, priced=()):
    """What the reader gives for services: each name with its quote where the text holds that quote."""
    return lambda text: {"offerings": [quote({"name": name, **({"pricing_table": [{"milestone": name, "estimate": priced[said]}]} if said in priced else {})}, said)
                                       for name, said in names if said in text]}


@pytest.mark.parametrize("ours", ["text", "file"])
def test_a_price_of_our_list_never_brings_the_name_of_a_strangers_service(reader, db_session, ours):
    list_, theirs = "Acme price list\nManaged help desk: $60", "Quote for Acme\nLarkfield Managed Help Desk for shops."
    reader.answers = {"services": offering([("Larkfield Managed Help Desk", "Larkfield Managed Help Desk for shops")])}
    settings_store.merge_group(db_session, CLIENT_ORG, "commercial", lambda _: {"default_billing_rate": 90}, actor=OLIVE)
    db_session.commit()
    files = [("theirs.txt", theirs), *([("ours.txt", list_)] if ours == "file" else [])]
    body, found = read(reader, db_session, *files, texts=[list_] if ours == "text" else ())
    assert "source:1" in asking(found) and not any("Larkfield" in name for name in saved_prices(db_session))
    skip(reader, body, paths=["source:1"])
    if ours == "file":
        accept(reader.client, body, "source:2")
    found = review(reader, body)
    question, = found["price_questions"]
    accept(reader.client, body, *question["lists"][0]["paths"])
    assert saved_prices(db_session) == {"Managed help desk": [60]}


@pytest.mark.parametrize("answers", ["y1 y2", "y2 y1", "n1 y2", "y2 n1", "y1 n1 y2"])
def test_the_same_price_in_two_files_is_not_lost_with_one_of_them(reader, db_session, answers):
    three = list(WANTED.items())[:3]
    said = {f"{name} for ${price:,}": price for name, price in three}
    brochure = "Acme\n" + "\n".join(f"{one}, all of it." for one in said)
    reader.answers = {"services": offering([*((name, f"{name} for ${price:,}") for name, price in three),
                                            *((name, f"{name}: ${WANTED[name]}") for name in list(WANTED)[3:])], priced=said)}
    settings_store.merge_group(db_session, CLIENT_ORG, "commercial", lambda _: {"default_billing_rate": 90}, actor=OLIVE)
    db_session.commit()
    body, found = read(reader, db_session, ("brochure.txt", brochure), ("prices.txt", PRICES))
    assert not any(one["message"] for one in found["sources"])  # an answer can still place them
    for answer in answers.split():
        path = "source:" + answer[1]
        accept(reader.client, body, path) if answer[0] == "y" else skip(reader, body, paths=[path])
        for question in review(reader, body)["price_questions"]:
            accept(reader.client, body, *question["lists"][0]["paths"], edits=question["lists"][0]["edits"])
    if "n" in answers:
        assert len(again := asked_anew(review(reader, body))) == 3
        accept(reader.client, body, *again)
        for question in review(reader, body)["price_questions"]:  # what is not answered yet comes with its service
            accept(reader.client, body, *question["lists"][0]["paths"], edits=question["lists"][0]["edits"])
    assert saved_prices(db_session) == {name: [price] for name, price in WANTED.items()}


LIST = "Acme price list\nManaged help desk: $60\nBackup watch: $45"
LEAFLET = "Acme\nManaged help desk answers small offices on weekdays.\nYou get a monthly report and a call back within the hour.\nBackup watch looks at your copies every night."


def described(reader, session):
    """A price list that only names two services, and a leaflet that tells what they are."""
    def given(text):
        said = [quote({"name": name}, f"{name}: $") for name in ("Managed help desk", "Backup watch")] if "price list" in text else []
        return {"offerings": said + [
            quote({"name": "Managed help desk", "description": "Answers small offices on weekdays", "deliverables": ["a monthly report", "a call back within the hour"]},
                  "Managed help desk answers small offices on weekdays.\nYou get a monthly report and a call back within the hour"),
            quote({"name": "Backup watch", "description": "Looks at your copies every night"}, "Backup watch looks at your copies every night")][:2 if "on weekdays" in text else 0]}

    reader.answers = {"services": given}
    settings_store.merge_group(session, CLIENT_ORG, "commercial", lambda _: {"default_billing_rate": 90}, actor=OLIVE)
    session.commit()


def services(session):
    session.expire_all()
    return {row.name: (row.description or "", json.loads(row.default_deliverables_json or "[]"))
            for row in session.exec(select(Campaign).where(Campaign.kind == "offering"))}


BARE = {"Managed help desk": ("", []), "Backup watch": ("", [])}
FULL = {"Managed help desk": ("Answers small offices on weekdays", ["a monthly report"]), "Backup watch": ("Looks at your copies every night", [])}


@pytest.mark.parametrize("listed", ["text", "file"])
@pytest.mark.parametrize("steps", ["y1 y2", "y2 y1", "y2", "n2 y1", "n2 y1 y2", "y1 n2", "n1 y2", "y2 n2 y1", "n1 n2 y2", "y1 y2 n2", "y2 y1 n2 y2", "y2 n2 y2"])
def test_what_our_leaflet_says_of_a_service_that_another_source_names_too_comes_with_its_yes(reader, db_session, listed, steps):
    described(reader, db_session)
    first, texts = ([("list.txt", LIST)], ()) if listed == "file" else ([], [LIST])
    body, found = read(reader, db_session, ("leaflet.txt", LEAFLET), *first, texts=texts)
    number = {1: next(one["id"] for one in found["sources"] if one["name"] != "leaflet.txt"),
              2: next(one["id"] for one in found["sources"] if one["name"] == "leaflet.txt")}
    assert f"source:{number[2]}" in asking(found) and all(one["says"] for one in found["sources"] if one["asks"])
    assert not any(field["note"] for field in fields(found).values()) and services(db_session) == (BARE if listed == "text" else {})
    if listed == "text":  # it is ours: only the leaflet is asked about
        steps = " ".join(step for step in steps.split() if step[1] == "2")
    else:  # the short line of a price list says its prices
        assert "Managed help desk: $60" in next(one["says"] for one in found["sources"] if one["id"] == number[1])
    found = answer(reader, body, " ".join(f"{step[0]}{number[int(step[1])]}" for step in steps.split()))
    last = {step[1]: step[0] for step in steps.split()}
    wanted = FULL if last["2"] == "y" else BARE
    if "n" in steps:  # it is one question then, and shows all that its yes saves, a promise too
        assert not any(row.is_active for row in db_session.exec(select(Campaign).where(Campaign.kind == "offering")))
        again = asked_anew(found)
        assert len(again) == 2 and not any(field["hold"] and not field["decision"] for path, field in fields(found).items() if path not in again)
        accept(reader.client, body, *again)
        found = review(reader, body)
        wanted = BARE if last["2"] == "n" else {**FULL, "Managed help desk": (FULL["Managed help desk"][0], ["a monthly report", "a call back within the hour"])}
    assert services(db_session) == wanted and all(row.is_active for row in db_session.exec(select(Campaign).where(Campaign.kind == "offering")))
    assert not any(field["hold"] == "replaces" for field in fields(found).values())
    # A promise in a list still needs a yes of its own.
    assert [field["proposed"] for path, field in fields(found).items() if state(fields(found), path) == "commitment"] == (["a call back within the hour"] if "n" not in steps else [])


@pytest.mark.parametrize("ours_first", [True, False])
def test_the_logo_of_our_own_site_is_kept_beside_that_of_another(reader, db_session, monkeypatch, ours_first):
    def png(color):
        drawn, out = Image.new("RGBA", (300, 100), color), io.BytesIO()
        drawn.save(out, "PNG")
        return out.getvalue()

    def web(request):
        ours = "ours" in request.headers["host"]
        if request.url.path == "/logo.png":
            return fetch.httpx.Response(200, content=png("#0000CC" if ours else "#CC0000"), headers={"content-type": "image/png"})
        name = "Acme" if ours else "Larkfield Tills"
        return page(f'<title>{name}</title><header><img class="logo" alt="{name} logo" src="/logo.png"></header><p>{name} wires offices.</p>') \
            if request.url.path == "/" else fetch.httpx.Response(404)

    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    monkeypatch.setattr(fetch, "resolve_host", lambda _host: ["93.184.216.34"])
    mock(monkeypatch, web)
    urls = ["https://ours.example/", "https://stranger.example/"]
    body = finish(reader.client, db_session, send(reader.client, urls=urls if ours_first else urls[::-1]))
    with Image.open(io.BytesIO(stored(db_session, body).attachment)) as logo:
        assert logo.convert("RGB").getpixel((logo.width // 2, logo.height // 2)) == (0, 0, 204)
    assert asking(review(reader, body)) == [f"source:{2 if ours_first else 1}"]


# ---- nothing of a file before its yes ----

def two_sides(reader, session):
    theirs = "Acme and Penhallow Print Works\nImogen Vale, Practice Manager\nPenhallow Print Works, 9 Mill Lane, Leeds."
    ours = "Acme, 12 Dock Road, Salem. Signed by Owner Person."
    reader.answers = {
        "business": lambda text: {"prepared_by": [quote("Acme", "Acme")], "address_lines": [quote(lines, ", ".join(lines)) for lines, said in (
            (["12 Dock Road", "Salem"], ours), (["9 Mill Lane", "Leeds"], theirs)) if said in text]},
        "account": lambda text: {"full_name": [quote(name, name) for name, said in (("Owner Person", ours), ("Imogen Vale", theirs)) if said in text]}}
    return read(reader, session, ("agreement.txt", theirs), texts=[ours])


def test_a_file_that_waits_is_no_side_of_a_choice_and_its_signer_is_not_offered(reader, db_session):
    body, found = two_sides(reader, db_session)
    assert asking(found) == ["source:1"] and "Imogen Vale" in found["sources"][0]["says"]
    for path, ours in ((STREET, ["12 Dock Road", "Salem"]), (SIGNER, "Owner Person")):
        field = fields(found)[path]
        assert (state(fields(found), path), field["proposed"], field["options"], field["source_ids"]) == ("saved", ours, [], [2])
    assert "Imogen" not in json.dumps(found["sections"]) and "Mill Lane" not in json.dumps(found["sections"])
    # A no changes nothing. A yes brings its sides, and takes nothing for granted any more.
    accept(reader.client, body, "source:1")
    found = fields(review(reader, body))
    assert {state(found, STREET), state(found, SIGNER)} == {"conflict"}
    assert {tuple(side["source_ids"]) for side in found[SIGNER]["options"]} == {(1,), (2,)}
    now = settings(db_session).identity
    assert now.address_lines == [] and now.signature is None


def test_a_refused_file_is_never_named_as_proof(reader, db_session):
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}}
    body, found = read(reader, db_session, ("request.txt", f"To Acme\nFinch Holdings\n{FACT}."), texts=[f"Acme. {FACT}."])
    assert fields(found)["facts.facts[0]"]["source_ids"] == [2]  # nor while it waits
    found = fields(skip(reader, body, paths=["source:1"]))
    assert found["facts.facts[0]"]["source_ids"] == [2] and state(found, "facts.facts[0]") == "saved"


def test_a_question_that_was_put_off_stays_so_with_the_next_read(reader, db_session):
    reader.answers = {"facts": lambda text: {"facts": [quote(FACT, FACT)] if FACT in text else []}}
    body, found = read(reader, db_session, ("form.txt", f"Acme\nForm\n{FACT}."))
    assert [one["asks"] for one in found["sources"]] == ["now"]
    found = skip(reader, body, paths=["source:1"], later=True)
    assert [one["asks"] for one in found["sources"]] == ["later"] and state(fields(found), "facts.facts[0]") == "whose"
    reader.answers = {}
    body, found = read(reader, db_session, ("more.txt", "Acme\nMore"), texts=["Acme is open on Monday."])
    assert {one["name"]: one["asks"] for one in found["sources"]}["form.txt"] == "later"
    number = next(one["id"] for one in found["sources"] if one["name"] == "form.txt")
    accept(reader.client, body, f"source:{number}")
    assert settings(db_session).writer.facts == [FACT]
    assert reader.client.post(f"{ROOT}/{body['id']}/skip", json={"paths": [BUSINESS], "later": True}).status_code == 422


def answer(reader, body, steps):
    """"y1 n2": yes to file 1, then no to file 2. The review after it."""
    for step in steps.split():
        path = f"source:{step[1:]}"
        accept(reader.client, body, path) if step[0] == "y" else skip(reader, body, paths=[path])
    return review(reader, body)


@pytest.mark.parametrize("steps, kept", [("y1 n1 y2", 2), ("n1 n2 y1", 1), ("n2 n1 y2", 2), ("n1 y2", 2), ("n1 n2 y2 n2 y1", 1), ("y1 y2 n1", 2)])
def test_a_changed_answer_brings_back_the_right_side(reader, db_session, steps, kept):
    sides = {1: ("Olive Marsh", ["12 Dock Road", "Salem"]), 2: ("Rosa Finch", ["4 Mill Lane", "Leeds"])}
    reader.answers = {
        "business": lambda text: {"address_lines": [quote(lines, ", ".join(lines)) for _, lines in sides.values() if lines[0] in text]},
        "account": lambda text: {"full_name": [quote(name, name) for name, _ in sides.values() if name in text]}}
    body, found = read(reader, db_session, *((f"{at}.txt", f"Leaflet of Acme\n{', '.join(lines)}\nAsk for {name}.") for at, (name, lines) in sides.items()))
    assert asking(found) == ["source:1", "source:2"]
    found = answer(reader, body, steps)
    name, lines = sides[kept]
    assert asking(found) == [] and [(fields(found)[path]["proposed"], fields(found)[path]["options"]) for path in (STREET, SIGNER)] == [(lines, []), (name, [])]
    assert {state(fields(found), path) for path in (STREET, SIGNER)} <= {"saved", "unsure", "whose"}
    accept(reader.client, body, STREET, SIGNER)
    now = settings(db_session).identity
    assert (now.address_lines, now.signature.name) == (lines, name)


def test_the_other_file_still_has_its_question_after_a_yes_was_taken_back(reader, db_session):
    reader.answers = {"business": lambda text: {"address_lines": [quote([line], line) for line in ("12 Dock Road", "4 Mill Lane") if line in text]}}
    body, _ = read(reader, db_session, ("a.txt", "Leaflet of Acme\n12 Dock Road"), ("b.txt", "Leaflet of Acme\n4 Mill Lane"))
    found = answer(reader, body, "y1 n1")
    assert asking(found) == ["source:2"] and settings(db_session).identity.address_lines == []


@pytest.mark.parametrize("steps", ["", "n1", "y1", "n1 y1", "y1 n1"])
def test_a_guess_waits_for_every_file_it_rests_on(reader, db_session, steps):
    ours, theirs = "We tidy cables for shops", "Larkfield rewires harbor halls"
    reader.answers = {"suggest": {"services": [{"value": {"name": "Harbor hall rewiring"}, "reason": "Your papers tell of it.", "quotes": [theirs, ours]}]}}
    body, found = read(reader, db_session, ("offer.txt", f"Larkfield Tills\nQuote for Acme\n{theirs}."), texts=[f"{ours}."])
    path = "services.offerings[0]"
    assert state(fields(found), path) == "whose" and asking(found) == ["source:1"]
    found = answer(reader, body, steps)
    if not steps:
        return
    field = fields(found)[path]
    if steps.endswith("y1"):
        assert state(fields(found), path) == "guess" and set(field["source_ids"]) == {1, 2}
    else:
        assert field["decision"]["state"] == "skipped" and asking(found) == []


def test_a_value_of_a_file_that_waits_is_not_saved_by_itself(reader, db_session):
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}, "account": {"full_name": [quote("Rosa Finch", "Rosa Finch")]}}
    body, found = read(reader, db_session, ("offer.txt", f"Larkfield Tills\nQuote for Acme\n{FACT}\nSigned by Rosa Finch"))
    for path in ("facts.facts[0]", SIGNER):
        accept(reader.client, body, path, code=422)
    assert settings(db_session).writer.facts == [] and settings(db_session).identity.signature is None
    accept(reader.client, body, SIGNER, edits={SIGNER: "Olive Marsh"})  # their own words are no value of the file
    accept(reader.client, body, "source:1", "facts.facts[0]")  # with its yes in the same request
    assert settings(db_session).writer.facts == [FACT] and settings(db_session).identity.signature.name == "Olive Marsh"


def test_a_yes_to_one_file_is_no_yes_to_another_that_was_asked_about(reader, db_session):
    other = "We wire offices for shops"
    reader.answers = {"facts": lambda text: {"facts": [quote(one, one) for one in (FACT, other) if one in text]},
                      "business": {"prepared_by": [quote("Quillfern Networks", "Quillfern Networks")]}}
    body, found = read(reader, db_session, *((name, f"Quillfern Networks\nAsk for Owner Person.\n{fact}.") for name, fact in (("letter.txt", FACT), ("flyer.txt", other))))
    assert asking(found) == ["source:1", "source:2"]
    accept(reader.client, body, "source:1")
    found = review(reader, body)
    assert asking(found) == ["source:2"] and settings(db_session).writer.facts == [FACT]
    accept(reader.client, body, "source:2")
    assert settings(db_session).writer.facts == [FACT, other]


@pytest.mark.parametrize("name", ["form.txt", "copy.txt"])
def test_a_question_that_was_put_off_stays_so_when_the_same_file_is_added_again(reader, db_session, name):
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}}
    text = f"Acme\nForm\n{FACT}."
    body, _ = read(reader, db_session, ("form.txt", text))
    skip(reader, body, paths=["source:1"], later=True)
    body, found = read(reader, db_session, (name, text))
    assert [one["asks"] for one in found["sources"]] == ["later"]
    reader.answers["facts"] = lambda text: skip(reader, body, paths=["source:1"], later=True) and {"facts": [quote(FACT, FACT)]}
    _, found = read(reader, db_session, (name, text))  # pressed while it is read again
    assert [one["asks"] for one in found["sources"]] == ["later"]


def test_skip_all_does_not_say_no_to_who_signs(reader, db_session):
    reader.answers["account"] = lambda text: {"full_name": [quote("Casey Walker", "Casey Walker")] if "Casey" in text else []}
    letter = ("letter.txt", "Acme\n12 Dock Road, Salem\nWe answer every call in person.\nSincerely,\nCasey Walker")
    body, _ = read(reader, db_session, letter)
    accept(reader.client, body, "source:1")

    def signs(found):
        made = fields(found)[SIGNER]
        return made["hold"], made["decision"] and (made["decision"]["state"], made["decision"]["later"])

    assert signs(review(reader, body)) == ("whose", None)
    assert signs(skip(reader, body, all=True)) == ("whose", ("skipped", True))
    body, found = read(reader, db_session, texts=["Acme is open on Monday."])
    assert signs(found) == ("whose", ("skipped", True))  # no card, and still in the list for later
    assert signs(skip(reader, body, paths=[SIGNER])) == ("whose", ("skipped", False))  # now it is a no
    assert signs(skip(reader, body, all=True)) == ("whose", ("skipped", False))
    skip(reader, body, paths=["source:2"])  # which is where the letter stands now, behind the new text
    assert signs(review(reader, body)) == ("whose", ("skipped", False))
    accept(reader.client, body, "source:2")
    accept(reader.client, body, SIGNER)
    assert fields(review(reader, body))[SIGNER]["decision"] | {"at": 0} == {"state": "saved", "automatic": False, "later": False, "at": 0}


def test_a_no_to_the_file_answers_who_signs_after_skip_all(reader, db_session):
    reader.answers["account"] = lambda text: {"full_name": [quote("Casey Walker", "Casey Walker")]}
    body, _ = read(reader, db_session, ("letter.txt", "Acme\n12 Dock Road, Salem\nWe answer every call in person.\nSincerely,\nCasey Walker"))
    accept(reader.client, body, "source:1")
    assert fields(skip(reader, body, all=True))[SIGNER]["decision"]["later"]
    assert not fields(skip(reader, body, paths=["source:1"]))[SIGNER]["decision"]["later"]


def test_skip_all_is_no_answer_and_no_card_later(reader, db_session):
    new_firm(reader, db_session)
    body, _ = read(reader, db_session, *FOUR)
    found = skip(reader, body, all=True)
    assert [one["asks"] for one in found["sources"]] == ["later"] * 4 and all(one["says"] for one in found["sources"])
    reader.answers = {}
    body, found = read(reader, db_session, texts=["Acme is open on Monday."])
    assert [one["asks"] for one in found["sources"]] == [None, *["later"] * 4] and settings(db_session).writer.facts == []
    accept(reader.client, body, *asking(found))
    found = review(reader, body)
    question, = found["price_questions"]
    accept(reader.client, body, *question["lists"][0]["paths"])
    assert saved_prices(db_session) == {name: [price] for name, price in WANTED.items()} and asking(review(reader, body)) == []


def test_answers_in_one_request_are_all_or_nothing(reader, db_session):
    reader.answers = {"facts": {"facts": [quote(FACT, FACT)]}}
    body, _ = read(reader, db_session, ("form.txt", f"Acme\nForm\n{FACT}."))
    accept(reader.client, body, "source:1", "source:9", code=422)
    assert settings(db_session).writer.facts == [] and asking(review(reader, body)) == ["source:1"]


# ---- names ----

@pytest.mark.parametrize("text, legal", [
    ("Acme repairs tills.", None), ("Acme limited its hours in March.", None), ("Acme is a registered partner of Dell.", None),
    ("Acme LLC repairs tills.", "Acme LLC"), ("ACME GmbH\nWe repair tills.", "ACME GmbH"), ("Acme, Inc. repairs tills.", "Acme, Inc"),
    ("Legal name: Acme", "Acme"), ("Registered as Acme in Oregon.", "Acme"), ("Our full legal name is \"Acme\".", "Acme"),
    # The name goes on, or the form is an ordinary word.
    ("Acme Limited Edition tills", None), ("Acme Limited Warranty: two years.", None), ("ACME LIMITED EDITION", None), ("Acme LP gas heaters", None),
    ("Acme PLC programming for tills.", None), ("Acme, Limited stock left", None), ("Acme Incorporated a new shop in 2020.", None),
    ("Acme Corporation Street 5", None), ("Acme Limited", "Acme Limited"), ("Acme Limited is in Salem.", "Acme Limited"), ("About Acme PLC, Salem", "Acme PLC"),
    # Another business, or not called so.
    ("We rent from Northern Acme LLC.", None), ("We rent from Finch & Acme LLC.", None), ("Acme is registered as a supplier with Harwood County.", None),
    ("Acme is not our legal name.", None), ("We are not registered as Acme.", None), ("The legal name of Acme is Harbor Tills LLC.", None),
    ("Registered as Acme Holdings in Oregon.", None), ("Legal notice: the name Acme is used by us.", None)])
@pytest.mark.parametrize("key", ["prepared_by", "legal_name"])
def test_the_legal_name_needs_a_legal_form_or_to_be_called_so(reader, db_session, text, legal, key):
    reader.answers = {"business": {key: [quote("Acme", "Acme")]}}
    _, found = read(reader, db_session, texts=[text])
    assert settings(db_session).identity.legal_name == (legal or "") and (LEGAL in fields(found)) == bool(legal)
    assert not any(field["hold"] for path, field in fields(found).items() if not path.startswith("facts."))  # nobody is asked for a name, only for the warranty


@pytest.mark.parametrize("text", ["The legal name of Acme is Harbor Tills LLC.", "Acme LLC is a trading name of Harbor Tills LLC."])
def test_another_legal_name_that_the_text_gives_has_no_second_side(reader, db_session, text):
    reader.answers = {"business": {"prepared_by": [quote("Acme", "Acme")], "legal_name": [quote("Harbor Tills LLC", "Harbor Tills LLC")]}}
    _, found = read(reader, db_session, texts=[text])
    field = fields(found)[LEGAL]
    assert (field["proposed"], field["options"], settings(db_session).identity.legal_name) == ("Harbor Tills LLC", [], "")


def test_a_business_name_that_was_emptied_does_not_come_back_by_itself(reader, db_session):
    reader.answers = {"business": {"prepared_by": [quote("Acme", "Acme")]}}
    read(reader, db_session, texts=["Acme repairs tills."])
    assert settings(db_session).identity.prepared_by == "Acme"
    body, _ = read(reader, db_session, texts=["Acme sells tills."])
    settings_store.merge_group(db_session, CLIENT_ORG, "identity", lambda _: {"prepared_by": NEUTRAL}, actor=OLIVE)
    db_session.commit()
    save(reader.client, body)
    assert settings(db_session).identity.prepared_by == NEUTRAL


def test_a_phone_number_is_not_called_the_name_of_a_client(reader, db_session):
    line = "Our Spare Parts Desk is open on weekdays, phone (409) 555-0148"
    reader.answers = {"facts": {"facts": [quote(line, line)]}}
    _, found = read(reader, db_session, texts=[f"Acme. {line}."])
    assert state(fields(found), "facts.facts[0]") == "unsure"


@pytest.mark.parametrize("piece", ["Acme ", "Acme, ", "legal name ", "registered as ", "Acme L.L.C", "Acme\n", "a", " ", ".", "Acme: $9 ", "Aa Acme LLC ", "Acme A.B.C.", "KPMG "])
def test_odd_texts_are_looked_through_quickly(piece):
    text = (piece * (100_000 // len(piece) + 1))[:100_000]
    began = time.perf_counter()
    strangers.legal_name("Acme", text)
    price_lines.lines(text)
    strangers.names(text, ["Acme"])
    heading.headed(["Acme"], text)
    assert time.perf_counter() - began < 1.5
