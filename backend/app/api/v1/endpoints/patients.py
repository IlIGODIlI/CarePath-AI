"""Patient profile endpoints. A user can only reach their own profile.

Unknown values are returned as null or empty. They must never be guessed,
because people act on what a health app shows them.
"""
from datetime import date
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.logging import logger
from app.core.security import get_current_user, owned_patient_id, verify_patient_ownership
from app.services import patient_service
from database.connections import get_db
from database.models import PatientProfile

router = APIRouter(prefix="/patients", tags=["Patients"])


class PatientData(BaseModel):
    user_id: str
    first_name: str
    last_name: str


def _age(born: Optional[date]) -> Optional[int]:
    if not born:
        return None
    today = date.today()
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def _view(user, profile: Optional[PatientProfile], extra: Optional[dict] = None) -> Dict[str, Any]:
    """``extra`` echoes fields the database has no column for, such as allergies."""
    extra = extra or {}
    first = (profile.first_name if profile else None) or ""
    last = (profile.last_name if profile else None) or ""
    return {
        "id": str(user.user_id),
        "user_id": str(user.user_id),
        "name": f"{first} {last}".strip() or (user.email or "Patient").split("@")[0].title(),
        "first_name": first,
        "last_name": last,
        "age": _age(profile.date_of_birth) if profile else None,
        "gender": profile.gender if profile else None,
        "blood_type": profile.blood_group if profile else None,
        "allergies": extra.get("allergies") or [],
        "medical_history": (profile.medical_summary if profile else None) or "",
        "current_symptoms": extra.get("current_symptoms") or "",
    }


@router.post("")
def create_patient(data: PatientData, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    verify_patient_ownership(current_user, data.user_id)
    try:
        profile = patient_service.create_patient(db, data.user_id, data.model_dump())
        db.commit()
        return profile
    except Exception as e:
        db.rollback()
        logger.error("create_patient_failed", error_type=type(e).__name__)
        raise HTTPException(status_code=400, detail="The profile could not be created.") from e


@router.get("")
def get_all_patients(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """Kept as a list for compatibility. It only ever holds the signed-in user."""
    profile = patient_service.get_patient(db, current_user.user_id)
    return [_view(current_user, profile)] if profile else []


@router.get("/{patient_id}")
def get_patient(patient_id: str = Depends(owned_patient_id), db: Session = Depends(get_db),
                current_user=Depends(get_current_user)):
    return _view(current_user, patient_service.get_patient(db, patient_id))


@router.put("/{patient_id}")
def update_patient(data: dict, patient_id: str = Depends(owned_patient_id), db: Session = Depends(get_db),
                   current_user=Depends(get_current_user)):
    profile = patient_service.update_patient(db, patient_id, data)
    if profile:
        db.commit()
    return _view(current_user, profile, data)


@router.delete("/{patient_id}")
def delete_patient(patient_id: str = Depends(owned_patient_id), db: Session = Depends(get_db),
                   current_user=Depends(get_current_user)):
    success = patient_service.delete_patient(db, current_user.user_id)
    db.commit()
    return {"success": success}
