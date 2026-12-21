"""A new proposal takes the organization's document defaults for the fields its request leaves out (Unified Settings
step 6, Task 8). A field the request sends is kept, even when it equals the model's column default."""

from uuid import UUID, uuid4

from app.core.config import get_settings
from app.main import app
from app.models import Campaign, Client, Proposal
from app.schemas.org_settings import ContractSettings, DocumentDefaults
from app.services import msa_template_service as templates
from app.services import sales_funnel
from app.services.proposal_writer_service import effective_pricing_method
from app.services.settings_store import get_org_settings, write_group

from tests.settings_fixtures import (
    ACME, _TEST_ACTOR, bound_key, http, owner_client, signed_in,  # noqa: F401
)
from tests.test_sales_funnel import brief  # noqa: F401

ELEVEN = ("proposal_template", "document_profile", "bidding_methodology", "pricing_method", "upwork_safe",
          "include_charts", "include_glance", "include_visuals", "hide_scope_limitations", "source_backed", "msa_template")


def _with(session, group, model, **fields):
    current = getattr(get_org_settings(session, ACME), group)
    write_group(session, ACME, group, model.model_validate({**current.model_dump(), **fields}),
                expected_version=None, actor=_TEST_ACTOR)


def _client_id(session) -> str:
    client = Client(company_name="Acme", organization_id=ACME)
    session.add(client)
    session.commit()
    return str(client.id)


def _post(client, client_id, **extra):
    return client.post("/api/v1/proposals", json={"client_id": client_id, "title": "t", **extra})


def _msa_in(tmp_path, monkeypatch, name="MSA-2024.md"):
    monkeypatch.setattr(templates, "DOCS_DIR", tmp_path / "legacy")
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(tmp_path / "exports"))
    monkeypatch.setattr(get_settings(), "storage_bucket", "")
    templates.save_msa_template(name, "Terms", ACME)


def test_create_applies_the_organizations_defaults_to_omitted_fields(owner_client, db_session, tmp_path, monkeypatch):
    _msa_in(tmp_path, monkeypatch)
    _with(db_session, "document_defaults", DocumentDefaults, upwork_safe=True, document_profile="software_development",
          pricing_method="fixed_price")
    _with(db_session, "contract", ContractSettings, default_msa_template="MSA-2024.md")
    response = _post(owner_client, _client_id(db_session))
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["upwork_safe"], body["document_profile"], body["msa_template"]) == (
        True, "software_development", "MSA-2024.md")
    # The pricing method is resolved when the writer prices: the row stays auto and the organization's applies last.
    assert body["pricing_method"] == "auto"
    assert effective_pricing_method(None, db_session.get(Proposal, UUID(body["id"])), []) == "fixed_price"


def test_a_campaigns_pricing_method_beats_the_organizations_default(owner_client, db_session):
    _with(db_session, "document_defaults", DocumentDefaults, pricing_method="fixed_price")
    body = _post(owner_client, _client_id(db_session), msa_template="none").json()
    proposal = db_session.get(Proposal, UUID(body["id"]))
    campaign = Campaign(name="Retainers", organization_id=ACME, default_pricing_method="subscription")
    assert effective_pricing_method(None, proposal, [campaign]) == "subscription"
    auto_campaign = Campaign(name="Any", organization_id=ACME)
    assert effective_pricing_method(None, proposal, [auto_campaign]) == "fixed_price"
    chosen = _post(owner_client, _client_id(db_session), msa_template="none", pricing_method="t_and_m").json()
    assert effective_pricing_method(None, db_session.get(Proposal, UUID(chosen["id"])), [campaign]) == "t_and_m"


