# backend/app/services/engine_runs/schemas.py
"""What a caller sends to an engine run. The judgment inputs (requirements, three identification runs,
classifications, maturity) come from an agent over MCP in WS3a; the numbers come only from the engines."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, TypeAdapter, field_validator, model_serializer, model_validator

from app.estimation.ai.schemas import AiScenarioInput
from app.estimation.compute.budget import exact_product, exact_sum
from app.estimation.compute.schemas import ComputeBudget
from app.estimation.engine.schemas import FunctionList, ItemClassification, Requirement
from app.estimation.methods.packages import CostInputs, Exclusion, LaborCostBasis, Role, WorkPackageInput
from app.estimation.methods.plain import FIGURES, Strict as _Strict, plain_text as _plain_text  # noqa: F401  (re-exported)
from app.estimation.risk.schemas import RiskModelInput
from app.services.planning_documents.schemas import AcceptanceCriterion, EvidenceBasis


class RequirementInput(_Strict):
    requirement: Requirement
    title: str = Field(min_length=1, max_length=500)
    depends_on: list[str] = []


class AdoptRun(_Strict):
    run: Literal[1, 2, 3]
    reason: str = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("adopting a single run needs a written reason")
        return value.strip()


class Maturity(_Strict):
    state: Literal["ic", "apd", "rc", "rc_on_signature", "uid"]
    evidence: str = Field(min_length=1)
    sources: list[str] = []


Activity = Literal["plan", "specify", "design", "build", "test", "implement"]
def _distinct(value, what: str):
    if isinstance(value, list):
        if not value:
            raise ValueError(f"{what} must not be empty")
        if len(set(value)) != len(value):
            raise ValueError(f"{what} repeats an entry")
    return value


class PlanLineInput(_Strict):
    """Named R-ids or "rest" x a list of activities or "all" (WS6 milestone plan)."""

    r_ids: list[str] | Literal["rest"]
    activities: list[Activity] | Literal["all"]

    @field_validator("r_ids")
    @classmethod
    def named(cls, value):
        return _distinct(value, "r_ids")

    @field_validator("activities")
    @classmethod
    def distinct_activities(cls, value):
        return _distinct(value, "activities")


class PlanMilestoneInput(_Strict):
    label: str | None = None
    note: str | None = None
    lines: list[PlanLineInput] = Field(min_length=1)

    @field_validator("label")
    @classmethod
    def label_text(cls, value):
        return _plain_text(value, 80, "label")

    @field_validator("note")
    @classmethod
    def note_text(cls, value):
        return _plain_text(value, 300, "note")


class PlanRuleInput(_Strict):
    rule: Literal[True]
    activities: list[Activity] | Literal["all"]

    @field_validator("activities")
    @classmethod
    def distinct_activities(cls, value):
        return _distinct(value, "activities")


class EstimateSettings(_Strict):
    development_type: Literal["new_development", "enhancement"] = "new_development"
    activities_excluded: list[str] = []
    include_optional: list[str] = []
    strike: list[str] = []
    milestone_plan: list[PlanMilestoneInput | PlanRuleInput] | None = None
    lane: Literal["software_implementation", "modernization_integration"] = "software_implementation"

    @field_validator("milestone_plan")
    @classmethod
    def one_rule(cls, value):
        if value is not None:
            if not value:
                raise ValueError("milestone_plan needs at least one entry")
            if sum(isinstance(entry, PlanRuleInput) for entry in value) > 1:
                raise ValueError("milestone_plan allows at most one rule entry")
        return value


class CapacitySettings(_Strict):
    start_date: date
    paces: list[Decimal] = Field(default_factory=lambda: [Decimal("30")], min_length=1)
    resources_min: int = Field(default=1, ge=1, le=10)
    resources_max: int = Field(default=6, ge=1, le=10)
    commitment: Literal["term", "none"] = "term"
    payment_terms: Literal["standard", "prepaid", "net30", "net45", "net60"] = "standard"
    holidays: list[date] = []
    target_date: date | None = None
    role_availability: dict[Role, Decimal] | None = None  # hours per week

    @field_validator("role_availability")
    @classmethod
    def positive_availability(cls, value):
        if value is not None and any(hours <= 0 for hours in value.values()):
            raise ValueError("every role availability must be greater than 0 hours per week")
        return value

    @field_validator("paces")
    @classmethod
    def positive_paces(cls, value: list[Decimal]) -> list[Decimal]:
        if any(pace <= 0 for pace in value):
            raise ValueError("every pace must be greater than 0")
        return value

    @model_validator(mode="after")
    def ordered_range(self) -> "CapacitySettings":
        if self.resources_min > self.resources_max:
            raise ValueError("resources_min must not exceed resources_max")
        return self


class Commercial(_Strict):
    """Stamped by the service from the proposal and the company profile at run time (never trusted from the caller)."""

    upwork_safe: bool = False
    upwork_fee_percent: Decimal = Decimal("10")
    rate_floor: Decimal = Decimal("175")
    advance_percent: Decimal = Decimal("20")
    # The rate Updraft approved for this job (the proposal's billing_rate_override). When set, every priced row is
    # hours x this rate and nothing else. Left out of the stored inputs when unset, so runs without one hash as before.
    approved_rate: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_serializer(mode="wrap")
    def _omit_unset_rate(self, handler):
        data = handler(self)
        if data.get("approved_rate") is None:
            data.pop("approved_rate", None)
        return data


class QuotePolicy(_Strict):
    version: Literal["quote.v1"] = "quote.v1"
    percentile: Literal[50, 70, 80] = 70


class OwnMethod(_Strict):
    """The firm's own story point method this run was made with. Its hours a point stand on the tasks and its hours a week in
    `capacity.paces`; its allowance is added to the expected hours in place of the run's own."""

    key: str = Field(min_length=1, max_length=60)
    name: str = Field(min_length=1, max_length=200)
    version: int = Field(default=1, ge=1)
    allowance_percent: Decimal = Field(ge=0, le=200, allow_inf_nan=False)

    @classmethod
    def of(cls, method) -> "OwnMethod":
        percent = Decimal(format(method.allowance_percent.normalize(), "f"))
        return cls(key=method.key, name=method.name, version=method.version, allowance_percent=percent)


