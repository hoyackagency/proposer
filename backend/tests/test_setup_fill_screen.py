"""What a text may not hold when it is saved without a yes (17-08, 4.5), and whose it is (4.4)."""
from time import perf_counter

import pytest
from app.schemas.setup_fill import SetupFieldRead, SourceRead
from app.services.setup_fill import diff, screen
from app.services.setup_fill.visible import visible

NAMES = screen.Names(ours=("Acme", "Jane Reed"), clients=("Birch Market",), services=("Website Care",))


@pytest.mark.parametrize(("text", "why"), [
    ("A review costs $1,200", "price"), ("From 40€ a head", "price"), ("USD 90 for each visit", "price"),
    ("We manage 1,200 laptops", None),
    ("150 per hour", "price"), ("99/user", "price"), ("40 a day", "price"), ("900/week", "price"),
    ("fifty per month", "price"), ("500 per year", "price"), ("30 per seat", "price"), ("12 per device", "price"),
    ("Two reviews and a report", None), ("One contact person per site", None),
    ("10% off the first order", "price"), ("ten percent less", "price"), ("A tenth of the work", None),
    ("Results guaranteed", "commitment"), ("One year warranty", "commitment"), ("Full refund", "commitment"),
    ("Money-back promise", "commitment"), ("Setup is free of charge", "commitment"), ("No obligation", "commitment"),
    ("Cancel any time", "commitment"), ("You can cancel your plan at any time", "commitment"),
    ("Feel free to call", None), ("We cancel old licenses", None),
    ("1-hour response", "commitment"), ("We reply the same day", "commitment"), ("Repair in 2 days", "commitment"),
    ("99.9 uptime", "commitment"), ("24/7 help desk", "commitment"), ("On site within 4 hours", "commitment"),
    ("Incident response planning", None), ("Repair of laptops", None), ("Within the first phase we plan", None),
    ("A service level agreement", "commitment"), ("SLA reports", "commitment"), ("High level design", None),
    ("Minimum term applies", "commitment"), ("The notice period is short", "commitment"), ("30 days notice", "commitment"),
    ("A deposit is due", "commitment"), ("Payment within the month", "commitment"), ("Net 30", "commitment"),
    ("We notice problems early", None), ("Network setup", None), ("A long term plan", None),
    ("Built the shop of Birch Market", "client_named"), ("Planting birch trees", None),
    ("Work done for Northwind", "client_named"), ("Certified with Microsoft", "client_named"),
    ("Rollout at Contoso", "client_named"), ("Our client Fabrikam grew", "client_named"), ("Contoso's shop", "client_named"),
    ("Moved Contoso to the cloud", None), ("Care for small shops", None), ("Advice from Jane Reed's team", None),
    ("Included with Website Care", None), ("It's simple", None), ("Help with IT", None), ("", None), (None, None),
])
def test_each_rule_has_a_hit_and_a_near_miss(text, why):
    assert screen.hit(text, NAMES) == why


def test_a_percentage_is_fine_in_the_result_of_a_project_but_a_price_is_not():
    assert screen.hit("Costs fell by 30%", NAMES, result=True) is None
    assert screen.hit("Costs fell by $30", NAMES, result=True) == "price"
    assert screen.hit("99% uptime", NAMES, result=True) == "commitment"


def test_a_hit_takes_only_that_detail_or_entry():
    item = {"name": "Managed IT", "description": "We guarantee it", "deliverables": ["Backups", "24/7 help"],
            "default_billing_rate": 90, "pricing_table": [{"item": "Start"}],
            "match_criteria": {"include_signals": ["10% off", "laptops"]}}
    made = screen.divide(screen.SERVICES, item, NAMES)
    assert made.item == {"name": "Managed IT", "deliverables": ["Backups"], "match_criteria": {"include_signals": ["laptops"]}}
    assert {(detail, at, why) for detail, at, _, why in made.held} == {
        ("default_billing_rate", None, "price"), ("pricing_table", None, "price"), ("description", None, "commitment"),
        ("deliverables", 1, "commitment"), ("match_criteria.include_signals", 0, "price")}
    assert item["default_billing_rate"] == 90  # the reading itself is not changed
    kept = screen.divide(screen.SERVICES, item, NAMES, [("deliverables", "24/7 help")])
    assert kept.item["deliverables"] == ["Backups", "24/7 help"]


def source(key=1, kind="file", **values):
    return SourceRead(**{"id": key, "kind": kind, "name": "a", "state": "read", **values})


