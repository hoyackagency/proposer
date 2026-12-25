"""Offers (17-11, release 2): a percent off the project, free items and the day the offer ends. Free, a hidden price and a
price of 0 never turn into each other, and the text, the quote, the export check and the frozen version agree."""

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlmodel import select

import app.services.document_service as docs
from app.core.auth import granting_person
from app.models.proposal import Proposal
from app.models.quote import QuoteVersion
from app.schemas.offers import LineOffer, ProposalOffer
from app.schemas.payment_terms import PaymentTerms
from app.schemas.quote import QuoteTerms
from app.services import offers, quote, quote_view
from app.services.export_check import extract
from app.services.export_check.checks import check_quote_total_mismatch, check_total_mismatch
from app.services.export_check.facts import pricing_total
from app.services.export_check.model import ExportFacts
from tests.quote_fixtures import bind_schedule, draft_with, pricing_model, quote_line
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.test_quote_api import quote_api, seed_draft  # noqa: F401
from tests.test_validity import frozen, markdown_of, out  # noqa: F401

END = date(2026, 12, 31)


def model(**over):
    return pricing_model(**{**dict(
        total_budget=10000, total_hours=80, payment_terms=PaymentTerms(type="deposit_monthly", advance_percent=20),
        milestones=[dict(milestone="Discovery", scope="Map", hours=40, estimate=5000),
                    dict(milestone="Build", scope="Build", hours=40, estimate=5000)]), **over})


def example(*, percent="10.00", ends=None, show=True, renewal="renew", **over):
    """The plan's worked example: hourly $10,000, a free audit worth $500, licenses $1,999.99, IT $1,000 a month."""
    proposal = Proposal(client_id=uuid4(), title="Worked example")
    proposal.quote_lines = [
        quote_line(0, "Security audit", "one_time_fee", "one_time", "1", "500.00", proposal_id=proposal.id,
                   offer_json=LineOffer(show_value=show).model_dump_json()),
        quote_line(1, "Licenses", "digital_good", "one_time", "1", "1999.99", proposal_id=proposal.id),
        quote_line(2, "Managed IT", "recurring_service", "monthly", "1", "1000.00", proposal_id=proposal.id)]
    proposal.quote_terms_json = QuoteTerms(term_months=12, renewal=renewal, deposit_basis="recurring_periods",
                                           deposit_period="month").model_dump_json()
    discount = {"value": percent} if percent else None
    if discount or ends:
        proposal.offer_json = ProposalOffer.model_validate({"discount": discount, "ends_on": ends}).model_dump_json()
    return proposal, bind_schedule(draft_with(model(**over)))


def test_the_worked_example_to_the_cent():
    proposal, draft = example()
    regular, reduced = quote.totals(proposal, draft), quote.totals(proposal, draft, offer=True)
    figures = ("labor_total", "one_time_lines", "monthly_recurring", "annual_recurring", "first_year_total",
               "contract_value", "due_at_signing")
    assert [getattr(reduced, f) for f in figures] == [Decimal(x) for x in (
        "9000.00", "1799.99", "1000.00", "12000.00", "22799.99", "22799.99", "3160.00")]
    assert [getattr(regular, f) for f in figures] == [Decimal(x) for x in (
        "10000.00", "2499.99", "1000.00", "12000.00", "24499.99", "24499.99", "3500.00")]
    text = quote.quote_markdown(proposal, draft)
    assert "| Quote Summary | With this offer | Regular price |" in text
    assert "| First-year amount | $22,799.99 | $24,499.99 |" in text and "| Due at signing | $3,160.00 | $3,500.00 |" in text
    assert "| 10% off the project | Services (hours-based) and products and one-time fees | $1,200.00 |" in text
    assert "| Free item | Security audit | $500.00 |" in text and "| Security audit | 1 | $500.00 | Free |" in text
    assert "each project invoice is reduced by 10%" in text and "does not cover recurring services." in text


def test_the_glance_page_says_its_prices_are_before_the_offer():
    proposal, draft = example()
    assert docs._glance_body(proposal, draft, always=True).endswith("Before the offer in Pricing.")
    proposal.offer_json = None  # the free audit still changes the whole price the page states (17-36)
    assert docs._glance_body(proposal, draft, always=True).endswith("Before the offer in Pricing.")
    proposal.quote_lines[0].offer_json = None
    assert "Before the offer" not in docs._glance_body(proposal, draft, always=True)


