"""A person types the prices of a proposal (17-14 sections 5.2 and 5.3): the app sizes and prices nothing, the documents
show exactly the typed items, and a low and a high for the hours change no price. Canned model answers, no network."""
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlmodel import delete, select

import app.services.document_service as docs
import app.services.proposal_writer_service as pws
from app.api.routes.dashboard import _dashboard_totals, dashboard_summary
from app.core import auth
from app.models import Campaign, PricingModel
from app.models.quote import OfferingItem, QuoteVersion
from app.schemas.estimates import HoursRangeUpdate, PriceChoice
from app.schemas.offers import LineOfferWrite, ProposalOfferWrite
from app.schemas.org_settings import EstimationSettings
from app.schemas.payment_terms import PaymentTerms
from app.schemas.pricing import TAndMPricingRequest
from app.services import catalog, offers, price_items, settings_store
from app.services.adversarial.packet import build_packet
from app.services.commercial import PRICES_NOT_SHOWN, TYPED_PRICES_LINE, BillingRateMissing, draft_hides_prices, draft_types_prices, workspace_today
from app.services.estimates import choice, figures, listed, store
from app.services.export_check.model import ExportBlocked
from app.services.pricing_service import create_t_and_m_pricing
from app.services.quote import ITEMS_ONLY
from app.services.quote_view import bound_latest_draft, read_quote
from tests.quote_fixtures import quote_line
from tests.settings_fixtures import ACME, HOYACK_SETTINGS, http, make_proposal, owner_client, signed_in  # noqa: F401
from tests.test_prices_hidden_documents import exported, items
from tests.test_prices_hidden_writer import regenerate, workspace, write, writer  # noqa: F401


@pytest.fixture
def types(monkeypatch):
    """types(True) is a workspace that chose "I type the prices"."""
    def choose(on: bool):
        settings = HOYACK_SETTINGS.model_copy(update={"estimation": EstimationSettings(default="typed" if on else None)})
        monkeypatch.setattr(settings_store, "get_org_settings", lambda *a, **k: settings)
    return choose


@pytest.fixture
def job(writer, tmp_path, monkeypatch, types, workspace):  # noqa: F811
    session, proposal, prompts, _ = writer
    monkeypatch.setattr(docs.get_settings(), "storage_bucket", "")
    monkeypatch.setattr(docs.get_settings(), "generated_documents_dir", str(tmp_path / "files"))
    proposal.msa_template = "none"
    session.commit()
    workspace(150)  # a rate is there and must not be used
    types(True)
    return session, proposal, prompts, tmp_path / "files"


def assert_typed(draft, session, proposal):
    model = draft.pricing_model
    assert draft_types_prices(draft) and draft_hides_prices(draft)
    assert (model.total_hours, model.billing_rate, model.total_budget, model.weekly_burn, model.monthly_fee) == (0, 0, 0, 0, None)
    assert model.milestones == []
    assert TYPED_PRICES_LINE in draft.pricing and PRICES_NOT_SHOWN not in draft.pricing
    assert "$" not in draft.pricing and "hours" not in draft.pricing.lower()
    saved = store.newest_price(session, proposal.id)
    assert (saved.model_type, saved.total_project_budget, saved.hourly_rate) == ("typed_prices", 0, 0)


# Writing


def test_a_write_sizes_and_prices_nothing(job):
    session, proposal, prompts, _ = job
    assert_typed(write(session, proposal), session, proposal)
    assert "pricing" not in prompts and "$150" not in prompts["writer"] and "Billing rate" not in prompts["writer"]


def test_an_older_estimate_reaches_neither_the_writer_nor_the_text(job):
    session, proposal, prompts, _ = job
    create_t_and_m_pricing(session, proposal.id, TAndMPricingRequest(hourly_rate=150, estimated_hours=6123.5))
    draft = write(session, proposal)
    assert_typed(draft, session, proposal)
    assert "6123.5" not in prompts["writer"] and "918,525" not in json.dumps(draft.model_dump(mode="json"))


