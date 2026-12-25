"""Alembic on Postgres: head equals the models, downgrade, a repeated upgrade, and the baseline's pre-Alembic check.

Each test migrates an empty per-test schema (the conftest's bare_engine; search_path names the schema, so the tables
and alembic_version land there). Alembic owns the Postgres schema only; on SQLite these tests skip.
"""

import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import event, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlmodel import SQLModel

from app.core.db import alembic_config, run_migrations
from tests.full_proposal import assert_client_with_proposals_is_restricted, assert_delete_cascades

pytestmark = pytest.mark.pipeline

# The 17 timestamp columns the live database holds without a time zone (the May 2026 SQLite to Postgres copy created
# them under an older SQLModel); 0003_timestamptz converts them.
TIMESTAMPTZ_COLUMNS = (
    ("agentconfig", "created_at"), ("agentconfig", "updated_at"), ("agentrun", "completed_at"),
    ("agentrun", "created_at"), ("campaign", "created_at"), ("campaign", "updated_at"), ("client", "created_at"),
    ("client", "updated_at"), ("crossexamination", "created_at"), ("generateddocument", "created_at"),
    ("painchainanalysis", "created_at"), ("pricingmodel", "created_at"), ("pricingmodel", "updated_at"),
    ("proposal", "created_at"), ("proposal", "updated_at"), ("qarecord", "created_at"), ("transcript", "created_at"),
)
LIVE_STAMP = "2026-05-19 20:07:27.642"
# 0004_cascades: the 21 foreign keys below a proposal cascade, proposal.client_id restricts (pg_constraint.confdeltype
# 'c' and 'r'; 'a', no action, before 0004).
CASCADE_FKS = (
    "agentrun_proposal_id_fkey", "crossexamination_proposal_id_fkey", "engine_run_proposal_id_fkey",
    "generateddocument_proposal_id_fkey", "painchainanalysis_proposal_id_fkey", "pricingmodel_proposal_id_fkey",
    "proposal_visual_candidate_proposal_id_fkey", "proposal_visual_request_proposal_id_fkey",
    "proposal_visual_slot_proposal_id_fkey", "qarecord_proposal_id_fkey", "reviewanswerpass_proposal_id_fkey",
    "reviewdispatch_proposal_id_fkey", "reviewpanel_proposal_id_fkey", "transcript_proposal_id_fkey",
    "reviewround_panel_id_fkey", "reviewanswerpass_panel_id_fkey", "reviewjob_round_id_fkey",
    "reviewfinding_round_id_fkey", "reviewcorrection_round_id_fkey", "reviewanswerpass_round_id_fkey",
    "reviewattempt_job_id_fkey",
)
# 0009_conch_sources: sources and snapshots go with their proposal. Head state only: a downgrade below 0009 drops them.
CASCADE_FKS_0009 = ("proposalsource_proposal_id_fkey", "proposaldefinitionsnapshot_proposal_id_fkey")
# 0010_cover_judge: a judgement goes with its proposal.
CASCADE_FKS_0010 = ("proposal_visual_judgement_proposal_id_fkey",)
# 0011_estimation_evidence: baselines, traces and audit events go with their proposal or run.
CASCADE_FKS_0011 = ("estimate_baseline_proposal_id_fkey", "engine_run_trace_run_id_fkey",
                    "estimate_audit_event_proposal_id_fkey")
SET_NULL_FKS_0011 = ("estimate_baseline_definition_snapshot_id_fkey", "estimate_baseline_supersedes_id_fkey",
                     "fk_engine_run_baseline_id")
# 0012_estimate_checks: a check goes with its proposal and its run, a reconciliation with its check.
CASCADE_FKS_0012 = ("estimate_check_proposal_id_fkey", "estimate_check_run_id_fkey",
                    "estimate_check_reconciliation_check_id_fkey")
# 0013_write_jobs: a background write goes with its proposal.
CASCADE_FKS_0013 = ("write_job_proposal_id_fkey",)
# 0014_estimate_comparisons: comparisons go with their proposal and either linked run.
CASCADE_FKS_0014 = ("estimate_comparison_proposal_id_fkey", "estimate_comparison_base_run_id_fkey",
                    "estimate_comparison_scenario_run_id_fkey")
# 0015_planning_documents: documents go with their proposal and versions go with their document.
CASCADE_FKS_0015 = ("planning_document_proposal_id_fkey", "planning_document_version_document_id_fkey")
SET_NULL_FKS_0015 = ("planning_document_version_definition_snapshot_id_fkey",
                     "planning_document_version_agent_run_id_fkey")
# 0016_offerings: deleting an offering leaves its proposals, unowned.
SET_NULL_FKS_0016 = ("proposal_offering_id_fkey",)
# 0017_sales_funnel_handoffs: a handoff goes with its proposal and its one write job.
CASCADE_FKS_0017 = ("sales_funnel_handoff_proposal_id_fkey", "sales_funnel_handoff_write_job_id_fkey")
# 0019_quote_lines: an offering's items, a proposal's lines and versions go with their parent; a line outlives its
# catalog item with item_id null.
CASCADE_FKS_0019 = ("offering_item_offering_id_fkey", "offering_item_item_id_fkey", "quote_line_proposal_id_fkey",
                    "quote_version_proposal_id_fkey")
SET_NULL_FKS_0019 = ("quote_line_item_id_fkey",)
# 0021_organization_on_root_tables: a proposal's second key to its client, which carries the organization.
RESTRICT_FK_0021 = "fk_proposal_organization_client"
# 0009_conch_sources: the submission outlives its proposal as a tombstone; the rest of these links just go null.
SET_NULL_FKS = (
    "conchsubmission_proposal_id_fkey", "concheventinbox_submission_id_fkey", "proposalsource_supersedes_id_fkey",
    "proposaldefinitionsnapshot_agent_run_id_fkey",
)
RESTRICT_FK = "proposal_client_id_fkey"
# 0006_document_artifacts: generateddocument rows as the live database holds them, (key, created_at) by name. Both
# proposals exported 'AI Harness' 1.0 to one file, under an absolute (Docker) and a relative (host) key; b_new is the
# newest of the five, so it owns the file and the other four are superseded by it.
SHARED_DOCUMENTS = {
    "a_1": ("/app/generated_documents/ai-harness-1.0.md", "2026-05-20 10:00:00"),
    "a_2": ("/app/generated_documents/ai-harness-1.0.md", "2026-05-21 10:00:00"),
    "a_3": ("/app/generated_documents/ai-harness-1.0.md", "2026-05-22 10:00:00"),
    "b_old": ("generated_documents/ai-harness-1.0.md", "2026-05-19 10:00:00"),
    "b_new": ("generated_documents/ai-harness-1.0.md", "2026-05-23 10:00:00"),
}
UNIQUE_DOCUMENT = ("generated_documents/lmi-1.0.pdf", "2026-05-24 10:00:00")
REFUSAL = ("pre-Alembic database is missing proposal.include_visuals: start the previous release once so its init_db "
           "adds it, then upgrade")


@pytest.fixture
def postgres(bare_engine):
    if bare_engine.dialect.name != "postgresql":
        pytest.skip("Alembic owns the Postgres schema only: set PIPELINE_DATABASE_URL to run the migration tests")
    return bare_engine


def _alembic(engine, action: str, revision: str) -> None:
    """An Alembic command in process on the engine, the way run_migrations runs upgrade."""
    config = alembic_config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        getattr(command, action)(config, revision)


def _revision(engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def _head() -> str:
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def _column_types(engine) -> dict[tuple[str, str], str]:
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema()")).all()
    return {(table, column): data_type for table, column, data_type in rows}


def _delete_actions(engine) -> dict[str, str]:
    """Every foreign key in the current schema, by name, with its ON DELETE action as pg_constraint.confdeltype."""
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT conname, confdeltype FROM pg_constraint "
            "WHERE contype = 'f' AND connamespace = current_schema()::regnamespace")).all()
    return dict(rows)


