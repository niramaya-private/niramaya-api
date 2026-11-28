"""Patient side: invite a caregiver, see who has access, revoke, read the caregiver access log."""
import hashlib
import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.auth.identifiers import mask, normalize_identifier
from app.caregivers.access import SCOPES, parse_link
from app.caregivers.models import CaregiverLink
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import get_session, utcnow
from app.models import AuditLog, User
from app.patients.access import authorize

router = APIRouter(prefix="/api/patients/me/caregivers", tags=["caregivers"])
patient_only = require_role("patient")
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
MAX_LIVE = 5


def hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


class InviteIn(BaseModel):
    identifier: str | None = Field(default=None, max_length=160)
    label: str | None = Field(default=None, max_length=60)
    scopes: list[str] = Field(default_factory=lambda: ["doses", "appointments"], max_length=10)
    days: int = Field(default=30, ge=1, le=90)


def live(link: CaregiverLink) -> bool:
    return link.status in ("invited", "active") and link.expires_at > utcnow()


@router.post("", status_code=201)
async def invite(body: InviteIn, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "caregivers")
    bad = [x for x in body.scopes if x not in SCOPES]
    if bad or not body.scopes:
        raise ValidationError("CAREGIVER_SCOPE_INVALID", "Choose from doses, appointments and messages. Records cannot be shared with a caregiver.", {"allowed": list(SCOPES)})
    scopes = sorted(set(body.scopes))
    ident = None
    if body.identifier and body.identifier.strip():
        _, ident = normalize_identifier(body.identifier)
        if ident == principal.user.identifier:
            raise ValidationError("CAREGIVER_SELF", "You cannot invite yourself.")
    rows = (await session.scalars(select(CaregiverLink).where(CaregiverLink.patient_id == p.id, CaregiverLink.status.in_(["invited", "active"])))).all()
    if sum(live(r) for r in rows) >= MAX_LIVE:
        raise Conflict("CAREGIVER_LIMIT", f"You can have up to {MAX_LIVE} caregivers at a time. Remove one first.")
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    link = CaregiverLink(patient_id=p.id, invite_identifier=ident, code_hash=hash_code(code), scopes=scopes, status="invited",
                         label=(body.label or "").strip() or None, expires_at=utcnow() + timedelta(days=body.days))
    session.add(link)
    await session.flush()
    add_audit(session, "caregiver.invite", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="caregiver", resource_id=str(link.id), patient_id=p.id, ip=principal.ip, details={"scopes": link.scopes})
    await session.commit()
    return ok({"id": link.id, "status": link.status, "scopes": link.scopes, "expires_at": link.expires_at, "invite_code": code},
              {"note": "The code is shown once. Share it with the person you chose."})


@router.get("")
async def list_links(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "caregivers")
    rows = (await session.scalars(select(CaregiverLink).where(CaregiverLink.patient_id == p.id).order_by(CaregiverLink.created_at.desc()).limit(50))).all()
    uids = {r.caregiver_user_id for r in rows if r.caregiver_user_id}
    names = {u.id: u.name for u in (await session.scalars(select(User).where(User.id.in_(uids)))).all()} if uids else {}
    last = dict((await session.execute(select(AuditLog.resource_id, func.max(AuditLog.ts)).where(AuditLog.patient_id == p.id, AuditLog.action.like("caregiver.read.%"), AuditLog.outcome == "allow").group_by(AuditLog.resource_id))).all()) 
    out = []
    for r in rows:
        status = "expired" if r.status in ("invited", "active") and r.expires_at <= utcnow() else r.status
        out.append({"id": r.id, "status": status, "caregiver_name": names.get(r.caregiver_user_id), "identifier_masked": mask(r.invite_identifier) if r.invite_identifier else None,
                    "label": r.label, "scopes": r.scopes, "expires_at": r.expires_at, "accepted_at": r.accepted_at, "revoked_at": r.revoked_at, "last_access_at": last.get(str(r.id))})
    await session.commit()
    return ok(out)


@router.delete("/{link_id}")
async def revoke(link_id: str, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "caregivers")
    link = await session.get(CaregiverLink, parse_link(link_id))
    if link is None or link.patient_id != p.id:
        await session.commit()
        raise NotFound("CAREGIVER_LINK_NOT_FOUND", "No such caregiver link.")
    if link.status in ("invited", "active"):
        link.status, link.revoked_at = "revoked", utcnow()
    await session.commit()
    return ok({"id": link.id, "status": link.status})


@router.get("/access-log")
async def access_log(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "caregiver_log")
    events = (await session.scalars(select(AuditLog).where(AuditLog.patient_id == p.id, AuditLog.action.like("caregiver.%"), AuditLog.actor_user_id.is_not(None)).order_by(AuditLog.id.desc()).limit(100))).all()
    ids = {e.actor_user_id for e in events}
    names = {u.id: u.name for u in (await session.scalars(select(User).where(User.id.in_(ids)))).all()} if ids else {}
    await session.commit()
    what = {"caregiver.read.doses": "viewed your doses", "caregiver.read.appointments": "viewed your appointments", "caregiver.read.messages": "viewed your messages",
            "caregiver.accept": "accepted your invite", "caregiver.redeem": "used your invite code"}
    return ok({"events": [{"when": e.ts, "caregiver_name": names.get(e.actor_user_id), "what": what.get(e.action, e.action), "allowed": e.outcome == "allow"} for e in events]})
