import math
import re
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.planning_documents.catalog import DocumentKind


NOT_PROVIDED = "not_provided"
EvidenceStatus = Literal["measured", "published", "inferred", "judgment", "not_provided"]
NonEmptyStr = Annotated[str, Field(min_length=1)]
RequirementId = Annotated[str, Field(pattern=r"^R-\d{3,}$")]
NfrRequirementId = Annotated[str, Field(pattern=r"^NFR-\d{3,}$")]
AcceptanceCriterionId = Annotated[str, Field(pattern=r"^AC-\d{3,}$")]
JiraId = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9]+-\d+$")]
FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False)]
PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
NonNegativeDecimal = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class PlanningModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        str_strip_whitespace=True,
        allow_inf_nan=False,
        validate_default=True,
    )


class SourceRef(PlanningModel):
    source_id: NonEmptyStr
    title: NonEmptyStr
    locator: NonEmptyStr = NOT_PROVIDED
    excerpt: NonEmptyStr = NOT_PROVIDED


class EvidenceBasis(PlanningModel):
    status: EvidenceStatus
    note: NonEmptyStr
    sources: list[SourceRef] = []


class AcceptanceCriterion(PlanningModel):
    id: AcceptanceCriterionId
    statement: NonEmptyStr
    verification: NonEmptyStr = NOT_PROVIDED


class Assumption(PlanningModel):
    statement: NonEmptyStr
    evidence: EvidenceBasis | None = None


class RequirementTrace(PlanningModel):
    id: RequirementId
    title: NonEmptyStr


class Actor(PlanningModel):
    name: NonEmptyStr
    description: NonEmptyStr = NOT_PROVIDED


class DataDefinition(PlanningModel):
    name: NonEmptyStr
    data_type: NonEmptyStr
    description: NonEmptyStr = NOT_PROVIDED
    required: bool = False


class Requirement(PlanningModel):
    id: RequirementId
    title: NonEmptyStr
    actor: NonEmptyStr
    workflow: list[NonEmptyStr] = Field(min_length=1)
    business_rules: list[NonEmptyStr] = []
    data: list[NonEmptyStr] = []
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)
    dependencies: list[RequirementId] = []
    priority: NonEmptyStr
    sources: list[SourceRef] = []

    @field_validator("dependencies")
    @classmethod
    def no_self_dependency(cls, value: list[str], info) -> list[str]:
        if "id" in info.data and cls._own_id(info) in value:
            raise ValueError("a requirement cannot depend on itself")
        return value

    @staticmethod
    def _own_id(info) -> str:
        return info.data["id"]


class NfrRequirement(PlanningModel):
    id: NfrRequirementId
    category: NonEmptyStr
    requirement: NonEmptyStr
    metric: NonEmptyStr = NOT_PROVIDED
    target: NonEmptyStr = NOT_PROVIDED
    verification: NonEmptyStr
    affected_requirement_ids: list[RequirementId] = []
    severity: NonEmptyStr = NOT_PROVIDED
    evidence: EvidenceBasis


class LeanCanvas(PlanningModel):
    problem: list[NonEmptyStr] = []
    customer_segments: list[NonEmptyStr] = []
    unique_value_proposition: list[NonEmptyStr] = []
    solution: list[NonEmptyStr] = []
    channels: list[NonEmptyStr] = []
    revenue_streams: list[NonEmptyStr] = []
    cost_structure: list[NonEmptyStr] = []
    key_metrics: list[NonEmptyStr] = []
    unfair_advantage: list[NonEmptyStr] = []
    assumptions: list[Assumption] = []
    sources: list[SourceRef] = []


class Stakeholder(PlanningModel):
    name: NonEmptyStr
    role: NonEmptyStr
    interest: NonEmptyStr = NOT_PROVIDED


class SuccessMeasure(PlanningModel):
    name: NonEmptyStr
    metric: NonEmptyStr = NOT_PROVIDED
    target: NonEmptyStr = NOT_PROVIDED
    evidence: EvidenceBasis | None = None