def live_shaped_rows(conn) -> dict[str, UUID]:
    """Rows shaped like the live database at revision 0001, inserted by SQL: naive timestamps on the old tables.

    Returns the ids it created, by name. Later tasks add the rows their revisions transform.
    """
    ids = {name: uuid4() for name in ("client", "proposal_a", "proposal_b", "agentrun", "agentconfig", "reviewpanel",
                                      "reviewround", "candidate")}
    conn.execute(text(
        "INSERT INTO client (id, company_name, billing_rate, created_at, updated_at) "
        f"VALUES (:id, 'Live Co', 125, '{LIVE_STAMP}', '{LIVE_STAMP}')"), {"id": ids["client"]})
    for key in ("proposal_a", "proposal_b"):
        conn.execute(text(
            "INSERT INTO proposal (id, client_id, title, status, version, prepared_by, input_mode, msa_template, "
            "campaign_ids_json, pricing_method, upwork_safe, created_at, updated_at) "
            "VALUES (:id, :client, 'AI Harness', 'draft', 1, 'Brandon', 'manual', 'standard', '[]', 'hourly', false, "
            f"'{LIVE_STAMP}', '{LIVE_STAMP}')"), {"id": ids[key], "client": ids["client"]})
    conn.execute(text(
        "INSERT INTO agentrun (id, proposal_id, agent_name, input_json, output_json, model_used, tokens_used, cost, "
        f"status, created_at) VALUES (:id, :proposal, 'writer', '{{}}', '{{}}', 'm', 0, 0, 'completed', '{LIVE_STAMP}')"),
        {"id": ids["agentrun"], "proposal": ids["proposal_a"]})
    conn.execute(text(
        "INSERT INTO agentconfig (id, name, agent_key, settings_json, is_active, created_at, updated_at) "
        f"VALUES (:id, 'Writer', 'writer', '{{}}', true, '{LIVE_STAMP}', '{LIVE_STAMP}')"), {"id": ids["agentconfig"]})
    # A review two levels below proposal_a, for 0004's cascade.
    conn.execute(text(
        "INSERT INTO reviewpanel (id, proposal_id, base_run_id, status, verdict, config_json, request_json, "
        "baseline_hash, reserved_tokens, usage_complete, cancel_requested, created_at) VALUES (:id, :proposal, :run, "
        f"'completed', 'PASS', '{{}}', '{{}}', 'h', 0, true, false, '{LIVE_STAMP}+00')"),
        {"id": ids["reviewpanel"], "proposal": ids["proposal_a"], "run": ids["agentrun"]})
    conn.execute(text(
        "INSERT INTO reviewround (id, panel_id, number, revision_id, packet_json, packet_hash, content_hash, draft_json, "
        "expected_jobs, status, verdict, report_json, created_at) VALUES (:id, :panel, 1, 'r1', '{}', 'p', 'c', '{}', "
        f"16, 'completed', 'PASS', '{{}}', '{LIVE_STAMP}+00')"), {"id": ids["reviewround"], "panel": ids["reviewpanel"]})
    conn.execute(text(
        "INSERT INTO proposal_visual_candidate (id, proposal_id, slot, scene, prompt, model, resolution, aspect_ratio, "
        "seed, status, attempts, original_file, print_file, preview_file, created_at) VALUES (:id, :proposal, 'cover', "
        "'s', 'p', 'm', '2K', '21:9', 1, 'ready', 0, 'x.png', 'x.print.jpg', 'x.preview.jpg', "
        f"'{LIVE_STAMP}')"), {"id": ids["candidate"], "proposal": ids["proposal_a"]})
    documents = {**{name: ("proposal_a" if name.startswith("a_") else "proposal_b", *row)
                    for name, row in SHARED_DOCUMENTS.items()}, "unique": ("proposal_a", *UNIQUE_DOCUMENT)}
    for name, (proposal, key, stamp) in documents.items():
        ids[name] = uuid4()
        conn.execute(text(
            "INSERT INTO generateddocument (id, proposal_id, document_type, format, storage_key, filename, version, "
            "created_at, created_by) VALUES (:id, :proposal, 'proposal', 'markdown', :key, :filename, '1.0', :stamp, "
            "'Brandon')"), {"id": ids[name], "proposal": ids[proposal], "key": key, "filename": key.rsplit("/", 1)[-1],
                            "stamp": stamp})
    return ids


def _documents(engine) -> dict[UUID, tuple[str, UUID | None]]:
    with engine.connect() as connection:
        rows = connection.execute(text("SELECT id, storage_key, superseded_by FROM generateddocument")).all()
    return {id_: (key, superseded_by) for id_, key, superseded_by in rows}

RESTRICT_FKS_OFFER_TEMPLATES = ("offering_commercial_offering_id_fkey", "offering_version_offering_id_fkey")
CASCADE_FKS_OFFER_TEMPLATES = ("catalog_cost_version_catalog_item_id_fkey",)
# 0040_proposal_contract: a bid's contract rows go with their proposal; a contract a row names is archived, never
# deleted, so that key keeps the default (no action).
CASCADE_FKS_0040 = ("proposal_contract_proposal_id_fkey",)
NO_ACTION_FK_0040 = "proposal_contract_contract_id_fkey"
# 0046_proposal_send: the days a proposal was marked Sent go with it.
CASCADE_FKS_0046 = ("proposal_send_proposal_id_fkey",)
OFFER_TEMPLATE_TABLES = ("offering_template_activation", "offering_commercial", "offering_version",
                         "catalog_cost_version", "labor_role")


def test_head_matches_models(postgres) -> None:
    run_migrations(postgres)
    with postgres.connect() as connection:
        diffs = compare_metadata(MigrationContext.configure(connection, opts={"compare_type": True}), SQLModel.metadata)
    assert diffs == []


def test_upgrade_from_baseline_with_live_shaped_rows(postgres) -> None:
    _alembic(postgres, "upgrade", "0001")
    assert {_column_types(postgres)[key] for key in TIMESTAMPTZ_COLUMNS} == {"timestamp without time zone"}
    with postgres.begin() as connection:
        ids = live_shaped_rows(connection)

    run_migrations(postgres)

    types = _column_types(postgres)
    assert {key: types[key] for key in TIMESTAMPTZ_COLUMNS} == {key: "timestamp with time zone" for key in TIMESTAMPTZ_COLUMNS}
    with postgres.connect() as connection:
        stamps = connection.execute(text("SELECT created_at FROM proposal WHERE title = 'AI Harness'")).scalars().all()
    assert stamps == [datetime(2026, 5, 19, 20, 7, 27, 642000, tzinfo=timezone.utc)] * 2
    with postgres.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM proposal WHERE client_id = :c"), {"c": ids["client"]}).scalar() == 2

    with postgres.connect() as connection:
        indexes = {index["name"]: index for index in inspect(connection).get_indexes("agentconfig")}
        assert indexes["uq_agentconfig_org_key"]["column_names"] == ["organization_id", "agent_key"]
        assert indexes["uq_agentconfig_org_key"]["unique"]
        assert indexes["uq_agentconfig_local_key"]["unique"]
        assert connection.execute(text("SELECT count(*) FROM agentconfig WHERE agent_key = 'writer'")).scalar() == 1

    with postgres.connect() as connection:
        assert connection.execute(text("SELECT original_file, print_file FROM proposal_visual_candidate WHERE id = :c"),
                                  {"c": ids["candidate"]}).one() == (None, "x.print.jpg")  # 0007 nulls the originals only

    documents = _documents(postgres)
    assert {key for key, _ in documents.values()} == {"ai-harness-1.0.md", "lmi-1.0.pdf"}  # every key a basename
    assert sorted(key for key, superseded_by in documents.values() if superseded_by is None) == [
        "ai-harness-1.0.md", "lmi-1.0.pdf"]  # one live row per basename
    assert {name: documents[ids[name]][1] for name in SHARED_DOCUMENTS} == {
        "a_1": ids["b_new"], "a_2": ids["b_new"], "a_3": ids["b_new"], "b_old": ids["b_new"], "b_new": None}
    assert documents[ids["unique"]] == ("lmi-1.0.pdf", None)
    with postgres.connect() as connection:
        definition = connection.execute(text(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
            "AND indexname = 'uq_generateddocument_storage_key_live'")).scalar()
    assert definition is not None and "UNIQUE" in definition and "WHERE (superseded_by IS NULL)" in definition
    run_migrations(postgres)
    assert _documents(postgres) == documents  # a second run changes nothing

    actions = _delete_actions(postgres)
    assert len(actions) == 62
    cascades = (CASCADE_FKS + CASCADE_FKS_0009 + CASCADE_FKS_0010 + CASCADE_FKS_0011 + CASCADE_FKS_0012 +
                CASCADE_FKS_0013 + CASCADE_FKS_0014 + CASCADE_FKS_0015 + CASCADE_FKS_0017 + CASCADE_FKS_0019 +
                CASCADE_FKS_OFFER_TEMPLATES + CASCADE_FKS_0040 + CASCADE_FKS_0046)
    set_null = SET_NULL_FKS + SET_NULL_FKS_0011 + SET_NULL_FKS_0015 + SET_NULL_FKS_0016 + SET_NULL_FKS_0019
    assert actions == {**{name: "c" for name in cascades}, **{name: "n" for name in set_null}, RESTRICT_FK: "r",
                       RESTRICT_FK_0021: "r", "fk_proposal_membership_client": "a", NO_ACTION_FK_0040: "a",
                       **{name: "r" for name in RESTRICT_FKS_OFFER_TEMPLATES}}
    with postgres.begin() as connection:  # the live rows cascade: proposal_a's agentrun, panel and round go with it
        connection.execute(text("DELETE FROM proposal WHERE id = :id"), {"id": ids["proposal_a"]})
    with postgres.connect() as connection:
        assert [connection.execute(text(f"SELECT count(*) FROM {table}")).scalar()
                for table in ("agentrun", "reviewpanel", "reviewround", "proposal")] == [0, 0, 0, 1]

    _alembic(postgres, "downgrade", "0003")
    assert _delete_actions(postgres) == {**{name: "a" for name in CASCADE_FKS}, RESTRICT_FK: "a"}
    _alembic(postgres, "downgrade", "0002")
    types = _column_types(postgres)
    assert {types[key] for key in TIMESTAMPTZ_COLUMNS} == {"timestamp without time zone"}
    with postgres.connect() as connection:
        assert connection.execute(text("SELECT created_at FROM proposal LIMIT 1")).scalar() == datetime(2026, 5, 19, 20, 7, 27, 642000)


