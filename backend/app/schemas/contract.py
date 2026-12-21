"""The contract library API (phase 13, OD-3): what /contracts accepts and answers."""
import re
from datetime import datetime
from typing import Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

ContractKind = Literal["msa", "sow_terms", "nda", "terms", "dpa"]
CONTRACT_KINDS: tuple[str, ...] = get_args(ContractKind)
KIND_LABELS: dict[str, str] = {
    "msa": "Master services agreement (MSA)",
    "sow_terms": "Statement of work terms",
    "nda": "Non-disclosure agreement (NDA)",
    "terms": "Terms and conditions",
    "dpa": "Data processing agreement (DPA)",
}
TITLE_MAX_CHARS = 120
BODY_MAX_CHARS = 300_000  # about 100 pages: far above any normal contract, well below the request-size risk
POSITION_MAX = 1000


def clean_title(value: str) -> str:
    """A title as stored: surrounding spaces removed and runs of spaces collapsed to one."""
    return re.sub(r"\s+", " ", value).strip()


def _title(value: str | None) -> str | None:
    if value is None:
        return None
    title = clean_title(value)
    if not title:
        raise ValueError("Give the contract a name.")
    if len(title) > TITLE_MAX_CHARS:
        raise ValueError(f"A contract name can be at most {TITLE_MAX_CHARS} characters.")
    return title


def _body(value: str | None) -> str | None:
    if value is None:
        return None
    if not value.strip():
        raise ValueError("The contract text is empty.")
    return value


class ContractCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    kind: ContractKind
    body_markdown: str = Field(max_length=BODY_MAX_CHARS)
    include_by_default: bool = False
    position: int = Field(default=0, ge=0, le=POSITION_MAX)
    source_filename: str | None = Field(default=None, max_length=200)

    @field_validator("title")
    @classmethod
    def check_title(cls, value: str | None) -> str | None:
        return _title(value)

    @field_validator("body_markdown")
    @classmethod
    def check_body(cls, value: str | None) -> str | None:
        return _body(value)


class ContractUpdate(BaseModel):
    """Every field is optional; the file name is never changed (a rename changes the title only)."""
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    kind: ContractKind | None = None
    body_markdown: str | None = Field(default=None, max_length=BODY_MAX_CHARS)
    include_by_default: bool | None = None
    position: int | None = Field(default=None, ge=0, le=POSITION_MAX)

    @field_validator("title")
    @classmethod
    def check_title(cls, value: str | None) -> str | None:
        return _title(value)

    @field_validator("body_markdown")
    @classmethod
    def check_body(cls, value: str | None) -> str | None:
        return _body(value)


class ContractRead(BaseModel):
    id: UUID
    title: str
    kind: ContractKind
    kind_label: str
    filename: str
    version: int
    include_by_default: bool
    position: int
    archived: bool
    source_filename: str | None
    characters: int
    created_at: datetime
    updated_at: datetime


class ContractDetail(ContractRead):
    body_markdown: str


class ContractDeleted(BaseModel):
    status: Literal["deleted", "archived"]
    id: UUID
    references: int


class ContractPreview(BaseModel):
    id: UUID
    title: str
    filename: str
    client: str | None
    is_sample: bool
    content: str
