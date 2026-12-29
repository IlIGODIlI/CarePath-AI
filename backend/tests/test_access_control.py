"""Who can reach what. These run against the real API with a throwaway database."""
import hashlib
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.app.main import app  # noqa: E402
from app.core import security  # noqa: E402
from database.connections import Base, get_db  # noqa: E402
from database.models import AIAnalysis, MedicalFile, Medication, Notification, PatientProfile, User  # noqa: E402

PUBLIC = {"/", "/health", "/api/v1/auth/login", "/api/v1/auth/register", "/api/v1/agents/specs"}
NOW = datetime.now(timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[security._db_dep] = lambda: session
    yield session
    app.dependency_overrides.clear()
    session.close()


@pytest.fixture
def client(db, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # uploads are written relative to the working folder
    return TestClient(app)


def add_user(db, email, password="correct horse battery"):
    user = User(user_id=uuid.uuid4(), email=email, password_hash=security.get_password_hash(password),
                role="patient", account_status="active", created_at=NOW, updated_at=NOW)
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def alice(db):
    return add_user(db, "alice@example.com")


@pytest.fixture
def bob(db):
    return add_user(db, "bob@example.com")


def login(user):
    return {"Authorization": f"Bearer {security.create_access_token(str(user.user_id))}"}


PROTECTED = sorted(
    (method.upper(), path)
    for path, methods in app.openapi()["paths"].items() if path not in PUBLIC
    for method in methods
)


def test_the_route_list_is_not_empty():
    assert len(PROTECTED) > 35


@pytest.mark.parametrize("method,path", PROTECTED)
def test_every_other_route_needs_a_login(client, method, path):
    url = re.sub(r"\{\w+\}", str(uuid.uuid4()), path)
    assert client.request(method, url).status_code == 401


def test_made_up_and_forged_tokens_are_refused(client, alice):
    expired = security.create_access_token(str(alice.user_id), timedelta(seconds=-1))
    claims = {"sub": str(alice.user_id), "exp": NOW + timedelta(hours=1)}
    published_key = "carepath_dev_secret_key_change_in_production_32bytes"
    for token in ("access_token_x", f"access_token_{alice.user_id}", "demo_token", expired,
                  jwt.encode(claims, published_key, algorithm="HS256"),
                  security.create_access_token("not-a-uuid"),
                  security.create_access_token(str(uuid.uuid4()))):
        response = client.get("/api/v1/auth/profile", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401, token


def test_published_key_is_never_used_for_signing(monkeypatch):
    for key in security._PUBLIC_KEYS:
        monkeypatch.setenv("SECRET_KEY", key)
        monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
        assert security._secret_key() != key


@pytest.mark.parametrize("password", ["test123", "sable781", "demo123", "wrong"])
def test_no_password_works_for_every_account(client, alice, password):
    for email in (alice.email, "demo@carepath.ai", "nobody@example.com"):
        response = client.post("/api/v1/auth/login", json={"email": email, "password": password})
        assert response.status_code == 401


def test_register_then_login(client):
    body = {"email": "new@example.com", "password": "correct horse battery"}
    assert client.post("/api/v1/auth/register", json=body).status_code == 201
    assert client.post("/api/v1/auth/register", json=body).status_code == 409
    token = client.post("/api/v1/auth/login", json=body).json()["token"]
    profile = client.get("/api/v1/auth/profile", headers={"Authorization": f"Bearer {token}"}).json()
    assert profile["email"] == body["email"]


def test_registration_does_not_claim_success_when_saving_fails(client, db, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("database is down")

    monkeypatch.setattr("app.services.auth_service.register_user", broken)
    response = client.post("/api/v1/auth/register", json={"email": "a@example.com", "password": "x"})
    assert response.status_code == 503


def test_old_hashes_still_work_and_are_upgraded(client, db, alice):
    alice.password_hash = hashlib.pbkdf2_hmac("sha256", b"old password", b"carepath_security_salt_2026", 100_000).hex()
    db.commit()
    body = {"email": alice.email, "password": "old password"}
    assert client.post("/api/v1/auth/login", json=body).status_code == 200
    assert alice.password_hash.startswith("pbkdf2_sha256$")
    assert client.post("/api/v1/auth/login", json=body).status_code == 200


def test_a_plain_text_password_in_the_database_does_not_log_in(client, db, alice):
    alice.password_hash = "plaintext"
    db.commit()
    assert client.post("/api/v1/auth/login", json={"email": alice.email, "password": "plaintext"}).status_code == 401


def test_same_password_gives_different_hashes():
    assert security.get_password_hash("same") != security.get_password_hash("same")


def test_one_patient_cannot_reach_another(client, db, alice, bob):
    record = MedicalFile(file_id=uuid.uuid4(), user_id=bob.user_id, file_name="scan.pdf", file_type="lab",
                         upload_date=NOW, created_at=NOW)
    medication = Medication(medication_id=uuid.uuid4(), user_id=bob.user_id, medication_name="X", status="ACTIVE",
                            created_at=NOW, updated_at=NOW)
    note = Notification(notification_id=uuid.uuid4(), user_id=bob.user_id, title="Private", created_at=NOW)
    db.add_all([record, medication, note])
    db.commit()
    headers, his = login(alice), bob.user_id

    for path in ("patients", "careplans", "medications", "timeline", "analytics", "memory", "followup",
                 "doctor/consultations", "doctor/recommendations", "analysis/history", "medical/timeline"):
        assert client.get(f"/api/v1/{path}/{his}", headers=headers).status_code == 403, path
    assert client.delete(f"/api/v1/patients/{his}", headers=headers).status_code == 403
    assert client.delete(f"/api/v1/records/{record.file_id}", headers=headers).status_code == 404
    assert client.put(f"/api/v1/medications/{medication.medication_id}/status", headers=headers,
                      json={"status": "DISCONTINUED"}).status_code == 404
    assert client.put(f"/api/v1/notifications/{note.notification_id}/read", headers=headers).status_code == 404
    assert client.post("/api/v1/medications/", headers=headers,
                       json={"user_id": str(his), "medication_name": "Y"}).status_code == 403

    assert client.get("/api/v1/records", headers=headers).json() == []
    assert client.get("/api/v1/notifications", headers=headers).json() == []
    assert client.get("/api/v1/patients", headers=headers).json() == []
    assert len(client.get("/api/v1/records", headers=login(bob)).json()) == 1
    assert db.get(MedicalFile, record.file_id) is not None


def test_profile_never_invents_medical_facts(client, db, alice):
    empty = client.get(f"/api/v1/patients/{alice.user_id}", headers=login(alice)).json()
    assert empty["allergies"] == [] and empty["current_symptoms"] == "" and empty["medical_history"] == ""
    assert empty["blood_type"] is None and empty["age"] is None

    db.add(PatientProfile(user_id=alice.user_id, first_name="Alice", last_name="A", created_at=NOW, updated_at=NOW))
    db.commit()
    known = client.get(f"/api/v1/patients/{alice.user_id}", headers=login(alice)).json()
    assert known["name"] == "Alice A"
    assert known["allergies"] == [] and known["blood_type"] is None


def test_uploads_are_checked_and_belong_to_the_caller(client, db, alice, bob, tmp_path):
    headers = login(alice)
    bad = client.post("/api/v1/upload/document", headers=headers, files={"file": ("run.exe", b"MZ")})
    assert bad.status_code == 415
    response = client.post("/api/v1/upload/document", headers=headers, data={"patient_id": str(bob.user_id)},
                           files={"file": ("../../note.txt", b"Patient reports a cough.")})
    assert response.status_code == 200, response.text
    saved = db.query(MedicalFile).all()
    assert [file.user_id for file in saved] == [alice.user_id]
    written = [path for path in tmp_path.rglob("*note.txt")]
    assert written and all((tmp_path / "uploads" / str(alice.user_id)) in path.parents for path in written)


def test_a_failed_analysis_is_reported_and_not_stored(client, db, alice, monkeypatch):
    class Broken:
        async def ainvoke(self, _state):
            raise RuntimeError("model offline")

    monkeypatch.setattr("app.agents.graph.carepath_graph", Broken())
    response = client.post("/api/v1/medical/analyze", headers=login(alice), json={"patient_id": str(alice.user_id)})
    assert response.status_code == 503
    assert db.query(AIAnalysis).count() == 0


def test_analysis_runs_and_uses_the_patients_history(client, db, alice):
    headers, patient = login(alice), str(alice.user_id)

    def update_and_analyze(text):
        body = {"patient_id": patient, "update_type": "symptom", "content": text}
        assert client.post("/api/v1/medical/update", headers=headers, json=body).status_code == 200
        response = client.post("/api/v1/medical/analyze", headers=headers, json={"patient_id": patient})
        assert response.status_code == 200, response.text
        return response.json()

    first = update_and_analyze("Dry cough for three weeks, worse at night")
    assert first["referral"]["specialist"] and first["historical_context_entries"] == 1
    second = update_and_analyze("The cough is worse")
    assert second["previous_analysis_id"] == first["analysis_id"]
    assert second["changed_factors"]


def test_emergency_signs_are_not_reported_as_routine(client, alice):
    headers, patient = login(alice), str(alice.user_id)
    client.post("/api/v1/medical/update", headers=headers,
                json={"patient_id": patient, "update_type": "symptom", "content": "Crushing chest pain and face drooping"})
    result = client.post("/api/v1/medical/analyze", headers=headers, json={"patient_id": patient}).json()
    assert result["is_emergency"] is True
    assert "emergency" in result["summary"].lower()


def test_streaming_files_the_result_under_the_caller(client, db, alice, bob):
    body = {"session_id": "s1", "patient_id": str(bob.user_id), "raw_prompt": "Stomach pain since yesterday"}
    response = client.post("/api/v1/agents/orchestrate/stream", headers=login(alice), json=body)
    assert '"status": "done"' in response.text, response.text[-400:]
    assert [row.user_id for row in db.query(AIAnalysis).all()] == [alice.user_id]
    assert client.post("/api/v1/agents/orchestrate", headers=login(alice), json=body).status_code == 200
