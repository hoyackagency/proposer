"""Which graphs one proposal shows (17-15): the names a person chooses from, what each prints, and the one question every
path asks before it draws or prints a graph.

A proposal without a saved choice was made before the choice existed: it prints what it printed then. So does one marked
"old", less the graphs somebody removed. A workspace starts its new proposals with its own list, or with `starting`.
"""
from app.core.auth import is_internal
from typing import get_args

from app.schemas.shows import Note, Shows

# name -> the drawings and tables that stand for it, in the document or as a page filler.
PRINTS: dict[str, tuple[str, ...]] = {
    "cone": ("uncertainty_cone", "cone"),
    "timeline": ("timeline", "phases", "milestone", "hours"),
    "payments": ("investment",),
    "team_sizes": ("team_options", "heatmap"),
    "points": ("story_points",),
    "price_split": ("pricing_bar",),
    "results": ("kpi_before_after",),
    "risks": ("risk_heatmap", "risk_register"),
    "gates": ("phase_gate", "phase_gates"),
}
IF_ROOM = ("price_split", "results", "risks", "gates")  # added to the PDF when a page has room
MONEY = ("payments", "team_sizes", "price_split")
CONES = ("cone", "cone_added", "cone_published")
LABELS = {"cone": "Cone of uncertainty", "timeline": "Timeline", "payments": "Payments", "team_sizes": "Team size and finish",
          "points": "Story points", "price_split": "Where the price goes", "results": "Results we aim for", "risks": "Risk map",
          "gates": "Phases and sign-offs"}
NAME_OF = {kind: name for name, kinds in PRINTS.items() for kind in kinds}
NEW_KINDS = ("uncertainty_cone", "team_options")
_REPLACED = ("cone", "heatmap")  # the older drawings the two new ones stand in for


def starting(organization_id) -> list[str]:
    """The graphs a workspace that chose none starts its proposals with. The owner's own keeps all it had."""
    graphs = ["cone", "timeline", "payments", "advisory"]
    return graphs + ["team_sizes", "points", *IF_ROOM] if is_internal(organization_id) else graphs


def of(proposal) -> Shows | None:
    """The proposal's saved choice; None for one made before the choice existed."""
    defaults = getattr(proposal, "defaults", None)
    return defaults.shows if defaults is not None else None


def new_drawings(proposal) -> bool:
    shows = of(proposal)
    return shows is not None and shows.drawings != "old"


def graphs_of(proposal) -> list[str] | None:
    """The chosen names; None when nothing was chosen (print as before)."""
    shows = of(proposal)
    return None if shows is None else shows.graphs


def allows(proposal, kind: str) -> bool:
    """Whether the choice lets this drawing (or its table) print. A kind no name stands for is left alone, except that
    the small tables that fill spare space go when no graph is chosen."""
    graphs = graphs_of(proposal)
    if kind in NEW_KINDS and not new_drawings(proposal):
        return False
    if kind in _REPLACED and new_drawings(proposal):
        return False
    if graphs is None:
        return True
    name = NAME_OF.get(kind)
    if name is None:
        return bool(graphs)
    return any(cone in graphs for cone in CONES) if name == "cone" else name in graphs


FAILED = ("the chart could not be drawn", "the advisory chart could not be drawn")


def hidden_notes(proposal) -> list[str]:
    """The method notes somebody took out of this proposal."""
    shows = of(proposal)
    return [] if shows is None or shows.notes is None else [note for note in get_args(Note) if note not in shows.notes]


def export_notes(proposal, omitted: list[tuple[str, str]], text_rule: str) -> list[tuple[str, str]]:
    """The left-out graphs an export names. With a saved choice only those that had their data and failed: the card says
    why any other one is not there."""
    if of(proposal) is None:
        return omitted
    return [(kind, reason) for kind, reason in omitted if reason in (*FAILED, text_rule)]


def kit_allows(proposal, kind: str) -> bool:
    """Whether the page filler may add this kind. With a saved choice the timeline and the payments are never added a
    second time: the one that prints has its place."""
    return allows(proposal, kind) and (of(proposal) is None or NAME_OF.get(kind) not in ("timeline", "payments"))


def chosen_kit(proposal, kit):
    """The layout kit without the graphs that are off. A passage that could bring one back goes too: its gap stays empty."""
    from app.services.layout import registry

    if of(proposal) is None:
        return kit
    return kit.model_copy(update={
        "candidates": [c for c in kit.candidates if kit_allows(proposal, c.kind)],
        "fillers": [f for f in kit.fillers if all(kit_allows(proposal, k.key) for k in registry.kinds_for_section(f.heading))]})


def engine_kinds(proposal, kinds: tuple[str, ...]) -> tuple[str, ...]:
    """The engine drawings of an offer, with the new ones in the place of the older ones they replace."""
    if new_drawings(proposal):
        swap = {"cone": "uncertainty_cone", "heatmap": "team_options"}
        kinds = tuple(swap.get(kind, kind) for kind in kinds)
    return tuple(kind for kind in kinds if allows(proposal, kind))