def test_0010_cover_judge_marks_existing_picks_and_records_the_cut_off(postgres) -> None:
    """0010: existing picks become the owner's, old candidates keep no batch id, the cut-off is the migration's run
    time; downgrade drops the judgement and cut-off tables and the three columns."""
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        ids = live_shaped_rows(connection)
    _alembic(postgres, "upgrade", "0009")
    picked, unpicked = uuid4(), uuid4()
    with postgres.begin() as connection:
        for slot_id, proposal, approved in ((picked, ids["proposal_a"], ids["candidate"]), (unpicked, ids["proposal_b"], None)):
            connection.execute(text(
                "INSERT INTO proposal_visual_slot (id, proposal_id, slot, approved_candidate_id, skipped, updated_at) "
                "VALUES (:id, :proposal, 'cover', :approved, false, now())"),
                {"id": slot_id, "proposal": proposal, "approved": approved})
    before = datetime.now(timezone.utc)
    _alembic(postgres, "upgrade", "0010")
    after = datetime.now(timezone.utc)

    with postgres.connect() as connection:
        picked_by = dict(connection.execute(text("SELECT id, picked_by FROM proposal_visual_slot")).all())
        batch_ids = connection.execute(text("SELECT batch_id FROM proposal_visual_candidate")).scalars().all()
        state = connection.execute(text("SELECT id, since_at FROM cover_judge_state")).all()
        resets = connection.execute(text("SELECT owner_reset_at FROM proposal_visual_slot")).scalars().all()
    assert picked_by == {picked: "owner", unpicked: None}
    assert batch_ids == [None] and resets == [None, None]
    assert len(state) == 1 and state[0][0] == 1 and before - timedelta(seconds=5) <= state[0][1] <= after + timedelta(seconds=5)
    inspector = inspect(postgres)
    assert {c["name"] for c in inspector.get_columns("proposal_visual_judgement")} == {
        c.name for c in SQLModel.metadata.tables["proposal_visual_judgement"].columns}
    assert _delete_actions(postgres)["proposal_visual_judgement_proposal_id_fkey"] == "c"

    _alembic(postgres, "downgrade", "0009")
    inspector = inspect(postgres)
    assert not {"proposal_visual_judgement", "cover_judge_state"} & set(inspector.get_table_names())
    assert not {"picked_by", "owner_reset_at"} & {c["name"] for c in inspector.get_columns("proposal_visual_slot")}
    assert "batch_id" not in {c["name"] for c in inspector.get_columns("proposal_visual_candidate")}
    with postgres.connect() as connection:
        assert connection.execute(text("SELECT approved_candidate_id FROM proposal_visual_slot WHERE id = :id"),
                                  {"id": picked}).scalar() == ids["candidate"]


def test_0011_estimation_evidence_marks_existing_runs_legacy(postgres) -> None:
    """0011: existing engine runs become schema_version 1 / not_assessed with no baseline; the new FK nulls on delete;
    downgrade drops the tables and the seven columns."""
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        ids = live_shaped_rows(connection)
    _alembic(postgres, "upgrade", "0010")
    run_id = uuid4()
    with postgres.begin() as connection:
        connection.execute(text(
            "INSERT INTO engine_run (id, proposal_id, created_at, created_by, status, inputs_json, outputs_json, "
            "versions_json, adopted) VALUES (:id, :proposal, now(), 'mcp', 'ok', '{}', '{}', '{}', false)"),
            {"id": run_id, "proposal": ids["proposal_a"]})
    _alembic(postgres, "upgrade", "0011")

    with postgres.connect() as connection:
        row = connection.execute(text(
            "SELECT legacy_evidence_status, schema_version, baseline_id, inputs_sha256, outputs_sha256, artifacts_json, "
            "artifacts_sha256 FROM engine_run WHERE id = :id"), {"id": run_id}).one()
    assert tuple(row) == ("not_assessed", 1, None, None, None, None, None)
    assert _delete_actions(postgres)["fk_engine_run_baseline_id"] == "n"

    _alembic(postgres, "downgrade", "0010")
    inspector = inspect(postgres)
    assert not {"estimate_baseline", "estimation_artifact", "engine_run_trace", "estimate_audit_event"} & set(
        inspector.get_table_names())
    assert not {"baseline_id", "schema_version", "inputs_sha256", "outputs_sha256", "artifacts_json",
                "artifacts_sha256", "legacy_evidence_status"} & {c["name"] for c in inspector.get_columns("engine_run")}


def test_0012_estimate_checks_up_down(postgres) -> None:
    """0012: the check tables match the models and cascade from proposal, run and check; downgrade drops them."""
    _alembic(postgres, "upgrade", "0011")
    assert not {"estimate_check", "estimate_check_reconciliation"} & set(inspect(postgres).get_table_names())
    _alembic(postgres, "upgrade", "0012")
    inspector = inspect(postgres)
    for name in ("estimate_check", "estimate_check_reconciliation"):
        assert {c["name"] for c in inspector.get_columns(name)} == {c.name for c in SQLModel.metadata.tables[name].columns}
    actions = _delete_actions(postgres)
    assert {actions[name] for name in CASCADE_FKS_0012} == {"c"}

    _alembic(postgres, "downgrade", "0011")
    assert not {"estimate_check", "estimate_check_reconciliation"} & set(inspect(postgres).get_table_names())


def test_0013_write_jobs_up_down(postgres) -> None:
    """0013: write_job matches its model, cascades from its proposal and allows one active job per proposal."""
    _alembic(postgres, "upgrade", "0012")
    assert "write_job" not in inspect(postgres).get_table_names()
    _alembic(postgres, "upgrade", "0013")
    inspector = inspect(postgres)
    assert {c["name"] for c in inspector.get_columns("write_job")} == {
        c.name for c in SQLModel.metadata.tables["write_job"].columns} - {"membership_id", "priority", "org_concurrency"}  # 0029, 0037
    assert _delete_actions(postgres)["write_job_proposal_id_fkey"] == "c"
    with postgres.connect() as connection:
        definition = connection.execute(text(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
            "AND indexname = 'uq_write_job_active_proposal'")).scalar()
    assert definition is not None and "UNIQUE" in definition and "queued" in definition and "running" in definition

    _alembic(postgres, "downgrade", "0012")
    assert "write_job" not in inspect(postgres).get_table_names()


def test_0014_estimate_comparisons_up_down(postgres) -> None:
    """0014: comparisons match the model, cascade from proposal/base/scenario and uniquely own their scenario run."""
    _alembic(postgres, "upgrade", "0013")
    assert "estimate_comparison" not in inspect(postgres).get_table_names()
    _alembic(postgres, "upgrade", "0014")
    inspector = inspect(postgres)
    assert {c["name"] for c in inspector.get_columns("estimate_comparison")} == {
        c.name for c in SQLModel.metadata.tables["estimate_comparison"].columns}
    actions = _delete_actions(postgres)
    assert {actions[name] for name in CASCADE_FKS_0014} == {"c"}
    assert any(constraint["column_names"] == ["scenario_run_id"]
               for constraint in inspector.get_unique_constraints("estimate_comparison"))
    assert {"ix_estimate_comparison_proposal_id", "ix_estimate_comparison_base_run_id"} <= {
        index["name"] for index in inspector.get_indexes("estimate_comparison")}

    _alembic(postgres, "downgrade", "0013")
    assert "estimate_comparison" not in inspect(postgres).get_table_names()


def test_0015_planning_documents_up_down(postgres) -> None:
    """0015 preserves legacy proposal defaults and adds the document/version tables and foreign keys."""
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        ids = live_shaped_rows(connection)
    _alembic(postgres, "upgrade", "0014")
    assert not {"planning_document", "planning_document_version"} & set(inspect(postgres).get_table_names())

    _alembic(postgres, "upgrade", "0015")
    assert _revision(postgres) == "0015"
    with postgres.connect() as connection:
        settings = connection.execute(text(
            "SELECT document_profile, planning_document_kinds_json, bidding_methodology, max_block_hours "
            "FROM proposal WHERE id = :id"), {"id": ids["proposal_a"]}).one()
    assert tuple(settings) == ("general", "[]", "sfp", None)

    inspector = inspect(postgres)
    for name in ("planning_document", "planning_document_version"):
        assert {c["name"] for c in inspector.get_columns(name)} == {
            c.name for c in SQLModel.metadata.tables[name].columns}
    actions = _delete_actions(postgres)
    assert {actions[name] for name in CASCADE_FKS_0015} == {"c"}
    assert {actions[name] for name in SET_NULL_FKS_0015} == {"n"}
    assert any(constraint["column_names"] == ["proposal_id", "kind"]
               for constraint in inspector.get_unique_constraints("planning_document"))
    assert any(constraint["column_names"] == ["document_id", "version"]
               for constraint in inspector.get_unique_constraints("planning_document_version"))
    assert {"ix_planning_document_proposal_id"} <= {
        index["name"] for index in inspector.get_indexes("planning_document")}
    assert {"ix_planning_document_version_document_id"} <= {
        index["name"] for index in inspector.get_indexes("planning_document_version")}

    _alembic(postgres, "downgrade", "0014")
    inspector = inspect(postgres)
    assert not {"planning_document", "planning_document_version"} & set(inspector.get_table_names())
    assert not {"document_profile", "planning_document_kinds_json", "bidding_methodology", "max_block_hours"} & {
        c["name"] for c in inspector.get_columns("proposal")}


def test_cascade_delete_on_postgres(postgres) -> None:
    """The SQLite cascade tests (tests/test_cascade_delete.py) on the migrated Postgres schema."""
    run_migrations(postgres)
    assert_delete_cascades(postgres)
    assert_delete_cascades(postgres, loaded=True)
    assert_client_with_proposals_is_restricted(postgres)


