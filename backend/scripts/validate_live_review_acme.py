"""Run one real 16-profile Acme review in a temporary database (no production writes).

One review round only. By default the review is review-only (master revision switched off, so
revision_status is "skipped" and the draft is not revised). With --master-revision the writer then
makes its one real master revision through its configured LLM (--writer-provider/--writer-model, or
the writer defaults), and the script checks the finalized draft kept every protected key.

Requires live Hermes settings, scoped gateway credential and fresh host manifest; --master-revision also
requires a writer LLM key. This incurs inference usage. The deliberately unsupported guarantee must keep
the informational round-1 verdict from passing.
"""

import argparse
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select
from validate_automatic_review_acme import DRAFT, EDITABLE, RFP

from app.models import AgentConfig, AgentRun, Client, Proposal, QARecord
from app.models.adversarial import ReviewPanel
from app.schemas.adversarial import PanelConfig, StartReview
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import proposal_writer_service as pws
from app.services.adversarial.packet import canonical
from app.services.adversarial.service import detail, start
from app.services.adversarial.worker import process_panel


def writer_unavailable(request):
    """None when the writer's LLM can be configured, else the reason (no inference is sent)."""
    try:
        config = pws._resolve_llm_config(request)
        pws._configure_crewai_provider_env(config["provider"])
    except Exception as exc:  # noqa: BLE001 - reported to the operator verbatim
        return f"{type(exc).__name__}: {exc}"
    return None


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--concurrency", type=int, default=3, choices=range(1, 17))
    parser.add_argument(
        "--master-revision",
        action="store_true",
        help="After the review, run the writer's one real master revision (needs a writer LLM key).",
    )
    parser.add_argument("--writer-provider", help="Writer LLM provider for the revision")
    parser.add_argument("--writer-model", help="Writer LLM model for the revision")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    writer_request = {
        k: v
        for k, v in dict(
            llm_provider=args.writer_provider, llm_model=args.writer_model
        ).items()
        if v
    }
    with tempfile.TemporaryDirectory() as directory:
        engine = create_engine(
            f"sqlite:///{directory}/live.db",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(engine, "connect")
        def pragmas(conn, _):
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")

        SQLModel.metadata.create_all(engine)
        # Writer agent settings are read through the global engine: keep them on the temp database.
        with patch("app.core.db.engine", engine):
            if args.master_revision:
                reason = writer_unavailable(ProposalWriterRequest(**writer_request))
                if reason:
                    parser.exit(
                        2,
                        f"--master-revision needs a writer LLM config; none is available ({reason}). "
                        "No inference was sent.\n",
                    )
            with Session(engine) as s:
                client = Client(company_name="Acme (synthetic live acceptance)")
                s.add(client)
                s.flush()
                proposal = Proposal(
                    client_id=client.id, title="Acme intake pilot", msa_template="none"
                )
                s.add(proposal)
                s.flush()
                s.add(
                    QARecord(
                        proposal_id=proposal.id,
                        section="discovery",
                        question_key="meeting_notes",
                        question="Synthetic Acme RFP",
                        answer=RFP,
                    )
                )
                s.add(
                    AgentConfig(
                        name="Live synthetic panel",
                        agent_key="proposal_adversarial_panel",
                        settings_json=PanelConfig(
                            enabled=True,
                            auto_review_on_draft=False,
                            master_revision=True,
                            concurrency=args.concurrency,
                            job_timeout_seconds=600,
                        ).model_dump_json(),
                    )
                )
                base = AgentRun(
                    proposal_id=proposal.id,
                    agent_name="proposal_writer",
                    input_json=canonical(writer_request),
                    output_json=canonical(DRAFT),
                    model_used="synthetic-input",
                )
                s.add(base)
                s.commit()
                base_id = base.id
                panel_id = start(
                    s,
                    proposal.id,
                    StartReview(master_revision=args.master_revision),
                ).id
            process_panel(engine, panel_id)
            with Session(engine) as s:
                result = detail(s, s.get(ReviewPanel, panel_id))
                runs = list(
                    s.exec(
                        select(AgentRun)
                        .where(AgentRun.agent_name == "proposal_writer")
                        .order_by(AgentRun.created_at)
                    ).all()
                )
                latest = runs[-1]
                latest_id, latest_status = str(latest.id), latest.status
                latest_output = json.loads(latest.output_json)
                latest_input = json.loads(latest.input_json)
        (args.output / "panel.json").write_text(
            json.dumps(result, indent=2, default=str)
        )
        jobs = result["rounds"][0]["jobs"]
        revision = result["revision"]
        summary = {
            "mode": "live Hermes inference; synthetic Acme input",
            "master_revision": args.master_revision,
            "status": result["status"],
            "verdict": result["verdict"],
            "rounds": len(result["rounds"]),
            "score": result["rounds"][0]["score"],
            "jobs": len(jobs),
            "completed": sum(j["status"] == "completed" for j in jobs),
            "errors": [
                {"profile": j["profile"], "error": j["error"]}
                for j in jobs
                if j["status"] != "completed"
            ],
            "revision_status": result["revision_status"],
            "decisions": revision["counts"],
            "edits_applied": [e["section"] for e in revision["edits_applied"]],
            "edits_dropped": revision["edits_dropped"],
            "revision_error": revision["error"],
            "writer_runs": len(runs),
            "finalized_run_id": revision["run_id"] or str(base_id),
            "latest_status": latest_status,
            "panel_error": result["error"],
        }
        (args.output / "summary.json").write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary), flush=True)
        assert len(result["rounds"]) == 1, summary
        assert len(jobs) == 16 and summary["completed"] == 16, summary
        assert result["verdict"] != "PASS", (
            "The synthetic draft's unsupported guarantee must prevent a passing verdict"
        )
        assert result["status"] == "completed", summary
        if not args.master_revision:
            assert result["revision_status"] == "skipped", summary
            assert len(runs) == 1 and latest_id == str(base_id), summary
            return
        assert result["revision_status"] in {"applied", "no_applicable_changes"}, summary
        if result["revision_status"] == "no_applicable_changes":
            assert len(runs) == 1 and latest_id == str(base_id), summary
            return
        assert len(runs) == 2 and latest_id == revision["run_id"], summary
        assert latest_input["adversarial_panel_id"] == str(panel_id), latest_input
        assert latest_input["master_revision_of"] == str(base_id), latest_input
        assert set(latest_output) == set(DRAFT), set(latest_output) ^ set(DRAFT)
        for key in sorted(set(DRAFT) - EDITABLE):
            assert canonical(latest_output[key]) == canonical(DRAFT[key]), key


if __name__ == "__main__":
    main()
