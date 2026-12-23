"""What a text may not hold when it is saved without a yes (17-08, 4.5), and whose it is (4.4)."""
import pytest
from app.schemas.setup_fill import SetupFieldRead, SourceRead
from app.services.setup_fill import screen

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
        return screen.Whose(business=("Acme",), email=email, about={"1": about or {}}, yes=frozenset(yes),
                            no=frozenset(no)).ours(source(kind=kind, **values))

    assert ours("paste") and ours(ours=True)
    assert ours(about={"mentions": ["Acme LLC"]}) and not ours(about={"mentions": ["Birch IT", "Jane Reed"]}) and not ours()
    assert ours("url", {"domain": "acme.test"}) and ours("url", {"domain": "shop.acme.test"})
    assert not ours("url", {"domain": "notacme.test"}) and not ours("url", {"domain": "gmail.com"}, "a@gmail.com")
    assert ours("url", {"business": ["Acme"]}) and not ours("url", {"mentions": ["Acme"]})  # a site that only names us
    assert ours(yes=[1]) and not ours("paste", no=[1])
    assert not ours(about={"structured": True, "mentions": ["Acme"]}) and ours(about={"structured": True}, yes=[1])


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
