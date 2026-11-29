"""All tables. Imported once so Base.metadata knows them."""
import uuid
from datetime import date, datetime

from sqlalchemy import JSON, BigInteger, Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    identifier: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(10))  # email | phone
    role: Mapped[str] = mapped_column(String(20), index=True)  # patient | doctor | admin | frontdesk
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    preferred_language: Mapped[str] = mapped_column(String(5), default="en")
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    totp_secret_enc: Mapped[str | None] = mapped_column(String(200), nullable=True)   # active authenticator secret
    totp_pending_enc: Mapped[str | None] = mapped_column(String(200), nullable=True)  # secret shown during enrolment
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger, nullable=True)     # a code can be used once


class Patient(Base):
    __tablename__ = "patients"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    date_of_birth: Mapped[date | None] = mapped_column(Date, nullable=True)
    sex: Mapped[str | None] = mapped_column(String(10), nullable=True)
    blood_group: Mapped[str | None] = mapped_column(String(5), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Self reported body figures and the sign up flow (spec 0025). Missing means Unknown, never a default.
    height_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    weight_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    avatar_seed: Mapped[str | None] = mapped_column(String(24), nullable=True)
    health_prompted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notifications_prompted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    health_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # last Apple Health upload, server time
    # False only for accounts created by the sign up flow that have not finished it. Every older row is true.
    onboarding_done: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


class OtpCode(Base):
    __tablename__ = "otp_codes"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    identifier: Mapped[str] = mapped_column(String(160), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    consumed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    mfa: Mapped[bool] = mapped_column(Boolean, default=False)  # session started with an authenticator code


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True,
                                    autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    actor_role: Mapped[str | None] = mapped_column(String(20), nullable=True)
    action: Mapped[str] = mapped_column(String(60), index=True)
    resource_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    patient_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    outcome: Mapped[str] = mapped_column(String(10))  # allow | deny | error
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)  # set when the row is sealed
    row_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


Index("ix_audit_patient_ts", AuditLog.patient_id, AuditLog.ts)


# ---- Phase 2: clinical data ----
from sqlalchemy import Float, Text, UniqueConstraint  # noqa: E402


class AccessGrant(Base):
    __tablename__ = "access_grants"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    grantee_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    scopes: Mapped[list] = mapped_column(JSON)  # ["read"] or ["read", "write"]
    source: Mapped[str] = mapped_column(String(12), default="manual")  # manual | qr | break_glass
    qr_token_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    device_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)  # desk device that scanned the QR
    via: Mapped[str | None] = mapped_column(String(10), nullable=True)  # device | browser
    granted_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class _Clinical:
    """Shared columns for patient-owned clinical rows."""
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Allergy(_Clinical, Base):
    __tablename__ = "allergies"
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    substance: Mapped[str] = mapped_column(String(120))
    reaction: Mapped[str | None] = mapped_column(String(200), nullable=True)
    severity: Mapped[str | None] = mapped_column(String(10), nullable=True)  # mild | moderate | severe


class Condition(_Clinical, Base):
    __tablename__ = "conditions"
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(10), default="active")  # active | resolved
    since: Mapped[date | None] = mapped_column(Date, nullable=True)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)


