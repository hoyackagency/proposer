# ruff: noqa: F811 -- pytest fixtures
"""What the live recheck of December 24, 2026 found (17-19-RECHECK.md)."""
import json

import pytest
from sqlmodel import select

from app.models import Campaign
from app.services import settings_store
from app.services.setup_fill import batch, strangers
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, person, signed_in  # noqa: F401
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
    # Only a legal form makes it the legal name. Without one it is the name of the business.
    assert found[LEGAL if name.endswith("LLC") else BUSINESS]["proposed"] == name and (LEGAL in found) == name.endswith("LLC")


FIRMS = [("Copper Finch", "Copper Finch wires offices. Contact Copper Finch for a quote."),
         ("Copper Finch", "Copper Finch founder Dana Whitlock started the firm in 1998."),
         ("Velvet Heron", "Velvet Heron CEO Rosa Marsh answers every call."), ("Velvet Heron", "Velvet Heron is a partner of Dell."),
         ("Velvet Heron", "Velvet Heron, partner for small shops. We wire offices."), ("Velvet Heron", "The Velvet Heron owners live in Salem."),
         ("Velvet Heron", "Velvet Heron signs and banners for shops."), ("Velvet Heron", "Signed: Velvet Heron, Salem"),
         ("Velvet Heron", "Velvet Heron - managing networks for small shops."),
         ("Velvet Heron", "Your Velvet Heron account manager calls you each month."), ("Velvet Heron", "Rosa Marsh, Director\nVelvet Heron\nSalem"),
         ("Brass Otter Bakery Ltd", "Contact: Brass Otter Bakery Ltd, York"), ("Brass Otter Bakery Ltd", "Signed by: Brass Otter Bakery Ltd"),
         ("Copper Finch LLC", "Copper Finch LLC, owner: Dana Whitlock"), ("Whitlock Plumbing", "Whitlock Plumbing owner Dana Whitlock"),
         ("Copper Finch LLC", "This proposal is signed by Copper Finch LLC."), ("Birch Street Bakery", "Signed by Birch Street Bakery")]


@pytest.mark.parametrize("name, text", FIRMS)
def test_a_firm_with_an_ordinary_word_beside_its_name_keeps_it(reader, db_session, name, text):
    reader.answers = {"business": {"prepared_by": [quote(name, name)]}}
    _, found = read(reader, db_session, texts=[text])
    assert found[BUSINESS]["proposed"] == name


@pytest.mark.parametrize("name, text", [
    ("Dana Whitlock", "Dana Whitlock, Sales Director"), ("Dana Whitlock", "Dana Whitlock (Owner)"), ("Dana Whitlock", "Owner: Dana Whitlock"),
    ("Dana Whitlock", "Our founder Dana Whitlock answers."), ("Dana Whitlock", "Dana Whitlock signs our proposals."),
    ("Jos\u00e9 Mar\u00edn", "Signed by Jos\u00e9 Mar\u00edn")])
def test_a_person_is_known_by_a_title_or_a_signature(reader, db_session, name, text):
    reader.answers = {"business": {"prepared_by": [quote(name, name)]}}
    _, found = read(reader, db_session, texts=[text])
    assert BUSINESS not in found


def test_a_name_left_after_a_no_is_shown_before_it_is_saved(reader, db_session):
    one, two = "Copper Finch Ltd works in Leeds.", "Velvet Heron Ltd works in York."
    reader.answers = {"business": lambda text: {"legal_name": [quote(name, name) for name in ("Copper Finch Ltd", "Velvet Heron Ltd") if name in text]}}
    body, found = read(reader, db_session, ("one.txt", one), ("two.txt", two))
    accept(reader.client, body, "source:1")
    found = skip(reader, body, "source:2")
    assert (state(found, LEGAL), found[LEGAL]["proposed"]) == ("unsure", "Copper Finch Ltd")
    assert settings(db_session).identity.legal_name != "Copper Finch Ltd"


@pytest.mark.parametrize("bad", ["\n" * 100_000, " " * 100_000, "a" * 100_000, "A" * 100_000, "-" * 100_000, "@" * 100_000, ("A " * 120 + "\n") * 400,
                                 "." * 20_000 + "$", "\t" * 20_000 + "$75", "$" + "1," * 20_000, ("Till: $75 " * 24 + "\n") * 400],
                         ids=lambda bad: ascii(bad[:9]))