def test_without_an_offer_nothing_changes():
    proposal, draft = example(percent=None)
    for line in proposal.quote_lines:
        line.offer_json = None
    assert quote.totals(proposal, draft) == quote.totals(proposal, draft, offer=True)
    text, _ = quote.frozen_content(proposal, draft, None)
    assert "offer" not in text and "validity" not in text and "acceptance" not in text
    assert "| Quote Summary | Amount |" in quote.quote_markdown(proposal, draft)


def test_a_free_item_with_a_hidden_value_gives_nothing_away():
    proposal, draft = example(percent=None, show=False)
    text = quote.quote_markdown(proposal, draft)
    assert "| Security audit | 1 | Included | Free |" in text and "500.00" not in text.replace("3,500.00", "")
    assert "| Quote Summary | Amount |" in text and "| Products and one-time fees | $1,999.99 |" in text
    packet = json.dumps(quote_view.review_document(proposal, draft))
    assert "500.0" not in packet.replace("24500", "") and "Do not advise adding, changing or removing it" in packet


def test_a_free_recurring_item_says_what_it_costs_later_and_never_prints_zero():
    proposal, draft = example(percent=None)
    audit, licenses, service = proposal.quote_lines
    audit.offer_json, service.offer_json = None, LineOffer(label="Welcome").model_dump_json()
    text = quote.quote_markdown(proposal, draft)
    assert "| Welcome: free item | Managed IT. Free for the first 12 months, then $1,000.00 a month. | $12,000.00 |" in text
    assert "| Monthly recurring | Free | $1,000.00 |" in text and "| Annual recurring | Free | $12,000.00 |" in text
    assert "$0.00" not in text


def test_an_unmarked_item_at_zero_stays_zero():
    proposal, draft = example(percent=None)
    proposal.quote_lines[0].offer_json, proposal.quote_lines[0].unit_price = None, Decimal("0.00")
    text = quote.quote_markdown(proposal, draft)
    assert "| Security audit | 1 | $0.00 | $0.00 |" in text and "Free" not in text


def test_hidden_prices_keep_the_discount_but_never_print_it():
    proposal, draft = example(prices_hidden=True, total_budget=0)
    text = quote.quote_markdown(proposal, draft)
    assert "% off" not in text and "| Free item | Security audit | $500.00 |" in text and "$0.00" not in text
    assert quote.discount_refusal(proposal, draft)[0] == "offer_not_showable"


@pytest.mark.parametrize("ends, until, words, columns", [
    (END, date(2027, 1, 15), "on or before December 31, 2026. From January 1 until January 15, 2027, the regular prices apply.",
     "| Quote Summary | Through December 31, 2026 | After December 31, 2026 |"),
    (END, END, "This offer and this proposal are valid until December 31, 2026.",
     "| Quote Summary | With this offer | Regular price |"),
    (END, None, "on or before December 31, 2026. After that date, the regular prices apply.",
     "| Quote Summary | Through December 31, 2026 | After December 31, 2026 |"),
    (None, None, "This offer is valid for as long as this proposal.", "| Quote Summary | With this offer | Regular price |"),
])
def test_the_dates(ends, until, words, columns):
    proposal, draft = example(ends=ends)
    if until:
        proposal.validity_mode, proposal.valid_until = "date", until
    text = quote.quote_markdown(proposal, draft)
    assert words in text and columns in text


def test_the_budget_sentence_and_the_total_check(tmp_path):
    proposal, draft = example(client_budget=9500)
    text = docs._render_markdown(proposal, None, [], None, draft, tmp_path)
    assert "With this offer, the project price is $9,000.00, within your stated budget." in text
    facts = ExportFacts(format="md", pricing_total=pricing_total(None, draft), quote_totals=quote.totals(proposal, draft),
                        quote_summary=quote.summary(proposal, draft))
    read = extract.from_markdown(text)
    assert check_quote_total_mismatch(read, facts) == [] and check_total_mismatch(read, facts) == []
    for good, bad in (("| $22,799.99 | $24,499.99 |", "| $22,799.98 | $24,499.99 |"),
                      ("| $22,799.99 | $24,499.99 |", "| $22,799.99 | $24,499.98 |"),
                      ("| Security audit | $500.00 |", "| Security audit | $600.00 |")):
        assert good in text and check_quote_total_mismatch(extract.from_markdown(text.replace(good, bad)), facts)
    assert check_quote_total_mismatch(extract.from_markdown(text.replace("price is $9,000.00", "price is $8,000.00")), facts)


