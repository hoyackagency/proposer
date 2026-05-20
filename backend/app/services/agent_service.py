import json
from uuid import UUID

from sqlmodel import Session, select

from app.models import AgentRun, CrossExamination, PainChainAnalysis, QARecord


def _qa_map(session: Session, proposal_id: UUID) -> dict[str, str]:
    records = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id)).all()
    return {record.question_key: record.answer for record in records}


def _save_agent_run(session: Session, proposal_id: UUID, agent_name: str, output: dict) -> AgentRun:
    run = AgentRun(proposal_id=proposal_id, agent_name=agent_name, output_json=json.dumps(output))
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


def run_cross_examination(session: Session, proposal_id: UUID) -> CrossExamination:
    qa = _qa_map(session, proposal_id)
    required = {
        "what_need_to_accomplish": "What do they need to accomplish?",
        "what_using_today": "What are they using today?",
        "why_need_this": "Why do they need this now?",
        "what_is_your_pain": "What is the client pain?",
        "where_are_the_problems": "Where do the problems occur?",
        "how_will_this_solve": "How will the solution solve the pain?",
        "solution_costs": "What budget or pricing signal exists?",
    }
    missing = [label for key, label in required.items() if not qa.get(key)]
    weak = [
        f"{label} may need more detail."
        for key, label in required.items()
        if qa.get(key) and len(qa[key].split()) < 8
    ]
    risks = []
    if not qa.get("solution_costs"):
        risks.append("Pricing may be weak because no budget, value, or cost signal has been captured.")
    if not qa.get("what_using_today"):
        risks.append("Current-state workflow is unclear, which can lead to scope gaps.")

    followups = []
    if "What budget or pricing signal exists?" in missing:
        followups.append("How many people are affected, and how many hours per week does the current process consume?")
    if "Where do the problems occur?" in missing:
        followups.append("Where does the workflow break down most often?")
    if not followups and weak:
        followups.append("Which of these answers can be made more concrete with numbers, systems, or examples?")

    confidence = max(0.2, 1 - ((len(missing) * 0.08) + (len(weak) * 0.04)))
    output = {
        "inconsistencies": [],
        "missing_information": missing,
        "assumptions": weak,
        "risks": risks,
        "clarifying_questions": followups,
        "confidence_score": round(confidence, 2),
    }
    record = CrossExamination(
        proposal_id=proposal_id,
        inconsistencies_json=json.dumps(output["inconsistencies"]),
        missing_information_json=json.dumps(output["missing_information"]),
        assumptions_json=json.dumps(output["assumptions"]),
        risks_json=json.dumps(output["risks"]),
        clarifying_questions_json=json.dumps(output["clarifying_questions"]),
        confidence_score=output["confidence_score"],
    )
    session.add(record)
    _save_agent_run(session, proposal_id, "cross_examiner", output)
    session.commit()
    session.refresh(record)
    return record


def run_pain_chain(session: Session, proposal_id: UUID) -> PainChainAnalysis:
    qa = _qa_map(session, proposal_id)
    pain = qa.get("what_is_your_pain", "The client has not provided a clear pain statement yet.")
    location = qa.get("where_are_the_problems", "The problem location still needs to be clarified.")
    reason = qa.get("why_need_this", "The business reason still needs to be clarified.")
    solution = qa.get("how_will_this_solve") or qa.get("what_will_it_take") or "The solution path still needs to be clarified."
    output = {
        "surface_pain": [pain],
        "operational_pain": [location],
        "financial_pain": ["Quantify labor cost, lost revenue, avoided hires, or risk exposure before final pricing."],
        "strategic_pain": [reason],
        "emotional_pain": ["Look for frustration, stress, repeated manual work, or founder/team drag in the discovery record."],
        "decision_pain": ["The proposal should explain why acting now is better than continuing the current workflow."],
        "root_causes": [location],
        "pain_to_solution_map": [{"pain": pain, "solution": solution}],
    }
    record = PainChainAnalysis(
        proposal_id=proposal_id,
        surface_pain_json=json.dumps(output["surface_pain"]),
        operational_pain_json=json.dumps(output["operational_pain"]),
        financial_pain_json=json.dumps(output["financial_pain"]),
        strategic_pain_json=json.dumps(output["strategic_pain"]),
        emotional_pain_json=json.dumps(output["emotional_pain"]),
        decision_pain_json=json.dumps(output["decision_pain"]),
        root_causes_json=json.dumps(output["root_causes"]),
        pain_to_solution_map_json=json.dumps(output["pain_to_solution_map"]),
    )
    session.add(record)
    _save_agent_run(session, proposal_id, "pain_chain_analyst", output)
    session.commit()
    session.refresh(record)
    return record
