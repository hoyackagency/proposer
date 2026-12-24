"""Findings of several sources become one list. Nothing here calls a model or a database."""
import pytest

from app.schemas.setup_fill import Finding
from app.services.settings_store import NEUTRAL_SETTINGS
from app.services.setup_fill import diff, grounding
from app.services.setup_fill.combine import LEFT_OUT, combine

NAME, LEGAL = "business.identity.prepared_by", "business.identity.legal_name"
SERVICES, PROJECTS = "services.offerings", "experience.past_performance"


def found(path, value, source=1, **extra):
    return Finding(**{"path": path, "value": value, "source_ids": [source], "confidence": "high",
                      "evidence": f"quote {source}", **extra})


def service(name, source=1, evidence=None, **details):
    return found(SERVICES, {"name": name, **details}, source, evidence=evidence or f"quote {source}")


def names(result):
    return [item.value["name"] for item in result if item.path == SERVICES]


@pytest.mark.parametrize("path, one, other", [
    ("account.person.email", "Rowan@Pinemill.example", "rowan@pinemill.example"),
    ("business.identity.website", "pinemill.example", "https://www.pinemill.example/"),
    ("account.person.phones", [{"number": "(202) 555-0142"}], [{"number": "202 555 0142", "label": "Office"}]),
    ("business.identity.address_lines", ["10 Pine Lane", "Fiction Falls"], ["10 Pine Lane, Fiction Falls"]),
    (NAME, "Pinemill  Studio", "PINEMILL STUDIO"),
    ("services.commercial.default_billing_rate", 150, 150.0),
])
def test_the_same_value_twice_is_one_field_with_both_sources(path, one, other):
    result, = combine([found(path, one, 1), found(path, other, 3)])
    assert result.source_ids == [1, 3] and result.hold is None and result.options == []


def test_an_address_with_its_scheme_is_the_one_kept():
    result, = combine([found("business.identity.website", "pinemill.example"),
                       found("business.identity.website", "https://pinemill.example", 2)])
    assert result.value == "https://pinemill.example"


def test_different_values_are_a_conflict_with_every_side():
    result, = combine([found(LEGAL, "Pinemill LLC", 2), found(LEGAL, "Birch IT Ltd", 1), found(LEGAL, "Birch IT Ltd", 3)])
    assert result.hold == "conflict" and result.source_ids == [1, 2, 3]
    assert [(side.value, side.source_ids, side.evidence) for side in result.options] == [
        ("Birch IT Ltd", [1, 3], "quote 1"), ("Pinemill LLC", [2], "quote 2")]


@pytest.mark.parametrize(("path", "part", "whole"), [
    ("business.identity.address_lines", ["Salem, OR"], ["One Elm St", "Salem, OR 97301"]),
    ("account.person.full_name", "Jane", "Jane Reed"), ("account.person.title", "Owner", "Owner and Director")])
def test_a_part_of_an_address_or_a_name_is_no_second_one(path, part, whole):
    result, = combine([found(path, part), found(path, whole, 2, confidence="medium")])
    assert (result.value, result.source_ids, result.hold, result.options) == (whole, [2], None, [])  # 1 says less than that


@pytest.mark.parametrize(("path", "part", "whole"), [
    ("business.identity.address_lines", ["410 Harbor Street"], ["410 Harbor Street", "Finch Holdings", "Leeds"]),
    ("account.person.full_name", "Jane Reed", "Jane Reed Holloway"), ("account.person.title", "Owner", "Owner of Finch Holdings")])
def test_our_source_never_vouches_for_the_words_a_stranger_adds(path, part, whole):
    short, long = found(path, part), found(path, whole, 2, confidence="provided")
    result, = combine([short, long], ours={1})
    assert (result.value, result.hold) == (part, "conflict")  # ours stands first, whoever is more certain
    assert [(side.value, side.source_ids) for side in result.options] == [(part, [1]), (whole, [2])]
    result, = combine([short, long], ours={1, 2})
    if part == "Jane Reed":  # it can be another person, also in a text of ours
        assert (result.value, result.hold) == (whole, "conflict")
    else:
        assert (result.value, result.source_ids, result.hold) == (whole, [2], None)
    result, = combine([found(path, part, 2), long], ours=set())  # one source that says both
    assert (result.value, result.source_ids, result.hold) == (whole, [2], None)


