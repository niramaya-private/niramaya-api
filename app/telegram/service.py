"""Binding a Telegram chat to a patient: link codes, the email code path, sessions, revoke. No FastAPI in here."""
import hashlib
import hmac
import re
import secrets
import uuid
from datetime import timedelta

import jwt
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.auth.service import check_otp
from app.config import get_settings
from app.core.errors import AppError, Forbidden, NotFound, RateLimited, ValidationError
from app.db import utcnow
from app.models import Patient, User
from app.telegram.models import TelegramAttempt, TelegramLink, TelegramLinkCode

CODE_TTL = timedelta(minutes=10)
LOCK_AFTER, LOCK_WINDOW = 5, timedelta(minutes=15)
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _hash(code: str) -> str:
    return hmac.new(get_settings().jwt_secret.encode(), code.encode(), hashlib.sha256).hexdigest()


def link_dict(link: TelegramLink) -> dict:
    return {"status": link.status, "via": link.via, "reminders_on": link.reminders_on, "voice_reply": link.voice_reply,
            "quiet_start": link.quiet_start, "quiet_end": link.quiet_end, "linked_at": link.linked_at, "last_seen_at": link.last_seen_at,
            "expires_at": link.expires_at, "timezone": "Asia/Kolkata"}


def valid_hhmm(v: str) -> str:
    if not HHMM.match(v):
        raise ValidationError("QUIET_HOURS_INVALID", "Use the 24 hour form HH:MM, for example 22:00.")
    return v


async def new_link_code(session: AsyncSession, user: User, ip: str | None) -> dict:
    """For a signed in patient. Older unused codes stop working."""
    await session.execute(update(TelegramLinkCode).where(TelegramLinkCode.user_id == user.id, TelegramLinkCode.used_at.is_(None)).values(used_at=utcnow()))
    code = f"{secrets.randbelow(10**8):08d}"
    session.add(TelegramLinkCode(user_id=user.id, code_hash=_hash(code), expires_at=utcnow() + CODE_TTL))
    add_audit(session, "telegram.link_code", "allow", actor_user_id=user.id, actor_role=user.role, ip=ip)
    await session.commit()
    name = get_settings().telegram_bot_username.lstrip("@")
    return {"code": code, "expires_in": int(CODE_TTL.total_seconds()), "deep_link": f"https://t.me/{name}?start={code}" if name else None}


async def _guard(session: AsyncSession, chat_id: int) -> None:
    n = await session.scalar(select(func.count()).select_from(TelegramAttempt).where(TelegramAttempt.chat_id == chat_id, TelegramAttempt.at > utcnow() - LOCK_WINDOW))
    if (n or 0) >= LOCK_AFTER:
        raise RateLimited("LINK_LOCKED", "Too many wrong tries. Wait a few minutes and try again.", int(LOCK_WINDOW.total_seconds()))


async def _fail(session: AsyncSession, chat_id: int, code: str, message: str, status: int = 400):
    session.add(TelegramAttempt(chat_id=chat_id))
    add_audit(session, "telegram.link", "deny", actor_role="telegram", details={"reason": code})
    await session.commit()
    raise AppError(code, message, status=status)


async def _bind(session: AsyncSession, user: User, chat_id: int, via: str, ip: str | None) -> TelegramLink:
    now = utcnow()
    await session.execute(update(TelegramLink).where(TelegramLink.status == "active", (TelegramLink.chat_id == chat_id) | (TelegramLink.user_id == user.id))
                          .values(status="revoked", revoked_at=now, revoke_reason="replaced"))
    link = TelegramLink(user_id=user.id, chat_id=chat_id, via=via, linked_at=now, last_seen_at=now, expires_at=now + timedelta(days=get_settings().telegram_link_days))
    session.add(link)
    patient = await session.scalar(select(Patient).where(Patient.user_id == user.id))
    add_audit(session, "telegram.link", "allow", actor_user_id=user.id, actor_role=user.role, patient_id=patient.id if patient else None, ip=ip, details={"via": via})
    await session.commit()
    return link


