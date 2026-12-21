import math
import re
from decimal import Decimal, DecimalException
from typing import Annotated, Any, Literal, get_args
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from app.estimation.methods.packages import Role
from app.estimation.compute.budget import exact_product, exact_sum
from app.services.planning_documents.catalog import DocumentKind


NOT_PROVIDED = "not_provided"
MAX_DECIMAL_DIGITS = 100
MAX_DECIMAL_EXPONENT = 1000
MAX_FIXED_POINT_CHARS = 4096
REFERENCE_LIST_FIELDS = frozenset(
    {
        "affected_requirement_ids",
        "attributes",
        "component_ids",
        "data",
        "dependencies",
        "depends_on",
        "from_attributes",
        "missing_documents",
        "requirement_ids",
        "task_ids",
        "to_attributes",
    }
)
EvidenceStatus = Literal["measured", "published", "inferred", "judgment", "not_provided"]
NonEmptyStr = Annotated[str, Field(min_length=1)]
RequirementId = Annotated[str, Field(pattern=r"^R-\d{3,}$")]
NfrRequirementId = Annotated[str, Field(pattern=r"^NFR-\d{3,}$")]
AcceptanceCriterionId = Annotated[str, Field(pattern=r"^AC-\d{3,}$")]
JiraId = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9]+-\d+$")]


ENGINE_ROLES: tuple[str, ...] = get_args(Role)  # the engine's own list; there is no second copy
# A job title maps to the first role whose keywords it contains; anything else is delivery work (engineer_qa).
_ROLE_KEYWORDS = (
    ("project_management", ("project manager", "program manager", "project management", "pm", "product manager",
                            "scrum", "product owner", "delivery manager", "coordinator")),
    ("devops", ("devops", "dev ops", "devsecops", "sre", "site reliability", "infrastructure", "release engineer",
                "platform engineer")),
    ("senior", ("senior", "sr", "architect", "lead", "principal", "staff", "head of", "director")),
)
DEFAULT_ENGINE_ROLE = "engineer_qa"


def engine_role(value: Any) -> Any:
    """The one place a Jira role (free text in stored content) becomes one of the engine's four roles (a non-string is
    left to fail). Applied when a plan is generated and where a stored plan enters the engine, never on stored content."""
    if not isinstance(value, str):
        return value
    key = re.sub(r"[\s_-]+", " ", value.strip().lower())
    if key.replace(" ", "_") in ENGINE_ROLES:
        return key.replace(" ", "_")
    key = re.sub(r"\blead generation\b", " ", key)  # a sales activity, not a lead role
    for role, keywords in _ROLE_KEYWORDS:
        if any(re.search(rf"\b{re.escape(word)}\b", key) for word in keywords):
            return role
    return DEFAULT_ENGINE_ROLE


def with_engine_roles(plan: dict) -> dict:
    """A copy of a Jira plan dict whose tasks and delivery blocks carry engine roles (the input is not changed)."""
    out = dict(plan)
    for field in ("tasks", "delivery_blocks"):
        items = plan.get(field)
        if isinstance(items, list):
            out[field] = [{**item, "primary_role": engine_role(item["primary_role"])}
                          if isinstance(item, dict) and "primary_role" in item else item for item in items]
    return out


def _decimal_size(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("decimal values must be finite")
    parts = value.as_tuple()
    exponent = parts.exponent
    if (
        len(parts.digits) > MAX_DECIMAL_DIGITS
        or abs(exponent) > MAX_DECIMAL_EXPONENT
        or abs(value.adjusted()) > MAX_DECIMAL_EXPONENT
    ):
        raise ValueError(
            f"decimal size exceeds {MAX_DECIMAL_DIGITS} digits or exponent magnitude {MAX_DECIMAL_EXPONENT}"
        )
    return value


FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False), AfterValidator(_decimal_size)]
PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False), AfterValidator(_decimal_size)]
NonNegativeDecimal = Annotated[Decimal, Field(ge=0, allow_inf_nan=False), AfterValidator(_decimal_size)]


def _exact_product(left: Decimal, right: Decimal) -> Decimal:
    try:
        result = exact_product(left, right)
    except (DecimalException, ValueError, OverflowError) as exc:
        raise ValueError("exact decimal product failed") from exc
    if not result.is_finite():
        raise ValueError("exact decimal product is nonfinite")
    if left and right and not result:
        raise ValueError("exact decimal product underflowed to zero")
    return _decimal_size(result)


def _exact_sum(values) -> Decimal:
    try:
        result = exact_sum(values)
    except (DecimalException, ValueError, OverflowError) as exc:
        raise ValueError("exact decimal sum failed") from exc
    if not result.is_finite():
        raise ValueError("exact decimal sum is nonfinite")
    return _decimal_size(result)


class PlanningModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        str_strip_whitespace=True,
        allow_inf_nan=False,
        validate_default=True,
    )

    @field_validator("*")
    @classmethod
    def duplicate_reference_lists(cls, value, info):
        if info.field_name in REFERENCE_LIST_FIELDS and isinstance(value, list) and all(
            isinstance(item, str) for item in value
        ):
            _unique_values(value, f"{info.field_name} reference")
        return value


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
                raise ValueError(f"{requirement.id} references unknown actor {requirement.actor}; a requirement's actor must be the exact name of an item in actors")
            unknown_data = set(requirement.data) - data_names
            if unknown_data:
                raise ValueError(f"{requirement.id} references unknown data: {sorted(unknown_data)}; every entry in a requirement's data must be the exact name of an item in data_definitions")
            unknown_dependencies = set(requirement.dependencies) - requirement_ids
            if unknown_dependencies:
                raise ValueError(f"{requirement.id} references unknown requirements: {sorted(unknown_dependencies)}; dependencies must be ids of other items in requirements")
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
                raise ValueError(f"{requirement.id} references unknown requirements: {sorted(unknown)}; affected_requirement_ids must be ids of items in functional_requirements")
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
                raise ValueError(f"{journey.name} references unknown persona {journey.persona}; a journey's persona must be the exact name of an item in personas")
            unknown = set(journey.requirement_ids) - functional_ids
            if unknown:
                raise ValueError(f"{journey.name} references unknown requirements: {sorted(unknown)}; requirement_ids must be ids of items in functional_requirements")
        for view in self.views:
            unknown = set(view.requirement_ids) - functional_ids
            if unknown:
                raise ValueError(f"{view.id} references unknown requirements: {sorted(unknown)}; requirement_ids must be ids of items in functional_requirements")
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
                    raise ValueError(f"unknown requirement links: {sorted(unknown)}; requirement_ids must be ids of items in functional_requirements")
        traced: set[str] = set()
        for trace in self.requirement_traceability:
            if trace.requirement_id in traced:
                raise ValueError(f"duplicate requirement traceability for {trace.requirement_id}")
            traced.add(trace.requirement_id)
            if trace.requirement_id not in functional_ids:
                raise ValueError(f"unknown requirement link {trace.requirement_id}; requirement_traceability.requirement_id must be the id of an item in functional_requirements")
            unknown_components = set(trace.component_ids) - component_ids
            if unknown_components:
                raise ValueError(f"unknown component links: {sorted(unknown_components)}; component_ids must be ids of items in components")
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


class OpenApiExample(PlanningModel):
    summary: NonEmptyStr | None = None
    description: NonEmptyStr | None = None
    value: Any = None
    external_value: NonEmptyStr | None = Field(default=None, alias="externalValue")


class OpenApiHeader(PlanningModel):
    description: NonEmptyStr | None = None
    required: bool = False
    deprecated: bool = False
    schema_: dict[str, Any] | OpenApiReference | None = Field(default=None, alias="schema")
    example: Any = None
    examples: dict[str, OpenApiExample | OpenApiReference] = {}
    content: dict[str, "OpenApiMediaType"] = {}


class OpenApiEncoding(PlanningModel):
    content_type: NonEmptyStr | None = Field(default=None, alias="contentType")
    headers: dict[str, OpenApiHeader | OpenApiReference] = {}
    style: NonEmptyStr | None = None
    explode: bool | None = None
    allow_reserved: bool | None = Field(default=None, alias="allowReserved")


class OpenApiMediaType(PlanningModel):
    schema_: dict[str, Any] | OpenApiReference | None = Field(default=None, alias="schema")
    example: Any = None
    examples: dict[str, OpenApiExample | OpenApiReference] = {}
    encoding: dict[str, OpenApiEncoding] = {}


class OpenApiLink(PlanningModel):
    operation_ref: NonEmptyStr | None = Field(default=None, alias="operationRef")
    operation_id: NonEmptyStr | None = Field(default=None, alias="operationId")
    parameters: dict[str, Any] = {}
    request_body: Any = Field(default=None, alias="requestBody")
    description: NonEmptyStr | None = None
    server: OpenApiServer | None = None


class OpenApiResponse(PlanningModel):
    description: NonEmptyStr
    headers: dict[str, OpenApiHeader | OpenApiReference] = {}
    content: dict[str, OpenApiMediaType] = {}
    links: dict[str, OpenApiLink | OpenApiReference] = {}


class OpenApiParameter(PlanningModel):
    name: NonEmptyStr
    in_: Literal["query", "header", "path", "cookie"] = Field(alias="in")
    description: NonEmptyStr | None = None
    required: bool = False
    deprecated: bool = False
    schema_: dict[str, Any] | OpenApiReference | None = Field(default=None, alias="schema")
    example: Any = None
    examples: dict[str, OpenApiExample | OpenApiReference] = {}
    content: dict[str, OpenApiMediaType] = {}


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