def test_pricing_and_another_section_written_again_stay_typed(job):
    session, proposal, prompts, _ = job
    write(session, proposal)
    prompts.clear()
    assert_typed(regenerate(session, proposal, "pricing"), session, proposal)
    assert prompts == {}  # by code, no model
    assert_typed(regenerate(session, proposal, "issues_you_face"), session, proposal)


def test_the_draft_the_app_writes_without_a_model_has_no_price_either(job, monkeypatch):
    session, proposal, _, _ = job

    def fails(*a, **k):
        raise RuntimeError("no model")

    monkeypatch.setattr(pws.llm_tasks, "run_sequence", fails)
    run = pws.run_proposal_writer(session, proposal.id, pws.ProposalWriterRequest(force_llm=False))
    assert_typed(pws.ProposalDraft.model_validate_json(run.output_json), session, proposal)


def test_without_the_choice_a_proposal_is_priced_by_the_hour_as_before(job, types):
    session, proposal, prompts, _ = job
    types(False)
    draft = write(session, proposal)
    assert not draft_types_prices(draft) and draft.pricing_model.total_budget == 6000 and "pricing" in prompts


def test_a_proposals_own_rate_wins_over_the_workspace(job):
    session, proposal, _, _ = job
    proposal.billing_rate_override = 200
    session.commit()
    assert write(session, proposal).pricing_model.total_budget == 8000
    proposal.billing_rate_override = 0
    session.commit()
    hidden = write(session, proposal)
    assert draft_hides_prices(hidden) and not draft_types_prices(hidden) and PRICES_NOT_SHOWN in hidden.pricing


def test_a_formal_bid_a_marketplace_and_an_engine_offer_are_never_typed(job):
    session, proposal, _, _ = job
    for name, value in (("proposal_template", "gov"), ("upwork_safe", True), ("engine_offer_json", "{}")):
        before = getattr(proposal, name)
        setattr(proposal, name, value)
        assert store.typed_at(proposal, session) is None, name
        setattr(proposal, name, before)
    assert store.typed_at(proposal, session) == "workspace"


# The documents


def test_the_documents_show_exactly_the_typed_items(job):
    session, proposal, _, out = job
    lines = items(proposal)
    session.commit()
    write(session, proposal)
    session.add_all(lines)  # $500 a month, a free workshop, a $1,000 firewall; 25% of one-time items first
    session.commit()
    session.refresh(proposal)
    for text in exported(session, proposal, out).values():
        assert "$500.00" in text and "$1,000.00" in text and TYPED_PRICES_LINE in text
        assert "$250.00" in text  # the deposit
        assert ITEMS_ONLY not in text and PRICES_NOT_SHOWN not in text and "$150" not in text
    quote = read_quote(session, proposal)
    assert quote.prices_typed and quote.totals.contract_value == 7000 and quote.totals.due_at_signing == 250


