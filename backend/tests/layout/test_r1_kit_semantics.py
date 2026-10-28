"""R1 acceptance regressions from retained excerpts, not reconstructed rejected paragraphs."""

import pytest

from app.services.layout import repair
from app.services.layout.kit import ChartCandidate, TightenedSection, claim_rule_hits
from app.services.layout.registry import REGISTRY
from tests.layout.test_kit_accept import DRAFT_RAW, EXEC, KEEP_ALIVE, OV, SOL, accept_on, kit


IMPROVEMENT_SOURCE = (
    "Sender configuration will be improved where supported, without guaranteeing universal inbox delivery."
)
IMPROVEMENT_CLAIM = "Supported sender improvements do not guarantee inbox delivery."


@pytest.mark.parametrize("topic,outcome", [("Sender", "inbox delivery"), ("Cache", "response latency")])
def test_supported_improvement_disclaimer_keeps_subject_condition_and_outcome(topic, outcome):
    # The first pair is the complete retained Nimbus decline excerpt and its source sentence.
    # The second verifies a grammatical rule, not a special case for inbox delivery.
    source = f"{topic} configuration will be improved where supported, without guaranteeing universal {outcome}."
    target = f"Supported {topic.lower()} improvements do not guarantee {outcome}."
    accepted, declined = accept_on(
        {**DRAFT_RAW, "solutions_that_define_success": source},
        kit(tightened=[TightenedSection(section=SOL, text=target, must_keep=[])]),
    )
    assert declined == [] and accepted.tightened[0].text == target
    assert claim_rule_hits(SOL, [target], source) == []


@pytest.mark.parametrize("source,target", [
    (IMPROVEMENT_SOURCE, "Supported sender improvements guarantee inbox delivery."),
    (IMPROVEMENT_SOURCE, "Sender improvements do not guarantee inbox delivery."),
    (IMPROVEMENT_SOURCE, "Supported billing improvements do not guarantee inbox delivery."),
    (IMPROVEMENT_SOURCE, "Supported sender improvements do not guarantee data delivery."),
    (IMPROVEMENT_SOURCE, "We do not guarantee inbox delivery."),
    (IMPROVEMENT_SOURCE, "Supported sender improvements do not guarantee inbox delivery unless approved."),
    (IMPROVEMENT_SOURCE, "Supported sender improvements do not guarantee inbox delivery; we guarantee uptime."),
    (IMPROVEMENT_SOURCE.replace("will be improved", "will not be improved"), IMPROVEMENT_CLAIM),
    (IMPROVEMENT_SOURCE.replace("without guaranteeing", "while guaranteeing"), IMPROVEMENT_CLAIM),
    (IMPROVEMENT_SOURCE.replace("delivery.", "delivery unless the vendor approves."), IMPROVEMENT_CLAIM),
    (IMPROVEMENT_SOURCE.replace("universal ", ""), IMPROVEMENT_CLAIM.replace("inbox", "universal inbox")),
    ("We require the vendor to improve sender configuration without guaranteeing inbox delivery.", IMPROVEMENT_CLAIM),
    ("We ask you to guarantee inbox delivery after supported sender improvements.", IMPROVEMENT_CLAIM),
])
def test_disclaimer_restating_does_not_change_subject_polarity_condition_or_obligation(source, target):
    accepted, declined = accept_on(
        {**DRAFT_RAW, "solutions_that_define_success": source},
        kit(tightened=[TightenedSection(section=SOL, text=target, must_keep=[])], pull_lines=[KEEP_ALIVE]),
    )
    assert accepted.tightened == [] and declined
    assert claim_rule_hits(SOL, [target], source)


POLICY_CLAIM = (
    "Hoyack will develop the AI policy, model-risk management policy update, staff acceptable-use standard "
    "and third-party AI standard."
)


def test_exact_actor_clause_after_calendar_adjunct_keeps_the_same_actor():
    source = "Across weeks 5–14, " + POLICY_CLAIM
    assert claim_rule_hits(SOL, [POLICY_CLAIM], source) == []