def test_timestamptz_skips_columns_that_are_already_aware(postgres) -> None:
    """A database create_all built fresh already has aware columns: 0003 must not shift their values."""
    _alembic(postgres, "upgrade", "0002")
    with postgres.begin() as connection:
        connection.execute(text("ALTER TABLE client ALTER COLUMN created_at TYPE timestamptz USING created_at AT TIME ZONE 'UTC'"))
        connection.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))
        connection.execute(text("INSERT INTO client (id, company_name, billing_rate, created_at, updated_at) "
                                f"VALUES (gen_random_uuid(), 'Aware Co', 125, '{LIVE_STAMP}+00', '{LIVE_STAMP}')"))
    _alembic(postgres, "upgrade", "0003")
    with postgres.connect() as connection:
        stamp = connection.execute(text("SELECT created_at FROM client")).scalar()
    assert stamp == datetime(2026, 5, 19, 20, 7, 27, 642000, tzinfo=timezone.utc)


def test_downgrade_base_leaves_no_tables(postgres) -> None:
    run_migrations(postgres)
    _alembic(postgres, "downgrade", "base")
    assert _revision(postgres) is None
    assert inspect(postgres).get_table_names() == ["alembic_version"]  # Alembic's own, now empty


def test_upgrade_is_idempotent(postgres, caplog) -> None:
    """A restart against a migrated database is a no-op: no DDL, the same revision, one db.migrate line per run.

    In process env.py leaves logging alone: alembic.ini's fileConfig would swap the root handlers (and the redaction
    filter app.core.logging puts on them) and silence the app's loggers.
    """
    caplog.set_level(logging.INFO, logger="app.core.db")
    root_handlers = list(logging.getLogger().handlers)
    run_migrations(postgres)
    statements: list[str] = []

    def capture(_conn, _cursor, statement, *_):
        statements.append(statement)

    event.listen(postgres, "after_cursor_execute", capture)
    try:
        run_migrations(postgres)
    finally:
        event.remove(postgres, "after_cursor_execute", capture)
    assert statements, "the second run read nothing; the listener saw no statements"
    assert [s for s in statements if re.match(r"\s*(CREATE|ALTER|DROP)\b", s, re.IGNORECASE)] == []
    head = _head()
    assert _revision(postgres) == head
    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("db.migrate ")]
    assert len(lines) == 2
    assert re.fullmatch(rf"db\.migrate from=none to={head} seconds=\d+\.\d{{2}}", lines[0])
    assert re.fullmatch(rf"db\.migrate from={head} to={head} seconds=\d+\.\d{{2}}", lines[1])
    assert logging.getLogger().handlers == root_handlers


def test_baseline_detects_pre_alembic_schema(postgres) -> None:
    """A database the previous release built (every table, no alembic_version) is adopted as 0001, not rebuilt."""
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        connection.execute(text("DROP TABLE alembic_version"))
        connection.execute(text("INSERT INTO client (id, company_name, billing_rate, created_at, updated_at) "
                                "VALUES (gen_random_uuid(), 'Kept Co', 125, now(), now())"))
    run_migrations(postgres)
    assert _revision(postgres) == _head()
    assert "ix_campaign_variant" in {index["name"] for index in inspect(postgres).get_indexes("campaign")}
    with postgres.connect() as connection:
        assert connection.execute(text("SELECT company_name FROM client")).scalars().all() == ["Kept Co"]


def test_baseline_refuses_incomplete_pre_alembic_schema(postgres) -> None:
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        connection.execute(text("DROP TABLE alembic_version"))
        connection.execute(text("ALTER TABLE proposal DROP COLUMN include_visuals"))
    with pytest.raises(RuntimeError, match=re.escape(REFUSAL)):
        run_migrations(postgres)
    assert not inspect(postgres).has_table("alembic_version")  # the refused upgrade rolled back whole


def test_0016_offerings_up_down(postgres) -> None:
    """0016 backfills campaigns as kind=campaign and adds the offering columns, index and set-null foreign key."""
    _alembic(postgres, "upgrade", "0015")
    with postgres.begin() as connection:
        connection.execute(text(
            "INSERT INTO campaign (id, name, variant, is_active, default_pricing_method, default_billing_rate, "
            "tools_json, workflow_schema_json, pricing_schema_json, win_themes_json, default_deliverables_json, "
            "default_exclusions_json, default_pricing_table_json, thunderstaff_defaults_json, created_at, updated_at) "
            "VALUES (gen_random_uuid(), 'Old', 'hoyack_consultative', true, 'auto', 125, '[]', '{}', '{}', '[]', '[]', "
            "'[]', '[]', '{}', now(), now())"))
    _alembic(postgres, "upgrade", "0016")
    assert _revision(postgres) == "0016"
    with postgres.connect() as connection:
        row = connection.execute(text(
            "SELECT kind, offering_key, planning_json, review_gate_default FROM campaign")).one()
    assert tuple(row) == ("campaign", None, "{}", False)
    inspector = inspect(postgres)
    for name, later in (("campaign", {"organization_id", "default_contract_ids_json"}), ("proposal", {"quote_terms_json", "organization_id", "membership_id", "defaults_snapshot", "valid_until", "validity_mode", "owner_membership_id"})):  # later: added after 0016
        assert {c["name"] for c in inspector.get_columns(name)} == {
            c.name for c in SQLModel.metadata.tables[name].columns} - later
    assert {actions for actions in [_delete_actions(postgres)[n] for n in SET_NULL_FKS_0016]} == {"n"}
    indexes = {i["name"]: i for i in inspector.get_indexes("campaign")}
    assert indexes["ix_campaign_offering_key"]["unique"] and "ix_campaign_kind" in indexes

    _alembic(postgres, "downgrade", "0015")
    inspector = inspect(postgres)
    assert "offering_key" not in {c["name"] for c in inspector.get_columns("campaign")}
    assert "offering_id" not in {c["name"] for c in inspector.get_columns("proposal")}


def test_0017_sales_funnel_handoffs_up_down(postgres) -> None:
    """0017 stores idempotent source revisions and cascades with the proposal and write job."""
    _alembic(postgres, "upgrade", "0016")
    assert "sales_funnel_handoff" not in inspect(postgres).get_table_names()
    _alembic(postgres, "upgrade", "0017")
    assert _revision(postgres) == "0017"
    inspector = inspect(postgres)
    assert {c["name"] for c in inspector.get_columns("sales_funnel_handoff")} == {
        c.name for c in SQLModel.metadata.tables["sales_funnel_handoff"].columns}
    assert {actions for actions in [_delete_actions(postgres)[n] for n in CASCADE_FKS_0017]} == {"c"}
    indexes = {i["name"]: i for i in inspector.get_indexes("sales_funnel_handoff")}
    assert indexes["ix_sales_funnel_handoff_idempotency_key"]["unique"]
    assert "ix_sales_funnel_handoff_source_id" in indexes
    assert any(constraint["column_names"] == ["source_id", "submission_revision"]
               for constraint in inspector.get_unique_constraints("sales_funnel_handoff"))

    _alembic(postgres, "downgrade", "0016")
    assert "sales_funnel_handoff" not in inspect(postgres).get_table_names()


def test_0018_scopes_sales_funnel_handoffs_up_down(postgres) -> None:
    _alembic(postgres, "upgrade", "0017")
    _alembic(postgres, "upgrade", "0018")
    assert _revision(postgres) == "0018"
    inspector = inspect(postgres)
    idempotency = next(
        column
        for column in inspector.get_columns("sales_funnel_handoff")
        if column["name"] == "idempotency_key"
    )
    assert idempotency["type"].length == 255
    unique = {
        tuple(constraint["column_names"])
        for constraint in inspector.get_unique_constraints("sales_funnel_handoff")
    }
    assert ("organization_id", "idempotency_key") in unique
    assert ("organization_id", "source_id", "submission_revision") in unique
    indexes = {index["name"] for index in inspector.get_indexes("sales_funnel_handoff")}
    assert "ix_sales_funnel_handoff_organization_source" in indexes
    assert "ix_sales_funnel_handoff_idempotency_key" not in indexes
    assert "ix_sales_funnel_handoff_source_id" not in indexes

    _alembic(postgres, "downgrade", "0017")
    inspector = inspect(postgres)
    indexes = {index["name"] for index in inspector.get_indexes("sales_funnel_handoff")}
    assert "ix_sales_funnel_handoff_idempotency_key" in indexes
    assert "ix_sales_funnel_handoff_source_id" in indexes
    assert "ix_sales_funnel_handoff_organization_source" not in indexes


def test_0019_quote_lines_up_down(postgres) -> None:
    """0019 adds proposal.quote_terms_json and the four quote tables, and downgrade removes them."""
    _alembic(postgres, "upgrade", "0018")
    _alembic(postgres, "upgrade", "0019")
    assert _revision(postgres) == "0019"
    inspector = inspect(postgres)
    for name in ("catalog_item", "offering_item", "quote_line", "quote_version"):
        assert {c["name"] for c in inspector.get_columns(name)} == {
            c.name for c in SQLModel.metadata.tables[name].columns} - (
                {"organization_id", "target_margin"} if name == "catalog_item" else set())  # added by 0021 and 0036
    assert "quote_terms_json" in {c["name"] for c in inspector.get_columns("proposal")}
    actions = _delete_actions(postgres)
    assert {actions[n] for n in CASCADE_FKS_0019} == {"c"} and {actions[n] for n in SET_NULL_FKS_0019} == {"n"}

    _alembic(postgres, "downgrade", "0018")
    inspector = inspect(postgres)
    assert "sales_funnel_handoff" in inspector.get_table_names()
    assert not {"catalog_item", "offering_item", "quote_line", "quote_version"} & set(inspector.get_table_names())
    assert "quote_terms_json" not in {c["name"] for c in inspector.get_columns("proposal")}