class BusinessRequirementsDocument(PlanningModel):
    business_problem: NonEmptyStr = NOT_PROVIDED
    objectives: list[NonEmptyStr] = []
    stakeholders: list[Stakeholder] = []
    current_state: NonEmptyStr = NOT_PROVIDED
    future_state: NonEmptyStr = NOT_PROVIDED
    scope: list[NonEmptyStr] = []
    exclusions: list[NonEmptyStr] = []
    constraints: list[NonEmptyStr] = []
    success_measures: list[SuccessMeasure] = []
    acceptance_authority: NonEmptyStr = NOT_PROVIDED
    sources: list[SourceRef] = []


class FunctionalRequirementsDocument(PlanningModel):
    actors: list[Actor] = Field(min_length=1)
    data_definitions: list[DataDefinition] = []
    requirements: list[Requirement] = Field(min_length=1)
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def references_are_consistent(self):
        actor_names = _unique_values((actor.name for actor in self.actors), "actor")
        data_names = _unique_values((item.name for item in self.data_definitions), "data definition")
        requirement_ids = _unique_values((item.id for item in self.requirements), "requirement")
        acceptance_ids = [
            criterion.id for requirement in self.requirements for criterion in requirement.acceptance_criteria
        ]
        _unique_values(acceptance_ids, "acceptance criterion")
        for requirement in self.requirements:
            if requirement.actor not in actor_names:
                raise ValueError(f"{requirement.id} references unknown actor {requirement.actor}")
            unknown_data = set(requirement.data) - data_names
            if unknown_data:
                raise ValueError(f"{requirement.id} references unknown data: {sorted(unknown_data)}")
            unknown_dependencies = set(requirement.dependencies) - requirement_ids
            if unknown_dependencies:
                raise ValueError(f"{requirement.id} references unknown requirements: {sorted(unknown_dependencies)}")
        _reject_cycles(
            {requirement.id: requirement.dependencies for requirement in self.requirements}, "requirement"
        )
        return self


class NonfunctionalRequirementsDocument(PlanningModel):
    functional_requirements: list[RequirementTrace] = []
    requirements: list[NfrRequirement] = Field(min_length=1)
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def references_are_consistent(self):
        functional_ids = _unique_values((item.id for item in self.functional_requirements), "functional requirement")
        _unique_values((item.id for item in self.requirements), "NFR")
        for requirement in self.requirements:
            unknown = set(requirement.affected_requirement_ids) - functional_ids
            if unknown:
                raise ValueError(f"{requirement.id} references unknown requirements: {sorted(unknown)}")
        return self


class Persona(PlanningModel):
    name: NonEmptyStr
    description: NonEmptyStr = NOT_PROVIDED
    goals: list[NonEmptyStr] = []
    pain_points: list[NonEmptyStr] = []
    sources: list[SourceRef] = []


class JourneyStep(PlanningModel):
    name: NonEmptyStr
    actor_action: NonEmptyStr
    system_response: NonEmptyStr = NOT_PROVIDED


class UserJourney(PlanningModel):
    name: NonEmptyStr
    persona: NonEmptyStr
    steps: list[JourneyStep] = Field(min_length=1)
    requirement_ids: list[RequirementId] = []


class ViewState(PlanningModel):
    name: NonEmptyStr
    behavior: NonEmptyStr
    content: list[NonEmptyStr] = []


class ExperienceView(PlanningModel):
    id: NonEmptyStr
    name: NonEmptyStr
    purpose: NonEmptyStr
    states: list[ViewState] = Field(min_length=1)
    content: list[NonEmptyStr] = []
    requirement_ids: list[RequirementId] = []


