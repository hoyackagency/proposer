"""Run one real 16-profile Acme review in a temporary database (no production writes).

Requires live Hermes settings, scoped gateway credential and fresh host manifest.
This incurs inference usage. Deliberately unsupported claims should block approval.
"""

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine
from validate_automatic_review_acme import DRAFT, RFP

from app.models import AgentConfig, AgentRun, Client, Proposal, QARecord
from app.models.adversarial import ReviewPanel
from app.schemas.adversarial import PanelConfig, StartReview
from app.services.adversarial.packet import canonical
from app.services.adversarial.service import detail, start
from app.services.adversarial.worker import process_panel


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--concurrency", type=int, default=3, choices=range(1, 17))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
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
                        max_rounds=1,
                        concurrency=args.concurrency,
                        job_timeout_seconds=600,
                    ).model_dump_json(),
                )
            )
            s.add(
                AgentRun(
                    proposal_id=proposal.id,
                    agent_name="proposal_writer",
                    input_json="{}",
                    output_json=canonical(DRAFT),
                    model_used="synthetic-input",
                )
            )
            s.commit()
            panel_id = start(
                s, proposal.id, StartReview(max_rounds=1, auto_redraft=False)
            ).id
        process_panel(engine, panel_id)
        with Session(engine) as s:
            result = detail(s, s.get(ReviewPanel, panel_id))
        (args.output / "panel.json").write_text(
            json.dumps(result, indent=2, default=str)
        )
        jobs = result["rounds"][0]["jobs"]
        summary = {
            "mode": "live Hermes inference; synthetic Acme input",
            "status": result["status"],
            "verdict": result["verdict"],
            "score": result["rounds"][0]["score"],
            "jobs": len(jobs),
            "completed": sum(j["status"] == "completed" for j in jobs),
            "errors": [
                {"profile": j["profile"], "error": j["error"]}
                for j in jobs
                if j["status"] != "completed"
            ],
            "selected_run_id": str(result["selected_run_id"]),
        }
        (args.output / "summary.json").write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary), flush=True)
        assert len(jobs) == 16 and summary["completed"] == 16, summary
        assert result["selected_run_id"], summary
        assert result["verdict"] != "PASS", (
            "The synthetic draft's unsupported guarantee must prevent approval"
        )


if __name__ == "__main__":
    main()