def test_an_offer_on_typed_prices_says_the_same_everywhere(job):
    """Typed, free, hidden and no price stay different things: $1,000 less 10%, an item for free, one whose worth the client
    is not told, and one typed at $0."""
    session, proposal, _, out = job
    lines = items(proposal)
    visit = quote_line(9, "Site visit", "service", "one_time", "1", "333", proposal_id=proposal.id)
    training = quote_line(10, "Training", "service", "one_time", "1", "700", proposal_id=proposal.id)
    session.add_all([*lines, visit, training])
    write(session, proposal)
    run = pws._latest_writer_run(session, proposal.id)
    session.refresh(proposal)
    draft = bound_latest_draft(session, proposal)
    ends = workspace_today(session, proposal) + timedelta(days=5)
    offers.set_line_offer(session, proposal, draft, visit, LineOfferWrite(show_value=False), "Dana Lee")
    offers.set_line_offer(session, proposal, draft, training, LineOfferWrite(show_value=True), "Dana Lee")
    offers.set_project_offer(session, proposal, draft, ProposalOfferWrite(discount={"value": "10"}, ends_on=ends), "Dana Lee")

    def say(text):
        content = json.loads(run.output_json)
        run.output_json = json.dumps({**content, "solutions_that_define_success": text})
        session.add(run)
        session.commit()
        record = docs.generate_markdown(session, proposal.id, force=True, output_dir=out)
        return [f["message"] for f in json.loads(record.check_report_json)["findings"] if f["id"] == "typed_amount_stated"]

    assert say("With the offer the one-time fees are $900.00 in place of $1,700.00, and you save $100.00.") == []
    assert len(say("The site visit is worth $333.")) == 1
    assert say("We set up the firewall.") == []
    for text in exported(session, proposal, out).values():
        assert all(amount in text for amount in ("$900.00", "$1,700.00", "$100.00", "$700.00")) and "$333" not in text
        assert TYPED_PRICES_LINE in text and PRICES_NOT_SHOWN not in text
    quote = read_quote(session, proposal)
    assert quote.prices_typed and quote.offers.problem is None and quote.offers.project_saving == 100
    assert (quote.totals.one_time_total, quote.offers.totals.one_time_total) == (1700, 900)
    copy = session.exec(select(QuoteVersion).order_by(QuoteVersion.number.desc())).first()
    frozen = json.loads(copy.content_json)
    assert frozen["prices_typed"] and [float(frozen[side]["contract_value"]) for side in ("totals", "offer_totals")] == [7700, 6900]


def test_a_deposit_in_percent_is_not_lost_with_the_usual_terms(job):
    session, proposal, _, _ = job
    lines = items(proposal)
    session.commit()
    write(session, proposal)
    proposal.quote_terms_json = None  # the workspace's terms: a deposit on the hours only
    session.add_all(lines)
    session.commit()
    session.refresh(proposal)
    assert read_quote(session, proposal).totals.due_at_signing == 250


@pytest.mark.parametrize("method, days", [("t_and_m", ""), ("fixed_price", " Invoices are due within 30 days."), ("subscription", "")])
def test_the_usual_terms_speak_of_no_time_and_a_persons_own_terms_stay(job, method, days):
    session, proposal, _, out = job
    draft = write(session, proposal, pricing_method=method)
    said = "20% of any products and one-time fees up front as a deposit."
    assert draft.pricing.startswith(f"{TYPED_PRICES_LINE}\n\nPayment terms: ") and draft.pricing.endswith(said + days)
    lines = items(proposal)
    proposal.quote_terms_json = proposal.payment_terms_json = None
    session.add_all(lines)
    session.commit()
    session.refresh(proposal)
    assert read_quote(session, proposal).totals.due_at_signing == 200
    for text in exported(session, proposal, out).values():
        assert said in text and "time accrued" not in text and "project budget" not in text

    proposal.payment_terms_json = PaymentTerms(type="substantial_completion", advance_percent=10, net_days=45).model_dump_json()
    session.commit()
    assert "payment due 45 days after substantial completion" in write(session, proposal, pricing_method=method).pricing


def test_no_price_stops_the_export_and_cannot_be_passed_over(job):
    session, proposal, _, out = job
    write(session, proposal)
    for force in (False, True):
        with pytest.raises(ExportBlocked) as stopped:
            docs.generate_markdown(session, proposal.id, force=force, output_dir=out)
        assert "Add a price, or choose to hide prices." in str([f.message for f in stopped.value.report.blocking])


@pytest.mark.parametrize("text, found", [
    ("The build costs $4,000 in all.", "$4,000"), ("The firewall costs $1,000.", None), ("You said that you have $9,500 for this.", None)])
