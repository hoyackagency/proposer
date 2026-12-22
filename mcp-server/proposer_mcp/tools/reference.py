"""Read-only reference tools: dashboard, the contract library and the older contract (MSA) templates."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from ..client import ProposerClient, ProposerError


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def get_company_profile() -> dict:
        """Your workspace's company profile: policies (rules the writer always follows; they override conflicting
        input), facts (statements about the company the writer may use where relevant; they do not override the
        client's input or the rules), the past performance library the writer picks relevant experience from,
        prepared_by (the workspace's name on every proposal cover), defaults (support %, payment terms) and export check
        severities. Internal pricing fields are present only for owners and machine keys and are never quoted to a
        client."""
        return client.get("/company-profile")

    @mcp.tool()
    def update_company_profile(profile: dict) -> dict:
        """Replace your workspace's company profile. Send the full object from get_company_profile with your edits:
        policies (list of strings), facts (list of plain statements the writer may use; they do not override; at
        most 50 of at most 300 characters), past_performance (each entry needs a unique slug id, a title, a
        client_type and a summary; client_type is the kind of client the work was for, in a few words and without
        the client's name, such as "independent retailer": it stands in for the name wherever the client is not
        named, so never put the name in it and ask the owner when you do not know it; client_name is used only
        when may_name_client is true (default false = anonymous); outcomes, tags and offerings may be empty, but
        send them and active back as you read them, because one left out is reset),
        prepared_by (the name printed as "Prepared by" on every cover and as the version history author),
        default_support_annual_percent, default_payment_terms, check_severities (export check id -> "block" | "warn" |
        "off"), and the owner-only internal fields exactly as read. This is a full replace: send every field back,
        because an omitted field resets to its default. Policies override conflicting constraints in every future
        proposal, so change them only on the owner's instruction.
        Only an owner of the organization can change these settings; this server's machine key is refused, and the
        refusal comes back as changed false with the reason."""
        try:
            return client.put("/company-profile", json=profile)
        except ProposerError as exc:
            message = str(exc)
            if "-> 403" not in message:
                raise
            return {
                "changed": False,
                "refusal": message.split("-> 403", 1)[1].lstrip(": ").strip(),
                "who_can": "An owner of the organization changes these settings in Settings, Proposals.",
            }

    @mcp.tool()
    def dashboard_summary() -> dict:
        """Pipeline overview: totals, pricing-method breakdown, top clients, and recent proposals."""
        return client.get("/dashboard/summary")

    @mcp.tool()
    def get_llm_status() -> dict:
        """Is the model path healthy: gateway reachable, host manifest age, message cap and its source, and which
        writer, art-director and the 16 reviewer profiles are attested (reviewers.missing lists the absent ones).
        profiles.reviewers.quarantined lists reviewer seats that run no review until an operator clears them (each
        with since, when its last call ended); while it is not empty a panel cannot reach 16 valid reviews, so tell
        the owner.
        roles lists every model step's role (estimator, pricing, writer, sizer, gov, revision, auditor, art) with
        the profile that answers it, attested, model and verified_at. attested is true only when the host manifest
        is fresh (under 24 h) and records that profile; on the live stack an unattested role's step fails with an
        error naming the profile (run python hermes/bootstrap.py --check on the Hermes host), never another profile.
        No model is called; the answer is cached for 60 seconds."""
        return client.get("/llm/status")

    @mcp.tool()
    def get_llm_usage(since: str = "7d", proposal_id: str | None = None) -> dict:
        """Measured model usage from the ledger: calls, prompt/completion/reasoning/total tokens, errors and p50/p95
        latency, grouped by caller, profile and model. since is ISO-8601 or <n>d / <n>h (default 7d); pass a
        proposal_id for what one proposal cost in tokens. Cost in dollars is not tracked."""
        params = {"since": since}
        if proposal_id:
            params["proposal_id"] = proposal_id
        return client.get("/llm/usage", params=params)

    @mcp.tool()
    def list_msa_templates() -> list:
        """List available contract (MSA) templates with filename, label, and which is the default."""
        return client.get("/msa-templates")

    @mcp.tool()
    def get_msa_template(filename: str) -> dict:
        """Return the raw markdown content of one contract template by filename."""
        return client.get(f"/msa-templates/{filename}")

    @mcp.tool()
    def preview_msa_template(filename: str, client_id: str | None = None) -> dict:
        """Preview a contract with client placeholders filled in.

        Pass a client_id to populate that client's name/address, or omit it to use sample values.
        Useful for catching broken placeholders before generating a proposal.
        """
        params = {"client_id": client_id} if client_id else None
        return client.get(f"/msa-templates/{filename}/preview", params=params)

    @mcp.tool()
    def list_contracts() -> list:
        """List the workspace's contract library: each contract's id, title (its name), kind, kind_label, filename,
        version, include_by_default, position and size in characters.

        A contract is one of five kinds: msa (master services agreement), sow_terms (statement of work terms), nda
        (non-disclosure agreement), terms (terms and conditions) and dpa (data processing agreement).
        include_by_default true means the contract is included on new proposals. The filename never changes once a
        contract is created (a rename changes only the title); a proposal names its contract by that filename.
        Archived contracts are not listed. Creating, editing and deleting contracts is done by the workspace owner
        in the app."""
        return client.get("/contracts")

    @mcp.tool()
    def get_contract(contract_id: UUID) -> dict:
        """Get one contract of the library by its id, with its full text in body_markdown (placeholders such as
        {{governing_law_state}} are not filled; use preview_contract for that). An archived contract is still
        returned, with archived true."""
        return client.get(f"/contracts/{contract_id}")

    @mcp.tool()
    def preview_contract(contract_id: UUID, client_id: UUID | None = None) -> dict:
        """Preview a contract with its placeholders filled from the workspace's contract details and a client.

        Pass a client_id to fill that client's name and address, or omit it to use a sample client. Useful for
        catching placeholders that print blank before a proposal is written."""
        params = {"client_id": str(client_id)} if client_id else None
        return client.get(f"/contracts/{contract_id}/preview", params=params)
