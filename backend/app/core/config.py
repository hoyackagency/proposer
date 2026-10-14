from functools import lru_cache
import os
from pathlib import Path

from dotenv import dotenv_values
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    project_name: str = "Hoyack Proposal Writing System"
    api_v1_prefix: str = "/api/v1"
    database_url: str = "sqlite:///./proposer.db"
    cors_origins: list[str] = ["http://localhost:5175", "http://127.0.0.1:5175"]
    cors_origin_regex: str = r"http://.*:(5173|5174|5175)"
    generated_documents_dir: str = "generated_documents"
    client_assets_dir: str = "client_assets"
    proposal_writer_model: str = "gpt-5.6-sol"
    proposal_writer_reasoning_effort: str = "medium"
    fireflies_api_key: str | None = None
    fireflies_graphql_url: str = "https://api.fireflies.ai/graphql"

    # Planning-engagement pricing (docs/planning-audit-pricing.md 3.10). Catalog
    # hours are stated at factor 5; the factor is applied as 5.0 / this value.
    planning_efficiency_factor: float = 5.0
    planning_sprint_hours: int = 100
    planning_poc_floor_hours: int = 16
    planning_max_hours: int = 1000
    planning_historical_fee_band_low: float = 1000
    planning_historical_fee_band_high: float = 100000
    planning_catalog_version: str = "2026-10-09.1"

    # Hermes gateway as an OpenAI-compatible provider (docs/hermes-llm-provider.md).
    # The key is HERMES_API_KEY (env or .env); failing that, API_SERVER_KEY is read
    # from hermes_api_key_file (the Hermes env file mounted read-only in Docker).
    hermes_api_base: str | None = None
    hermes_api_key_file: str = "/run/secrets/hermes.env"
    hermes_profile: str = "default"
    hermes_model_alias: str = "hermes-agent"
    hermes_timeout_seconds: float = 600.0
    hermes_review_manifest_file: str = "/run/hermes-review-profiles.json"

    # WS5 visuals: Comfy Cloud renders the images; the key comes from COMFY_CLOUD_API_KEY in the project .env.
    comfy_cloud_api_key: str | None = None
    comfy_cloud_base_url: str = "https://cloud.comfy.org"
    visuals_worker_enabled: bool = True
    visuals_job_timeout_minutes: int = 30
    visuals_art_direction_timeout_seconds: float = 240.0

    adversarial_worker_enabled: bool = True


LLM_PROVIDER_ENV_KEYS = {
    "openai": ["OPENAI_API_KEY", "openai-api-key", "openai_api_key"],
    "anthropic": ["ANTHROPIC_API_KEY", "anthropic-api-key", "anthropic_api_key"],
    "deepseek": ["DEEPSEEK_API_KEY", "deepseek-api-key", "deepseek_api_key"],
    "grok": ["XAI_API_KEY", "GROK_API_KEY", "grok-api-key", "xai-api-key", "grok_api_key"],
    "perplexity": ["PERPLEXITY_API_KEY", "PERPLEXITYAI_API_KEY", "perplexity-api-key", "perplexity_api_key"],
    "ollama": ["OLLAMA_API_KEY", "ollama-api-key", "ollama_api_key"],
    "manus": ["MANUS_API_KEY", "manus-api-key", "manus_api_key"],
    # Read only, never exported: Hermes gets its key through crewai.LLM(api_key=...).
    "hermes": ["HERMES_API_KEY", "hermes-api-key", "hermes_api_key"],
}

LLM_PROVIDER_ENV_EXPORTS = {
    "openai": ["OPENAI_API_KEY"],
    "anthropic": ["ANTHROPIC_API_KEY"],
    "deepseek": ["DEEPSEEK_API_KEY"],
    "grok": ["XAI_API_KEY", "GROK_API_KEY"],
    "perplexity": ["PERPLEXITY_API_KEY", "PERPLEXITYAI_API_KEY"],
    "ollama": ["OLLAMA_API_KEY"],
    "manus": ["MANUS_API_KEY"],
}


@lru_cache
def get_settings() -> Settings:
    return Settings()


def get_llm_api_key(provider: str) -> str | None:
    """Load a provider key from either conventional or existing repo env names."""
    provider_key = provider.lower().strip()
    key_names = LLM_PROVIDER_ENV_KEYS.get(provider_key, [])
    for key_name in key_names:
        value = os.environ.get(key_name)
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
        if env_path in seen_paths:
            continue
        seen_paths.add(env_path)
        if not env_path.exists():
            continue
        values = dotenv_values(env_path)
        for key_name in key_names:
            value = values.get(key_name)
            if value:
                return value
    return None


def configure_llm_provider_env(provider: str) -> bool:
    """Expose repo-local provider keys under names LiteLLM/CrewAI commonly read."""
    key = get_llm_api_key(provider)
    if not key:
        return False
    for env_name in LLM_PROVIDER_ENV_EXPORTS.get(provider.lower().strip(), []):
        os.environ[env_name] = key
    return True


def get_openai_api_key() -> str | None:
    return get_llm_api_key("openai")


def get_hermes_api_key() -> str | None:
    """HERMES_API_KEY from the environment or .env, else API_SERVER_KEY from the mounted Hermes env file."""
    key = get_llm_api_key("hermes")
    if key:
        return key
    key_file = Path(get_settings().hermes_api_key_file)
    try:
        if not key_file.is_file():
            return None
        return dotenv_values(key_file).get("API_SERVER_KEY") or None
    except OSError:
        return None
