"""Versioned contracts for independent, evidence-grounded reviews."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Finding(Contract):
    severity: Literal["critical", "high", "medium", "low"]
    category: str = Field(min_length=1)
    proposal_quote: str = Field(min_length=1)
    proposal_location: str = Field(min_length=1)
    source_quote: str | None
    source_location: str | None
    explanation: str = Field(min_length=1)
    client_impact: str = Field(min_length=1)
    required_fix: str = Field(min_length=1)
    verification_step: str = Field(min_length=1)


class ReviewResult(Contract):
    verdict: Literal["PASS", "REVISE", "UNVERIFIED"]
    summary: str = Field(min_length=1)
    findings: list[Finding]
    verified_checks: list[str]
    missing_evidence: list[str]

    @model_validator(mode="after")
    def coherent_verdict(self):
        material = any(f.severity != "low" for f in self.findings)
        if any(not x.strip() for x in self.verified_checks + self.missing_evidence):
            raise ValueError("Checks and evidence questions must be nonempty")
        if self.verdict == "PASS" and (
            material or self.missing_evidence or not self.verified_checks
        ):
            raise ValueError(
                "PASS contradicts findings, evidence gaps, or empty checks"
            )
        if self.verdict == "REVISE" and not material:
            raise ValueError("REVISE requires a material finding")
        if self.verdict == "UNVERIFIED" and (material or not self.missing_evidence):
            raise ValueError(
                "UNVERIFIED requires evidence gaps and no demonstrated material finding"
            )
        return self


class Reviewer(Contract):
    role: Literal["ceo", "cfo", "coo", "cto"]
    profile: str = Field(pattern=r"^adversary-[a-z0-9-]+$")
    expected_model: str = Field(min_length=1)


def default_reviewers():
    return [
        Reviewer(role=role, profile=f"adversary-{role}-{family}", expected_model=model)
        for family, model in [
            ("sol", "gpt-5.6-sol"),
            ("astra", "gpt-6-astra"),
            ("deepseek", "deepseek-v4.1-flash"),
            ("grok", "grok-4.6"),
        ]
        for role in ["ceo", "cfo", "coo", "cto"]
    ]


class PanelConfig(Contract):
    schema_version: Literal["1.0", "2.0"] = "2.0"
    enabled: bool = False
    auto_review_on_draft: bool = True
    shots_per_role_model: Literal[1, 3] = 1
    max_rounds: int = Field(default=3, ge=1, le=3)
    max_attempts_per_job: int = Field(default=2, ge=1, le=2)
    job_timeout_seconds: int = Field(default=600, ge=5, le=900)
    max_duration_seconds: int = Field(default=3600, ge=30, le=10800)
    token_budget: int = Field(default=1500000, ge=1000, le=3000000)
    max_packet_bytes: int = Field(default=100000, ge=1000, le=500000)
    context_window_tokens: int = Field(default=32768, ge=4096, le=1000000)
    max_output_tokens: int = Field(default=6000, ge=512, le=12000)
    concurrency: int = Field(default=3, ge=1, le=16)
    reviewers: list[Reviewer] = Field(default_factory=default_reviewers)

    @model_validator(mode="after")
    def complete_matrix(self):
        # Frozen v1 panels remain readable; all new configurations use v2.
        roles = {"ceo", "cfo", "coo"}
        if self.schema_version == "2.0":
            roles.add("cto")
        models = {r.expected_model for r in self.reviewers}
        pairs = {(r.role, r.expected_model) for r in self.reviewers}
        expected = {(role, model) for role in roles for model in models}
        if (
            len(models) != len(roles)
            or pairs != expected
            or len(self.reviewers) != len(expected)
            or len({r.profile for r in self.reviewers}) != len(expected)
        ):
            raise ValueError(
                f"Exactly {len(roles)} distinct models × {len(roles)} roles "
                f"with {len(roles) ** 2} isolated profiles are required"
            )
        return self


class StartReview(Contract):
    shots_per_role_model: Literal[1, 3] = 1
    max_rounds: int = Field(default=3, ge=1, le=3)
    auto_redraft: bool = True
    require_pass_for_export: bool = True


class FindingAnswer(Contract):
    answer: str = Field(min_length=1, max_length=10000)


class ProseEdit(Contract):
    section: str
    content: str = Field(min_length=1)


class Redraft(Contract):
    edits: list[ProseEdit]
    summary: str = Field(min_length=1)
