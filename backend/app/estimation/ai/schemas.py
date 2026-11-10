from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.estimation.methods.plain import Strict, plain_text

OVERSIGHT_KEYS = ("ai_oversight.orchestration", "ai_oversight.review", "ai_oversight.rework")


def _text(limit: int, what: str):
    def check(value):
        return plain_text(value, limit, what)
    return check


class AiTarget(Strict):
    package_id: str = Field(pattern=r"^WP-\d{3,}$")
    coverage_key: str = Field(min_length=1, max_length=120)
    r_id: str | None = Field(default=None, pattern=r"^R-\d{3,}$")


class OversightDisposition(Strict):
    key: Literal["ai_oversight.orchestration", "ai_oversight.review", "ai_oversight.rework"]
    disposition: Literal["source_included", "package", "not_applicable"]
    package_id: str | None = Field(default=None, pattern=r"^WP-\d{3,}$")
    reason: str

    _reason = field_validator("reason")(_text(500, "reason"))

    @model_validator(mode="after")
    def package_shape(self) -> "OversightDisposition":
        if self.disposition == "package" and self.package_id is None:
            raise ValueError("package oversight disposition requires package_id")
        if self.disposition != "package" and self.package_id is not None:
            raise ValueError("package_id is only allowed for package oversight disposition")
        return self


class AiApplicability(Strict):
    status: Literal["unreviewed", "reviewed_scenario", "approved_for_offer"]
    rationale: str
    reviewer: str | None = None

    _rationale = field_validator("rationale")(_text(500, "rationale"))
    _reviewer = field_validator("reviewer")(_text(120, "reviewer"))


class AiApplication(Strict):
    assumption_id: str = Field(min_length=1, max_length=120)
    parameter_type: Literal["throughput_multiplier", "time_ratio"] | None = None
    effect: Decimal | None = Field(default=None, gt=0)
    targets: list[AiTarget] = Field(min_length=1)
    transfer_rationale: str
    applicability: AiApplicability
    incremental_evidence: str | None = None
    oversight: list[OversightDisposition]

    _transfer_rationale = field_validator("transfer_rationale")(_text(1000, "transfer_rationale"))
    _incremental_evidence = field_validator("incremental_evidence")(_text(1000, "incremental_evidence"))

    @model_validator(mode="after")
    def complete_override_and_oversight(self) -> "AiApplication":
        if (self.parameter_type is None) != (self.effect is None):
            raise ValueError("parameter_type and effect overrides must be supplied together")
        if len(self.oversight) != 3:
            raise ValueError("oversight must contain exactly three entries")
        keys = [entry.key for entry in self.oversight]
        if set(keys) != set(OVERSIGHT_KEYS) or len(set(keys)) != len(keys):
            raise ValueError("oversight must name every oversight key exactly once")
        return self


class AiScenarioInput(Strict):
    applications: list[AiApplication] = []

    @model_validator(mode="after")
    def nonoverlapping_targets(self) -> "AiScenarioInput":
        seen: set[tuple[str, str, str | None]] = set()
        for application in self.applications:
            for target in application.targets:
                identity = (target.package_id, target.coverage_key, target.r_id)
                if identity in seen:
                    raise ValueError("overlapping AI target: " + ", ".join(part or "" for part in identity))
                seen.add(identity)
        return self