class UserExperienceDocument(PlanningModel):
    functional_requirements: list[RequirementTrace] = []
    personas: list[Persona] = []
    journeys: list[UserJourney] = []
    views: list[ExperienceView] = []
    accessibility: list[NonEmptyStr] = []
    responsive_behavior: list[NonEmptyStr] = []
    prototype_notes: NonEmptyStr = NOT_PROVIDED
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def references_are_consistent(self):
        functional_ids = _unique_values((item.id for item in self.functional_requirements), "functional requirement")
        persona_names = _unique_values((item.name for item in self.personas), "persona")
        _unique_values((journey.name for journey in self.journeys), "journey")
        _unique_values((view.id for view in self.views), "view")
        for journey in self.journeys:
            if journey.persona not in persona_names:
                raise ValueError(f"{journey.name} references unknown persona {journey.persona}")
            unknown = set(journey.requirement_ids) - functional_ids
            if unknown:
                raise ValueError(f"{journey.name} references unknown requirements: {sorted(unknown)}")
        for view in self.views:
            unknown = set(view.requirement_ids) - functional_ids
            if unknown:
                raise ValueError(f"{view.id} references unknown requirements: {sorted(unknown)}")
            _unique_values((state.name for state in view.states), f"{view.id} state")
        return self


class BackendComponent(PlanningModel):
    id: NonEmptyStr
    name: NonEmptyStr
    responsibilities: list[NonEmptyStr] = Field(min_length=1)
    requirement_ids: list[RequirementId] = []


class Integration(PlanningModel):
    name: NonEmptyStr
    direction: NonEmptyStr = NOT_PROVIDED
    protocol: NonEmptyStr = NOT_PROVIDED
    authentication: NonEmptyStr = NOT_PROVIDED
    error_handling: NonEmptyStr = NOT_PROVIDED
    requirement_ids: list[RequirementId] = []


class BackendJob(PlanningModel):
    name: NonEmptyStr
    trigger: NonEmptyStr
    responsibility: NonEmptyStr
    idempotency: NonEmptyStr = NOT_PROVIDED
    requirement_ids: list[RequirementId] = []


class Control(PlanningModel):
    name: NonEmptyStr
    description: NonEmptyStr
    requirement_ids: list[RequirementId] = []


class RequirementTraceability(PlanningModel):
    requirement_id: RequirementId
    component_ids: list[NonEmptyStr] = Field(min_length=1)


class BackendSpecification(PlanningModel):
    functional_requirements: list[RequirementTrace] = []
    components: list[BackendComponent] = Field(min_length=1)
    integrations: list[Integration] = []
    jobs: list[BackendJob] = []
    controls: list[Control] = []
    error_handling: list[NonEmptyStr] = []
    observability: list[NonEmptyStr] = []
    deployment: list[NonEmptyStr] = []
    requirement_traceability: list[RequirementTraceability] = []
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def references_are_consistent(self):
        functional_ids = _unique_values((item.id for item in self.functional_requirements), "functional requirement")
        component_ids = _unique_values((item.id for item in self.components), "component")
        _unique_values((item.name for item in self.integrations), "integration")
        _unique_values((item.name for item in self.jobs), "job")
        _unique_values((item.name for item in self.controls), "control")
        for group in (self.components, self.integrations, self.jobs, self.controls):
            for item in group:
                unknown = set(item.requirement_ids) - functional_ids
                if unknown:
                    raise ValueError(f"unknown requirement links: {sorted(unknown)}")
        traced: set[str] = set()
        for trace in self.requirement_traceability:
            if trace.requirement_id in traced:
                raise ValueError(f"duplicate requirement traceability for {trace.requirement_id}")
            traced.add(trace.requirement_id)
            if trace.requirement_id not in functional_ids:
                raise ValueError(f"unknown requirement link {trace.requirement_id}")
            unknown_components = set(trace.component_ids) - component_ids
            if unknown_components:
                raise ValueError(f"unknown component links: {sorted(unknown_components)}")
        return self


class OpenApiContact(PlanningModel):
    name: NonEmptyStr | None = None
    url: NonEmptyStr | None = None
    email: NonEmptyStr | None = None


class OpenApiLicense(PlanningModel):
    name: NonEmptyStr
    url: NonEmptyStr | None = None


class OpenApiInfo(PlanningModel):
    title: NonEmptyStr
    version: NonEmptyStr
    description: NonEmptyStr | None = None
    terms_of_service: NonEmptyStr | None = Field(default=None, alias="termsOfService")
    contact: OpenApiContact | None = None
    license: OpenApiLicense | None = None