# ---- through the API

LINE = {"name": "Audit", "kind": "one_time_fee", "billing": "one_time", "unit_price": 500, "quantity": 1, "scope_ref": "Audit"}


@pytest.fixture
def priced(out, bound):  # noqa: F811
    """The exportable proposal, hourly $1,600 (its own draft), with one item of $500. Today is December 1, 2026."""
    http, s, proposal = out
    model = bound[3].pricing_model
    model.total_budget, model.timeline_weeks, model.recommended_weekly_hours = 1600, 2, 5
    model.payment_terms = PaymentTerms(type="deposit_monthly", advance_percent=20)
    url = f"/api/v1/proposals/{proposal.id}"
    line = http.post(f"{url}/quote/lines", json=LINE).json()["id"]
    return http, s, proposal, url, line


def test_grant_read_and_remove(priced):
    http, s, proposal, url, line = priced
    assert http.put(f"{url}/quote/offer", json={"ends_on": "2026-12-31"}).status_code == 422  # nothing would end
    for value in ("0", "100", "-5", "12.345", "abc"):
        assert http.put(f"{url}/quote/offer", json={"discount": {"value": value}}).status_code == 422
    assert "in the future" not in http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": "2026-11-30"}).text
    body = http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": "2026-12-31"}).json()
    labor = body["totals"]["labor_total"]
    assert labor > 0 and body["offers"]["project_saving"] == pytest.approx((labor + 500) / 10)
    assert body["offers"]["totals"]["labor_total"] == pytest.approx(labor * 0.9) and body["offers"]["problem"] is None
    body = http.put(f"{url}/quote/lines/{line}/offer", json={"show_value": True}).json()
    assert body["lines"][-1]["offer"]["kind"] == "free" and body["offers"]["project_saving"] == pytest.approx(labor / 10)
    assert http.patch(f"{url}/quote/lines/{line}", json={"optional": True}).status_code == 422
    assert http.patch(url, json={"validity": {"mode": "date", "until": "2026-12-20"}}).status_code == 422  # before the offer ends
    http.delete(f"{url}/quote/offer")
    http.put(f"{url}/quote/offer", json={"ends_on": "2026-12-31"})
    assert http.delete(f"{url}/quote/lines/{line}/offer").json()["offers"]["ends_on"] is None  # nothing is left to end


def test_only_a_person_grants(priced, monkeypatch):
    from app.api.routes import quote as routes

    http, s, proposal, url, line = priced
    monkeypatch.setattr(routes, "granting_person", lambda _principal: (False, None))
    for call in (http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}}), http.delete(f"{url}/quote/offer"),
                 http.put(f"{url}/quote/lines/{line}/offer", json={})):
        assert call.status_code == 403 and call.json()["detail"] == offers.PERSON_ONLY


def test_the_export_agrees_freezes_and_is_refused_after_the_end(priced, monkeypatch):
    http, s, proposal, url, line = priced
    http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": "2026-12-31"})
    http.put(f"{url}/quote/lines/{line}/offer", json={})
    text = markdown_of(s, proposal)
    summary = http.get(f"{url}/quote").json()["offers"]["summary"]
    for row in (summary["header"], *summary["rows"], *summary["offers"]):
        assert text.count("| " + " | ".join(row) + " |") == 2  # Pricing and the Statement of Work
    preview = extract.from_print_html(http.get(f"{url}/documents/preview").text)
    draft = quote_view.bound_latest_draft(s, proposal)
    facts = ExportFacts(format="pdf", quote_totals=quote.totals(proposal, draft), quote_summary=quote.summary(proposal, draft))
    assert check_quote_total_mismatch(preview, facts) == []
    for kind in ("markdown", "docx"):
        report = http.post(f"{url}/documents/check?format={kind}").json()
        assert not [f for f in report["findings"] if f["id"] in ("quote_total_mismatch", "total_mismatch")]
    markdown_of(s, proposal)
    versions = http.get(f"{url}/quote/versions").json()
    assert [v["reason"] for v in versions] == ["export"]  # the same content makes no new version
    frozen_text = s.exec(select(QuoteVersion)).one().content_json
    assert "granted" not in frozen_text and '"offer_totals"' in frozen_text
    frozen(monkeypatch, date(2027, 1, 4))
    refused = http.post(f"{url}/documents/markdown?force=true")
    assert refused.status_code == 409 and refused.json()["code"] == "offer_ended"


