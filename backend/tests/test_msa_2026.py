from pathlib import Path

import app.services.document_service as docs
from app.models import Client, Proposal
from app.services.msa_template_service import DEFAULT_MSA_FILENAME, list_msa_templates

MSA_2026 = Path(__file__).resolve().parents[2] / "docs" / "MSA-2026.md"


def test_msa_2026_is_the_default_template() -> None:
    assert DEFAULT_MSA_FILENAME == "MSA-2026.md"
    assert Proposal(client_id=Client().id, title="t").msa_template == "MSA-2026.md"
    defaults = [t.filename for t in list_msa_templates() if t.is_default]
    assert defaults == ["MSA-2026.md"]


def test_upwork_safe_scrubs_the_msa_2026_address_completely() -> None:
    first_paragraph = MSA_2026.read_text(encoding="utf-8").split("\n\n")[1]
    proposal = Proposal(client_id=Client().id, title="t", upwork_safe=True)
    scrubbed = docs._upwork_safe_text(first_paragraph, proposal, None)
    for fragment in ("118 Broadway", "#221", "78205", "San Antonio"):
        assert fragment not in scrubbed
