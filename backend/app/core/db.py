from collections.abc import Generator

import json
import logging
import time
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import Request
from sqlalchemy import Engine, event, make_url
from sqlalchemy.orm import object_session
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.config import get_settings
from app.models import AgentConfig, Campaign

LOGGER = logging.getLogger(__name__)
settings = get_settings()


def _enforce_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def make_engine(database_url: str, **engine_kwargs: Any) -> Engine:
    """The engine factory: the application and the shared test fixtures build their engines here (WS15).

    pool_pre_ping is always on and is not a parameter: a pooled connection the server has closed (a Postgres restart,
    an idle timeout) is tested and replaced before it is handed out, instead of failing the first request after the
    outage. SQLite ignores it.

    A SQLite engine also gets check_same_thread=False (requests run on worker threads), merged under any connect_args
    the caller passes, and PRAGMA foreign_keys=ON on every connection it opens. SQLite checks foreign keys, and runs
    ON DELETE actions, only on connections that ask; without the pragma a SQLite database accepts an orphan row that
    Postgres rejects and skips a cascade that Postgres performs. Every other database gets the caller's connect_args
    as they are.
    """
    is_sqlite = make_url(database_url).get_backend_name() == "sqlite"
    connect_args = {"check_same_thread": False} if is_sqlite else {}
    connect_args.update(engine_kwargs.pop("connect_args", None) or {})
    engine = create_engine(database_url, **{**engine_kwargs, "connect_args": connect_args, "pool_pre_ping": True})
    if is_sqlite:
        event.listen(engine, "connect", _enforce_sqlite_foreign_keys)
    return engine


engine = make_engine(settings.database_url)


def alembic_config() -> Config:
    """The Alembic configuration: backend/alembic.ini (/app/alembic.ini in the image) and the alembic/ beside it.

    The ini's prepend_sys_path lets the CLI import the app from any working directory. In process the app is already
    imported, so it is dropped: every command would otherwise put backend/ on sys.path once more.
    """
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.set_main_option("prepend_sys_path", "")
    return config


def run_migrations(engine: Engine) -> None:
    """Upgrade the database to the newest revision in process, in one transaction, and log one db.migrate line.

    The connection of an engine.begin() block is handed to alembic/env.py, whose begin_transaction() joins it, so the
    revisions commit together or not at all (Postgres DDL is transactional): a failed upgrade leaves the database as it
    was. A database already at head costs a version read. The line names the revision before and after, and the
    seconds taken, also when there was nothing to do.
    """
    config = alembic_config()
    started = time.perf_counter()
    with engine.begin() as connection:
        version = MigrationContext.configure(connection)  # reads alembic_version afresh on every call
        before = version.get_current_revision()
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
        after = version.get_current_revision()
    LOGGER.info("db.migrate from=%s to=%s seconds=%.2f", before or "none", after, time.perf_counter() - started)


def check_schema_current(engine: Engine) -> None:
    """Refuse to start on a Postgres database that is not at this build's head (PROPOSER_RUN_MIGRATIONS=0: the
    migrate service upgrades it, never the app). Reads only alembic_version; changes nothing."""
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    with engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
    if current != head:
        raise RuntimeError(
            f"The database is at revision {current or 'none'} and this build needs {head}: run the migrate service "
            "first (PROPOSER_RUN_MIGRATIONS=0)."
        )
    LOGGER.info("db.schema_current revision=%s (migrations run by the migrate service)", head)


def init_db(engine: Engine | None = None) -> None:
    """Bring the schema up to the models, then seed the defaults. The app lifespan calls it at startup.

    Postgres is migrated: run_migrations upgrades it to head, and the revisions under backend/alembic/versions are the
    only thing that changes its schema (the baseline recognises a database from before Alembic). Any other database,
    in practice the SQLite of the unit suite and of a host dev server, is built from the models with create_all and
    never runs Alembic. The engine's dialect decides, never settings.database_url. With PROPOSER_RUN_MIGRATIONS=0
    (staging, where the migrate service owns the schema) Postgres is only checked to be at head (check_schema_current).

    engine defaults to the module engine as it is at call time, so a test that patches db.engine is honoured; the
    seeders open their sessions on the module engine.
    """
    if engine is None:
        engine = globals()["engine"]  # the module engine, looked up now (the parameter shadows its name)
    if engine.dialect.name == "postgresql":
        if get_settings().proposer_run_migrations:
            run_migrations(engine)
        else:
            check_schema_current(engine)
    else:
        SQLModel.metadata.create_all(engine)
    _ensure_default_campaigns()
    _ensure_default_agent_configs()
    _ensure_visual_agent_config()
    _ensure_thunderstaff_seeds()
    # After the agent configs: the settings seed reads the active proposal_writer config's pace and short-bid cutoff.
    _ensure_settings()


