import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class EmergencyProfile(Base):
    """What the patient chose to put on the emergency card beyond their clinical rows, and the public link state."""
    __tablename__ = "emergency_profiles"
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), primary_key=True)
    contact_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    contact_phone: Mapped[str | None] = mapped_column(String(24), nullable=True)
    public_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True, index=True)
    public_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    public_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
