"""Offering profile validation: planning kinds against the catalog, key pattern, experience entries."""

import pytest
from pydantic import ValidationError

from app.schemas.company_profile import ExperienceEntry
from app.schemas.offering import OfferingCreate, OfferingPlanning, OfferingProfile, OfferingStructure


def test_planning_rejects_unknown_kind_and_register_without_plan():
    with pytest.raises(ValidationError):
        OfferingPlanning(enabled=True, kinds=["not_a_kind"])
    with pytest.raises(ValidationError):
        OfferingPlanning(enabled=True, kinds=["jira_register"])
    # catalog dependencies are soft (R1): a partial upstream list validates
    ok = OfferingPlanning(enabled=True, kinds=["brd", "nfr", "backend", "jira_plan", "jira_register"],
                          methodology="story_points")
    assert ok.kinds[-1] == "jira_register"


def test_planning_rejects_story_points_without_jira_plan():
    with pytest.raises(ValidationError):
        OfferingPlanning(enabled=True, kinds=["brd"], methodology="story_points")
    # disabled planning does not need the plan
    assert OfferingPlanning(enabled=False, kinds=["brd"], methodology="story_points").enabled is False
    assert OfferingPlanning(enabled=True, kinds=["jira_plan"], methodology="story_points")


@pytest.mark.parametrize("key,ok", [("Greenfield", False), ("a", False), ("ab", True), ("data_pipelines", True),
                                    ("1abc", False), ("a" * 64, True), ("a" * 65, False)])
def test_offering_key_pattern(key, ok):
    if ok:
        assert OfferingProfile(key=key).key == key
    else:
        with pytest.raises(ValidationError):
            OfferingProfile(key=key)


def test_profile_defaults_and_structure_reuse():
    p = OfferingProfile(key="greenfield")
    assert p.review_gate_default is False and p.planning.enabled is False and p.structure is None
    structure = OfferingStructure(version=1, can_do_mode="direct", moves=[{"id": "can_do", "instruction": "x"}])
    assert structure.moves[0].id == "can_do"
    with pytest.raises(ValidationError):
        OfferingStructure(version=1, can_do_mode="direct", moves=[])
    create = OfferingCreate(name="Greenfield", profile=OfferingProfile(key="greenfield", structure=structure))
    assert create.profile.key == "greenfield"


def test_experience_entry_offerings_defaults_empty_and_round_trips():
    base = dict(id="a-1", title="T", client_type="SaaS", summary="s")
    assert ExperienceEntry(**base).offerings == []
    e = ExperienceEntry(**base, offerings=["greenfield", "data_pipelines"])
    assert ExperienceEntry.model_validate(e.model_dump()).offerings == ["greenfield", "data_pipelines"]


def test_planning_rejects_duplicate_kinds():
    with pytest.raises(ValidationError, match="repeat"):
        OfferingPlanning(enabled=True, kinds=["brd", "brd"])
    with pytest.raises(ValidationError):
        OfferingPlanning(enabled=True, kinds=["jira_plan", "brd", "jira_plan"], methodology="story_points")