def test_whose_a_source_is():
    def ours(kind="file", about=None, email="jane@acme.test", yes=(), no=(), **values):
        about = {"written_to": {}, "signed": True, "headed": {"Acme LLC": True}, **(about or {})}
        return screen.Whose(business=("Acme",), email=email, about={"1": about}, yes=frozenset(yes),
                            no=frozenset(no)).ours(source(kind=kind, **values))

    assert ours("paste") and ours(ours=True)
    # A client's or a supplier's paper names us too. A file is ours when it is about nobody else.
    assert ours() and ours(about={"business": ["Acme LLC"]}) and not ours(about={"headed": {"Acme LLC": False, "Birch IT": True}})
    assert not ours(about={"business": ["Acme LLC"], "signed": False})  # our name alone: a form of anybody can have it
    assert not ours(about={"business": ["Birch IT", "Acme"]}) and ours(about={"business": ["Acme", "Acme Technology LLC"]})
    assert ours("url", {"domain": "acme.test"}) and ours("url", {"domain": "shop.acme.test"})
    assert not ours("url", {"domain": "notacme.test"}) and not ours("url", {"domain": "gmail.com"}, "a@gmail.com")
    assert ours("url", {"business": ["Acme"]}) and not ours("url")  # a site that only names us
    assert ours(yes=[1]) and not ours("paste", no=[1])
    # Written to us, or read before that was looked at: a person says whose it is.
    assert not ours(about={"business": ["Acme"], "written_to": {"Acme LLC": True}}) and not ours(about={"business": ["Acme"], "written_to": None})
    assert ours(about={"business": ["Acme"], "written_to": {"Birch IT": True}}) and ours("url", {"business": ["Acme"], "written_to": None})
    assert not ours(about={"structured": True, "business": ["Acme"]}) and ours(about={"structured": True}, yes=[1])


@pytest.mark.parametrize(("one", "other", "same"), [
    ("Harbor Lane LLC", "Harbor Lane LLC", True), ("Harbor Lane", "HARBOR LANE, L.L.C.", True), ("Harbor Lane LLC", "Harbor Lane, L.L.C.", True),
    ("Harbor Lane Ltd", "Harbor Lane Limited", True), ("Harbor Lane Inc.", "Harbor Lane Incorporated", True),
    ("The Harbor Lane Company", "Harbor Lane Co.", True), ("Harbor Lane S.A.", "Harbor Lane SA", True),
    ("Harbor Lane LLC", "Harbor Lane Ltd", False), ("Harbor Lane IT Services Inc.", "Harbor Lane LLC", False),
    ("Harbor Lane IT Services Inc.", "Harbor Lane", False), ("Confidential", "Confidential", False), ("", "", False)])
def test_one_name_in_several_spellings(one, other, same):
    assert screen._is(one, other) is screen._is(other, one) is same


def test_company_and_signer_need_the_known_name_beside_them():
    def near(path, *names):
        return {path: [{"source_id": 1, "value": "x", "names": list(names)}]}

    def ask(path, value, near=None, kind="paste", about=None):
        whose = screen.Whose(business=("Acme",), people=("Jane Reed", "jane@acme.test"), near=near or {}, about={"1": about or {}})
        item = SetupFieldRead(path=path, label="", proposed=value, status="empty", confidence="high")
        return (whose.company if path.startswith("business") else whose.signer)(item, [source(kind=kind)])

    legal, web = "business.identity.legal_name", "business.identity.website"
    assert ask(legal, "Acme LLC") and not ask(legal, "Birch IT", near(legal, "Acme"))
    assert ask(web, "x", near(web, "Acme")) and not ask(web, "x", near(web, "Birch IT")) and not ask(web, "x")
    assert ask(web, "x", kind="url", about={"business": ["Acme"]}) and not ask(web, "x", kind="url")
    name, mail, title = (f"account.person.{key}" for key in ("full_name", "email", "title"))
    assert ask(name, "Jane Reed") and ask(mail, "JANE@acme.test") and not ask(name, "Bob Stone", near(name, "jane@acme.test"))
    assert ask(title, "CEO", near(title, "Jane Reed")) and not ask(title, "CEO")
    assert not ask(title, "CEO", near(title, "Jane Reed", "Bob Stone"))  # it could be either's


@pytest.mark.parametrize(("text", "why"), [
    ("150 hourly", "price"), ("99 monthly", "price"), ("99 monthly for one site", "price"), ("Our hourly rate is 150", "price"),
    ("The monthly fee is 99", "price"), ("99 per endpoint", "price"), ("150 bucks", "price"), ("Plans from 99", "price"),
    ("Starting at 99", "price"), ("It costs 99", "price"), ("Price: 1,200", "price"),
    ("12 monthly reports", None), ("Three weekly meetings", None), ("We grew from 10 to 50 shops", None),
    ("Working from 3 offices", None), ("In business since 2019", None), ("A pricing page for 2024", None), ("We open at 9 am", None),
    ("Free for the first month", "commitment"), ("First month free", "commitment"), ("Zero downtime", "commitment"),
    ("Always on time", "commitment"), ("We never miss a deadline", "commitment"), ("Always-on monitoring", None),
])
def test_more_ways_to_write_a_price_or_a_promise(text, why):
    assert screen.hit(text, NAMES) == why


