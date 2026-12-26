"""The organization defaults a proposal was written with, stored on proposal.defaults_snapshot (spec 7.5).

The snapshot is the bottom layer of the payment terms, quote terms and MSA fields a proposal resolves: the per-proposal
values above it do not change. Payment terms are held before the Upwork conversion. The MSA part holds exactly the keys
of `msa_fields.DEFAULTS` (never `commitment_package`), numbers as numbers.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.invoice_days import InvoiceDays
from app.schemas.payment_terms import PaymentTerms
from app.schemas.quote import QuoteTerms
from app.schemas.shows import Shows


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
    # The proposal's own choice, no default of the organization: a redraft keeps it and the drift does not compare it.
    # Left out while there is none, so a version from before it still reads the snapshot.
    shows: Shows | None = Field(default=None, exclude_if=lambda value: value is None)
    # When this proposal's monthly invoices go out: a new proposal starts with the workspace's choice and a person may
    # change it. None: a proposal from before the choice, which keeps the invoice days and amounts it has.
    invoice_days: InvoiceDays | None = Field(default=None, exclude_if=lambda value: value is None)


class SettingsDriftField(BaseModel):
    """One default that changed since the draft was written."""

    path: str
    label: str


class SettingsDrift(BaseModel):
    """Whether the organization's settings moved on since the proposal's current draft was written."""

    draft_settings_version: int | None
    current_settings_version: int
    changed: bool
    fields: list[SettingsDriftField]


# Snapshot leaves in display order; `payment_terms` is one leaf, `quote_terms.*` and `msa_fields.*` are leaves.
DRIFT_LABELS: dict[str, str] = {
    "payment_terms": "Payment terms",
    "quote_terms.term_months": "Quote term",
    "quote_terms.renewal": "Quote renewal",
    "quote_terms.deposit_basis": "Quote deposit basis",
    "quote_terms.deposit_period": "Quote deposit period",
    "msa_fields.effective_date": "Effective date",
    "msa_fields.sow_date": "Statement of work date",
    "msa_fields.governing_law_state": "Governing law",
    "msa_fields.forum_location": "Forum",
    "msa_fields.initial_term_months": "Initial term",
    "msa_fields.renewal_term_months": "Renewal term",
    "msa_fields.termination_notice_days": "Termination notice",
    "msa_fields.transition_assistance_days": "Transition assistance",
    "msa_fields.early_termination_payment_days": "Early termination payment",
    "msa_fields.strategic_extension_months": "Strategic extension",
    "msa_fields.material_transition_percent": "Material transition percent",
    "msa_fields.hoyack_project_manager": "Project manager",
    "msa_fields.development_price_definition": "Development price definition",
    "msa_fields.hoyack_content_definition": "Provider content definition",
    "msa_fields.client_content_definition": "Client content definition",
}
