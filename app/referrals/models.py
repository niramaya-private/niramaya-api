"""Referral tables. A referral moves a patient to another doctor only with the patient's consent."""
import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class Referral(Base):
    __tablename__ = "referrals"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    from_doctor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    to_doctor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    ext_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    ext_specialty: Mapped[str | None] = mapped_column(String(80), nullable=True)
    ext_contact: Mapped[str | None] = mapped_column(String(160), nullable=True)
    reason: Mapped[str] = mapped_column(String(300))
    urgency: Mapped[str] = mapped_column(String(10), default="routine")  # routine | soon | urgent
    note: Mapped[str] = mapped_column(Text)
    attachments: Mapped[list] = mapped_column(JSON, default=list)  # [{type, id, label, text?}]
    status: Mapped[str] = mapped_column(String(18), default="sent", index=True)
    declined_by: Mapped[str | None] = mapped_column(String(8), nullable=True)
    decline_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    access_days: Mapped[int] = mapped_column(Integer, default=30)
    offer_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    grant_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    grant_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    patient_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reply_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    reply_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    reply_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    events: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