class OpenApiServer(PlanningModel):
    url: NonEmptyStr
    description: NonEmptyStr | None = None
    variables: dict[str, Any] = {}


class OpenApiExternalDocs(PlanningModel):
    url: NonEmptyStr
    description: NonEmptyStr | None = None


class OpenApiReference(PlanningModel):
    ref: NonEmptyStr = Field(alias="$ref")


class OpenApiMediaType(PlanningModel):
    schema_: dict[str, Any] | OpenApiReference | None = Field(default=None, alias="schema")
    example: Any = None
    examples: dict[str, Any] = {}
    encoding: dict[str, Any] = {}


class OpenApiResponse(PlanningModel):
    description: NonEmptyStr
    headers: dict[str, Any] = {}
    content: dict[str, OpenApiMediaType] = {}
    links: dict[str, Any] = {}


class OpenApiParameter(PlanningModel):
    name: NonEmptyStr
    in_: Literal["query", "header", "path", "cookie"] = Field(alias="in")
    description: NonEmptyStr | None = None
    required: bool = False
    deprecated: bool = False
    schema_: dict[str, Any] | OpenApiReference | None = Field(default=None, alias="schema")
    example: Any = None


class OpenApiRequestBody(PlanningModel):
    description: NonEmptyStr | None = None
    required: bool = False
    content: dict[str, OpenApiMediaType] = Field(min_length=1)


class OpenApiOperation(PlanningModel):
    operation_id: NonEmptyStr = Field(alias="operationId")
    responses: dict[str, OpenApiResponse | OpenApiReference] = Field(min_length=1)
    summary: NonEmptyStr | None = None
    description: NonEmptyStr | None = None
    tags: list[NonEmptyStr] = []
    parameters: list[OpenApiParameter | OpenApiReference] = []
    request_body: OpenApiRequestBody | OpenApiReference | None = Field(default=None, alias="requestBody")
    callbacks: dict[str, Any] = {}
    deprecated: bool = False
    security: list[dict[str, list[str]]] = []
    servers: list[OpenApiServer] = []

    @field_validator("responses")
    @classmethod
    def valid_response_codes(cls, value: dict[str, Any]) -> dict[str, Any]:
        for code in value:
            if not re.fullmatch(r"(?:[1-5](?:\d{2}|XX)|default)", code):
                raise ValueError(f"invalid OpenAPI response code {code}")
        return value


class OpenApiPathItem(PlanningModel):
    summary: NonEmptyStr | None = None
    description: NonEmptyStr | None = None
    get: OpenApiOperation | None = None
    put: OpenApiOperation | None = None
    post: OpenApiOperation | None = None
    delete: OpenApiOperation | None = None
    options: OpenApiOperation | None = None
    head: OpenApiOperation | None = None
    patch: OpenApiOperation | None = None
    trace: OpenApiOperation | None = None
    servers: list[OpenApiServer] = []
    parameters: list[OpenApiParameter | OpenApiReference] = []

    @model_validator(mode="after")
    def at_least_one_operation(self):
        if not any(getattr(self, method) is not None for method in OPENAPI_METHODS):
            raise ValueError("an OpenAPI path must contain at least one operation")
        return self


class OpenApiComponents(PlanningModel):
    schemas: dict[str, Any] = {}
    responses: dict[str, Any] = {}
    parameters: dict[str, Any] = {}
    examples: dict[str, Any] = {}
    request_bodies: dict[str, Any] = Field(default={}, alias="requestBodies")
    headers: dict[str, Any] = {}
    security_schemes: dict[str, Any] = Field(default={}, alias="securitySchemes")
    links: dict[str, Any] = {}
    callbacks: dict[str, Any] = {}


class OpenApiTag(PlanningModel):
    name: NonEmptyStr
    description: NonEmptyStr | None = None
    external_docs: OpenApiExternalDocs | None = Field(default=None, alias="externalDocs")


