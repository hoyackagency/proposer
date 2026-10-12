import time
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from app.models import AgentConfig
from app.models.adversarial import ReviewLease
from app.schemas.adversarial import PanelConfig


def config(session):
    record = session.exec(
        select(AgentConfig)
        .where(
            AgentConfig.agent_key == "proposal_adversarial_panel",
            AgentConfig.is_active == True,
        )
        .order_by(AgentConfig.updated_at.desc())
    ).first()
    cfg = (
        PanelConfig.model_validate_json(record.settings_json)
        if record
        else PanelConfig()
    )

    if cfg.schema_version == "1.0":
        # Expanding the registry invalidates prior approval. Require preflight and
        # explicit enabling of the new routes; never silently drop new reviewers.
        values = cfg.model_dump(exclude={"reviewers", "schema_version", "enabled"})
        values["token_budget"] = max(values["token_budget"], 1500000)
        return PanelConfig(**values, enabled=False)
    return cfg


def acquire(engine, key, owner, seconds):
    with Session(engine) as s:
        result = s.execute(
            update(ReviewLease)
            .where(ReviewLease.key == key, ReviewLease.expires_at < time.time())
            .values(owner=owner, expires_at=time.time() + seconds)
        )
        if result.rowcount:
            s.commit()
            return True
        try:
            s.add(ReviewLease(key=key, owner=owner, expires_at=time.time() + seconds))
            s.commit()
            return True
        except IntegrityError:
            s.rollback()
            return False


def release(engine, key, owner):
    with Session(engine) as s:
        s.execute(
            delete(ReviewLease).where(
                ReviewLease.key == key, ReviewLease.owner == owner
            )
        )
        s.commit()


def renew(engine, key, owner, seconds):
    with Session(engine) as s:
        result = s.execute(
            update(ReviewLease)
            .where(
                ReviewLease.key == key,
                ReviewLease.owner == owner,
                ReviewLease.expires_at >= time.time(),
            )
            .values(expires_at=time.time() + seconds)
        )
        s.commit()
        return bool(result.rowcount)


def quarantined(engine, key):
    with Session(engine) as s:
        lease = s.get(ReviewLease, key)
        return bool(lease and lease.expires_at >= 1e19)


def quarantine(engine, key, owner):
    with Session(engine) as s:
        s.execute(
            update(ReviewLease)
            .where(ReviewLease.key == key, ReviewLease.owner == owner)
            .values(expires_at=1e20)
        )
        s.commit()
