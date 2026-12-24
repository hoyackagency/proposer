"""A person types the prices of a proposal (17-14 sections 5.2 and 5.3): the app sizes and prices nothing, the documents
show exactly the typed items, and a low and a high for the hours change no price. Canned model answers, no network."""
import json
from decimal import Decimal

import pytest
from sqlmodel import select

import app.services.document_service as docs
import app.services.proposal_writer_service as pws
from app.api.routes.dashboard import _dashboard_totals, dashboard_summary
from app.models import PricingModel
from app.schemas.estimates import HoursRangeUpdate, PriceChoice
from app.schemas.org_settings import EstimationSettings
from app.schemas.pricing import TAndMPricingRequest
from app.services import settings_store
from app.services.commercial import PRICES_NOT_SHOWN, TYPED_PRICES_LINE, draft_hides_prices, draft_types_prices
from app.services.estimates import choice, figures, store
from app.services.export_check.model import ExportBlocked
from app.services.pricing_service import create_t_and_m_pricing
from app.services.quote import ITEMS_ONLY
from app.services.quote_view import read_quote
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