def test_0020_api_credentials_up_down(postgres) -> None:
    """0020: the machine-key table matches the model, a key prefix is unique and a role is member or viewer."""
    _alembic(postgres, "upgrade", "0019")
    assert "api_credential" not in inspect(postgres).get_table_names()
    _alembic(postgres, "upgrade", "0020")
    inspector = inspect(postgres)
    assert {c["name"] for c in inspector.get_columns("api_credential")} == {
        c.name for c in SQLModel.metadata.tables["api_credential"].columns} - {"membership_id", "created_by_membership_id"}
    assert any(constraint["column_names"] == ["key_prefix"]
               for constraint in inspector.get_unique_constraints("api_credential"))
    insert = ("INSERT INTO api_credential (id, organization_id, name, key_prefix, secret_hash, role, created_at) "
              "VALUES (gen_random_uuid(), gen_random_uuid(), 'k', :prefix, 'h', :role, now())")
    with postgres.begin() as connection:
        connection.execute(text(insert), {"prefix": "prop_a", "role": "member"})
    with pytest.raises(IntegrityError), postgres.begin() as connection:
        connection.execute(text(insert), {"prefix": "prop_b", "role": "owner"})

    _alembic(postgres, "downgrade", "0019")
    assert "api_credential" not in inspect(postgres).get_table_names()


def test_0021_organization_on_root_tables_up_down(postgres) -> None:
    """0021: live rows stay, with no organization; client and proposal match the models; a proposal and its client
    cannot be of two organizations; downgrade takes all of it away again."""
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        ids = live_shaped_rows(connection)
    _alembic(postgres, "upgrade", "0021")
    assert _revision(postgres) == "0021"
    inspector = inspect(postgres)
    for name in ("client", "proposal"):
        assert {c["name"] for c in inspector.get_columns(name)} == {
            c.name for c in SQLModel.metadata.tables[name].columns} - {"membership_id", "defaults_snapshot", "valid_until", "validity_mode", "owner_membership_id"}
        assert f"ix_{name}_organization_id" in {index["name"] for index in inspector.get_indexes(name)}
    assert _delete_actions(postgres)[RESTRICT_FK_0021] == "r"
    with postgres.connect() as connection:
        assert connection.execute(text("SELECT count(*), count(organization_id) FROM proposal")).one()[1] == 0
        client_id = connection.execute(text("SELECT client_id FROM proposal WHERE id = :id"),
                                       {"id": ids["proposal_a"]}).scalar()
    with postgres.begin() as connection:  # the client first, as scripts/assign_organization.py does
        connection.execute(text("UPDATE client SET organization_id = gen_random_uuid() WHERE id = :id"),
                           {"id": client_id})
    with pytest.raises(IntegrityError), postgres.begin() as connection:
        connection.execute(text("UPDATE proposal SET organization_id = gen_random_uuid() WHERE id = :id"),
                           {"id": ids["proposal_a"]})
    with postgres.begin() as connection:
        connection.execute(text("UPDATE proposal SET organization_id = c.organization_id FROM client c "
                                "WHERE proposal.id = :id AND c.id = proposal.client_id"), {"id": ids["proposal_a"]})

    _alembic(postgres, "downgrade", "0020")
    inspector = inspect(postgres)
    for name in ("client", "proposal"):
        assert "organization_id" not in {c["name"] for c in inspector.get_columns(name)}
    assert RESTRICT_FK_0021 not in _delete_actions(postgres)


def test_0025_copies_every_profile_row(postgres) -> None:
    _alembic(postgres, "upgrade", "0024")
    org = uuid.uuid4()
    insert = text("INSERT INTO agentconfig (id, name, agent_key, organization_id, settings_json, is_active, created_at, updated_at) "
                  "VALUES (gen_random_uuid(), 'p', 'company_profile', :o, :s, true, now(), now())")
    with postgres.begin() as c:
        c.execute(insert, {"o": None, "s": json.dumps({"policies": ["No warranty."], "prepared_by": "Hoyack Proposals Desk",
                                                       "rate_floor": 180, "retired_setting": 1})})
        c.execute(insert, {"o": org, "s": json.dumps({"prepared_by": "Acme Desk"})})
    _alembic(postgres, "upgrade", "0025")
    with postgres.connect() as c:
        rows = {r[0]: r[1:] for r in c.execute(text("SELECT organization_id, version, updated_by, settings FROM org_settings"))}
        assert rows[None][:2] == (1, "system") and rows[org][:2] == (1, "system")
        assert rows[None][2] == {"writer": {"policies": ["No warranty."]}, "identity": {"prepared_by": "Hoyack Proposals Desk"},
                                 "internal_pricing": {"rate_floor": 180}}
        assert rows[org][2] == {"identity": {"prepared_by": "Acme Desk"}}
        assert sorted(c.execute(text("SELECT organization_id IS NULL, version, actor_id, settings_group FROM settings_event")).all()) \
            == [(False, 1, "system", "created"), (True, 1, "system", "created")]
        assert c.execute(text("SELECT count(*) FROM agentconfig WHERE agent_key = 'company_profile'")).scalar() == 0
    with pytest.raises(IntegrityError), postgres.begin() as c:   # one null row only
        c.execute(text("INSERT INTO org_settings (id, organization_id, settings, version, updated_by, updated_at) "
                       "VALUES (gen_random_uuid(), NULL, '{}', 1, 'x', now())"))
    with pytest.raises(DBAPIError, match="append-only"), postgres.begin() as c:
        c.execute(text("UPDATE settings_event SET actor_name = 'x'"))
    with pytest.raises(DBAPIError, match="append-only"), postgres.begin() as c:
        c.execute(text("DELETE FROM settings_event"))
    _alembic(postgres, "downgrade", "0024")
    assert {"org_settings", "settings_event"}.isdisjoint(inspect(postgres).get_table_names())
    with postgres.connect() as c:
        back = dict(c.execute(text("SELECT organization_id, settings_json FROM agentconfig WHERE agent_key = 'company_profile'")).all())
    assert json.loads(back[None])["rate_floor"] == 180 and json.loads(back[org])["prepared_by"] == "Acme Desk"


def test_0025_on_a_database_without_a_profile_creates_no_row(postgres) -> None:
    _alembic(postgres, "upgrade", "0025")
    with postgres.connect() as c:
        assert c.execute(text("SELECT count(*) FROM org_settings")).scalar() == 0


def test_0026_defaults_snapshot_up_down(postgres) -> None:
    _alembic(postgres, "upgrade", "0025")
    _alembic(postgres, "upgrade", "0026")
    column = next(c for c in inspect(postgres).get_columns("proposal") if c["name"] == "defaults_snapshot")
    assert column["nullable"] is True and type(column["type"]).__name__ == "JSONB"
    _alembic(postgres, "downgrade", "0025")
    assert "defaults_snapshot" not in {c["name"] for c in inspect(postgres).get_columns("proposal")}


STEP3_COMMERCIAL_NULL = {"default_support_annual_percent": 15.0, "default_payment_terms": None}
STEP3_COMMERCIAL_ORG = {"default_support_annual_percent": 10.0,
                        "default_payment_terms": {"type": "net", "advance_percent": 30, "net_days": 45}}


def _settings_rows(engine) -> dict:
    with engine.connect() as c:
        return {r[0]: (r[1], r[2]) for r in c.execute(text("SELECT organization_id, version, settings FROM org_settings"))}


def _last_events(engine) -> dict:
    with engine.connect() as c:
        rows = c.execute(text("SELECT DISTINCT ON (organization_id) organization_id, version, actor_id, settings_group, "
                              "changes FROM settings_event ORDER BY organization_id, version DESC")).all()
    return {r[0]: r[1:] for r in rows}


