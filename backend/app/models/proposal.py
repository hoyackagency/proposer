from datetime import date, datetime, timezone
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy import Column, ForeignKeyConstraint, Text
from sqlalchemy.dialects import postgresql
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.adversarial import ReviewAnswerPass, ReviewDispatch, ReviewPanel
    from app.models.agent_run import AgentRun
    from app.models.analysis import CrossExamination, PainChainAnalysis
    from app.models.document import GeneratedDocument
    from app.models.engine_run import EngineRun
    from app.models.pricing_model import PricingModel
    from app.models.qa_record import QARecord
    from app.models.quote import QuoteLine
    from app.models.transcript import Transcript
    from app.schemas.defaults_snapshot import DefaultsSnapshot
    from app.schemas.offers import Acceptance, ProposalOffer
    from app.schemas.quote import QuoteTerms
    from app.models.visual import ProposalVisualCandidate, ProposalVisualRequest, ProposalVisualSlot

# Every child row goes with the proposal: ON DELETE CASCADE in the database does the deleting (passive_deletes: the ORM
# never loads the children to delete them). The lists are for reading; the app writes children by proposal_id.
CHILDREN = {"back_populates": "proposal", "cascade_delete": True, "passive_deletes": True}

# jsonb on Postgres, JSON on SQLite; a None value is SQL NULL, never the JSON null.
SNAPSHOT_JSON = sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(none_as_null=True), "postgresql")


