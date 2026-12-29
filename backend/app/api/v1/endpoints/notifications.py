from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from database.connections import get_db
from app.core.security import get_current_user, get_owned_or_404
from database.models import Notification
from app.services import notification_service

router = APIRouter(prefix="/notifications", tags=["Notifications"])

@router.get("")
def get_notifications(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    return notification_service.get_notifications(db, current_user.user_id)

@router.put("/{notification_id}/read")
def mark_read(notification_id: str, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    get_owned_or_404(db, Notification, notification_id, current_user)
    notif = notification_service.mark_notification_read(db, notification_id)
    db.commit()
    return notif
