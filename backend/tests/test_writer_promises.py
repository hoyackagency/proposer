"""The writer's one rule on promises (walk 2026-12-23, B4): a workspace without rules got a proposal that promised 99.9%
uptime, "zero impact" and a guaranteed result, none of which the scope, the facts or the firm's rules held."""

import pytest
from sqlmodel import Session

import app.core.db as db
import app.services.proposal_writer_service as pws
from app.models import Client, Proposal
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services.adversarial import revision
from app.services.document_profiles import GOV_RULES, PROMISE_RULE
from tests.settings_fixtures import ACME, CLIENT_ORG


def context(request: ProposalWriterRequest, **fields) -> str:
    client = Client(company_name="Harbor Clinic", billing_rate=fields.pop("rate", 125))
    proposal = Proposal(client_id=client.id, title="Email move", **fields)
    with Session(db.engine) as session:
        return pws._proposal_context(proposal, client, [], None, request, session=session)


def test_the_rule_names_each_promise_and_what_allows_it() -> None:
    for words in ("guarantee", "warranty", "uptime", '"zero impact"', '"no downtime"', "the agreed scope, the supplied facts or the firm's own rules"):
        assert words in PROMISE_RULE
    assert "Hoyack" not in PROMISE_RULE and "\n" not in PROMISE_RULE


@pytest.mark.parametrize("organization", [CLIENT_ORG, ACME])
@pytest.mark.parametrize("request_fields", [{}, {"short_bid": True}, {"engagement_kind": "audit"}])
def test_every_draft_is_written_under_the_rule_once(organization, request_fields) -> None:
    assert context(ProposalWriterRequest(**request_fields), organization_id=organization).count(PROMISE_RULE) == 1


def test_a_proposal_without_prices_is_written_under_the_rule() -> None:
    assert context(ProposalWriterRequest(), organization_id=CLIENT_ORG, rate=0).count(PROMISE_RULE) == 1


def test_a_formal_bid_is_written_and_revised_under_the_rule() -> None:
    assert GOV_RULES.count(PROMISE_RULE) == 1
    assert revision.GOV_RULES is GOV_RULES