@pytest.mark.parametrize("source,target", [
    ("Across weeks 5–14, " + POLICY_CLAIM, POLICY_CLAIM.replace("Hoyack", "Client")),
    ("Across weeks 5–14, Hoyack will develop the policy only if the client approves.", "Hoyack will develop the policy."),
    ("Across weeks 5–14, we ask the client to review the policy.", "We review the policy."),
    ("Only after approval, " + POLICY_CLAIM, POLICY_CLAIM),
])
def test_calendar_actor_match_does_not_drop_a_condition_or_governed_actor(source, target):
    assert claim_rule_hits(SOL, [target], source)


@pytest.mark.parametrize("elsewhere", [False, True])
def test_calendar_range_cannot_be_changed_or_borrowed_from_another_action(elsewhere):
    source = "Across weeks 5–14, " + POLICY_CLAIM + " We review delivery at kickoff for the pilot."
    if elsewhere:
        source += " Across weeks 6–15, Hoyack will review delivery."
    target = "Across weeks 6–15, " + POLICY_CLAIM
    candidate = ChartCandidate(section=EXEC, kind="commitments", source_quotes=[source], rows=[
        {"what": target, "by_when": "at kickoff", "milestone": "pilot"},
        {"what": "We review delivery", "by_when": "at kickoff", "milestone": "pilot"},
    ])
    accepted, declined = accept_on(
        {**DRAFT_RAW, "executive_summary": source}, kit(candidates=[candidate], pull_lines=[KEEP_ALIVE]),
    )
    assert not accepted.candidates and declined
    assert repair._guard_figure_text(candidate, REGISTRY["commitments"], None, EXEC, source)


def test_vendor_noun_phrase_is_a_backed_deliverable_not_an_actor_assertion():
    source = (
        "Deliver the vendor AI due-diligence questionnaire, apply it to the member chatbot and underwriting score, "
        "and complete an actual initial governance review cycle."
    )
    assert claim_rule_hits(SOL, ["vendor AI due-diligence questionnaire"], source) == []


@pytest.mark.parametrize("source,target", [
    ("We ask the vendor to approve access.", "Vendor approves access."),
    ("We require that the vendor approve access.", "Vendor approve access."),
    ("We require the client to refund deposits.", "Client refund deposits."),
    ("Deliver the vendor AI due-diligence questionnaire.", "Vendor will deliver the AI due-diligence questionnaire."),
    ("Deliver the client AI due-diligence questionnaire.", "Vendor AI due-diligence questionnaire"),
])
def test_nominal_label_exception_cannot_assign_an_action_to_client_or_vendor(source, target):
    assert claim_rule_hits(SOL, [target], source)


CONSEQUENCE_SOURCE = (
    "Vendors are also enabling AI features without a review step, so governance must reach systems already in service, "
    "not just new purchases."
)


def test_current_fact_does_not_inherit_negation_from_its_separate_consequence():
    assert claim_rule_hits(SOL, ["Vendors are also enabling AI features without a review step"], CONSEQUENCE_SOURCE) == []


@pytest.mark.parametrize("source,target", [
    (CONSEQUENCE_SOURCE, "Vendors are also enabling AI features with a review step"),
    ("We do not refund deposits, so we review every request.", "We refund deposits."),
    ("We refund deposits only if the pilot fails, so we review every request.", "We refund deposits."),
    ("We guarantee delivery so that the client can approve it.", "We do not guarantee delivery."),
])
def test_consequence_split_preserves_polarity_and_conditions_of_the_first_clause(source, target):
    assert claim_rule_hits(SOL, [target], source)


DISCOUNT_SOURCE = (
    "An 8% member discount can strengthen the direct offer, but savings must account for that discount, "
    "not just avoided commission."
)
DISCOUNT_CLAIM = "Savings must account for the 8% member discount."


def test_accounting_claim_resolves_same_sentence_discount_antecedent():
    accepted, declined = accept_on(
        {**DRAFT_RAW, "solutions_that_define_success": DISCOUNT_SOURCE},
        kit(tightened=[TightenedSection(section=SOL, text=DISCOUNT_CLAIM, must_keep=[])]),
    )
    assert declined == [] and accepted.tightened[0].text == DISCOUNT_CLAIM
    assert claim_rule_hits(SOL, [DISCOUNT_CLAIM], DISCOUNT_SOURCE) == []


