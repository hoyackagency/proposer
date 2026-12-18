"""The automatic review's seats expect the model the proposal owner's runtime attests (phase 6, plan 16).

In runtime-gateway mode the review manifest is read from the proposal owner's runtime, so it is only readable while a
call is bound to the proposal. The automatic dispatcher started panels unbound: every seat then kept the model of
hermes/profiles.yaml (``qwen4:35b-a3b-q4_K_M``, ``gpt-oss:20b``, ...), while the runtime answers as the attested catalog
alias (``ns-review-a``), and the worker's "effective model identity" check refused every attempt (staging panel
68375491-ed45-4274-8da4-1117395d148b: 0 valid reviews of 16). The manual start was bound by the request middleware.
"""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

from __future__ import annotations

import json

from sqlmodel import Session, select

from app.models.adversarial import ReviewJob, ReviewPanel
from app.services import hermes_client, runtime_resolver
from app.services.adversarial import dispatch
from tests.test_adversarial import env, reset  # noqa: F401
from tests.test_review_default import (  # noqa: F401
    FOUNDER,
    _new_draft,
    _workspace_without_a_stored_row,
    default_plans,
    plan_of,
    signed_in,
)


def test_the_automatic_review_snapshots_the_models_the_proposal_runtime_attests(env, plan_of, default_plans,
                                                                                monkeypatch):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**FOUNDER)
    default_plans("founder")
    run_id = _new_draft(engine, pid)

    def manifest_profile(profile):
        # Like read_manifest_text in runtime-gateway mode: only a call bound to the proposal reaches its runtime.
        if runtime_resolver.current_binding() != runtime_resolver.Binding(proposal_id=pid):
            return None
        return {"model": "ns-review-a"}

    monkeypatch.setattr(hermes_client, "manifest_profile", manifest_profile)

    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        [panel] = [p for p in s.exec(select(ReviewPanel)).all() if p.base_run_id == run_id]
        seats = {r["expected_model"] for r in json.loads(panel.config_json)["reviewers"]}
        jobs = {j.expected_model for j in s.exec(select(ReviewJob)).all()}
    assert seats == {"ns-review-a"}
    assert jobs == {"ns-review-a"}
    assert runtime_resolver.current_binding() is None  # the binding does not leak out of the dispatcher
