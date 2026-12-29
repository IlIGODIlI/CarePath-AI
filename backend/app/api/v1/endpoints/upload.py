import os

from fastapi import APIRouter, Depends, UploadFile, File, Form, HTTPException
from sqlalchemy.orm import Session
from database.connections import get_db
from app.core.config import settings
from app.core.logging import logger
from app.core.security import get_current_user
from app.services import upload_service

router = APIRouter(prefix="/upload", tags=["Upload"])


async def read_limited(file: UploadFile) -> bytes:
    """Read an upload after checking its type and size."""
    extension = os.path.splitext(file.filename or "")[1].lower()
    if extension not in settings.ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(status_code=415, detail=f"Allowed types: {', '.join(settings.ALLOWED_UPLOAD_EXTENSIONS)}")
    limit = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(status_code=413, detail=f"Files can be up to {settings.MAX_UPLOAD_SIZE_MB} MB.")
    return content


@router.post("/document")
async def upload_document(
    file: UploadFile = File(...),
    category: str = Form("Medical Report"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        content = await read_limited(file)
        return upload_service.process_and_save_upload(
            session=db,
            file_bytes=content,
            filename=file.filename or "uploaded_document",
            user_id=str(current_user.user_id),
            category=category
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("upload_failed", error_type=type(e).__name__)
        raise HTTPException(status_code=500, detail="The document could not be processed.") from e

@router.post("/image")
async def upload_image(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    content = await read_limited(file)
    return upload_service.process_and_save_upload(
        session=db,
        file_bytes=content,
        filename=file.filename or "uploaded_image.png",
        user_id=str(current_user.user_id),
        category="Imaging/Scan"
    )

@router.post("/report")
async def upload_report(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    content = await read_limited(file)
    return upload_service.process_and_save_upload(
        session=db,
        file_bytes=content,
        filename=file.filename or "uploaded_report.pdf",
        user_id=str(current_user.user_id),
        category="Medical Report"
    )

@router.post("/prescription")
async def upload_prescription(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    content = await read_limited(file)
    return upload_service.process_and_save_upload(
        session=db,
        file_bytes=content,
        filename=file.filename or "uploaded_prescription.pdf",
        user_id=str(current_user.user_id),
        category="Prescription"
    )
