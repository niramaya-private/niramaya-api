"""Admin sign in: one time code, then an authenticator app code. Only this path issues a token the admin routes accept."""
import time
import uuid
from datetime import timedelta

import jwt
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import totp
from app.audit.service import add_audit
from app.auth import service as auth
from app.auth.identifiers import mask, normalize_identifier
from app.config import get_settings
from app.core import crypto
from app.core.deps import client_ip
from app.core.envelope import ok
from app.core.errors import Forbidden, RateLimited, Unauthorized
from app.db import get_session, utcnow
from app.models import User

router = APIRouter(prefix="/api/admin/auth", tags=["admin-auth"])
_fails: dict[str, list[float]] = {}  # user id -> recent failed authenticator codes (one API process)
MAX_FAILS, WINDOW_S = 5, 600


class OtpIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=160)


class LoginIn(OtpIn):
    code: str = Field(min_length=4, max_length=8)


class MfaIn(BaseModel):
    challenge_token: str = Field(min_length=20, max_length=1200)
    code: str = Field(min_length=6, max_length=8)


async def _admin(session: AsyncSession, raw: str) -> User | None:
    _, ident = normalize_identifier(raw)
    u = await session.scalar(select(User).where(User.identifier == ident))
    return u if u is not None and u.role == "admin" else None


@router.post("/otp")
async def request_code(body: OtpIn, request: Request, session: AsyncSession = Depends(get_session)):
    """Same answer whether or not the address belongs to an admin, so nobody can probe for admins."""
    u = await _admin(session, body.identifier)
    if u is None or u.disabled:
        add_audit(session, "admin.login", "deny", ip=client_ip(request), details={"identifier": mask(body.identifier), "reason": "not_an_admin"})
        await session.commit()
        s = get_settings()
        return ok({"sent": True, "expires_in": s.otp_ttl_s, "resend_after": s.otp_resend_s})
    return ok(await auth.request_otp(session, body.identifier, client_ip(request)))


@router.post("/login")
async def login(body: LoginIn, request: Request, session: AsyncSession = Depends(get_session)):
    ip = client_ip(request)
    u = await _admin(session, body.identifier)
    if u is None or u.disabled:
        raise Unauthorized("ADMIN_LOGIN_FAILED", "That sign in did not work. Check the address and the code.")
    await auth.check_otp(session, body.identifier, body.code, ip)
    secret_enc, step = u.totp_secret_enc, "verify"
    out: dict = {}
    if not secret_enc:  # first time: show a new secret to scan, it only becomes active when a code from it is confirmed
        secret = totp.new_secret()
        u.totp_pending_enc = crypto.encrypt(secret)
        step = "enroll"
        out = {"secret": secret, "otpauth_uri": totp.uri(secret, u.identifier)}
    now = utcnow()
    challenge = jwt.encode({"sub": str(u.id), "typ": "mfa", "iat": int(now.timestamp()), "exp": int((now + timedelta(minutes=5)).timestamp())},
                           get_settings().jwt_secret, algorithm="HS256")
    add_audit(session, "admin.login.otp", "allow", actor_user_id=u.id, actor_role="admin", ip=ip, details={"next": step})
    await session.commit()
    return ok({"step": step, "challenge_token": challenge, **out})


@router.post("/mfa")
async def mfa(body: MfaIn, request: Request, session: AsyncSession = Depends(get_session)):
    ip = client_ip(request)
    try:
        claims = jwt.decode(body.challenge_token, get_settings().jwt_secret, algorithms=["HS256"], options={"require": ["exp", "sub", "typ"]})
    except jwt.PyJWTError:
        raise Unauthorized("CHALLENGE_INVALID", "That sign in step expired. Start again.")
    if claims.get("typ") != "mfa":
        raise Unauthorized("CHALLENGE_INVALID", "That sign in step expired. Start again.")
    u = await session.get(User, uuid.UUID(claims["sub"]), with_for_update=True)
    if u is None or u.role != "admin" or u.disabled:
        raise Forbidden("FORBIDDEN", "This account cannot use the admin console.")
    key, now = str(u.id), time.time()
    recent = [t for t in _fails.get(key, []) if now - t < WINDOW_S]
    if len(recent) >= MAX_FAILS:
        raise RateLimited("MFA_LOCKED", "Too many wrong codes. Wait ten minutes and sign in again.", int(WINDOW_S - (now - recent[0])))
    enrolling = not u.totp_secret_enc
    enc = u.totp_pending_enc if enrolling else u.totp_secret_enc
    secret = crypto.decrypt(enc) if enc else None
    if secret is None:
        raise Unauthorized("CHALLENGE_INVALID", "That sign in step expired. Start again.")
    matched = totp.verify(secret, body.code, u.totp_last_step)
    if matched is None:
        _fails[key] = recent + [now]
        add_audit(session, "admin.login.mfa", "deny", actor_user_id=u.id, actor_role="admin", ip=ip)
        await session.commit()
        raise Unauthorized("MFA_INVALID", "That authenticator code is not right, or was already used. Wait for the next one.")
    _fails.pop(key, None)
    if enrolling:
        u.totp_secret_enc, u.totp_pending_enc = enc, None
    u.totp_last_step = matched
    tokens = await auth._issue(session, u, uuid.uuid4(), mfa=True)
    add_audit(session, "admin.login", "allow", actor_user_id=u.id, actor_role="admin", ip=ip, details={"enrolled": enrolling})
    await session.commit()
    return ok(tokens)
