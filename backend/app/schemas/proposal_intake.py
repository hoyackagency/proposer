"""A new proposal from what a person has (17-47): what was given, what was read from it, and what is still open."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.usage import GenerationLimitDetail

IntakeQuestion = Literal["client", "prices", "formal"]


class IntakeGiven(BaseModel):
    kind: Literal["text", "file", "website", "brief"]
    name: str


class IntakeAnswered(BaseModel):
    """A question about the kind of work whose answer was in the text."""

    ask: str
    answer: str


class IntakeClient(BaseModel):
    id: UUID
    name: str
    is_new: bool = Field(description="Saved with this proposal. False: a client the workspace had already.")
    named: bool = Field(description="False while nobody has said who the proposal is for.")
    guess: str | None = Field(default=None, description="With `named` false: a name in the text that may be the client's. It is asked, never used by itself.")
    contact_name: str | None = None
    contact_email: str | None = None
    business: str | None = None
    place: str | None = None


class IntakePrices(BaseModel):
    """How this proposal's prices are set, as it is now. No way: nobody ever said."""

    way: Literal["hourly", "typed", "hidden"] | None = None
    rate: float | None = None


class IntakeRead(BaseModel):
    proposal_id: UUID
    title: str
    client: IntakeClient
    service: str | None = Field(default=None, description="The name of the service on the proposal.")
    service_key: str | None = None
    service_items: int = Field(default=0, description="How many price items came along with the service.")
    given: list[IntakeGiven] = []
    read: bool = Field(description="False when what was given could not be read: the proposal has it as it is.")
    notes: list[str] = Field(default=[], description="What could not be read, in plain sentences.")
    looks_formal: bool = Field(default=False, description="It reads as a formal request (RFP or RFQ).")
    formal: bool = Field(default=False, description="It is set up as a formal bid.")
    due: str | None = Field(default=None, description="When the answer is due, in the client's words.")
    start: str | None = Field(default=None, description="When they want the work to start, or to be done, in the client's words. It sets no date.")
    budget: str | None = Field(default=None, description="The budget they name. It is theirs and changes no price.")
    answered: list[IntakeAnswered] = []
    prices: IntakePrices = IntakePrices()
    questions: list[IntakeQuestion] = Field(default=[], description="What has to be answered before the writing starts.")
    writing: Literal["not_asked", "waiting", "started", "refused"] = Field(description=(
        "waiting: a question is open. refused: the plan has no room (`refused` says why)."))
    refused: GenerationLimitDetail | None = None


class IntakeChange(BaseModel):
    """Answers a question, or corrects what was read. Only what is sent changes."""

    client_id: UUID | None = None
    client_name: str | None = Field(default=None, min_length=1, max_length=200)
    client_unknown: bool = Field(default=False, description="Go on without a name: the client is called New client.")
    formal: bool | None = None
    service_key: str | None = Field(default=None, max_length=120, description="Empty: no service.")
    title: str | None = Field(default=None, min_length=1, max_length=200)
    write: bool = Field(default=False, description="Start the writing once no question is open.")
