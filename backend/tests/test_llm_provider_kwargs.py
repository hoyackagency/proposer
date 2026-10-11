"""Pins the CrewAI LLM kwargs for the existing providers.

Adding a provider (e.g. Hermes) must leave these byte-identical.
"""

import pytest

import app.services.proposal_writer_service as pws
from app.schemas.proposal_writer import ProposalWriterRequest


@pytest.fixture(autouse=True)
def no_agent_config(monkeypatch):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: {})


CASES = [
    (
        dict(llm_provider="openai", llm_model="gpt-5.6-sol", reasoning_effort="high"),
        {"provider": "openai", "model_name": "gpt-5.6-sol", "model_string": "openai/gpt-5.6-sol", "reasoning_effort": "high", "anthropic_effort": "high", "supports_reasoning_effort": True, "thinking": None},
        {"model": "openai/gpt-5.6-sol", "reasoning_effort": "high"},
    ),
    (
        dict(llm_provider="openai", llm_model="gpt-4o", reasoning_effort="medium"),
        {"provider": "openai", "model_name": "gpt-4o", "model_string": "openai/gpt-4o", "reasoning_effort": "medium", "anthropic_effort": "medium", "supports_reasoning_effort": False, "thinking": None},
        {"model": "openai/gpt-4o", "temperature": 0.2},
    ),
    (
        dict(llm_provider="anthropic", llm_model="claude-opus-5", thinking_mode="adaptive", reasoning_effort="max"),
        {"provider": "anthropic", "model_name": "claude-opus-5", "model_string": "anthropic/claude-opus-5", "reasoning_effort": "high", "anthropic_effort": "max", "supports_reasoning_effort": False, "thinking": {"type": "adaptive", "display": "omitted"}},
        {"model": "anthropic/claude-opus-5", "max_tokens": 16000, "_post_init_thinking": {"type": "adaptive", "display": "omitted"}, "_anthropic_output_config": {"effort": "max"}},
    ),
    (
        dict(llm_provider="anthropic", llm_model="claude-haiku-4-5", thinking_mode="manual", thinking_budget_tokens=2048, reasoning_effort="medium"),
        {"provider": "anthropic", "model_name": "claude-haiku-4-5", "model_string": "anthropic/claude-haiku-4-5", "reasoning_effort": "medium", "anthropic_effort": "medium", "supports_reasoning_effort": False, "thinking": {"type": "enabled", "budget_tokens": 2048}},
        {"model": "anthropic/claude-haiku-4-5", "thinking": {"type": "enabled", "budget_tokens": 2048}, "max_tokens": 6144},
    ),
    (
        dict(llm_provider="anthropic", llm_model="claude-haiku-4-5", reasoning_effort="medium"),
        {"provider": "anthropic", "model_name": "claude-haiku-4-5", "model_string": "anthropic/claude-haiku-4-5", "reasoning_effort": "medium", "anthropic_effort": "medium", "supports_reasoning_effort": False, "thinking": None},
        {"model": "anthropic/claude-haiku-4-5", "temperature": 0.2},
    ),
    (
        dict(llm_provider="ollama", llm_model="llama3.1", reasoning_effort="medium"),
        {"provider": "ollama", "model_name": "llama3.1", "model_string": "ollama/llama3.1", "reasoning_effort": "medium", "anthropic_effort": "medium", "supports_reasoning_effort": False, "thinking": None},
        {"model": "ollama/llama3.1", "temperature": 0.2},
    ),
]


@pytest.mark.parametrize("request_kwargs, expected_config, expected_kwargs", CASES)
def test_existing_provider_config_and_kwargs_are_unchanged(request_kwargs, expected_config, expected_kwargs) -> None:
    config = pws._resolve_llm_config(ProposalWriterRequest(**request_kwargs))
    assert config == expected_config
    assert repr(pws._crewai_llm_kwargs(config)) == repr(expected_kwargs)


class RecordingLLM:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


@pytest.mark.parametrize("request_kwargs, expected_config, expected_kwargs", CASES)
def test_existing_provider_llm_construction_is_unchanged(request_kwargs, expected_config, expected_kwargs) -> None:
    llm = pws._build_crewai_llm(RecordingLLM, pws._resolve_llm_config(ProposalWriterRequest(**request_kwargs)))
    public = {k: v for k, v in expected_kwargs.items() if not k.startswith("_")}
    assert llm.kwargs == public