async def link_with_code(session: AsyncSession, chat_id: int, code: str, ip: str | None) -> tuple[TelegramLink, User]:
    await _guard(session, chat_id)
    row = await session.scalar(select(TelegramLinkCode).where(TelegramLinkCode.code_hash == _hash(code.strip())).with_for_update())
    if row is None or row.used_at is not None:
        await _fail(session, chat_id, "LINK_CODE_INVALID", "That code is not correct. Get a new one in the Niramaya app.")
    if row.expires_at < utcnow():
        row.used_at = utcnow()
        await _fail(session, chat_id, "LINK_CODE_EXPIRED", "That code has expired. Get a new one in the Niramaya app.")
    user = await session.get(User, row.user_id)
    if user is None or user.disabled or user.role != "patient":
        await _fail(session, chat_id, "LINK_CODE_INVALID", "That code is not correct. Get a new one in the Niramaya app.")
    row.used_at = utcnow()
    return await _bind(session, user, chat_id, "code", ip), user


async def link_with_otp(session: AsyncSession, chat_id: int, identifier: str, code: str, ip: str | None) -> tuple[TelegramLink, User]:
    await _guard(session, chat_id)
    try:
        user = await check_otp(session, identifier, code, ip)
    except AppError as exc:
        if exc.code in ("OTP_INVALID", "OTP_EXPIRED", "OTP_LOCKED", "OTP_NOT_REQUESTED"):
            session.add(TelegramAttempt(chat_id=chat_id))
            await session.commit()
        raise
    if user.role != "patient":
        await session.rollback()
        raise Forbidden("NOT_A_PATIENT", "This bot is for patients. Clinic staff use the web dashboard.")
    return await _bind(session, user, chat_id, "otp", ip), user


async def active_link(session: AsyncSession, chat_id: int) -> TelegramLink:
    link = await session.scalar(select(TelegramLink).where(TelegramLink.chat_id == chat_id, TelegramLink.status == "active").with_for_update())
    if link is None:
        raise NotFound("TELEGRAM_NOT_LINKED", "This chat is not linked to a Niramaya account.")
    if link.expires_at < utcnow():
        revoke(session, link, "expired")
        await session.commit()
        raise NotFound("TELEGRAM_NOT_LINKED", "The link to your account has expired. Link again.")
    return link


def revoke(session: AsyncSession, link: TelegramLink, reason: str, actor: User | None = None, ip: str | None = None) -> None:
    link.status, link.revoked_at, link.revoke_reason = "revoked", utcnow(), reason
    add_audit(session, "telegram.unlink", "allow", actor_user_id=actor.id if actor else link.user_id, actor_role="patient", ip=ip, details={"reason": reason})


async def mint_session(session: AsyncSession, link: TelegramLink, ip: str | None) -> dict:
    """A short patient token for this chat. It dies with the link: once revoked, no new token is given."""
    user = await session.get(User, link.user_id)
    if user is None or user.disabled:
        revoke(session, link, "app")
        await session.commit()
        raise NotFound("TELEGRAM_NOT_LINKED", "This chat is not linked to a Niramaya account.")
    s, now = get_settings(), utcnow()
    link.last_seen_at, link.expires_at = now, now + timedelta(days=s.telegram_link_days)
    ttl = min(s.access_ttl_min, 15)
    access = jwt.encode({"sub": str(user.id), "role": user.role, "typ": "access", "jti": uuid.uuid4().hex, "via": "telegram", "iat": int(now.timestamp()),
                         "exp": int((now + timedelta(minutes=ttl)).timestamp())}, s.jwt_secret, algorithm="HS256")
    await session.commit()
    return {"access_token": access, "expires_in": ttl * 60, "name": user.name, "language": user.preferred_language, "link": link_dict(link)}