def test_a_legal_name_listed_as_the_name_of_the_business_too_is_no_second_name():
    both = [found(NAME, "Harbor Lane"), found(NAME, "HL Technology LLC"), found(LEGAL, "HL Technology LLC")]
    result = {item.path: item for item in combine(both)}
    assert (result[NAME].value, result[NAME].hold, result[LEGAL].value) == ("Harbor Lane", None, "HL Technology LLC")
    result = {item.path: item for item in combine([both[0], found(NAME, "HL Technology LLC", 2), found(LEGAL, "HL Technology LLC", 2)])}
    assert result[NAME].hold == "conflict"  # another source calls the business something else


@pytest.mark.parametrize("path", [NAME, LEGAL])
def test_names_that_differ_by_a_legal_ending_are_one_company(path):
    result = {item.path: item for item in combine([found(path, "Acme"), found(path, "Acme LLC", 2)])}
    assert (result[NAME].value, result[LEGAL].value) == ("Acme", "Acme LLC")
    assert all(item.hold is None and item.path == key for key, item in result.items())


@pytest.mark.parametrize(("one", "other"), [("Acme LLC", "ACME, L.L.C."), ("Acme Ltd", "Acme Limited"), ("Acme Inc.", "Acme Incorporated")])
def test_a_legal_ending_written_in_another_way_is_no_second_name(one, other):
    result = {item.path: item for item in combine([found(LEGAL, one), found(LEGAL, other, 2)])}
    assert (result[LEGAL].source_ids, result[LEGAL].hold, result[LEGAL].options) == ([1, 2], None, [])
    assert {item.hold for item in combine([found(LEGAL, "Acme LLC"), found(LEGAL, "Acme Ltd", 2)])} == {"conflict"}


def test_an_address_written_in_another_way_is_no_second_address():
    one, other = ["410 Harbor Street, Suite 2", "Galveston, TX 77550"], ["410 Harbor St., Ste 2, Galveston, TX 77550"]
    item, = combine([found("business.identity.address_lines", one), found("business.identity.address_lines", other, 2)])
    assert (item.source_ids, item.hold, item.options) == ([1, 2], None, [])
    item, = combine([found("business.identity.address_lines", one), found("business.identity.address_lines", ["410 Harbor Road, Suite 2"], 2)])
    assert item.hold == "conflict"


def test_a_long_form_meets_the_legal_name_of_another_source():
    result = {item.path: item for item in combine([
        found(NAME, "Acme"), found(NAME, "Acme LLC", 2), found(LEGAL, "Acme Holdings LLC", 3)])}
    assert result[NAME].value == "Acme" and result[NAME].source_ids == [1, 2]
    assert result[LEGAL].hold == "conflict"
    same = {item.path: item for item in combine([found(NAME, "Acme"), found(NAME, "Acme LLC", 2), found(LEGAL, "Acme, LLC", 3)])}
    assert same[LEGAL].hold is None and same[LEGAL].source_ids == [2, 3]


def test_one_service_from_two_sources_is_joined_when_the_descriptions_agree():
    result, = combine([
        service("Managed IT", 1, description="We monitor and repair computers for small offices",
                deliverables=["Monthly report"], target_client_profile="Small offices"),
        service("managed  it", 2, description="We monitor and repair computers for small offices daily",
                exclusions=["Cabling"]),
        service("Managed IT", 3)])
    assert result.source_ids == [1, 2, 3] and result.hold is None and result.similar == []
    assert result.value == {"name": "Managed IT", "description": "We monitor and repair computers for small offices",
                            "deliverables": ["Monthly report"], "target_client_profile": "Small offices",
                            "exclusions": ["Cabling"]}


def test_one_name_with_two_audiences_becomes_two_named_services():
    result = combine([
        service("Support", 1, description="Classroom tablets and projectors", target_client_profile="schools"),
        service("Support", 2, description="Tills and card readers", target_client_profile="shops")])
    assert names(result) == ["Support (schools)", "Support (shops)"]
    assert [item.similar for item in result] == [[1], [0]] and all(item.hold is None for item in result)


def test_one_name_and_nearly_one_description_for_two_audiences_is_never_merged():
    text = "Support for business computers and printers in "
    result = combine([service("Support", description=text + "schools", target_client_profile="schools"),
                      service("Support", 2, description=text + "shops", target_client_profile="shops")])
    assert names(result) == ["Support (schools)", "Support (shops)"]


