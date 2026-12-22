# ruff: noqa: F401,F811 -- pytest fixtures
"""An item that was read is shown with what it lacks, in plain words, and can be completed and saved."""
import re

import pytest

from app.models import Campaign
from app.services.settings_store import NEUTRAL_SETTINGS
from app.services.setup_fill import diff
from app.services.setup_fill.sections import CSV_TEMPLATES
from tests.settings_fixtures import CLIENT_ORG, http, person, signed_in
from tests.test_setup_fill_autofill import ROOT, block, member

WORK = {"title": "Warehouse system rollout", "client_name": "Acme Logistics", "summary": "Replaced the warehouse system."}
# What a person must never be shown: a stored field name, a dotted path or the validator's own wording.
JARGON = re.compile(r"[a-z]_[a-z]|\w\.\w+\.\w|\[\d+\]|Field required|Value error|Input should|should have|type=")


def doc(**steps):
    return {"format": "northstar-setup", "version": 1, **steps}


def review(document, **kwargs):
    return {section.id: section for section in diff.propose(document, ["master"], NEUTRAL_SETTINGS, **kwargs)}


def said(field):
    return " ".join(filter(None, (field.label, field.note, field.invalid_reason,
                                  *(f"{gap.label} {gap.help} {gap.example}" for gap in field.missing_fields))))


def test_project_without_client_type_keeps_what_was_read_and_names_the_gap():
    section = review(doc(experience={"past_performance": [WORK]}))["experience.past_performance"]
    field, = section.fields
    assert section.state == "ready" and field.status == "invalid" and not field.default_accept
    assert field.label == "Past project: Warehouse system rollout"
    assert field.proposed == WORK and field.invalid_reason is None and field.current is None
    gap, = field.missing_fields
    assert gap.model_dump() == {
        "field": "client_type", "label": "Client type", "example": "Independent retailer", "max_length": 160,
        "help": "The kind of client the work was for, such as a regional distributor or a city council. "
                "Leave out the client's name."}
    assert field.note == "Add a client type to use this past project."
    assert not JARGON.search(said(field))


def test_every_required_detail_is_asked_for_and_blank_counts_as_missing():
    work = {"title": " ", "client_type": "", "summary": None, "outcomes": ["Cut picking time"], "id": "supplied"}
    fields = review(doc(experience={"past_performance": [work]},
                        services={"offerings": [{"name": "  ", "description": "Help desk"}]}))
    project, = fields["experience.past_performance"].fields
    assert project.label == "Past project 1" and project.proposed == {"outcomes": ["Cut picking time"]}
    assert [(gap.field, gap.label, gap.max_length) for gap in project.missing_fields] == [
        ("title", "Title", 160), ("client_type", "Client type", 160), ("summary", "Summary", 1200)]
    assert project.note == "Add a title, a client type and a summary to use this past project."
    service, = fields["services.offerings"].fields
    assert service.label == "Service 1" and service.proposed == {"description": "Help desk"}
    assert service.missing_fields[0].model_dump() == {
        "field": "name", "label": "Name", "help": "A short name for the service.", "example": "Website review",
        "max_length": None}
    assert service.note == "Add a name to use this service." and not service.default_accept
    assert all(section.state == "ready" for section in fields.values())


def test_labels_carry_the_item_name():
    long = "Annual  review\nof " + "x" * 100
    sections = review(doc(
        services={"offerings": [{"name": "Managed IT support"}, {"description": "No name"}, {"name": 7}, "Repairs"]},
        experience={"past_performance": [{**WORK, "client_type": "Distributor", "title": long}]},
        facts={"rules": ["Use short sentences."], "facts": ["We deliver in English."]},
        contracts={"library": [{"kind": "nda", "title": "Confidentiality agreement", "body_markdown": "Text"},
                               {"kind": "nda", "body_markdown": "Text"}]}))
    labels = [field.label for section in sections.values() for field in section.fields]
    assert labels == ["Service: Managed IT support", "Service 2", "Service 3", "Service 4",
                      "Past project: Annual review of " + "x" * 63, "Writing rule 1", "Business fact 1",
                      "Contract: Confidentiality agreement", "Contract 2"]
    assert [section.title for section in sections.values()] == [
        "Offerings", "Past performance", "Writing rules", "Business facts", "Contract library"]
    template = CSV_TEMPLATES["past-performance.csv"]
    rows = [dict(zip(template.headers, ("Market", "Shop", "", "", "Review"), strict=False)), {"client_type": "Shop"}]
    csv = diff.propose(doc(experience={"past_performance": rows}), ["master"], NEUTRAL_SETTINGS, csv=True)[0]
    assert [field.label for field in csv.fields] == ["Past project: Market (row 2)", "Past project 2 (row 3)"]
    assert csv.fields[1].note == "Row 3. Add a title and a summary to use this past project."


