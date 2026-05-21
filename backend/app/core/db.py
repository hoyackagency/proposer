from collections.abc import Generator

import json

from sqlalchemy import inspect, text
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.config import get_settings
from app.models import AgentConfig, Campaign

settings = get_settings()
connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, connect_args=connect_args)


def init_db() -> None:
    SQLModel.metadata.create_all(engine)
    _run_lightweight_migrations()
    _ensure_default_campaigns()
    _ensure_default_agent_configs()


def _run_lightweight_migrations() -> None:
    if not settings.database_url.startswith("sqlite"):
        return
    with engine.begin() as connection:
        columns = {column["name"] for column in inspect(connection).get_columns("proposal")}
        if "msa_template" not in columns:
            connection.execute(text("ALTER TABLE proposal ADD COLUMN msa_template VARCHAR DEFAULT 'MSA-2024.md' NOT NULL"))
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
            description="Default CrewAI proposal writer and pricing modeler settings.",
            settings_json=json.dumps(
                {
                    "llm_provider": "openai",
                    "llm_model": "gpt-5.5",
                    "reasoning_effort": "medium",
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


def get_session() -> Generator[Session, None, None]:
    with Session(engine) as session:
        yield session
