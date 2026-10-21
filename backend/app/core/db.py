from collections.abc import Generator

import json
from typing import Any

from sqlalchemy import Engine, event, inspect, make_url, text
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.config import get_settings
from app.models import AgentConfig, Campaign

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


def init_db() -> None:
    SQLModel.metadata.create_all(engine)
    _run_lightweight_migrations()
    _ensure_proposal_columns()
    _ensure_client_legal_columns()
    _ensure_campaign_columns()
    _ensure_review_columns()
    _ensure_document_columns()
    _ensure_default_campaigns()
    _ensure_default_agent_configs()
    _ensure_visual_agent_config()
    _ensure_thunderstaff_seeds()
    _ensure_company_profile()


def _run_lightweight_migrations() -> None:
    if not settings.database_url.startswith("sqlite"):
        return
    with engine.begin() as connection:
        columns = {column["name"] for column in inspect(connection).get_columns("proposal")}
        if "msa_template" not in columns:
            connection.execute(text("ALTER TABLE proposal ADD COLUMN msa_template VARCHAR DEFAULT 'MSA-2026.md' NOT NULL"))
        if "campaign_ids_json" not in columns:
            connection.execute(text("ALTER TABLE proposal ADD COLUMN campaign_ids_json VARCHAR DEFAULT '[]' NOT NULL"))
        if "pricing_method" not in columns:
            connection.execute(text("ALTER TABLE proposal ADD COLUMN pricing_method VARCHAR DEFAULT 'auto' NOT NULL"))
        if "billing_rate_override" not in columns:
            connection.execute(text("ALTER TABLE proposal ADD COLUMN billing_rate_override FLOAT"))
        if "upwork_safe" not in columns:
            connection.execute(text("ALTER TABLE proposal ADD COLUMN upwork_safe BOOLEAN DEFAULT 0 NOT NULL"))
        client_columns = {column["name"] for column in inspect(connection).get_columns("client")}
        if "logo_path" not in client_columns:
            connection.execute(text("ALTER TABLE client ADD COLUMN logo_path VARCHAR"))
        if "contact_email" not in client_columns:
            connection.execute(text("ALTER TABLE client ADD COLUMN contact_email VARCHAR"))
        if "address" not in client_columns:
            connection.execute(text("ALTER TABLE client ADD COLUMN address VARCHAR"))
        if "billing_rate" not in client_columns:
            connection.execute(text("ALTER TABLE client ADD COLUMN billing_rate FLOAT DEFAULT 125 NOT NULL"))


def _ensure_proposal_columns() -> None:
    """Add new proposal columns to existing tables on any backend (SQLite or Postgres).

    Same rationale as ``_ensure_campaign_columns``: the Docker stack runs Postgres, where
    ``create_all`` will not add columns to a table that already exists. ``DEFAULT FALSE`` is
    valid on both engines, unlike the ``DEFAULT 0`` used by the SQLite-only migrations above.
    """
    new_columns = {
        "proposal_template": "ALTER TABLE proposal ADD COLUMN proposal_template VARCHAR DEFAULT 'default' NOT NULL",
        "bid_context_json": "ALTER TABLE proposal ADD COLUMN bid_context_json TEXT DEFAULT '{}' NOT NULL",
        "gov_attach_msa": "ALTER TABLE proposal ADD COLUMN gov_attach_msa BOOLEAN DEFAULT FALSE NOT NULL",
        # NULL for existing proposals so their exports do not change; new proposals default to 15 in the model.
        "support_annual_percent": "ALTER TABLE proposal ADD COLUMN support_annual_percent FLOAT",
        "payment_terms_json": "ALTER TABLE proposal ADD COLUMN payment_terms_json TEXT",
        "engine_offer_json": "ALTER TABLE proposal ADD COLUMN engine_offer_json TEXT",
        "experience_json": "ALTER TABLE proposal ADD COLUMN experience_json TEXT DEFAULT '{}' NOT NULL",
        "msa_fields_json": "ALTER TABLE proposal ADD COLUMN msa_fields_json TEXT DEFAULT '{}' NOT NULL",
        "hide_scope_limitations": (
            "ALTER TABLE proposal ADD COLUMN hide_scope_limitations BOOLEAN DEFAULT FALSE NOT NULL"
        ),
        "include_charts": "ALTER TABLE proposal ADD COLUMN include_charts BOOLEAN DEFAULT TRUE NOT NULL",
        "include_glance": "ALTER TABLE proposal ADD COLUMN include_glance BOOLEAN DEFAULT TRUE NOT NULL",
        "include_visuals": "ALTER TABLE proposal ADD COLUMN include_visuals BOOLEAN DEFAULT TRUE NOT NULL",
    }
    with engine.begin() as connection:
        existing = {column["name"] for column in inspect(connection).get_columns("proposal")}
        for name, statement in new_columns.items():
            if name not in existing:
                connection.execute(text(statement))


