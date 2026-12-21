"""The visual_art_director agent config: Hermes profile, image model, resolution, style and candidates per slot."""

import json
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from sqlmodel import select

from app.core.config import COMFYUI_LOCAL_MODEL
from app.core.tenancy import organization_of
from app.models import AgentConfig
from app.services import hermes_client

AGENT_KEY = "visual_art_director"
AGENT_NAME = "Default Visual Art Director"
DEFAULT_SETTINGS = {
    "hermes_profile": "art-director",
    "image_model": COMFYUI_LOCAL_MODEL,
    "resolution": "2K",
    "style": "editorial_illustration",
    "candidates_per_slot": 2,
    "judge_profile": "cover-judge",
    "cover_judge_enabled": True,
    "cover_judge_max_retries": 2,
    "cover_judge_auto_retry": False,
}


class VisualConfig(BaseModel):
    hermes_profile: str = "art-director"
    image_model: str = COMFYUI_LOCAL_MODEL
    resolution: Literal["1K", "2K", "4K"] = "2K"
    style: str = "editorial_illustration"
    candidates_per_slot: int = Field(default=2, ge=1, le=4)
    judge_profile: str = "cover-judge"
    cover_judge_enabled: bool = True
    cover_judge_max_retries: int = Field(default=2, ge=0, le=5)
    cover_judge_auto_retry: bool = False


def load_config(session, organization_id=None) -> VisualConfig:
    """The active config merged over the defaults. ValueError when a value is out of range or unknown; RuntimeError
    when its profile (the art step's, and the judge's while the judge is on) is not attested and HERMES_REQUIRE_ATTESTATION is set."""
    cfg = load_renderer_config(session, organization_id)
    hermes_client.require_attested(cfg.hermes_profile, "art")
    if cfg.cover_judge_enabled:
        hermes_client.require_attested(cfg.judge_profile, "judge")
    return cfg


def load_renderer_config(session, organization_id=None) -> VisualConfig:
    """Validate the rendering options without starting or attesting any Hermes profile.

    Settings samples send a supplied scene directly to Comfy. Agent workflows use load_config.
    """
    from app.services.visuals.prompts import STYLE_PRESETS

    record = session.exec(
        select(AgentConfig)
        .where(AgentConfig.organization_id == (organization_id or organization_of(session)), AgentConfig.agent_key == AGENT_KEY, AgentConfig.is_active == True)
        .order_by(AgentConfig.updated_at.desc())
    ).first()
    try:
        stored = json.loads(record.settings_json) if record else {}
    except json.JSONDecodeError as exc:
        raise ValueError(f"The {AGENT_KEY} settings are not valid JSON") from exc
    # Old installations seeded an unscoped default with Gemini. Leave explicit workspace
    # overrides and previously queued candidates alone. No database rewrite on startup.
    if (record and record.organization_id is None and record.name == AGENT_NAME
            and isinstance(stored, dict) and stored.get("image_model") == "gemini-3-pro-image-preview"):
        stored.pop("image_model")
    try:
        cfg = VisualConfig.model_validate({**DEFAULT_SETTINGS, **(stored if isinstance(stored, dict) else {})})
    except ValidationError as exc:
        first = exc.errors()[0]
        raise ValueError(f"Invalid {AGENT_KEY} setting {'.'.join(map(str, first['loc']))}: {first['msg']}") from exc
    if cfg.style not in STYLE_PRESETS:
        raise ValueError(f"Unknown visual style: {cfg.style}")
    return cfg
