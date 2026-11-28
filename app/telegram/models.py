"""Telegram binding tables. The binding is the only thing the bot relies on: it keeps no tokens and no files of its own."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class TelegramLink(Base):
    """One chat bound to one patient account. Revoked rows stay for the record."""
    __tablename__ = "telegram_links"
    __table_args__ = (
        Index("uq_tg_active_chat", "chat_id", unique=True, postgresql_where=text("status = 'active'")),
        Index("uq_tg_active_user", "user_id", unique=True, postgresql_where=text("status = 'active'")),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    status: Mapped[str] = mapped_column(String(8), default="active")  # active | revoked
    via: Mapped[str] = mapped_column(String(8))  # code | otp
    reminders_on: Mapped[bool] = mapped_column(Boolean, default=True)
    voice_reply: Mapped[bool] = mapped_column(Boolean, default=True)
    quiet_start: Mapped[str] = mapped_column(String(5), default="22:00")
    quiet_end: Mapped[str] = mapped_column(String(5), default="07:00")
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String(20), nullable=True)  # user | app | blocked | expired | replaced


class TelegramLinkCode(Base):
    """A one time code a signed in patient gets in the app and sends to the bot. Only the hash is stored."""
    __tablename__ = "telegram_link_codes"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TelegramAttempt(Base):
    """A failed link attempt, so a chat cannot guess codes."""
    __tablename__ = "telegram_attempts"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TelegramSend(Base):
    """The outbox. One row per thing sent to a chat, so nothing is sent twice even across restarts."""
    __tablename__ = "telegram_sends"
    __table_args__ = (UniqueConstraint("link_id", "kind", "ref", name="uq_tg_send"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    link_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_links.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(8))  # dose | message
    ref: Mapped[str] = mapped_column(String(80))  # "<medication id>@<slot iso>" or the message id
    status: Mapped[str] = mapped_column(String(10), default="claimed")  # claimed | sent | failed | snoozed | suppressed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    snoozes: Mapped[int] = mapped_column(Integer, default=0)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    snooze_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