def _ensure_document_columns() -> None:
    """The export check report on generated documents (WS2); NULL for documents exported before it existed."""
    with engine.begin() as connection:
        existing = {column["name"] for column in inspect(connection).get_columns("generateddocument")}
        if "check_report_json" not in existing:
            connection.execute(text("ALTER TABLE generateddocument ADD COLUMN check_report_json TEXT"))


def _ensure_review_columns() -> None:
    """Add review-panel columns introduced after the review tables were first created.

    ``create_all`` creates missing tables but never adds a column to an existing one, on SQLite
    or Postgres. Idempotent through the inspector check.
    """
    new_columns = {
        "revision_status": "ALTER TABLE reviewpanel ADD COLUMN revision_status VARCHAR",
        "started_at": "ALTER TABLE reviewpanel ADD COLUMN started_at TIMESTAMP",
    }
    with engine.begin() as connection:
        inspector = inspect(connection)
        if not inspector.has_table("reviewpanel"):
            return
        existing = {column["name"] for column in inspector.get_columns("reviewpanel")}
        for name, statement in new_columns.items():
            if name not in existing:
                connection.execute(text(statement))


def _ensure_campaign_columns() -> None:
    """Add new campaign columns to existing tables on any backend (SQLite or Postgres).

    The generic ``ALTER TABLE ... ADD COLUMN`` statements are valid on both engines, and the
    inspector check keeps this idempotent. Kept separate from the SQLite-only migrations because
    the Docker stack runs Postgres, where ``create_all`` will not add columns to an existing table.
    """
    new_columns = {
        "voice_and_tone": "ALTER TABLE campaign ADD COLUMN voice_and_tone VARCHAR",
        "win_themes_json": "ALTER TABLE campaign ADD COLUMN win_themes_json VARCHAR DEFAULT '[]' NOT NULL",
        "target_client_profile": "ALTER TABLE campaign ADD COLUMN target_client_profile VARCHAR",
        "default_deliverables_json": "ALTER TABLE campaign ADD COLUMN default_deliverables_json VARCHAR DEFAULT '[]' NOT NULL",
        "default_exclusions_json": "ALTER TABLE campaign ADD COLUMN default_exclusions_json VARCHAR DEFAULT '[]' NOT NULL",
        "default_pricing_table_json": "ALTER TABLE campaign ADD COLUMN default_pricing_table_json VARCHAR DEFAULT '[]' NOT NULL",
        "variant": "ALTER TABLE campaign ADD COLUMN variant VARCHAR DEFAULT 'hoyack_consultative' NOT NULL",
        "thunderstaff_defaults_json": "ALTER TABLE campaign ADD COLUMN thunderstaff_defaults_json VARCHAR DEFAULT '{}' NOT NULL",
    }
    with engine.begin() as connection:
        existing = {column["name"] for column in inspect(connection).get_columns("campaign")}
        for name, statement in new_columns.items():
            if name not in existing:
                connection.execute(text(statement))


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
        existing = session.exec(select(AgentConfig).where(AgentConfig.agent_key == "proposal_writer", AgentConfig.name == "Default Proposal Writer")).first()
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


def get_session() -> Generator[Session, None, None]:
    with Session(engine) as session:
        yield session


def _ensure_company_profile() -> None:
    from app.services.company_profile import get_profile

    with Session(engine) as session:
        get_profile(session)


def _ensure_client_legal_columns() -> None:
    """Client contract details (WS1) and deal source (WS17); VARCHAR without defaults is valid on SQLite and Postgres."""
    with engine.begin() as connection:
        existing = {column["name"] for column in inspect(connection).get_columns("client")}
        for name in ("legal_name", "entity_type", "formation_jurisdiction", "source", "source_id"):
            if name not in existing:
                connection.execute(text(f"ALTER TABLE client ADD COLUMN {name} VARCHAR"))
