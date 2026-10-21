"""baseline: the schema the live database had before Alembic, frozen

Revision ID: 0001
Revises:
Create Date: 2026-10-21 05:49:42.047489

The 25 tables exactly as the pre-Alembic init_db (create_all plus the _ensure_* ALTERs) left them on the live Postgres
on 2026-10-20, proven equal to its pg_dump -s: every column in its live order, with the TEXT type and the server
default the ALTERs gave the columns they added; the 17 timestamp columns that the May 2026 SQLite to Postgres copy
created naive (0003_timestamptz converts them); every constraint and index under its live name; and no
ix_campaign_variant, which the live database never got (0002_campaign_variant_index adds it).

A database that already has the tables is a pre-Alembic database. upgrade() then only checks that the previous
release's init_db has added its last columns, and returns; Alembic records 0001 and carries on with 0002. Stamping
by hand is never needed.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0001'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The last column each pre-Alembic ALTER function (_ensure_proposal_columns, _ensure_client_legal_columns,
# _ensure_campaign_columns, _ensure_review_columns, _ensure_document_columns) added. Every database the previous
# release has started has all five; the revisions after this one assume the columns are there.
LATE_COLUMNS = (
    ("proposal", "include_visuals"),
    ("client", "source_id"),
    ("campaign", "thunderstaff_defaults_json"),
    ("reviewpanel", "started_at"),
    ("generateddocument", "check_report_json"),
)


def _pre_alembic_database(bind) -> bool:
    return sa.inspect(bind).has_table("proposal")


def _require_columns(bind, pairs) -> None:
    inspector = sa.inspect(bind)
    for table, column in pairs:
        if not inspector.has_table(table) or column not in {c["name"] for c in inspector.get_columns(table)}:
            raise RuntimeError(
                f"pre-Alembic database is missing {table}.{column}: start the previous release once so its init_db "
                "adds it, then upgrade"
            )


def upgrade() -> None:
    """Create the pre-WS15 schema, or accept a pre-Alembic database that already has it."""
    bind = op.get_bind()
    if _pre_alembic_database(bind):
        _require_columns(bind, LATE_COLUMNS)
        return

    op.create_table(
        "agentconfig",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("agent_key", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("settings_json", sa.String(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="agentconfig_pkey"),
    )
    op.create_index("ix_agentconfig_agent_key", "agentconfig", ["agent_key"])
    op.create_index("ix_agentconfig_name", "agentconfig", ["name"])

    op.create_table(
        "campaign",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("philosophy", sa.String(), nullable=True),
        sa.Column("tools_json", sa.String(), nullable=False),
        sa.Column("workflow_schema_json", sa.String(), nullable=False),
        sa.Column("pricing_schema_json", sa.String(), nullable=False),
        sa.Column("default_pricing_method", sa.String(), nullable=False),
        sa.Column("default_billing_rate", sa.Float(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("voice_and_tone", sa.String(), nullable=True),
        sa.Column("win_themes_json", sa.String(), server_default="[]", nullable=False),
        sa.Column("target_client_profile", sa.String(), nullable=True),
        sa.Column("default_deliverables_json", sa.String(), server_default="[]", nullable=False),
        sa.Column("default_exclusions_json", sa.String(), server_default="[]", nullable=False),
        sa.Column("default_pricing_table_json", sa.String(), server_default="[]", nullable=False),
        sa.Column("variant", sa.String(), server_default="hoyack_consultative", nullable=False),
        sa.Column("thunderstaff_defaults_json", sa.String(), server_default="{}", nullable=False),
        sa.PrimaryKeyConstraint("id", name="campaign_pkey"),
    )
    op.create_index("ix_campaign_name", "campaign", ["name"])

    op.create_table(
        "client",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("company_name", sa.String(), nullable=False),
        sa.Column("contact_name", sa.String(), nullable=True),
        sa.Column("contact_email", sa.String(), nullable=True),
        sa.Column("contact_title", sa.String(), nullable=True),
        sa.Column("address", sa.String(), nullable=True),
        sa.Column("industry", sa.String(), nullable=True),
        sa.Column("website", sa.String(), nullable=True),
        sa.Column("location", sa.String(), nullable=True),
        sa.Column("known_context", sa.String(), nullable=True),
        sa.Column("logo_path", sa.String(), nullable=True),
        sa.Column("billing_rate", sa.Float(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("legal_name", sa.String(), nullable=True),
        sa.Column("entity_type", sa.String(), nullable=True),
        sa.Column("formation_jurisdiction", sa.String(), nullable=True),
        sa.Column("source", sa.String(), nullable=True),
        sa.Column("source_id", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="client_pkey"),
    )
    op.create_index("ix_client_company_name", "client", ["company_name"])

    op.create_table(
        "llm_call",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("caller", sa.String(), nullable=False),
        sa.Column("profile", sa.String(), nullable=False),
        sa.Column("requested_model", sa.String(), nullable=False),
        sa.Column("effective_model", sa.String(), nullable=True),
        sa.Column("reasoning_effort", sa.String(), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("reasoning_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("usage_source", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("request_chars", sa.Integer(), nullable=False),
        sa.Column("response_chars", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=True),
        sa.Column("idempotency_key", sa.String(), nullable=True),
        sa.Column("proposal_id", sa.Uuid(), nullable=True),
        sa.Column("agent_run_id", sa.Uuid(), nullable=True),
        sa.Column("panel_id", sa.Uuid(), nullable=True),
        sa.Column("attempt_id", sa.Uuid(), nullable=True),
        sa.Column("visual_request_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="llm_call_pkey"),
    )
    op.create_index("ix_llm_call_agent_run_id", "llm_call", ["agent_run_id"])
    op.create_index("ix_llm_call_caller", "llm_call", ["caller"])
    op.create_index("ix_llm_call_outcome", "llm_call", ["outcome"])
    op.create_index("ix_llm_call_profile", "llm_call", ["profile"])
    op.create_index("ix_llm_call_proposal_id", "llm_call", ["proposal_id"])

    op.create_table(
        "reviewlease",
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("owner", sa.String(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("key", name="reviewlease_pkey"),
    )

    op.create_table(
        "proposal",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("project_name", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("prepared_by", sa.String(), nullable=False),
        sa.Column("input_mode", sa.String(), nullable=False),
        sa.Column("notes", sa.String(), nullable=True),
        sa.Column("msa_template", sa.String(), nullable=False),
        sa.Column("campaign_ids_json", sa.String(), nullable=False),
        sa.Column("pricing_method", sa.String(), nullable=False),
        sa.Column("billing_rate_override", sa.Float(), nullable=True),
        sa.Column("upwork_safe", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("hide_scope_limitations", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("proposal_template", sa.String(), server_default="default", nullable=False),
        sa.Column("bid_context_json", sa.Text(), server_default="{}", nullable=False),
        sa.Column("gov_attach_msa", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("msa_fields_json", sa.Text(), server_default="{}", nullable=False),
        sa.Column("support_annual_percent", sa.Float(), nullable=True),
        sa.Column("payment_terms_json", sa.Text(), nullable=True),
        sa.Column("experience_json", sa.Text(), server_default="{}", nullable=False),
        sa.Column("engine_offer_json", sa.Text(), nullable=True),
        sa.Column("include_charts", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("include_visuals", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("include_glance", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.ForeignKeyConstraint(["client_id"], ["client.id"], name="proposal_client_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="proposal_pkey"),
    )
    op.create_index("ix_proposal_client_id", "proposal", ["client_id"])
    op.create_index("ix_proposal_status", "proposal", ["status"])

    op.create_table(
        "agentrun",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("agent_name", sa.String(), nullable=False),
        sa.Column("input_json", sa.String(), nullable=False),
        sa.Column("output_json", sa.String(), nullable=False),
        sa.Column("model_used", sa.String(), nullable=False),
        sa.Column("tokens_used", sa.Integer(), nullable=False),
        sa.Column("cost", sa.Float(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error_message", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="agentrun_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="agentrun_pkey"),
    )
    op.create_index("ix_agentrun_agent_name", "agentrun", ["agent_name"])
    op.create_index("ix_agentrun_proposal_id", "agentrun", ["proposal_id"])
    op.create_index("ix_agentrun_status", "agentrun", ["status"])

    op.create_table(
        "crossexamination",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("inconsistencies_json", sa.String(), nullable=False),
        sa.Column("missing_information_json", sa.String(), nullable=False),
        sa.Column("assumptions_json", sa.String(), nullable=False),
        sa.Column("risks_json", sa.String(), nullable=False),
        sa.Column("clarifying_questions_json", sa.String(), nullable=False),
        sa.Column("confidence_score", sa.Float(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="crossexamination_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="crossexamination_pkey"),
    )
    op.create_index("ix_crossexamination_proposal_id", "crossexamination", ["proposal_id"])

    op.create_table(
        "engine_run",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("inputs_json", sa.String(), nullable=False),
        sa.Column("outputs_json", sa.String(), nullable=False),
        sa.Column("versions_json", sa.String(), nullable=False),
        sa.Column("adopted", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="engine_run_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="engine_run_pkey"),
    )
    op.create_index("ix_engine_run_proposal_id", "engine_run", ["proposal_id"])

    op.create_table(
        "generateddocument",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("document_type", sa.String(), nullable=False),
        sa.Column("format", sa.String(), nullable=False),
        sa.Column("storage_key", sa.String(), nullable=False),
        sa.Column("filename", sa.String(), nullable=False),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("check_report_json", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="generateddocument_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="generateddocument_pkey"),
    )
    op.create_index("ix_generateddocument_format", "generateddocument", ["format"])
    op.create_index("ix_generateddocument_proposal_id", "generateddocument", ["proposal_id"])

    op.create_table(
        "painchainanalysis",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("surface_pain_json", sa.String(), nullable=False),
        sa.Column("operational_pain_json", sa.String(), nullable=False),
        sa.Column("financial_pain_json", sa.String(), nullable=False),
        sa.Column("strategic_pain_json", sa.String(), nullable=False),
        sa.Column("emotional_pain_json", sa.String(), nullable=False),
        sa.Column("decision_pain_json", sa.String(), nullable=False),
        sa.Column("root_causes_json", sa.String(), nullable=False),
        sa.Column("pain_to_solution_map_json", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="painchainanalysis_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="painchainanalysis_pkey"),
    )
    op.create_index("ix_painchainanalysis_proposal_id", "painchainanalysis", ["proposal_id"])

    op.create_table(
        "pricingmodel",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("model_type", sa.String(), nullable=False),
        sa.Column("hourly_rate", sa.Float(), nullable=False),
        sa.Column("estimated_hours", sa.Float(), nullable=True),
        sa.Column("sprint_blocks", sa.Integer(), nullable=True),
        sa.Column("deposit_amount", sa.Float(), nullable=False),
        sa.Column("deposit_percentage", sa.Float(), nullable=False),
        sa.Column("weekly_burn", sa.Float(), nullable=False),
        sa.Column("timeline_weeks", sa.Integer(), nullable=False),
        sa.Column("total_project_budget", sa.Float(), nullable=False),
        sa.Column("value_inputs_json", sa.String(), nullable=False),
        sa.Column("value_outputs_json", sa.String(), nullable=False),
        sa.Column("pricing_rationale", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="pricingmodel_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="pricingmodel_pkey"),
    )
    op.create_index("ix_pricingmodel_model_type", "pricingmodel", ["model_type"])
    op.create_index("ix_pricingmodel_proposal_id", "pricingmodel", ["proposal_id"])

    op.create_table(
        "proposal_visual_candidate",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("slot", sa.String(), nullable=False),
        sa.Column("scene", sa.String(), nullable=False),
        sa.Column("prompt", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("resolution", sa.String(), nullable=False),
        sa.Column("aspect_ratio", sa.String(), nullable=False),
        sa.Column("seed", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("comfy_prompt_id", sa.String(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("next_poll_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("original_file", sa.String(), nullable=True),
        sa.Column("print_file", sa.String(), nullable=True),
        sa.Column("preview_file", sa.String(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="proposal_visual_candidate_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="proposal_visual_candidate_pkey"),
    )
    op.create_index("ix_proposal_visual_candidate_proposal_id", "proposal_visual_candidate", ["proposal_id"])
    op.create_index("ix_proposal_visual_candidate_slot", "proposal_visual_candidate", ["slot"])
    op.create_index("ix_proposal_visual_candidate_status", "proposal_visual_candidate", ["status"])

    op.create_table(
        "proposal_visual_request",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("slots_json", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("draft_run_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="proposal_visual_request_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="proposal_visual_request_pkey"),
    )
    op.create_index("ix_proposal_visual_request_proposal_id", "proposal_visual_request", ["proposal_id"])
    op.create_index("ix_proposal_visual_request_status", "proposal_visual_request", ["status"])

    op.create_table(
        "proposal_visual_slot",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("slot", sa.String(), nullable=False),
        sa.Column("scene", sa.String(), nullable=True),
        sa.Column("caption", sa.String(), nullable=True),
        sa.Column("approved_candidate_id", sa.Uuid(), nullable=True),
        sa.Column("skipped", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="proposal_visual_slot_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="proposal_visual_slot_pkey"),
        sa.UniqueConstraint("proposal_id", "slot", name="uq_proposal_visual_slot"),
    )
    op.create_index("ix_proposal_visual_slot_proposal_id", "proposal_visual_slot", ["proposal_id"])

    op.create_table(
        "qarecord",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("section", sa.String(), nullable=False),
        sa.Column("question_key", sa.String(), nullable=False),
        sa.Column("question", sa.String(), nullable=False),
        sa.Column("answer", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("confidence_score", sa.Float(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="qarecord_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="qarecord_pkey"),
    )
    op.create_index("ix_qarecord_proposal_id", "qarecord", ["proposal_id"])
    op.create_index("ix_qarecord_question_key", "qarecord", ["question_key"])

    op.create_table(
        "reviewdispatch",
        sa.Column("writer_run_id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("panel_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="reviewdispatch_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("writer_run_id", name="reviewdispatch_pkey"),
    )
    op.create_index("ix_reviewdispatch_proposal_id", "reviewdispatch", ["proposal_id"])
    op.create_index("ix_reviewdispatch_status", "reviewdispatch", ["status"])

    op.create_table(
        "reviewpanel",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("base_run_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("verdict", sa.String(), nullable=False),
        sa.Column("config_json", sa.String(), nullable=False),
        sa.Column("request_json", sa.String(), nullable=False),
        sa.Column("baseline_hash", sa.String(), nullable=False),
        sa.Column("selected_round_id", sa.Uuid(), nullable=True),
        sa.Column("selected_run_id", sa.Uuid(), nullable=True),
        sa.Column("revision_status", sa.String(), nullable=True),
        sa.Column("reserved_tokens", sa.Integer(), nullable=False),
        sa.Column("tokens_used", sa.Integer(), nullable=True),
        sa.Column("cost", sa.Float(), nullable=True),
        sa.Column("usage_complete", sa.Boolean(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="reviewpanel_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="reviewpanel_pkey"),
    )
    op.create_index("ix_reviewpanel_proposal_id", "reviewpanel", ["proposal_id"])
    op.create_index("ix_reviewpanel_status", "reviewpanel", ["status"])

    op.create_table(
        "transcript",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("filename", sa.String(), nullable=True),
        sa.Column("content", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="transcript_proposal_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="transcript_pkey"),
    )
    op.create_index("ix_transcript_proposal_id", "transcript", ["proposal_id"])

    op.create_table(
        "reviewround",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("panel_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("revision_id", sa.String(), nullable=False),
        sa.Column("packet_json", sa.String(), nullable=False),
        sa.Column("packet_hash", sa.String(), nullable=False),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.Column("draft_json", sa.String(), nullable=False),
        sa.Column("expected_jobs", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("verdict", sa.String(), nullable=False),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("report_json", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["panel_id"], ["reviewpanel.id"], name="reviewround_panel_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="reviewround_pkey"),
        sa.UniqueConstraint("panel_id", "number", name="reviewround_panel_id_number_key"),
    )
    op.create_index("ix_reviewround_panel_id", "reviewround", ["panel_id"])

    op.create_table(
        "reviewanswerpass",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("panel_id", sa.Uuid(), nullable=False),
        sa.Column("round_id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("base_run_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("answers_json", sa.String(), nullable=False),
        sa.Column("record_json", sa.String(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("tokens_used", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["panel_id"], ["reviewpanel.id"], name="reviewanswerpass_panel_id_fkey"),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="reviewanswerpass_proposal_id_fkey"),
        sa.ForeignKeyConstraint(["round_id"], ["reviewround.id"], name="reviewanswerpass_round_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="reviewanswerpass_pkey"),
    )
    op.create_index("ix_reviewanswerpass_panel_id", "reviewanswerpass", ["panel_id"])
    op.create_index("ix_reviewanswerpass_proposal_id", "reviewanswerpass", ["proposal_id"])
    op.create_index("ix_reviewanswerpass_status", "reviewanswerpass", ["status"])

    op.create_table(
        "reviewcorrection",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("round_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("candidate_json", sa.String(), nullable=True),
        sa.Column("correction_json", sa.String(), nullable=True),
        sa.Column("tokens_used", sa.Integer(), nullable=True),
        sa.Column("cost", sa.Float(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["round_id"], ["reviewround.id"], name="reviewcorrection_round_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="reviewcorrection_pkey"),
    )
    op.create_index("ix_reviewcorrection_round_id", "reviewcorrection", ["round_id"], unique=True)

    op.create_table(
        "reviewfinding",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("round_id", sa.Uuid(), nullable=False),
        sa.Column("stable_key", sa.String(), nullable=False),
        sa.Column("payload_json", sa.String(), nullable=False),
        sa.Column("answer", sa.String(), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["round_id"], ["reviewround.id"], name="reviewfinding_round_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="reviewfinding_pkey"),
        sa.UniqueConstraint("round_id", "stable_key", name="reviewfinding_round_id_stable_key_key"),
    )
    op.create_index("ix_reviewfinding_round_id", "reviewfinding", ["round_id"])

    op.create_table(
        "reviewjob",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("round_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("profile", sa.String(), nullable=False),
        sa.Column("expected_model", sa.String(), nullable=False),
        sa.Column("shot", sa.Integer(), nullable=False),
        sa.Column("dispatch_order", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["round_id"], ["reviewround.id"], name="reviewjob_round_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="reviewjob_pkey"),
        sa.UniqueConstraint("round_id", "profile", "shot", name="reviewjob_round_id_profile_shot_key"),
    )
    op.create_index("ix_reviewjob_round_id", "reviewjob", ["round_id"])
    op.create_index("ix_reviewjob_status", "reviewjob", ["status"])

    op.create_table(
        "reviewattempt",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("raw_response", sa.String(), nullable=True),
        sa.Column("result_json", sa.String(), nullable=True),
        sa.Column("metadata_json", sa.String(), nullable=False),
        sa.Column("effective_model", sa.String(), nullable=True),
        sa.Column("tokens_used", sa.Integer(), nullable=True),
        sa.Column("cost", sa.Float(), nullable=True),
        sa.Column("evidence_valid", sa.Boolean(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["reviewjob.id"], name="reviewattempt_job_id_fkey"),
        sa.PrimaryKeyConstraint("id", name="reviewattempt_pkey"),
        sa.UniqueConstraint("job_id", "number", name="reviewattempt_job_id_number_key"),
    )
    op.create_index("ix_reviewattempt_job_id", "reviewattempt", ["job_id"])


def downgrade() -> None:
    """Drop every table, children before parents (each table's indexes and constraints go with it)."""
    for table in (
        "reviewattempt", "reviewjob", "reviewfinding", "reviewcorrection", "reviewanswerpass", "reviewround",
        "transcript", "reviewpanel", "reviewdispatch", "qarecord", "proposal_visual_slot", "proposal_visual_request",
        "proposal_visual_candidate", "pricingmodel", "painchainanalysis", "generateddocument", "engine_run",
        "crossexamination", "agentrun", "proposal", "reviewlease", "llm_call", "client", "campaign", "agentconfig",
    ):
        op.drop_table(table)
