"""Cross-reference rules in every planning-document kind: the validator message says where the value must be defined,
the prompt states the rule per kind (read on the message actually sent), and every kind gets two correction requests.

The FRD case below is the shape of a real hourly `greenfield` run: requirement `data` named fields that are not the name
of any item in `data_definitions`; the second reply had the same fault and `frd` is not optional, so the chain stopped."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest
from pydantic import ValidationError
from sqlmodel import Session

from app.services import write_jobs
from app.services.planning_documents import generate
from app.services.planning_documents.schemas import CONTENT_MODELS, validate_content
from test_planning_document_generation import engine, request, seed  # noqa: F401
from test_planning_document_schemas import valid_contents
from tests.test_ledger_attribution import gateway  # noqa: F401

UNDEFINED = ["Email address", "Password", "User role"]


def frd_with_undefined_data() -> dict:
    frd = deepcopy(valid_contents()["frd"])
    frd["requirements"][0]["data"] = list(UNDEFINED)  # none of them is the name of an item in data_definitions
    return frd


def frd_defining_the_data() -> dict:
    frd = frd_with_undefined_data()
    frd["data_definitions"] += [{"name": name, "data_type": "text", "description": f"{name} of an account."} for name in UNDEFINED]
    return frd


def generate_kind(gateway, engine, kind, replies):  # noqa: F811
    proposal, snapshot = seed(engine)
    answers = iter(replies)
    gateway["respond"] = lambda _system, _user: next(answers)
    with Session(engine) as session:
        return write_jobs.run_write(session, proposal.id, "planning_documents", request(snapshot, [kind]))


def test_an_frd_whose_data_names_undefined_items_is_corrected_with_where_to_define_them(gateway, engine):  # noqa: F811
    run = generate_kind(gateway, engine, "frd", [json.dumps(frd_with_undefined_data()),
                                                 json.dumps(frd_defining_the_data())])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 2
    correction = gateway["sent"][1][-1]["content"]
    assert "R-001 references unknown data: ['Email address', 'Password', 'User role']" in correction
    assert "every entry in a requirement's data must be the exact name of an item in data_definitions" in correction


def test_a_reply_invalid_three_times_fails_the_kind_with_that_reason(gateway, engine):  # noqa: F811
    bad = json.dumps(frd_with_undefined_data())
    run = generate_kind(gateway, engine, "frd", [bad, bad, bad])
    assert run.status == "failed"
    assert len(gateway["sent"]) == 3  # the reply and two corrections
    assert "R-001 references unknown data" in run.error_message
    assert json.loads(run.output_json)["failed_kind"] == "frd"


@pytest.mark.parametrize("kind", ["frd", "nfr", "ux", "backend", "openapi", "database", "jira_plan"])
def test_the_prompt_sent_for_a_kind_states_that_kinds_reference_rules(gateway, engine, kind):  # noqa: F811
    proposal, snapshot = seed(engine)
    gateway["respond"] = lambda _system, _user: json.dumps(valid_contents()[kind])
    with Session(engine) as session:
        write_jobs.run_write(session, proposal.id, "planning_documents", request(snapshot, [kind]))
    system = gateway["sent"][0][0]["content"]
    assert generate.REFERENCE_RULES[kind] in system
    assert "Reference rules:" in system


def test_the_frd_prompt_names_which_field_matches_which_definitions(gateway, engine):  # noqa: F811
    proposal, snapshot = seed(engine)
    gateway["respond"] = lambda _system, _user: json.dumps(valid_contents()["frd"])
    with Session(engine) as session:
        write_jobs.run_write(session, proposal.id, "planning_documents", request(snapshot, ["frd"]))
    system = gateway["sent"][0][0]["content"]
    for sentence in ("a requirement's actor is the exact name of an item in actors",
                     "every entry in a requirement's data is the exact name of an item in data_definitions",
                     "a requirement's dependencies are ids of other items in requirements"):
        assert sentence in system


@pytest.mark.parametrize("kind", ["lean_canvas", "brd"])
def test_a_kind_without_reference_validators_keeps_its_prompt_byte_for_byte(gateway, engine, kind):  # noqa: F811
    assert kind not in generate.REFERENCE_RULES  # jira_register makes no model call: it is derived from the plan
    proposal, snapshot = seed(engine)
    gateway["respond"] = lambda _system, _user: json.dumps(valid_contents()[kind])
    with Session(engine) as session:
        write_jobs.run_write(session, proposal.id, "planning_documents", request(snapshot, [kind]))
    assert gateway["sent"][0][0]["content"] == generate.SYSTEM + json.dumps(
        CONTENT_MODELS[kind].model_json_schema(), sort_keys=True)


# --- every "references unknown ..." message says where the value must be defined; the old prefix is unchanged ----------

def _set(path, value):
    def mutate(content):
        target = content
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value
    return mutate


def _foreign_attribute_reference(content):
    content["entities"][1]["attributes"][1]["references"] = "Nobody.id"
    content["entities"][1]["keys"] = []


CASES = [
    ("frd", _set(["requirements", 0, "actor"], "Nobody"), "R-001 references unknown actor Nobody",
     "must be the exact name of an item in actors"),
    ("frd", _set(["requirements", 0, "data"], ["Nothing"]), "R-001 references unknown data: ['Nothing']",
     "must be the exact name of an item in data_definitions"),
    ("frd", _set(["requirements", 0, "dependencies"], ["R-999"]), "R-001 references unknown requirements: ['R-999']",
     "dependencies must be ids of other items in requirements"),
    ("nfr", _set(["requirements", 0, "affected_requirement_ids"], ["R-999"]),
     "NFR-001 references unknown requirements: ['R-999']",
     "affected_requirement_ids must be ids of items in functional_requirements"),
    ("ux", _set(["journeys", 0, "persona"], "Nobody"), "Schedule a job references unknown persona Nobody",
     "persona must be the exact name of an item in personas"),
    ("ux", _set(["journeys", 0, "requirement_ids"], ["R-999"]),
     "Schedule a job references unknown requirements: ['R-999']",
     "requirement_ids must be ids of items in functional_requirements"),
    ("ux", _set(["views", 0, "requirement_ids"], ["R-999"]), "VIEW-JOB references unknown requirements: ['R-999']",
     "requirement_ids must be ids of items in functional_requirements"),
    ("backend", _set(["components", 0, "requirement_ids"], ["R-999"]), "unknown requirement links: ['R-999']",
     "requirement_ids must be ids of items in functional_requirements"),
    ("backend", _set(["requirement_traceability", 0, "requirement_id"], "R-999"), "unknown requirement link R-999",
     "must be the id of an item in functional_requirements"),
    ("backend", _set(["requirement_traceability", 0, "component_ids"], ["C-NONE"]),
     "unknown component links: ['C-NONE']", "component_ids must be ids of items in components"),
    ("database", _set(["entities", 1, "keys", 0, "attributes"], ["nope"]),
     "Job key references unknown attributes: ['nope']", "must be names of attributes of this entity"),
    ("database", _foreign_attribute_reference, "unknown database attribute reference Nobody.id",
     "must name an entity in entities and one of its attributes"),
    ("database", _set(["relationships", 0, "from_entity"], "Nobody"), "unknown database entity Nobody",
     "must be the exact name of an item in entities"),
    ("database", _set(["indexes", 0, "attributes"], ["nope"]), "Job references unknown attributes: ['nope']",
     "must be names of attributes of that entity"),
    ("openapi", _set(["paths", "/jobs", "get", "responses", "200", "content", "application/json", "schema", "$ref"],
                     "#/components/schemas/Nope"),
     "unresolved OpenAPI reference #/components/schemas/Nope", "must point to an object that exists in this document"),
    ("jira_plan", _set(["epics", 0, "requirement_ids"], ["R-999"]), "EPIC-1 references unknown requirements: ['R-999']",
     "requirement_ids must be ids of items in functional_requirements"),
    ("jira_plan", _set(["tasks", 0, "epic_id"], "EPIC-9"), "ACME-101 references unknown epic EPIC-9",
     "epic_id must be the id of an item in epics"),
    ("jira_plan", _set(["tasks", 0, "requirement_ids"], ["R-999"]), "ACME-101 references unknown requirements: ['R-999']",
     "requirement_ids must be ids of items in functional_requirements"),
    ("jira_plan", _set(["tasks", 1, "dependencies"], ["ACME-999"]),
     "ACME-102 references unknown dependencies: ['ACME-999']", "dependencies must be ids of other items in tasks"),
    ("jira_plan", _set(["delivery_blocks", 0, "epic_id"], "EPIC-9"), "BLOCK-1 references unknown epic EPIC-9",
     "epic_id must be the id of an item in epics"),
    ("jira_plan", _set(["delivery_blocks", 0, "dependencies"], ["BLOCK-9"]),
     "BLOCK-1 references unknown dependencies: ['BLOCK-9']", "dependencies must be ids of other items in delivery_blocks"),
    ("jira_plan", _set(["delivery_blocks", 0, "task_ids"], ["ACME-101", "ACME-999"]),
     "BLOCK-1 references unknown task ACME-999", "task_ids must be ids of items in tasks"),
]


@pytest.mark.parametrize("kind,mutate,prefix,where", CASES, ids=[f"{c[0]}:{c[2][:40]}" for c in CASES])
def test_an_unknown_reference_says_where_the_value_must_be_defined(kind, mutate, prefix, where):
    content = deepcopy(valid_contents()[kind])
    mutate(content)
    with pytest.raises(ValidationError) as caught:
        validate_content(kind, content)
    message = " ".join(str(caught.value).split())
    assert prefix in message
    assert where in message
    # the stored-error prefix is untouched: the new text only follows it
    assert prefix + ";" in message