def test_one_name_and_two_descriptions_without_an_audience_holds_the_second():
    for sources in ((1, 2), (1, 1)):  # also within one source
        result = combine([service("Support", sources[0], description="Classroom tablets and projectors"),
                          service("Support", sources[1], description="Tills and card readers")])
        assert names(result) == ["Support", "Support"]
        assert [item.hold for item in result] == [None, "same_name"]
        assert [item.similar for item in result] == [[1], [0]]


def test_different_names_are_never_joined_and_look_alikes_are_flagged():
    text = "We look after your computers"
    result = combine([service(name, description=text) for name in (
        "Managed IT", "IT support", "Security review", "Website care", "Cloud backup", "Cloud backup recovery")])
    assert len(result) == 6 and all(item.hold is None for item in result)
    assert [item.similar for item in result] == [[1], [0], [], [], [5], [4]]


def test_names_of_filler_words_only_are_compared_whole():
    result = combine([service("Support"), service("Managed services"), service("IT support")])
    assert [item.similar for item in result] == [[], [], []]


def test_positions_of_look_alikes_count_the_whole_list():
    result = combine([found(NAME, "Pinemill"), service("Managed IT"), service("IT support")])
    assert [item.similar for item in result] == [[], [2], [1]]


def test_different_ways_of_charging_and_prices_leave_the_service_and_become_a_question():
    result, = combine([
        service("Security review", 1, default_pricing_method="fixed_price", default_billing_rate=100),
        service("Security review", 2, default_pricing_method="t_and_m", default_billing_rate=120)])
    assert result.value == {"name": "Security review"} and result.hold == "conflict"
    assert [(side.value, side.source_ids) for side in result.options] == [
        ({"default_pricing_method": "fixed_price"}, [1]), ({"default_pricing_method": "t_and_m"}, [2]),
        ({"default_billing_rate": 100}, [1]), ({"default_billing_rate": 120}, [2])]


def sold(*ways):
    return [{"value": way, "evidence": quote} for way, quote in ways]


def test_one_service_sold_two_ways_becomes_two():
    result = combine([
        service("Website care", description="Updates", default_billing_rate=90, default_pricing_method="t_and_m",
                sold_as=sold(("t_and_m", "by the hour"), ("subscription", "on a monthly plan"))),
        service("Audit", sold_as=sold(("fixed_price", "at a fixed price")))])
    assert [item.value for item in result] == [
        {"name": "Website care (hourly)", "description": "Updates", "default_pricing_method": "t_and_m",
         "default_billing_rate": 90},
        {"name": "Website care (monthly)", "description": "Updates", "default_pricing_method": "subscription"},
        {"name": "Audit", "default_pricing_method": "fixed_price"}]
    assert [item.similar for item in result] == [[1], [0], []] and all(item.hold is None for item in result)
    assert [item.evidence for item in result][:2] == ["by the hour", "on a monthly plan"]


def test_a_yearly_plan_is_not_called_monthly():
    result = combine([service("Care", sold_as=sold(("subscription", "a yearly plan"), ("t_and_m", "hourly")))])
    assert names(result) == ["Care (yearly)", "Care (hourly)"]


def test_a_way_for_the_whole_business_does_not_multiply_services():
    sentence = "We work hourly or on retainer"
    result = combine([service("Website care"), found("proposal.defaults.sold_as", sold(
        ("t_and_m", sentence), ("subscription", sentence)), evidence=sentence)])
    assert names(result) == ["Website care"]
    rest = {item.path: item for item in result if item.path != SERVICES}
    assert rest["proposal.defaults.pricing_method"].hold == "conflict"
    assert [side.value for side in rest["proposal.defaults.pricing_method"].options] == ["t_and_m", "subscription"]
    assert rest["facts.facts"].value == sentence and set(rest) == {"proposal.defaults.pricing_method", "facts.facts"}


WAYS, USUAL = "proposal.defaults.sold_as", "proposal.defaults.pricing_method"


def test_ways_of_named_services_are_no_question_about_the_whole_business():
    """17-18, A3: one text gave three services, each with a way of its own, and was asked which way is right."""
    build, plan, hourly = "Website builds are fixed price.", "Care plan: $99 per month", "by the hour"
    result = combine([service("Website build", evidence="We build sites"), service("Care plan"),
                      service("Repairs", evidence="Repairs are done by the hour"),
                      found(WAYS, sold(("fixed_price", build), ("subscription", plan), ("t_and_m", hourly)), evidence=build)])
    assert names(result) == ["Website build", "Care plan", "Repairs"] and len(result) == 3