def test_offer_may_not_outlive_the_planned_date(priced):
    http, s, proposal, url, line = priced
    http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": "2026-12-31"})
    proposal.validity_mode, proposal.valid_until = "date", date(2026, 12, 20)
    s.add(proposal)
    s.commit()
    refused = http.post(f"{url}/documents/markdown")
    assert refused.status_code == 409 and refused.json()["code"] == "offer_outlives_proposal"


def test_accepted_late_needs_an_answer(priced, monkeypatch):
    http, s, proposal, url, line = priced
    http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": "2026-12-31"})
    markdown_of(s, proposal)
    http.patch(url, json={"status": "sent"})
    frozen(monkeypatch, date(2027, 1, 4))
    refused = http.patch(url, json={"status": "accepted"})
    assert refused.status_code == 409 and refused.json()["code"] == "acceptance_needs_price"
    assert http.get(url).json()["status"] == "sent"
    done = http.patch(url, json={"status": "accepted", "acceptance": {"accepted_on": "2027-01-04", "price": "regular"}}).json()
    assert done["status"] == "accepted" and done["acceptance"]["price"] == "regular"
    text = markdown_of(s, proposal)
    assert "Accepted January 4, 2027 at the regular price." in text and "| Quote Summary | Amount |" in text
    assert "% off the project" not in text and "| Products and one-time fees | $500.00 |" in text
    assert http.put(f"{url}/quote/offer", json={"discount": {"value": "5"}}).status_code == 409
    in_time = http.patch(url, json={"status": "accepted", "acceptance": {"accepted_on": "2026-12-30"}}).json()
    assert in_time["acceptance"]["price"] == "offer"  # they accepted in time; it was recorded later
    text = markdown_of(s, proposal)
    assert "at the offer price." in text and "| Products and one-time fees | $450.00 |" in text
    assert http.patch(url, json={"status": "sent"}).json()["acceptance"] is None


def test_an_offer_changed_after_sending_is_asked_about(priced):
    """The client's copy counts, but a person's later discount never disappears without a question."""
    http, s, proposal, url, line = priced
    http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}})
    markdown_of(s, proposal)
    http.patch(url, json={"status": "sent"})
    http.put(f"{url}/quote/offer", json={"discount": {"value": "25"}})

    def accept(**answer):
        return http.patch(url, json={"status": "accepted", **({"acceptance": answer} if answer else {})})

    def discount():
        return http.get(f"{url}/quote").json()["offers"]["discount"]["value"]

    asked = accept()
    assert asked.status_code == 409 and asked.json() == {"code": "acceptance_offer_changed", "detail": offers.OFFER_CHANGED}
    assert discount() == "25.00" and http.get(url).json()["status"] == "sent"
    assert accept(quote_version=1, current_offer=True).status_code == 422
    now = accept(current_offer=True).json()["acceptance"]
    assert now["quote_version"] is None and now["price"] == "offer" and discount() == "25.00"
    http.patch(url, json={"status": "draft"})
    assert accept(quote_version=1).json()["acceptance"]["quote_version"] == 1 and discount() == "10.00"
    http.patch(url, json={"status": "draft"})
    http.patch(f"{url}/quote/lines/{line}", json={"unit_price": 700})
    refused = accept()
    assert refused.status_code == 409 and refused.json()["code"] == "acceptance_version_differs"


