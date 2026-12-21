"""WS5 pure units: slot table, prompt assembly, the scene/caption guard and the art-director config."""

import json
import re
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

from app.models import AgentConfig
from app.services.visuals import config, guard, prompts, slots
from tests.visual_fixtures import make_engine

CLIENT = SimpleNamespace(company_name="Lighting Maintenance Inc.", legal_name="Lighting Maintenance, Inc.",
                         contact_name="Michael Yoder", website="https://www.lmi.com")
SCENE = "A commercial highway corridor at dusk with rows of roadway lights along a gently curving road."


def test_slots_are_in_document_order_with_their_frames() -> None:
    assert slots.SLOT_KEYS == ("cover", "banner_overview", "banner_issues", "banner_solutions", "concept_1", "concept_2")
    assert [s.aspect_ratio for s in slots.SLOTS] == ["21:9", "21:9", "21:9", "21:9", "16:9", "16:9"]
    assert [s.final_ratio for s in slots.SLOTS[:4]] == [3.0, 4.0, 4.0, 4.0]
    assert slots.BANNER_FOR_HEADING == {"Overview & Objectives": "banner_overview", "Issues You Face": "banner_issues",
                                        "Solutions That Define Success": "banner_solutions"}
    with pytest.raises(LookupError, match="Unknown visual slot"):
        slots.get("footer")


def test_prompt_wraps_the_scene_in_style_composition_and_negatives() -> None:
    text = prompts.build("banner_issues", "  Islands   drifting apart.  ", "editorial_illustration")
    blocks = text.split("\n\n")
    assert blocks[0] == prompts.STYLE_PRESETS["editorial_illustration"]
    assert blocks[1] == "Scene: Islands drifting apart."
    assert blocks[2] == prompts.COMPOSITION["wide"] and blocks[3] == prompts.NEGATIVES
    assert prompts.build("concept_1", "x", "editorial_illustration").split("\n\n")[2] == prompts.COMPOSITION["concept"]


def test_prompts_never_mention_cropping() -> None:
    for key in slots.SLOT_KEYS:
        assert not re.search(r"\b(crop|cropped|cropping|trim|trimmed|strip)\b", prompts.build(key, "x", "editorial_illustration"), re.I)


def test_a_style_text_leads_and_blank_text_is_the_default() -> None:
    """FB-23: build takes the workspace's style text (a preset key still stands for its text); the fixed rules follow."""
    blocks = prompts.build("cover", "x", "Loose  watercolour,\n soft light.").split("\n\n")
    assert blocks[0] == "Loose watercolour, soft light." and blocks[-1] == prompts.NEGATIVES
    assert prompts.build("cover", "x", "  ").split("\n\n")[0] == prompts.DEFAULT_STYLE_PROMPT


def test_a_clean_scene_passes() -> None:
    assert guard.check_scene(SCENE, CLIENT) == []


@pytest.mark.parametrize("scene, problem", [
    ("Too short.", "shorter than 40"),
    ("x" * 601, "longer than 600"),
    (SCENE + " Five hubs and 24/7 service.", "digits"),
    (SCENE + ' A sign reading "OPEN".', "quotation"),
    (SCENE + " See www.example.com today.", "web address"),
    (SCENE + " Contact ops@example.com now.", "web address"),
    (SCENE + " Trucks of Lighting Maintenance Inc. parked.", "Lighting Maintenance Inc."),
    (SCENE + " A note for Yoder on the desk.", "Yoder"),
    (SCENE + " Hoyack engineers at work.", "Hoyack"),
    (SCENE + " The LMI depot glows.", "lmi"),
])
def test_scene_problems(scene, problem) -> None:
    assert any(problem.lower() in p.lower() for p in guard.check_scene(scene, CLIENT))


def test_name_match_ignores_case_and_spacing() -> None:
    assert guard.check_scene(SCENE + " Vans of lighting   maintenance   INC. idle.", CLIENT)


@pytest.mark.parametrize("scene", [
    SCENE + " Trucks of Lighting Maintenance Inc parked.",
    SCENE + " Trucks of Lighting Maintenance, Inc parked.",
    SCENE + " Trucks of lighting maintenance inc parked.",
])
def test_name_match_ignores_punctuation(scene) -> None:
    assert guard.check_scene(scene, CLIENT)


def test_a_name_without_letters_blocks_nothing() -> None:
    assert guard.check_scene(SCENE, SimpleNamespace(company_name="&", legal_name=None, contact_name=None, website=None)) == []


def test_names_match_whole_words_only() -> None:
    assert guard.check_scene(SCENE + " An almighty sky over a calm almanac of roads.", CLIENT) == []


def test_without_a_client_only_hoyack_is_a_name() -> None:
    assert guard.name_terms(None) == ["Hoyack"]
    assert guard.check_scene(SCENE, None) == []


@pytest.mark.parametrize("caption, ok", [
    ("One record at the centre of every workflow", True),
    ("Billed within 3 days", True),
    ("ab", False),
    ("x" * 101, False),
    ("Saves $40k a year", False),
    ("**Bold** claim", False),
    ("Two\nlines", False),
])
def test_caption_rules(caption, ok) -> None:
    assert (guard.check_caption(caption) == []) is ok


def _session_with(settings: dict | None) -> Session:
    session = Session(make_engine())
    if settings is not None:
        session.add(AgentConfig(name="Art", agent_key=config.AGENT_KEY, settings_json=json.dumps(settings)))
        session.commit()
    return session


def test_config_defaults_without_a_row() -> None:
    cfg = config.load_config(_session_with(None))
    assert cfg.model_dump() == config.DEFAULT_SETTINGS


def test_config_overrides_and_ignores_unknown_keys() -> None:
    cfg = config.load_config(_session_with({"resolution": "4K", "candidates_per_slot": 3, "note": "x"}))
    assert cfg.resolution == "4K" and cfg.candidates_per_slot == 3 and cfg.hermes_profile == "art-director"


@pytest.mark.parametrize("settings", [{"resolution": "8K"}, {"candidates_per_slot": 5}, {"style": "watercolour"}])
def test_invalid_config_raises(settings) -> None:
    with pytest.raises(ValueError):
        config.load_config(_session_with(settings))


def test_seed_creates_the_config_once(monkeypatch) -> None:
    import app.core.db as db

    engine = make_engine()
    monkeypatch.setattr(db, "engine", engine)
    db._ensure_visual_agent_config()
    db._ensure_visual_agent_config()
    with Session(engine) as session:
        rows = session.exec(select(AgentConfig).where(AgentConfig.agent_key == config.AGENT_KEY)).all()
    assert len(rows) == 1 and json.loads(rows[0].settings_json) == config.DEFAULT_SETTINGS


def test_old_global_seed_follows_new_default_but_explicit_workspace_model_is_preserved():
    from uuid import uuid4

    org = uuid4()
    old = json.dumps({"image_model": "gemini-3-pro-image-preview", "candidates_per_slot": 3})
    with Session(make_engine()) as session:
        for scope in (None, org):
            session.add(AgentConfig(name=config.AGENT_NAME, agent_key=config.AGENT_KEY,
                                    organization_id=scope, settings_json=old))
        session.commit()
        default = config.load_config(session)
        assert default.image_model == "qwen_image_2.1_bf16.safetensors"
        assert default.candidates_per_slot == 3
        assert config.load_config(session, org).image_model == "gemini-3-pro-image-preview"
