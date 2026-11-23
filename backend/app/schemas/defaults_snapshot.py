"""The organization defaults a proposal was written with, stored on proposal.defaults_snapshot (spec 7.5).

The snapshot is the bottom layer of the payment terms, quote terms and MSA fields a proposal resolves: the per-proposal
values above it do not change. Payment terms are held before the Upwork conversion. The MSA part holds exactly the keys
of `msa_fields.DEFAULTS` (never `commitment_package`), numbers as numbers.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.payment_terms import PaymentTerms
from app.schemas.quote import QuoteTerms


class MsaFieldDefaults(BaseModel):
    """The organization's MSA placeholder defaults, one per key of `msa_fields.DEFAULTS`."""

    model_config = ConfigDict(extra="forbid")

    effective_date: str
    sow_date: str
    governing_law_state: str
    forum_location: str
    initial_term_months: int = Field(ge=0, le=120)
    renewal_term_months: int = Field(ge=0, le=120)
    termination_notice_days: int = Field(ge=0, le=365)
    transition_assistance_days: int = Field(ge=0, le=365)
    early_termination_payment_days: int = Field(ge=0, le=365)
    strategic_extension_months: int = Field(ge=0, le=120)
    material_transition_percent: int = Field(ge=0, le=100)
    hoyack_project_manager: str
    development_price_definition: str
    hoyack_content_definition: str
    client_content_definition: str


class DefaultsSnapshot(BaseModel):
    """The defaults that applied to a proposal, at the organization settings version they were read from."""

    model_config = ConfigDict(extra="forbid")

    format: Literal[1] = 1
    settings_version: int = Field(ge=1)
    payment_terms: PaymentTerms | None
    quote_terms: QuoteTerms
    msa_fields: MsaFieldDefaults
