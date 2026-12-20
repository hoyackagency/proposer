import logging
import time
from datetime import timezone
from sqlalchemy import delete, func, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from app.core.tenancy import organization_of
from app.models import AgentConfig
from app.models.adversarial import ReviewAttempt, ReviewJob, ReviewLease
from app.schemas.adversarial import PanelConfig

LOG = logging.getLogger(__name__)
_default_failure_logged = False  # a failed plan read is said once per process: the worker asks every few seconds
NO_PLAN = "none"  # the plan key of a workspace with no plan in force (no subscription, or a failed payment)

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


def platform_default(organization_id) -> PanelConfig:
    """The review configuration a workspace gets when it has none of its own (phase 3, plan 08: D-04, BILL-12).

    Today's default, review disabled, except when the platform setting ``adversarial_default_plans`` (environment
    variable ADVERSARIAL_DEFAULT_PLANS, empty by default) names the workspace's plan key: then review is enabled, with
    automatic review of each draft. All of these must hold, else the answer is today's disabled default:

    * the setting is not empty (the default, and the staging value until the owner decides);
    * the call names a workspace (the operator routes ask without one and are internal);
    * the workspace is not internal (an internal workspace configures its own panel);
    * its plan in force, read through app.core.auth.organization_entitlement, is not ``none`` and its key is in the
      setting by exact equality (the legacy lifetime plan ``founders`` is not ``founder``), and the plan's
      ``adversarial_reviews`` limit is not 0 (an absent key means the feature is included, as for every plan limit).

    A plan that cannot be read (a database error, a limit that is not a whole number) never enables review: it is
    answered as disabled and logged once at warning level, without the workspace's id or the error's text."""
    global _default_failure_logged
    from app.core import auth
    from app.core.config import adversarial_default_plans

    keys = adversarial_default_plans()
    if organization_id is None or not keys:
        return PanelConfig()
    try:
        if auth.is_internal(organization_id):
            return PanelConfig()
        plan = auth.organization_entitlement(organization_id)
        if plan is None or plan.key == NO_PLAN or plan.key not in keys or plan.limit("adversarial_reviews") == 0:
            return PanelConfig()
    except Exception as exc:
        if not _default_failure_logged:
            _default_failure_logged = True
            LOG.warning("adversarial.default_unavailable: the plan of a workspace could not be read (%s); review "
                        "stays disabled for workspaces without a configuration of their own", type(exc).__name__)
        return PanelConfig()
    return _with_attested_context(PanelConfig(enabled=True))


def _with_attested_context(cfg: PanelConfig) -> PanelConfig:
    """`cfg` with context_window_tokens raised to the smallest context the fresh manifest attests across every seat
    (phase 6, plan 16). Unchanged unless every seat is attested with a positive integer above the current value; capped
    at the schema maximum. The transport measures each request's UTF-8 bytes against this value, so the schema default
    (32768) refused a Founder draft on reviewers attested at 65536. The preflight still refuses a seat attested below
    it. Only the platform default uses this: a stored configuration keeps the context its operator set."""
    from app.services import hermes_client

    attested = []
    for reviewer in cfg.reviewers:
        record = hermes_client.manifest_profile(reviewer.profile)
        value = record.get("context_tokens") if isinstance(record, dict) else None
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            return cfg
        attested.append(value)
    ceiling = next(m.le for m in PanelConfig.model_fields["context_window_tokens"].metadata if hasattr(m, "le"))
    context = min([*attested, ceiling])
    if not attested or context <= cfg.context_window_tokens:
        return cfg
    return cfg.model_copy(update={"context_window_tokens": context})


def _stored(session, organization_id=None):
    """The workspace's stored review configuration row, or None."""
    return session.exec(
        select(AgentConfig)
        .where(
            AgentConfig.organization_id == (organization_id or organization_of(session)), AgentConfig.agent_key == "proposal_adversarial_panel",
            AgentConfig.is_active == True,
        )
        .order_by(AgentConfig.updated_at.desc())
    ).first()


