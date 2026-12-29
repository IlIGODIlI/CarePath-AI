from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel
from database.connections import get_db
from app.core.security import get_current_user, get_owned_or_404, owned_patient_id, verify_patient_ownership
from database.models import FollowUp
from app.services import followup_service

router = APIRouter(prefix="/followup", tags=["FollowUp"])

class FollowUpData(BaseModel):
    user_id: str
    plan_id: Optional[str] = None
    followup_type: Optional[str] = "GENERAL"
    scheduled_date: Optional[str] = None
    description: Optional[str] = None
    purpose: Optional[str] = None
    status: Optional[str] = "SCHEDULED"

class CompleteFollowupData(BaseModel):
    notes: Optional[str] = None

@router.post("", status_code=201)
def create_followup(data: FollowUpData, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    verify_patient_ownership(current_user, data.user_id)
    return followup_service.create_followup(db, data.model_dump())

@router.get("/{patient_id}")
def get_followups(
    patient_id: str = Depends(owned_patient_id),
    status: Optional[str] = Query(None, description="Filter by status e.g. SCHEDULED, COMPLETED, CANCELLED"),
    db: Session = Depends(get_db)
):
    return followup_service.get_followups(db, patient_id, status=status)

@router.put("/{followup_id}/complete")
def complete_followup(
    followup_id: str,
    body: Optional[CompleteFollowupData] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    get_owned_or_404(db, FollowUp, followup_id, current_user)
    notes = body.notes if body else None
    fup = followup_service.complete_followup(db, followup_id, notes=notes)
    if not fup:
        raise HTTPException(status_code=404, detail="Follow-up record not found")
    return fup