def test_0027_commercial_settings_up_down(postgres) -> None:
    from app.schemas.org_settings import CommercialSettings

    from app.services.org_settings_seed import seed_settings

    _alembic(postgres, "upgrade", "0026")
    org, done, client_id, proposal_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    final = seed_settings(None).model_dump(mode="json")
    insert_row = text("INSERT INTO org_settings (id, organization_id, settings, version, updated_by, updated_at) "
                      "VALUES (gen_random_uuid(), :o, CAST(:s AS jsonb), 1, 'system', now())")
    with postgres.begin() as c:
        c.execute(insert_row, {"o": None, "s": json.dumps({"commercial": STEP3_COMMERCIAL_NULL,
                                                           "identity": {"prepared_by": "Brandon Cross"}})})
        c.execute(insert_row, {"o": org, "s": json.dumps({"commercial": STEP3_COMMERCIAL_ORG})})
        c.execute(insert_row, {"o": done, "s": json.dumps(final)})  # already in the final shape: left alone
        c.execute(text("INSERT INTO agentconfig (id, name, agent_key, organization_id, settings_json, is_active, "
                       "created_at, updated_at) VALUES (gen_random_uuid(), 'Writer', 'proposal_writer', NULL, :s, true, "
                       "now(), now())"), {"s": json.dumps({"default_weekly_hours": 12})})
        c.execute(text("INSERT INTO client (id, company_name, billing_rate, created_at, updated_at) "
                       "VALUES (:id, 'Rate Co', 125, now(), now())"), {"id": client_id})
        c.execute(text(
            "INSERT INTO proposal (id, client_id, title, status, version, prepared_by, input_mode, msa_template, "
            "campaign_ids_json, pricing_method, upwork_safe, include_visuals, created_at, updated_at) "
            "VALUES (:id, :client, 'Kept', 'draft', 1, 'Brandon', 'manual', 'standard', '[]', 'hourly', false, false, "
            "now(), now())"), {"id": proposal_id, "client": client_id})
    _alembic(postgres, "upgrade", "0027")
    rows = _settings_rows(postgres)
    null_version, null_settings = rows[None]
    org_version, org_settings = rows[org]
    null_group = CommercialSettings.model_validate(null_settings["commercial"])
    assert null_group.weekly_pace_hours == 12 and null_group.short_bid_budget_max == 10000
    assert null_settings["commercial"]["payment_terms"]["hourly"] == {"advance_percent": 20, "net_days": None}
    assert null_settings["identity"] == {"prepared_by": "Brandon Cross"}  # other groups untouched
    org_group = CommercialSettings.model_validate(org_settings["commercial"])
    assert org_settings["commercial"]["payment_terms"]["hourly"] == {"advance_percent": 30, "net_days": 45}
    assert org_group.default_support_annual_percent == 10.0 and org_group.weekly_pace_hours == 15  # no config of its own
    assert (null_version, org_version) == (2, 2)
    events = _last_events(postgres)
    for organization_id, old_terms in ((None, None), (org, STEP3_COMMERCIAL_ORG["default_payment_terms"])):
        version, actor, group, changes = events[organization_id]
        assert (version, actor, group) == (2, "system", "commercial")
        removed = next(change for change in changes if change["field"] == "commercial.default_payment_terms")
        assert removed["old"] == old_terms and removed["new"] is None
        assert {change["field"] for change in changes} >= {
            "commercial.payment_terms", "commercial.default_billing_rate", "commercial.weekly_pace_hours",
            "commercial.max_pace_hours", "commercial.short_bid_budget_max", "commercial.quote_defaults",
            "commercial.validity_days"}
    inspector = inspect(postgres)
    assert next(c for c in inspector.get_columns("client") if c["name"] == "billing_rate")["nullable"] is True
    assert next(c for c in inspector.get_columns("proposal") if c["name"] == "valid_until")["nullable"] is True
    with postgres.connect() as c:
        assert c.execute(text("SELECT billing_rate FROM client WHERE id = :id"), {"id": client_id}).scalar() == 125
        assert c.execute(text("SELECT valid_until FROM proposal WHERE id = :id"), {"id": proposal_id}).scalar() is None
    assert rows[done] == (1, final) and done not in _last_events(postgres)

    with postgres.begin() as c:
        c.execute(text("UPDATE client SET billing_rate = NULL WHERE id = :id"), {"id": client_id})
    _alembic(postgres, "downgrade", "0026")
    inspector = inspect(postgres)
    assert next(c for c in inspector.get_columns("client") if c["name"] == "billing_rate")["nullable"] is False
    assert "valid_until" not in {c["name"] for c in inspector.get_columns("proposal")}
    with postgres.connect() as c:
        assert c.execute(text("SELECT billing_rate FROM client WHERE id = :id"), {"id": client_id}).scalar() == 125
    rows = _settings_rows(postgres)
    assert rows[None] == (3, {"commercial": STEP3_COMMERCIAL_NULL, "identity": {"prepared_by": "Brandon Cross"}})
    assert rows[org] == (3, {"commercial": {"default_support_annual_percent": 10.0, "default_payment_terms": {
        "type": "deposit_monthly", "advance_percent": 30, "net_days": 45}}})
    assert _last_events(postgres)[org][:3] == (3, "system", "commercial")
    assert rows[done][0] == 2  # the final shape goes back to step 3's too


def test_0027_fills_a_commercial_group_step_3_left_out(postgres) -> None:
    """0025 copied only the keys a profile had: a document with no commercial group reads the step 3 defaults."""
    from app.schemas.org_settings import CommercialSettings

    _alembic(postgres, "upgrade", "0026")
    with postgres.begin() as c:
        c.execute(text("INSERT INTO org_settings (id, organization_id, settings, version, updated_by, updated_at) "
                       "VALUES (gen_random_uuid(), NULL, CAST(:s AS jsonb), 1, 'system', now())"),
                  {"s": json.dumps({"identity": {"prepared_by": "Desk"}})})
    _alembic(postgres, "upgrade", "0027")
    version, settings = _settings_rows(postgres)[None]
    group = CommercialSettings.model_validate(settings["commercial"])
    assert (version, group.default_support_annual_percent, group.weekly_pace_hours) == (2, 15.0, 15)


def test_0028_identity_contract_document_settings_up_down(postgres) -> None:
    """0028 adds the identity, contract and document-defaults groups: the seed for the null row and the internal copy
    (prepared_by "Brandon Cross"), the neutral blanks for every other organization row (it cannot ask core for the
    organization's kind; a client never prints Hoyack)."""
    from app.schemas.org_settings import OrgSettings
    from app.services.org_settings_seed import seed_settings
    from app.services.settings_store import NEUTRAL_SETTINGS, _without_unused

    final = _without_unused(seed_settings(None).model_dump(mode="json"))  # the later settings are not stored at all
    neutral = NEUTRAL_SETTINGS.model_dump(mode="json")
    neutral_identity = {k: v for k, v in neutral["identity"].items() if k != "prepared_by"}
    _alembic(postgres, "upgrade", "0027")
    commercial = final["commercial"]
    a, b, c_done, d, e = (uuid.uuid4() for _ in range(5))
    stored = {
        None: {"commercial": commercial, "identity": {"prepared_by": "Brandon Cross"}},
        a: {"commercial": commercial, "identity": {"prepared_by": "Proposal team"}},
        b: {"commercial": commercial},
        c_done: final,
        d: {"commercial": commercial, "identity": {"prepared_by": "Brandon Cross"}},
        e: {"commercial": commercial, "identity": {"prepared_by": "Acme desk"}},
    }
    insert_row = text("INSERT INTO org_settings (id, organization_id, settings, version, updated_by, updated_at) "
                      "VALUES (gen_random_uuid(), :o, CAST(:s AS jsonb), 1, 'system', now())")
    with postgres.begin() as c:
        for organization_id, settings in stored.items():
            c.execute(insert_row, {"o": organization_id, "s": json.dumps(settings)})
    _alembic(postgres, "upgrade", "0028")
    rows = _settings_rows(postgres)
    seeded = {**final["identity"], "prepared_by": "Brandon Cross"}
    for organization_id in (None, d):
        assert rows[organization_id][1]["identity"] == seeded
        assert rows[organization_id][1]["contract"] == final["contract"]
    assert rows[a][1]["identity"] == {**neutral_identity, "prepared_by": "Proposal team"}
    assert rows[b][1]["identity"] == {**neutral_identity, "prepared_by": "Proposal team"}
    assert rows[e][1]["identity"] == {**neutral_identity, "prepared_by": "Acme desk"}
    for organization_id in (a, b, e):
        assert rows[organization_id][1]["contract"] == neutral["contract"]
        assert rows[organization_id][1]["contract"]["default_msa_template"] == "none"
    events = _last_events(postgres)
    for organization_id in (None, a, b, d, e):
        version, settings = rows[organization_id]
        assert settings["document_defaults"] == final["document_defaults"]
        assert settings["commercial"] == commercial
        OrgSettings.model_validate(settings)
        assert version == 2
        event_version, actor, group, changes = events[organization_id]
        assert (event_version, actor, group) == (2, "system", "settings_upgrade")
        assert {change["field"] for change in changes} >= {
            "identity.legal_name", "contract.default_msa_template", "document_defaults.upwork_safe"}
        assert all(change["old"] is None for change in changes)
    assert "identity.prepared_by" in {change["field"] for change in events[b][3]}
    assert "identity.prepared_by" not in {change["field"] for change in events[a][3]}
    assert rows[c_done] == (1, final) and c_done not in events

    _alembic(postgres, "upgrade", "0028")  # at head already: nothing changes
    assert _settings_rows(postgres) == rows

    _alembic(postgres, "downgrade", "0027")
    rows = _settings_rows(postgres)
    assert rows[None] == (3, stored[None])
    assert rows[d] == (3, stored[d]) and rows[e] == (3, stored[e]) and rows[a] == (3, stored[a])
    assert rows[b] == (3, {"commercial": commercial, "identity": {"prepared_by": "Proposal team"}})
    event_version, actor, group, changes = _last_events(postgres)[b]
    assert (event_version, actor, group) == (3, "system", "settings_upgrade")
    assert {change["field"] for change in changes} >= {"identity.legal_name", "contract.default_msa_template"}
    assert all(change["new"] is None for change in changes)