class OpenApiOAuthFlow(PlanningModel):
    authorization_url: NonEmptyStr | None = Field(default=None, alias="authorizationUrl")
    token_url: NonEmptyStr | None = Field(default=None, alias="tokenUrl")
    refresh_url: NonEmptyStr | None = Field(default=None, alias="refreshUrl")
    scopes: dict[str, str]


class OpenApiOAuthFlows(PlanningModel):
    implicit: OpenApiOAuthFlow | None = None
    password: OpenApiOAuthFlow | None = None
    client_credentials: OpenApiOAuthFlow | None = Field(default=None, alias="clientCredentials")
    authorization_code: OpenApiOAuthFlow | None = Field(default=None, alias="authorizationCode")


class OpenApiSecurityScheme(PlanningModel):
    type: Literal["apiKey", "http", "oauth2", "openIdConnect"]
    description: NonEmptyStr | None = None
    name: NonEmptyStr | None = None
    in_: Literal["query", "header", "cookie"] | None = Field(default=None, alias="in")
    scheme: NonEmptyStr | None = None
    bearer_format: NonEmptyStr | None = Field(default=None, alias="bearerFormat")
    flows: OpenApiOAuthFlows | None = None
    open_id_connect_url: NonEmptyStr | None = Field(default=None, alias="openIdConnectUrl")

    @model_validator(mode="after")
    def required_fields_for_scheme(self):
        required = {
            "apiKey": (self.name, self.in_),
            "http": (self.scheme,),
            "oauth2": (self.flows,),
            "openIdConnect": (self.open_id_connect_url,),
        }[self.type]
        if not all(required):
            raise ValueError(f"OpenAPI {self.type} security scheme is missing required fields")
        return self


class OpenApiComponents(PlanningModel):
    schemas: dict[str, dict[str, Any] | OpenApiReference] = {}
    responses: dict[str, OpenApiResponse | OpenApiReference] = {}
    parameters: dict[str, OpenApiParameter | OpenApiReference] = {}
    examples: dict[str, OpenApiExample | OpenApiReference] = {}
    request_bodies: dict[str, OpenApiRequestBody | OpenApiReference] = Field(default={}, alias="requestBodies")
    headers: dict[str, OpenApiHeader | OpenApiReference] = {}
    security_schemes: dict[str, OpenApiSecurityScheme | OpenApiReference] = Field(default={}, alias="securitySchemes")
    links: dict[str, OpenApiLink | OpenApiReference] = {}
    callbacks: dict[str, dict[str, OpenApiPathItem | OpenApiReference] | OpenApiReference] = {}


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
        raw = self.model_dump(mode="json", by_alias=True)
        operation_ids: set[str] = set()
        for operation_id in _openapi_operation_ids(raw):
            if operation_id in operation_ids:
                raise ValueError(f"duplicate OpenAPI operationId {operation_id}")
            operation_ids.add(operation_id)
        python_value = self.model_dump(mode="python", by_alias=True)
        _validate_json_value(python_value)
        for reference, expected_kind in _openapi_references(raw):
            _validate_openapi_reference(raw, reference, expected_kind)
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
    references: NonEmptyStr | list[NonEmptyStr] | None = None

    @model_validator(mode="after")
    def foreign_key_has_aligned_targets(self):
        if self.kind == "foreign" and not self.references:
            raise ValueError("a foreign key requires references")
        if self.kind != "foreign" and self.references is not None:
            raise ValueError("only a foreign key may have references")
        if self.kind == "foreign":
            targets = _foreign_key_targets(self)
            if len(targets) != len(self.attributes):
                raise ValueError("foreign key attributes and target references must have equal arity")
        return self


class DatabaseEntity(PlanningModel):
    name: NonEmptyStr
    description: NonEmptyStr = NOT_PROVIDED
    attributes: list[DatabaseAttribute] = Field(min_length=1)
    keys: list[EntityKey] = []

    @model_validator(mode="after")
    def attributes_and_keys_are_consistent(self):
        attribute_names = _unique_values((attribute.name for attribute in self.attributes), f"{self.name} attribute")
        attributes = {attribute.name: attribute for attribute in self.attributes}
        primary_attributes = [attribute.name for attribute in self.attributes if attribute.primary_key]
        primary_keys = [key for key in self.keys if key.kind == "primary"]
        if len(primary_keys) > 1 or (primary_attributes and primary_keys):
            raise ValueError(f"{self.name} has multiple primary keys")
        if not primary_attributes and not primary_keys:
            raise ValueError(f"{self.name} requires a primary key")
        for key in self.keys:
            unknown = set(key.attributes) - attribute_names
            if unknown:
                raise ValueError(f"{self.name} key references unknown attributes: {sorted(unknown)}; a key's attributes must be names of attributes of this entity")
            if key.kind == "foreign":
                for attribute_name, target in zip(key.attributes, _foreign_key_targets(key), strict=True):
                    attribute_target = attributes[attribute_name].references
                    if attribute_target and attribute_target != target:
                        raise ValueError(
                            f"{self.name}.{attribute_name} foreign declarations disagree: "
                            f"{attribute_target} != {target}"
                        )
        return self