class OpenApiSpecification(PlanningModel):
    openapi: Annotated[str, Field(pattern=r"^3\.\d+\.\d+$")]
    info: OpenApiInfo
    paths: dict[str, OpenApiPathItem] = Field(min_length=1)
    components: OpenApiComponents = OpenApiComponents()
    servers: list[OpenApiServer] = []
    security: list[dict[str, list[str]]] = []
    tags: list[OpenApiTag] = []
    external_docs: OpenApiExternalDocs | None = Field(default=None, alias="externalDocs")

    @field_validator("paths")
    @classmethod
    def valid_paths(cls, value: dict[str, Any]) -> dict[str, Any]:
        for path in value:
            if not path.startswith("/"):
                raise ValueError(f"OpenAPI path must start with '/': {path}")
        return value

    @model_validator(mode="after")
    def operation_ids_and_references_are_valid(self):
        operation_ids: set[str] = set()
        for path_item in self.paths.values():
            for method in OPENAPI_METHODS:
                operation = getattr(path_item, method)
                if operation is None:
                    continue
                if operation.operation_id in operation_ids:
                    raise ValueError(f"duplicate OpenAPI operationId {operation.operation_id}")
                operation_ids.add(operation.operation_id)
        python_value = self.model_dump(mode="python", by_alias=True)
        _validate_json_value(python_value)
        raw = self.model_dump(mode="json", by_alias=True)
        for reference in _local_references(raw):
            _resolve_local_reference(raw, reference)
        return self


class DatabaseAttribute(PlanningModel):
    name: NonEmptyStr
    data_type: NonEmptyStr
    description: NonEmptyStr = NOT_PROVIDED
    required: bool = False
    primary_key: bool = False
    unique: bool = False
    references: NonEmptyStr | None = None


class EntityKey(PlanningModel):
    kind: Literal["primary", "unique", "foreign"]
    attributes: list[NonEmptyStr] = Field(min_length=1)
    references: NonEmptyStr | None = None

    @model_validator(mode="after")
    def foreign_key_has_target(self):
        if self.kind == "foreign" and not self.references:
            raise ValueError("a foreign key requires references")
        if self.kind != "foreign" and self.references:
            raise ValueError("only a foreign key may have references")
        return self


class DatabaseEntity(PlanningModel):
    name: NonEmptyStr
    description: NonEmptyStr = NOT_PROVIDED
    attributes: list[DatabaseAttribute] = Field(min_length=1)
    keys: list[EntityKey] = []

    @model_validator(mode="after")
    def attributes_and_keys_are_consistent(self):
        attribute_names = _unique_values((attribute.name for attribute in self.attributes), f"{self.name} attribute")
        primary_attributes = [attribute.name for attribute in self.attributes if attribute.primary_key]
        primary_keys = [key for key in self.keys if key.kind == "primary"]
        if len(primary_keys) > 1 or (primary_attributes and primary_keys):
            raise ValueError(f"{self.name} has multiple primary keys")
        if not primary_attributes and not primary_keys:
            raise ValueError(f"{self.name} requires a primary key")
        for key in self.keys:
            unknown = set(key.attributes) - attribute_names
            if unknown:
                raise ValueError(f"{self.name} key references unknown attributes: {sorted(unknown)}")
        return self


class DatabaseRelationship(PlanningModel):
    name: NonEmptyStr
    from_entity: NonEmptyStr
    from_attributes: list[NonEmptyStr] = Field(min_length=1)
    to_entity: NonEmptyStr
    to_attributes: list[NonEmptyStr] = Field(min_length=1)
    cardinality: Literal["one_to_one", "one_to_many", "many_to_one", "many_to_many"]
    description: NonEmptyStr = NOT_PROVIDED


class DatabaseIndex(PlanningModel):
    name: NonEmptyStr
    entity: NonEmptyStr
    attributes: list[NonEmptyStr] = Field(min_length=1)
    unique: bool = False


