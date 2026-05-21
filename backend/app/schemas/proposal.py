from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ProposalCreate(BaseModel):
    client_id: UUID
    title: str
    project_name: str | None = None
    input_mode: str = "interactive"
    notes: str | None = None
    msa_template: str = "MSA-2024.md"
    campaign_ids_json: str = "[]"
    pricing_method: str = "auto"
    billing_rate_override: float | None = None
    upwork_safe: bool = False


class ProposalUpdate(BaseModel):
    title: str | None = None
    project_name: str | None = None
    status: str | None = None
    version: str | None = None
    input_mode: str | None = None
    notes: str | None = None
    msa_template: str | None = None
    campaign_ids_json: str | None = None
    pricing_method: str | None = None
    billing_rate_override: float | None = None
    upwork_safe: bool | None = None


class ProposalRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    client_id: UUID
    title: str
    project_name: str | None
    status: str
    version: str
    prepared_by: str
    input_mode: str
    notes: str | None
    msa_template: str
    campaign_ids_json: str
    pricing_method: str
    billing_rate_override: float | None
    upwork_safe: bool
    created_at: datetime
    updated_at: datetime


class ProposalDetail(ProposalRead):
    qa_records: list[dict]
    cross_examination: dict | None = None
    pain_chain_analysis: dict | None = None
    pricing: list[dict]
    documents: list[dict]
    campaigns: list[dict] = []