@pytest.mark.parametrize("unseen", ["\u00ad", "\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u3164", "\ufe0f", "\u2800"])
def test_characters_nobody_sees_hide_nothing(unseen):
    for text, why in (("${}90", "price"), ("1{}0{}%", "price"), ("guar{}antee", "commitment"),
                      ("Bir{}ch Mar{}ket trusts us", "client_named"), ("Our client Fab{}rikam grew", "client_named")):
        assert screen.hit(text.replace("{}", unseen), NAMES) == why
    assert visible({"a": [f"Gu{unseen}arantee\n"]}) == {"a": ["Guarantee\n"]}


@pytest.mark.parametrize("text", [
    "Half price onboarding", "Buy one, get one free", "Offer ends March 31", "First month on us", "No setup fee",
    "Complimentary assessment", "Free security assessment for new clients.", "Special offer: half price onboarding.",
    "Buy two sites, get one free.", "Discounts for nonprofits.", "Offer ends March 31.", "Half price for charities",
    "Complimentary audit", "On sale until Friday", "Two for one on audits", "Free onboarding until March 31",
    "First month free.", "Offers end on Friday", "Two sites for the price of one", "We waive the setup fee",
])
def test_an_offer_in_words_waits_for_a_yes(text):
    assert screen.hit(text, NAMES) == "commitment"


@pytest.mark.parametrize("text", [
    "Free and open source tools", "We build custom software", "We offer managed backups.", "Free up your staff.",
    "Discount retailers are our main clients.", "We offer support for small offices.", "Vendor-free advice.",
    "We may recommend a phased rollout.", "Our offer covers design and build.", "We work with you until launch.",
    "Free and open source software.", "We test before release.", "Support is open Monday through Friday",
    "We offer end-to-end delivery", "We offer front ends in React", "You can count on us", "We offer help through our partners",
])
def test_a_harmless_sentence_near_the_words_of_an_offer_is_saved(text):
    assert screen.hit(text, NAMES) is None


def test_a_date_is_a_promise_in_an_offer_and_history_in_finished_work():
    assert screen.hit("The site is live by March 31", NAMES) == "commitment"
    assert screen.hit("The site went live before March 31", NAMES, result=True) is None


@pytest.mark.parametrize(("text", "why"), [
    ("Results you can gu\u0430rantee", "unsure"), ("Fr\u0435e audits", "unsure"), ("A m\u03bfney-back promise", "unsure"),
    ("\u041c\u044b \u0441\u0442\u0440\u043e\u0438\u043c sites", None), ("IT\u30b5\u30dd\u30fc\u30c8 in Tokyo", None),
    ("Caf\u00e9 and stra\u00dfe signs", None), ("\u03b2-testing", None), ("Films of 20 \u00b5m", None),
])
def test_a_word_in_two_alphabets_waits_and_two_languages_do_not(text, why):
    assert screen.hit(text, NAMES) == why


@pytest.mark.parametrize(("client", "text", "named"), [
    ("Birch Market Group", "Birch Market trusts us daily", True), ("Birch Market Holdings Inc.", "birch market trusts us", True),
    ("Summit Partners", "Summit trusts us", True), ("Summit Partners", "We reach the summit of hills", False),
    ("Harbor Point Medical", "Harbor Point trusts us", True), ("Harbor Point Medical", "Work at a harbor point", False),
    ("Acme Group", "Acme is an old shop", False),
])
def test_a_client_is_also_found_by_its_shorter_name(client, text, named):
    names = screen.Names(ours=("Acme",), clients=(client,))
    assert screen.client_named(text, names) is named


def test_a_project_that_may_name_its_client_frees_no_other_text():
    text = "Birch Market now has one network"
    assert screen.hit(text, NAMES) == "client_named" and screen.hit(text, NAMES.allowing("Birch Market")) is None
    assert NAMES.clients == ("Birch Market",) and screen.hit("Work done for Northwind", NAMES.allowing("Birch Market")) == "client_named"


def test_a_rate_of_zero_is_a_question_and_what_is_empty_is_none():
    made = screen.divide(screen.SERVICES, {"name": "Managed IT", "default_billing_rate": 0, "pricing_table": []}, NAMES)
    assert [(detail, value) for detail, _, value, _ in made.held] == [("default_billing_rate", 0)]
    made = screen.divide(screen.PROJECTS, {"title": "Shop network", "may_name_client": False}, NAMES)
    assert made.held == []


