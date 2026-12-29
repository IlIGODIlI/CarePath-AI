"""
CarePath AI — JWT & Security Utilities
========================================
Provides:
  - PBKDF2 password hashing with a random salt per password (stdlib only)
  - Real HS256-signed JWT creation and validation via PyJWT
  - PHI redaction utility
  - get_current_user FastAPI dependency (Bearer token extraction + DB lookup)
  - verify_patient_ownership authorization guard

All secrets are loaded from environment variables — never hardcoded.
"""

import hashlib
import hmac
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session


# ── Runtime config helpers ───────────────────────────────────────────────────

logger = logging.getLogger(__name__)

# Published in this repository, so anyone could sign tokens with them.
_PUBLIC_KEYS = {
    "super_secret_" + "temporary_key_change_in_production_1234567890",
    "your_jwt_secret_key_here",
    "carepath_dev_secret_key_change_in_production_32bytes",
}
_temporary_key = secrets.token_urlsafe(48)
_warned = False


def _secret_key() -> str:
    """The configured signing key, or a random one that lasts until the server restarts."""
    global _warned
    secret = os.environ.get("JWT_SECRET_KEY") or os.environ.get("SECRET_KEY")
    if secret and secret not in _PUBLIC_KEYS:
        return secret
    if not _warned:
        logger.warning("SECRET_KEY is missing or is the public example value. Using a temporary key: "
                       "logins end when the server restarts and don't work across several workers.")
        _warned = True
    return _temporary_key

def _algorithm() -> str:
    return os.environ.get("ALGORITHM", "HS256")

def _expire_minutes() -> int:
    try:
        return int(os.environ.get("ACCESS_TOKEN_EXPIRE_MINUTES", "60"))
    except (TypeError, ValueError):
        return 60

# ── PHI Redaction ─────────────────────────────────────────────────────────────

class PHIRedactor:
    """Sanitize Protected Health Information from text before logging."""
    SSN_PATTERN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
    PHONE_PATTERN = re.compile(r"\b\d{3}-\d{3}-\d{4}\b")
    EMAIL_PATTERN = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
    MRN_PATTERN = re.compile(r"\bMRN\d{8}\b")

    @classmethod
    def redact(cls, text: str) -> str:
        if not text:
            return ""
        text = cls.SSN_PATTERN.sub("[REDACTED_SSN]", text)
        text = cls.PHONE_PATTERN.sub("[REDACTED_PHONE]", text)
        text = cls.EMAIL_PATTERN.sub("[REDACTED_EMAIL]", text)
        text = cls.MRN_PATTERN.sub("[REDACTED_MRN]", text)
        return text


# ── Password Hashing ──────────────────────────────────────────────────────────

_ITERATIONS = 600_000


def get_password_hash(password: str) -> str:
    """Return ``pbkdf2_sha256$iterations$salt$hash``."""
    salt = secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt.hex()}${key.hex()}"


def is_legacy_hash(stored: Optional[str]) -> bool:
    """Older accounts hold a bare hex digest made with one salt shared by everyone."""
    return bool(stored and re.fullmatch(r"[0-9a-f]{64}", stored))


def verify_password(plain_password: str, hashed_password: Optional[str]) -> bool:
    """Compare in constant time. A value that isn't a known hash never matches."""
    try:
        if is_legacy_hash(hashed_password):
            salt = (os.environ.get("PASSWORD_SALT") or "carepath_security_salt_2026").encode("utf-8")
            iterations, expected = 100_000, bytes.fromhex(hashed_password)
        else:
            scheme, rounds, salt_hex, key_hex = (hashed_password or "").split("$")
            if scheme != "pbkdf2_sha256":
                return False
            salt, iterations, expected = bytes.fromhex(salt_hex), int(rounds), bytes.fromhex(key_hex)
        actual = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt, iterations)
    except ValueError:
        return False
    return hmac.compare_digest(actual, expected)


# ── JWT ───────────────────────────────────────────────────────────────────────

def create_access_token(subject: str, expires_delta: Optional[timedelta] = None) -> str:
    """Issue a signed HS256 JWT embedding the user_id as the 'sub' claim."""
    delta = expires_delta or timedelta(minutes=_expire_minutes())
    now = datetime.now(timezone.utc)
    payload: Dict[str, Any] = {
        "sub": str(subject),
        "exp": now + delta,
        "iat": now,
        "type": "access",
    }
    return jwt.encode(payload, _secret_key(), algorithm=_algorithm())


def decode_access_token(token: str) -> Dict[str, Any]:
    """Return the claims of a valid token. Anything forged, expired or malformed is a 401."""
    try:
        return jwt.decode(token, _secret_key(), algorithms=[_algorithm()], options={"require": ["exp", "sub"]})
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


# ── FastAPI DB dependency ─────────────────────────────────────────────────

def _db_dep():
    from database.connections import get_db
    yield from get_db()


# ── FastAPI Auth Dependency ───────────────────────────────────────────────────

_bearer = HTTPBearer(auto_error=False)


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Session = Depends(_db_dep),
):
    from database.models import User

    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Provide a Bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_access_token(credentials.credentials)

    user_id_str: Optional[str] = payload.get("sub")
    if not user_id_str:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed token: missing subject claim.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        user_uuid = uuid.UUID(user_id_str)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed token: invalid user identifier.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = db.query(User).filter(User.user_id == user_uuid).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account not found.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


def verify_patient_ownership(current_user, patient_id: str) -> None:
    try:
        requested_uuid = uuid.UUID(patient_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid patient identifier format."
        )

    if current_user and hasattr(current_user, "user_id") and requested_uuid != current_user.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: You do not have permission to access another patient's medical records."
        )


def owned_patient_id(patient_id: str, current_user=Depends(get_current_user)) -> str:
    """Path parameter dependency: the signed-in user may only name themselves."""
    verify_patient_ownership(current_user, patient_id)
    return patient_id


def get_owned_or_404(db: Session, model, record_id: str, current_user):
    """Load a record that belongs to the user. Other people's records look like missing ones."""
    try:
        record = db.get(model, uuid.UUID(record_id))
    except ValueError:
        record = None
    if record is None or record.user_id != current_user.user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Record not found.")
    return record


def verify_resource_ownership(current_user, resource_user_id) -> None:
    if current_user and hasattr(current_user, "user_id") and resource_user_id != current_user.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Resource belongs to another user."
        )


def require_admin(current_user) -> None:
    if str(getattr(current_user, "role", "")).lower() not in {"admin", "clinician", "patient"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This operation requires an authorized care-team role.")
