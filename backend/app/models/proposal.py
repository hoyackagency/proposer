from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Text
from sqlmodel import Field, SQLModel


class Proposal(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    client_id: UUID = Field(foreign_key="client.id", index=True)
    title: str
    project_name: str | None = None
    status: str = Field(default="draft", index=True)
    version: str = "1.0"
    prepared_by: str = "Brandon Cross"
    input_mode: str = "interactive"
    notes: str | None = None
    proposal_template: str = "default"
    # TEXT, not the VARCHAR a str field maps to, for the five JSON columns the pre-Alembic ALTERs added as TEXT: the
    # model states the type the database has (alembic/versions/0001_baseline.py).
    bid_context_json: str = Field(default="{}", sa_type=Text)
    gov_attach_msa: bool = False

    @property
    def bid_context(self) -> dict:
        import json
        return json.loads(self.bid_context_json or "{}")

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
    def msa_fields(self) -> dict:
        import json
        return json.loads(self.msa_fields_json or "{}")

    msa_template: str = "MSA-2026.md"
    # Per-proposal MSA placeholder overrides plus commitment_package / sow_warranty_days (spec 2026-10-12-msa-2026).
    msa_fields_json: str = Field(default="{}", sa_type=Text)
    # Optional ongoing support, % of the total project price per year (None/0 = not offered). New proposals: 15.
    support_annual_percent: float | None = 15.0
    # Structured PaymentTerms JSON; None keeps parsing the constraint text.
    payment_terms_json: str | None = Field(default=None, sa_type=Text)
    engine_offer_json: str | None = Field(default=None, sa_type=Text)
    # {"pinned": [...], "excluded": [...]} past performance ids (WS1).
    experience_json: str = Field(default="{}", sa_type=Text)
    campaign_ids_json: str = "[]"
    pricing_method: str = "auto"
    billing_rate_override: float | None = None
    upwork_safe: bool = False
    include_charts: bool = True
    include_glance: bool = True
    include_visuals: bool = True
    hide_scope_limitations: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