def has_stored_config(session, organization_id=None) -> bool:
    """Whether the workspace has a review configuration of its own (a stored row). Without one it has the platform
    default (``platform_default``), which follows the workspace's plan and the platform setting, not an operator's
    decision about this workspace."""
    return _stored(session, organization_id) is not None


def config(session, organization_id=None):
    """The workspace's review configuration: its stored row, else the platform default (``platform_default``). A stored
    row always wins, in both directions, and the default is never stored."""
    record = _stored(session, organization_id)
    cfg = (
        PanelConfig.model_validate_json(record.settings_json)
        if record
        else platform_default(organization_id)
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


def quarantined_profiles(session) -> list[dict]:
    """Every quarantined reviewer seat, by profile name, for the status report: how many of its leases carry the
    quarantine (numbered slots and the bare key from before slots) and when its last recorded call ended. That is
    normally the uncertain call, since a quarantined seat starts nothing after it, but a call another panel already
    had running on a second slot can end later; None when no attempt is on record."""
    prefix = "profile:"
    rows = session.exec(
        select(ReviewLease).where(ReviewLease.key.startswith(prefix), ReviewLease.expires_at >= QUARANTINED)
    ).all()
    slots: dict[str, int] = {}
    for row in rows:
        name = row.key[len(prefix):]
        base, _, tail = name.rpartition(":")
        if base and tail.isdigit():
            name = base
        if ":" in name:
            continue  # not a seat's own lease (a per-panel shot lease is never quarantined)
        slots[name] = slots.get(name, 0) + 1
    scoped = session.exec(
        select(ReviewLease).where(ReviewLease.key.startswith(SCOPED_PREFIX), ReviewLease.expires_at >= QUARANTINED)
    ).all()
    targets: dict[str, set[str]] = {}
    for row in scoped:
        target, _, rest = row.key[len(SCOPED_PREFIX):].partition(":")
        name, _, tail = rest.rpartition(":")
        if not name or not tail.isdigit() or ":" in name:
            continue
        slots[name] = slots.get(name, 0) + 1
        targets.setdefault(name, set()).add(target)
    seats = []
    for name in sorted(slots):
        ended = session.exec(
            select(func.max(ReviewAttempt.completed_at)).join(ReviewJob).where(ReviewJob.profile == name)
        ).one()
        if ended is not None and ended.tzinfo is None:
            ended = ended.replace(tzinfo=timezone.utc)
        seat = {"profile": name, "slots": slots[name], "since": ended.isoformat() if ended else None}
        if name in targets:
            # A count only: this report reaches tenant-facing status routes, so it never names another workspace's
            # membership. The keys themselves are for the operator (scoped_quarantined_keys, the recovery script).
            seat["runtimes"] = len(targets[name])
        seats.append(seat)
    return seats


SCOPED_PREFIX = "profile@"


def seat_base(profile, target=None):
    """The lease base of one reviewer seat. With a runtime target (the proposal owner's membership in runtime-gateway
    mode) the seat is scoped to that runtime, `profile@<target>:<profile>`, so an uncertain call on one workspace's
    runtime quarantines that runtime's seat only (10.1-10). Without one it is the environment-wide `profile:<profile>`,
    which is also the shape every lease had before runtime scoping."""
    return f"{SCOPED_PREFIX}{target}:{profile}" if target else "profile:" + profile


def seat_quarantined(engine, profile, target, slots):
    """True when the seat is quarantined on its runtime target, or by an environment-wide key: a quarantine written
    before runtime scoping (or without a target) still stops every runtime's seat until an operator recovers it."""
    bases = {seat_base(profile), seat_base(profile, target)}
    return any(quarantined_any(engine, base, slots) for base in sorted(bases))


def scoped_quarantined_keys(session, profile):
    """Every quarantined runtime-scoped key of `profile`, on any target (for recovery and the status report)."""
    rows = session.exec(
        select(ReviewLease).where(ReviewLease.key.startswith(SCOPED_PREFIX), ReviewLease.expires_at >= QUARANTINED)
    ).all()
    out = []
    for r in rows:
        _, _, rest = r.key.partition(":")
        name, _, tail = rest.rpartition(":")
        if name == profile and tail.isdigit():
            out.append(r.key)
    return sorted(out)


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