class Medication(_Clinical, Base):
    __tablename__ = "medications"
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    generic_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    dose_text: Mapped[str] = mapped_column(String(60))
    times: Mapped[list] = mapped_column(JSON)  # ["08:00", "20:00"] in the patient's local time
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    instructions: Mapped[str | None] = mapped_column(String(300), nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="active")  # active | stopped
    source: Mapped[str] = mapped_column(String(10), default="patient")  # patient | doctor
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DoseEvent(Base):
    __tablename__ = "dose_events"
    __table_args__ = (UniqueConstraint("medication_id", "scheduled_at", name="uq_dose_slot"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    medication_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("medications.id", ondelete="CASCADE"), index=True)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(10))  # taken | skipped
    acted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Vital(Base):
    __tablename__ = "vitals"
    __table_args__ = (UniqueConstraint("patient_id", "source", "external_id", name="uq_vital_external"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(24), index=True)
    value: Mapped[float] = mapped_column(Float)
    value2: Mapped[float | None] = mapped_column(Float, nullable=True)  # diastolic for blood_pressure
    unit: Mapped[str] = mapped_column(String(16))
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source: Mapped[str] = mapped_column(String(12))  # healthkit | manual | device | doctor
    external_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(200))
    mime: Mapped[str] = mapped_column(String(60))
    size: Mapped[int] = mapped_column(Integer)
    s3_key: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(12), default="uploaded")  # uploaded | processing | processed | failed
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    uploaded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LabResult(Base):
    __tablename__ = "lab_results"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    document_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("documents.id", ondelete="SET NULL"),
                                                           nullable=True, index=True)
    analyte: Mapped[str] = mapped_column(String(80))
    value: Mapped[float] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(24), nullable=True)
    ref_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    ref_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    flag: Mapped[str] = mapped_column(String(8))  # low | high | normal | unknown
    status: Mapped[str] = mapped_column(String(10), default="draft")  # draft | confirmed | discarded
    confirmed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- Phase 3: QR, devices ----
class QrToken(Base):
    __tablename__ = "qr_tokens"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list] = mapped_column(JSON)
    grant_minutes: Mapped[int] = mapped_column(Integer)  # how long access lasts once scanned
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # how long the code can be scanned
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scan_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Device(Base):
    __tablename__ = "devices"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(80))
    secret_enc: Mapped[str] = mapped_column(String(300))  # encrypted with FIELD_KEY; HMAC needs the raw key
    doctor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="active")  # active | revoked
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DeviceNonce(Base):
    __tablename__ = "device_nonces"
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    nonce: Mapped[str] = mapped_column(String(64), primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


# ---- Phase 5: consults ----
from sqlalchemy import LargeBinary  # noqa: E402


class Consult(Base):
    __tablename__ = "consults"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    device_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    source: Mapped[str] = mapped_column(String(8), default="browser")  # device | browser
    language: Mapped[str | None] = mapped_column(String(5), nullable=True)
    status: Mapped[str] = mapped_column(String(8), default="active", index=True)  # active | ended
    next_seq: Mapped[int] = mapped_column(Integer, default=1)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    planned_procedure: Mapped[str | None] = mapped_column(String(160), nullable=True)
    planned_procedure_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    body_area: Mapped[list | None] = mapped_column(JSON, nullable=True)  # [{area, side}]
    plan_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)