def test_0031_generation_usage_kind_up_down(postgres) -> None:
    """0031: kind is NOT NULL, defaults to 'write', and the rows already there become writes; downgrade drops it."""
    _alembic(postgres, "upgrade", "0030")
    run, proposal = uuid4(), uuid4()
    with postgres.begin() as connection:
        connection.execute(text(
            "INSERT INTO generation_usage (id, organization_id, written_proposal_id, agent_run_id, created_at) "
            "VALUES (:id, :org, :proposal, :run, now())"),
            {"id": uuid4(), "org": uuid4(), "proposal": proposal, "run": run})
    assert "kind" not in {c["name"] for c in inspect(postgres).get_columns("generation_usage")}

    _alembic(postgres, "upgrade", "0031")
    columns = {c["name"]: c for c in inspect(postgres).get_columns("generation_usage")}
    assert set(columns) == {c.name for c in SQLModel.metadata.tables["generation_usage"].columns}
    assert columns["kind"]["nullable"] is False
    with postgres.begin() as connection:
        assert connection.execute(text("SELECT kind FROM generation_usage")).scalars().all() == ["write"]
        connection.execute(text(
            "INSERT INTO generation_usage (id, organization_id, written_proposal_id, agent_run_id, created_at, kind) "
            "VALUES (:id, :org, :proposal, :run, now(), 'section')"),
            {"id": uuid4(), "org": uuid4(), "proposal": proposal, "run": uuid4()})

    _alembic(postgres, "downgrade", "0030")
    assert "kind" not in {c["name"] for c in inspect(postgres).get_columns("generation_usage")}


def test_run_migrations_off_refuses_a_database_behind_head(postgres, monkeypatch) -> None:
    """PROPOSER_RUN_MIGRATIONS=0 (staging): a database behind head stops start-up and is left as it was."""
    from app.core import db
    from app.core.config import get_settings

    _alembic(postgres, "upgrade", "0029")
    monkeypatch.setattr(get_settings(), "proposer_run_migrations", False)
    with pytest.raises(RuntimeError, match=r"at revision 0029 and this build needs"):
        db.init_db(postgres)
    assert _revision(postgres) == "0029"


def test_run_migrations_off_at_head_starts_without_upgrading(postgres, monkeypatch) -> None:
    from app.core import db
    from app.core.config import get_settings

    _alembic(postgres, "upgrade", "head")
    monkeypatch.setattr(get_settings(), "proposer_run_migrations", False)

    def refuse(_engine):
        raise AssertionError("run_migrations must not be called with PROPOSER_RUN_MIGRATIONS=0")

    monkeypatch.setattr(db, "run_migrations", refuse)
    monkeypatch.setattr(db, "engine", postgres)  # the seeders open their sessions on the module engine
    db.init_db(postgres)
    assert _revision(postgres) == _head()


def test_0032_proposal_owner_up_down(postgres) -> None:
    """0032 without `core`: the owner column, its index and the CHECK appear; downgrade removes them."""
    _alembic(postgres, "upgrade", "0031")
    _alembic(postgres, "upgrade", "0032")
    columns = {c["name"] for c in inspect(postgres).get_columns("proposal")}
    assert "owner_membership_id" in columns
    assert "created_by_membership_id" in {c["name"] for c in inspect(postgres).get_columns("api_credential")}
    assert "ix_proposal_owner_membership_id" in {i["name"] for i in inspect(postgres).get_indexes("proposal")}
    assert "ck_proposal_owner_required" in {c["name"] for c in inspect(postgres).get_check_constraints("proposal")}
    _alembic(postgres, "downgrade", "0031")
    assert "owner_membership_id" not in {c["name"] for c in inspect(postgres).get_columns("proposal")}
    assert "created_by_membership_id" not in {c["name"] for c in inspect(postgres).get_columns("api_credential")}