def test_a_version_saved_by_hand_is_not_the_clients_copy_until_it_is_exported(priced):
    http, s, proposal, url, line = priced
    http.post(f"{url}/quote/versions")
    assert http.post(f"{url}/quote/versions", json={"reason": "export"}).status_code == 422
    http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}})
    done = http.patch(url, json={"status": "accepted"}).json()["acceptance"]
    assert done["quote_version"] is None and done["price"] == "offer"
    assert http.get(f"{url}/quote").json()["offers"]["discount"]["value"] == "10.00"
    http.patch(url, json={"status": "draft"})
    http.put(f"{url}/quote/offer", json={"discount": {"value": "20"}})
    saved = http.post(f"{url}/quote/versions").json()
    named = {"status": "accepted", "acceptance": {"quote_version": saved["number"]}}
    assert http.patch(url, json=named).status_code == 422
    markdown_of(s, proposal)  # the same content, now with the client
    assert http.patch(url, json=named).json()["acceptance"]["quote_version"] == saved["number"]


@pytest.fixture
def as_key(monkeypatch):
    """The calls inside this block come from an API key or a connected assistant, the others from a person."""
    from contextlib import contextmanager

    from app.api.routes import proposals, quote as quotes
    from app.services import offers

    @contextmanager
    def block():
        with monkeypatch.context() as patch:
            for routes in (proposals, quotes, offers):
                patch.setattr(routes, "granting_person", lambda _principal: (False, None))
            yield
    return block


def test_after_the_last_day_only_a_person_records_the_acceptance(priced, monkeypatch, as_key):
    http, s, proposal, url, line = priced
    http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": "2026-12-31"})
    markdown_of(s, proposal)
    frozen(monkeypatch, date(2027, 1, 20))
    early = {"status": "accepted", "acceptance": {"accepted_on": "2026-12-30", "price": "offer"}}
    with as_key():
        refused = http.patch(url, json=early)
    assert refused.status_code == 403 and refused.json()["detail"] == offers.PERSON_CHANGES
    assert http.get(url).json()["status"] == "draft"
    assert http.patch(url, json=early).json()["acceptance"]["price"] == "offer"


def test_a_key_cannot_bring_an_older_offer_back(priced, as_key):
    http, s, proposal, url, line = priced
    for percent in ("40", "5"):
        http.put(f"{url}/quote/offer", json={"discount": {"value": percent}})
        markdown_of(s, proposal)
    older = {"status": "accepted", "acceptance": {"quote_version": 1}}
    with as_key():
        assert http.patch(url, json=older).json()["detail"] == offers.PERSON_CHANGES
    http.delete(f"{url}/quote/offer")  # nothing is offered now, but the client's copies still state an offer
    with as_key():
        refused = http.patch(url, json=older)
    assert refused.status_code == 403 and refused.json()["detail"] == offers.PERSON_PICKS
    assert http.get(f"{url}/quote").json()["offers"]["discount"] is None