class DatabaseSpecification(PlanningModel):
    entities: list[DatabaseEntity] = Field(min_length=1)
    relationships: list[DatabaseRelationship] = []
    indexes: list[DatabaseIndex] = []
    retention: NonEmptyStr = NOT_PROVIDED
    migration_notes: NonEmptyStr = NOT_PROVIDED
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def references_are_consistent(self):
        entities = {entity.name: entity for entity in self.entities}
        _unique_values((entity.name for entity in self.entities), "entity")
        _unique_values((relationship.name for relationship in self.relationships), "relationship")
        _unique_values((index.name for index in self.indexes), "index")
        for entity in self.entities:
            for attribute in entity.attributes:
                if attribute.references:
                    _validate_attribute_reference(entities, attribute.references)
            for key in entity.keys:
                if key.references:
                    _validate_attribute_reference(entities, key.references)
        for relationship in self.relationships:
            _validate_relationship_end(entities, relationship.from_entity, relationship.from_attributes)
            _validate_relationship_end(entities, relationship.to_entity, relationship.to_attributes)
        for index in self.indexes:
            _validate_relationship_end(entities, index.entity, index.attributes)
        return self


class ComplexityDriver(PlanningModel):
    name: NonEmptyStr
    description: NonEmptyStr
    evidence: EvidenceBasis


class StoryPointMethodology(PlanningModel):
    name: Literal["story_points"] = "story_points"
    assumptions: list[NonEmptyStr] = []
    calibration_status: Literal["not_calibrated"] = "not_calibrated"
    sources: list[SourceRef] = []


class JiraTask(PlanningModel):
    id: JiraId
    epic_id: NonEmptyStr
    requirement_ids: list[RequirementId] = []
    title: NonEmptyStr
    prd_description: NonEmptyStr
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)
    dependencies: list[JiraId] = []
    primary_role: NonEmptyStr
    coverage_key: NonEmptyStr
    story_points: PositiveDecimal
    hours_per_story_point: PositiveDecimal
    evidence_basis: EvidenceBasis

    @model_validator(mode="after")
    def estimate_has_evidence(self):
        if self.evidence_basis.status == NOT_PROVIDED:
            raise ValueError(f"{self.id} requires an evidence basis for hours_per_story_point")
        return self

    @property
    def hours(self) -> Decimal:
        return self.story_points * self.hours_per_story_point


class JiraEpic(PlanningModel):
    id: NonEmptyStr
    title: NonEmptyStr
    outcome: NonEmptyStr
    requirement_ids: list[RequirementId] = []


class DeliveryBlock(PlanningModel):
    id: NonEmptyStr
    title: NonEmptyStr
    epic_id: NonEmptyStr
    primary_role: NonEmptyStr
    task_ids: list[JiraId] = Field(min_length=1)
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)
    dependencies: list[NonEmptyStr] = []
    story_points: NonNegativeDecimal
    hours: NonNegativeDecimal


