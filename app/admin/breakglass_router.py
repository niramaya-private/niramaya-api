"""A doctor who must see a record without time to ask the patient. Allowed, never silent: a written reason, 30 minutes,
read only, limited per day, always audited and reviewed by an admin."""
from datetime import timedelta

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import NotFound, RateLimited, ValidationError
from app.db import get_session, utcnow
from app.models import AccessGrant, BreakGlass, ClinicSetting, Patient

router = APIRouter(prefix="/api/break-glass", tags=["break-glass"])
DURATION = timedelta(minutes=30)


class OpenIn(BaseModel):
    patient_id: str
    reason: str = Field(min_length=15, max_length=300)


@router.post("", status_code=201)
async def open_access(body: OpenIn, principal: Principal = Depends(require_role("doctor")), session: AsyncSession = Depends(get_session)):
    pid = parse_id(body.patient_id)
    if await session.get(Patient, pid) is None:
        raise NotFound("PATIENT_NOT_FOUND", "No such patient.")
    if len(body.reason.strip()) < 15:
        raise ValidationError("BREAK_GLASS_REASON", "Write a clear reason, at least a short sentence.")
    cfg = await session.get(ClinicSetting, "security")
    limit = int((cfg.value if cfg else {}).get("max_break_glass_per_day", 3))
    today = await session.scalar(select(func.count()).select_from(BreakGlass).where(BreakGlass.doctor_user_id == principal.user_id,
                                                                                    BreakGlass.created_at > utcnow() - timedelta(hours=24)))
    if (today or 0) >= limit:
        add_audit(session, "breakglass.open", "deny", actor_user_id=principal.user_id, actor_role="doctor", patient_id=pid, ip=principal.ip, details={"reason": "daily_limit"})
        await session.commit()
        raise RateLimited("BREAK_GLASS_LIMIT", f"You have used break-glass {limit} times in 24 hours. Ask an admin.", 3600)
    now = utcnow()
    g = AccessGrant(patient_id=pid, grantee_user_id=principal.user_id, scopes=["read"], source="break_glass", granted_by_user_id=principal.user_id, expires_at=now + DURATION)
    session.add(g)
    await session.flush()
    bg = BreakGlass(doctor_user_id=principal.user_id, patient_id=pid, grant_id=g.id, reason=body.reason.strip(), expires_at=g.expires_at)
    session.add(bg)
    add_audit(session, "breakglass.open", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="break_glass", patient_id=pid,
              ip=principal.ip, details={"reason": bg.reason, "minutes": 30})
    await session.commit()
    return ok({"id": bg.id, "patient_id": pid, "expires_at": bg.expires_at, "scopes": ["read"]}, {"note": "Read only, 30 minutes. An admin will review this."})


@router.get("/mine")
async def mine(principal: Principal = Depends(require_role("doctor")), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(BreakGlass).where(BreakGlass.doctor_user_id == principal.user_id).order_by(BreakGlass.created_at.desc()).limit(20))).all()
    now = utcnow()
    return ok([{"id": r.id, "patient_id": r.patient_id, "reason": r.reason, "created_at": r.created_at, "expires_at": r.expires_at, "active": r.expires_at > now,
                "review_outcome": r.review_outcome} for r in rows])