class DatabaseRelationship(PlanningModel):
    name: NonEmptyStr
    from_entity: NonEmptyStr
    from_attributes: list[NonEmptyStr] = Field(min_length=1)
    to_entity: NonEmptyStr
    to_attributes: list[NonEmptyStr] = Field(min_length=1)
    cardinality: Literal["one_to_one", "one_to_many", "many_to_one", "many_to_many"]
    description: NonEmptyStr = NOT_PROVIDED

    @model_validator(mode="after")
    def relationship_arity_matches(self):
        if len(self.from_attributes) != len(self.to_attributes):
            raise ValueError("relationship source and target attributes must have equal arity")
        return self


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
                if key.kind == "foreign":
                    for reference in _foreign_key_targets(key):
                        _validate_attribute_reference(entities, reference)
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
    def estimate_has_evidence_and_exact_hours(self):
        if self.evidence_basis.status == NOT_PROVIDED:
            raise ValueError(f"{self.id} requires an evidence basis for hours_per_story_point")
        _exact_product(self.story_points, self.hours_per_story_point)
        return self

    @property
    def hours(self) -> Decimal:
        return _exact_product(self.story_points, self.hours_per_story_point)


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
                raise ValueError(f"{epic.id} references unknown requirements: {sorted(unknown)}; requirement_ids must be ids of items in functional_requirements")
        for task in self.tasks:
            if task.epic_id not in epic_ids:
                raise ValueError(f"{task.id} references unknown epic {task.epic_id}; epic_id must be the id of an item in epics")
            unknown = set(task.requirement_ids) - requirement_ids
            if unknown:
                raise ValueError(f"{task.id} references unknown requirements: {sorted(unknown)}; requirement_ids must be ids of items in functional_requirements")
            unknown_dependencies = set(task.dependencies) - task_map.keys()
            if unknown_dependencies:
                raise ValueError(f"{task.id} references unknown dependencies: {sorted(unknown_dependencies)}; dependencies must be ids of other items in tasks")
            if task.id in task.dependencies:
                raise ValueError(f"{task.id} cannot depend on itself")
        _reject_cycles({task.id: task.dependencies for task in self.tasks}, "Jira task")
        assignments: dict[str, str] = {}
        for block in self.delivery_blocks:
            if block.epic_id not in epic_ids:
                raise ValueError(f"{block.id} references unknown epic {block.epic_id}; epic_id must be the id of an item in epics")
            unknown_dependencies = set(block.dependencies) - block_map.keys()
            if unknown_dependencies:
                raise ValueError(f"{block.id} references unknown dependencies: {sorted(unknown_dependencies)}; dependencies must be ids of other items in delivery_blocks")
            if block.id in block.dependencies:
                raise ValueError(f"{block.id} cannot depend on itself")
            tasks = []
            for task_id in block.task_ids:
                if task_id not in task_map:
                    raise ValueError(f"{block.id} references unknown task {task_id}; task_ids must be ids of items in tasks")
                if task_id in assignments:
                    raise ValueError(f"{task_id} appears in both {assignments[task_id]} and {block.id}")
                assignments[task_id] = block.id
                task = task_map[task_id]
                if task.epic_id != block.epic_id:
                    raise ValueError(f"{block.id} and {task_id} belong to different epics")
                tasks.append(task)
            expected_points = _exact_sum(task.story_points for task in tasks)
            expected_hours = _exact_sum(task.hours for task in tasks)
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


class JiraPlanReference(PlanningModel):
    version_id: UUID
    content_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class JiraRegister(PlanningModel):
    plan: JiraPlan
    plan_reference: JiraPlanReference | None = None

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


# Documents for service businesses (OD-7). None of these models has a price, fee or rate field: pricing stays with the
# pricing method, the quote and the story-point engine.


class CatalogService(PlanningModel):
    name: NonEmptyStr
    description: NonEmptyStr
    category: NonEmptyStr = NOT_PROVIDED
    inclusions: list[NonEmptyStr] = []
    exclusions: list[NonEmptyStr] = []
    coverage: NonEmptyStr = NOT_PROVIDED
    unit: NonEmptyStr = NOT_PROVIDED
    tier: NonEmptyStr = NOT_PROVIDED
    evidence: EvidenceBasis | None = None


