import hashlib
import hmac
import logging
import math
import secrets
import uuid
from datetime import timedelta

import jwt
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.auth.identifiers import mask, normalize_identifier
from app.config import get_settings
from app.core.errors import AppError, DependencyUnavailable, Forbidden, RateLimited, Unauthorized
from app.db import utcnow
from app.models import OtpCode, Patient, RefreshToken, User
from app.providers import email

log = logging.getLogger("niramaya.auth")


def _hash_code(identifier: str, code: str) -> str:
    return hmac.new(get_settings().jwt_secret.encode(), f"{identifier}:{code}".encode(), hashlib.sha256).hexdigest()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def user_dict(u: User) -> dict:
    return {"id": u.id, "identifier": u.identifier, "role": u.role, "name": u.name,
            "preferred_language": u.preferred_language}


async def request_otp(session: AsyncSession, raw_identifier: str, ip: str | None) -> dict:
    s = get_settings()
    kind, ident = normalize_identifier(raw_identifier)
    now = utcnow()

    last = await session.scalar(
        select(OtpCode).where(OtpCode.identifier == ident).order_by(OtpCode.created_at.desc()).limit(1))
    if last is not None:
        elapsed = (now - last.created_at).total_seconds()
        if elapsed < s.otp_resend_s:
            wait = math.ceil(s.otp_resend_s - elapsed)
            raise RateLimited("OTP_TOO_SOON", f"Please wait {wait} seconds before asking for another code.", wait)
    recent = await session.scalar(
        select(func.count()).select_from(OtpCode)
        .where(OtpCode.identifier == ident, OtpCode.created_at > now - timedelta(hours=1)))
    if (recent or 0) >= s.otp_max_per_hour:
        raise RateLimited("OTP_HOURLY_LIMIT", "Too many codes requested. Try again in an hour.", 3600)

    emailing = kind == "email" and email.configured()
    if not s.otp_return_code and not emailing:
        # No channel is wired for this identifier. Fail clearly instead of pretending a code was sent.
        raise DependencyUnavailable("OTP_DELIVERY_NOT_CONFIGURED",
                                    "Code delivery is not configured on this server.")

    if emailing:
        email.check_recipient(ident)  # the testing guard answers before any code exists
    await session.execute(update(OtpCode).where(OtpCode.identifier == ident, OtpCode.consumed.is_(False))
                          .values(consumed=True))
    code = f"{secrets.randbelow(10**6):06d}"
    session.add(OtpCode(identifier=ident, code_hash=_hash_code(ident, code),
                        expires_at=now + timedelta(seconds=s.otp_ttl_s)))
    add_audit(session, "auth.otp_request", "allow", ip=ip, details={"identifier": mask(ident), "kind": kind, "emailed": emailing})
    if emailing:
        try:
            await email.send_otp(ident, code, s.otp_ttl_s // 60)
        except Exception:
            await session.rollback()  # no code survives that was never delivered
            raise
    await session.commit()
    log.info("otp issued for %s", mask(ident))
    out = {"sent": True, "expires_in": s.otp_ttl_s, "resend_after": s.otp_resend_s}
    if s.otp_return_code:
        out["dev_code"] = code
    return out


async def verify_otp(session: AsyncSession, raw_identifier: str, code: str, ip: str | None) -> dict:
    user = await check_otp(session, raw_identifier, code, ip)
    if user.role == "admin":  # an admin session needs the authenticator step: the admin console is the only way in, so this route never issues an admin token
        add_audit(session, "auth.login", "deny", actor_user_id=user.id, actor_role=user.role, ip=ip, details={"reason": "admin_requires_authenticator"})
        await session.commit()
        raise Forbidden("ADMIN_REQUIRES_AUTHENTICATOR", "Admin accounts sign in on the admin console with an authenticator code.")
    tokens = await _issue(session, user, uuid.uuid4())
    add_audit(session, "auth.login", "allow", actor_user_id=user.id, actor_role=user.role, ip=ip)
    await session.commit()
    return tokens


async def check_otp(session: AsyncSession, raw_identifier: str, code: str, ip: str | None) -> User:
    """Checks the one time code and returns the user. Tokens are issued by the caller. Nothing is committed on success."""
    s = get_settings()
    _, ident = normalize_identifier(raw_identifier)
    now = utcnow()

    row = await session.scalar(
        select(OtpCode).where(OtpCode.identifier == ident, OtpCode.consumed.is_(False))
        .order_by(OtpCode.created_at.desc()).limit(1).with_for_update())
    if row is None:
        raise AppError("OTP_NOT_REQUESTED", "No code is pending. Ask for a new one.")
    if row.expires_at < now:
        row.consumed = True
        await session.commit()
        raise AppError("OTP_EXPIRED", "That code has expired. Ask for a new one.")
    if row.attempts >= s.otp_max_attempts:
        row.consumed = True
        await session.commit()
        raise RateLimited("OTP_LOCKED", "Too many wrong attempts. Ask for a new code.", s.otp_resend_s)

    if not hmac.compare_digest(row.code_hash, _hash_code(ident, code)):
        row.attempts += 1
        left = s.otp_max_attempts - row.attempts
        add_audit(session, "auth.login", "deny", ip=ip, details={"identifier": mask(ident), "reason": "wrong_code"})
        if left <= 0:
            row.consumed = True
        await session.commit()
        if left <= 0:
            raise RateLimited("OTP_LOCKED", "Too many wrong attempts. Ask for a new code.", s.otp_resend_s)
        raise AppError("OTP_INVALID", "That code is not correct.", {"attempts_left": left})

    row.consumed = True
    kind, _ = normalize_identifier(ident)
    await session.execute(pg_insert(User).values(
        id=uuid.uuid4(), identifier=ident, kind=kind, role="patient", preferred_language="en",
        disabled=False, created_at=now).on_conflict_do_nothing(index_elements=["identifier"]))
    user = await session.scalar(select(User).where(User.identifier == ident))
    if user.disabled:
        add_audit(session, "auth.login", "deny", actor_user_id=user.id, actor_role=user.role, ip=ip,
                  details={"reason": "disabled"})
        await session.commit()
        raise Forbidden("ACCOUNT_DISABLED", "This account is disabled.")
    if user.role == "patient":
        await session.execute(pg_insert(Patient).values(id=uuid.uuid4(), user_id=user.id, created_at=now, onboarding_done=False)
                              .on_conflict_do_nothing(index_elements=["user_id"]))
    return user


async def _issue(session: AsyncSession, user: User, family_id: uuid.UUID, mfa: bool = False) -> dict:
    s = get_settings()
    now = utcnow()
    claims = {
        "sub": str(user.id), "role": user.role, "typ": "access", "jti": uuid.uuid4().hex,
        "iat": int(now.timestamp()), "exp": int((now + timedelta(minutes=15 if mfa else s.access_ttl_min)).timestamp()),
    }
    if mfa:
        claims["mfa"] = True
    access = jwt.encode(claims, s.jwt_secret, algorithm="HS256")
    refresh = secrets.token_urlsafe(48)
    session.add(RefreshToken(user_id=user.id, family_id=family_id, token_hash=_hash_token(refresh), mfa=mfa,
                             expires_at=now + (timedelta(hours=8) if mfa else timedelta(days=s.refresh_ttl_days))))
    return {"access_token": access, "refresh_token": refresh, "token_type": "bearer",
            "expires_in": s.access_ttl_min * 60, "user": user_dict(user)}


async def refresh(session: AsyncSession, refresh_token: str, ip: str | None) -> dict:
    now = utcnow()
    row = await session.scalar(
        select(RefreshToken).where(RefreshToken.token_hash == _hash_token(refresh_token)).with_for_update())
    if row is None:
        raise Unauthorized("REFRESH_INVALID", "That refresh token is not valid. Sign in again.")
    if row.revoked_at is not None:
        # A rotated token was presented again: assume theft and kill the whole family.
        await session.execute(update(RefreshToken).where(
            RefreshToken.family_id == row.family_id, RefreshToken.revoked_at.is_(None)).values(revoked_at=now))
        add_audit(session, "auth.refresh_reuse", "deny", actor_user_id=row.user_id, ip=ip)
        await session.commit()
        raise Unauthorized("REFRESH_REUSED", "This session was ended for your safety. Sign in again.")
    if row.expires_at < now:
        raise Unauthorized("REFRESH_EXPIRED", "Your session expired. Sign in again.")
    user = await session.get(User, row.user_id)
    if user is None or user.disabled:
        raise Forbidden("ACCOUNT_DISABLED", "This account is disabled.")
    row.revoked_at = now
    tokens = await _issue(session, user, row.family_id, mfa=bool(row.mfa) and user.role == "admin")
    await session.commit()
    return tokens


async def logout(session: AsyncSession, refresh_token: str, ip: str | None) -> None:
    """Idempotent: an unknown or already revoked token still succeeds."""
    row = await session.scalar(select(RefreshToken).where(RefreshToken.token_hash == _hash_token(refresh_token)))
    if row is None:
        return
    await session.execute(update(RefreshToken).where(
        RefreshToken.family_id == row.family_id, RefreshToken.revoked_at.is_(None)).values(revoked_at=utcnow()))
    add_audit(session, "auth.logout", "allow", actor_user_id=row.user_id, ip=ip)
    await session.commit()


async def logout_all(session: AsyncSession, user: User, ip: str | None) -> int:
    res = await session.execute(update(RefreshToken).where(
        RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None)).values(revoked_at=utcnow()))
    add_audit(session, "auth.logout_all", "allow", actor_user_id=user.id, actor_role=user.role, ip=ip)
    await session.commit()
    return res.rowcount or 0