class TranscriptSegment(Base):
    __tablename__ = "transcript_segments"
    __table_args__ = (UniqueConstraint("consult_id", "seq", name="uq_segment_seq"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    consult_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("consults.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    speaker: Mapped[str] = mapped_column(String(10), default="unknown")  # doctor | patient | unknown
    text: Mapped[str] = mapped_column(Text)
    lang: Mapped[str | None] = mapped_column(String(5), nullable=True)
    source: Mapped[str] = mapped_column(String(8))  # audio | typed
    engine: Mapped[str | None] = mapped_column(String(10), nullable=True)
    speaker_by: Mapped[str] = mapped_column(String(8), default="typed")  # typed | guess | cluster | voice | manual
    text_en: Mapped[str | None] = mapped_column(Text, nullable=True)  # the line in English for the note reader (the original stays in text)
    voice: Mapped[list | None] = mapped_column(JSON, nullable=True)  # speaker embedding of this clip, 256 numbers, never sent to a client
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConsultAudio(Base):
    """Audio waits here only until its window is transcribed, then the row is deleted."""
    __tablename__ = "consult_audio"
    __table_args__ = (UniqueConstraint("consult_id", "seq", name="uq_audio_seq"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    consult_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("consults.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    claimed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConsultDraft(Base):
    __tablename__ = "consult_drafts"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    consult_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("consults.id", ondelete="CASCADE"), unique=True)
    data: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(10), default="draft")  # draft | confirmed
    edited: Mapped[bool] = mapped_column(Boolean, default=False)  # a doctor changed it, so stop auto regenerating
    version: Mapped[int] = mapped_column(Integer, default=1)
    confirmed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- Phase 6: prescriptions and appointments ----
class Prescription(Base):
    __tablename__ = "prescriptions"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    number: Mapped[str | None] = mapped_column(String(24), unique=True, nullable=True)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    consult_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("consults.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(8), default="draft", index=True)  # draft | signed | voided
    diagnosis: Mapped[list] = mapped_column(JSON, default=list)
    advice: Mapped[list] = mapped_column(JSON, default=list)
    follow_up_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tests: Mapped[list | None] = mapped_column(JSON, nullable=True)  # tests the doctor recommends, list of strings
    language: Mapped[str] = mapped_column(String(5), default="en")
    alerts: Mapped[list | None] = mapped_column(JSON, nullable=True)  # snapshot at signing
    acknowledgements: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    pdf_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    void_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PrescriptionItem(Base):
    __tablename__ = "prescription_items"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    prescription_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prescriptions.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(120))
    generic: Mapped[str | None] = mapped_column(String(120), nullable=True)
    dose_text: Mapped[str | None] = mapped_column(String(60), nullable=True)
    times: Mapped[list] = mapped_column(JSON, default=list)
    duration_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    food: Mapped[str | None] = mapped_column(String(14), nullable=True)
    action: Mapped[str] = mapped_column(String(5), default="start")  # start | stop
    instructions: Mapped[str | None] = mapped_column(String(300), nullable=True)
    prn: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # taken as needed: no fixed times


class PrescriptionShare(Base):
    __tablename__ = "prescription_shares"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    prescription_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prescriptions.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    downloads: Mapped[int] = mapped_column(Integer, default=0)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Appointment(Base):
    __tablename__ = "appointments"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(12), default="booked")  # booked | checked_in | done | no_show | cancelled
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    confirmation: Mapped[str] = mapped_column(String(10), default="confirmed", server_default="confirmed")  # pending | confirmed | declined
    decline_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    rescheduled_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rescheduled_by: Mapped[str | None] = mapped_column(String(10), nullable=True)  # doctor | patient: who moved it last
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- Phase 7: retrieval ----
from pgvector.sqlalchemy import Vector  # noqa: E402

EMBED_DIM = 256


class Chunk(Base):
    """One confirmed fact about a patient, with its embedding. Rebuilt incrementally, never holds drafts."""
    __tablename__ = "chunks"
    __table_args__ = (UniqueConstraint("patient_id", "source_type", "source_id", name="uq_chunk_source"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    source_type: Mapped[str] = mapped_column(String(20))
    source_id: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[list] = mapped_column(Vector(EMBED_DIM))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- Phase 12: care plan ----
class CareItem(Base):
    """One thing the doctor asked the patient to do, created when a prescription is signed. Kinds: advice, test, follow_up."""
    __tablename__ = "care_items"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    prescription_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prescriptions.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    text: Mapped[str] = mapped_column(String(300))
    code: Mapped[str | None] = mapped_column(String(40), nullable=True)  # canonical analyte for tests
    due_on: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="pending", index=True)  # pending | received | done | dismissed | voided
    lab_result_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)  # evidence for a test
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- Phase 13: admin and management ----
class Department(Base):
    __tablename__ = "departments"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StaffProfile(Base):
    __tablename__ = "staff_profiles"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    registration_no: Mapped[str | None] = mapped_column(String(40), nullable=True)  # medical council number for doctors
    specialty: Mapped[str | None] = mapped_column(String(80), nullable=True)
    department_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("departments.id", ondelete="SET NULL"), nullable=True)
    languages: Mapped[list | None] = mapped_column(JSON, nullable=True)
    phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DoctorSchedule(Base):
    """One working window on one weekday (0 is Monday). A doctor with no rows uses the clinic default hours."""
    __tablename__ = "doctor_schedules"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    weekday: Mapped[int] = mapped_column(Integer)
    start_time: Mapped[str] = mapped_column(String(5))  # 09:00
    end_time: Mapped[str] = mapped_column(String(5))
    slot_minutes: Mapped[int] = mapped_column(Integer, default=15)


class DoctorLeave(Base):
    __tablename__ = "doctor_leaves"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    starts_on: Mapped[date] = mapped_column(Date)
    ends_on: Mapped[date] = mapped_column(Date)
    reason: Mapped[str | None] = mapped_column(String(120), nullable=True)


class Approval(Base):
    """A risky action waits here until a different admin approves it."""
    __tablename__ = "approvals"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    action: Mapped[str] = mapped_column(String(40), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    summary: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(10), default="pending", index=True)  # pending | approved | rejected | expired
    requested_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BreakGlass(Base):
    __tablename__ = "break_glass"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    grant_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    reason: Mapped[str] = mapped_column(String(300))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    review_outcome: Mapped[str | None] = mapped_column(String(12), nullable=True)  # justified | unjustified
    review_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ClinicSetting(Base):
    __tablename__ = "clinic_settings"
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- Phase 14: drug knowledge (imported, unreviewed) ----
class DrugBrand(Base):
    """An Indian brand and what is in it. Imported from a public dataset, never reviewed by a clinician."""
    __tablename__ = "drug_brands"
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    brand: Mapped[str] = mapped_column(String(200))
    brand_key: Mapped[str] = mapped_column(String(200), index=True)   # lowercase, no form or strength words
    first_token: Mapped[str] = mapped_column(String(80), index=True)
    manufacturer: Mapped[str | None] = mapped_column(String(160), nullable=True)
    pack: Mapped[str | None] = mapped_column(String(80), nullable=True)
    price_inr: Mapped[float | None] = mapped_column(Float, nullable=True)
    discontinued: Mapped[bool] = mapped_column(Boolean, default=False)
    ingredients: Mapped[list] = mapped_column(JSON)                    # [{"key": "amoxicillin", "name": "Amoxycillin", "strength": "500mg"}]
    import_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)


class DrugPair(Base):
    """A drug drug interaction between two ingredient keys, a_key < b_key."""
    __tablename__ = "drug_pairs"
    a_key: Mapped[str] = mapped_column(String(120), primary_key=True)
    b_key: Mapped[str] = mapped_column(String(120), primary_key=True)
    a_name: Mapped[str] = mapped_column(String(120))
    b_name: Mapped[str] = mapped_column(String(120))
    severity: Mapped[str] = mapped_column(String(10))   # major | moderate | minor | unknown
    import_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


Index("ix_drug_pairs_b", DrugPair.b_key)


class DrugImport(Base):
    __tablename__ = "drug_imports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(12))        # brands | pairs
    source: Mapped[str] = mapped_column(String(80))
    licence: Mapped[str] = mapped_column(String(120))
    attribution: Mapped[str] = mapped_column(String(300))
    file_sha256: Mapped[str] = mapped_column(String(64))
    rows: Mapped[int] = mapped_column(Integer)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(12), default="unreviewed")
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DrugIngredient(Base):
    __tablename__ = "drug_ingredients"
    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    brands: Mapped[int] = mapped_column(Integer, default=0)


