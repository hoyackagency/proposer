"""The platform default review configuration uses the reviewer context the runtime attests (phase 6, plan 16).

The default ``PanelConfig`` carries ``context_window_tokens`` 32768. The transport refuses a request whose UTF-8 body
plus the output reservation exceeds it (bytes are a deliberately conservative stand-in for tokens), so on staging, where
every reviewer seat is attested at 65536, a Founder draft whose reviewer request body was 29008 bytes was refused for
all 16 seats before anything was sent (panel ceab5d76-bac3-4e9a-9d16-93892f63c3c4). The default now takes the smallest
context the fresh manifest attests across all seats, never less than the schema default. A stored configuration is the
operator's own and is not changed; the preflight still refuses a seat attested below the configured context.
"""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

from __future__ import annotations

from app.schemas.adversarial import PanelConfig
from app.services import hermes_client
from app.services.adversarial import store
from tests.settings_fixtures import CLIENT_ORG
from tests.test_review_default import (  # noqa: F401
    FOUNDER,
    _stored,
    default_plans,
    plan_of,
    session,
    signed_in,
)

DEFAULT = PanelConfig.model_fields["context_window_tokens"].default


def _attest(monkeypatch, context_for):
    def manifest_profile(profile):
        value = context_for(profile)
        return None if value == "absent" else {"model": "ns-review-a", "context_tokens": value}

    monkeypatch.setattr(hermes_client, "manifest_profile", manifest_profile)


def test_the_default_takes_the_smallest_context_attested_across_the_seats(session, plan_of, default_plans,
                                                                          monkeypatch):
    plan_of(**FOUNDER)
    default_plans("founder")
    _attest(monkeypatch, lambda profile: 131072 if profile.endswith("-sol") else 65536)

    cfg = store.config(session, CLIENT_ORG)

    assert cfg.enabled is True
    assert cfg.context_window_tokens == 65536
    assert {r.expected_model for r in cfg.reviewers} == {"ns-review-a"}


def test_one_unattested_seat_keeps_the_schema_default(session, plan_of, default_plans, monkeypatch):
    plan_of(**FOUNDER)
    default_plans("founder")
    _attest(monkeypatch, lambda profile: "absent" if profile == "adversary-cto-grok" else 65536)

    assert store.config(session, CLIENT_ORG).context_window_tokens == DEFAULT


def test_an_attested_context_below_the_default_or_not_a_positive_integer_never_lowers_it(session, plan_of,
                                                                                         default_plans, monkeypatch):
    plan_of(**FOUNDER)
    default_plans("founder")
    for value in (16384, None, True, "65536", 0):
        _attest(monkeypatch, lambda profile, value=value: value)
        assert store.config(session, CLIENT_ORG).context_window_tokens == DEFAULT


def test_the_attested_context_is_capped_at_the_schema_maximum(session, plan_of, default_plans, monkeypatch):
    plan_of(**FOUNDER)
    default_plans("founder")
    _attest(monkeypatch, lambda profile: 2_000_000)

    assert store.config(session, CLIENT_ORG).context_window_tokens == 1_000_000


def test_a_stored_configuration_keeps_its_own_context(session, plan_of, default_plans, monkeypatch):
    plan_of(**FOUNDER)
    default_plans("founder")
    _stored(session, CLIENT_ORG, enabled=True)
    _attest(monkeypatch, lambda profile: 65536)

    assert store.config(session, CLIENT_ORG).context_window_tokens == DEFAULT


def test_the_disabled_default_is_unchanged(session, plan_of, monkeypatch):
    plan_of(**FOUNDER)  # the setting is empty: review off
    _attest(monkeypatch, lambda profile: 65536)

    cfg = store.config(session, CLIENT_ORG)

    assert cfg.enabled is False and cfg.context_window_tokens == DEFAULT
