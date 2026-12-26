import json
from uuid import UUID

from sqlmodel import Session, select

from app.models import Campaign, Client, CrossExamination, GeneratedDocument, PainChainAnalysis, PricingModel, Proposal, QARecord
from app.schemas.defaults_snapshot import DefaultsSnapshot
from app.services.estimates.store import prices
from app.services.unknown_settings import known


def proposal_detail(session: Session, proposal: Proposal) -> dict:
    qa_records = session.exec(select(QARecord).where(QARecord.proposal_id == proposal.id)).all()
    cross = session.exec(
        select(CrossExamination).where(CrossExamination.proposal_id == proposal.id).order_by(CrossExamination.created_at.desc())
    ).first()
    pain = session.exec(
        select(PainChainAnalysis).where(PainChainAnalysis.proposal_id == proposal.id).order_by(PainChainAnalysis.created_at.desc())
    ).first()
    pricing = session.exec(prices(select(PricingModel).where(PricingModel.proposal_id == proposal.id))).all()
    documents = session.exec(select(GeneratedDocument).where(GeneratedDocument.proposal_id == proposal.id)).all()
    from app.services.adversarial.service import made_before_review_end, review_spans

    spans = review_spans(session, proposal.id) if documents else []
    client = session.get(Client, proposal.client_id)
    campaign_ids = _loads(proposal.campaign_ids_json) if proposal.campaign_ids_json else []
    campaigns = []
    for campaign_id in campaign_ids if isinstance(campaign_ids, list) else []:
        try:
            campaign = session.get(Campaign, UUID(str(campaign_id)))  # a junk stored id is skipped, as in the writer
        except ValueError:
            continue
        if campaign and campaign.organization_id == proposal.organization_id:
            campaigns.append(campaign.model_dump(mode="json"))
    snapshot = known(DefaultsSnapshot, proposal.defaults_snapshot)[0]
    if snapshot is not None:
        snapshot.pop("shows", None)  # the proposal's own choice, no default: it gets a route of its own
        snapshot.pop("invoice_days", None)  # the same: the estimate's route reads and saves it
    return {
        **proposal.model_dump(exclude={
            "bid_context_json", "msa_fields_json", "payment_terms_json", "experience_json", "engine_offer_json",
            "planning_document_kinds_json", "quote_terms_json", "offer_json", "acceptance_json",
            "prepared_by",  # the legacy column: the name is the company profile's
        }),
        "defaults_snapshot": snapshot,
        "planning_document_kinds": proposal.planning_document_kinds,
        "experience": proposal.experience,
        "engine_offer": proposal.engine_offer,
        "payment_terms": proposal.payment_terms,
        "acceptance": proposal.acceptance.model_dump(mode="json") if proposal.acceptance else None,
        "bid_context": proposal.bid_context,
        "msa_fields": proposal.msa_fields,
        "client": client.model_dump(mode="json") if client else None,
        "campaigns": campaigns,
        "qa_records": [record.model_dump(mode="json") for record in qa_records],
        "cross_examination": _cross_to_dict(cross) if cross else None,
        "pain_chain_analysis": _pain_to_dict(pain) if pain else None,
        "pricing": [record.model_dump(mode="json") for record in pricing],
        # "Made before the review finished": said beside the file in the list, never inside the client's file (17-54).
        "documents": [{**record.model_dump(mode="json"), "before_review_end": made_before_review_end(record.created_at, spans)}
                      for record in documents],
    }


def _loads(value: str) -> list | dict:
    return json.loads(value or "[]")


def _cross_to_dict(record: CrossExamination) -> dict:
    return {
        "id": str(record.id),
        "inconsistencies": _loads(record.inconsistencies_json),
        "missing_information": _loads(record.missing_information_json),
        "assumptions": _loads(record.assumptions_json),
        "risks": _loads(record.risks_json),
        "clarifying_questions": _loads(record.clarifying_questions_json),
        "confidence_score": record.confidence_score,
    }


def _pain_to_dict(record: PainChainAnalysis) -> dict:
    return {
        "id": str(record.id),
        "surface_pain": _loads(record.surface_pain_json),
        "operational_pain": _loads(record.operational_pain_json),
        "financial_pain": _loads(record.financial_pain_json),
        "strategic_pain": _loads(record.strategic_pain_json),
        "emotional_pain": _loads(record.emotional_pain_json),
        "decision_pain": _loads(record.decision_pain_json),
        "root_causes": _loads(record.root_causes_json),
        "pain_to_solution_map": _loads(record.pain_to_solution_map_json),
    }
