"""Reproducible synthetic Acme acceptance run in an isolated SQLite database.

Run from backend: python scripts/validate_gov_acme.py [--live --profile proposal-writer]
Default uses a controlled narrative fixture; --live exercises the configured LLM.
Artifacts are written under generated_documents/gov-acme; no production records are touched.
"""
import argparse
import json
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from sqlmodel import SQLModel, Session, create_engine
from pypdf import PdfReader
from app.core.config import get_settings
from app.models import Client, Proposal
from app.schemas.gov import GovDraftUpdate, GovNarrative, GovSection
from app.schemas.proposal_writer import ProposalWriterRequest, ProposalSectionRegenerateRequest
from app.services import gov_writer_service as gov, proposal_writer_service as pws, document_service as docs
from app.services import document_storage
from app.services.document_profiles import parse_draft
from test_gov import seed, acme_narrative


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--profile", default=None, help="Hermes profile for a --live run; blank uses HERMES_PROFILE (default proposal-writer)")
    args = parser.parse_args()
    directory = Path("generated_documents/gov-acme").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    get_settings().generated_documents_dir = str(directory)
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    report = {"synthetic": True, "mode": "live" if args.live else "controlled_fixture", "samples": []}
    with Session(engine) as session, patch.object(pws, "_proposal_campaigns", return_value=[]), patch.object(pws, "_active_agent_settings", return_value={}):
        for full_context in [True, False]:
            proposal = seed(session, context=full_context)
            if not full_context:
                proposal.title = "Synthetic Acme Private Proposal"
                session.add(proposal); session.commit()
            request = ProposalWriterRequest(hermes_profile=args.profile, force_llm=True, research_mode="off")
            if args.live:
                run = pws.run_proposal_writer(session, proposal.id, request)
            else:
                with patch.object(gov, "_generate_narrative", side_effect=acme_narrative):
                    run = pws.run_proposal_writer(session, proposal.id, request)
            draft = parse_draft(json.loads(run.output_json))
            original_snapshot = draft.pricing_snapshot
            technical = next(s for s in draft.sections if s.id == "technical_approach")
            technical.content += "\n\nSynthetic operator edit: Acme's operations lead reviews the pilot acceptance record."
            pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=draft.sections))
            if full_context:
                regen_request = ProposalSectionRegenerateRequest(section_key="executive_summary", instruction="Keep this concise; emphasize human approval and evidence-based acceptance. This is a fictional test.")
                if args.live:
                    pws.regenerate_proposal_section(session, proposal.id, regen_request)
                else:
                    with patch.object(gov, "_generate_narrative", return_value=GovNarrative(sections=[GovSection(id="executive_summary", content="Acme's proposed pilot retains human approval and validates acceptance against supplied test documents.")])):
                        pws.regenerate_proposal_section(session, proposal.id, regen_request)
            draft = pws.latest_proposal_draft(session, proposal.id)
            assert draft.pricing_snapshot == original_snapshot
            assert "Synthetic operator edit" in next(s for s in draft.sections if s.id == "technical_approach").content
            html = directory / ("acme-rfp-preview.html" if full_context else "acme-private-preview.html")
            html.write_text(docs.render_preview_html(session, proposal.id))
            artifacts = {"html": str(html)}
            for name, function in [("md", docs.generate_markdown), ("docx", docs.generate_docx), ("pdf", docs.generate_pdf)]:
                # The synthetic draft keeps owner-input markers ("[Input needed: ...]"); since WS2 the export check
                # blocks them, so the validation forces the export and asserts the check reported each one.
                document = function(session, proposal.id, force=True)
                found = json.loads(document.check_report_json)
                assert found["forced"] is True and "placeholder" in found["overridden"], found
                artifacts[name] = str(document_storage.resolve(document.storage_key))
            pdf = PdfReader(artifacts["pdf"])
            text = "\n".join(p.extract_text() for p in pdf.pages)
            assert "DRAFT" in text and "18,000.00" in text
            assert "Technical Approach" in text and "Issues You Face" not in text
            if full_context:
                assert all(f"ACME-R{i}" in text for i in range(1, 6))
            item = {"title": proposal.title, "model": run.model_used, "pdf_pages": len(pdf.pages), "artifacts": artifacts,
                    "open_review_items": [r.model_dump() for r in draft.review_items if not r.resolved]}
            report["samples"].append(item)
            Path(artifacts["md"]).with_suffix(".draft.json").write_text(draft.model_dump_json(indent=2))
            print(json.dumps({"title": proposal.title, "model": run.model_used, "pdf_pages": len(pdf.pages), "open_review_items": len(item["open_review_items"])}), flush=True)
    (directory / "validation-report.json").write_text(json.dumps(report, indent=2))
    print(f"Report: {directory / 'validation-report.json'}", flush=True)


if __name__ == "__main__":
    main()