class ServiceCatalog(PlanningModel):
    services: list[CatalogService] = Field(min_length=1)
    assumptions: list[Assumption] = []
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def service_names_are_unique(self):
        _unique_values((service.name for service in self.services), "service")
        return self


class PriorityLevel(PlanningModel):
    level: NonEmptyStr
    name: NonEmptyStr = NOT_PROVIDED
    definition: NonEmptyStr
    examples: list[NonEmptyStr] = []
    response_target: NonEmptyStr = NOT_PROVIDED
    resolution_target: NonEmptyStr = NOT_PROVIDED
    update_frequency: NonEmptyStr = NOT_PROVIDED


class AvailabilityTarget(PlanningModel):
    service: NonEmptyStr
    target: NonEmptyStr = NOT_PROVIDED
    measurement_window: NonEmptyStr = NOT_PROVIDED


class EscalationStep(PlanningModel):
    step: int = Field(ge=1)
    contact_role: NonEmptyStr
    trigger: NonEmptyStr = NOT_PROVIDED


class ServiceLevelMatrix(PlanningModel):
    priorities: list[PriorityLevel] = Field(min_length=1)
    availability_targets: list[AvailabilityTarget] = []
    coverage_hours: NonEmptyStr = NOT_PROVIDED
    escalation_path: list[EscalationStep] = []
    measurement_and_reporting: NonEmptyStr = NOT_PROVIDED
    service_credits: NonEmptyStr = NOT_PROVIDED
    exclusions: list[NonEmptyStr] = []
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def priority_levels_are_unique(self):
        _unique_values((priority.level for priority in self.priorities), "priority level")
        return self


class CreativeBrief(PlanningModel):
    objective: NonEmptyStr = NOT_PROVIDED
    background: NonEmptyStr = NOT_PROVIDED
    audience: list[NonEmptyStr] = []
    key_message: NonEmptyStr = NOT_PROVIDED
    supporting_points: list[NonEmptyStr] = []
    tone_and_voice: NonEmptyStr = NOT_PROVIDED
    deliverables: list[NonEmptyStr] = []
    mandatories: list[NonEmptyStr] = []
    success_measures: list[SuccessMeasure] = []
    timeline: NonEmptyStr = NOT_PROVIDED
    sources: list[SourceRef] = []


class ScopeItem(PlanningModel):
    category: NonEmptyStr
    description: NonEmptyStr
    quantity: NonEmptyStr = NOT_PROVIDED


class AssessmentScope(PlanningModel):
    objectives: list[NonEmptyStr] = []
    assessment_types: list[NonEmptyStr] = []
    in_scope: list[ScopeItem] = []
    out_of_scope: list[NonEmptyStr] = []
    methods: list[NonEmptyStr] = []
    rules_of_engagement: list[NonEmptyStr] = []
    access_requirements: list[NonEmptyStr] = []
    schedule: NonEmptyStr = NOT_PROVIDED
    deliverables: list[NonEmptyStr] = []
    assumptions: list[Assumption] = []
    sources: list[SourceRef] = []


class RaciRole(PlanningModel):
    name: NonEmptyStr
    party: NonEmptyStr = NOT_PROVIDED
    description: NonEmptyStr = NOT_PROVIDED


class RaciActivity(PlanningModel):
    activity: NonEmptyStr
    responsible: list[NonEmptyStr] = Field(min_length=1)
    accountable: NonEmptyStr
    consulted: list[NonEmptyStr] = []
    informed: list[NonEmptyStr] = []


class RaciMatrix(PlanningModel):
    roles: list[RaciRole] = Field(min_length=1)
    activities: list[RaciActivity] = Field(min_length=1)
    notes: list[NonEmptyStr] = []
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def activities_name_known_roles(self):
        names = _unique_values((role.name for role in self.roles), "role")
        for activity in self.activities:
            named = [*activity.responsible, activity.accountable, *activity.consulted, *activity.informed]
            unknown = sorted(set(named) - names)
            if unknown:
                raise ValueError(f"{activity.activity!r} names unknown roles: {unknown}; responsible, accountable, "
                                 "consulted and informed must be names of items in roles")
        return self


class DeliveryPhase(PlanningModel):
    id: NonEmptyStr
    name: NonEmptyStr
    objectives: list[NonEmptyStr] = []
    activities: list[NonEmptyStr] = Field(min_length=1)
    deliverables: list[NonEmptyStr] = []
    exit_criteria: list[NonEmptyStr] = []
    duration: NonEmptyStr = NOT_PROVIDED
    depends_on: list[NonEmptyStr] = []


