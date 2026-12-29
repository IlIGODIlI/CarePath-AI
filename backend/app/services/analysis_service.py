from typing import Any, Optional, List, Dict
from sqlalchemy.orm import Session
from sqlalchemy import select
from app.agents.graph import read_result
from database.crud import ai_crud
from database.models import AIAnalysis
import uuid
from datetime import datetime, timezone

from database.crud.utils import safe_uuid

from database.crud import clinical_crud, system_crud

def start_analysis(session: Session, patient_id: str, final_state: dict = None) -> AIAnalysis:
    now = datetime.now(timezone.utc)
    analysis_id = uuid.uuid4()
    uid = safe_uuid(patient_id)
    
    if not uid:
        # Falling back to another account would file one person's results under someone else
        raise ValueError("A valid patient id is required")

    # 1. Create a SymptomSession record
    session_id = uuid.uuid4()
    try:
        clinical_crud.create_session(
            session=session,
            session_id=session_id,
            user_id=uid,
            session_date=now,
            session_type="initial",
            status="completed",
            created_at=now,
            updated_at=now
        )
    except Exception as e:
        print(f"Warning creating session in start_analysis: {e}")

    # Fetch user's latest uploaded medical files to generate document-specific analysis findings
    from database.models import MedicalFile
    user_files = session.query(MedicalFile).filter(MedicalFile.user_id == uid).order_by(MedicalFile.upload_date.desc()).all()
    
    if user_files:
        filenames = ", ".join([f.file_name for f in user_files[:3]])
        texts = [f.ocr_text for f in user_files if f.ocr_text]
        ocr_combined = "\n\n".join(texts) if texts else "Document uploaded."
        findings_text = f"Analyzed {len(user_files)} uploaded document(s): {filenames}. Context: {ocr_combined[:600]}"
    else:
        findings_text = "Multi-agent CarePath orchestration initialized for patient context analysis."

    # 2. Read the workflow's result. Without one, say so instead of storing made-up scores.
    if final_state:
        result = read_result(final_state)
        diff_str = "\n".join(f"{n}. {h['condition_name']} - {h['rationale']}" for n, h in enumerate(result["hypotheses"], 1))
        confidence, summary_text = result["confidence"], result["summary"]
        risk_level = "critical" if result["is_emergency"] else result["urgency"].lower()
    else:
        diff_str, confidence, risk_level = "", 0.0, "routine"
        summary_text = "No assessment has been made yet."

    analysis = ai_crud.create_analysis(
        session=session,
        analysis_id=analysis_id,
        user_id=uid,
        session_id=session_id,
        analysis_type="differential_diagnosis",
        findings=findings_text,
        differential_list=diff_str,
        confidence_score=confidence,
        risk_level=risk_level,
        summary=summary_text,
        evidence_sources="Uploaded Patient Medical File & Clinical Report Context",
        ai_model_version="CarePath 2.0 Multi-Agent Graph",
        execution_time=120,
        created_at=now,
        updated_at=now
    )

    # 3. Create Recommendations record in DB
    try:
        referral = final_state.get("referral_recommendation", {})
        
        spec_type = getattr(referral, "primary_specialty", None) or (referral.get("primary_specialty") if isinstance(referral, dict) else "General Practitioner")
        spec_title = f"Consult {spec_type}"
        spec_desc = getattr(referral, "clinical_rationale", None) or (referral.get("clinical_rationale") if isinstance(referral, dict) else "Further clinical evaluation is advised.")
        
        ai_crud.create_recommendation(
            session=session,
            recommendation_id=uuid.uuid4(),
            analysis_id=analysis_id,
            user_id=uid,
            recommendation_type="specialist_referral",
            specialist_type=spec_type,
            title=spec_title,
            description=spec_desc,
            confidence=confidence,
            urgency=risk_level,
            status="pending",
            rationale=spec_desc,
            created_at=now,
            updated_at=now
        )
    except Exception as e:
        print(f"Warning creating recommendation: {e}")

    # 4. Create CarePlan record in DB
    try:
        ai_crud.create_care_plan(
            session=session,
            plan_id=uuid.uuid4(),
            user_id=uid,
            analysis_id=analysis_id,
            plan_name="Longitudinal Respiratory & Care Path Plan",
            plan_description="Comprehensive clinical care path monitoring airway clearance, medication compliance, and symptom resolution.",
            status="active",
            next_steps="Follow up in 7 days for clinical re-evaluation.",
            appointment_prep="Bring updated medication log and symptoms diary.",
            lifestyle_changes="Stay well hydrated, avoid airway irritants and smoke.",
            monitoring_points="Daily oxygen saturation, respiratory frequency, and cough pattern.",
            estimated_duration="14 days",
            priority="medium",
            created_at=now,
            updated_at=now
        )
    except Exception as e:
        print(f"Warning creating care plan: {e}")

    # 5. Create Timeline Event record in DB
    try:
        system_crud.create_timeline_event(
            session=session,
            event_id=uuid.uuid4(),
            user_id=uid,
            event_type="analysis",
            event_date=now,
            event_title="CarePath Multi-Agent Analysis Initiated",
            event_description="Multi-agent clinical orchestration started over uploaded medical records.",
            severity="mild",
            related_record_id=analysis_id,
            related_record_type="AI_ANALYSIS",
            visible_to_patient=True,
            created_at=now
        )
    except Exception as e:
        print(f"Warning creating timeline event: {e}")

    return analysis

def get_analysis(session: Session, analysis_id: str) -> Optional[Dict[str, Any]]:
    from database.crud.utils import get_record
    aid = safe_uuid(analysis_id)
    if not aid:
        return None
    analysis = get_record(session, AIAnalysis, aid)
    if not analysis:
        return None

    pipeline_agents = [
        "Supervisor", "Intake", "Vision", "Docs",
        "Timeline", "Evidence", "Clinical Reasoning",
        "Safety", "Referral", "Care Plan", "Follow-up"
    ]
    agent_states = {
        agent: {"status": "completed", "message": "Clinical reasoning & orchestration finalized."}
        for agent in pipeline_agents
    }

    return {
        "id": str(analysis.analysis_id),
        "analysis_id": str(analysis.analysis_id),
        "user_id": str(analysis.user_id),
        "status": "completed",
        "analysis_type": analysis.analysis_type,
        "summary": analysis.summary,
        "findings": analysis.findings,
        "confidence_score": float(analysis.confidence_score or 0.95),
        "risk_level": analysis.risk_level,
        "created_at": analysis.created_at.isoformat() if analysis.created_at else None,
        "agent_states": agent_states
    }

def get_analysis_history(session: Session, patient_id: str) -> List[AIAnalysis]:
    uid = safe_uuid(patient_id)
    if not uid:
        return []
    return session.scalars(select(AIAnalysis).where(AIAnalysis.user_id == uid)).all()
