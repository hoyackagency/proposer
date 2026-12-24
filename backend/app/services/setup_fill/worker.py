"""Member-bound setup jobs. Only the worker thread touches its session. Pool threads only contact the gateway."""
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, text
from sqlmodel import Session, select

from app.core import tenancy
from app.core.config import get_settings
from app.models import Campaign, SetupFill
from app.schemas.setup_fill import SetupSectionRead
from app.services import llm_roles, runtime_resolver
from app.services.settings_store import get_org_settings
from app.services.setup_fill import batch, extractor, grounding, jobs, zero
from app.services.setup_fill.sections import SECTIONS

LOG = logging.getLogger(__name__)
_RETRY = timedelta(seconds=15)
_PATHS = ("model", "website", "batch")
_FAILURE = "Your assistant could not read this file. Try again or paste a reply from your own AI."
_TIMEOUT = "Your assistant did not start in time. Try again in a few minutes, or paste your text as a reply from your own AI."


def _now():
    return datetime.now(UTC)


def recover(engine):
    with Session(engine) as session:
        for row in session.exec(select(SetupFill).where(SetupFill.path.in_(_PATHS), SetupFill.status == "running")):
            work = row.result_json.get("work") if row.path == "batch" else None
            if work and len(work["done"]) > work.get("started", 0):
                row.attempts = 0  # only restarts without progress count
            if work and row.attempts and not work.get("last"):
                # What was read is kept: the next start only puts it together.
                row.result_json = {**row.result_json, "work": {**work, "last": True}}
                row.status, row.updated_at = "queued", _now()
            elif row.attempts:
                jobs.fail(session, row, "Interrupted by a restart. Start the fill again.")
            else:
                row.attempts = 1
                row.status = "queued"
                row.updated_at = _now()
                # Keep inline website evidence and what was already read, across a restart.
                if row.path == "model":
                    row.result_json = {}
        session.commit()


def _claim(session):
    now = _now()
    busy = select(SetupFill.membership_id).where(SetupFill.path.in_(_PATHS),
                                                SetupFill.status.in_(("running", "waiting")))
    query = select(SetupFill).where(SetupFill.path.in_(_PATHS), or_(
        and_(SetupFill.status == "queued", SetupFill.membership_id.not_in(busy)),
        and_(SetupFill.status == "waiting", SetupFill.updated_at <= now - _RETRY)
    )).order_by(SetupFill.created_at, SetupFill.id).limit(1).with_for_update(skip_locked=True)
    row = session.exec(query).first()
    if row is not None:
        row.status = "running"
        row.started_at = row.started_at or now
        row.updated_at = now
        session.commit()
    return row


def _one(binding, group, source, profile):
    with runtime_resolver.bound(binding):
        return extractor.extract_section(group, source, profile)


def _section(key, state):
    section = SECTIONS[key]
    return SetupSectionRead(id=key, step=section.step, title=section.title, state=state)


def _publish(session, row, states, warnings):
    row.result_json = {**row.result_json, "sections": [section.model_dump(mode="json") for section in states.values()]}
    row.warnings = list(warnings)
    row.updated_at = _now()
    session.commit()