class DeliveryPlan(PlanningModel):
    phases: list[DeliveryPhase] = Field(min_length=1)
    dependencies: list[NonEmptyStr] = []
    acceptance_approach: NonEmptyStr = NOT_PROVIDED
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def phase_dependencies_are_consistent(self):
        ids = _unique_values((phase.id for phase in self.phases), "delivery phase")
        for phase in self.phases:
            if phase.id in phase.depends_on:
                raise ValueError(f"{phase.id} cannot depend on itself")
            unknown = sorted(set(phase.depends_on) - ids)
            if unknown:
                raise ValueError(f"{phase.id} depends on unknown phases: {unknown}; depends_on must be ids of other "
                                 "items in phases")
        _reject_cycles({phase.id: phase.depends_on for phase in self.phases}, "delivery phase")
        return self


class GovernanceMeeting(PlanningModel):
    name: NonEmptyStr
    cadence: NonEmptyStr = NOT_PROVIDED
    attendees: list[NonEmptyStr] = []
    purpose: NonEmptyStr = NOT_PROVIDED


class GovernanceReport(PlanningModel):
    name: NonEmptyStr
    frequency: NonEmptyStr = NOT_PROVIDED
    audience: NonEmptyStr = NOT_PROVIDED
    contents: list[NonEmptyStr] = []


class GovernancePlan(PlanningModel):
    meetings: list[GovernanceMeeting] = []
    reports: list[GovernanceReport] = []
    success_measures: list[SuccessMeasure] = []
    escalation_path: list[NonEmptyStr] = []
    change_management: NonEmptyStr = NOT_PROVIDED
    exit_and_handover: NonEmptyStr = NOT_PROVIDED
    sources: list[SourceRef] = []


class SeverityLevel(PlanningModel):
    level: NonEmptyStr
    definition: NonEmptyStr
    examples: list[NonEmptyStr] = []
    acknowledge_target: NonEmptyStr = NOT_PROVIDED
    notify_client_target: NonEmptyStr = NOT_PROVIDED


class ResponsePhase(PlanningModel):
    name: NonEmptyStr
    activities: list[NonEmptyStr] = Field(min_length=1)
    owner: NonEmptyStr = NOT_PROVIDED


class IncidentNotification(PlanningModel):
    audience: NonEmptyStr
    trigger: NonEmptyStr = NOT_PROVIDED
    timing: NonEmptyStr = NOT_PROVIDED
    channel: NonEmptyStr = NOT_PROVIDED


class IncidentPlaybook(PlanningModel):
    scenario: NonEmptyStr
    triggers: list[NonEmptyStr] = []
    steps: list[NonEmptyStr] = Field(min_length=1)
    escalation: NonEmptyStr = NOT_PROVIDED


class IncidentResponseOutline(PlanningModel):
    severity_levels: list[SeverityLevel] = Field(min_length=1)
    phases: list[ResponsePhase] = Field(min_length=1)
    roles: list[Actor] = []
    notifications: list[IncidentNotification] = []
    playbooks: list[IncidentPlaybook] = []
    evidence_and_retention: NonEmptyStr = NOT_PROVIDED
    post_incident_review: NonEmptyStr = NOT_PROVIDED
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def severity_levels_are_unique(self):
        _unique_values((level.level for level in self.severity_levels), "severity level")
        return self


class ControlMapping(PlanningModel):
    framework: NonEmptyStr
    control_id: NonEmptyStr = NOT_PROVIDED
    control_name: NonEmptyStr = NOT_PROVIDED
    how_addressed: NonEmptyStr
    responsibility: NonEmptyStr = NOT_PROVIDED
    evidence_artifact: NonEmptyStr = NOT_PROVIDED


class ComplianceMapping(PlanningModel):
    frameworks: list[NonEmptyStr] = Field(min_length=1)
    controls: list[ControlMapping] = Field(min_length=1)
    gaps: list[NonEmptyStr] = []
    assumptions: list[Assumption] = []
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def controls_name_listed_frameworks(self):
        frameworks = _unique_values(self.frameworks, "framework")
        for control in self.controls:
            if control.framework not in frameworks:
                raise ValueError(f"control {control.control_id} framework {control.framework!r} is not one of "
                                 "frameworks; a control's framework must be exactly one of frameworks")
        return self


class RiskItem(PlanningModel):
    id: NonEmptyStr
    description: NonEmptyStr
    likelihood: NonEmptyStr = NOT_PROVIDED
    impact: NonEmptyStr = NOT_PROVIDED
    mitigation: NonEmptyStr = NOT_PROVIDED
    owner: NonEmptyStr = NOT_PROVIDED
    trigger: NonEmptyStr = NOT_PROVIDED


