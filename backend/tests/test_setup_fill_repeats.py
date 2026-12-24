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
    ("experience.past_performance", {"title": "Shop network"}),
]


@pytest.mark.parametrize("fact", [
    "410 Harbor Street, Suite 2, Galveston, TX 77550", "Avery Walker, Owner", "www.harborlane.example", "avery@harborlane.example",
    "Phone: 202-555-0142", "The registered company name is Harbor Lane Technology Limited.",
    "Harbor Lane is based in Galveston, TX.", "Contact Avery Walker at avery@harborlane.example or (202) 555 0142",
    "Laptop setup: $1,095", "Laptop setup costs $1,095.00", "Website care is $99 per month", "We offer Security reviews.",
    "We provide laptop setup, website care and security review", "Updates and backups for small shops", "Our hourly rate is $150",
])
def test_a_fact_that_only_repeats_a_detail_is_known(fact):
    assert Details(FOUND).repeated(fact)


@pytest.mark.parametrize("fact", [
    "Team of 11 engineers based in Galveston", "Harbor Lane was founded in 2014", "We have 2 offices in Galveston",
    "We do not offer website care", "We no longer sell Security reviews", "Laptop setup: $950", "Security review costs $150",
    "Website care is $99 per user per month", "Website care comes with a one-hour response", "We offer services", "We are a business",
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