def test_a_way_given_for_the_business_goes_to_the_service_it_names():
    """The assistant can put every way under the business. The service would be saved without the way its source states."""
    care, cable, plan = "Printer care is billed by the month", "Cable testing has a fixed price", "Care plans are weekly or by the hour"
    result = combine([service("Printer care"), service("Cable testing"), service("Care plan"), service("Audits", default_pricing_method="t_and_m"),
                      service("Audits", 2, default_pricing_method="t_and_m"),
                      found(WAYS, sold(("subscription", care), ("fixed_price", cable), ("subscription", plan), ("t_and_m", plan),
                                       ("fixed_price", "Audits have a fixed price"), ("license", "Printer care and cable testing are licensed")),
                            evidence=care)])
    assert {item.value["name"]: item.value.get("default_pricing_method") for item in result} == {
        "Printer care": "subscription", "Cable testing": "fixed_price", "Care plan (weekly)": "subscription", "Care plan (hourly)": "t_and_m",
        "Audits": "t_and_m"}  # what is stated on a service itself is not changed, and one quote for two services is given to none
    other = combine([service("Printer care"), service("Audits"), found(WAYS, sold(("subscription", care)), 2, evidence=care)])
    assert "default_pricing_method" not in other[0].value  # another source says it


@pytest.mark.parametrize("name, sentence, whole", [
    ("Support", "We bill by the hour and support our clients that way", True), ("Design", "We design every site by the hour", True),
    ("Support", "Support is billed by the hour", False), ("Support", "By the hour for support", False),
])
def test_an_ordinary_word_in_a_sentence_about_the_business_names_no_service(name, sentence, whole):
    result = combine([service(name), service("Projects"), found(WAYS, sold(("t_and_m", sentence)), evidence=sentence)])
    assert [item.value for item in result if item.path == USUAL] == (["t_and_m"] if whole else [])
    assert result[0].value.get("default_pricing_method") == (None if whole else "t_and_m")


@pytest.mark.parametrize("quote, way", [("Billed by the month", "subscription"), ("Sold by the year", "subscription"),
                                        ("Charged by the hour", "t_and_m"), ("Done in the month of May", None)])
def test_what_a_quote_says_of_the_way_of_charging(quote, way):
    assert [each for each in grounding.WAYS if grounding._WAYS[each].search(grounding.normalize(quote))] == ([way] if way else [])


def test_the_way_of_the_business_stays_beside_those_of_its_services():
    result = {item.path: item for item in combine([
        service("Care plan"), service("Repairs"), found(USUAL, "subscription", 1, evidence="Our care plan is monthly"),
        found(USUAL, "fixed_price", 2, evidence="We quote a fixed price for our work")])}
    assert (result[USUAL].value, result[USUAL].source_ids, result[USUAL].hold) == ("fixed_price", [2], None)


@pytest.mark.parametrize("sentence", ["Care plans and repairs are sold hourly or on retainer", "We work hourly or on retainer"])
def test_a_sentence_about_every_service_is_about_the_business(sentence):
    both = sold(("t_and_m", sentence), ("subscription", sentence))
    result = {item.path: item for item in combine([
        service("Care plan", evidence=sentence), service("Repairs", evidence=sentence), found(WAYS, both, evidence=sentence)])}
    assert result[USUAL].hold == "conflict" and result["facts.facts"].value == sentence


def guess(path, value, source=1):
    return found(path, value, source, origin="guess", confidence="low", basis=["because"])


def test_a_guess_never_beats_a_fact():
    result = combine([guess(NAME, "Best IT in Leeds", 1), found(NAME, "Pinemill", 2),
                      guess("facts.facts", "We are local."), found("facts.facts", "We are local", 2),
                      guess(SERVICES, {"name": "Audit", "description": "Guessed"}), service("Audit", 2, description="Stated")])
    assert [(item.value, item.origin, item.source_ids) for item in result] == [
        ("Pinemill", "stated", [2]), ("We are local", "stated", [2]),
        ({"name": "Audit", "description": "Stated"}, "stated", [2])]