def test_a_row_that_cannot_be_used_says_why_in_plain_sentences_and_shows_what_was_read():
    offer = {"name": "Support", "description": "d" * 400, "default_pricing_method": "hourly", "price": 5,
             "default_billing_rate": -1, "deliverables": ["Report"]}
    sections = review(doc(
        services={"offerings": [offer, "Repairs"]},
        contracts={"library": [{"title": "NDA", "kind": "contract", "body_markdown": "Both parties agree."},
                               {"kind": "nda", "body_markdown": " "}, {"kind": "nda", "title": "Blank", "body_markdown": " "}]},
        experience={"past_performance": [{**WORK, "client_type": "x" * 161, "tags": "retail"}]}))
    service, other = sections["services.offerings"].fields
    assert service.status == "invalid" and not service.missing_fields and service.invalid_reason == (
        "Default pricing method must be Auto-select pricing, Time & materials, Fixed price, Value pricing, "
        'Subscription or License. Default billing rate must be more than 0. We do not read a detail called "price" '
        "here. Remove it.")
    # Known details only, long text cut short: the card is never blank and never huge.
    assert service.proposed == {**{key: offer[key] for key in offer if key != "price"}, "description": "d" * 300}
    assert other.invalid_reason == "This service is not in the expected form." and other.proposed is None
    wrong, unnamed, blank = sections["contracts.library"].fields
    assert wrong.invalid_reason == (
        "Kind must be Master services agreement (MSA), Statement of work terms, Non-disclosure agreement (NDA), "
        "Terms and conditions or Data processing agreement (DPA).")
    assert wrong.label == "Contract: NDA" and wrong.proposed["title"] == "NDA" and wrong.proposed["kind"] == "contract"
    assert unnamed.invalid_reason == "Name is missing. The contract text is empty." and not unnamed.missing_fields
    assert blank.invalid_reason == "The contract text is empty."
    project, = sections["experience.past_performance"].fields
    assert project.invalid_reason == "Client type is too long. Keep it to 160 characters. Tags must be a list."
    assert project.proposed["title"] == WORK["title"] and len(project.proposed["client_type"]) == 161
    for section in sections.values():
        assert section.state == "invalid"
        for field in section.fields:
            assert not field.default_accept and not JARGON.search(said(field)), said(field)


def test_a_missing_detail_is_named_beside_the_other_problems_and_an_unclear_match_shows_the_item():
    saved = [Campaign(name="Other", kind="offering", offering_key="managed_it"),
             Campaign(name="Managed IT", kind="offering", offering_key="legacy")]
    offers = review(doc(services={"offerings": [{"name": "Managed IT", "description": "Monitoring"},
                                                {"description": "Help desk", "default_billing_rate": 0}]}),
                    offerings=saved)["services.offerings"]
    twice, unnamed = offers.fields
    assert twice.status == "invalid" and not twice.missing_fields and twice.proposed["description"] == "Monitoring"
    assert twice.invalid_reason == "This service matches more than one saved item. Check the name."
    # Not usable as read, so nothing is asked for in place: the reason lists the missing name with the rest.
    assert unnamed.invalid_reason == "Name is missing. Default billing rate must be more than 0."
    assert not unnamed.missing_fields and unnamed.proposed == {"description": "Help desk", "default_billing_rate": 0}
    assert offers.state == "invalid"


