"""The Models screen writes model, provider, base URL and reasoning effort for selected Hermes profiles."""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class BindingFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    model: str = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=200)
    base_url: str = Field(min_length=1, max_length=500)
    reasoning_effort: str = Field(min_length=1, max_length=50)


class SaveBindings(BindingFields):
    """One binding, applied only to the named profiles. Other profiles are left as they are."""

    profiles: list[str] = Field(min_length=1, max_length=26)

    @field_validator("profiles")
    @classmethod
    def names(cls, value: list[str]) -> list[str]:
        cleaned = []
        for name in value:
            text = name.strip()
            if not text or text in cleaned:
                continue
            cleaned.append(text)
        if not cleaned:
            raise ValueError("Select at least one profile")
        return cleaned


class ApplyPreset(BaseModel):
    """A preset by name. The Hermes host resolves it against profiles.yaml; nothing else travels with it."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    preset: str = Field(min_length=1, max_length=64)