class RiskRegister(PlanningModel):
    risks: list[RiskItem] = Field(min_length=1)
    sources: list[SourceRef] = []

    @model_validator(mode="after")
    def risk_ids_are_unique(self):
        _unique_values((risk.id for risk in self.risks), "risk")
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
    "creative_brief": CreativeBrief,
    "service_catalog": ServiceCatalog,
    "assessment_scope": AssessmentScope,
    "service_levels": ServiceLevelMatrix,
    "raci": RaciMatrix,
    "delivery_plan": DeliveryPlan,
    "governance": GovernancePlan,
    "incident_response": IncidentResponseOutline,
    "compliance_mapping": ComplianceMapping,
    "risk_register": RiskRegister,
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


def _foreign_key_targets(key: EntityKey) -> list[str]:
    if isinstance(key.references, str):
        return [key.references]
    return list(key.references or [])


def _validate_attribute_reference(entities: dict[str, DatabaseEntity], reference: str) -> None:
    entity_name, separator, attribute_name = reference.partition(".")
    if not separator or entity_name not in entities or attribute_name not in {
        attribute.name for attribute in entities[entity_name].attributes
    }:
        raise ValueError(f"unknown database attribute reference {reference}; a reference is written Entity.attribute and must name an entity in entities and one of its attributes")


def _validate_relationship_end(
    entities: dict[str, DatabaseEntity], entity_name: str, attributes: list[str]
) -> None:
    if entity_name not in entities:
        raise ValueError(f"unknown database entity {entity_name}; it must be the exact name of an item in entities")
    known = {attribute.name for attribute in entities[entity_name].attributes}
    unknown = set(attributes) - known
    if unknown:
        raise ValueError(f"{entity_name} references unknown attributes: {sorted(unknown)}; attributes must be names of attributes of that entity")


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


OPENAPI_COMPONENT_KINDS = {
    "schemas": "schema",
    "responses": "response",
    "parameters": "parameter",
    "examples": "example",
    "requestBodies": "requestBody",
    "headers": "header",
    "securitySchemes": "securityScheme",
    "links": "link",
    "callbacks": "callback",
}
OPENAPI_REFERENCE_TYPES = {
    "schema": dict[str, Any],
    "response": OpenApiResponse,
    "parameter": OpenApiParameter,
    "example": OpenApiExample,
    "requestBody": OpenApiRequestBody,
    "header": OpenApiHeader,
    "securityScheme": OpenApiSecurityScheme,
    "link": OpenApiLink,
    "callback": dict[str, OpenApiPathItem | OpenApiReference],
    "pathItem": OpenApiPathItem,
}
SCHEMA_PAYLOAD_KEYS = frozenset({"example", "examples", "default", "enum", "const"})
SCHEMA_PROPERTY_MAPS = frozenset({"properties", "patternProperties", "dependentSchemas", "$defs", "definitions"})


def _openapi_operation_ids(document: dict[str, Any]):
    for path_item in document.get("paths", {}).values():
        yield from _openapi_path_item_operation_ids(path_item)
    for callback in document.get("components", {}).get("callbacks", {}).values():
        if not isinstance(callback, dict) or "$ref" in callback:
            continue
        for path_item in callback.values():
            yield from _openapi_path_item_operation_ids(path_item)


def _openapi_path_item_operation_ids(path_item: dict[str, Any]):
    if not isinstance(path_item, dict) or "$ref" in path_item:
        return
    for method in OPENAPI_METHODS:
        operation = path_item.get(method)
        if operation is None:
            continue
        yield operation["operationId"]
        for callback in operation.get("callbacks", {}).values():
            if not isinstance(callback, dict) or "$ref" in callback:
                continue
            for nested_path_item in callback.values():
                yield from _openapi_path_item_operation_ids(nested_path_item)


def _openapi_references(document: dict[str, Any]):
    for component_name, expected_kind in OPENAPI_COMPONENT_KINDS.items():
        for value in document.get("components", {}).get(component_name, {}).values():
            yield from _openapi_object_references(value, expected_kind)
    for path_item in document.get("paths", {}).values():
        yield from _openapi_path_item_references(path_item)


def _openapi_object_references(value: Any, expected_kind: str):
    if expected_kind == "schema":
        yield from _openapi_schema_references(value)
        return
    if not isinstance(value, dict):
        return
    if "$ref" in value:
        yield _openapi_reference_value(value), expected_kind
        return
    if expected_kind in {"response", "parameter", "header", "requestBody"}:
        if expected_kind == "response":
            for header in value.get("headers", {}).values():
                yield from _openapi_object_references(header, "header")
            for link in value.get("links", {}).values():
                yield from _openapi_object_references(link, "link")
        for media_type in value.get("content", {}).values():
            yield from _openapi_media_type_references(media_type)
        if expected_kind in {"parameter", "header"}:
            yield from _openapi_parameter_references(value)
    elif expected_kind == "callback":
        for path_item in value.values():
            yield from _openapi_object_references(path_item, "pathItem")
    elif expected_kind == "pathItem":
        yield from _openapi_path_item_references(value)