# ---- Phase 15: visit summaries and privacy ----
class VisitSummary(Base):
    __tablename__ = "visit_summaries"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    prescription_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prescriptions.id", ondelete="CASCADE"), unique=True)
    language: Mapped[str] = mapped_column(String(5))
    content: Mapped[dict] = mapped_column(JSON)          # {"lines": [...], "lines_local": [...], "medicines": [...]}
    translated: Mapped[bool] = mapped_column(Boolean, default=False)  # lines_local are machine translated
    status: Mapped[str] = mapped_column(String(8), default="active")  # active | voided
    is_draft: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # hidden from the patient until released
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    edited: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PatientNominee(Base):
    __tablename__ = "patient_nominees"
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    relation: Mapped[str] = mapped_column(String(40))
    contact: Mapped[str] = mapped_column(String(160))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PrivacyRequest(Base):
    __tablename__ = "privacy_requests"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10))        # erasure
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="open")  # open | done | declined
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ---- Procedure safety (spec 0020) ----
class ProcedureCheck(Base):
    __tablename__ = "procedure_checks"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    consult_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("consults.id", ondelete="CASCADE"), index=True)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    procedure: Mapped[str] = mapped_column(String(160))
    procedure_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    findings: Mapped[list] = mapped_column(JSON)
    coverage: Mapped[dict] = mapped_column(JSON)
    summary: Mapped[str] = mapped_column(String(20))  # stop | check | nothing_found
    engine: Mapped[str] = mapped_column(String(20))
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProcedureOverride(Base):
    __tablename__ = "procedure_overrides"
    __table_args__ = (UniqueConstraint("check_id", "finding_key", name="uq_override_finding"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    check_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("procedure_checks.id", ondelete="CASCADE"), index=True)
    finding_key: Mapped[str] = mapped_column(String(80))
    reason: Mapped[str] = mapped_column(String(400))
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)  # second review, when the clinic requires it
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PatientFlag(Base):
    """A finding the patient is asked to confirm in their own words. Their answer is shown to the doctor."""
    __tablename__ = "patient_flags"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    check_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("procedure_checks.id", ondelete="CASCADE"), index=True)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    finding_key: Mapped[str] = mapped_column(String(80))
    question: Mapped[str] = mapped_column(String(300))
    question_local: Mapped[str | None] = mapped_column(String(600), nullable=True)
    language: Mapped[str] = mapped_column(String(5), default="en")
    procedure: Mapped[str] = mapped_column(String(160))
    answer: Mapped[str | None] = mapped_column(String(10), nullable=True)  # yes | no | not_sure
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PatientBodyArea(Base):
    __tablename__ = "patient_body_areas"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    area: Mapped[str] = mapped_column(String(40))
    side: Mapped[str | None] = mapped_column(String(8), nullable=True)  # left | right | both
    status: Mapped[str] = mapped_column(String(10), default="unwell")  # unwell | operated | implant
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source: Mapped[str] = mapped_column(String(10), default="doctor")  # doctor | patient
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    noted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ---- Phase 16: agent ----
class AgentConversation(Base):
    """What a person asked the assistant and what it answered. Owned by the user, readable and deletable by them."""
    __tablename__ = "agent_conversations"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(20))
    messages: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentAction(Base):
    """A change the assistant proposed. Nothing happens until the doctor confirms the card."""
    __tablename__ = "agent_actions"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # rx_item
    payload: Mapped[dict] = mapped_column(JSON)
    summary: Mapped[str] = mapped_column(String(300))
    will_change: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(10), default="pending", index=True)  # pending | confirmed | undone | expired
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    undo_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- Phase 18: knowledge base, case memory, messages ----
class KbEntry(Base):
    """A rule, protocol or note the doctor wrote. The doctor's own text: context for the agent, never evidence about a patient."""
    __tablename__ = "kb_entries"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(160))
    body: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(10), default="note")  # rule | protocol | note
    tags: Mapped[list] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    embedding: Mapped[list | None] = mapped_column(Vector(EMBED_DIM), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CaseMemory(Base):
    """A de-identified record of a finished consult. patient_id is kept only so an erasure request can delete the row."""
    __tablename__ = "case_memories"
    __table_args__ = (UniqueConstraint("consult_id", name="uq_case_consult"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    patient_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), nullable=True, index=True)
    consult_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)  # {problem, diagnosis, medicines, advice, follow_up}
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list | None] = mapped_column(Vector(EMBED_DIM), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PatientMessage(Base):
    """An update from a doctor in the patient's in app inbox. Sending is a record only: no push, no email, no Telegram."""
    __tablename__ = "patient_messages"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    consult_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    prescription_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)  # the signed prescription attached as a PDF
    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(String(1000))
    kind: Mapped[str] = mapped_column(String(10), default="note")  # note | reminder | followup
    status: Mapped[str] = mapped_column(String(6), default="draft", index=True)  # draft | sent | read
    agent_assisted: Mapped[bool] = mapped_column(Boolean, default=False)
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Voiceprint(Base):
    """A doctor's enrolled voice, 256 numbers made from a few seconds of speech with their consent. Not audio. The doctor can delete it."""
    __tablename__ = "voiceprints"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    embedding: Mapped[list] = mapped_column(JSON)
    model: Mapped[str] = mapped_column(String(40), default="wespeaker-resnet34-lm")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


from app.care import models as _care_models  # noqa: E402,F401  (refill requests, thread messages, tasks)
# ---- Phase 32: referrals and check-ins ----
from app.briefs.checkin_models import PrevisitCheckin  # noqa: E402,F401
from app.referrals.models import Referral  # noqa: E402,F401