ONE_PERSON = 40  # hours a week


def own_capacity(method=None) -> CapacitySettings:
    """The capacity of a plan's run from today: the engine's own, or the hours a week of the firm's method (`method`). More
    hours than one person works are the whole team's, so no other team sizes are offered beside them."""
    if method is None:
        return CapacitySettings(start_date=date.today())
    pace = Decimal(format(method.hours_per_week.normalize(), "f"))
    return CapacitySettings(start_date=date.today(), paces=[pace], **({"resources_max": 1} if pace > ONE_PERSON else {}))


DriverKind = Literal[
    "no_ai", "ai_effect", "sfp_size_multiplier", "pdr_multiplier", "package_hours_multiplier",
    "risk_probability", "risk_impact_multiplier", "role_availability", "package_wait_weeks",
]


class NoAiDriver(_Strict):
    kind: Literal["no_ai"] = "no_ai"


class AiEffectDriver(_Strict):
    kind: Literal["ai_effect"] = "ai_effect"
    assumption_id: str = Field(min_length=1, max_length=120)
    parameter_type: Literal["throughput_multiplier", "time_ratio"]
    effect: Decimal = Field(allow_inf_nan=False)


class SfpSizeMultiplierDriver(_Strict):
    kind: Literal["sfp_size_multiplier"] = "sfp_size_multiplier"
    multiplier: Decimal = Field(allow_inf_nan=False)


class PdrMultiplierDriver(_Strict):
    kind: Literal["pdr_multiplier"] = "pdr_multiplier"
    multiplier: Decimal = Field(allow_inf_nan=False)