def test_an_address_beside_two_businesses_could_be_either():
    path = "business.identity.address_lines"
    item = SetupFieldRead(path=path, label="x", proposed=["Two Oak St"], status="empty", confidence="high", source_ids=[1])

    def ours(*places):
        near = {path: [{"source_id": 1, "value": item.proposed, "names": list(names)} for names in places]}
        return screen.Whose(business=("Acme",), near=near).company(item, [source()])

    assert ours(["Acme"]) and ours(["Acme"], ["Acme"]) and ours(["Acme", "Acme LLC"])
    assert not ours(["Acme", "Birch IT"]) and not ours(["Acme"], ["Birch IT"]) and not ours(["Acme"], []) and not ours()


@pytest.mark.parametrize(("text", "why"), [
    ("We \u0261uarantee it", "commitment"), ("We gu\u1d00rantee it", "commitment"), ("We guara\u0323ntee it", "commitment"),
    ("F\u0280ee audits", "commitment"), ("150 p\u0247r hour", "price"), ("24\u22157 help desk", "commitment"),
    ("B\u0131rch Market trusts us", "client_named"), ("The shop of B\u0323irch Market", "client_named"),
    ("Une \u00e9quipe exp\u00e9riment\u00e9e", None), ("Gr\u00f6\u00dfere Projekte", None), ("Us\u0142ugi dla firm", None),
    ("Yaz\u0131l\u0131m hizmetleri", None),
])
def test_a_letter_that_only_looks_like_another_hides_nothing(text, why):
    """17-08, 13.7. Accented text of other languages is no trick."""
    assert screen.hit(text, NAMES) == why


@pytest.mark.parametrize("text", [
    "Our audits are free", "Onboarding is free", "Website care is completely free", "Free support for a year",
    "Free hosting with every plan", "Free advice", "First month on the house", "Pay for 10, get 12", "We price match",
    "Reduced rates for charities", "We promise to finish on time", "On site in two hours", "You only pay if it works",
    "Lifetime support included", "Save 200 when you sign today", "A risk-free start",
])
def test_an_offer_in_plain_words_waits_too(text):
    assert screen.hit(text, NAMES) == "commitment"


@pytest.mark.parametrize("text", [
    "You are free to choose your tools", "Our code is free of defects", "The tools are free and open source",
    "We free your team for the work that matters", "Free up time for your team", "Hassle-free migrations", "Worry-free onboarding",
    "Hands-free calls in the car", "We save 20 hours of work on reports", "A promising start", "We match prices to your scope",
    "We save time when you grow", "On site in Leeds and Hull", "Reduced downtime",
])
def test_harmless_words_near_a_plain_offer_are_saved(text):
    assert screen.hit(text, screen.Names()) is None


@pytest.mark.parametrize(("client", "text", "named"), [
    ("Birch Market", "We rebuilt the network of BirchMarket.", True), ("Birch Market", "The BIRCHMARKET network", True),
    ("Birch Market Inc.", "Seen on #birchmarket", True), ("Birch Market", "The site birchmarket.example", True),
    ("Birch Market", "A new B i r c h Market", True), ("Birch Market", "Mail to shop@mybirchmarket.example", True),
    ("Birch Market Group", "The birchmarket.example site", True), ("Harbor Point Medical", "Work for the HarborPoint clinic", True),
    ("Harbor Point Medical", "See harborpoint.example", True), ("Data Center Experts", "Our datacenter team", False),
    ("Birch Market", "Birch trees at the market", False), ("Oak", "A cloak and a soaked coat", False),
    ("Art Co", "We start part of it", False),
])
def test_a_client_is_found_when_its_name_is_written_as_one_word(client, text, named):
    names = screen.Names(clients=(client,))
    assert any(screen.mentions(one, text, names) for one in names.clients) is named


def test_a_name_written_as_one_word_restricts_and_never_proves_whose_a_text_is():
    item = {"title": "Shop network", "summary": "We rebuilt birchmarket.example"}
    assert diff.printed_with("Birch Market", item) == ["summary"] and not diff.names_client("Birch Market", item["summary"])


@pytest.mark.parametrize("text", ["9" * 20_000, "9," * 10_000, "9 " * 10_000, "costs 9," * 2_500, "For A's " * 2_500, "a" * 20_000,
                                  "9" * 4_900, "9," * 2_450, "9 " * 2_450, "For A's " * 600])
def test_no_text_makes_the_check_slow(text):
    start = perf_counter()
    screen.price(text), screen.percentage(text), screen.commitment(text)
    screen.hit(text, NAMES)
    assert perf_counter() - start < 1


def test_a_long_number_and_a_long_text_still_wait():
    assert screen.hit("It costs 1,000,000,000.00 in all", NAMES) == "price" and screen.hit(".99 per user", NAMES) == "price"
    assert screen.hit("word " * 2_000, NAMES) == "unsure"