def test_an_odd_text_takes_no_time(bad):
    import time

    from app.schemas.setup_fill import Finding
    from app.services.setup_fill import people, price_lines

    found = [Finding(path=BUSINESS, value="Dana Whitlock", source_ids=[1], confidence="high"),
             Finding(path="services.offerings", value={"name": "Till repair"}, source_ids=[1], confidence="high")]
    known, texts = {"business": ["Acme"], "people": ["Olive Person"], "email": None, "address": ["3 Beacon Steps"]}, {1: f"Acme\n{bad}\nDana"}
    row = {"about": {"1": {"business": []}}, "sources": [{"id": 1, "kind": "text", "origin": "file"}]}
    start = time.perf_counter()
    people.without(found, found, texts, ["Acme"], [])
    price_lines.add(found, found, texts)
    batch._about(row, found, known, texts, {})
    assert time.perf_counter() - start < 2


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


@pytest.mark.parametrize("asks", [True, False])
def test_a_no_given_at_the_last_moment_holds_and_nothing_is_locked_while_the_assistant_works(reader, db_session, monkeypatch, asks):
    _firms(reader)
    body, _ = read(reader, db_session, ("request.txt", THEIRS))
    sent = send(reader.client, ("request.txt", THEIRS.encode()), ("ours.txt", OURS.encode()))
    order, refused = [], batch._refused

    def look(session, row, lock=False):
        order.append("locked" if lock else "looked")
        if lock and order.count("locked") == 1:
            skip(reader, body, "source:1")
        return refused(session, row, lock)

    def suggest(_text):
        order.append("asked")
        return {}

    monkeypatch.setattr(batch, "_refused", look)
    reader.answers["suggest"] = suggest
    if not asks:
        monkeypatch.setattr(batch.suggest, "suggest", lambda *_args, **_more: ([], None))
    found = save(reader.client, finish(reader.client, db_session, sent))
    assert "Juniper" not in _shown(found) and "3 Beacon Steps" in _shown(found)
    assert "locked" not in order[:order.index("asked") if asks else 1] and order[-1] == "locked"