def test_an_amount_nobody_typed_stops_the_export(job, text, found):
    session, proposal, _, out = job
    proposal.notes = "We have $9,500 for this."
    run = pws.run_proposal_writer(session, proposal.id, pws.ProposalWriterRequest(force_llm=True))
    draft = json.loads(run.output_json)
    draft["solutions_that_define_success"] = text
    run.output_json = json.dumps(draft)
    session.add_all([run, *items(proposal)])
    session.commit()
    session.refresh(proposal)
    record = docs.generate_markdown(session, proposal.id, force=True, output_dir=out)
    report = json.loads(record.check_report_json)
    assert [f["message"] for f in report["findings"] if f["id"] == "typed_amount_stated"] == ([] if found is None else [
        f"The text says {found}. You did not type that price. Change the text, or add the price as an item."])


def test_the_lists_count_the_typed_items(job):
    session, proposal, _, _ = job
    write(session, proposal)
    session.add_all(items(proposal))
    session.commit()
    store.add(session, proposal, mode="typed", ranges=None)
    session.commit()
    assert dashboard_summary(session)["recent_proposals"][0]["value"] == 7000
    totals = _dashboard_totals(session)["totals"]
    assert 7000 in totals.values()


# The choice for one proposal


def test_choosing_to_type_changes_the_draft_at_once_and_by_the_hour_with_the_next_pricing(job, types):
    session, proposal, prompts, _ = job
    types(False)
    write(session, proposal)
    assert choice.read(session, proposal).way == "hourly"
    prompts.clear()
    read = choice.choose(session, proposal, PriceChoice(way="typed"))
    assert (read.way, read.level, read.rate, read.regenerate) == ("typed", "proposal", None, False) and prompts == {}
    assert_typed(docs.latest_proposal_draft(session, proposal.id), session, proposal)

    read = choice.choose(session, proposal, PriceChoice(way="hourly", rate=180))
    assert (read.way, read.level, read.rate, read.regenerate) == ("hourly", "proposal", 180, True)
    assert regenerate(session, proposal, "pricing").pricing_model.total_budget == 7200

    read = choice.choose(session, proposal, PriceChoice(way="hidden"))
    assert (read.way, read.rate, read.regenerate) == ("hidden", None, True)
    assert proposal.billing_rate_override == 0


def test_by_the_hour_needs_a_rate_and_says_nothing_was_chosen_without_one(job, types, workspace):  # noqa: F811
    session, proposal, _, _ = job
    types(False)
    workspace(None)
    assert choice.read(session, proposal).way is None
    with pytest.raises(choice.Refused, match="Enter an hourly rate above 0"):
        choice.choose(session, proposal, PriceChoice(way="hourly"))
    assert choice.read(session, proposal).way is None and store.newest(session, proposal.id) == {}


def test_the_routes_save_the_choice_and_refuse_a_bad_one(owner_client, db_session):  # noqa: F811
    proposal = make_proposal(db_session, ACME)
    url = f"/api/v1/proposals/{proposal.id}/estimate"
    saved = owner_client.put(f"{url}/prices", json={"way": "typed"})
    assert saved.status_code == 200 and saved.json()["way"] == "typed", saved.text
    assert owner_client.get(url).json()["level"] == "proposal"
    assert owner_client.put(f"{url}/prices", json={"way": "typed", "rate": 5}).status_code == 422
    refused = owner_client.put(f"{url}/range", json={"kind": "whole", "rows": [{"key": "whole", "low": 1, "high": 2}]})
    assert refused.status_code == 422 and "no hours" in refused.text


# A low and a high


@pytest.fixture
def hourly(job, types):
    session, proposal, *_ = job
    types(False)
    write(session, proposal)  # two milestones, 24 and 16 hours
    return session, proposal


def rows(**pairs):
    return [{"key": key, "low": low, "high": high} for key, (low, high) in pairs.items()]