class JiraPlan(PlanningModel):
    functional_requirements: list[RequirementTrace] = []
    epics: list[JiraEpic] = Field(min_length=1)
    tasks: list[JiraTask] = Field(min_length=1)
    delivery_blocks: list[DeliveryBlock] = []
    complexity_drivers: list[ComplexityDriver] = []
    methodology: StoryPointMethodology = StoryPointMethodology()
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def references_and_totals_are_consistent(self):
        requirement_ids = _unique_values((item.id for item in self.functional_requirements), "functional requirement")
        epic_ids = _unique_values((epic.id for epic in self.epics), "epic")
        task_map = {task.id: task for task in self.tasks}
        _unique_values((task.id for task in self.tasks), "Jira task")
        block_map = {block.id: block for block in self.delivery_blocks}
        _unique_values((block.id for block in self.delivery_blocks), "delivery block")
        acceptance_ids = [criterion.id for task in self.tasks for criterion in task.acceptance_criteria]
        acceptance_ids += [
            criterion.id for block in self.delivery_blocks for criterion in block.acceptance_criteria
        ]
        _unique_values(acceptance_ids, "acceptance criterion")
        for epic in self.epics:
            unknown = set(epic.requirement_ids) - requirement_ids
            if unknown:
                raise ValueError(f"{epic.id} references unknown requirements: {sorted(unknown)}")
        for task in self.tasks:
            if task.epic_id not in epic_ids:
                raise ValueError(f"{task.id} references unknown epic {task.epic_id}")
            unknown = set(task.requirement_ids) - requirement_ids
            if unknown:
                raise ValueError(f"{task.id} references unknown requirements: {sorted(unknown)}")
            unknown_dependencies = set(task.dependencies) - task_map.keys()
            if unknown_dependencies:
                raise ValueError(f"{task.id} references unknown dependencies: {sorted(unknown_dependencies)}")
            if task.id in task.dependencies:
                raise ValueError(f"{task.id} cannot depend on itself")
        _reject_cycles({task.id: task.dependencies for task in self.tasks}, "Jira task")
        assignments: dict[str, str] = {}
        for block in self.delivery_blocks:
            if block.epic_id not in epic_ids:
                raise ValueError(f"{block.id} references unknown epic {block.epic_id}")
            unknown_dependencies = set(block.dependencies) - block_map.keys()
            if unknown_dependencies:
                raise ValueError(f"{block.id} references unknown dependencies: {sorted(unknown_dependencies)}")
            if block.id in block.dependencies:
                raise ValueError(f"{block.id} cannot depend on itself")
            tasks = []
            for task_id in block.task_ids:
                if task_id not in task_map:
                    raise ValueError(f"{block.id} references unknown task {task_id}")
                if task_id in assignments:
                    raise ValueError(f"{task_id} appears in both {assignments[task_id]} and {block.id}")
                assignments[task_id] = block.id
                task = task_map[task_id]
                if task.epic_id != block.epic_id:
                    raise ValueError(f"{block.id} and {task_id} belong to different epics")
                tasks.append(task)
            expected_points = sum((task.story_points for task in tasks), Decimal(0))
            expected_hours = sum((task.hours for task in tasks), Decimal(0))
            if block.story_points != expected_points or block.hours != expected_hours:
                raise ValueError(
                    f"{block.id} totals do not reconcile: expected {expected_points} points and {expected_hours} hours"
                )
        if self.delivery_blocks:
            unassigned = task_map.keys() - assignments.keys()
            if unassigned:
                raise ValueError(f"tasks are not assigned to delivery blocks: {sorted(unassigned)}")
        _reject_cycles({block.id: block.dependencies for block in self.delivery_blocks}, "delivery block")
        return self


class JiraRegisterRow(PlanningModel):
    id: JiraId
    epic_id: NonEmptyStr
    requirement_ids: list[RequirementId]
    title: NonEmptyStr
    prd_description: NonEmptyStr
    acceptance_criteria: list[AcceptanceCriterion]
    dependencies: list[JiraId]
    primary_role: NonEmptyStr
    coverage_key: NonEmptyStr
    story_points: PositiveDecimal
    hours_per_story_point: PositiveDecimal
    hours: NonNegativeDecimal
    evidence_basis: EvidenceBasis
    delivery_block_id: NonEmptyStr = NOT_PROVIDED


class JiraRegister(PlanningModel):
    plan: JiraPlan

    @property
    def rows(self) -> list[JiraRegisterRow]:
        block_by_task = {
            task_id: block.id for block in self.plan.delivery_blocks for task_id in block.task_ids
        }
        return [
            JiraRegisterRow(
                **task.model_dump(exclude={"evidence_basis"}),
                hours=task.hours,
                evidence_basis=task.evidence_basis,
                delivery_block_id=block_by_task.get(task.id, NOT_PROVIDED),
            )
            for task in self.plan.tasks
        ]


class ComplexityFactor(PlanningModel):
    name: NonEmptyStr
    document_kind: DocumentKind
    weight: NonNegativeDecimal
    score: NonNegativeDecimal | None = None
    status: Literal["provided", "not_provided"]
    evidence: EvidenceBasis
    calibration_status: Literal["not_calibrated"] = "not_calibrated"

    @model_validator(mode="after")
    def missing_factors_have_no_invented_score(self):
        if self.status == NOT_PROVIDED and self.score is not None:
            raise ValueError("a not_provided complexity factor cannot have a score")
        if self.status == "provided" and self.score is None:
            raise ValueError("a provided complexity factor requires a score")
        return self


