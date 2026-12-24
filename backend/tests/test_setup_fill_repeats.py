"""Which facts only repeat a detail of the company, the signer or a service. Nothing here calls a model or a database."""
import pytest

from app.schemas.setup_fill import Finding
from app.services.setup_fill.combine import combine
from app.services.setup_fill.repeats import Details

FOUND = [
    ("business.identity.prepared_by", "Harbor Lane"), ("business.identity.legal_name", "Harbor Lane Technology Ltd"),
    ("business.identity.address_lines", ["410 Harbor Street, Suite 2", "Galveston, TX 77550"]),
    ("business.identity.website", "https://www.harborlane.example/"), ("account.person.full_name", "Avery Walker"),
    ("account.person.title", "Owner"), ("account.person.email", "avery@harborlane.example"),
    ("account.person.phones", [{"number": "(202) 555-0142", "label": "Office"}]),
    ("services.offerings", {"name": "Laptop setup", "pricing_table": [{"milestone": "Laptop setup", "estimate": 1095}]}),
    ("services.offerings", {"name": "Website care", "description": "Updates and backups for small shops",
                            "default_billing_rate": 99, "default_pricing_method": "subscription"}),
    ("services.offerings", {"name": "Security review"}), ("services.commercial.default_billing_rate", 150),
    ("services.offerings", {"name": "Managed IT", "description": "We look after servers, laptops and backups for dental offices",
                            "deliverables": ["Monthly report", "On-site visits"]}),
    ("services.offerings", {"name": "Repairs", "target_client_profile": "Clinics with 10 to 50 staff", "pricing_table": [
        {"milestone": "Till repair", "estimate": 40}, {"milestone": "Screen repair", "estimate": 80}]}),
    ("experience.past_performance", {"title": "Shop network"}),
]


@pytest.mark.parametrize("fact", [
    "410 Harbor Street, Suite 2, Galveston, TX 77550", "Avery Walker, Owner", "www.harborlane.example", "avery@harborlane.example",
    "Phone: 202-555-0142", "The registered company name is Harbor Lane Technology Limited.",
    "Harbor Lane is based in Galveston, TX.", "Contact Avery Walker at avery@harborlane.example or (202) 555 0142",
    "Laptop setup: $1,095", "Laptop setup costs $1,095.00", "Website care is $99 per month", "We offer Security reviews.",
    "We provide laptop setup, website care and security review", "Updates and backups for small shops", "Our hourly rate is $150",
    "Harbor Lane offers website care", "Website care: updates and backups for small shops", "Till repair: $40", "Screen repair costs $80",
    "We look after servers, laptops and backups", "You find us at 410 Harbor St, Galveston", "Avery Walker is the owner",
])
def test_a_fact_that_only_repeats_a_detail_is_known(fact):
    assert Details(FOUND).repeated(fact)


@pytest.mark.parametrize("fact", [
    "Team of 11 engineers based in Galveston", "Harbor Lane was founded in 2014", "We have 2 offices in Galveston",
    "We do not offer website care", "We no longer sell Security reviews", "Laptop setup: $950", "Security review costs $150",
    "Website care is $99 per user per month", "Website care comes with a one-hour response", "We offer services", "We are a business",
    # It puts words of several details together, or a word more that only looks like a label.
    "Dental offices are our main business", "Small shops are our main business", "We sell laptops", "We provide laptops",
    "We offer website care for small shops in Galveston, TX", "We provide laptop setup in Galveston", "Website care by the hour",
    "Our owner is on-site each month", "The owner visits monthly", "Avery is on site", "We do on-site visits monthly",
    "Our main office is in Galveston", "Security review for small shops", "Clinics with 50 staff", "We look after dental laptops",
    "Laptop setup and security review for $1,095", "Website care costs $1,095 and laptop setup $99", "Laptop setup with website care",
    "Till repair: $80", "Repairs cost $40", "Till repair $40 each", "Updates and backups each month",
    "avery@harborlane.example.com", "Shop network", "We work hourly or on retainer", "Avery Walker is a CISSP", "", "Our price",
])
def test_a_fact_that_says_more_stays(fact):
    assert not Details(FOUND).repeated(fact)


def test_a_read_leaves_out_the_facts_that_repeat_its_details():
    def found(path, value, source=1, **extra):
        return Finding(path=path, value=value, source_ids=[source], confidence="high", evidence="x", **extra)

    facts = ["410 Harbor Street, Suite 2, Galveston, TX 77550", "Laptop setup: $1,095", "Team of 11 engineers", "Cloud backup"]
    result = combine([*(found(path, value) for path, value in FOUND), *(found("facts.facts", fact, 2) for fact in facts),
                      found("services.offerings", {"name": "Cloud backup"}, origin="guess", basis=["x"])])
    assert [one.value for one in result if one.path == "facts.facts"] == ["Team of 11 engineers", "Cloud backup"]  # a guess tells nothing


def test_a_fact_of_ours_is_not_lost_to_the_detail_of_a_stranger():
    """After a no to the stranger's file, nothing of it would be left."""
    def found(path, value, source, **extra):
        return Finding(path=path, value=value, source_ids=[source], confidence="high", evidence="x", **extra)

    said = "We repair tills for care homes"
    service = {"name": "Till repair", "description": "We repair tills for care homes"}
    both = [found("facts.facts", said, 1), found("facts.facts", said, 2), found("services.offerings", service, 2)]

    def facts(ours, *more):
        return [(one.value, one.source_ids) for one in combine([*both, *more], ours=ours) if one.path == "facts.facts"]

    assert facts({1}) == [(said, [1])]  # the file's own fact repeats the file's own service
    assert facts({1, 2}) == facts(None) == [] and facts({2}) == []  # a detail of ours covers what a stranger says too
    assert facts({1}, found("services.offerings", service, 1)) == []
