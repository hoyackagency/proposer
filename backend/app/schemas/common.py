from uuid import UUID

from pydantic import BaseModel


class Message(BaseModel):
    message: str


class IDResponse(BaseModel):
    id: UUID
