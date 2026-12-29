"""Runs the CarePath agent graph for the API.

The graph itself lives in ``src/agents``. This module builds its input and reads its output,
so every endpoint uses the same field names.
"""
import uuid
from typing import Any, Dict, List, Optional

from src.agents.graph import carepath_graph
from src.agents.state import UrgencyLevel


def initial_state(
    patient_id: str,
    complaint: str,
    session_id: Optional[str] = None,
    historical_context: Optional[List[Dict[str, Any]]] = None,
    previous_analysis: Optional[Dict[str, Any]] = None,
    image_urls: Optional[List[str]] = None,
    doc_urls: Optional[List[str]] = None,
) -> Dict[str, Any]:
    files = [(url, "IMAGE") for url in image_urls or []] + [(url, "DOCUMENT") for url in doc_urls or []]
    return {
        "encounter_id": session_id or str(uuid.uuid4()),
        "patient_id": patient_id,
        "request_type": "symptom",
        "chief_complaint": complaint,
        "symptoms_duration": None,
        "symptoms_severity": None,
        "attachments": [
            {"attachment_id": str(uuid.uuid4()), "file_type": kind, "file_url": url, "processed": False}
            for url, kind in files
        ],
        "historical_context": historical_context or [],
        "previous_analysis": previous_analysis,
        "structured_symptoms": [],
        "patient_timeline": [],
        "clinical_hypotheses": [],
        "confidence_score": 0.0,
        "urgency_level": UrgencyLevel.ROUTINE,
        "is_emergency": False,
        "execution_history": [],
    }


def read_result(state: Dict[str, Any]) -> Dict[str, Any]:
    """Turn a finished state into plain values for storing and showing."""
    referral = state.get("referral_details") or {}
    urgency = state.get("urgency_level") or UrgencyLevel.ROUTINE
    urgency = getattr(urgency, "value", str(urgency))
    if state.get("is_emergency"):
        urgency = UrgencyLevel.EMERGENCY.value
    elif referral.get("urgency"):
        urgency = referral["urgency"]
    specialty = state.get("recommended_specialty")
    rationale = state.get("specialist_rationale") or ""
    if state.get("is_emergency"):
        summary = "Emergency signs were reported. Get emergency medical help now. " + (state.get("emergency_reasoning") or "")
    elif specialty:
        summary = f"Suggested specialist: {specialty} ({urgency}). {rationale}"
    else:
        summary = "There isn't enough information to suggest a specialist. Please see a healthcare professional."
    return {
        "hypotheses": state.get("clinical_hypotheses") or [],
        "confidence": state.get("confidence_score") or 0.0,
        "urgency": urgency,
        "is_emergency": bool(state.get("is_emergency")),
        "specialty": specialty,
        "rationale": rationale,
        "care_plan": state.get("patient_care_plan") or [],
        "missing_information": state.get("missing_info_queries") or [],
        "summary": summary.strip(),
    }


async def run_carepath_agents(session_id: str, patient_id: str, raw_prompt: str,
                              image_urls: list = None, doc_urls: list = None) -> dict:
    """Run the whole workflow and return its final state."""
    return await carepath_graph.ainvoke(
        initial_state(patient_id, raw_prompt, session_id, image_urls=image_urls, doc_urls=doc_urls)
    )


async def stream_carepath_agents(session_id: str, patient_id: str, raw_prompt: str,
                                 image_urls: list = None, doc_urls: list = None):
    """Yield each agent's changes as it finishes."""
    state = initial_state(patient_id, raw_prompt, session_id, image_urls=image_urls, doc_urls=doc_urls)
    async for event in carepath_graph.astream(state):
        yield event
