"""Kinds of work on the API. The content file's own checks, facts and suggested methods are not served yet."""

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.offering import OfferingProfile
from app.services.import_service import strip_nul_bytes


class KindOfWorkRead(BaseModel):
    key: str = Field(description="The key of the planning template.")
    name: str


class ServiceExampleRead(BaseModel):
    """An example service, with the field names of a service so that the service form can open with it. It is copied once.
    It has no rate and no price: the workspace's rate applies until the person types one."""

    name: str
    description: str
    charge: Literal["fixed", "hourly", "usual", "monthly"]
    default_deliverables_json: str
    default_exclusions_json: str
    default_pricing_method: str
    profile: OfferingProfile


class IndustryRead(KindOfWorkRead):
    description: str
    choose_when: str = Field(description="When to choose this one, and when to choose another.")
    examples: list[ServiceExampleRead]


class IndustriesRead(BaseModel):
    industries: list[IndustryRead]


class TradeChoiceRead(BaseModel):
    key: str
    label: str


class TradeQuestionRead(BaseModel):
    key: str = Field(description="`trade.<question>` or `driver.<quantity>`: the key to answer it with.")
    label: str | None = Field(description="A quantity's short name, for example Devices. A question has none.")
    ask: str
    unit: str | None
    choices: list[TradeChoiceRead] = Field(description="Empty: a line of text answers it.")
    needed: bool
    answer: str = Field(description="The key of the choice, or the text as typed. Empty: not answered.")
    does_not_apply: bool


class TradeQuestionsRead(BaseModel):
    """The questions about the kind of work that this proposal asks now, in the order to show them."""

    kind_of_work: KindOfWorkRead | None
    message: str | None = Field(description="Why there are no questions, when the person can do something about it.")
    questions: list[TradeQuestionRead]
    newer_than_draft: bool = Field(default=False, description=(
        "An answer was saved or changed after the writing of the newest draft began, so that draft does not have it."))


class TradeAnswer(BaseModel):
    answer: str = Field(default="", max_length=2000, description="The key of a choice, or text. Empty takes the answer back.")
    does_not_apply: bool = False

    @field_validator("answer", mode="before")
    @classmethod
    def storable(cls, value):
        """Before the length check: a refusal would have to repeat half an emoji, and that cannot be sent."""
        return strip_nul_bytes(value) if isinstance(value, str) else value


class TradeAnswers(BaseModel):
    answers: dict[str, TradeAnswer] = Field(min_length=1, max_length=100, description="By the key of the question.")