def test_a_low_and_a_high_are_saved_and_change_no_price(hourly):
    session, proposal = hourly
    before = store.newest_price(session, proposal.id).id
    read = choice.save_range(session, proposal, HoursRangeUpdate(kind="each", rows=rows(m1=(20, 30), m2=(12, 28))))
    assert (read.way, read.hours.kind, read.hours.warning) == ("hourly", "each", None)
    assert [(row.key, row.low, row.high) for row in read.hours.rows] == [("m1", 20, 30), ("m2", 12, 28)]
    assert store.newest_price(session, proposal.id).id == before
    assert store.newest(session, proposal.id)["mode"] is None  # nobody chose how to price
    drawn = figures.own_range(session, proposal)
    assert (drawn["basis"], drawn["unit"]) == ("each", "milestone")
    assert [(s["low"], s["likely"], s["high"]) for s in drawn["steps"]] == [("20", "24", "30"), ("32", "40", "58")]


def test_the_cone_reads_the_typed_low_and_high(hourly):
    from app.services.charts import ranges

    session, proposal = hourly
    assert ranges.own(session, proposal) is None
    choice.save_range(session, proposal, HoursRangeUpdate(kind="each", rows=rows(m1=(20, 30), m2=(12, 28))))
    assert ranges.own(session, proposal) == figures.own_range(session, proposal) != None  # noqa: E711


def test_one_range_for_the_whole_job_is_spread_by_the_expected_hours(hourly):
    session, proposal = hourly
    choice.save_range(session, proposal, HoursRangeUpdate(kind="whole", rows=rows(whole=(30, 60))))
    drawn = figures.own_range(session, proposal)
    assert [(s["low"], s["likely"], s["high"]) for s in drawn["steps"]] == [("18", "24", "36"), ("30", "40", "60")]
    cleared = choice.save_range(session, proposal, HoursRangeUpdate(kind="whole", rows=[]))
    assert cleared.hours.kind is None and figures.own_range(session, proposal) is None


@pytest.mark.parametrize("pair, words", [((41, 60), "the low is above the expected 40.0 hours"), ((30, 39), "the high is below the expected 40.0 hours")])
def test_a_range_on_the_wrong_side_of_the_expected_hours_is_refused(hourly, pair, words):
    session, proposal = hourly
    with pytest.raises(choice.Refused, match=words):
        choice.save_range(session, proposal, HoursRangeUpdate(kind="whole", rows=rows(whole=pair)))


def test_changed_hours_ask_again_and_a_choice_keeps_the_range(hourly):
    session, proposal = hourly
    choice.save_range(session, proposal, HoursRangeUpdate(kind="whole", rows=rows(whole=(30, 60))))
    assert choice.choose(session, proposal, PriceChoice(way="hourly", rate=180)).hours.kind == "whole"
    row = store.newest(session, proposal.id)["ranges"]
    row["rows"]["whole"]["expected"] = "44"
    store.add(session, proposal, mode=None, ranges=row)
    session.commit()
    read = choice.read(session, proposal)
    assert read.hours.hours_changed and read.hours.kind is None and figures.own_range(session, proposal) is None


def test_a_price_above_the_high_is_said():
    work = figures.Work("part", (figures.Part("a", "A", Decimal(100)),), (), Decimal(118))
    assert figures.high_total({"rows": {"a": {"high": "110"}}}) < work.priced


def test_the_answer_rows_are_no_prices(hourly):
    session, proposal = hourly
    choice.save_range(session, proposal, HoursRangeUpdate(kind="whole", rows=rows(whole=(30, 60))))
    found = session.exec(store.prices(select(PricingModel))).all()
    assert found and all(row.model_type != store.MODEL_TYPE for row in found)
    assert dashboard_summary(session)["recent_proposals"][0]["value"] == 6000


# Setup, the services and the sales room


