import time
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from app.models import AgentConfig
from app.models.adversarial import ReviewLease
from app.schemas.adversarial import PanelConfig

QUARANTINED = 1e19  # a quarantined lease never expires: its expires_at is at least this


def refresh_expected_models(cfg: PanelConfig) -> PanelConfig:
    """Return `cfg` with each seat's expected_model set from the fresh manifest when that profile is attested.

    The stored row is left as it is. A profile the manifest does not attest keeps the model already on the seat
    (the merged harness, for a config built from default_reviewers). Preflight still fails that seat.
    """
    from app.services import hermes_client

    reviewers = []
    changed = False
    for reviewer in cfg.reviewers:
        record = hermes_client.manifest_profile(reviewer.profile)
        model = record.get("model") if isinstance(record, dict) else None
        if isinstance(model, str) and model.strip() and model.strip() != reviewer.expected_model:
            reviewers.append(reviewer.model_copy(update={"expected_model": model.strip()}))
            changed = True
        else:
            reviewers.append(reviewer)
    if not changed:
        return cfg
    return cfg.model_copy(update={"reviewers": reviewers})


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
        cfg = PanelConfig(**values, enabled=False)
    return refresh_expected_models(cfg)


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
        return bool(lease and lease.expires_at >= QUARANTINED)


def quarantine(engine, key, owner):
    with Session(engine) as s:
        s.execute(
            update(ReviewLease)
            .where(ReviewLease.key == key, ReviewLease.owner == owner)
            .values(expires_at=1e20)
        )
        s.commit()


def slot_key(base, slot):
    return f"{base}:{slot}"


def acquire_slot(engine, base, owner, seconds, slots):
    """Take the first free numbered slot `base:0` .. `base:<slots-1>` and answer its key, or None when every slot is held."""
    for slot in range(slots):
        key = slot_key(base, slot)
        if acquire(engine, key, owner, seconds):
            return key
    return None


def quarantined_keys(session, base):
    """Every quarantined key of `base`: the bare key (from before slots) and any numbered slot, whatever the cap is now,
    so lowering the cap never hides a quarantine left on a higher slot."""
    rows = session.exec(
        select(ReviewLease).where(
            ReviewLease.key.startswith(base), ReviewLease.expires_at >= QUARANTINED
        )
    ).all()
    return [
        r.key
        for r in rows
        if r.key == base or (r.key.startswith(base + ":") and r.key[len(base) + 1:].isdigit())
    ]


def quarantined_any(engine, base, slots):
    """True when any slot of `base` is quarantined: one uncertain call quarantines the whole profile. `slots` is the
    current cap; a slot at or above it (left by a higher cap) and the bare pre-slot key count as well."""
    with Session(engine) as s:
        return bool(quarantined_keys(s, base))


def held_keys(session, keys):
    """The keys among `keys` whose lease an owner holds now (unexpired; a quarantine counts as held)."""
    if not keys:
        return set()
    return set(session.exec(
        select(ReviewLease.key).where(ReviewLease.key.in_(keys), ReviewLease.expires_at >= time.time())
    ).all())