class ComplexityAnalysis(PlanningModel):
    factors: list[ComplexityFactor] = []
    missing_documents: list[DocumentKind] = []
    calibration_status: Literal["not_calibrated"] = "not_calibrated"
    notes: list[NonEmptyStr] = []

    @model_validator(mode="after")
    def factors_and_missing_documents_agree(self):
        _unique_values((factor.name for factor in self.factors), "complexity factor")
        missing_from_factors = {factor.document_kind for factor in self.factors if factor.status == NOT_PROVIDED}
        if set(self.missing_documents) != missing_from_factors:
            raise ValueError("missing_documents must match not_provided complexity factors")
        return self


OPENAPI_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
CONTENT_MODELS: dict[DocumentKind, type[PlanningModel]] = {
    "lean_canvas": LeanCanvas,
    "brd": BusinessRequirementsDocument,
    "frd": FunctionalRequirementsDocument,
    "nfr": NonfunctionalRequirementsDocument,
    "ux": UserExperienceDocument,
    "backend": BackendSpecification,
    "openapi": OpenApiSpecification,
    "database": DatabaseSpecification,
    "jira_plan": JiraPlan,
    "jira_register": JiraRegister,
}


def validate_content(kind: DocumentKind, value: Any) -> PlanningModel:
    try:
        model = CONTENT_MODELS[kind]
    except KeyError as exc:
        raise ValueError(f"unknown planning document kind: {kind}") from exc
    return model.model_validate(value)


def _unique_values(values, label: str) -> set[str]:
    result: set[str] = set()
    for value in values:
        if value in result:
            raise ValueError(f"duplicate {label} ID {value}")
        result.add(value)
    return result


def _reject_cycles(dependencies: dict[str, list[str]], label: str) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        if node in visiting:
            raise ValueError(f"{label} dependency cycle includes {node}")
        if node in visited:
            return
        visiting.add(node)
        for dependency in dependencies[node]:
            visit(dependency)
        visiting.remove(node)
        visited.add(node)

    for node in dependencies:
        visit(node)


def _validate_attribute_reference(entities: dict[str, DatabaseEntity], reference: str) -> None:
    entity_name, separator, attribute_name = reference.partition(".")
    if not separator or entity_name not in entities or attribute_name not in {
        attribute.name for attribute in entities[entity_name].attributes
    }:
        raise ValueError(f"unknown database attribute reference {reference}")


def _validate_relationship_end(
    entities: dict[str, DatabaseEntity], entity_name: str, attributes: list[str]
) -> None:
    if entity_name not in entities:
        raise ValueError(f"unknown database entity {entity_name}")
    known = {attribute.name for attribute in entities[entity_name].attributes}
    unknown = set(attributes) - known
    if unknown:
        raise ValueError(f"{entity_name} references unknown attributes: {sorted(unknown)}")


def _validate_json_value(value: Any) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("OpenAPI content cannot contain non-finite numbers")
        return
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("OpenAPI content cannot contain non-finite numbers")
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_value(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("OpenAPI object keys must be strings")
            _validate_json_value(item)
        return
    raise ValueError(f"OpenAPI content must be JSON-compatible, not {type(value).__name__}")


def _local_references(value: Any):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "$ref":
                if not isinstance(item, str) or not item.startswith("#/"):
                    raise ValueError(f"only local OpenAPI references are allowed: {item}")
                yield item
            else:
                yield from _local_references(item)
    elif isinstance(value, list):
        for item in value:
            yield from _local_references(item)


def _resolve_local_reference(document: dict[str, Any], reference: str) -> None:
    current: Any = document
    for raw_part in reference[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        try:
            if isinstance(current, list):
                current = current[int(part)]
            else:
                current = current[part]
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise ValueError(f"unresolved OpenAPI reference {reference}") from exc


BrdDocument = BusinessRequirementsDocument
FrdDocument = FunctionalRequirementsDocument
NfrDocument = NonfunctionalRequirementsDocument
UxDocument = UserExperienceDocument
OpenApiDocument = OpenApiSpecification
DatabaseDocument = DatabaseSpecification