@pytest.mark.parametrize("held", ["offer", "acceptance", None])
def test_a_key_changes_no_price_status_or_term_under_an_offer_or_an_acceptance(priced, monkeypatch, as_key, held):
    """Each route once. Without an offer and without an acceptance it answers as before (never this 403)."""
    from fastapi import HTTPException

    from app.api.routes import agents

    def stop(*_args, **_kwargs):
        raise HTTPException(409, "No write in this test.")

    monkeypatch.setattr(agents, "_refuse_sync_write", stop)
    monkeypatch.setattr(agents, "_refuse_over_limit", stop)
    http, s, proposal, url, line = priced
    if held == "offer":
        assert http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}}).status_code == 200
    if held == "acceptance":
        assert http.patch(url, json={"status": "accepted", "acceptance": {"accepted_on": "2026-12-01"}}).json()["acceptance"]
    run, item = uuid4(), f"{url}/quote/lines/{line}"
    calls = [("PATCH", url, body) for body in (
        {"proposal_template": "gov", "status": "accepted"}, {"proposal_template": "default"}, {"pricing_method": "t_and_m"},
        {"billing_rate_override": 1}, {"payment_terms": None}, {"support_annual_percent": 1}, {"offering_key": "none"},
        {"campaign_ids_json": "[]"}, {"bidding_methodology": "sfp"}, {"max_block_hours": 8}, {"acceptance": None})]
    calls[0] = calls[0] if held else ("PATCH", url, {"proposal_template": "default", "status": "draft"})
    calls += [
        ("PUT", f"{url}/engine-offer", {"run_id": str(run), "row_id": "a"}), ("DELETE", f"{url}/engine-offer", None),
        ("POST", f"{url}/engine-runs/{run}/adopt", None), ("PUT", f"{url}/planning-documents/settings", {"methodology": "sfp"}),
        ("PUT", f"{url}/estimate/method", {}), ("DELETE", f"{url}/estimate/method", None),
        ("PUT", f"{url}/estimate/range", {}), ("PUT", f"{url}/estimate/prices", {"way": "hourly"}),
        ("POST", f"{url}/pricing/t-and-m", {}), ("POST", f"{url}/pricing/planning", {}),
        ("POST", f"{url}/agents/write-proposal", None), ("POST", f"{url}/agents/write-from-input", {"input_text": "Notes"}),
        ("PATCH", f"{url}/agents/draft", {"pricing": "One dollar."}),
        ("POST", f"{url}/agents/draft/regenerate-section", {"section_key": "pricing"}),
        ("POST", f"{url}/quote/lines", LINE), ("PUT", f"{url}/quote/lines/order", {"line_ids": [line]}),
        ("PATCH", item, {"unit_price": 1}), ("DELETE", item, None), ("PUT", f"{url}/quote/terms", {"term_months": 6}),
        ("POST", f"{url}/quote/apply-offering", None), ("PATCH", url, {"status": "sent"}), ("DELETE", url, None)]
    with as_key():
        for method, path, body in (("PATCH", "agents/draft", {"executive_summary": "New."}), ("PATCH", "shows", {}),
                                   ("POST", "sources/notes", {"text": "A note."})):
            assert http.request(method, f"{url}/{path}", json=body).status_code != 403, path
        assert http.patch(url, json={"title": "Renamed"}).status_code == http.get(f"{url}/quote").status_code == 200
        for method, path, body in calls:
            answer = http.request(method, path, json=body)
            if held:
                assert (answer.status_code, answer.json()["detail"]) == (403, offers.PERSON_CHANGES), (method, path, body)
            else:
                assert answer.status_code != 403, (method, path, body)
    assert (http.get(url).status_code == 200) is bool(held)


def test_a_key_makes_no_client_copy_of_a_proposal_with_an_offer(priced, as_key):
    http, s, proposal, url, line = priced
    with as_key():
        assert http.post(f"{url}/documents/markdown").status_code != 403
    assert http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}}).status_code == 200
    with as_key():
        for kind in ("pdf", "docx", "markdown"):
            answer = http.post(f"{url}/documents/{kind}", params={"force": "true"})
            assert (answer.status_code, answer.json()["detail"]) == (403, offers.PERSON_EXPORTS)
    assert http.post(f"{url}/documents/markdown").status_code != 403


def test_a_key_changes_items_and_terms_only_without_an_offer(priced, as_key):
    http, s, proposal, url, line = priced
    item, terms = f"{url}/quote/lines/{line}", {"term_months": 6}
    with as_key():
        assert http.patch(item, json={"quantity": 2}).status_code == 200
        assert http.put(f"{url}/quote/terms", json=terms).status_code == 200
    http.put(f"{item}/offer", json={})
    with as_key():
        for call in (http.patch(item, json={"unit_price": 50000}), http.delete(item), http.put(f"{url}/quote/terms", json=terms),
                     http.post(f"{url}/quote/lines", json=LINE)):
            assert call.status_code == 403 and call.json()["detail"] == offers.PERSON_CHANGES
    assert http.patch(item, json={"unit_price": 600}).status_code == 200


def test_a_key_cannot_change_a_recorded_acceptance(priced, monkeypatch, as_key):
    http, s, proposal, url, line = priced
    http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": "2026-12-31"})
    markdown_of(s, proposal)
    frozen(monkeypatch, date(2027, 1, 4))
    at_offer = {"accepted_on": "2027-01-04", "price": "offer"}
    http.patch(url, json={"status": "accepted", "acceptance": at_offer})
    regular = {"status": "accepted", "acceptance": {**at_offer, "price": "regular"}}
    with as_key():
        for change in (regular, {"status": "sent"}):
            refused = http.patch(url, json=change)
            assert refused.status_code == 403 and refused.json()["detail"] == offers.PERSON_CHANGES
        assert http.patch(url, json={"title": "Renamed"}).status_code == 200
    kept = http.get(url).json()
    assert kept["status"] == "accepted" and kept["acceptance"]["price"] == "offer"
    assert http.patch(url, json=regular).json()["acceptance"]["price"] == "regular"
    rows = s.exec(select(QuoteVersion).where(QuoteVersion.proposal_id == proposal.id).order_by(QuoteVersion.number)).all()
    assert [json.loads(row.content_json).get("acceptance") for row in rows][-2:] == [at_offer, {**at_offer, "price": "regular"}]


