from fastapi import APIRouter

from app.api.routes import agent_configs, agents, ai_status, assets, campaigns, catalog, clients, dashboard, documents, engine_runs, estimates, imports, integrations, interviews, llm, model_bindings, msa_templates, offerings, planning_documents, planning_pricing, pricing, proposals, quote, session, transcripts, usage
from app.core.auth import Caller

# Every router takes `dependencies=[Caller]` (app/core/auth.py): its routes need a signed-in caller or a machine key
# when sign-in is on. Two do not: assets (the fonts a rendered page loads; a stylesheet cannot send a header) and
# conch, which puts the caller on its own routes because its callback is signed by Conch and carries no sign-in.
# tests/test_auth_routes.py fails on a route that has no caller and is not listed there as public.
api_router = APIRouter()
api_router.include_router(session.router, dependencies=[Caller])
api_router.include_router(usage.router, dependencies=[Caller])
api_router.include_router(agent_configs.router, dependencies=[Caller])
api_router.include_router(assets.router)
api_router.include_router(campaigns.router, dependencies=[Caller])
api_router.include_router(offerings.router, dependencies=[Caller])
api_router.include_router(catalog.router, dependencies=[Caller])
api_router.include_router(clients.router, dependencies=[Caller])
api_router.include_router(dashboard.router, dependencies=[Caller])
api_router.include_router(proposals.router, dependencies=[Caller])

from app.api.routes import proposal_intake
api_router.include_router(proposal_intake.router, dependencies=[Caller])
api_router.include_router(quote.router, dependencies=[Caller])
api_router.include_router(estimates.router, dependencies=[Caller])
api_router.include_router(interviews.router, dependencies=[Caller])
api_router.include_router(transcripts.router, dependencies=[Caller])
api_router.include_router(agents.router, dependencies=[Caller])
api_router.include_router(pricing.router, dependencies=[Caller])
api_router.include_router(planning_pricing.router, dependencies=[Caller])
api_router.include_router(planning_documents.router, dependencies=[Caller])
api_router.include_router(documents.router, dependencies=[Caller])
api_router.include_router(msa_templates.router, dependencies=[Caller])

from app.api.routes import contracts
api_router.include_router(contracts.router, dependencies=[Caller])

api_router.include_router(integrations.router, dependencies=[Caller])
api_router.include_router(imports.router, dependencies=[Caller])
api_router.include_router(llm.router, dependencies=[Caller])
api_router.include_router(ai_status.router, dependencies=[Caller])
api_router.include_router(model_bindings.router, dependencies=[Caller])

from app.api.routes import adversarial
api_router.include_router(adversarial.router, dependencies=[Caller])

from app.api.routes import company_profile
api_router.include_router(company_profile.router, dependencies=[Caller])
api_router.include_router(engine_runs.router, dependencies=[Caller])

from app.api.routes import settings
api_router.include_router(settings.router, dependencies=[Caller])

from app.api.routes import estimate_baselines
api_router.include_router(estimate_baselines.router, dependencies=[Caller])
from app.api.routes import estimate_checks
api_router.include_router(estimate_checks.router, dependencies=[Caller])
from app.api.routes import estimate_comparisons
api_router.include_router(estimate_comparisons.router, dependencies=[Caller])

from app.api.routes import visuals
api_router.include_router(visuals.router, dependencies=[Caller])
from app.api.routes import visual_samples
api_router.include_router(visual_samples.router, dependencies=[Caller])

from app.api.routes import shows
api_router.include_router(shows.router, dependencies=[Caller])
api_router.include_router(shows.settings_router, dependencies=[Caller])

from app.api.routes import layout
api_router.include_router(layout.router, dependencies=[Caller])

from app.api.routes import conch
api_router.include_router(conch.router)

from app.api.routes import proposal_sources
api_router.include_router(proposal_sources.router, dependencies=[Caller])

from app.api.routes import recordings
api_router.include_router(recordings.router, dependencies=[Caller])

# Signed by Sales-Funnel-Hub (HMAC over the request, with the organization id), like Conch's callback: no sign-in.
from app.api.routes import sales_funnel
api_router.include_router(sales_funnel.router)

# Opened only by the platform status key (app/core/status_key.py), never by a sign-in or a machine key: no Caller, and
# so no check of the `proposer` app, because key status is fleet-wide. Answers 404 when no status key is configured.
from app.api.routes import integration_status
api_router.include_router(integration_status.router)

from app.api.routes import offering_templates
api_router.include_router(offering_templates.router, dependencies=[Caller])

# Workspace MCP keys: an owner of a workspace with a plan in force (either plan) lists, makes and revokes them (session
# callers only).
from app.api.routes import api_keys
api_router.include_router(api_keys.router, dependencies=[Caller])

from app.api.routes import offering_blueprints
api_router.include_router(offering_blueprints.router, dependencies=[Caller])

from app.api.routes import labor_roles
api_router.include_router(labor_roles.router, dependencies=[Caller])

from app.api.routes import planning_templates
api_router.include_router(planning_templates.router, dependencies=[Caller])

from app.api.routes import industries
api_router.include_router(industries.router, dependencies=[Caller])

from app.api.routes import setup_fill
api_router.include_router(setup_fill.router, dependencies=[Caller])

from app.api.routes import oauth
api_router.include_router(oauth.service_router)  # service secret verified before reading the body
api_router.include_router(oauth.router, dependencies=[Caller])
