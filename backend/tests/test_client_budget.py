"""17-54, point 3: the client's budget steers no hours and no price. Live, "$9,000 in mind" gave 64 hours ($8,960) and the
same email with "$24,000" gave 90 hours ($12,600). Every step that sets hours or a price now reads the same words whatever
the client says they can spend: the brief of the writer and the planner (one function), and the price suggestions."""

import re

from app.models import AgentRun, Client, Proposal
from app.schemas.price_table import SuggestPricesRequest
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import client_budget, price_suggest, proposal_intake
import app.services.proposal_writer_service as pws

EMAIL = ("Hi, this is Morgan Lee at Brightwater Dental Group in Austin. We are 24 people on an old file server and want to move "
         "mail and files to Microsoft 365. We have {said} in mind for this and would like to be done by the end of March.")


def _proposal(session, said: str, target: float | None = None):
    """One pasted email as the first reading leaves it: the notes, the client's words for the budget, and the request."""
    from app.services.company_profile import get_profile

    get_profile(session)
    client = Client(company_name="Brightwater Dental Group", billing_rate=140)
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Microsoft 365 Migration and File Transfer", notes=EMAIL.format(said=said))
    session.add(proposal)
    session.commit()
    session.add(AgentRun(proposal_id=proposal.id, agent_name=proposal_intake.AGENT, status="completed",
                         output_json=proposal_intake.Kept(named=True, budget=said).model_dump_json()))
    session.commit()
    return proposal, client, ProposalWriterRequest(target_budget=target)


def _same_but_for_what_names_the_proposal(text: str, proposal) -> str:
    return text.replace(str(proposal.id), "ID").replace(str(proposal.client_id), "CLIENT")


def test_two_briefs_that_differ_only_in_the_named_budget_give_the_same_instructions_for_hours_and_price(db_session):
    briefs = []
    for said, target in (("$9,000", None), ("$24,000", None), ("9k", 9000.0), ("24,000 dollars", 24000.0)):
        proposal, client, request = _proposal(db_session, said, target)
        brief = pws._proposal_context(proposal, client, [], None, request, session=db_session)
        assert EMAIL.split(" We have")[0] in brief  # the job itself is all there
        assert client_budget.RULE in brief and client_budget.NAMED in brief
        for figure in ("9,000", "9000", "9k", "24,000", "24000"):
            assert figure not in brief, figure
        brief = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+Z?", "WHEN", brief)  # when each of the four was made
        briefs.append(_same_but_for_what_names_the_proposal(brief, proposal))
    assert briefs[0] == briefs[1] == briefs[2] == briefs[3]


def test_the_price_suggestions_read_the_same_brief_whatever_the_budget(db_session):
    asked = SuggestPricesRequest(lines=[], instruction="")
    messages = []
    for said in ("$9,000", "$24,000"):
        proposal, _, _ = _proposal(db_session, said)
        message = price_suggest._message(db_session, proposal, asked, typed=False, hidden=False)
        assert "9,000" not in message and "24,000" not in message and client_budget.NAMED in message
        messages.append(message)
    assert messages[0] == messages[1]


def test_only_the_budget_is_taken_out():
    text = "24 people, 9000 mailboxes moved in 2026, $140 an hour. Budget: $9,000 (9k, or 9,000.00 dollars). Phone 512-9000."
    assert client_budget.kept_out(text, 9000) == (
        "24 people, [a budget the client named] mailboxes moved in 2026, $140 an hour. Budget: [a budget the client named] "
        "([a budget the client named], or [a budget the client named]). Phone 512-9000.")
    assert client_budget.kept_out("$140 an hour, 140 seats", 140) == "[a budget the client named] an hour, 140 seats"
    assert client_budget.kept_out(text, None, 0) == text
    assert client_budget.amounts_in("between $8,000 and 10k") == [8000.0, 10000.0]


def test_a_draft_written_without_the_model_is_never_priced_at_the_clients_budget():
    assert pws._fallback_budget(ProposalWriterRequest(target_budget=9000), None, 140) == 0
