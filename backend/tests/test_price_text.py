"""What counts as a price in a text, for a proposal that does not show its prices."""
import pytest
from app.services.price_text import (
    FREE_WORDING_RE,
    amounts,
    name_without_monthly_fee,
    name_without_price,
    our_amounts,
    without_monthly_fee,
    without_prices,
    without_stale_prices,
)

PRICES = ["$3,600", "3,600 US dollars", "six thousand dollars", "6 thousand dollars", "€3,600", "3,600 EUR", "£3,600", "CAD 3,600",
          "3,600 euros", "3.6k", "$ three thousand", "Billed at 150/hour", "150 per hour", "Rate: 150/hr", "Fixed fee: 3,600",
          "USD 6,000", "We bill 150 per hour", "Load the data, 3.6k", "The total is 6k", "| Hourly rate | 150 |", "| Total | 6,000 |"]
COUNTS = ["120 hours over 12 weeks", "| Total | 40 |", "| Total estimated hours | 1,240 |", "| Pace | 20 hrs/week |", "Convert 40 CAD drawings",
          "The API takes 500 per hour for requests", "A rate of 500 per minute", "Phase 1 | Cut the churn rate | 24", "Net 30", "4K video",
          "Update rates 2026.", "Load test at 10k.", "one to two weeks", "Keep the error rate: 5"]
THE_CLIENTS = ["Route invoices over $5,000 to the finance lead for approval.", "Reconcile the $2.4M backlog", "Your budget of $55,000 is noted.",
               "Route approvals above $10,000 to the CFO; sync the rest nightly."]


@pytest.mark.parametrize("text", PRICES)
def test_a_price_is_found_in_any_wording(text):
    assert our_amounts(text)


@pytest.mark.parametrize("text", COUNTS)
def test_hours_and_counts_are_no_price(text):
    assert amounts(text) == []


@pytest.mark.parametrize("text", THE_CLIENTS)
def test_the_clients_own_amounts_stay(text):
    assert amounts(text) and our_amounts(text) == [] and without_prices(text) == text


@pytest.mark.parametrize(("text", "kept"), [
    ("Migrate the database (about $3,600), then train staff.", "Migrate the database, then train staff."),
    ("Map the intake. It costs six thousand dollars.", "Map the intake."),
    ("Two sites. Billed at 150/hour.", "Two sites."),
    ("Build the portal for a fixed fee of 3,600 euros.", "Build the portal."),
    ("It costs $3,600.", "")])
def test_only_the_price_is_cut(text, kept):
    assert without_prices(text) == kept


def test_a_scope_that_is_only_a_price_is_never_left_empty():
    assert without_prices("It costs $3,600.", keep_something=True) == "It costs $3,600."


@pytest.mark.parametrize(("name", "kept"), [
    ("Discovery ($3,600)", "Discovery"), ("Discovery, 3.6k", "Discovery"), ("Build at $150/hour", "Build"), ("$3,600", "Milestone 2"),
    ("Fixed fee: 3,600", "Milestone 2"), ("Invoices over $5,000", "Invoices over $5,000")])
def test_a_name_loses_its_price_and_keeps_its_words(name, kept):
    assert name_without_price(name, "Milestone 2") == kept


@pytest.mark.parametrize("text", [
    "We do this work for free.", "This work is free.", "It costs you nothing.", "There is no fee for this.", "without charge", "no cost to you",
    "free-of-charge", "at zero cost", "pro bono", "free of charge", "Complimentary"])
def test_wording_that_says_the_work_is_free(text):
    assert FREE_WORDING_RE.search(text)


@pytest.mark.parametrize("text", ["free of defects", "You are free to stop.", "no fee is due for this work until then", "Free up two people."])
def test_other_uses_of_free_and_no_fee(text):
    assert not FREE_WORDING_RE.search(text)


AT_150 = (150, 2250, 18000, 12000, 8000)  # an hour, a week, the total, a milestone, the total over the client's budget


@pytest.mark.parametrize(("text", "kept"), [
    ("At $150 an hour the work costs $18,000, which is $8,000 above your budget.", ""),
    ("It covers three clinics at $150 an hour.", "It covers three clinics."),
    ("The work needs 120 hours; at our $150 rate that is $18,000.", "The work needs 120 hours."),
    ("Total of $18,000 exceeds the $10,000 budget because three clinics are included. Travel is not included.", "Travel is not included."),
    ("$18k for 120 hours.", ""), ("The $18,000 estimate includes testing.", ""), ("Estimate assumes $150/hr.", ""),
    ("The clinics add $4,000.", ""), ("Intake form, $12,000", "Intake form"),
    ("Includes a $500 allowance for licences.", "Includes a $500 allowance for licences."),
    ("Hosting costs about $200 a month, paid by you.", "Hosting costs about $200 a month, paid by you."),
    ("Your budget of $18,000 covers the first site only.", "Your budget of $18,000 covers the first site only."),
    ("Three clinics.\nTwo sites.", "Three clinics.\nTwo sites.")])
def test_a_price_that_no_longer_holds_is_cut_and_other_amounts_stay(text, kept):
    assert without_stale_prices(text, AT_150) == kept


FEE = [1750]


@pytest.mark.parametrize(("text", "kept"), [
    ("Covered by the monthly fee of $1,750.", ""), ("The monthly fee is $1,750.", ""), ("We charge a monthly fee.", ""), ("Monthly fee: $1,750/month.", ""),
    ("Backups, billed as part of the flat monthly fee.", "Backups."), ("Backups for a monthly fee of $1,750.", "Backups."),
    ("Weekly patching, included in the monthly fee of $1,750, for two servers.", "Weekly patching, for two servers."),
    ("The monthly fee of $1,750 for 2 months covers 20 hours.", "The price covers 20 hours."), ("As part of the monthly fee, we patch servers.", "We patch servers."),
    ("The client's monthly fee covers support; restores are extra.", "The client's price covers support; restores are extra."),
    ("Runs for two months at $1,750 a month.", "Runs for two months."), ("One site. Covered by the monthly subscription.", "One site.")])
def test_a_plan_not_charged_by_the_month_says_nothing_of_its_monthly_fee(text, kept):
    assert without_monthly_fee(text, FEE) == kept and without_monthly_fee(kept, FEE) == kept


@pytest.mark.parametrize("text", ["The vendor's monthly fee of $50 stays with you.", "Members pay a monthly fee in the portal.", "Import each member's monthly fee.",
                                  "Monthly patching and a monthly report.", "This milestone costs $1,750.", "Two lines.\nBoth stay."])
def test_what_is_no_monthly_fee_of_ours_stays(text):
    assert without_monthly_fee(text, FEE) == text


@pytest.mark.parametrize(("name", "kept"), [("Patch servers (monthly fee)", "Patch servers"), ("A third month at $1,750", "A third month"),
                                            ("Monthly fee: patching", "Patching"), ("Monthly fee", "Task 2"), ("Monthly report", "Monthly report")])
def test_a_name_loses_the_monthly_fee(name, kept):
    assert name_without_monthly_fee(name, "Task 2", FEE) == kept


@pytest.mark.parametrize(("text", "kept"), [
    ("Covered by the monthly fee of $1,750.", "Covered by the monthly fee."), ("The monthly fee of $1,750 covers restores.", "The monthly fee covers restores."),
    ("The vendor's monthly fee of $50 stays with you.", "The vendor's monthly fee of $50 stays with you.")])
def test_a_monthly_fee_loses_its_amount_and_keeps_its_sentence(text, kept):
    assert without_prices(text) == without_stale_prices(text, FEE) == kept