@pytest.mark.parametrize("again", ["https://stranger.example/", "https://stranger.example"])
def test_the_logo_of_a_refused_site_never_takes_the_place_of_ours(reader, db_session, monkeypatch, again):
    import io

    from PIL import Image

    from app.core.config import get_settings
    from app.services.setup_fill import fetch
    from tests.test_setup_fill_batch import stored
    from tests.test_setup_fill_fetch import mock
    from tests.test_setup_fill_website import page

    def png(color):
        drawn, out = Image.new("RGBA", (300, 100), (0, 0, 0, 0)), io.BytesIO()
        drawn.paste(color, (20, 20, 280, 80))
        drawn.save(out, "PNG")
        return out.getvalue()

    def site(request):
        host = request.headers["host"]
        if request.url.path == "/logo.png":
            return fetch.httpx.Response(200, content=png("#CC0000" if "stranger" in host else "#0000CC"), headers={"content-type": "image/png"})
        return page(f'<html><head><title>{host}</title></head><body><header><a href="/"><img class="logo" alt="{host} logo" src="/logo.png"></a>'
                    "</header><p>We wire offices in Salem for shops.</p></body></html>") if request.url.path == "/" else fetch.httpx.Response(404)

    def visit(url):
        body = finish(reader.client, db_session, send(reader.client, urls=[url]))
        return body, save(reader.client, body)

    monkeypatch.setattr(get_settings(), "setup_fill_website_enabled", True)
    monkeypatch.setattr(fetch, "resolve_host", lambda _host: ["93.184.216.34"])
    mock(monkeypatch, site)
    skip(reader, visit("https://stranger.example/")[0], "source:1")
    visit("https://ours.example/")
    body, found = visit(again)
    with Image.open(io.BytesIO(stored(db_session, body).attachment)) as kept:
        assert kept.convert("RGBA").getpixel((kept.width // 2, kept.height // 2)) == (0, 0, 204, 255)
    names = {one["id"]: one["name"] for one in body["sources"]}
    assert [names[key] for key in found["business.identity.logo"]["source_ids"]] == ["ours.example"]


@pytest.mark.parametrize("fact, waits", [
    ("Reach us on 020 7946 0958", True), ("Ring 0161 496 0000", True), ("Phone number 555 0147", True), ("Office (0)30 1234567", True),
    ("Mobile no. 07700 900123", True), ("Questions go to 555-0147", True), ("Our line is 555-2000", True), ("Call us 365 days a year", False),
    ("We serve 100-2000 seats", False), ("We were open 365-2000 days", False), ("Our plant covers 250-1000 square feet", False)])
def test_a_phone_number_is_told_from_other_numbers(fact, waits):
    from app.services.setup_fill import screen

    assert screen.contact(fact) is waits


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


@pytest.mark.parametrize("missing", [0, 2])  # the reader may miss some of the services too. A line never makes one.
def test_every_price_of_a_plain_list_is_kept_with_one_question(reader, db_session, missing):
    text = "Acme price list\n" + "\n".join(ITEMS)
    reader.answers = _services(NAMES[missing:])
    body, found = read(reader, db_session, texts=[text])
    assert _prices(found) == sorted(PRICES[missing:])
    body = reader.client.get(f"{ROOT}/{body['id']}").json()
    question, = body["price_questions"]
    assert [one["prices"] for one in question["lists"]] == [12 - missing]
    assert body["sources"][0]["message"] == ("2 prices were left out: Wall mount for a screen, Desk phone. Add them in Catalog, under Offerings." if missing else None)
    assert all(state(found, path) == "price" for path in question["paths"])


def test_a_price_that_finds_no_place_is_named_on_its_source(reader, db_session):
    text = "Acme repairs tills.\nTill repair: $75\nTill repair: $90\nPaper rolls: $4\nTotal: $169"
    reader.answers = _services(["Till repair"])
    body, found = read(reader, db_session, texts=[text])
    assert _prices(found) == [75]
    assert body["sources"][0]["message"] == "2 prices were left out: Till repair, Paper rolls. Add them in Catalog, under Offerings."


def test_a_price_the_check_took_out_is_named_too(reader, db_session):
    reader.answers = _services(["Till repair"], pricing_table=[{"milestone": "Yearly inspection", "estimate": 75}])
    body, _ = read(reader, db_session, texts=["Till repair costs 75 dollars when the shop is open"])
    assert body["sources"][0]["message"] == "A price was left out: Till repair. Add it in Catalog, under Offerings."


@pytest.mark.parametrize("line", ["Birch Street Bakery: $4,000", "Rosa Finch: $95 per hour", "Budget: $5,000", "Paid by Finch Tills: $300"])
def test_a_price_line_never_makes_a_service(reader, db_session, line):
    reader.answers = _services(["Till repair", "Paper rolls", "Cable run"])
    _, found = read(reader, db_session, texts=[f"We repair tills.\nTill repair: $75\nPaper rolls: $4\nCable run: $60\n{line}"])
    assert sum(path.endswith("]") for path in found) == 3 and _prices(found) == [4, 60, 75]


@pytest.mark.parametrize("line, amount", [
    ("Till repair: $2m", None), ("Till repair: $2 million", None), ("Till repair: $1 250", None), ("Till repair: 1 250 EUR", None),
    ("Till repair: $12,50,0", None), ("Till repair: from $75 per hour", None), ("Till repair: $75 to $120 per hour", None),
    ("Till repair: $1.5k", 1500), ("Till repair: $1,250.50", 1250.5), ("Till repair: 1.250,50 EUR", 1250.5), ("Till repair: 75 EUR", 75),
    ("Till repair: $120, takes an hour", 120), ("Till repair: from $75", 75), ("| Till repair | $75 |", 75), ("Till repair $75", 75),
    ("$75 Till repair", 75), ("Till repair\n$75", 75), ("Till repair,$75", 75), ("Till repair (US$75)", 75)])
def test_a_price_is_read_whole_or_left_out_and_named(reader, db_session, line, amount):
    reader.answers = _services(["Till repair"])
    body, found = read(reader, db_session, texts=[f"We repair tills.\n{line}"])
    assert _prices(found) == ([amount] if amount else [])
    assert body["sources"][0]["message"] == (None if amount else "A price was left out: Till repair. Add it in Catalog, under Offerings.")
    assert not any(path.endswith(".default_billing_rate") and field["proposed"] for path, field in found.items())
    if "EUR" in line and amount:
        table, = (field["proposed"] for path, field in found.items() if path.endswith(".pricing_table"))
        assert "EUR" in table[0]["notes"]  # the price has no currency of its own


def test_a_price_the_service_has_already_is_not_named_as_left_out(reader, db_session):
    reader.answers = _services(["Network care"], pricing_table=[{"milestone": "Small office", "estimate": 75}, {"milestone": "Large office", "estimate": 120}])
    body, found = read(reader, db_session, texts=["Network care\nSmall office: $75\nLarge office: $120\nTotals: $195"])
    assert _prices(found) == [75] and body["sources"][0]["message"] is None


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


def whose_is(reader, session, text, *names, services=()):
    """What becomes of the one fact of a file: saved, or a question whose the file is."""
    reader.answers = {"facts": {"facts": [quote(WE, WE)]}, **(_services(services) if services else {}),
                      "business": {key: [quote(name, name)] for key, name in zip(("prepared_by", "legal_name"), names)}}
    _, found = read(reader, session, ("paper.txt", text))
    assert (state(found, FACT) == "saved") == (WE in settings(session).writer.facts)
    return state(found, FACT), found


@pytest.mark.parametrize("sign", ["hello@acme.example", "3 Beacon Steps, Salem", "Olive Person, Owner", "olive@acme.test"])
def test_our_name_on_top_needs_a_second_sign_that_is_ours(reader, db_session, sign):
    settings_store.merge_group(db_session, CLIENT_ORG, "identity", lambda _: {
        "address_lines": ["3 Beacon Steps", "Salem"], "signature": {"name": "Olive Person", "title": "", "email": "olive@acme.test",
                                                                     "phones": [], "scheduling_url": None}}, actor=OLIVE)
    db_session.commit()
    assert whose_is(reader, db_session, f"Acme\n{WE}.\n{sign}")[0] == "saved"


@pytest.mark.parametrize("given", [None, "Acme"])
@pytest.mark.parametrize("text", [text for text in OWN if "@acme" not in text])
def test_our_name_alone_is_asked_about(reader, db_session, text, given):
    assert whose_is(reader, db_session, text.format(WE), *([given] if given else []))[0] == "whose"


@pytest.mark.parametrize("text, product", [("Acme Night Watch\n{}. A guard looks after the screens at night.", "Night Watch"),
                                           ("Acme\nFinch Tills\n{}. Finch Tills since 1998.", "Finch Tills"),
                                           ("Acme Finch Tills\n{}. Finch Tills since 1998.", "Finch Tills")])
@pytest.mark.parametrize("both", [False, True])
def test_a_name_in_our_heading_may_be_a_product_or_a_stranger(reader, db_session, text, product, both):
    kept, found = whose_is(reader, db_session, text.format(WE), *(["Acme", product] if both else [product]), services=[product])
    assert kept == "whose" and settings(db_session).identity.prepared_by != product
    assert state(found, "services.offerings[0]") != "saved"


@pytest.mark.parametrize("given", [None, "Acme"])  # the reader may take the name in the first line for the sender's
@pytest.mark.parametrize("text", OTHERS)
def test_the_paper_of_somebody_else_still_asks(reader, db_session, text, given):
    text = text.format(WE)
    if given and text.endswith(("York", ".example")) or given and ("and Finch" in text or text.startswith("Brass")):
        given = "Brass Otter Bakery" if "Brass" in text else "Finch Holdings"  # these name their sender clearly
    reader.answers = {"facts": {"facts": [quote(WE, WE)]}, "business": {"prepared_by": [quote(given, given)]} if given else {}}
    _, found = read(reader, db_session, ("paper.txt", text))
    assert state(found, FACT) == "whose" and settings(db_session).writer.facts == []


# Papers of other people with our name in them. The reader gives no name, or only ours.
STRANGERS = [
    "Acme\nTills for our three shops\n\n{}. Ten tills are out of order. Kindly let us know what it costs.\n\nRosa Finch\nBirch Street Bakery",
    "Acme IT support needed for Birch Street Bakery\n{}. Send your offer to rosa at birch street.",
    "Tills for March\n{}. Ten tills are out of order.\nRosa Finch, Birch Street Bakery\n\nc/o Acme\n3 Beacon Steps",
    "Acme's new job\n{}. Ten tills are out of order.\nBirch Street Bakery", "Acme\nCash registers 2026\n{}. 12 registers, $300 each, delivery in May.\nBrass Otter",
    "Acme\nAngebot 1182\n{}. 12 Kassen.\nMit freundlichen Gruessen\nMaria Fink\nFink Kassen",
    "Acme\n3 Beacon Steps\nSalem\n\nNo. 7741, due May 3\n{}. Till service, March.\nIBAN DE00 1234\nFinch Tills",
    "Acme\nAccount statement March\n{}. Open balance 300.\nFinch Tills, 9 Mill Lane", "Acme\nServices agreement with Finch Holdings\n{}. Finch pays each month.",
    "Services agreement\nbetween Finch Holdings and Acme\n{}. Finch pays each month.", "Acme\nMutual NDA\n{}. Both sides keep it secret.\nSigned: Rosa Finch, Finch Holdings",
    "Acme\nRe: tills\nOn Monday Rosa Finch wrote:\n> {}.\n> Can we talk on Friday\nRosa", "Acme\nReview by Rosa Finch\nAcme fixed our door. {}. Great people.",
    "Acme: supplier review\nWritten at Birch Bakery.\n{}.", "Acme\nFinch Tills\nBrass Otter\n{}.\nTill firms in Salem",
    "Acme\nJob at Birch Street Bakery\n{}. Till technician wanted.", "Acme\nMeeting notes, March 3\nRosa Finch told us: {}. They want new tills.",
    "Notes on Acme.\nRosa Finch, Director.\n{}.", "Notes on Acme.\nRosa Finch\n{}.", "Acme\nCompetitor comparison\nFinch Tills says: {}.",
    "Acme\nSpring news from Birch\n{}. See you at the fair.", "Acme\nTicket 4411\nOpened by R. Finch\n{}. Printer is dead.",
    "Acme\nOffice move\n{}\nRosa Finch\nBirch Street Bakery", "Acme\n---- Forwarded message ----\nRosa Finch <rosa at birch>\n{}. Ten tills are broken.",
    "Acme\n{}.\nThe rest is on page two, and ROSA FINCH of BRASS OTTER has it.", "Acme\n{}.\n" + "We like long lines and more of them. " * 20 + "Ask Rosa Finch for the rest."]


@pytest.mark.parametrize("given", [None, "Acme"])
@pytest.mark.parametrize("text", STRANGERS)
def test_a_paper_with_the_name_of_somebody_else_asks(reader, db_session, text, given):
    assert whose_is(reader, db_session, text.format(WE), *([given] if given else []))[0] == "whose"


@pytest.mark.parametrize("text, name", [("Acme did our tills. {}. Contact Birch Bakery, 9 Mill Lane.", "Birch Bakery"),
                                        ("Acme did our tills. {}. Birch Bakery founder Rosa Finch", "Birch Bakery"),
                                        ("Services for Salem\nAcme pays each month. {}.\nSigned by Finch Tills", "Finch Tills"),
                                        ("Acme news\nFinch Tills is a partner of Dell. {}.", "Finch Tills"),
                                        ("Notes on Acme. Rosa Finch, Director. {}.", "Rosa Finch"), ("Notes on Acme. Signed by rosa finch. {}.", "rosa finch")])
def test_a_name_that_is_left_out_still_says_whose_the_file_is(reader, db_session, text, name):
    assert whose_is(reader, db_session, text.format(WE), "Acme", name)[0] == "whose"


def test_our_own_letterhead_signed_by_the_owner_is_ours(reader, db_session):
    kept, _ = whose_is(reader, db_session, f"Acme\n{WE}.\nSigned by Owner Person, Director", "Acme", "Owner Person")
    assert kept == "saved"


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


@pytest.mark.parametrize("text, others", [
    ("Local suppliers\nAcme, 12 Dock Road\nLarkfield Tills, 4 Mill Lane", ["Larkfield Tills"]),
    ("Acme\n12 Dock Road\nPortland, OR 97201", []), ("Acme\n12 Dock Road\n10115 Berlin", []), ("Acme, 12 Dock Road\nNew York, 10001 USA", [])])
def test_an_address_under_ours_is_somebody_elses_and_our_town_is_not(text, others):
    assert [name for name in strangers.names(text, ["Acme"]) if name != "Local"] == others


# ---- a second price list for services that are saved ----

def _saved_service(reader, **fields):
    made = reader.client.post("/api/v1/offerings", json={"name": "Backup watch", "default_billing_rate": 100, "profile": {"key": "backup_watch"}, **fields})
    assert made.status_code == 201, made.text


def _service(session):
    session.expire_all()
    return session.exec(select(Campaign).where(Campaign.name == "Backup watch")).one()


def test_replacing_a_saved_service_saves_the_price_its_card_shows(reader, db_session):
    _saved_service(reader)
    reader.answers = _services(["Backup watch"])
    body, found = read(reader, db_session, texts=["Acme price list\nBackup watch | $180 per month"])
    assert state(found, "services.offerings[0]") == "replaces"
    accept(reader.client, body, "services.offerings[0]")
    assert json.loads(_service(db_session).default_pricing_table_json) == [{"milestone": "Backup watch", "estimate": 180, "notes": "$180 per month"}]
    again = fields(reader.client.get(f"{ROOT}/{body['id']}").json())
    assert state(again, "services.offerings[0].pricing_table") == "saved"


def test_a_new_service_still_asks_for_its_price(reader, db_session):
    reader.answers = _services(["Backup watch"])
    body, _ = read(reader, db_session, texts=["Acme price list\nBackup watch | $180 per month\nOur rate is $100 per hour"])
    accept(reader.client, body, "services.offerings[0]", edits={})
    assert state(fields(reader.client.get(f"{ROOT}/{body['id']}").json()), "services.offerings[0].pricing_table") == "price"
