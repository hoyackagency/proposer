"""Frozen inputs of the estimate (planning-suite spec 6.2, 6.3.1, 6.3.8).

The model emits these lists; it never emits hours. Every item carries its
R-ids (``r_ids[0]`` is the primary) and a verbatim quote.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

ChangeType = Literal["add", "change", "delete", "convert"]
ItemProvenance = Literal["client_stated", "derived"]
Complexity = Literal["very_low", "low", "nominal", "high", "very_high", "extra_high"]
AiActivityClass = Literal[
    "feature_code",
    "crud_boilerplate",
    "mechanical_refactoring",
    "structural_refactoring",
    "test_retrofit",
    "debugging",
    "non_coding",
]
DevelopmentType = Literal["new_development", "enhancement"]
EpFlag = Literal["is_control_input", "derives_data", "alters_behaviour"]
EP_FLAGS: tuple[str, ...] = ("is_control_input", "derives_data", "alters_behaviour")


def _not_blank(value: str) -> str:
    """A blank quote normalises to "", a substring of every snapshot, so it would defeat the
    verbatim-quote check (6.2, 6.3.1). ``str.strip`` uses the same whitespace as the check."""
    if not value.strip():
        raise ValueError("a quote must not be blank")
    return value


Quote = Annotated[str, AfterValidator(_not_blank)]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LogicalFile(_Frozen):
    lf_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    kind: Literal["ILF", "EIF"]
    change_type: ChangeType | None = None
    source_entities: list[str] = Field(default_factory=list)
    r_ids: list[str] = Field(min_length=1)
    quote: Quote
    provenance: ItemProvenance

    @property
    def item_id(self) -> str:
        return self.lf_id

    @property
    def primary_r_id(self) -> str:
        return self.r_ids[0]


class ElementaryProcess(_Frozen):
    ep_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    subtype: Literal["EI", "EO", "EQ"]
    is_control_input: bool = False
    derives_data: bool = False
    alters_behaviour: bool = False
    flag_quotes: dict[EpFlag, Quote] = Field(default_factory=dict)  # verbatim quote behind each true flag
    reads: list[str] = Field(default_factory=list)
    maintains: list[str] = Field(default_factory=list)
    change_type: ChangeType | None = None
    evidence: list[str] = Field(default_factory=list)
    r_ids: list[str] = Field(min_length=1)
    quote: Quote
    provenance: ItemProvenance

    @model_validator(mode="after")
    def _true_flags_carry_quotes(self) -> "ElementaryProcess":
        """6.3.1: is_control_input, derives_data and alters_behaviour each come with a quote."""
        for flag in EP_FLAGS:
            if getattr(self, flag) and not self.flag_quotes.get(flag, "").strip():
                raise ValueError(f"{flag} is true but has no supporting quote")
        return self

    @property
    def item_id(self) -> str:
        return self.ep_id

    @property
    def primary_r_id(self) -> str:
        return self.r_ids[0]


Item = LogicalFile | ElementaryProcess


class FunctionList(_Frozen):
    logical_files: list[LogicalFile] = Field(default_factory=list)
    elementary_processes: list[ElementaryProcess] = Field(default_factory=list)

    def items(self) -> list[Item]:
        """EPs then LFs, each in list order: the canonical item order."""
        return [*self.elementary_processes, *self.logical_files]


class UncertaintyFlags(_Frozen):
    derived: bool = False
    undocumented_external: bool = False
    no_acceptance_criterion: bool = False
    new_technology: bool = False

    def count(self) -> int:
        return sum((self.derived, self.undocumented_external, self.no_acceptance_criterion, self.new_technology))


class Requirement(_Frozen):
    r_id: str = Field(pattern=r"^R-\d{3,}$")
    provenance: Literal["client_stated", "derived", "optional"]
    withdrawn: bool = False
    flags: UncertaintyFlags = Field(default_factory=UncertaintyFlags)
    premium: bool = False


class AiOverrides(_Frozen):
    large_legacy_codebase: bool = False
    stack_new_to_hoyack: bool = False
    low_popularity_language: bool = False

    def any(self) -> bool:
        return self.large_legacy_codebase or self.stack_new_to_hoyack or self.low_popularity_language


class ItemClassification(_Frozen):
    item_id: str
    ai_activity_class: AiActivityClass | None  # None = no majority at G3; the item takes r = 0
    complexity: Complexity
    overrides: AiOverrides = Field(default_factory=AiOverrides)
    ai_component: bool = False
    build_role: Literal["cloud_infra_cicd"] | None = None