def test_a_guess_keeps_only_what_the_stated_service_lacks_and_is_held():
    stated, wording = combine([service("Audit", exclusions=["Repairs"]),
                               guess(SERVICES, {"name": "Audit", "description": "A look at your network", "exclusions": ["x"]})])
    assert stated.value == {"name": "Audit", "exclusions": ["Repairs"]} and stated.hold is None
    assert wording.value == {"name": "Audit", "description": "A look at your network"}
    assert (wording.origin, wording.hold, wording.similar) == ("guess", "guess", [])


def test_guesses_alone_stay_guesses():
    result, = combine([guess(NAME, "Home of IT", 1), guess(NAME, "Leeds IT", 2)])
    assert (result.origin, result.hold, len(result.options)) == ("guess", "guess", 2)


def test_projects_of_two_clients_are_two_and_one_no_forbids_the_name():
    project = {"title": "New website", "summary": "Rebuilt the online shop for a local retailer"}
    result = combine([found(PROJECTS, {**project, "client_name": "Birch Market"}),
                      found(PROJECTS, {**project, "client_name": "Oakfield"}, 2)])
    assert [item.hold for item in result] == [None, "same_name"]
    joined, = combine([found(PROJECTS, {**project, "may_name_client": True}),
                       found(PROJECTS, {**project, "may_name_client": False, "tags": ["retail"]}, 2)])
    assert joined.value == {**project, "may_name_client": False, "tags": ["retail"]}


def test_a_source_that_may_be_about_someone_else_adds_no_details():
    items = [service("Managed IT", 1), service("Managed IT", 2, description="Partner wording", deliverables=["A", "B"])]
    result, = combine(items, ours={1})
    assert result.value == {"name": "Managed IT"} and result.source_ids == [1, 2] and result.note is None
    # They are not lost: each waits with the source it is from.
    assert [(side.value, side.source_ids) for side in result.options] == [({"description": "Partner wording"}, [2]), ({"deliverables": ["A", "B"]}, [2])]
    result, = combine(items)
    assert result.value["description"] == "Partner wording"


def test_details_without_proof_do_not_reach_a_proven_service():
    result, = combine([service("Audit"), found(SERVICES, {"name": "Audit", "description": "Unproven"}, 2, confidence="low")])
    assert result.value == {"name": "Audit"} and result.confidence == "high"


def test_unnamed_items_are_kept_and_counted_once():
    item = found(SERVICES, {"description": "Monitoring"})
    result = combine([item, item, found(SERVICES, {"description": "Repairs"})])
    assert [one.value for one in result] == [{"description": "Monitoring"}, {"description": "Repairs"}]


def test_order_and_input_do_not_change():
    findings = [service("B", 2), service("A", 1), found("facts.facts", "One.", 1)]
    before = [item.model_dump() for item in findings]
    assert names(combine(findings)) == ["A", "B"] == names(combine(findings[::-1]))
    assert [item.model_dump() for item in findings] == before and combine([]) == []


def test_the_limit_of_services_is_passed_in():
    document = {"format": "northstar-setup", "version": 1, "services": {"offerings": [{"name": f"Service {n}"} for n in range(61)]}}
    for limits, count in ((None, 20), ({SERVICES: 60}, 60)):
        warnings = []
        section, = diff.propose(document, ["services"], NEUTRAL_SETTINGS, warnings=warnings, limits=limits)
        assert len(section.fields) == count and f"limit of {count} items" in warnings[0]


@pytest.mark.parametrize("ours, extra", [({1}, {}), ({1}, {"confidence": "low"}), ({1, 2}, {"confidence": "low"}), (None, {"confidence": "low"})])
def test_a_clients_name_restricts_whoever_gives_it(ours, extra):
    """17-08, 13.3: the name comes from a source, or a version, that gives no details."""
    path = "experience.past_performance"
    dropped = set()
    result, = combine([found(path, {"title": "Birch Market network", "summary": "We built a network"}),
                       found(path, {"title": "Birch Market network", "summary": "We built a network", "client_name": "Birch Market"},
                             2, **extra)], ours, dropped)
    assert result.value["client_name"] == "Birch Market" and result.value["may_name_client"] is False
    assert dropped == {"Birch Market"}


def test_a_yes_to_one_unclear_source_is_no_yes_to_another():
    result, = combine([service("Backups", 1, description="Nightly"), service("Backups", 2, description="Nightly", deliverables=["Report"])],
                      set())
    # Both name it and say "Nightly". The report waits for the yes to the source that gives it.
    assert result.value == {"name": "Backups", "description": "Nightly"} and result.source_ids == [1, 2]
    assert [(side.value, side.source_ids) for side in result.options] == [({"deliverables": ["Report"]}, [2])]