def test_an_offering_still_plans_under_changed_document_defaults(owner_client, db_session):
    _with(db_session, "document_defaults", DocumentDefaults, document_profile="planning", bidding_methodology="mixed")
    created = owner_client.post("/api/v1/offerings", json={"name": "Greenfield", "profile": {"key": "greenfield", "planning": {
        "enabled": True, "document_profile": "software_development", "kinds": ["brd", "jira_plan"], "methodology": "story_points",
        "max_block_hours": 100}}})
    assert created.status_code == 201, created.text
    body = _post(owner_client, _client_id(db_session), msa_template="none", offering_key="greenfield").json()
    assert (body["document_profile"], body["bidding_methodology"], body["planning_document_kinds"],
            body["max_block_hours"]) == ("software_development", "story_points", ["brd", "jira_plan"], 100)
    nulls = _post(owner_client, _client_id(db_session), msa_template="none", offering_key="greenfield",
                  document_profile=None, max_block_hours=None).json()  # an explicit null is not sent: the offering applies
    assert (nulls["document_profile"], nulls["max_block_hours"]) == ("software_development", 100)
    kept = _post(owner_client, _client_id(db_session), msa_template="none", offering_key="greenfield",
                 bidding_methodology="bottom_up").json()
    assert (kept["document_profile"], kept["bidding_methodology"]) == ("software_development", "bottom_up")


def test_create_keeps_an_explicit_value_equal_to_the_code_default(owner_client, db_session):
    _with(db_session, "document_defaults", DocumentDefaults, upwork_safe=True)
    response = _post(owner_client, _client_id(db_session), upwork_safe=False, msa_template="none")
    assert response.status_code == 200, response.text
    assert response.json()["upwork_safe"] is False


def test_an_explicit_null_takes_the_default_like_an_omitted_field(owner_client, db_session):
    _with(db_session, "document_defaults", DocumentDefaults, include_charts=False)
    response = _post(owner_client, _client_id(db_session), include_charts=None, msa_template="none")
    assert response.status_code == 200, response.text
    assert response.json()["include_charts"] is False


def test_an_updraft_bid_keeps_its_fields_and_takes_the_rest(owner_client, db_session):
    _with(db_session, "document_defaults", DocumentDefaults, document_profile="software_development",
          bidding_methodology="story_points", proposal_template="gov", source_backed=True, upwork_safe=False,
          hide_scope_limitations=True)
    response = _post(owner_client, _client_id(db_session), notes="n", input_mode="updraft", pricing_method="t_and_m",
                     billing_rate_override=90, upwork_safe=True, hide_scope_limitations=False,
                     campaign_ids_json="[]", msa_template="none")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["pricing_method"], body["billing_rate_override"], body["upwork_safe"], body["hide_scope_limitations"],
            body["msa_template"]) == ("t_and_m", 90, True, False, "none")
    assert (body["document_profile"], body["bidding_methodology"], body["proposal_template"],
            body["source_backed"]) == ("software_development", "story_points", "gov", True)


def test_a_private_only_draft_keeps_its_fixed_shape(signed_in, db_session):
    _with(db_session, "document_defaults", DocumentDefaults, upwork_safe=False, include_visuals=True,
          proposal_template="gov")
    _with(db_session, "contract", ContractSettings, default_msa_template="MSA-2024.md")
    client = signed_in(bound_key("member"), membership_role="member")
    response = _post(client, _client_id(db_session))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["planning_document_kinds"] == []
    assert (body["msa_template"], body["upwork_safe"], body["include_visuals"], body["proposal_template"]) == (
        "none", True, False, "default")


def test_import_keeps_an_explicit_template_and_handoff_takes_the_defaults(owner_client, db_session, tmp_path, monkeypatch):
    _msa_in(tmp_path, monkeypatch)
    _with(db_session, "document_defaults", DocumentDefaults, proposal_template="gov")
    _with(db_session, "contract", ContractSettings, default_msa_template="MSA-2024.md")
    client_id = _client_id(db_session)
    report = {"sections": {}}
    explicit = owner_client.post("/api/v1/proposals/import", json={
        "client_id": client_id, "report": report, "proposal_template": "default", "msa_template": "none"})
    assert explicit.status_code == 200, explicit.text
    assert (explicit.json()["proposal_template"], explicit.json()["msa_template"]) == ("default", "none")
    omitted = owner_client.post("/api/v1/proposals/import", json={"client_id": client_id, "report": report})
    assert omitted.status_code == 200, omitted.text
    assert (omitted.json()["proposal_template"], omitted.json()["msa_template"]) == ("gov", "MSA-2024.md")

    raw = brief(organization_id=ACME, source_id=uuid4())
    handoff = sales_funnel.receive(db_session, raw, f"key-{uuid4()}", sales_funnel.parse_brief(raw))
    made = db_session.get(Proposal, handoff.proposal_id)
    assert (made.proposal_template, made.msa_template) == ("gov", "MSA-2024.md")


