import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import AgentConfig
from app.schemas.agent_config import AgentConfigCreate, AgentConfigRead, AgentConfigUpdate

router = APIRouter(prefix="/agent-configs", tags=["agent-configs"])


@router.post("", response_model=AgentConfigRead)
def create_agent_config(payload: AgentConfigCreate, session: SessionDep) -> AgentConfig:
    _validate_json(payload.settings_json)
    config = AgentConfig.model_validate(payload)
    session.add(config)
    session.commit()
    session.refresh(config)
    return config


@router.get("", response_model=list[AgentConfigRead])
def list_agent_configs(session: SessionDep) -> list[AgentConfig]:
    return list(session.exec(select(AgentConfig).order_by(AgentConfig.agent_key, AgentConfig.name)).all())


@router.patch("/{config_id}", response_model=AgentConfigRead)
def update_agent_config(config_id: UUID, payload: AgentConfigUpdate, session: SessionDep) -> AgentConfig:
    config = session.get(AgentConfig, config_id)
    if config is None:
        raise HTTPException(status_code=404, detail="Agent config not found")
    data = payload.model_dump(exclude_unset=True)
    if "settings_json" in data:
        _validate_json(data["settings_json"])
    for key, value in data.items():
        setattr(config, key, value)
    config.updated_at = datetime.now(timezone.utc)
    session.add(config)
    session.commit()
    session.refresh(config)
    return config


def _validate_json(value: str) -> None:
    try:
        json.loads(value or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"settings_json must be valid JSON: {exc}") from exc
