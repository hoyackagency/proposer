"""What counts as a price in a text, for a proposal that does not show its prices."""
import re
import time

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
    ("Covered by the monthly fee of $1,750.", ""), ("The monthly fee is $1,750.", ""), ("We charge a monthly fee.", ""), ("Backups for a fee of $1,750 a month.", "Backups."), ("Monthly fee: $1,750/month.", ""),
    ("Backups, billed as part of the flat monthly fee.", "Backups."), ("Backups for a monthly fee of $1,750.", "Backups."),
    ("Weekly patching, included in the monthly fee of $1,750, for two servers.", "Weekly patching, for two servers."),
    ("The monthly fee of $1,750 for 2 months covers 20 hours.", "The price covers 20 hours."), ("As part of the monthly fee, we patch servers.", "We patch servers."),
    ("The client's monthly fee covers support; restores are extra.", "The client's price covers support; restores are extra."),
    ("Runs for two months at $1,750 a month.", "Runs for two months."), ("One site. Covered by the monthly subscription.", "One site.")])
def test_a_plan_not_charged_by_the_month_says_nothing_of_its_monthly_fee(text, kept):
    assert without_monthly_fee(text, FEE) == kept and without_monthly_fee(kept, FEE) == kept


def test_a_fee_by_the_month_is_known_without_its_figure():
    for text in ("Backups for a fee of $900 a month.", "Backups for a fee of $900-1,200 monthly.", "Backups for a retainer of $1.5k per month."):
        assert without_monthly_fee(text, []) == "Backups."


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


# Every spelling of an amount the detector knows, with the numbers it states.
SPELLINGS = {
    "$900": (900,), "$1,500": (1500,), "$1,500.50": (1500.5,), "$ 1,500": (1500,), "$1 500": (1500,), "$1.5k": (1500,), "$1.5 K": (1500,), "$2 thousand": (2000,),
    "$1,500-2,000": (1500, 2000), "$1,500–2,000": (1500, 2000), "$1.5-2k": (2000,), "$900 to $1,200": (900, 1200), "$900 to 1,200": (900, 1200), "$900 - $1,200": (900, 1200),
    "$900 or $1,200": (900, 1200), "$1,500 plus $200": (1500, 200), "$1,500 USD": (1500,), "USD 1,500": (1500,), "USD 1,500-2,000": (1500, 2000), "US$1,500": (1500,),
    "1,500 USD": (1500,), "1,500 dollars": (1500,), "1 500 dollars": (1500,), "1,500-2,000 dollars": (1500, 2000), "1,500 - 2,000 dollars": (1500, 2000),
    "1,500 to 2,000 US dollars": (1500, 2000), "3-5k dollars": (5000,), "fifteen hundred dollars": (1500,), "two thousand five hundred dollars": (2500,),
    "five to six thousand dollars": (6000,), "$ two thousand": (2000,), "€1.500": (1.5,), "€1,500": (1500,), "1,500 €": (1500,), "£2 million": (2e6,), "CAD 1,500": (1500,),
    "$900 a month": (900,), "$1.2K/month": (1200,), "$150 per hour": (150,), "150/hour": (150,), "100-150 per hour": (100, 150), "$900 flat": (900,),
    "$900 x 12": (900,), "$900 × 12": (900,), "$1,500 net": (1500,), "£1,500 pcm": (1500,), "$900 less 10%": (900,), "$900ish": (900,), "$900+": (900,), "$900 or so": (900,),
    "$1,500 monthly": (1500,), "$1,500 per calendar month": (1500,), "$1,500 through $2,000": (1500, 2000), "$1,500, i.e. $150 an hour": (1500, 150), "$1,500 = 10 hours": (1500,),
    "one and a half thousand dollars": (1500,), "$1500—2000": (1500, 2000), "$1.5M": (1.5e6,)}
BEFORE = ["", "about ", "up to ", "only ", "approx. "]
SHAPES = [
    "The monthly fee of {} covers restores.", "Our fixed price of {} covers all stages.", "The price of {} covers setup.", "A one-time fee of {} covers the move.",
    "The deposit of {} covers the first week.", "The monthly fee ({}) covers restores.", "The monthly fee, {}, covers restores.", "A flat monthly retainer at {} includes patching.",
    "The monthly fee is {} and covers restores.", "The price: {} covers setup.", "The client's monthly fee of {} covers restores.", "The project cost of {} includes training.",
    "Covered by the monthly fee of {}.", "Build the portal for a fixed fee of {}.", "Move the server ({}), then train staff.", "Move the server for {}.", "It costs {}.",
    "Two sites. Billed at {}.", "We charge {} for the move.", "You pay {} for backups and patching.", "The fee of {}, due at kickoff, covers setup.", "Setup fee {} covers the move."]
OF_A_FIGURE = re.compile(r"\d|[$€£]|\b(?:USD|CAD|US|dollars|hundred|thousand|million|k|fifteen|five|six|half|x|net|pcm|less|or so|through|i\.e|calendar)\b|[×=%+]|ish\b|\b\w*(?:feek|\d)|fee-|\(\s*\)", re.IGNORECASE)


@pytest.mark.parametrize("shape", SHAPES)
def test_no_part_of_a_hidden_price_is_left_in_any_spelling(shape):
    for spelling, figures in SPELLINGS.items():
        for before in BEFORE:
            text = shape.format(before + spelling)
            hidden, stale = without_prices(text), without_stale_prices(text, figures)
            assert not OF_A_FIGURE.search(hidden) and not our_amounts(hidden), (text, hidden)
            assert not OF_A_FIGURE.search(stale), (text, stale)
            assert without_prices(hidden) == hidden and without_prices(text, keep_something=True) == (hidden or text)
            if "month" in text:
                for known in (figures, []) if "monthly fee" in shape else (figures,):
                    left = without_monthly_fee(text, known)
                    assert not OF_A_FIGURE.search(left) and "monthly fee" not in left, (text, left)