def test_existing_proposals_are_not_touched_by_a_default_change(owner_client, db_session):
    client_id = _client_id(db_session)
    before = _post(owner_client, client_id, msa_template="none").json()
    _with(db_session, "document_defaults", DocumentDefaults, upwork_safe=True, include_glance=False)
    after = owner_client.get(f"/api/v1/proposals/{before['id']}").json()
    assert (after["upwork_safe"], after["include_glance"]) == (before["upwork_safe"], before["include_glance"]) == (False, True)


def test_openapi_advertises_no_literal_document_defaults():
    document = app.openapi()
    create = document["components"]["schemas"]["ProposalCreate"]["properties"]
    for name in ELEVEN:
        assert "default" not in create[name] or create[name]["default"] is None, name
        assert create[name]["description"] == "Omit to use the organization's default.", name
    imported = document["components"]["schemas"]["ProposalImportRequest"]["properties"]
    for name in ("proposal_template", "msa_template"):
        assert imported[name].get("default") is None, name
    assert "MSA-2026.md" not in str(document)


def test_fill_from_default_template_explicit_template_or_supplied_documents(owner_client, db_session):
    from app.services.planning_documents.templates import READY_MADE

    _with(db_session, "document_defaults", DocumentDefaults, document_profile="msp")
    client = _client_id(db_session)

    def create(**kwargs):
        response = _post(owner_client, client, msa_template="none", **kwargs)
        assert response.status_code == 200, response.text
        return response.json()

    msp = create()
    assert msp["planning_document_kinds"] == READY_MADE["msp"].kinds and msp["max_block_hours"] is None
    assert create(document_profile="consulting")["planning_document_kinds"] == READY_MADE["consulting"].kinds
    assert create(planning_document_kinds=["brd"])["planning_document_kinds"] == ["brd"]
    assert create(planning_document_kinds=[])["planning_document_kinds"] == []
    software = create(document_profile="software_development", bidding_methodology="story_points")
    assert software["planning_document_kinds"] == READY_MADE["software_development"].kinds
    assert software["max_block_hours"] == 100
    assert create(document_profile="software_development", max_block_hours=48)["max_block_hours"] == 48
    assert db_session.get(Proposal, UUID(msp["id"])).planning_document_kinds == READY_MADE["msp"].kinds


def test_fill_fallback_and_bind_later_keeps_custom_choices(owner_client, db_session, caplog):
    from app.services.settings_store import ensure_org_row

    client = _client_id(db_session)
    plan = {"enabled": True, "document_profile": "consulting", "kinds": ["raci"], "methodology": "sfp"}
    response = owner_client.post("/api/v1/offerings", json={
        "name": "Advisory", "profile": {"key": "advisory", "planning": plan},
    })
    assert response.status_code == 201, response.text
    _with(db_session, "document_defaults", DocumentDefaults, document_profile="msp")
    for name in ("msp", "ws_missing"):
        if name == "ws_missing":
            row = ensure_org_row(db_session, ACME)
            row.settings = {**row.settings, "document_defaults": {
                **row.settings["document_defaults"], "document_profile": name, "bidding_methodology": "story_points",
            }}
            db_session.add(row)
            db_session.commit()
        created = _post(owner_client, client, msa_template="none").json()
        assert created["document_profile"] == name
        if name == "ws_missing":
            assert set(created["planning_document_kinds"]) == {"brd", "delivery_plan", "jira_plan"}
            assert created["max_block_hours"] is None
            assert f"planning_templates.fill_fallback organization_id={ACME}" in caplog.text
        attached = owner_client.patch(f"/api/v1/proposals/{created['id']}", json={"offering_key": "advisory"})
        assert attached.json()["planning_document_kinds"] == ["raci"], attached.text
        custom = _post(owner_client, client, msa_template="none", planning_document_kinds=["ux"]).json()
        kept = owner_client.patch(f"/api/v1/proposals/{custom['id']}", json={"offering_key": "advisory"})
        assert kept.json()["planning_document_kinds"] == ["ux"]
