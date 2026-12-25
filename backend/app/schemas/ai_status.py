"""What anyone signed in may know of the AI service (GET /ai/status)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Ready = Literal["ready", "unavailable"]


class AiStatus(BaseModel):
    writing: Ready = Field(description="Whether a draft can be written now.")
    reviews: Ready = Field(description="Whether a draft can be reviewed now.")
    checked_at: datetime = Field(description="When this was found out: at most a minute before the answer.")
