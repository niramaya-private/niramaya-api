"""Admin sign in. Enrolled admins: email, then the authenticator code. First time: email, emailed code, QR, confirm a code.
Only this path issues a token the admin routes accept."""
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
_fails: dict[str, list[float]] = {}  # user id, "id:<identifier>" or "ip:<ip>" -> recent failures (one API process)
MAX_FAILS, WINDOW_S = 5, 600
MAX_IP_FAILS, MAX_START = 20, 40  # wrong codes per IP, and /start calls per IP, per window
_DUMMY_SECRET = totp.new_secret()  # burned on unknown accounts so the code check takes about as long
_MAX_KEYS = 20000


class OtpIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=160)


class LoginIn(OtpIn):
    code: str = Field(min_length=4, max_length=8)


class MfaIn(BaseModel):
    challenge_token: str | None = Field(default=None, min_length=20, max_length=1200)
    identifier: str | None = Field(default=None, min_length=3, max_length=160)
    code: str = Field(min_length=6, max_length=8)


def _recent(key: str, now: float) -> list[float]:
    recent = [t for t in _fails.get(key, []) if now - t < WINDOW_S]
    if not recent:
        _fails.pop(key, None)
    return recent


def _hit(key: str, now: float) -> None:
    if len(_fails) > _MAX_KEYS:  # unknown identifiers must not grow memory without bound
        for k in [k for k, v in _fails.items() if not v or now - v[-1] >= WINDOW_S]:
            del _fails[k]
    _fails[key] = _recent(key, now) + [now]


def _locked(keys: list[tuple[str, int]], now: float) -> None:
    for key, limit in keys:
        recent = _recent(key, now)
        if len(recent) >= limit:
            raise RateLimited("MFA_LOCKED", "Too many wrong codes. Wait ten minutes and sign in again.", int(WINDOW_S - (now - recent[0])))


async def _admin(session: AsyncSession, raw: str) -> User | None:
    _, ident = normalize_identifier(raw)
    u = await session.scalar(select(User).where(User.identifier == ident))
    return u if u is not None and u.role == "admin" else None


@router.post("/start")
async def start(body: OtpIn, request: Request, session: AsyncSession = Depends(get_session)):
    """First screen. `verify` (ask for the authenticator code) for every address except an enabled admin with no authenticator,
    which gets `code` (email code, then enrolment). Unknown and non admin addresses look enrolled and fail at the code check."""
    ip, now = client_ip(request), time.time()
    _locked([(f"start:{ip}", MAX_START)], now)
    _hit(f"start:{ip}", now)
    u = await _admin(session, body.identifier)
    return ok({"step": "code" if u is not None and not u.disabled and not u.totp_secret_enc else "verify"})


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
    """Second step. With a challenge token (after the emailed code): confirms enrolment or verifies. With an identifier and no
    token: only for an admin that already has an authenticator. Everything else fails with the same generic error."""
    ip = client_ip(request)
    direct = body.challenge_token is None
    if direct and body.identifier is None:
        raise Unauthorized("CHALLENGE_INVALID", "That sign in step expired. Start again.")
    now = time.time()
    if direct:
        _, ident = normalize_identifier(body.identifier)
        keys = [(f"id:{ident}", MAX_FAILS), (f"ip:{ip}", MAX_IP_FAILS)]
        _locked(keys, now)  # applies to unknown identifiers too
        u = await _admin(session, ident)
        if u is not None:
            u = await session.get(User, u.id, with_for_update=True)
        secret = crypto.decrypt(u.totp_secret_enc) if u is not None and not u.disabled and u.totp_secret_enc else None
        enrolling = False
        if secret is None:  # unknown, not an admin, disabled or not enrolled: burn the same work, then fail like a wrong code
            totp.verify(_DUMMY_SECRET, body.code, None)
            for k, _ in keys:
                _hit(k, now)
            add_audit(session, "admin.login.mfa", "deny", ip=ip, details={"identifier": mask(body.identifier), "reason": "not_enrolled_admin"})
            await session.commit()
            raise Unauthorized("MFA_INVALID", "That authenticator code is not right, or was already used. Wait for the next one.")
        key = str(u.id)
        keys.append((key, MAX_FAILS))
        _locked(keys, now)
        enc = u.totp_secret_enc
    else:
        try:
            claims = jwt.decode(body.challenge_token, get_settings().jwt_secret, algorithms=["HS256"], options={"require": ["exp", "sub", "typ"]})
        except jwt.PyJWTError:
            raise Unauthorized("CHALLENGE_INVALID", "That sign in step expired. Start again.")
        if claims.get("typ") != "mfa":
            raise Unauthorized("CHALLENGE_INVALID", "That sign in step expired. Start again.")
        u = await session.get(User, uuid.UUID(claims["sub"]), with_for_update=True)
        if u is None or u.role != "admin" or u.disabled:
            raise Forbidden("FORBIDDEN", "This account cannot use the admin console.")
        key = str(u.id)
        keys = [(key, MAX_FAILS), (f"ip:{ip}", MAX_IP_FAILS)]
        _locked(keys, now)
        enrolling = not u.totp_secret_enc
        enc = u.totp_pending_enc if enrolling else u.totp_secret_enc
        secret = crypto.decrypt(enc) if enc else None
        if secret is None:
            raise Unauthorized("CHALLENGE_INVALID", "That sign in step expired. Start again.")
    matched = totp.verify(secret, body.code, u.totp_last_step)
    if matched is None:
        for k, _ in keys:
            _hit(k, now)
        add_audit(session, "admin.login.mfa", "deny", actor_user_id=u.id, actor_role="admin", ip=ip)
        await session.commit()
        raise Unauthorized("MFA_INVALID", "That authenticator code is not right, or was already used. Wait for the next one.")
    for k, _ in keys:
        if not k.startswith("ip:"):
            _fails.pop(k, None)
    if enrolling:
        u.totp_secret_enc, u.totp_pending_enc = enc, None
    u.totp_last_step = matched
    tokens = await auth._issue(session, u, uuid.uuid4(), mfa=True)
    add_audit(session, "admin.login", "allow", actor_user_id=u.id, actor_role="admin", ip=ip, details={"enrolled": enrolling, "direct": direct})
    await session.commit()
    return ok(tokens)