@pytest.mark.parametrize("source,target", [
    (DISCOUNT_SOURCE, DISCOUNT_CLAIM.replace("8%", "9%")),
    (DISCOUNT_SOURCE, DISCOUNT_CLAIM.replace("member", "Hoyack")),
    (DISCOUNT_SOURCE, "We provide the 8% member discount."),
    (DISCOUNT_SOURCE, "Savings do not account for the 8% member discount."),
    (DISCOUNT_SOURCE.replace("must account", "must not account"), DISCOUNT_CLAIM),
    (DISCOUNT_SOURCE.replace("can strengthen", "only if approved can strengthen"), DISCOUNT_CLAIM),
    (DISCOUNT_SOURCE.replace("that discount", "that discount only if approved"), DISCOUNT_CLAIM),
    (DISCOUNT_SOURCE.replace("member discount can", "member discount and a 4% vendor discount can"), DISCOUNT_CLAIM),
])
def test_accounting_reference_does_not_grant_or_change_a_discount(source, target):
    assert claim_rule_hits(SOL, [target], source)


GATE_DECISION = "Implementation may begin only after the client accepts the test and reconciliation plan developed during validation."
GATE_CRITERION = "the client accepts the test and reconciliation plan developed during validation"
RETIRE_DECISION = "Retire equipment only after the evidence supports it."
GATE_QUOTES = [
    "Paid validation gives this work a disciplined start.", GATE_DECISION, RETIRE_DECISION,
    "Both file servers and the tape library remain included for decommissioning, gated by migration reconciliation, "
    "recovery acceptance, retention checks and documented disposition decisions for unreadable media.",
]


def gate_candidate():
    return ChartCandidate(section=OV, kind="phase_gates", source_quotes=GATE_QUOTES, rows=[
        {"phase": "Paid validation", "exit_criteria": [GATE_CRITERION], "decision": GATE_DECISION},
        {"phase": "decommissioning", "exit_criteria": ["migration reconciliation"], "decision": RETIRE_DECISION},
    ])


@pytest.mark.parametrize("mutation", [None, "other_row", "actor", "date", "polarity", "incomplete", "unguarded_duplicate"])
def test_phase_gate_criterion_keeps_same_row_source_exact_condition_in_acceptance_and_export(mutation):
    candidate = gate_candidate()
    if mutation == "other_row":
        candidate.rows[0]["decision"], candidate.rows[1]["decision"] = RETIRE_DECISION, GATE_DECISION
    elif mutation == "actor":
        candidate.rows[0]["decision"] = GATE_DECISION.replace("the client", "the vendor")
    elif mutation == "date":
        candidate.rows[0]["decision"] = GATE_DECISION.replace("validation.", "validation by Friday.")
    elif mutation == "polarity":
        candidate.rows[0]["decision"] = GATE_DECISION.replace("may begin", "may not begin")
    elif mutation == "incomplete":
        candidate.rows[0]["decision"] = "Implementation may begin."
    elif mutation == "unguarded_duplicate":
        candidate.rows[1]["exit_criteria"].append(GATE_CRITERION)
    source = " ".join(GATE_QUOTES)
    accepted, declined = accept_on(
        {**DRAFT_RAW, "overview_objectives": source},
        kit(candidates=[candidate], pull_lines=[KEEP_ALIVE]),
    )
    assert bool(accepted.candidates) is (mutation is None), declined
    assert bool(repair._guard_figure_text(candidate, REGISTRY["phase_gates"], None, OV, source)) is (mutation is not None)


def test_phase_gate_condition_must_be_printed_not_merely_present_in_candidate_metadata():
    candidate = gate_candidate()
    assert claim_rule_hits(OV, [GATE_CRITERION], " ".join(GATE_QUOTES), GATE_QUOTES, candidate=candidate)
    assert claim_rule_hits(OV, [GATE_CRITERION], " ".join(GATE_QUOTES), GATE_QUOTES)