def test_a_services_listed_prices_become_quote_items_where_prices_are_typed(job, types):
    session, proposal, _, _ = job
    rows = [{"milestone": "Backup watch", "estimate": 180, "notes": "$180 per month"}, {"milestone": "Laptop setup", "estimate": 95},
            {"milestone": "Help desk", "estimate": 25, "notes": "$25 per user per month"}, {"milestone": "Nothing yet", "estimate": 0},
            {"milestone": "Audit", "estimate": 300, "notes": "from $300"}, {"milestone": "Abroad", "estimate": 500, "notes": "\u20ac500"},
            {"milestone": "On-site", "estimate": 95, "notes": "$95 per hour"}]
    offering = Campaign(name="Network care", kind="offering", offering_key="network_care", organization_id=proposal.organization_id,
                        default_pricing_table_json=json.dumps(rows))
    session.add(offering)
    session.commit()
    for _ in range(2):  # a second time adds nothing
        catalog.apply_offering_items(session, proposal, offering)
        session.commit()
    session.refresh(proposal)
    assert [(line.name, line.unit_price, line.billing, line.unit) for line in proposal.quote_lines] == [
        ("Backup watch", 180, "monthly", "each"), ("Laptop setup", 95, "one_time", "each"), ("Help desk", 25, "monthly", "user")]
    prices, _ = price_items.offered(rows, offering.name)
    price_items.put(session, offering, prices)  # a yes: now they are items, and still come once
    another = make_proposal(session, proposal.organization_id)
    for this, count in ((proposal, 0), (another, 3), (another, 0)):
        lines = catalog.apply_offering_items(session, this, offering)
        session.commit()
        assert len(lines) == count and all(line.item_id for line in lines)
    price_items.refuse(session, offering)
    session.exec(delete(OfferingItem))
    assert catalog.apply_offering_items(session, make_proposal(session, proposal.organization_id), offering) == []
    offering.thunderstaff_defaults_json = "{}"
    types(False)
    other = make_proposal(session, proposal.organization_id)
    assert catalog.apply_offering_items(session, other, offering) == []  # by the hour they go on guiding the writer


@pytest.mark.parametrize("notes, billing", [
    ("Fixed price $4,000, delivered in 2 months", None), ("Two visits in the first month", None), ("$900 per year, billed monthly", None),
    ("$2,500, includes 1 year of email support", None), ("$1,200 every 6 months", None), ("$1,200, monthly report included", None),
    ("$500 setup, $50 per month", None), ("$25/user/month", "monthly"), ("$99, billed monthly", "monthly"), ("Monthly fee: $99", "monthly"),
    ("per month", "monthly"), ("$300 a quarter", "quarterly"), ("$900 yearly", "annual"), ("$4,000 flat", "one_time")])
def test_a_price_is_due_each_month_only_where_the_words_of_the_price_say_so(notes, billing):
    assert listed._billing(notes) == billing