def _insert_minimal(connection, table: str, values: dict) -> None:
    """Insert a row giving every NOT NULL column without a default a plain value of its type, plus `values`."""
    required = connection.execute(text(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = :t AND is_nullable = 'NO' AND column_default IS NULL"), {"t": table}).all()
    plain = {"text": "", "character varying": "", "boolean": False, "integer": 0, "bigint": 0, "double precision": 0,
             "numeric": 0, "json": "[]", "jsonb": "[]", "timestamp with time zone": datetime.now(timezone.utc),
             "timestamp without time zone": datetime.now(), "uuid": uuid4()}
    row = {name: plain[kind] for name, kind in required if name not in values} | values
    columns = ", ".join(row)
    connection.execute(text(f"INSERT INTO {table} ({columns}) VALUES ({', '.join(':' + c for c in row)})"), row)


def test_0032_refuses_org_proposals_without_core(postgres) -> None:
    """A proposal with an organization and no `core` to find its owner stops the upgrade; nothing changes."""
    _alembic(postgres, "upgrade", "0031")
    client, org = uuid4(), uuid4()
    with postgres.begin() as connection:
        _insert_minimal(connection, "client", {"id": client, "company_name": "Acme", "organization_id": org})
        _insert_minimal(connection, "proposal", {"id": uuid4(), "client_id": client, "title": "T",
                                                 "organization_id": org})
    with pytest.raises(RuntimeError, match="no core schema"):
        _alembic(postgres, "upgrade", "0032")
    assert _revision(postgres) == "0031"
    assert "owner_membership_id" not in {c["name"] for c in inspect(postgres).get_columns("proposal")}


def test_0033_retire_thunderstaff_up_down(postgres) -> None:
    """0033 deletes the unreferenced retired campaign and its agent config; the column stays; downgrade restores nothing."""
    _alembic(postgres, "upgrade", "0032")
    campaign_row = text(
        "INSERT INTO campaign (id, name, variant, is_active, default_pricing_method, default_billing_rate, "
        "tools_json, workflow_schema_json, pricing_schema_json, win_themes_json, default_deliverables_json, "
        "default_exclusions_json, default_pricing_table_json, thunderstaff_defaults_json, created_at, updated_at) "
        "VALUES (gen_random_uuid(), :name, :variant, true, 'auto', 125, '[]', '{}', '{}', '[]', '[]', '[]', '[]', '{}', "
        "now(), now())")
    names = text("SELECT name FROM campaign")
    with postgres.begin() as c:
        c.execute(campaign_row, {"name": "ThunderStaff Subscription", "variant": "thunderstaff_subscription"})
        c.execute(campaign_row, {"name": "AI Automation", "variant": "hoyack_consultative"})
        c.execute(text("INSERT INTO agentconfig (id, name, agent_key, organization_id, settings_json, is_active, "
                       "created_at, updated_at) VALUES (gen_random_uuid(), 'TS', 'thunderstaff_writer', NULL, '{}', true, "
                       "now(), now())"))
    _alembic(postgres, "upgrade", "0033")
    assert _revision(postgres) == "0033"
    with postgres.connect() as c:
        assert [row[0] for row in c.execute(names)] == ["AI Automation"]
        assert c.execute(text("SELECT count(*) FROM agentconfig WHERE agent_key = 'thunderstaff_writer'")).scalar() == 0
    _alembic(postgres, "downgrade", "0032")
    assert _revision(postgres) == "0032"
    assert "thunderstaff_defaults_json" in {column["name"] for column in inspect(postgres).get_columns("campaign")}
    with postgres.connect() as c:
        assert [row[0] for row in c.execute(names)] == ["AI Automation"]


def test_0034_offer_templates_foundation_up_down(postgres) -> None:
    """0034 creates the five offer-template tables and nothing else; downgrade drops them."""
    _alembic(postgres, "upgrade", "0033")
    assert not set(OFFER_TEMPLATE_TABLES) & set(inspect(postgres).get_table_names())
    _alembic(postgres, "upgrade", "0034")
    inspector = inspect(postgres)
    for name in OFFER_TEMPLATE_TABLES:
        assert {c["name"] for c in inspector.get_columns(name)} == {c.name for c in SQLModel.metadata.tables[name].columns}
    actions = _delete_actions(postgres)
    assert {actions[n] for n in RESTRICT_FKS_OFFER_TEMPLATES} == {"r"} and {actions[n] for n in CASCADE_FKS_OFFER_TEMPLATES} == {"c"}
    assert {"uq_labor_role_org_key", "uq_labor_role_local_key"} <= {i["name"] for i in inspector.get_indexes("labor_role")}
    insert = "INSERT INTO labor_role (id, key, name, active, created_at, updated_at) VALUES (gen_random_uuid(), 'l1', 'L1', true, now(), now())"
    with postgres.begin() as connection:
        connection.execute(text(insert))
    with pytest.raises(IntegrityError), postgres.begin() as connection:
        connection.execute(text(insert))                      # the local twin: one key among rows with no organization
    _alembic(postgres, "downgrade", "0033")
    assert not set(OFFER_TEMPLATE_TABLES) & set(inspect(postgres).get_table_names())


def test_0035_offering_blueprint_up_down(postgres) -> None:
    """0035 creates offering_blueprint (no foreign key, two indexes) and nothing else; downgrade drops it."""
    _alembic(postgres, "upgrade", "0034")
    before = set(inspect(postgres).get_table_names())
    assert "offering_blueprint" not in before
    _alembic(postgres, "upgrade", "0035")
    inspector = inspect(postgres)
    assert set(inspector.get_table_names()) - before == {"offering_blueprint"}
    assert inspector.get_foreign_keys("offering_blueprint") == []
    assert {index["name"]: index["column_names"] for index in inspector.get_indexes("offering_blueprint")} == {
        "ix_offering_blueprint_organization_status": ["organization_id", "status"], "ix_offering_blueprint_shared": ["shared"]}
    columns = {column["name"]: column["nullable"] for column in inspector.get_columns("offering_blueprint")}
    assert [name for name, nullable in columns.items() if nullable] == ["organization_id", "source_offering_key", "created_by"]
    _alembic(postgres, "downgrade", "0034")
    assert set(inspect(postgres).get_table_names()) == before


def test_0036_catalog_item_target_margin_up_down(postgres) -> None:
    """0036 adds the nullable, checked catalog_item.target_margin and nothing else; downgrade drops it with its values."""
    _alembic(postgres, "upgrade", "0035")
    assert "target_margin" not in {c["name"] for c in inspect(postgres).get_columns("catalog_item")}
    with postgres.begin() as connection:
        connection.execute(text("INSERT INTO catalog_item (id, name, kind, unit, billing, unit_price, taxable, deposit_included, active, source, "
                                "created_at, updated_at, description) VALUES (gen_random_uuid(), 'old', 'recurring_service', 'each', 'monthly', 0, "
                                "false, true, true, 'manual', now(), now(), '')"))
    before = {c["name"] for c in inspect(postgres).get_columns("catalog_item")}
    _alembic(postgres, "upgrade", "0036")
    columns = {c["name"]: c for c in inspect(postgres).get_columns("catalog_item")}
    assert set(columns) - before == {"target_margin"} and columns["target_margin"]["nullable"]
    assert (columns["target_margin"]["type"].precision, columns["target_margin"]["type"].scale) == (7, 6)
    with postgres.begin() as connection:
        assert connection.execute(text("SELECT target_margin FROM catalog_item")).scalar() is None
        connection.execute(text("UPDATE catalog_item SET target_margin = 0.5"))
    for bad in ("1", "-0.1"):
        with pytest.raises(IntegrityError), postgres.begin() as connection:
            connection.execute(text(f"UPDATE catalog_item SET target_margin = {bad}"))
    _alembic(postgres, "downgrade", "0035")
    assert {c["name"] for c in inspect(postgres).get_columns("catalog_item")} == before


def test_0037_write_job_priority_up_down(postgres) -> None:
    """0037 adds write_job.priority (smallint, not null, default 0) and write_job.org_concurrency (smallint, null) and
    nothing else; a job queued before it gets 0 and null, and downgrade drops both columns and keeps the job."""
    _alembic(postgres, "upgrade", "0036")
    assert not {"priority", "org_concurrency"} & {c["name"] for c in inspect(postgres).get_columns("write_job")}
    with postgres.begin() as connection:
        proposal = connection.execute(text("SELECT gen_random_uuid()")).scalar()
        connection.execute(text("SET LOCAL session_replication_role = replica"))  # no proposal row needed for this job
        connection.execute(text("INSERT INTO write_job (id, proposal_id, kind, payload_json, status, created_at) VALUES "
                                "(gen_random_uuid(), :proposal, 'write_proposal', '{}', 'queued', now())"), {"proposal": proposal})
    before = {c["name"] for c in inspect(postgres).get_columns("write_job")}
    _alembic(postgres, "upgrade", "0037")
    columns = {c["name"]: c for c in inspect(postgres).get_columns("write_job")}
    assert set(columns) - before == {"priority", "org_concurrency"}
    assert columns["priority"]["nullable"] is False and columns["org_concurrency"]["nullable"] is True
    assert {name: columns[name]["type"].__class__.__name__ for name in ("priority", "org_concurrency")} == {
        "priority": "SMALLINT", "org_concurrency": "SMALLINT"}
    assert set(columns) == {c.name for c in SQLModel.metadata.tables["write_job"].columns}
    with postgres.begin() as connection:
        assert connection.execute(text("SELECT priority, org_concurrency FROM write_job")).one() == (0, None)
    _alembic(postgres, "downgrade", "0036")
    assert {c["name"] for c in inspect(postgres).get_columns("write_job")} == before
    with postgres.begin() as connection:
        assert connection.execute(text("SELECT count(*) FROM write_job")).scalar() == 1
    _alembic(postgres, "upgrade", "0037")
    assert _revision(postgres) == "0037"


def test_0044_validity_mode_up_down(postgres) -> None:
    """0044 adds proposal.validity_mode (not null, default 'default') and nothing else: every proposal there is keeps its
    date and all its other values, a row written by the version before it gets the default, and downgrade drops the
    column and keeps the rows."""
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        ids = live_shaped_rows(connection)
    _alembic(postgres, "upgrade", "0043")
    assert _revision(postgres) == "0043"
    with postgres.begin() as connection:
        connection.execute(text("UPDATE proposal SET valid_until = '2026-12-31' WHERE id = :id"), {"id": ids["proposal_a"]})

    def rows():
        with postgres.connect() as connection:
            return {row["id"]: dict(row) for row in connection.execute(text("SELECT * FROM proposal")).mappings()}

    before = rows()
    assert len(before) == 2 and "validity_mode" not in before[ids["proposal_a"]]
    _alembic(postgres, "upgrade", "0044")
    assert rows() == {key: {**row, "validity_mode": "default"} for key, row in before.items()}
    column = next(c for c in inspect(postgres).get_columns("proposal") if c["name"] == "validity_mode")
    assert column["nullable"] is False and column["default"].startswith("'default'")
    with postgres.begin() as connection:  # the version before it is still running and names no mode
        connection.execute(text(
            "INSERT INTO proposal (id, client_id, title, status, version, prepared_by, input_mode, msa_template, "
            "campaign_ids_json, pricing_method, upwork_safe, created_at, updated_at) SELECT gen_random_uuid(), client_id, "
            "'Written meanwhile', 'draft', 1, 'Brandon', 'manual', 'standard', '[]', 'hourly', false, now(), now() "
            "FROM proposal WHERE id = :id"), {"id": ids["proposal_a"]})
    assert {row["validity_mode"] for row in rows().values()} == {"default"} and len(rows()) == 3
    with pytest.raises(IntegrityError), postgres.begin() as connection:
        connection.execute(text("UPDATE proposal SET validity_mode = NULL"))
    _alembic(postgres, "downgrade", "0043")
    after = rows()
    assert len(after) == 3 and {key: after[key] for key in before} == before
    _alembic(postgres, "upgrade", "head")
    assert _revision(postgres) == _head() == "0046"


def test_0045_offers_up_down(postgres) -> None:
    """0045 adds three nullable TEXT columns and nothing else: the rows there are keep every value, and downgrade drops
    the columns and keeps the rows."""
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        live_shaped_rows(connection)
    _alembic(postgres, "upgrade", "0044")

    def rows():
        with postgres.connect() as connection:
            return {row["id"]: dict(row) for row in connection.execute(text("SELECT * FROM proposal")).mappings()}

    before, lines = rows(), {c["name"] for c in inspect(postgres).get_columns("quote_line")}
    _alembic(postgres, "upgrade", "0045")
    assert rows() == {key: {**row, "offer_json": None, "acceptance_json": None} for key, row in before.items()}
    columns = {c["name"]: c for c in inspect(postgres).get_columns("quote_line")}
    assert set(columns) == lines | {"offer_json"}
    assert columns["offer_json"]["nullable"] is True and str(columns["offer_json"]["type"]) == "TEXT"
    _alembic(postgres, "downgrade", "0044")
    assert rows() == before and {c["name"] for c in inspect(postgres).get_columns("quote_line")} == lines
    _alembic(postgres, "upgrade", "head")
    assert _revision(postgres) == _head() == "0046"


def test_0046_proposal_send_up_down(postgres) -> None:
    """0046 adds one empty table and nothing else: every proposal keeps every value and has no sent day until it is
    marked Sent. Its rows go with their proposal, and downgrade drops the table and keeps the proposals."""
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        ids = live_shaped_rows(connection)
    _alembic(postgres, "upgrade", "0045")

    def rows():
        with postgres.connect() as connection:
            return {row["id"]: dict(row) for row in connection.execute(text("SELECT * FROM proposal")).mappings()}

    before, tables = rows(), set(inspect(postgres).get_table_names())
    _alembic(postgres, "upgrade", "0046")
    assert rows() == before and set(inspect(postgres).get_table_names()) == tables | {"proposal_send"}
    columns = {c["name"]: (str(c["type"]), c["nullable"]) for c in inspect(postgres).get_columns("proposal_send")}
    assert columns == {"id": ("UUID", False), "proposal_id": ("UUID", False), "sent_at": ("TIMESTAMP", False),
                       "quote_version": ("INTEGER", True)}
    assert _column_types(postgres)[("proposal_send", "sent_at")] == "timestamp with time zone"
    assert [i["name"] for i in inspect(postgres).get_indexes("proposal_send")] == ["ix_proposal_send_proposal_id"]
    with postgres.begin() as connection:
        assert connection.execute(text("SELECT count(*) FROM proposal_send")).scalar() == 0
        for key in ("proposal_a", "proposal_b"):
            connection.execute(text("INSERT INTO proposal_send (id, proposal_id, sent_at) VALUES "
                                    "(gen_random_uuid(), :id, now())"), {"id": ids[key]})
        connection.execute(text("DELETE FROM proposal WHERE id = :id"), {"id": ids["proposal_a"]})
        assert connection.execute(text("SELECT proposal_id FROM proposal_send")).scalars().all() == [ids["proposal_b"]]
    with pytest.raises(IntegrityError), postgres.begin() as connection:  # a sent day belongs to a proposal
        connection.execute(text("INSERT INTO proposal_send (id, proposal_id, sent_at) VALUES "
                                "(gen_random_uuid(), gen_random_uuid(), now())"))
    _alembic(postgres, "downgrade", "0045")
    assert set(inspect(postgres).get_table_names()) == tables
    assert rows() == {ids["proposal_b"]: before[ids["proposal_b"]]}
    _alembic(postgres, "upgrade", "head")
    assert _revision(postgres) == _head() == "0046"
