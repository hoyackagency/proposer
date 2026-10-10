"""Entry point: builds the FastMCP server and registers all tool modules."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from .client import ProposerClient
from .tools import (
    agent_configs,
    authoring,
    campaigns,
    clients,
    documents,
    fireflies,
    interview,
    planning,
    proposals,
    reference,
)

INSTRUCTIONS = """\
Drive the Hoyack proposal-writing app. Typical authoring flow:
1. Pick or create a client (list_clients / create_client) and a campaign (list_campaigns).
   A campaign carries the voice, win themes, deliverables, and pricing assumptions the
   writer applies, so attach one to every proposal.
2. Create a proposal (create_proposal) with the client_id and campaign_ids.
3. Provide discovery: answer the interview (interview_status / answer_interview_question),
   paste notes via write_proposal_from_input, or pull a real meeting from Fireflies
   (list_meetings -> import_meeting_to_proposal).
4. Optionally enrich with run_cross_examination and run_pain_chain.
5. Generate the draft (write_proposal_from_input or write_proposal), review it
   (get_latest_draft), and refine with update_draft / regenerate_section.
6. Produce the deliverable with generate_document (docx, markdown, or pdf).
For a fixed-price planning engagement (greenfield build, brownfield takeover, or technical
audit) pass engagement_kind to write_proposal_from_input; Proposer sizes the scope and prices
it from the planning catalog. get_planning_catalog and quote_planning_scope price a scope
without a proposal.
Use list_msa_templates to choose a contract, and manage reusable settings with the
campaign and agent-config tools.
"""


def build_server(client: ProposerClient | None = None) -> FastMCP:
    mcp = FastMCP("proposer", instructions=INSTRUCTIONS)
    client = client or ProposerClient()
    for module in (
        reference,
        planning,
        clients,
        campaigns,
        agent_configs,
        proposals,
        interview,
        authoring,
        documents,
        fireflies,
    ):
        module.register(mcp, client)
    return mcp


mcp = build_server()


def main() -> None:
    """Console-script entry point. Runs over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
