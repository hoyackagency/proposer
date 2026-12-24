"""The review of a draft that hides its prices: what the reviewers and the auditor read, and which amounts the one
revision may use. Hidden is the draft's own marker; work with no price, or a price of 0, is not hidden."""
import json
from types import SimpleNamespace

import pytest
from sqlmodel import select

from app.models import AgentRun, Campaign, Client, PricingModel
from app.models.quote import QuoteLine
from app.schemas.adversarial import MasterRevision, RevisionEdit
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services.adversarial import revision
from app.services.adversarial.packet import PRICES_HIDDEN_NOTE, build_packet, with_stated_pace
from app.services.commercial import PRICES_NOT_SHOWN
from tests.quote_fixtures import all_keys
from tests.settings_fixtures import HOYACK_SETTINGS
from tests.test_adversarial import _prepared, verdicts
from tests.test_engagement_binding import MODEL, STANDARD, standard_bound  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401

# Fractions, so that no random id or timestamp in the packet can hold one of them.
SAVED_PRICES = ("36000.5", "777.25", "888.25", "999.25", "55000.5", "4321.5")


def _raw(*, hidden: bool = True, **fields) -> dict:
    """STANDARD at a rate of 0: hours kept, no money. The client's budget and a stored monthly ceiling stay on the draft."""
    model = MODEL.model_copy(update={
        "billing_rate": 0, "weekly_burn": 0, "total_budget": 0, "total_hours": 120, "client_budget": 55000,
        "milestones": [m.model_copy(update={"estimate": 0, "hours": 40}) for m in MODEL.milestones],
        "payment_terms": PaymentTerms(type="deposit_monthly", advance_percent=20, monthly_ceiling=4321.5),
        "prices_hidden": hidden, **fields})
    return STANDARD.model_copy(update={"pricing": PRICES_NOT_SHOWN, "pricing_model": model}).model_dump(mode="json")


@pytest.fixture
def priced_records(standard_bound):  # noqa: F811
    """The proposal with every record that still holds a price: a saved estimate, the client's rate, a service's."""
    s, proposal, _ = standard_bound
    proposal.payment_terms_json = None
    s.add(PricingModel(proposal_id=proposal.id, model_type="t_and_m", hourly_rate=777.25, total_project_budget=36000.5))
    client = s.get(Client, proposal.client_id)
    client.billing_rate = 888.25
    campaign = Campaign(name="Automation", default_billing_rate=999.25, pricing_schema_json=json.dumps({"hourly_rate": 999.25}),
                        default_pricing_table_json=json.dumps([{"milestone": "Pilot", "scope": "One site", "hours": 40, "estimate": 36000.5}]))
    s.add(client); s.add(campaign); s.commit()
    proposal.campaign_ids_json = json.dumps([str(campaign.id)])
    s.add(proposal); s.commit(); s.refresh(proposal)
    return s, proposal


def _documents(packet) -> dict:
    return {d["document_id"]: d for d in packet["documents"]}


def test_packet_says_hidden_and_carries_no_saved_price(priced_records):
    s, proposal = priced_records
    packet = build_packet(s, proposal, _raw(), "rev")
    documents = _documents(packet)
    assert packet["source_policy"]["owner_decisions"] == [PRICES_HIDDEN_NOTE]
    assert not packet["source_policy"]["missing_evidence"] or all(
        "pricing" not in gap for gap in packet["source_policy"]["missing_evidence"])
    assert packet["deterministic_issues"] == []
    assert [d for d in documents if d.startswith("pricing-")] == ["pricing-model"]
    records = " ".join(d["text"] for key, d in documents.items() if key not in ("proposal", "bid-context"))
    assert not [price for price in SAVED_PRICES if price in records]
    hours = json.loads(documents["pricing-model"]["text"])
    assert hours["total_hours"] == 120 and [m["hours"] for m in hours["milestones"]] == [40, 40, 40]
    assert not all_keys(hours) & {"billing_rate", "estimate", "total_budget", "weekly_burn", "payment_terms", "client_budget"}
    campaign = next(d for key, d in documents.items() if key.startswith("campaign-"))
    assert json.loads(json.loads(campaign["text"])["default_pricing_table_json"]) == [{"hours": 40, "milestone": "Pilot", "scope": "One site"}]


@pytest.mark.parametrize("raw", [STANDARD.model_dump(mode="json"), _raw(hidden=False)], ids=["priced", "no price, not hidden"])
def test_any_other_draft_is_reviewed_as_before(priced_records, raw):
    s, proposal = priced_records
    packet = build_packet(s, proposal, raw, "rev")
    documents = _documents(packet)
    assert "owner_decisions" not in packet["source_policy"]
    assert json.loads(documents["pricing-model"]["text"]) == with_stated_pace(raw["pricing_model"])
    records = " ".join(d["text"] for d in documents.values())
    assert all(price in records for price in SAVED_PRICES[:4])


def test_an_adopted_engine_offer_keeps_its_price(offered):  # noqa: F811
    s, proposal, _, _ = offered
    packet = build_packet(s, proposal, _raw(), "rev")
    assert "owner_decisions" not in packet["source_policy"] and "engine-offer" in _documents(packet)


