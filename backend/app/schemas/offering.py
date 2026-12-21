"""Offering profile: a line of business is a campaign (kind="offering") plus this validated profile.

Structure reuses the Updraft letter-structure pieces from proposal_writer (LetterMoveSpec, CapabilityFallback,
LengthBand); it is LetterStructure minus sourced_experience, which a bid carries per request, not per offering.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.proposal_writer import CapabilityFallback, LengthBand, LetterMoveSpec
from app.services.planning_documents.catalog import BiddingMethodology, DocumentKind, DocumentProfile

OFFERING_KEY_PATTERN = r"^[a-z][a-z0-9_]{1,63}$"


class OfferingMatchCriteria(BaseModel):
    """What a caller (Updraft) reads from GET /offerings to decide whether a job fits this offering."""

    description: str = ""
    include_signals: list[str] = []
    exclude_signals: list[str] = []
    example_titles: list[str] = []
    updraft_lanes: list[str] = []


class OfferingPlanning(BaseModel):
    enabled: bool = False
    document_profile: DocumentProfile = "general"
    kinds: list[DocumentKind] = []
    methodology: BiddingMethodology = "sfp"
    max_block_hours: int | None = Field(default=None, ge=1)
    generate: Literal["before_write", "off"] = "before_write"

    @model_validator(mode="after")
    def _check_kinds(self) -> "OfferingPlanning":
        if len(set(self.kinds)) != len(self.kinds):
            raise ValueError("kinds must not repeat a document kind")
        # Catalog dependencies are soft (generation passes NOT_PROVIDED for a missing upstream), so only the two
        # hard links are enforced: the register is built from the plan, and story points are priced from the plan.
        if "jira_register" in self.kinds and "jira_plan" not in self.kinds:
            raise ValueError("jira_register requires jira_plan in kinds")
        if self.enabled and self.methodology == "story_points" and "jira_plan" not in self.kinds:
            raise ValueError("story_points methodology requires jira_plan in kinds")
        return self


class OfferingStructure(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: int
    can_do_mode: Literal["direct", "scoped"]
    moves: list[LetterMoveSpec] = Field(min_length=1, max_length=6)
    capability_fallback: CapabilityFallback | None = None
    length: LengthBand | None = None


class OfferingProfile(BaseModel):
    key: str = Field(pattern=OFFERING_KEY_PATTERN)
    match_criteria: OfferingMatchCriteria = Field(default_factory=OfferingMatchCriteria)
    planning: OfferingPlanning = Field(default_factory=OfferingPlanning)
    structure: OfferingStructure | None = None
    review_gate_default: bool = False


class OfferingCreate(BaseModel):
    """Campaign fields an offering still carries (voice, themes, pricing) beside its profile."""

    name: str
    description: str | None = None
    philosophy: str | None = None
    voice_and_tone: str | None = None
    win_themes_json: str = "[]"
    target_client_profile: str | None = None
    default_deliverables_json: str = "[]"
    default_exclusions_json: str = "[]"
    default_pricing_table_json: str = "[]"
    default_pricing_method: str = "auto"
    default_billing_rate: float = 125
    variant: str = "hoyack_consultative"
    is_active: bool = True
    profile: OfferingProfile
    default_contract_ids: list[UUID] | None = Field(default=None, description=(
        "The library contracts a new proposal of this offering includes, in order. Null follows the workspace's "
        "'include on new proposals' contracts; [] means none."))


class OfferingUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    philosophy: str | None = None
    voice_and_tone: str | None = None
    win_themes_json: str | None = None
    target_client_profile: str | None = None
    default_deliverables_json: str | None = None
    default_exclusions_json: str | None = None
    default_pricing_table_json: str | None = None
    default_pricing_method: str | None = None
    default_billing_rate: float | None = None
    variant: str | None = None
    is_active: bool | None = None
    profile: OfferingProfile | None = None
    default_contract_ids: list[UUID] | None = None  # sent as null: follow the workspace again


class OfferingRead(OfferingCreate):
    id: UUID
    kind: Literal["offering"] = "offering"
    created_at: datetime
    updated_at: datetime
