import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class CaregiverLink(Base):
    """A patient lets another person see chosen things. No foreign keys on purpose: the row outlives an erasure."""
    __tablename__ = "caregiver_links"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    caregiver_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    invite_identifier: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    scopes: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(10), default="invited")  # invited | active | revoked | declined
    label: Mapped[str | None] = mapped_column(String(60), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
