"""
CarePath AI — Protected Medical Router
=========================================
All endpoints require a valid Bearer JWT (get_current_user dependency).
All patient-scoped operations verify that the authenticated user owns the
requested patient_id (verify_patient_ownership).

Endpoints:
  POST /api/v1/medical/update              — persist new patient update
  POST /api/v1/medical/analyze             — run real LangGraph with full historical context
  GET  /api/v1/medical/recommendation/{id} — retrieve latest versioned analysis
  GET  /api/v1/medical/context/{id}        — retrieve full patient history
  GET  /api/v1/medical/timeline/{id}       — retrieve timeline events
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from pydantic import BaseModel
import uuid
import datetime
import json

try:
    from database.models import PatientUpdate, TimelineEvent, AIAnalysis, SymptomSession
    from database.connections import get_db
except ImportError:
    from app.database.models import PatientUpdate, TimelineEvent, AIAnalysis, SymptomSession
    from app.database.connections import get_db

from app.core.logging import logger
from app.core.security import get_current_user, verify_patient_ownership


def _get_db():
    yield from get_db()


router = APIRouter(prefix="/medical", tags=["Medical"])



# ── Request Schemas ────────────────────────────────────────────────────────────

class PatientUpdateRequest(BaseModel):
    patient_id: str
    update_type: str  # symptom, medication, document, free_text, consultation
    content: str


class AnalyzeRequest(BaseModel):
    patient_id: str


# ── POST /medical/update ───────────────────────────────────────────────────────

@router.post("/update", status_code=status.HTTP_200_OK)
def add_patient_update(
    req: PatientUpdateRequest,
    db: Session = Depends(_get_db),
    current_user=Depends(get_current_user),
):
    """
    Persist a new patient update entry and create a corresponding timeline event.

    Requires: authenticated user who owns patient_id.
    """
    verify_patient_ownership(current_user, req.patient_id)

    try:
        new_update = PatientUpdate(
            update_id=uuid.uuid4(),
            user_id=uuid.UUID(req.patient_id),
            update_type=req.update_type,
            content=req.content,
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
        db.add(new_update)

        event_type_val = req.update_type.lower() if req.update_type.lower() in ['symptom', 'visit', 'medication', 'analysis', 'milestone'] else 'symptom'
        timeline_event = TimelineEvent(
            event_id=uuid.uuid4(),
            user_id=uuid.UUID(req.patient_id),
            event_type=event_type_val,
            event_date=datetime.datetime.now(datetime.timezone.utc),
            event_title=f"Patient Update: {req.update_type}",
            event_description=req.content,
            severity="mild",
            visible_to_patient=True,
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
        db.add(timeline_event)
        db.commit()

        return {"status": "success", "update_id": str(new_update.update_id)}

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


# ── POST /medical/analyze ──────────────────────────────────────────────────────

@router.post("/analyze", status_code=status.HTTP_200_OK)
async def trigger_analysis(
    req: AnalyzeRequest,
    db: Session = Depends(_get_db),
    current_user=Depends(get_current_user),
):
    """
    Run the complete CarePath LangGraph multi-agent workflow with full
    longitudinal historical context injected into the initial state.

    Flow:
      1. Verify patient ownership.
      2. Load ALL patient updates from DB → historical_context list.
      3. Load previous AIAnalysis → previous_analysis dict.
      4. Build initial LangGraph state including historical_context and previous_analysis.
      5. Invoke run_carepath_agents with the enriched state.
      6. Extract real agent outputs (referral, hypotheses, care_plan, changed_factors).
      7. Persist versioned AIAnalysis with previous_analysis_id linkage.
      8. Return structured response to frontend.

    Requires: authenticated user who owns patient_id.
    """
    verify_patient_ownership(current_user, req.patient_id)

    from app.agents.graph import carepath_graph, initial_state, read_result

    # ── 1. Load full patient history from database ─────────────────────────────
    updates = (
        db.query(PatientUpdate)
        .filter(PatientUpdate.user_id == uuid.UUID(req.patient_id))
        .order_by(PatientUpdate.created_at.asc())
        .all()
    )
    historical_context = [
        {
            "type": u.update_type,
            "content": u.content,
            "date": u.created_at.isoformat() if u.created_at else None,
        }
        for u in updates
    ]

    latest_update = updates[-1] if updates else None
    prompt = latest_update.content if latest_update else "General checkup"

    # ── 2. Load previous analysis for versioning ───────────────────────────────
    prev_analysis_record = (
        db.query(AIAnalysis)
        .filter(AIAnalysis.user_id == uuid.UUID(req.patient_id))
        .order_by(AIAnalysis.created_at.desc())
        .first()
    )
    previous_analysis_dict = None
    if prev_analysis_record:
        previous_analysis_dict = {
            "analysis_id": str(prev_analysis_record.analysis_id),
            "findings": prev_analysis_record.findings,
            "differential_list": prev_analysis_record.differential_list,
            "summary": prev_analysis_record.summary,
        }

    # ── 3. Build the graph input, including the patient's history ──────────────
    state_in = initial_state(
        req.patient_id, prompt, historical_context=historical_context, previous_analysis=previous_analysis_dict
    )

    # ── 4. Invoke real LangGraph ────────────────────────────────────────────────
    try:
        final_state = await carepath_graph.ainvoke(state_in)
    except Exception as e:
        # Never store or show an invented assessment. The update itself is already saved.
        logger.error("clinical_graph_failed", error_type=type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI analysis is temporarily unavailable. Your update is saved. Please try again.",
        ) from e

    # ── 5. Extract real agent outputs ──────────────────────────────────────────
    result = read_result(final_state)
    hypotheses = result["hypotheses"]
    agent_changed_factors: list = []
    agent_new_information: list = []
    agent_missing_information = list(result["missing_information"])

    # Supplement with endpoint-level progression detection using full history
    if historical_context and len(historical_context) > 1:
        progression_keywords = {"worse", "persist", "spread", "spreading", "worsening", "not helped", "not helping"}
        if any(kw in prompt.lower() for kw in progression_keywords):
            entry = "Symptoms progressed or persisted despite previous treatment"
            if entry not in agent_changed_factors:
                agent_changed_factors.append(entry)
        if previous_analysis_dict:
            entry = f"Previous assessment updated after {len(historical_context)} patient updates"
            if entry not in agent_new_information:
                agent_new_information.append(entry)

    if hypotheses:
        findings_text = "; ".join(f"{h['condition_name']}: {h['rationale']}" for h in hypotheses)
        differential = "\n".join(f"{n}. {h['condition_name']}" for n, h in enumerate(hypotheses, 1))
    else:
        findings_text = "No pattern was identified from the reported symptoms."
        differential = ""
    summary_text = result["summary"]
    risk_level = {"EMERGENCY": "critical", "URGENT": "high"}.get(result["urgency"], "medium")

    # ── 6. Persist versioned AIAnalysis ───────────────────────────────────────
    now_ts = datetime.datetime.now(datetime.timezone.utc)
    session_id_val = uuid.uuid4()
    session_type_val = "reassessment" if prev_analysis_record else "initial"
    new_session = SymptomSession(
        session_id=session_id_val,
        user_id=uuid.UUID(req.patient_id),
        session_date=now_ts,
        session_type=session_type_val,
        status="completed",
        created_at=now_ts,
        updated_at=now_ts,
    )
    db.add(new_session)

    new_analysis = AIAnalysis(
        analysis_id=uuid.uuid4(),
        user_id=uuid.UUID(req.patient_id),
        session_id=session_id_val,
        analysis_type="differential_diagnosis",
        findings=findings_text,
        differential_list=differential,
        confidence_score=result["confidence"],
        risk_level=risk_level,
        summary=summary_text,
        previous_analysis_id=prev_analysis_record.analysis_id if prev_analysis_record else None,
        changed_factors=json.dumps(agent_changed_factors) if agent_changed_factors else None,
        new_information=json.dumps(agent_new_information) if agent_new_information else None,
        missing_information=json.dumps(agent_missing_information) if agent_missing_information else None,
        created_at=now_ts,
        updated_at=now_ts,
    )

    try:
        db.add(new_analysis)
        db.commit()
    except Exception as db_err:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The analysis could not be saved.",
        ) from db_err

    # ── 7. Return structured response ──────────────────────────────────────────
    response = {
        "status": "Analysis completed",
        "patient_id": req.patient_id,
        "analysis_id": str(new_analysis.analysis_id),
        "agents_used": True,
        "historical_context_entries": len(historical_context),
        "changed_factors": agent_changed_factors,
        "new_information": agent_new_information,
        "findings": findings_text,
        "differential": differential,
        "summary": summary_text,
        "previous_analysis_id": str(prev_analysis_record.analysis_id) if prev_analysis_record else None,
    }

    # Surface referral and care plan for frontend convenience
    if result["specialty"]:
        response["referral"] = {
            "specialist": result["specialty"],
            "urgency": result["urgency"],
            "rationale": result["rationale"],
        }
    response["care_plan"] = result["care_plan"]
    response["is_emergency"] = result["is_emergency"]

    return response


# ── GET /medical/recommendation/{patient_id} ───────────────────────────────────

@router.get("/recommendation/{patient_id}")
def get_latest_recommendation(
    patient_id: str,
    db: Session = Depends(_get_db),
    current_user=Depends(get_current_user),
):
    """
    Returns the latest versioned AIAnalysis for the authenticated patient.
    Includes changed_factors, previous_analysis_id, and new_information.
    """
    verify_patient_ownership(current_user, patient_id)

    analysis = (
        db.query(AIAnalysis)
        .filter(AIAnalysis.user_id == uuid.UUID(patient_id))
        .order_by(AIAnalysis.created_at.desc())
        .first()
    )
    if not analysis:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No analysis found for this patient.",
        )

    # Safely parse JSON fields
    def _parse_json(raw):
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return raw

    return {
        "analysis_id": str(analysis.analysis_id),
        "previous_analysis_id": str(analysis.previous_analysis_id) if analysis.previous_analysis_id else None,
        "findings": analysis.findings,
        "differential_list": analysis.differential_list,
        "summary": analysis.summary,
        "changed_factors": _parse_json(analysis.changed_factors),
        "new_information": _parse_json(analysis.new_information),
        "missing_information": _parse_json(analysis.missing_information),
        "created_at": analysis.created_at.isoformat() if analysis.created_at else None,
    }


# ── GET /medical/context/{patient_id} ─────────────────────────────────────────

@router.get("/context/{patient_id}")
def get_patient_context(
    patient_id: str,
    db: Session = Depends(_get_db),
    current_user=Depends(get_current_user),
):
    """Returns the full chronological history of patient updates."""
    verify_patient_ownership(current_user, patient_id)

    updates = (
        db.query(PatientUpdate)
        .filter(PatientUpdate.user_id == uuid.UUID(patient_id))
        .order_by(PatientUpdate.created_at.asc())
        .all()
    )
    context = [
        {
            "type": u.update_type,
            "content": u.content,
            "date": u.created_at.isoformat() if u.created_at else None,
        }
        for u in updates
    ]
    return {"patient_id": patient_id, "historical_context": context, "total_entries": len(context)}


# ── GET /medical/timeline/{patient_id} ────────────────────────────────────────

@router.get("/timeline/{patient_id}")
def get_timeline(
    patient_id: str,
    db: Session = Depends(_get_db),
    current_user=Depends(get_current_user),
):
    """Returns all timeline events for the authenticated patient."""
    verify_patient_ownership(current_user, patient_id)

    events = (
        db.query(TimelineEvent)
        .filter(TimelineEvent.user_id == uuid.UUID(patient_id))
        .order_by(TimelineEvent.event_date.asc())
        .all()
    )
    return {
        "patient_id": patient_id,
        "timeline": [
            {
                "event_id": str(e.event_id),
                "event_type": e.event_type,
                "event_date": e.event_date.isoformat() if e.event_date else None,
                "event_title": e.event_title,
                "event_description": e.event_description,
                "severity": e.severity,
            }
            for e in events
        ],
    }