class PackageHoursMultiplierDriver(_Strict):
    kind: Literal["package_hours_multiplier"] = "package_hours_multiplier"
    package_id: str = Field(pattern=r"^WP-\d{3,}$")
    multiplier: Decimal = Field(allow_inf_nan=False)


class RiskProbabilityDriver(_Strict):
    kind: Literal["risk_probability"] = "risk_probability"
    risk_id: str = Field(min_length=1, max_length=120)
    probability: Decimal = Field(allow_inf_nan=False)


class RiskImpactMultiplierDriver(_Strict):
    kind: Literal["risk_impact_multiplier"] = "risk_impact_multiplier"
    risk_id: str = Field(min_length=1, max_length=120)
    multiplier: Decimal = Field(allow_inf_nan=False)


class RoleAvailabilityDriver(_Strict):
    kind: Literal["role_availability"] = "role_availability"
    role: Role
    hours_per_week: Decimal = Field(allow_inf_nan=False)


class PackageWaitWeeksDriver(_Strict):
    kind: Literal["package_wait_weeks"] = "package_wait_weeks"
    package_id: str = Field(pattern=r"^WP-\d{3,}$")
    wait_weeks: Decimal = Field(allow_inf_nan=False)


ComparisonDriver = Annotated[
    NoAiDriver | AiEffectDriver | SfpSizeMultiplierDriver | PdrMultiplierDriver | PackageHoursMultiplierDriver
    | RiskProbabilityDriver | RiskImpactMultiplierDriver | RoleAvailabilityDriver | PackageWaitWeeksDriver,
    Field(discriminator="kind"),
]
_DRIVER = TypeAdapter(ComparisonDriver)


class ScenarioInput(_Strict):
    """Service-stamped comparison lineage and its complete replay override, never caller-controlled metadata."""

    base_run_id: UUID
    comparison_id: UUID
    driver: DriverKind
    parameters: dict[str, str] = {}
    preserve_legacy_ai: bool = Field(default=False, exclude_if=lambda value: not value)

    def driver_data(self) -> ComparisonDriver:
        return _DRIVER.validate_python({"kind": self.driver, **self.parameters})


class StoryPointTaskInput(_Strict):
    id: str = Field(min_length=1)
    requirement_ids: list[str] = []
    title: str = Field(min_length=1)
    primary_role: Role
    coverage_key: str = Field(min_length=1)
    story_points: Decimal = Field(gt=0, allow_inf_nan=False)
    hours_per_story_point: Decimal = Field(gt=0, allow_inf_nan=False)
    hours: Decimal = Field(gt=0, allow_inf_nan=False)
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)
    dependencies: list[str] = []
    evidence_basis: EvidenceBasis

    @model_validator(mode="after")
    def exact_rate_and_evidence(self) -> "StoryPointTaskInput":
        if self.evidence_basis.status == "not_provided":
            raise ValueError(f"{self.id} requires evidence for hours_per_story_point")
        if self.hours != exact_product(self.story_points, self.hours_per_story_point):
            raise ValueError(f"{self.id} hours must equal story_points x hours_per_story_point")
        return self


class StoryPointDeliveryBlockInput(_Strict):
    id: str = Field(min_length=1)
    package_id: str = Field(pattern=r"^WP-\d{3,}$")
    title: str = Field(min_length=1)
    epic_id: str = Field(min_length=1)
    primary_role: Role
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)
    dependencies: list[str] = []
    story_points: Decimal = Field(gt=0, allow_inf_nan=False)
    hours: Decimal = Field(gt=0, allow_inf_nan=False)
    tasks: list[StoryPointTaskInput] = Field(min_length=1)

    @model_validator(mode="after")
    def exact_totals(self) -> "StoryPointDeliveryBlockInput":
        task_ids = [task.id for task in self.tasks]
        if len(set(task_ids)) != len(task_ids):
            raise ValueError(f"{self.id} repeats a Jira task")
        if self.story_points != exact_sum(task.story_points for task in self.tasks) \
                or self.hours != exact_sum(task.hours for task in self.tasks):
            raise ValueError(f"{self.id} story-point and hour totals must equal its task totals")
        return self