def test_refused_on_upwork_and_writer_hears_one_line(priced):
    http, s, proposal, url, line = priced
    assert not any("offer" in x for x in quote.writer_fact_lines(proposal))
    http.put(f"{url}/quote/lines/{line}/offer", json={})
    s.refresh(proposal)
    assert quote.writer_fact_lines(proposal)[-1] == quote.WRITER_OFFER_RULE
    proposal.upwork_safe = True
    s.add(proposal)
    s.commit()
    refused = http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}})
    assert refused.status_code == 422 and "Upwork" in refused.json()["detail"]


def test_an_engine_price_is_the_total_the_discount_starts_from(offered):  # noqa: F811
    """Its hourly total, its invoices and the project price in the quote are one figure, so a percent holds there too."""
    s, proposal, run, tmp_path = offered
    row = next(r for r in run.outputs["client"]["menu"] if r["row_id"] == "R2@30")
    proposal.offer_json = ProposalOffer.model_validate({"discount": {"value": "10"}}).model_dump_json()
    s.add(proposal)
    s.commit()
    draft = quote_view.bound_latest_draft(s, proposal)
    fee = Decimal(str(row["fee"]))
    assert quote.totals(proposal, draft).labor_total == fee
    invoices = sum(Decimal(str(i.amount)) for i in draft.engagement["schedule"].invoices)
    assert abs(invoices - fee) <= Decimal("0.01")
    assert quote.totals(proposal, draft, offer=True).labor_total == (fee * 9 / 10).quantize(Decimal("0.01"))
    assert offers.offer_problem(s, proposal, draft) is None


def test_a_last_day_that_is_not_over_somewhere_is_not_late(priced, monkeypatch):
    """With no time zone set the server's day can be the next one while it is still the last evening for the client."""
    http, s, proposal, url, line = priced
    http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": "2026-12-31"})
    monkeypatch.setattr(offers, "workspace_today", lambda *_: date(2027, 1, 1))
    monkeypatch.setattr(offers, "earliest_open_day", lambda *_: END)
    done = http.patch(url, json={"status": "accepted"}).json()
    assert done["acceptance"]["price"] == "offer" and done["acceptance"]["accepted_on"] == "2026-12-31"


@pytest.mark.parametrize("principal, wanted", [
    (None, (True, "Sign-in is off")),
    (SimpleNamespace(via="user", person=SimpleNamespace(display_name="Dana Lee")), (True, "Dana Lee")),
    (SimpleNamespace(via="api_key", person=SimpleNamespace(display_name="Dana Lee")), (False, None)),
    (SimpleNamespace(via="user", person=None), (False, None)),
])
def test_a_key_made_by_a_person_is_not_that_person(principal, wanted):
    assert granting_person(principal) == wanted


def test_a_room_file_from_before_the_offer_is_written_again_once(priced):
    """The Sales Room shows a saved file beside the page: both must state the same amounts."""
    from app.services import document_service, sales_funnel
    from app.services.document_storage import resolve

    http, s, proposal, url, line = priced

    def stale(document):
        return sales_funnel._states_another_offer(s, resolve(document.storage_key, proposal).read_text(encoding="utf-8"), document, proposal)

    def export():
        document = document_service.generate_markdown(s, proposal.id)
        s.refresh(proposal)
        return document

    before = export()
    assert not stale(before)
    http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}})
    s.refresh(proposal)
    assert stale(before)
    with_offer = export()
    assert not stale(with_offer)
    http.put(f"{url}/quote/offer", json={"discount": {"value": "20"}})
    s.refresh(proposal)
    assert stale(with_offer) and not stale(export())