def _extract(session, row):
    groups = extractor.groups(row.scope, with_defaults=True)
    # Read beside the services without having been asked for: it is shown only when the text says something of it.
    extra = {key for group in groups for key in group} - {key for group in extractor.groups(row.scope) for key in group}
    states = {key: _section(key, "pending") for group in groups for key in group if key not in extra}
    ready = {item.id: item for item in jobs.read(row).sections if item.state == "ready"}
    states.update(ready)
    groups = [tuple(key for key in group if key not in ready) for group in groups]
    groups = [group for group in groups if set(group) - extra]
    warnings = list(row.warnings)
    if row.source_chars > extractor.MAX_SOURCE and "Only the first 160,000 characters were read." not in warnings:
        warnings.append("Only the first 160,000 characters were read.")
    profile = llm_roles.profile_for("setup", session=session)
    if profile != "setup-extractor":
        raise ValueError("Unexpected extraction profile")
    settings = get_org_settings(session, row.organization_id)
    offerings = session.exec(select(Campaign.id, Campaign.offering_key, Campaign.name, Campaign.updated_at)
                             .where(Campaign.kind == "offering")).all() if "services.offerings" in states else ()
    _publish(session, row, states, warnings)
    completed = len(ready)
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="setup-section") as pool:
        binding = runtime_resolver.current_binding()
        pending = {pool.submit(_one, binding, group, row.source_text, profile): group for group in groups if group}
        for result in as_completed(pending):
            group = pending[result]
            try:
                findings = result.result()
                if "services.commercial" in group and row.source_kind == "paste" and (said := zero.written(row.source_text)):
                    other = findings.get(zero.RATE)
                    findings[zero.RATE] = grounding.Finding(0, said, "high", other and f"The text also gives a rate of {other.value:g}.")
                sections = extractor.propose(findings, group, settings, offerings, warnings)
            except Exception:  # noqa: BLE001 -- the worker must redact all failure details
                # Gateway and validation errors can contain the source text. Never log or store their details.
                for key in group:
                    if key in extra:
                        continue
                    states[key] = _section(key, "failed")
                    warnings.append(f"Could not read {SECTIONS[key].title}. Try that section again.")
            else:
                completed += 1
                for key in group:
                    if key not in extra:
                        states[key] = _section(key, "empty")
                for section in sections:
                    states[section.id] = section
            _publish(session, row, states, warnings)
    if completed:
        jobs.complete(session, row, states.values(), warnings)
    else:
        jobs.fail(session, row, _FAILURE)


def tick(engine):
    if not get_settings().setup_fill_worker_enabled or not runtime_resolver.gateway_enabled():
        return False
    with Session(engine, expire_on_commit=False) as session:
        row = _claim(session)
        if row is None:
            return False
        tenancy.scope(session, row.organization_id, row.membership_id)
        try:
            with runtime_resolver.bind_membership(row.organization_id, row.membership_id):
                runtime_resolver.wait_until_running(row.organization_id, row.membership_id, wait=False)
                batch.read(session, row, _FAILURE) if row.path == "batch" else _extract(session, row)
        except (runtime_resolver.RuntimeNotRunning, runtime_resolver.RuntimeUnbound):
            now = _now()
            row.waiting_since = row.waiting_since or now
            # SQLite can return the UTC instant without tzinfo. PostgreSQL preserves the offset.
            start = row.waiting_since
            if start.tzinfo is None:
                start = start.replace(tzinfo=UTC)
            if (now - start).total_seconds() >= get_settings().setup_fill_wait_for_assistant_seconds:
                jobs.fail(session, row, _TIMEOUT)
            else:
                row.status = "waiting"
                row.updated_at = now
        except Exception:  # noqa: BLE001 -- the worker must redact all failure details
            session.rollback()
            jobs.fail(session, row, _FAILURE)
        session.commit()
        return True


@contextmanager
def _leader(engine):
    # A rolling deploy must not recover the previous process's in-flight job.
    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect() as connection:
        acquired = connection.scalar(text("SELECT pg_try_advisory_lock(hashtext('setup-fill-worker'))"))
        connection.commit()
        try:
            yield acquired
        finally:
            if acquired:
                connection.execute(text("SELECT pg_advisory_unlock(hashtext('setup-fill-worker'))"))
                connection.commit()


def run_worker(engine, stop):
    while not stop.is_set():
        try:
            with _leader(engine) as acquired:
                if acquired:
                    recover(engine)
                    while not stop.is_set():
                        if not tick(engine):
                            stop.wait(2)
        except Exception:  # noqa: BLE001 -- the worker must redact all failure details
            LOG.warning("Setup worker paused. Retrying shortly.")
        stop.wait(5)