def test_csv_problems_keep_the_row_number(member):
    text = member.get("/api/v1/setup/templates/offers.csv").text + "Managed IT,Monitor devices,Teams,Report,,Friendly,hourly,abc\r\n"
    fields = member.post(ROOT, data={"text": text}).json()["sections"][0]["fields"]
    assert fields[0]["label"] == "Service: Website review (row 2)" and fields[0]["status"] == "new_item"
    assert fields[1]["label"] == "Service: Managed IT (row 3)" and fields[1]["proposed"]["name"] == "Managed IT"
    assert fields[1]["invalid_reason"] == (
        "Row 3. Default pricing method must be Auto-select pricing, Time & materials, Fixed price, Value pricing, "
        "Subscription or License. Default billing rate must be a number.")


def test_signer_details_without_a_name_stay_visible_with_what_to_add():
    signer = review(doc(account={"person": {"email": "rowan@pinemill.example", "title": "Director"}}))["account.person"]
    field, = signer.fields
    assert signer.state == "invalid" and field.status == "invalid" and not field.missing_fields
    assert field.proposed == {"title": "Director", "email": "rowan@pinemill.example"}
    assert field.invalid_reason == "Add the name of the person who signs proposals to save these."
    named = review(doc(account={"person": {"full_name": "Rowan Pine", "email": "rowan@pinemill.example"}}))
    assert named["account.person"].state == "ready"


def test_blank_rules_and_facts_are_dropped_and_later_paths_keep_their_place():
    sections = review(doc(facts={"rules": [" ", "Use short sentences.", ""], "facts": ["  "]}))
    rule, = sections["facts.rules"].fields
    assert (rule.path, rule.label, rule.proposed, rule.default_accept) == (
        "facts.rules[1]", "Writing rule 2", "Use short sentences.", True)
    assert sections["facts.facts"].state == "empty" and not sections["facts.facts"].fields


@pytest.mark.parametrize(("path", "value", "sentence"), [
    ("business.identity", {"address_lines": ["a"] * 7}, "Address lines has 7 entries. Keep it to 6."),
    ("business.identity", {"colors": {"primary": "red"}}, "Primary must be a color such as #1A2B3C."),
    ("business.identity", {"legal_name": "x" * 161}, "Legal name is too long. Keep it to 160 characters."),
    ("business.identity", "Pinemill", "Company details is not in the expected form."),
    ("account.person", {"full_name": "Rowan Pine", "scheduling_url": "pinemill.example/meet"},
     "Scheduling url must be a web address that starts with http:// or https://."),
    ("account.person", {"full_name": ""}, "Full name is empty."),
    ("services.commercial", {"default_billing_rate": 0}, "Default billing rate must be more than 0."),
    ("services.commercial", {"default_billing_rate": 20000}, "Default billing rate must be at most 10000."),
    ("services.commercial", {"validity_days": "soon"}, "Validity days must be a whole number."),
    ("services.commercial", {"weekly_pace_hours": 70, "max_pace_hours": 50},
     "Weekly pace hours must not be above max pace hours."),
    ("contracts.details", {"initial_term_months": 0}, "Initial term months must be at least 1."),
    ("proposal.defaults", {"include_charts": "maybe"}, "Include charts must be yes or no."),
    ("proposal.defaults", {"pricing_method": "hourly"},
     "Pricing method must be Auto-select pricing, Time & materials, Fixed price, Value pricing, Subscription or License."),
    ("proposal.visual_style", "x" * 1501, "Cover style is too long. Keep it to 1500 characters."),
    ("proposal.brief", "x" * 4001, "First proposal brief is too long. Keep it to 4000 characters."),
    ("facts.facts", ["x" * 301], "A fact has at most 300 characters."),
])
def test_one_value_sections_explain_themselves_too(path, value, sentence):
    step, key = path.split(".")
    section, = diff.propose(doc(**{step: {key: value}}), ["master"], NEUTRAL_SETTINGS)
    field, = section.fields
    assert section.state == "invalid" and field.label == section.title and field.invalid_reason == sentence
    assert not JARGON.search(said(field))
    if isinstance(value, dict):
        assert field.proposed  # what was read stays on the card