def _ensure_default_campaigns() -> None:
    with Session(engine) as session:
        existing = session.exec(select(Campaign).where(Campaign.name == "AI Automation")).first()
        if existing is not None:
            return
        campaign = Campaign(
            name="AI Automation",
            description="Deploy AI harnesses and agentic skills into business workflows.",
            philosophy=(
                "Start with a practical first workflow, install the base AI harness, connect only the systems required for the skill, "
                "then design and iterate each skill as a controlled delivery unit."
            ),
            tools_json=json.dumps(["CrewAI", "Microsoft 365", "Teams", "SharePoint", "Excel", "Outlook", "QuickBooks"]),
            workflow_schema_json=json.dumps(
                {
                    "base_harness_setup_hours_per_agent": 4,
                    "system_connection_hours_each": 2,
                    "workflow_design_hours_per_skill": 4,
                    "skill_build_hours_each": 8,
                    "iteration_hours_each": 6,
                    "default_iteration_count": 1,
                }
            ),
            pricing_schema_json=json.dumps(
                {
                    "pricing_methods": ["auto", "t_and_m", "fixed_price", "value_pricing", "subscription", "license"],
                    "default_weekly_hours": 15,
                    "client_facing_columns": ["Milestone", "Scope", "Hours", "Estimate", "Notes"],
                }
            ),
            voice_and_tone=(
                "Founder-led, practical, and confident. Speak plainly about real workflows, avoid hype, "
                "and frame automation as controlled, incremental delivery the client stays in charge of."
            ),
            win_themes_json=json.dumps(
                [
                    "Practical first workflow before broad rollout",
                    "Controlled, auditable delivery units instead of a black-box build",
                    "Connect only the systems the skill needs, nothing speculative",
                    "Founder-led delivery with direct accountability",
                ]
            ),
            target_client_profile=(
                "Small to mid-sized operators drowning in manual, repetitive back-office work across Microsoft 365 "
                "and finance tools, whose owner or ops lead wants automation without a heavy IT project."
            ),
            default_deliverables_json=json.dumps(
                [
                    "Base AI harness installed and configured",
                    "Required system connections for the first skill",
                    "One designed and iterated automation skill",
                    "Handoff notes and a path for the next skill",
                ]
            ),
            default_exclusions_json=json.dumps(
                [
                    "Downstream reporting dashboards unless explicitly scoped",
                    "Data migration or cleanup of historical records",
                    "Third-party integrations beyond the systems named in scope",
                ]
            ),
            default_pricing_table_json=json.dumps(
                [
                    {"milestone": "Base AI Harness Setup", "scope": "Install and configure the base agent harness", "hours": 4, "estimate": 500, "notes": "Per agent"},
                    {"milestone": "System Connections", "scope": "Connect the systems required for the first skill", "hours": 4, "estimate": 500, "notes": "~2 hrs per system"},
                    {"milestone": "Workflow Design", "scope": "Design the first automation skill workflow", "hours": 4, "estimate": 500, "notes": "Per skill"},
                    {"milestone": "Skill Build", "scope": "Build the first automation skill", "hours": 8, "estimate": 1000, "notes": "Per skill"},
                    {"milestone": "Iteration", "scope": "One controlled iteration turn", "hours": 6, "estimate": 750, "notes": "Adjust to feedback"},
                ]
            ),
            default_pricing_method="t_and_m",
            default_billing_rate=125,
        )
        session.add(campaign)
        session.commit()


def _ensure_default_agent_configs() -> None:
    with Session(engine) as session:
        existing = session.exec(select(AgentConfig).where(AgentConfig.agent_key == "proposal_writer")).first()
        if existing is not None:
            return
        config = AgentConfig(
            name="Default Proposal Writer",
            agent_key="proposal_writer",
            description="Default proposal writer and pricing modeler settings (Hermes profile).",
            settings_json=json.dumps(
                {
                    "hermes_profile": "proposal-writer",
                    "default_weekly_hours": 15,
                    "short_bid_budget_max": 10000,
                    "pricing_table_columns": ["Milestone", "Scope", "Hours", "Estimate", "Notes"],
                    "executive_summary_tone": "grateful, confident, benefit-led, clear call to action",
                    "pricing_guidance": "Use milestone-level client-facing pricing and keep task detail internal.",
                },
                indent=2,
            ),
        )
        session.add(config)
        session.commit()


def _ensure_visual_agent_config() -> None:
    """Seed the WS5 art-director settings (Hermes profile and Comfy image model) once."""
    from app.services.visuals.config import AGENT_KEY, AGENT_NAME, DEFAULT_SETTINGS

    with Session(engine) as session:
        if session.exec(select(AgentConfig).where(AgentConfig.agent_key == AGENT_KEY)).first() is not None:
            return
        session.add(AgentConfig(
            name=AGENT_NAME,
            agent_key=AGENT_KEY,
            description="Hermes art-director profile and Comfy Cloud image settings for proposal visuals (WS5).",
            settings_json=json.dumps(DEFAULT_SETTINGS, indent=2),
        ))
        session.commit()


