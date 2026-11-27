"""Pre-visit check-in answers and the doctor's brief about them."""
import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class PrevisitCheckin(Base):
    __tablename__ = "previsit_checkins"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True, unique=True)
    answers: Mapped[dict] = mapped_column(JSON)
    brief: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # {sections, engine, generated_at}
    brief_status: Mapped[str] = mapped_column(String(10), default="none")  # none | draft | confirmed
    brief_edited_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    brief_confirmed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    brief_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