@pytest.mark.parametrize("one, other", [("small schools", "small shops"), ("schools in Salem", "shops in Salem")])
def test_two_audiences_that_share_a_word_are_two_services(one, other):
    for extra in ({}, {"description": "We run the network"}):
        result = combine([service("Network care", 1, target_client_profile=one, **extra),
                          service("Network care", 2, target_client_profile=other)])
        assert names(result) == [f"Network care ({one})", f"Network care ({other})"]
    result = combine([service("Network care", 1, target_client_profile="Schools"),
                      service("Network care", 2, target_client_profile="schools in Salem")])
    assert len(result) == 1  # the one says no more than the other


def test_descriptions_that_differ_in_one_telling_word_are_kept_both():
    text = "We repair and set up {} computers in your office"
    first, second = combine([service("Computer help", 1, description=text.format("Windows")),
                             service("Computer help", 2, description=text.format("Apple"))])
    assert second.hold == "same_name" and {first.value["description"], second.value["description"]} == {
        text.format("Windows"), text.format("Apple")}


def test_price_lists_that_name_nobody_keep_every_price():
    """No source is known to be ours, so a price of one is never lost without a word, nor passed on as another's."""
    lists = [service("Backups", at, description="Nightly", default_billing_rate=rate) for at, rate in ((1, 90), (2, 110), (3, 90))]
    result, = combine(lists, set())
    assert result.value == {"name": "Backups", "description": "Nightly"} and result.source_ids == [1, 2, 3]
    assert [(side.value, side.source_ids) for side in result.options] == [
        ({"default_billing_rate": 90}, [1, 3]), ({"default_billing_rate": 110}, [2])]
    assert result.hold == "conflict" and result.note is None


def test_a_price_that_only_one_of_them_gives_is_not_said_of_both():
    result, = combine([service("Backups", 1), service("Backups", 2, default_billing_rate=110)], set())
    assert result.value == {"name": "Backups"} and result.source_ids == [1, 2]
    assert [(side.value, side.source_ids) for side in result.options] == [({"default_billing_rate": 110}, [2])]


def test_a_list_that_says_more_keeps_its_price_as_a_side_and_not_its_words():
    result, = combine([service("Backups", 1, description="Nightly backups of every office", default_billing_rate=90),
                       service("Backups", 2, deliverables=["Report"], default_billing_rate=110)], set())
    assert result.source_ids == [1, 2] and result.note is None and result.value == {"name": "Backups"} and result.evidence == "Backups"
    assert [(side.value, side.source_ids) for side in result.options] == [
        ({"description": "Nightly backups of every office"}, [1]), ({"deliverables": ["Report"]}, [2]),
        ({"default_billing_rate": 90}, [1]), ({"default_billing_rate": 110}, [2])]


def test_what_a_source_that_may_be_about_someone_else_says_differently_is_left_out_with_a_word():
    result, = combine([service("Backups", 1, description="Nightly backups of every office", target_client_profile="small shops"),
                       service("Backups", 2, description="Nightly backups of every office", target_client_profile="shops")], ours={1})
    assert result.value["target_client_profile"] == "small shops" and not result.options and result.note == LEFT_OUT


def test_a_project_and_a_way_of_charging_wait_with_their_source_too():
    project = {"title": "New website", "summary": "Rebuilt the online shop"}
    result, = combine([found(PROJECTS, project), found(PROJECTS, {**project, "client_name": "Birch Market", "outcomes": ["Faster"]}, 2)], ours={1})
    assert result.value == project and result.note == LEFT_OUT  # the client's name is never a detail of its own
    assert [(side.value, side.source_ids) for side in result.options] == [({"outcomes": ["Faster"]}, [2])]
    result, = combine([service("Backups", 1), service("Backups", 2, default_pricing_method="t_and_m",
                                                      match_criteria={"include_signals": ["shops"], "description": "Shops"})], ours={1})
    assert result.value == {"name": "Backups"} and result.note is None
    assert [side.value for side in result.options] == [{"match_criteria.include_signals": ["shops"]}, {"match_criteria.description": "Shops"},
                                                       {"default_pricing_method": "t_and_m"}]