def _openapi_path_item_references(path_item: dict[str, Any]):
    if "$ref" in path_item:
        yield _openapi_reference_value(path_item), "pathItem"
        return
    for parameter in path_item.get("parameters", []):
        yield from _openapi_object_references(parameter, "parameter")
    for method in OPENAPI_METHODS:
        operation = path_item.get(method)
        if operation is None:
            continue
        for response in operation.get("responses", {}).values():
            yield from _openapi_object_references(response, "response")
        for parameter in operation.get("parameters", []):
            yield from _openapi_object_references(parameter, "parameter")
        if operation.get("requestBody") is not None:
            yield from _openapi_object_references(operation["requestBody"], "requestBody")
        for callback in operation.get("callbacks", {}).values():
            yield from _openapi_object_references(callback, "callback")


def _openapi_parameter_references(parameter: dict[str, Any]):
    if parameter.get("schema") is not None:
        yield from _openapi_object_references(parameter["schema"], "schema")
    for example in parameter.get("examples", {}).values():
        yield from _openapi_object_references(example, "example")


def _openapi_media_type_references(media_type: dict[str, Any]):
    if media_type.get("schema") is not None:
        yield from _openapi_object_references(media_type["schema"], "schema")
    for example in media_type.get("examples", {}).values():
        yield from _openapi_object_references(example, "example")
    for encoding in media_type.get("encoding", {}).values():
        for header in encoding.get("headers", {}).values():
            yield from _openapi_object_references(header, "header")


def _openapi_schema_references(value: Any):
    if isinstance(value, list):
        for item in value:
            yield from _openapi_schema_references(item)
        return
    if not isinstance(value, dict):
        return
    for key, item in value.items():
        if key in SCHEMA_PAYLOAD_KEYS:
            continue
        if key == "$ref":
            yield _openapi_reference_value(value), "schema"
        elif key in SCHEMA_PROPERTY_MAPS and isinstance(item, dict):
            for schema in item.values():
                yield from _openapi_schema_references(schema)
        else:
            yield from _openapi_schema_references(item)


def _openapi_reference_value(value: dict[str, Any]) -> str:
    reference = value.get("$ref")
    if not isinstance(reference, str) or not reference.startswith("#/"):
        raise ValueError(f"only local OpenAPI references are allowed: {reference}")
    return reference


def _validate_openapi_reference(document: dict[str, Any], reference: str, expected_kind: str) -> None:
    seen: set[str] = set()
    target = document
    while True:
        _validate_reference_component_kind(reference, expected_kind)
        if reference in seen:
            raise ValueError(f"OpenAPI reference cycle includes {reference}")
        seen.add(reference)
        target = _resolve_local_reference(document, reference)
        if isinstance(target, dict) and "$ref" in target:
            reference = _openapi_reference_value(target)
            continue
        break
    try:
        TypeAdapter(OPENAPI_REFERENCE_TYPES[expected_kind]).validate_python(target)
    except ValueError as exc:
        raise ValueError(f"{reference} does not resolve to an OpenAPI {expected_kind} object") from exc


def _validate_reference_component_kind(reference: str, expected_kind: str) -> None:
    parts = reference[2:].split("/")
    if len(parts) >= 2 and parts[0] == "components":
        actual_kind = OPENAPI_COMPONENT_KINDS.get(parts[1])
        if actual_kind != expected_kind:
            raise ValueError(
                f"{reference} resolves to component kind {parts[1]}, expected OpenAPI {expected_kind} object"
            )


def _resolve_local_reference(document: dict[str, Any], reference: str) -> Any:
    current: Any = document
    for raw_part in reference[2:].split("/"):
        if not re.fullmatch(r"(?:[^~]|~[01])*", raw_part):
            raise ValueError(f"invalid JSON Pointer escape in {reference}")
        part = raw_part.replace("~1", "/").replace("~0", "~")
        try:
            if isinstance(current, list):
                if not re.fullmatch(r"0|[1-9][0-9]*", part):
                    raise ValueError(f"invalid JSON Pointer array index {part} in {reference}")
                current = current[int(part)]
            elif isinstance(current, dict):
                current = current[part]
            else:
                raise TypeError
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError(f"unresolved OpenAPI reference {reference}; a $ref must point to an object that exists in this document (for example under components)") from exc
    return current


BrdDocument = BusinessRequirementsDocument
FrdDocument = FunctionalRequirementsDocument
NfrDocument = NonfunctionalRequirementsDocument
UxDocument = UserExperienceDocument
OpenApiDocument = OpenApiSpecification
DatabaseDocument = DatabaseSpecification