def _ensure_thunderstaff_seeds() -> None:
    """Seed the Thunderstaff writer agent and campaign.

    The agent uses its own agent_key so it can never be picked up as the active
    config for a Hoyack proposal, which resolves by key alone.
    """
    with Session(engine) as session:
        agent = session.exec(
            select(AgentConfig).where(AgentConfig.agent_key == "thunderstaff_writer")
        ).first()
        if agent is None:
            session.add(
                AgentConfig(
                    name="ThunderStaff Subscription Writer",
                    agent_key="thunderstaff_writer",
                    description="Selects connectors and writes narrative; pricing is computed deterministically.",
                    settings_json=json.dumps(
                        {
                            "hermes_profile": "proposal-writer",
                            "executive_summary_tone": "direct, operator-minded, benefit-led, clear call to action",
                            "pricing_guidance": "Never write figures. Pricing is rendered from the computed model.",
                        },
                        indent=2,
                    ),
                )
            )
        campaign = session.exec(
            select(Campaign).where(Campaign.name == "ThunderStaff Subscription")
        ).first()
        if campaign is None:
            session.add(
                Campaign(
                    name="ThunderStaff Subscription",
                    description="Operated automation platform sold as a managed monthly subscription.",
                    philosophy=(
                        "Sell an operated system, not a block of hours. Price from connector count and "
                        "commitment term, and keep every figure computed rather than argued."
                    ),
                    variant="thunderstaff_subscription",
                    thunderstaff_defaults_json=json.dumps(
                        {
                            "setup_fee": 750,
                            "build_cost": 1875,
                            "default_complexity": "medium",
                            "default_term_months": 24,
                        }
                    ),
                    voice_and_tone=(
                        "Direct and operator-minded. Describe what the system does on the client's behalf "
                        "and what it replaces. No hype, no hours."
                    ),
                    win_themes_json=json.dumps(
                        [
                            "An operated system, not a project that ends",
                            "Flat monthly cost with no variable billing",
                            "Connectors monitored and repaired as part of the fee",
                            "Commit longer, pay less per month",
                        ]
                    ),
                    default_pricing_method="subscription",
                )
            )
        founding = session.exec(
            select(Campaign).where(Campaign.name == "Founding Design Partner")
        ).first()
        if founding is None:
            session.add(
                Campaign(
                    name="Founding Design Partner",
                    description=(
                        "Discounted founding-partner subscription traded for referral commitment. "
                        "Flat per-connector rate, no platform fee, one discount applied to both "
                        "the build and the monthly."
                    ),
                    philosophy=(
                        "Trade price for proof and referrals. Show list price and the credit as "
                        "separate lines so the discount reads as partnership, not as an arbitrary "
                        "number. Keep the term short enough that the referral commitment stays real."
                    ),
                    variant="thunderstaff_subscription",
                    thunderstaff_defaults_json=json.dumps(
                        {
                            "setup_fee": 5000,
                            "build_cost": 0,
                            "platform_fee": 0,
                            "connector_rate": 100,
                            "partner_discount_pct": 0.5,
                            "default_complexity": "medium",
                            "default_term_months": 12,
                            "include_roi_note": False,
                        }
                    ),
                    voice_and_tone=(
                        "Direct and partnership-minded. The client is getting a real discount for "
                        "real obligations; say both plainly."
                    ),
                    win_themes_json=json.dumps(
                        [
                            "Founding partner pricing in exchange for referrals",
                            "List price and credit shown transparently",
                            "Short term so both sides can reassess",
                            "Operated service, not a project that ends",
                        ]
                    ),
                    default_pricing_method="subscription",
                )
            )
        session.commit()


def get_session(request: Request) -> Generator[Session, None, None]:
    """The request's session. For a signed-in caller (app.core.auth.require_caller leaves the principal on the
    request) it is held to the caller's organization (app.core.tenancy); otherwise it sees everything."""
    with Session(engine) as session:
        principal = getattr(request.state, "principal", None)
        if principal is not None:
            from app.core import tenancy

            tenancy.scope(
                session, principal.organization_id, getattr(request.state, "membership_id", None),
                private_only=getattr(request.state, "membership_key", False),
                owner_membership_id=getattr(request.state, "owner_membership_id", None),
            )
        yield session


def session_of(obj) -> Session:
    """The session `obj` is attached to, for code that holds a row but not its session (WS15): it reads through the
    caller's session, never an ad-hoc one on the module engine. A detached object is an error, not a reason to open one.
    """
    session = object_session(obj)
    if session is None:
        raise RuntimeError(f"{type(obj).__name__} is detached")
    return session


def _ensure_settings() -> None:
    """The settings store's null row; on SQLite also the copy of any company profile agent-config row (0025 does it
    on Postgres)."""
    from app.services import settings_store

    with Session(engine) as session:
        settings_store.ensure_null_row(session)
