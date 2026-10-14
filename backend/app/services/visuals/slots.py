"""The six fixed visual slots, in document order."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Slot:
    key: str
    label: str
    kind: str  # "wide" | "concept"
    final_ratio: float  # width / height after the server-side crop
    aspect_ratio: str  # the frame Comfy renders
    heading: str | None  # the section it sits in (None for the cover)
    job: str  # what the art director should show


SLOTS: tuple[Slot, ...] = (
    Slot("cover", "Cover", "wide", 3.0, "21:9", None, "the client's world, calm and aspirational"),
    Slot("banner_overview", "Overview banner", "wide", 4.0, "21:9", "Overview & Objectives", "the client's operation as it runs today"),
    Slot("banner_issues", "Issues banner", "wide", 4.0, "21:9", "Issues You Face", "the friction the client feels"),
    Slot("banner_solutions", "Solutions banner", "wide", 4.0, "21:9", "Solutions That Define Success", "the change the solution brings"),
    Slot("concept_1", "Concept 1", "concept", 16 / 9, "16:9", "Solutions That Define Success", "one solution idea from the draft, as a clear visual metaphor"),
    Slot("concept_2", "Concept 2", "concept", 16 / 9, "16:9", "Solutions That Define Success", "a second, different solution idea, as a clear visual metaphor"),
)
BY_KEY: dict[str, Slot] = {slot.key: slot for slot in SLOTS}
SLOT_KEYS: tuple[str, ...] = tuple(BY_KEY)
CONCEPT_KEYS: tuple[str, ...] = ("concept_1", "concept_2")
BANNER_FOR_HEADING: dict[str, str] = {slot.heading: slot.key for slot in SLOTS if slot.key.startswith("banner_")}


def get(key: str) -> Slot:
    try:
        return BY_KEY[key]
    except KeyError:
        raise LookupError(f"Unknown visual slot: {key}") from None