@pytest.mark.parametrize("shape", ["Discovery ({})", "Discovery, {}", "Build at {}", "Setup fee of {} for the clinic", "Pilot {} for the clinic", "{}", "Pilot, {}, then training", "Monthly fee of {} for backups"])
def test_no_part_of_a_price_is_left_in_a_name(shape):
    for spelling, figures in SPELLINGS.items():
        for before in BEFORE:
            text = shape.format(before + spelling)
            names = [name_without_price(text, "Milestone"), *(name_without_monthly_fee(text, "Milestone", known) for known in ((figures, []) if "Monthly fee" in shape else (figures,) if "month" in text else ()))]
            assert not [name for name in names if not name or OF_A_FIGURE.search(name)], (text, names)


@pytest.mark.parametrize("shape", ["Includes a {} allowance for licences.", "A block of twenty hours, {}, plus travel.", "The vendor's fee of {} stays with you.", "The provider charges {} per site.",
                                   "Your budget of {} is noted.", "Route invoices over {} to the finance lead."])
def test_an_amount_that_is_not_our_price_stays_whole_or_goes_whole(shape):
    for spelling in SPELLINGS:
        text = shape.format(spelling)
        hidden = without_prices(text)
        assert hidden == text or not OF_A_FIGURE.search(hidden), (text, hidden)
        assert without_stale_prices(text, [77]) in (text, hidden, "")


@pytest.mark.parametrize("text", ["Includes a $1,500 allowance for licences.", "The vendor's fee of $50 stays with you.", "The vendor's monthly fee of $50-75 stays with you.",
                                  "Each member pays a monthly fee of $20 to the club.", "Your budget of $1,500 is noted."])
def test_the_amounts_of_others_stay_as_they_are(text):
    assert without_prices(text) == without_stale_prices(text, FEE) == without_monthly_fee(text, FEE) == text


def test_an_amount_of_a_priced_draft_that_is_not_its_price_stays_whole():
    for text in ("Hosting runs for $900 to $1,200 a year at your provider.", "The licence fee of $500-700 covers one year.", "The setup fee of $90 x 12 goes to the registrar."):
        assert without_stale_prices(text, FEE) == text


@pytest.mark.parametrize(("text", "kept"), [
    ("The monthly fee of $1,500-2,000 covers restores.", "The monthly fee covers restores."), ("The price of $4,000 covers setup.", "The price covers setup."),
    ("The deposit of $800, due at kickoff, covers the first week.", "The deposit, due at kickoff, covers the first week."), ("The monthly fee, $1,500, covers restores.", "The monthly fee covers restores."),
    ("The monthly fee of 1,500 covers restores.", "The monthly fee covers restores."), ("The monthly fee of 1,500-2,000 covers restores.", ""),
    ("The monthly fee of $900 to $1,200 covers restores.", ""), ("The monthly fee of $1,500 plus $200 for backup covers restores.", ""), ("You pay $900 for backups and patching.", ""),
    ("We carry over the vendor's fee of $50 for now. The setup fee of $700 covers the move.", "We carry over the vendor's fee of $50 for now. The setup fee covers the move."),
    ("The vendor's fee of $50 is on top of our setup fee of $700 for the move.", "The vendor's fee of $50 is on top of our setup fee for the move.")])
def test_what_a_price_pays_for_stays_and_a_rest_of_it_takes_the_sentence(text, kept):
    assert without_prices(text) == kept


LONG = {  # n makes a text of about 100,000 characters, or 3,000 amounts
    "names before a fee": (20000, lambda n: "flat " * n + "monthly fee $" + "1," * n), "of of": (30000, lambda n: "The monthly fee " + "of " * n + "$900 x"),
    "monthly": (20000, lambda n: "monthly " * n), "by the price": (8000, lambda n: "by the price " * n), "one one": (30000, lambda n: "one " * n), "fixed": (20000, lambda n: "fixed " * n),
    "blanks after a fee": (100000, lambda n: "fee" + " " * n + "x"), "blanks after an amount": (100000, lambda n: "$900" + " " * n + "x"), "amounts": (3000, lambda n: "$1 " * n),
    "fees": (3000, lambda n: "Fee of $900 " * n), "fees and commas": (3000, lambda n: "fee of $900, " * n), "ranges": (3000, lambda n: "$1.5k to " * n), "brackets": (3000, lambda n: "($9)" * n),
    "open brackets": (100000, lambda n: "(" * n), "dashes": (50000, lambda n: "1-" * n), "figures": (50000, lambda n: "1 " * n), "table rows": (12000, lambda n: "| fixed\n" * n),
    "budget of": (12000, lambda n: "budget of " * n), "one word": (100000, lambda n: "a" * n + " $900"), "vendor": (15000, lambda n: "vendor " * n + "$9"), "month": (15000, lambda n: "month " * n + "$900 a month")}


@pytest.mark.parametrize("name", LONG)
def test_the_time_grows_with_the_length_of_the_text_only(name):
    def took(value: str) -> float:
        started = time.process_time()
        for rule in (without_prices, amounts, lambda value: without_stale_prices(value, FEE), lambda value: without_monthly_fee(value, FEE),
                     lambda value: name_without_price(value, "x"), lambda value: name_without_monthly_fee(value, "x", FEE)):
            rule(value)
        return time.process_time() - started

    count, text = LONG[name]
    half, whole = took(text(count // 2)), took(text(count))
    assert whole < 3 * half or whole < .5, (half, whole)  # a pattern that runs over itself takes four times as long
