import re
from decimal import Decimal

import pytest

import app.services.document_service as docs
from app.models import Client
from app.services.engine_runs import service
from tests.engine_run_fixtures import lmi_available, lmi_input
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401

pytestmark = pytest.mark.skipif(not lmi_available(), reason="LMI mechanics files are not available locally")


def test_lmi_r3_at_30_renders_end_to_end(bound) -> None:
    http, s, proposal, draft, tmp_path = bound
    client = s.get(Client, proposal.client_id)
    client.entity_type, client.formation_jurisdiction, client.contact_title = "corporation", "Ohio", "President"
    s.add(client); s.commit()
    run = service.create_run(s, proposal.id, lmi_input())
    service.adopt(s, proposal.id, run.id)
    service.set_offer(s, proposal.id, run.id, "R3@30")
    s.refresh(proposal)
    assert not proposal.upwork_safe

    row = next(r for r in run.outputs["client"]["menu"] if r["row_id"] == "R3@30")
    fee = Decimal(row["fee"])
    assert sum(Decimal(a) for a in row["milestone_amounts"].values()) == fee

    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "out")
    text = open(tmp_path / "out" / record.storage_key, encoding="utf-8").read()
    body = text.split("# **Master Services Agreement**", 1)[0]
    assert f"${fee:,.2f}" in body

    schedule = text.split("## **Schedule and Responsibilities**")[1].split("## **Fees and Payment**")[0]
    line = next(l for l in schedule.splitlines() if "Final completion" in l)
    assert "September" in line and "2027" in line