class Proposal(SQLModel, table=True):
    # A proposal and its client belong to one organization: the database refuses a link across two. Where
    # organization_id is null (sign-in off) the key is not checked, and client_id's own key still is.
    __table_args__ = (
        ForeignKeyConstraint(["organization_id", "client_id"], ["client.organization_id", "client.id"],
                             name="fk_proposal_organization_client", ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["organization_id", "membership_id", "client_id"], ["client.organization_id", "client.membership_id", "client.id"],
            name="fk_proposal_membership_client", deferrable=True, initially="DEFERRED",
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    # The organization of the shared `core` schema this proposal belongs to (alembic 0021, app/core/tenancy.py).
    # Every other proposal table is reached through proposal_id and carries no organization of its own.
    organization_id: UUID | None = Field(default=None, index=True)
    membership_id: UUID | None = Field(default=None, index=True)
    # Whose Hermes runtime writes and reviews it (alembic 0032, app/services/owners.py): the member of a private
    # proposal, else the person who made it or the organization's owner. Required with an organization (a Postgres
    # CHECK); its foreign key to core.membership_harnesses exists only where `core` does, as membership_id's.
    owner_membership_id: UUID | None = Field(default=None, index=True)
    # RESTRICT, and no Client.proposals: a client with proposals is never deleted, and the database is what refuses.
    client_id: UUID = Field(foreign_key="client.id", ondelete="RESTRICT", index=True)
    title: str
    project_name: str | None = None
    status: str = Field(default="draft", index=True)
    version: str = "1.0"
    prepared_by: str = ""  # legacy, unread (the name is company_profile.prepared_by); drop it in a later migration
    input_mode: str = "interactive"
    notes: str | None = None
    proposal_template: str = "default"
    # TEXT, not the VARCHAR a str field maps to, for the JSON columns the pre-Alembic ALTERs added as TEXT: the model
    # states the type the database has (alembic/versions/0001_baseline.py).
    bid_context_json: str = Field(default="{}", sa_type=Text)
    gov_attach_msa: bool = False
    document_profile: str = "general"
    planning_document_kinds_json: str = Field(default="[]", sa_type=Text)
    bidding_methodology: str = "sfp"
    max_block_hours: int | None = None
    # The owning offering (a campaign with kind="offering"); null for a bid shaped by no offering (migration 0016).
    offering_id: UUID | None = Field(default=None, foreign_key="campaign.id", ondelete="SET NULL")
    # Per-proposal override of the offering's review gate; null follows the offering default.
    review_gate: bool | None = None

    @property
    def bid_context(self) -> dict:
        import json
        return json.loads(self.bid_context_json or "{}")

    @property
    def planning_document_kinds(self) -> list[str]:
        import json
        return json.loads(self.planning_document_kinds_json or "[]")

    @property
    def experience(self) -> dict:
        import json
        return json.loads(self.experience_json or "{}")

    @property
    def payment_terms(self) -> dict | None:
        import json
        return json.loads(self.payment_terms_json) if self.payment_terms_json else None

    @property
    def engine_offer(self) -> dict | None:
        import json
        return json.loads(self.engine_offer_json) if self.engine_offer_json else None

    @property
    def quote_terms(self) -> "QuoteTerms | None":
        from app.schemas.quote import QuoteTerms
        return QuoteTerms.model_validate_json(self.quote_terms_json) if self.quote_terms_json else None

    @property
    def offer(self) -> "ProposalOffer | None":
        from app.schemas.offers import ProposalOffer
        return ProposalOffer.model_validate_json(self.offer_json) if self.offer_json else None

    @property
    def acceptance(self) -> "Acceptance | None":
        from app.schemas.offers import Acceptance
        return Acceptance.model_validate_json(self.acceptance_json) if self.acceptance_json else None

    @property
    def defaults(self) -> "DefaultsSnapshot | None":
        from app.schemas.defaults_snapshot import DefaultsSnapshot
        from app.services.unknown_settings import known
        if self.defaults_snapshot is None:
            return None
        # A snapshot stamped by a newer version of the app may hold defaults this one does not know: they stay stored.
        return DefaultsSnapshot.model_validate(known(DefaultsSnapshot, self.defaults_snapshot)[0])

    @property
    def msa_fields(self) -> dict:
        import json
        return json.loads(self.msa_fields_json or "{}")

    msa_template: str = "MSA-2026.md"
    # Per-proposal MSA placeholder overrides plus commitment_package / sow_warranty_days (spec 2026-10-12-msa-2026).
    msa_fields_json: str = Field(default="{}", sa_type=Text)
    # Optional ongoing support, % of the total project price per year (None/0 = not offered). New proposals take the organization's default (Settings, Commercial).
    support_annual_percent: float | None = None
    # The last day the proposal is valid; None: it states no validity.
    valid_until: date | None = None
    # How that day is set: "default" (the first saved export, by the workspace's days), "date" (a person), "off" (never).
    validity_mode: str = Field(default="default", sa_column_kwargs={"server_default": "default"})
    # Structured PaymentTerms JSON; None keeps parsing the constraint text.
    payment_terms_json: str | None = Field(default=None, sa_type=Text)
    engine_offer_json: str | None = Field(default=None, sa_type=Text)
    # Quote terms (term, renewal, deposit basis) for a standard proposal's priced lines; null follows the defaults.
    quote_terms_json: str | None = Field(default=None, sa_type=Text)
    # A discount on the project and the day the offer ends (ProposalOffer, 17-11), and how the client accepted (Acceptance).
    offer_json: str | None = Field(default=None, sa_type=Text)
    acceptance_json: str | None = Field(default=None, sa_type=Text)
    # The organization defaults the proposal was written with (DefaultsSnapshot, spec 7.5); null until stamped.
    defaults_snapshot: dict | None = Field(default=None, sa_column=Column(SNAPSHOT_JSON, nullable=True))
    # {"pinned": [...], "excluded": [...]} past performance ids (WS1).
    experience_json: str = Field(default="{}", sa_type=Text)
    campaign_ids_json: str = "[]"
    pricing_method: str = "auto"
    billing_rate_override: float | None = None
    upwork_safe: bool = False
    include_charts: bool = True
    # True once the proposal is written from selected sources (Conch transcripts, documents, notes) instead of meeting_notes.
    source_backed: bool = False
    include_glance: bool = True
    include_visuals: bool = True
    hide_scope_limitations: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    agent_runs: list["AgentRun"] = Relationship(**CHILDREN)
    cross_examinations: list["CrossExamination"] = Relationship(**CHILDREN)
    pain_chains: list["PainChainAnalysis"] = Relationship(**CHILDREN)
    documents: list["GeneratedDocument"] = Relationship(**CHILDREN)
    transcripts: list["Transcript"] = Relationship(**CHILDREN)
    qa_records: list["QARecord"] = Relationship(**CHILDREN)
    pricing_models: list["PricingModel"] = Relationship(**CHILDREN)
    quote_lines: list["QuoteLine"] = Relationship(
        **CHILDREN, sa_relationship_kwargs={"order_by": "[QuoteLine.position, QuoteLine.created_at, QuoteLine.id]"})  # a total order
    engine_runs: list["EngineRun"] = Relationship(**CHILDREN)
    visual_slots: list["ProposalVisualSlot"] = Relationship(**CHILDREN)
    visual_candidates: list["ProposalVisualCandidate"] = Relationship(**CHILDREN)
    visual_requests: list["ProposalVisualRequest"] = Relationship(**CHILDREN)
    review_panels: list["ReviewPanel"] = Relationship(**CHILDREN)
    review_dispatches: list["ReviewDispatch"] = Relationship(**CHILDREN)
    review_answer_passes: list["ReviewAnswerPass"] = Relationship(**CHILDREN)
