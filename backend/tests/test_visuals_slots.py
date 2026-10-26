"""One active visual slot (the cover); the five retired keys stay readable for the proposals that have them."""

import pytest

from app.services.visuals import slots

RETIRED = ("banner_overview", "banner_issues", "banner_solutions", "concept_1", "concept_2")


def test_active_keys_is_cover_only() -> None:
    assert slots.ACTIVE_KEYS == ("cover",)
    assert slots.LEGACY_KEYS == RETIRED
    assert [slot.key for slot in slots.active_slots()] == ["cover"]
    assert slots.active_slots()[0].final_ratio == 3.0 and slots.active_slots()[0].aspect_ratio == "21:9"
    # the six definitions stay for reads: stored rows of older proposals resolve, unknown keys still do not
    assert len(slots.SLOTS) == 6 and slots.SLOT_KEYS == ("cover", *RETIRED) and set(slots.BY_KEY) == set(slots.SLOT_KEYS)
    assert slots.get("concept_1").kind == "concept" and slots.get("banner_issues").heading == "Issues You Face"
    with pytest.raises(LookupError, match="Unknown visual slot"):
        slots.get("footer")
