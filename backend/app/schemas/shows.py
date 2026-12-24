"""What one proposal shows, and the names of the graphs it can show (17-15 section 7).

This release only reads these; the release that adds the choices writes them. Every part has a default and the plain
parts take any value, so nothing a later version stores can make the snapshot around it (the payment terms) unreadable.
A graph name that is not known here is ignored when a stored list is read (app.services.unknown_settings) and refused
when one is saved.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# cone: the firm's own figures. cone_added: a person added them. cone_published: a person asked for the published range.
Graph = Literal["cone", "cone_added", "cone_published", "timeline", "payments", "team_sizes", "points", "price_split",
                "results", "risks", "gates", "ai", "advisory"]

# The sentences and tables that say how an automatic price was worked out. hours: the hours expected and the hours the price
# covers. teams: the table of other team sizes, with their prices.
Note = Literal["hours", "teams"]


class ShowsCover(BaseModel):
    model_config = ConfigDict(extra="forbid")

    look: str | None = None


class Shows(BaseModel):
    """Stored on the proposal's defaults snapshot. A proposal without it was made before the choice existed."""

    model_config = ConfigDict(extra="forbid")

    v: int = 1
    drawings: str = "new"  # "old": an older proposal, drawn as before, where someone removed a graph
    graphs: list[Graph] | None = None
    notes: list[Note] | None = Field(default=None, exclude_if=lambda value: value is None)  # None: all of them
    cover: ShowsCover | None = None
