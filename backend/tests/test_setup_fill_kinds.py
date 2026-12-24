# ruff: noqa: F401,F811 -- pytest fixtures
"""The kind of work in every way of setup: which ones are offered, never ticked, and one yes for it and its method."""
import json

import pytest
from app.schemas.setup_fill import Finding
from app.services import settings_store
from app.services.industries.content import INDUSTRIES
from app.services.planning_documents.templates import READY_MADE
from app.services.settings_store import NEUTRAL_SETTINGS
from app.services.setup_fill import batch, diff, extractor, kinds, prompts
from app.services.setup_fill.sections import example
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, signed_in
from tests.test_setup_fill_autofill import ROOT, block, member

KIND, METHOD = kinds.KIND, kinds.METHOD


def rows(**defaults):
    document = {"format": "northstar-setup", "version": 1, "proposal": {"defaults": defaults}}
    return {field.path: field for section in diff.propose(document, ["master"], NEUTRAL_SETTINGS) for field in section.fields}


@pytest.mark.parametrize(("said", "key", "method"), [
    ("msp", "msp", "sfp"), ("MSP", "msp", "sfp"), ("Managed IT services (MSP)", "msp", "sfp"), ("mssp", "mssp", "sfp"),
    ("Agency", "agency", "sfp"), ("Software development", "software_development", "story_points"), ("general", "general", "sfp"),
    # The nine kinds as they are written on our own pages and plans.
    ("Software Development", "software_development", "story_points"), ("MSP / Managed IT", "msp", "sfp"),
    ("MSSP / Cybersecurity", "mssp", "sfp"), ("IT Consulting / Systems Integration", "it_integration", "sfp"),
    ("Cloud / DevOps", "cloud_devops", "sfp"), ("AI Automation", "ai_automation", "story_points"),
    ("Data Engineering", "data_engineering", "story_points"), ("ERP / CRM", "erp_crm", "sfp"), ("ERP & CRM", "erp_crm", "sfp"),
    ("Business Consulting", "consulting", "sfp"), ("it_integration", "it_integration", "sfp"),
    # The names Settings showed before.
    ("Software product", "software_development", "story_points"), ("Consulting and professional services", "consulting", "sfp"),
])
def test_an_offered_kind_brings_its_own_method_and_is_never_ticked(said, key, method):
    made = rows(document_profile=said, bidding_methodology="bottom_up")
    assert (made[KIND].proposed, made[METHOD].proposed) == (key, method)
    assert not made[KIND].default_accept and not made[METHOD].default_accept


@pytest.mark.parametrize("said", ["professional services", "gov", "planning", "Plumbing"])
def test_a_kind_we_do_not_have_is_said_and_not_saved(said):
    made = rows(document_profile=said, bidding_methodology="sfp", include_charts=False)
    assert made[KIND].status == "invalid" and made[KIND].invalid_reason == kinds.NOT_YET
    assert METHOD not in made and made["proposal.defaults.include_charts"].status == "differs" or made[
        "proposal.defaults.include_charts"].status == "empty"


def found(path, value, source=1):
    return Finding(path=path, value=value, source_ids=[source], confidence="high", evidence="as written")


def reviewed(*findings):
    combined, _ = batch._combine(list(findings), {1, 2, 3}, set())
    sections = batch._review(combined, [], ["master"], NEUTRAL_SETTINGS, (), (), [], {}, {})
    return {field.path: field for section in sections for field in section.fields}


def test_two_kinds_are_one_question_and_the_method_is_none_of_its_own():
    made = reviewed(found(KIND, "MSP"), found(KIND, "managed it services", 2), found(KIND, "software_development", 3),
                    found(METHOD, "bottom_up", 1), found(METHOD, "mixed", 2))
    assert [option.value for option in made[KIND].options] == ["msp", "software_development"]
    assert made[KIND].hold == "conflict" and made[METHOD].options == [] and made[METHOD].proposed == "sfp"
    # One we do not have is no side of a dispute, and General says nothing beside another.
    made = reviewed(found(KIND, "Bakery"), found(KIND, "general", 2), found(KIND, "msp", 3))
    assert made[KIND].proposed == "msp" and made[KIND].options == [] and made[KIND].hold is None
    made = reviewed(found(KIND, "Bakery"))
    assert made[KIND].status == "invalid" and made[KIND].invalid_reason == kinds.NOT_YET


def test_one_yes_in_a_single_review_saves_both(member):
    text = block({"format": "northstar-setup", "version": 1, "proposal": {"defaults": {"document_profile": "software_development"}}})
    review = member.post(ROOT, data={"text": text}).json()
    fields = {field["path"]: field for section in review["sections"] for field in section["fields"]}
    assert not fields[KIND]["default_accept"] and fields[KIND]["own_yes"] and fields[METHOD]["own_yes"]
    url = f"{ROOT}/{review['id']}/apply"
    refused = member.post(url, json={"accept": [KIND], "edits": {KIND: "gov"}})
    assert refused.status_code == 422 and refused.json()["detail"] == kinds.NOT_YET
    assert member.post(url, json={"accept": [KIND]}).status_code == 200
    saved = member.get("/api/v1/settings").json()["settings"]["document_defaults"]
    assert (saved["document_profile"], saved["bidding_methodology"]) == ("software_development", "story_points")