class EngineRunInput(_Strict):
    requirements: list[RequirementInput] = Field(min_length=1)
    runs: list[FunctionList] = []
    classifications: list[list[ItemClassification]] = []
    adopt: Literal["majority"] | AdoptRun = "majority"
    maturity: Maturity
    estimate: EstimateSettings = EstimateSettings()
    capacity: CapacitySettings
    commercial: Commercial = Commercial()
    baseline_id: UUID | None = None
    packages: list[WorkPackageInput] | None = Field(default=None, min_length=1)
    exclusions: list[Exclusion] = []
    costs: CostInputs | None = None
    labor_cost: LaborCostBasis | None = None  # stamped by the service
    ai: AiScenarioInput | None = Field(default=None, exclude_if=lambda value: value is None)
    risk_model: RiskModelInput | None = Field(default=None, exclude_if=lambda value: value is None)
    compute: list[ComputeBudget] = Field(default_factory=list, exclude_if=lambda value: not value)
    quote_policy: QuotePolicy | None = Field(default=None, exclude_if=lambda value: value is None)
    scenario: ScenarioInput | None = Field(default=None, exclude_if=lambda value: value is None)
    bidding_methodology: Literal["story_points"] | None = Field(default=None, exclude_if=lambda value: value is None)
    own_method: OwnMethod | None = Field(default=None, exclude_if=lambda value: value is None)
    delivery_block_cap_hours: Decimal | None = Field(
        default=None, gt=0, allow_inf_nan=False, exclude_if=lambda value: value is None
    )
    delivery_blocks: list[StoryPointDeliveryBlockInput] | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def work_packages(self) -> "EngineRunInput":
        if self.packages is None:
            if self.exclusions or self.costs is not None:
                raise ValueError("exclusions and costs need work packages")
            if self.capacity.role_availability is not None:
                raise ValueError("capacity.role_availability needs work packages")
            if self.estimate.lane != EstimateSettings.model_fields["lane"].default:
                raise ValueError("estimate.lane needs work packages")
            if self.ai is not None or self.risk_model is not None or self.compute \
                    or self.quote_policy is not None or self.scenario is not None:
                raise ValueError("ai, risk_model, compute, quote_policy and scenario require work packages")
            return self
        if self.estimate.milestone_plan is not None:
            raise ValueError("estimate.milestone_plan is not supported with work packages yet")
        r_ids = {item.requirement.r_id for item in self.requirements}
        ids = [package.package_id for package in self.packages]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate package ids: {', '.join(duplicates)}")
        if sum(package.method == "sfp_parametric" for package in self.packages) > 1:
            raise ValueError("at most one sfp_parametric package is allowed per run")
        for package in self.packages:
            unknown = [r for r in package.r_ids if r not in r_ids]
            if unknown:
                raise ValueError(f"{package.package_id} names unknown requirements: {', '.join(unknown)}")
            missing = [d for d in package.depends_on if d not in r_ids and d not in ids]
            if missing:
                raise ValueError(f"{package.package_id} depends_on names unknown ids: {', '.join(missing)}")
        for exclusion in self.exclusions:
            unknown = [r for r in exclusion.r_ids if r not in r_ids]
            if unknown:
                raise ValueError(f"exclusion {exclusion.coverage_key} names unknown requirements: {', '.join(unknown)}")
        self._validate_phase3(set(ids))
        return self

    def _validate_phase3(self, package_ids: set[str]) -> None:
        packages = {package.package_id: package for package in self.packages or []}
        if self.risk_model is not None:
            uncertainty_ids = {entry.package_id for entry in self.risk_model.packages}
            missing = sorted(package_ids - uncertainty_ids)
            unknown = sorted(uncertainty_ids - package_ids)
            if missing:
                raise ValueError(f"missing package uncertainty: {', '.join(missing)}")
            if unknown:
                raise ValueError(f"unknown package uncertainty: {', '.join(unknown)}")
        purposes = [budget.purpose for budget in self.compute]
        if len(set(purposes)) != len(purposes):
            raise ValueError("duplicate compute purpose")
        usage_ids = [entry.usage_id for budget in self.compute for entry in budget.usage]
        if len(set(usage_ids)) != len(usage_ids):
            raise ValueError("duplicate compute usage")
        if self.ai is None:
            return
        for application in self.ai.applications:
            for target in application.targets:
                if target.package_id not in packages:
                    raise ValueError(f"unknown AI target package: {target.package_id}")
                package = packages[target.package_id]
                if package.method not in ("sfp_parametric", "bottom_up"):
                    raise ValueError("AI targeting requires sfp_parametric or bottom_up package decomposition")
                if package.method == "sfp_parametric":
                    if target.coverage_key not in ("functional.specify", "functional.design", "functional.build"):
                        raise ValueError("SFP AI coverage_key must be functional.specify, functional.design or functional.build")
                    if target.r_id is None:
                        raise ValueError("SFP AI target requires r_id")
                    if target.r_id not in package.r_ids:
                        raise ValueError(f"SFP AI target names unknown requirement: {target.r_id}")
                else:
                    if target.r_id is not None:
                        raise ValueError("non-SFP AI target takes no r_id")
                    if target.coverage_key not in {line.coverage_key for line in package.lines}:
                        raise ValueError(f"AI target coverage_key has no bottom_up line in {package.package_id}: {target.coverage_key}")
            for disposition in application.oversight:
                if disposition.package_id is None:
                    continue
                if disposition.package_id not in packages:
                    raise ValueError(f"unknown oversight package: {disposition.package_id}")
                package = packages[disposition.package_id]
                if package.package_class != "ai_oversight" or disposition.key not in package.covers:
                    raise ValueError(f"{disposition.package_id} does not cover {disposition.key}")

    @model_validator(mode="after")
    def unique_requirements(self) -> "EngineRunInput":
        ids = [item.requirement.r_id for item in self.requirements]
        duplicates = sorted({r for r in ids if ids.count(r) > 1})
        if duplicates:
            raise ValueError(f"duplicate requirement ids: {', '.join(duplicates)}")
        return self

    @model_validator(mode="after")
    def identification_and_story_points(self) -> "EngineRunInput":
        if self.own_method is not None and (self.bidding_methodology != "story_points" or self.risk_model is not None):
            raise ValueError("own_method needs bidding_methodology=story_points and no risk_model")
        if self.bidding_methodology != "story_points":
            if len(self.runs) != 3 or len(self.classifications) != 3:
                raise ValueError("non-story-point runs require exactly three identification runs and classifications")
            if self.delivery_blocks is not None:
                raise ValueError("delivery_blocks require bidding_methodology=story_points")
            return self
        if self.runs or self.classifications or self.adopt != "majority":
            raise ValueError("story-point runs take empty SFP identification inputs and no adoption override")
        if not self.packages or not self.delivery_blocks:
            raise ValueError("story-point runs require bottom-up packages and delivery blocks")
        if any(package.method == "sfp_parametric" for package in self.packages):
            raise ValueError("story-point runs cannot be mixed with SFP packages")
        if any(package.method != "bottom_up" for package in self.packages):
            raise ValueError("story-point runs use only bottom_up packages")

        packages = {package.package_id: package for package in self.packages}
        blocks = {block.id: block for block in self.delivery_blocks}
        if len(blocks) != len(self.delivery_blocks):
            raise ValueError("duplicate delivery block ids")
        block_package_ids = [block.package_id for block in self.delivery_blocks]
        if len(set(block_package_ids)) != len(block_package_ids):
            raise ValueError("duplicate delivery block package ids")
        if len(packages) != len(self.delivery_blocks) or set(packages) != set(block_package_ids):
            raise ValueError("every story-point delivery block must have exactly one bottom-up package")
        task_map = {task.id: task for block in self.delivery_blocks for task in block.tasks}
        if len(task_map) != sum(len(block.tasks) for block in self.delivery_blocks):
            raise ValueError("a Jira task cannot appear in more than one delivery block")
        task_blocks = {task.id: block.id for block in self.delivery_blocks for task in block.tasks}
        for task in task_map.values():
            unknown = set(task.dependencies) - task_map.keys()
            if unknown or task.id in task.dependencies:
                raise ValueError(f"{task.id} has invalid Jira dependencies: {sorted(unknown)}")
        derived_dependencies = {block.id: [] for block in self.delivery_blocks}
        for block in self.delivery_blocks:
            for task in block.tasks:
                for dependency in task.dependencies:
                    source = task_blocks[dependency]
                    if source != block.id and source not in derived_dependencies[block.id]:
                        derived_dependencies[block.id].append(source)

        for block in self.delivery_blocks:
            unknown = set(block.dependencies) - blocks.keys()
            if unknown or block.id in block.dependencies:
                raise ValueError(f"{block.id} has invalid delivery-block dependencies: {sorted(unknown)}")
            expected_dependencies = derived_dependencies[block.id]
            if len(block.dependencies) != len(set(block.dependencies)) \
                    or set(block.dependencies) != set(expected_dependencies):
                raise ValueError(
                    f"{block.id} dependencies do not match task dependencies: "
                    f"expected {expected_dependencies}, got {block.dependencies}"
                )
            if self.delivery_block_cap_hours is not None:
                if block.hours > self.delivery_block_cap_hours:
                    raise ValueError(f"{block.id} exceeds the delivery-block cap; decompose it explicitly")
                oversized = [task.id for task in block.tasks if task.hours > self.delivery_block_cap_hours]
                if oversized:
                    raise ValueError(f"tasks exceed the delivery-block cap; decompose explicitly: {', '.join(oversized)}")
            package = packages[block.package_id]
            requirement_ids = list(dict.fromkeys(r_id for task in block.tasks for r_id in task.requirement_ids))
            if set(package.r_ids) != set(requirement_ids) or len(package.r_ids) != len(requirement_ids):
                raise ValueError(f"{package.package_id} requirements do not match {block.id} tasks")
            if set(package.covers) != {task.coverage_key for task in block.tasks}:
                raise ValueError(f"{package.package_id} coverage does not match {block.id} tasks")
            expected_package_dependencies = {blocks[dependency].package_id for dependency in expected_dependencies}
            if len(package.depends_on) != len(set(package.depends_on)) \
                    or set(package.depends_on) != expected_package_dependencies:
                raise ValueError(f"{package.package_id} dependencies do not match {block.id} task dependencies")
            if len(package.lines) != len(block.tasks):
                raise ValueError(f"{package.package_id} lines do not match {block.id} tasks")
            for task, line in zip(block.tasks, package.lines, strict=True):
                matches = (
                    line.coverage_key == task.coverage_key,
                    line.role == task.primary_role,
                    line.quantity == task.story_points,
                    line.unit == "story_point",
                    line.hours_per_unit == task.hours_per_story_point,
                    line.basis.status == task.evidence_basis.status,
                    line.basis.note == task.evidence_basis.note,
                )
                if not all(matches):
                    raise ValueError(f"{package.package_id} line for {task.id} does not match its reviewed Jira task")

        remaining = set(task_map)
        completed: set[str] = set()
        while remaining:
            ready = [task_id for task_id in remaining if set(task_map[task_id].dependencies) <= completed]
            if not ready:
                raise ValueError("Jira task dependency cycle prevents story-point estimation")
            completed.update(ready)
            remaining.difference_update(ready)

        for requirement in self.requirements:
            r_id = requirement.requirement.r_id
            owners = [block.id for block in self.delivery_blocks
                      if any(r_id in task.requirement_ids for task in block.tasks)]
            if len(owners) != 1:
                raise ValueError(f"requirement {r_id} must have exactly one functional owner; found {owners}")
        return self
