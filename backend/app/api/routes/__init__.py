from fastapi import APIRouter

from app.api.routes import agent_configs, agents, assets, campaigns, catalog, clients, dashboard, documents, engine_runs, imports, integrations, interviews, llm, model_bindings, msa_templates, offerings, planning_documents, planning_pricing, pricing, proposals, quote, transcripts

api_router = APIRouter()
api_router.include_router(agent_configs.router)
api_router.include_router(assets.router)
api_router.include_router(campaigns.router)
api_router.include_router(offerings.router)
api_router.include_router(catalog.router)
api_router.include_router(clients.router)
api_router.include_router(dashboard.router)
api_router.include_router(proposals.router)
api_router.include_router(quote.router)
api_router.include_router(interviews.router)
api_router.include_router(transcripts.router)
api_router.include_router(agents.router)
api_router.include_router(pricing.router)
api_router.include_router(planning_pricing.router)
api_router.include_router(planning_documents.router)
api_router.include_router(documents.router)
api_router.include_router(msa_templates.router)
api_router.include_router(integrations.router)
api_router.include_router(imports.router)
api_router.include_router(llm.router)
api_router.include_router(model_bindings.router)

from app.api.routes import adversarial
api_router.include_router(adversarial.router)

from app.api.routes import company_profile
api_router.include_router(company_profile.router)
api_router.include_router(engine_runs.router)

from app.api.routes import estimate_baselines
api_router.include_router(estimate_baselines.router)
from app.api.routes import estimate_checks
api_router.include_router(estimate_checks.router)
from app.api.routes import estimate_comparisons
api_router.include_router(estimate_comparisons.router)

from app.api.routes import visuals
api_router.include_router(visuals.router)

from app.api.routes import layout
api_router.include_router(layout.router)

from app.api.routes import conch
api_router.include_router(conch.router)

from app.api.routes import proposal_sources
api_router.include_router(proposal_sources.router)

from app.api.routes import recordings
api_router.include_router(recordings.router)

from app.api.routes import sales_funnel
api_router.include_router(sales_funnel.router)