def test_what_needs_a_yes_of_its_own_is_never_ticked_and_says_so(member):
    service = {"name": "Website review", "description": "A review."}
    text = block({"format": "northstar-setup", "version": 1, "business": {"identity": {"legal_name": "Pine LLC"}}, "services": {
        "commercial": {"default_billing_rate": 0, "validity_days": 30},
        "offerings": [service, {**service, "name": "Audit", "default_billing_rate": 150}]}})
    review = member.post(ROOT, data={"text": text}).json()
    fields = {field["path"]: field for section in review["sections"] for field in section["fields"]}
    asked = {path for path, field in fields.items() if field.get("own_yes")}
    assert asked == {"services.commercial.default_billing_rate", "services.commercial.validity_days", "services.offerings[1]"}
    assert not any(fields[path]["default_accept"] for path in asked)
    assert fields["services.offerings[0]"]["default_accept"] and fields["business.identity.legal_name"]["default_accept"]


def test_no_example_can_become_a_saved_choice():
    """What a reader or another AI is shown as an example must not come back as this business's kind of work or prices."""
    assert not {"document_profile", "bidding_methodology", "pricing_method"} & set(example("master")["proposal"]["defaults"])
    text = prompts.render("section:proposal.defaults")
    assert "Leave it out unless" in text and '"agency"' not in text and '"examples"' not in text
    asked = extractor.system_prompt(("proposal.defaults", "proposal.visual_style"), batch=True)
    assert "document_profile" in asked and "bidding_methodology" not in asked and "examples" not in asked


def test_every_text_that_names_kinds_names_each_offered_one():
    """A reader that is not told about a kind answers with its own words for it, and those can be unknown here."""
    schema = json.dumps(prompts.scoped_schema("section:proposal.defaults"))
    asked = extractor.system_prompt(("proposal.defaults",), batch=True)
    for text in (schema, asked, prompts.render("master")):
        assert not [key for key in kinds.OFFERED if key != "general" and key not in text]
        assert "gov (" not in text and "professional services" not in text
    assert set(INDUSTRIES) < set(kinds.OFFERED) < set(READY_MADE)
    assert "the main kind of work we do" in prompts.plain("master")


def test_an_offer_or_a_promise_in_words_is_never_ticked_or_part_of_a_yes_to_everything(member):
    document = {"format": "northstar-setup", "version": 1, "facts": {"facts": ["Half price onboarding", "We build custom software"]},
                "services": {"offerings": [{"name": "Audit", "description": "First month on us"},
                                           {"name": "Backups", "deliverables": ["No setup fee"]}, {"name": "Phones"}]}}
    review = member.post(ROOT, data={"text": block(document)}).json()
    fields = [field for part in review["sections"] for field in part["fields"]]
    assert [(field["default_accept"], field.get("own_yes", False)) for field in fields] == [
        (False, True), (False, True), (True, False), (False, True), (True, False)]


def fields_of(review):
    return {field["path"]: field for part in review["sections"] for field in part["fields"]}


def test_every_text_of_a_whole_review_is_asked_what_a_batch_asks(member):
    """17-08, 13.8 and 13.9: prices, offers and promises in facts, rules, services, past projects and what steers the writer."""
    work = {"title": "Shop network", "client_type": "Grocer", "summary": "A new network."}
    document = {"format": "northstar-setup", "version": 1,
                "facts": {"facts": ["Our onboarding costs $500", "We work in three cities", "Fr\u0435e help", "We \u0261uarantee it"],
                          "rules": ["Offer the first month free", "We guarantee delivery in 2 days", "Write short sentences"]},
                "services": {"offerings": [{"name": "Care", "description": "Costs $500 a month"}, {"name": "Audits"}]},
                "experience": {"past_performance": [{**work, "summary": "We guarantee delivery in 2 days"},
                                                    {**work, "title": "Tills", "outcomes": ["Costs fell by 30%"]}]},
                "business": {"identity": {"footer": "10% off in May"}}, "proposal": {"brief": "Our audits are free."}}
    review = fields_of(member.post(ROOT, data={"text": block(document)}).json())
    asked = {path for path, field in review.items() if field.get("own_yes")}
    assert asked == {"facts.facts[0]", "facts.facts[2]", "facts.facts[3]", "facts.rules[0]", "facts.rules[1]",
                     "services.offerings[0]", "experience.past_performance[0]", "business.identity.footer", "proposal.brief"}
    assert not any(review[path]["default_accept"] for path in asked)
    assert all(review[path]["default_accept"] for path in ("facts.facts[1]", "facts.rules[2]", "services.offerings[1]"))


def test_a_text_that_names_a_client_is_no_part_of_a_yes_to_everything(member, db_session):
    work = {"title": "Shop network", "client_type": "Grocer", "summary": "A new network."}
    document = {"format": "northstar-setup", "version": 1,
                "facts": {"facts": ["We look after Birch Market", "We look after oakfield.example", "We work in three cities"]},
                "experience": {"past_performance": [{**work, "client_name": "Birch Market"},
                                                    {**work, "title": "Tills of BirchMarket", "client_name": "Birch Market"}]}}
    settings_store.merge_group(db_session, CLIENT_ORG, "writer", lambda _: {"past_performance": [
        {**work, "id": "old", "title": "Old work", "client_name": "Oakfield"}]}, actor=OLIVE)
    db_session.commit()
    sent = member.post(ROOT, data={"text": block(document)}).json()
    for review in (fields_of(sent), fields_of(member.get(f"{ROOT}/{sent['id']}").json())):
        assert {path for path, field in review.items() if field.get("own_yes")} == {
            "facts.facts[0]", "facts.facts[1]", "experience.past_performance[1]"}
        assert not any(field["default_accept"] for field in review.values() if field.get("own_yes"))