def test_setup_asks_for_no_rate_where_prices_are_typed(owner_client, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(auth, "organization_kind", lambda _: "client")

    def rate_missing():
        steps = owner_client.get("/api/v1/setup/status").json()["steps"]
        return "Hourly rate" in next(step for step in steps if step["id"] == "services")["missing"]

    row = settings_store.ensure_org_row(db_session, ACME)
    row.settings = {**row.settings, "commercial": {**row.settings["commercial"], "default_billing_rate": None}}
    db_session.commit()
    assert rate_missing()
    version = owner_client.get("/api/v1/settings").json()["version"]
    saved = owner_client.patch("/api/v1/settings/estimation", json={"default": "typed"}, headers={"If-Match": str(version)})
    assert saved.status_code == 200, saved.text
    assert not rate_missing()
    made = owner_client.post("/api/v1/offerings", json={"name": "Help desk", "profile": {"key": "help_desk"}})
    assert made.status_code == 201 and made.json()["default_billing_rate"] == 0, made.text  # never the built-in 125


def test_a_service_that_is_switched_off_reaches_no_writer(job):
    session, proposal, prompts, _ = job
    for name, active in (("Live care", True), ("Old care", False)):
        session.add(Campaign(name=name, kind="offering", offering_key=name.lower().replace(" ", "_"), is_active=active,
                             organization_id=proposal.organization_id, description=f"{name} text"))
    session.commit()
    ids = [str(row.id) for row in session.exec(select(Campaign).where(Campaign.kind == "offering", Campaign.name.in_(["Live care", "Old care"])))]
    proposal.campaign_ids_json = json.dumps(ids)
    session.commit()
    write(session, proposal)
    assert "Live care" in prompts["writer"] and "Old care" not in prompts["writer"]


def test_a_marketplace_bid_without_a_rate_says_what_it_needs(job, workspace):  # noqa: F811
    session, proposal, _, _ = job
    workspace(None)
    proposal.upwork_safe = True
    session.commit()
    with pytest.raises(BillingRateMissing, match="This marketplace needs an hourly rate"):
        write(session, proposal)


def test_the_review_is_told_that_the_firm_set_the_prices(job):
    session, proposal, _, _ = job
    write(session, proposal)
    raw = json.loads(pws._latest_writer_run(session, proposal.id).output_json)
    policy = json.dumps(build_packet(session, proposal, raw, "rev")["source_policy"])
    assert "The firm set these prices itself" in policy and "chosen not to show prices" not in policy


# Going back


def _pricing(session, proposal):
    draft = bound_latest_draft(session, proposal)
    model = draft.pricing_model
    return [(m.milestone, m.hours, m.estimate) for m in model.milestones], model.total_budget, model.billing_rate, draft.pricing


def test_typed_and_back_keeps_the_hours_and_the_milestones_and_asks_no_model(job, types, workspace):  # noqa: F811
    session, proposal, prompts, _ = job
    types(False)
    write(session, proposal)
    before = _pricing(session, proposal)
    assert before[0]
    choice.choose(session, proposal, PriceChoice(way="typed"))
    assert_typed(bound_latest_draft(session, proposal), session, proposal)
    prompts.clear()
    now = choice.choose(session, proposal, PriceChoice(way="workspace"))
    assert _pricing(session, proposal) == before and not prompts
    assert (now.way, now.regenerate, now.own, now.workspace_way) == ("hourly", False, False, "hourly")
    choice.choose(session, proposal, PriceChoice(way="typed"))
    assert choice.choose(session, proposal, PriceChoice(way="hourly", rate=200)).regenerate  # another rate: Regenerate Pricing
    assert draft_types_prices(bound_latest_draft(session, proposal))


def test_a_proposal_with_its_own_answer_goes_back_to_a_workspace_that_types_its_prices(job, workspace):  # noqa: F811
    session, proposal, _, _ = job
    write(session, proposal)
    workspace(None)  # no rate anywhere: by the hour would ask for one
    choice.choose(session, proposal, PriceChoice(way="hourly", rate=120))
    regenerate(session, proposal, "pricing")
    assert not draft_types_prices(bound_latest_draft(session, proposal))
    now = choice.read(session, proposal)
    assert (now.way, now.level, now.own, now.workspace_way) == ("hourly", "proposal", True, "typed")
    now = choice.choose(session, proposal, PriceChoice(way="workspace"))
    assert (now.way, now.level, now.own, now.regenerate) == ("typed", "workspace", False, False)
    assert proposal.billing_rate_override is None
    assert_typed(bound_latest_draft(session, proposal), session, proposal)


def test_there_is_no_way_back_to_a_workspace_without_a_rate(job, types, workspace):  # noqa: F811
    session, proposal, _, _ = job
    types(False)
    workspace(None)
    choice.choose(session, proposal, PriceChoice(way="hourly", rate=120))
    with pytest.raises(choice.Refused, match="no hourly rate to go back to"):
        choice.choose(session, proposal, PriceChoice(way="workspace"))
    session.refresh(proposal)
    assert proposal.billing_rate_override == 120