def test_the_auditor_reads_no_rate_budget_or_saved_price(priced_records):
    s, proposal = priced_records
    client, saved = s.get(Client, proposal.client_id), s.exec(select(PricingModel)).first()
    request = ProposalWriterRequest(target_budget=55000.5, target_monthly_budget=4321.5, weekly_hours=20)
    args = (proposal, client, saved, request, HOYACK_SETTINGS.commercial)
    hidden = revision.audit_offer(*args, hidden=True)
    assert "$" not in hidden and not [price for price in SAVED_PRICES if price in hidden]
    assert "not shown, by the owner's choice" in hidden and "does not mean the work is free" in hidden
    assert "Pilot" in hidden and "20 hours/week" in hidden
    shown = revision.audit_offer(*args)
    assert all(price in shown for price in SAVED_PRICES)


def test_hours_are_not_money_when_prices_are_hidden():
    raw = _raw()
    assert revision.authoritative_money(raw) == {"55000"}
    allowed = revision.authoritative_money(raw, quote_money=frozenset({"500"}))
    assert revision.unexpected_amounts("It costs $120, or $40, or $0.", allowed) == ["$120", "$40", "$0"]
    assert revision.unexpected_amounts("Your $55,000 budget and the $500/month item.", allowed) == []
    assert "120" in revision.authoritative_money(_raw(hidden=False))  # as before


@pytest.mark.parametrize(("amount", "applied"), [("$120", False), ("$55,000", True)])
def test_the_revision_may_name_the_client_budget_but_not_price_the_hours(amount, applied):
    raw = _raw()
    raw["issues_you_face"] = f"The team lost {amount} last year."  # in the draft, so only the price guard decides
    prepared = _prepared(raw)
    edit = RevisionEdit(section="overview_objectives", content=f"The team lost {amount} last year.", cluster_keys=[])
    _, done, dropped = revision.apply_edits(prepared, MasterRevision(summary="s", edits=[edit]))
    assert bool(done) is applied
    assert applied or dropped[0]["reason"].startswith("Unexpected amount")


def test_the_revision_adds_no_budget_comparison_and_keeps_the_marker():
    raw = _raw()
    edit = RevisionEdit(section="overview_objectives", content="Approvals stop waiting on manual entry.", cluster_keys=[])
    result = revision.finalize(_prepared(raw), MasterRevision(summary="s", edits=[edit]), auditor=lambda p, request: verdicts(request))
    assert result.candidate["executive_summary"] == raw["executive_summary"]
    assert result.candidate["pricing_model"] == raw["pricing_model"] and raw["pricing_model"]["prices_hidden"] is True


def test_prepare_uses_the_drafts_choice_and_the_quote_items(priced_records):
    s, proposal = priced_records
    for position, (name, billing, price) in enumerate((("Support desk", "monthly", 500), ("Kickoff", "one_time", 0))):
        s.add(QuoteLine(proposal_id=proposal.id, position=position, name=name, kind="recurring_service", unit="each",
                        billing=billing, quantity=1, unit_price=price, scope_ref=name))
    s.commit(); s.refresh(proposal)
    base = s.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).first()
    panel = SimpleNamespace(id="p", base_run_id=base.id, proposal_id=proposal.id)

    def prepare(raw):
        round = SimpleNamespace(draft_json=json.dumps(raw), packet_json=json.dumps(build_packet(s, proposal, raw, str(base.id))))
        return revision.prepare(s, panel, round, {"clusters": []})

    hidden = prepare(_raw())
    assert {"500", "6000"} <= hidden.quote_money and "0" not in hidden.quote_money
    assert "not shown, by the owner's choice" in hidden.offer_context
    assert "777.25" not in hidden.prompt and "4321.5" not in hidden.prompt and '"estimate"' not in hidden.prompt
    priced = prepare(STANDARD.model_dump(mode="json"))
    assert priced.quote_money == frozenset() and "Internal pricing object: {" in priced.offer_context
    assert "777.25" in priced.prompt


@pytest.mark.parametrize("words", ["We do this work for free.", "It costs you nothing.", "There is no fee for this work.", "The work is pro bono."])
def test_the_revision_may_not_call_unpriced_work_free(words):
    edit = RevisionEdit(section="overview_objectives", content=f"Approvals stop waiting on manual entry. {words}", cluster_keys=[])
    _, done, dropped = revision.apply_edits(_prepared(_raw()), MasterRevision(summary="s", edits=[edit]))
    assert not done and dropped[0]["reason"].startswith(revision.COMMERCIAL_REASON)


@pytest.mark.parametrize("level", ["proposal", "client", "workspace"])
def test_a_priced_draft_is_reviewed_at_its_own_rate_after_a_level_is_set_to_zero(priced_records, monkeypatch, level):
    s, proposal = priced_records
    client = s.get(Client, proposal.client_id)
    proposal.billing_rate_override = 0 if level == "proposal" else None
    client.billing_rate = 0 if level == "client" else None
    settings = HOYACK_SETTINGS.model_copy(update={"commercial": HOYACK_SETTINGS.commercial.model_copy(update={"default_billing_rate": 0})})
    monkeypatch.setattr(revision, "get_org_settings", lambda *a, **k: settings)
    s.commit(); s.refresh(proposal)
    raw = STANDARD.model_dump(mode="json")
    rate = raw["pricing_model"]["billing_rate"]
    request = revision._with_the_drafts_rate(s, proposal, client, ProposalWriterRequest(notes="n"), raw)
    assert rate > 0 and request.billing_rate_override == rate
    offer = revision.audit_offer(proposal, client, None, request, settings.commercial, hidden=False)
    assert f"{rate:g}" in json.dumps(offer, default=str)
