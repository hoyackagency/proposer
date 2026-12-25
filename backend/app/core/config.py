from datetime import datetime

from decimal import Decimal
from functools import lru_cache
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from typing import Literal
from uuid import UUID

from dotenv import dotenv_values
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]
COMFYUI_LOCAL_MODEL = "qwen_image_2.1_bf16.safetensors"
QWEN_VAE = "qwen_image_2.1_vae_bf16.safetensors"


class Settings(BaseSettings):
    # hide_input_in_errors: a refused setting names its variable, never the value (which may be a key or a host).
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore",
                                      hide_input_in_errors=True)

    project_name: str = "Hoyack Proposal Writing System"
    api_v1_prefix: str = "/api/v1"
    database_url: str = "sqlite:///./proposer.db"
    cors_origins: list[str] = ["http://localhost:5175", "http://127.0.0.1:5175"]
    cors_origin_regex: str = r"http://.*:(5173|5174|5175)"
    generated_documents_dir: str = "generated_documents"
    client_assets_dir: str = "client_assets"
    # FB-32 chart rendering: kinds drawn side by side per request (render_many), and the cap on Chromium processes in this
    # process across all requests. Each headless Chromium takes roughly 100-200 MB while it draws.
    chart_render_workers: int = Field(default=2, ge=1, le=8)
    chart_chromium_slots: int = Field(default=3, ge=1, le=16)
    # FB-32 preview HTML cache (app.services.preview_cache): a backstop age after which an entry is rendered again even
    # when its fingerprint still matches; where the entries live (unset: client_assets_dir/preview); and the
    # background render after a write, a master revision, an engine adoption or offer, or a draft edit.
    preview_cache_ttl_seconds: int = Field(default=1800, ge=0, le=86400)
    preview_cache_dir: str | None = None
    preview_warmup_enabled: bool = True
    # SETUP_FILL_WEBSITE_ENABLED controls outbound public website reads during setup.
    # Leave off until the staging website drill passes. Address checks always apply.
    setup_fill_website_enabled: bool = False
    fireflies_api_key: str | None = None
    fireflies_graphql_url: str = "https://api.fireflies.ai/graphql"
    # Shared with the Sales-Funnel-Hub workspace whose signed handoffs this instance accepts.
    # Unset leaves the integration routes closed; no proposal is created without a valid signature.
    sales_funnel_hub_signing_secret: str | None = None
    sales_proposer_master_key: str | None = None
    legacy_msa_organization_id: UUID | None = None
    sales_funnel_hub_organization_id: UUID | None = None
    sales_funnel_hub_signers_dir: Path | None = None

    @field_validator("sales_funnel_hub_organization_id", "legacy_msa_organization_id", mode="before")
    @classmethod
    def empty_organization_id(cls, value):
        return None if value == "" else value

    # Planning-engagement pricing (docs/planning-audit-pricing.md 3.10). Catalog
    # hours are stated at factor 5; the factor is applied as 5.0 / this value.
    planning_efficiency_factor: float = 5.0
    planning_sprint_hours: int = 100
    planning_poc_floor_hours: int = 16
    planning_max_hours: int = 1000
    planning_historical_fee_band_low: float = 1000
    planning_historical_fee_band_high: float = 100000
    planning_catalog_version: str = "2026-10-09.1"

    # Hermes gateway: the only way Proposer reaches a language model (docs/superpowers/specs/2026-10-17-ws8-hermes-only-llm-design.md).
    # The key is HERMES_API_KEY (env or .env); failing that, API_SERVER_KEY is read from hermes_api_key_file (the
    # Hermes env file mounted read-only in Docker). hermes_profile is the default profile; agent configs may override it.
    hermes_api_base: str | None = None
    hermes_api_key_file: str = "/run/secrets/hermes.env"
    hermes_profile: str = "proposal-writer"
    # Extra profiles Proposer may write through besides the role profiles (comma-separated; see writer_profiles()). The
    # gateway's /toolsets lists built-in toolsets only, never a profile's MCP servers, so the live preflight cannot prove
    # a profile tool-less.
    hermes_writer_profiles: str = "proposal-writer"
    # Plan keys (comma-separated, exact match; see adversarial_default_plans()) whose customer workspaces get adversarial
    # review enabled by default when they have no review configuration of their own (phase 3, plan 08: D-04, BILL-12).
    # EMPTY by default and until the owner decides: with it empty no workspace gets review by default.
    adversarial_default_plans: str = ""
    hermes_model_alias: str = "hermes-agent"
    hermes_timeout_seconds: float = 1800.0
    # The unattended offering planning chain a write-from-input runs before writing: checked between its steps.
    offering_planning_budget_seconds: float = 1800
    # The owner's delivery rate for story-point proposals: generation states it and overwrites the model's
    # hours_per_story_point (the model sizes relative effort only). Empty or 0 turns the rule off; a negative value,
    # one above 100 or a non-number stops startup with a validation error.
    planning_hours_per_story_point: Decimal | None = Field(default=Decimal("4"), gt=0, le=100)

    @field_validator("planning_hours_per_story_point", mode="before")
    @classmethod
    def _empty_or_zero_rate_is_off(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if isinstance(value, str):
            value = value.strip()
        try:
            return None if Decimal(str(value)) == 0 else value
        except ArithmeticError:
            return value  # not a number: the field's own validation reports it
    # Gov proposals write their sections in parallel: how many run at once, and the reasoning effort each section asks
    # of the writer (empty keeps the profile's own default).
    gov_section_workers: int = Field(default=4, ge=1, le=8)
    gov_section_reasoning_effort: str = "high"

    # Pricing tasks (writer.draft, writer.pricing and gov.cost); blank keeps the profile's own.
    pricing_reasoning_effort: str = "high"

    @field_validator("gov_section_reasoning_effort", "pricing_reasoning_effort", mode="before")
    @classmethod
    def _effort_without_whitespace(cls, value):
        # Sent to the gateway and recorded in the ledger as given, so " high" or a blank value must not travel as is: a
        # blank one is "" (the profile's own effort). The values themselves are the gateway's to accept, not listed here.
        return value.strip() if isinstance(value, str) else value

    hermes_review_manifest_file: str = "/run/hermes-manifest/review-profiles.json"
    # WS18: every model step's profile must be attested by that (fresh) host manifest before its first call
    # (hermes_client.require_attested). Off by default (tests, the fake gateway); the live compose turns it on.
    hermes_require_attestation: bool = False
    # The longest message text the gateway passes through whole. Normally derived from the host attestation
    # (gateway.api_server_max_normalized_text_length in the review manifest); this knob can only lower it. Zero or
    # negative would refuse every message, so it is rejected as a configuration error; empty means unset.
    hermes_max_message_chars: int | None = Field(default=None, gt=0)

    @field_validator("hermes_max_message_chars", mode="before")
    @classmethod
    def _empty_cap_is_unset(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value

    # An unset server keeps the legacy Comfy Cloud configuration.
    comfyui_server: str = ""
    comfyui_api_key: str | None = None
    comfyui_model: str = ""
    comfyui_text_encoder: str = ""  # blank selects the encoder available on the chosen server
    comfyui_vae: str = QWEN_VAE
    comfy_cloud_api_key: str | None = None
    comfy_cloud_base_url: str = "https://cloud.comfy.org"
    # Phase 10.1 (D-07): Infisical /apps/proposer-api sets the provider per environment. When COMFY_PROVIDER is set it
    # decides cloud or local, and COMFY_BASE_URL (when set) is the base URL, over the implicit rule above. Unset, the
    # implicit rule applies unchanged. COMFY_PROVIDER=local from Railway has no route to a LAN ComfyUI until the
    # deferred /comfy/ edge route, per-environment token and allow-list proxy exist (D-08).
    comfy_provider: Literal["cloud", "local"] | None = None
    comfy_base_url: str | None = None

    @field_validator("comfy_provider", mode="before")
    @classmethod
    def _comfy_provider_known(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        provider = value.strip().lower() if isinstance(value, str) else value
        if provider not in ("cloud", "local"):
            raise ValueError("COMFY_PROVIDER must be cloud or local")
        return provider

    @field_validator("comfy_base_url", mode="before")
    @classmethod
    def _comfy_base_url_http(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        url = value.strip().rstrip("/") if isinstance(value, str) else ""
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("COMFY_BASE_URL must be an http(s) URL")
        return url

    @model_validator(mode="after")
    def _comfy_local_needs_a_url(self):
        if self.comfy_provider == "local" and not (self.comfy_base_url or self.comfyui_server.strip()):
            raise ValueError("COMFY_PROVIDER=local needs COMFY_BASE_URL")
        return self

    visuals_worker_enabled: bool = True
    visuals_auto_cover_since: datetime | None = None

    @field_validator("visuals_auto_cover_since", mode="before")
    @classmethod
    def optional_visuals_cutoff(cls, value):
        return None if value == "" else value
    visuals_job_timeout_minutes: int = 90
    visuals_art_direction_timeout_seconds: float = 900.0

    @property
    def comfyui_url(self) -> str:
        if self.comfy_base_url:
            return self.comfy_base_url.removesuffix("/api")
        server = self.comfyui_server.strip()
        if self.comfy_provider == "cloud" or not server:
            return self.comfy_cloud_base_url.rstrip("/")
        return (server if "://" in server else f"http://{server}").rstrip("/").removesuffix("/api")

    @property
    def comfyui_cloud(self) -> bool:
        if self.comfy_provider:
            return self.comfy_provider == "cloud"
        if not self.comfyui_server.strip() or self.comfyui_api_key:
            return True
        host = urlsplit(self.comfyui_url).hostname
        return host in {"cloud.comfy.org", urlsplit(self.comfy_cloud_base_url).hostname}

    # Conch transcription service (docs: conch/docs/integrations/proposer-implementation-guide.md). Off by default, and off
    # for everyone until it is integrated (owner, 2026-12-25): the web app shows its switch greyed out, and while this is
    # false every recordings route refuses. Transcripts that are already in a brief stay; no other workflow needs it.
    conch_enabled: bool = False
    conch_base_url: str = "http://conch-api:8000"
    conch_api_token: str | None = None
    conch_service_id: str = "conch"
    conch_callback_target: str = "proposer"
    conch_callback_secret: str | None = None
    conch_request_timeout_seconds: float = 30
    conch_upload_timeout_seconds: float = 600
    conch_max_upload_size_mb: int = 10240
    conch_spool_dir: str = "conch_spool"  # retained uploads while their outcome is unknown; created on demand
    conch_max_bundle_bytes: int = 50 * 1024 * 1024
    conch_max_transcript_chars: int = 2_000_000
    conch_inbox_worker_enabled: bool = False

    # Sign-in (app/core/auth.py). With SUPABASE_URL set, every /api/v1 route but the public ones needs a Supabase
    # access token or one of this app's `prop_` keys; unset, the API is open, as it always was on the office host.
    # AUTH_REQUIRED=true makes an unset SUPABASE_URL a startup error, so a hosted deploy cannot come up open.
    supabase_url: str | None = None
    supabase_jwt_secret: str | None = None  # only while the Supabase project still signs with HS256
    auth_required: bool = False
    offer_templates_enabled: bool = False  # commercial templates, sample offerings and their routes answer 404 while false

    # File storage (app/services/file_store.py). With these set, files written under the generated-documents, client
    # assets and MSA directories are also kept in an S3-compatible bucket and fetched from it when the disk lacks
    # them; unset, the disk is all there is. All four of bucket, endpoint and the two keys, or none.
    storage_bucket: str | None = None
    storage_s3_endpoint: str | None = None  # Supabase: https://<project-ref>.storage.supabase.co/storage/v1/s3
    storage_s3_region: str = "us-east-1"    # the Supabase project's region; MinIO takes any
    storage_s3_access_key_id: str | None = None
    storage_s3_secret_access_key: str | None = None
    # Or Supabase Storage over its REST API with the project's secret key (staging: no S3 key pair exists). Bucket,
    # project URL (https://<ref>.supabase.co) and secret key, and none of the STORAGE_S3_* settings.
    storage_supabase_url: str | None = None
    storage_supabase_secret_key: str | None = None

    adversarial_worker_enabled: bool = True

    # Enable only after the member runtime has the pinned setup-extractor profile.
    setup_fill_worker_enabled: bool = False
    setup_fill_wait_for_assistant_seconds: int = Field(default=720, ge=1, le=3600)
    setup_fill_call_timeout_seconds: int = Field(default=600, ge=1, le=1800)

    # Background writes (spec B1): the write worker runs queued writes, at most pipeline_concurrency at a time.
    # Of those, one at a time per member who queued them (write_jobs.claim_statement).
    # Disable on overlapping deployments. Global recovery requires all previous writers to have stopped.
    write_recovery_on_startup: bool = True
    write_worker_enabled: bool = True
    pipeline_concurrency: int = Field(default=1, ge=1)  # env PIPELINE_CONCURRENCY

    # Staging (docs/superpowers/plans/2026-12-05-staging-04-app-changes.md in northstar-spine). The defaults are the
    # desktop's behaviour, unchanged: Ollama Cloud keys gate private generation, start-up migrates, one static
    # HERMES_API_BASE, files on disk unless a bucket is configured.
    # litellm: the deployment's models come from LiteLLM-backed per-user Hermes runtimes, so the private turn queue and
    # its Ollama-key gate are off (app/services/private_runtime.py).
    northstar_delegation_verify_keys: str = ""
    proposer_mcp_oauth_secret: str = Field(default="", repr=False)
    proposer_oauth_issuer: str = ""
    proposer_oauth_consent_url: str = ""
    northstar_llm_mode: Literal["litellm", "ollama-cloud"] = "ollama-cloud"
    # 0: the migrate service upgrades the database; start-up only checks it is at this build's head.
    proposer_run_migrations: bool = True
    # The runtime gateway (https://hermes.<host>): every Hermes call goes to the proposal owner's runtime under
    # <gateway>/r/<runtime id>/ with a short Ed25519 token (app/services/runtime_resolver.py, runtime_token.py).
    proposer_runtime_transport: Literal["direct", "litellm"] = "direct"
    proposer_transport_gateway_origin: str | None = None  # reviewed origin from the environment inventory
    runtime_gateway_url: str | None = None
    runtime_signing_key: str | None = None  # Ed25519 private key, PEM (or RUNTIME_SIGNING_KEY_FILE)
    runtime_signing_kid: str | None = None
    runtime_wait_seconds: float = Field(default=180, gt=0, le=1800)
    # A missing bucket is a start-up error instead of disk-only storage.
    storage_required: bool = False

    @field_validator("runtime_gateway_url", "runtime_signing_key", "runtime_signing_kid", mode="before")
    @classmethod
    def _blank_is_unset(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("runtime_gateway_url")
    @classmethod
    def _gateway_without_trailing_slash(cls, value):
        return value.strip().rstrip("/") if isinstance(value, str) else value

    @field_validator("northstar_llm_mode", mode="before")
    @classmethod
    def _blank_mode_is_default(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return "ollama-cloud"
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _gateway_needs_litellm_and_a_key(self):
        if self.proposer_runtime_transport == "litellm":
            environment = os.environ.get("RAILWAY_ENVIRONMENT_NAME")
            origin = self.runtime_gateway_url or ""
            staging_origins = ("https://hermes.northstar.staging.hoyack.ai", "https://litellm-staging.nstarbid.com")
            staging_markers = ("northstar.staging.hoyack.ai", "-staging.nstarbid.com")
            approved = self.proposer_transport_gateway_origin or (staging_origins[0] if environment == "staging" else None)
            if (
                environment not in {"staging", "production"}
                or origin != approved
                or not re.fullmatch(r"https://(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]+", origin)
                or (environment == "staging" and origin not in staging_origins)
                or (environment == "production" and any(marker in origin for marker in staging_markers))
            ):
                raise ValueError("PROPOSER_RUNTIME_TRANSPORT=litellm requires the selected Railway environment's approved HTTPS gateway origin")
        if self.runtime_gateway_url:
            if self.northstar_llm_mode != "litellm":
                raise ValueError("RUNTIME_GATEWAY_URL needs NORTHSTAR_LLM_MODE=litellm")
            if not self.runtime_signing_key:
                raise ValueError("RUNTIME_GATEWAY_URL needs RUNTIME_SIGNING_KEY or RUNTIME_SIGNING_KEY_FILE")
            if not self.runtime_signing_kid:
                raise ValueError("RUNTIME_GATEWAY_URL needs RUNTIME_SIGNING_KID")
            # Without sign-in no caller is held to an organization, so any proposal id would reach its owner's runtime.
            if not self.auth_required:
                raise ValueError("RUNTIME_GATEWAY_URL needs AUTH_REQUIRED=true")
        return self


@lru_cache
def get_settings() -> Settings:
    mounted = {}
    for field in (
        "database_url", "fireflies_api_key", "sales_funnel_hub_signing_secret", "sales_proposer_master_key",
        "comfyui_api_key", "conch_api_token", "conch_callback_secret",
        "supabase_jwt_secret", "storage_s3_access_key_id", "storage_s3_secret_access_key",
        "storage_supabase_secret_key", "runtime_signing_key",
    ):
        variable = field.upper() + "_FILE"
        if path := os.environ.get(variable):
            mounted[field] = _read_secret(path, variable)
    settings = Settings(**mounted)
    if settings.comfyui_cloud and not settings.comfyui_api_key:
        if path := os.environ.get("COMFY_CLOUD_API_KEY_FILE"):
            settings.comfy_cloud_api_key = _read_secret(path, "COMFY_CLOUD_API_KEY_FILE")
    return settings


def _read_secret(path: str, variable: str) -> str:
    try:
        value = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeError):
        raise RuntimeError(f"{variable} is unreadable") from None
    if not value.strip():
        raise RuntimeError(f"{variable} is empty")
    return value


def adversarial_default_plans() -> frozenset[str]:
    """The plan keys that get adversarial review enabled by default: ADVERSARIAL_DEFAULT_PLANS split on commas, stripped,
    blanks dropped. Keys are matched exactly (no case folding, no prefix), and a key no plan has is harmless. Empty by
    default: review is then enabled by no default at all (app.services.adversarial.store.config)."""
    return frozenset(key.strip() for key in (get_settings().adversarial_default_plans or "").split(",") if key.strip())


def writer_profiles() -> frozenset[str]:
    """The allowlisted writer-family profiles: every writer-family role's profile (WS18, app.services.llm_roles) plus
    HERMES_WRITER_PROFILES split on commas, stripped, blanks dropped. An entry declared as an art or reviewer profile
    is rejected (Ruling W): those never answer a writer-family step.
    """
    from app.services.llm_roles import NON_WRITER_PROFILES, writer_family_profiles

    names = frozenset(name.strip() for name in (get_settings().hermes_writer_profiles or "").split(",") if name.strip())
    rejected = names & NON_WRITER_PROFILES
    if rejected:
        logging.getLogger(__name__).warning("HERMES_WRITER_PROFILES names art or reviewer profiles, ignored: %s",
                                            ", ".join(sorted(rejected)))
    return (names - NON_WRITER_PROFILES) | writer_family_profiles()


HERMES_KEY_NAMES = ("HERMES_API_KEY", "hermes-api-key", "hermes_api_key")


def _dotenv_value(names: tuple[str, ...]) -> str | None:
    """The first of names set in the environment, else in the repo's .env files (the long-standing search path)."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    env_paths = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parents[2] / ".env",
        REPO_ROOT / ".env",
        REPO_ROOT / "backend" / ".env",
        Path("/app/.env"),
    ]
    seen_paths: set[Path] = set()
    for env_path in env_paths:
        env_path = env_path.resolve()
        if env_path in seen_paths or not env_path.exists():
            continue
        seen_paths.add(env_path)
        values = dotenv_values(env_path)
        for name in names:
            value = values.get(name)
            if value:
                return value
    return None


def get_hermes_api_key() -> str | None:
    """HERMES_API_KEY from the environment or .env, else API_SERVER_KEY from the mounted Hermes env file.

    This is the only credential Proposer holds for a language model; every call goes through the gateway.
    """
    if path := os.environ.get("HERMES_API_KEY_RAW_FILE"):
        return _read_secret(path, "HERMES_API_KEY_RAW_FILE")
    key = _dotenv_value(HERMES_KEY_NAMES)
    if key:
        return key
    key_file = Path(get_settings().hermes_api_key_file)
    try:
        if not key_file.is_file():
            return None
        return dotenv_values(key_file).get("API_SERVER_KEY") or None
    except OSError:
        return None
