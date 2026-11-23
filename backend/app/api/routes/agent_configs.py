import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import AgentConfig
from app.schemas.agent_config import AgentConfigCreate, AgentConfigRead, AgentConfigUpdate
from app.services.company_profile import AGENT_KEY as PROFILE_AGENT_KEY

router = APIRouter(prefix="/agent-configs", tags=["agent-configs"])

_NOT_A_CONFIG = "company_profile is no longer an agent config. Change these settings through /settings."


def _refuse_company_profile(agent_key: str | None) -> None:
    if agent_key == PROFILE_AGENT_KEY:
        raise HTTPException(status_code=400, detail=_NOT_A_CONFIG)


@router.post("", response_model=AgentConfigRead)
def create_agent_config(payload: AgentConfigCreate, session: SessionDep) -> AgentConfig:
    _refuse_company_profile(payload.agent_key)
    _validate_json(payload.settings_json)
    config = AgentConfig.model_validate(payload)
    session.add(config)
    _commit_unique(session)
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
    _refuse_company_profile(data.get("agent_key"))
    if "settings_json" in data:
        _validate_json(data["settings_json"])
    for key, value in data.items():
        setattr(config, key, value)
    config.updated_at = datetime.now(timezone.utc)
    session.add(config)
    _commit_unique(session)
    session.refresh(config)
    return config


def _commit_unique(session: SessionDep) -> None:
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail="agent_key already exists") from exc


def _validate_json(value: str) -> None:
    try:
        json.loads(value or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"settings_json must be valid JSON: {exc}") from exc
