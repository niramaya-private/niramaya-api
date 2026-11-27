"""Admin view of the erasure queue, with a dry run and a guarded real run."""
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clinical.common import parse_id
from app.config import get_settings
from app.core.deps import Principal, admin_only
from app.core.envelope import ok
from app.core.errors import Conflict, Forbidden, NotFound, ValidationError
from app.dataportability.erasure import erase_patient
from app.dataportability.models import ErasureRequest
from app.db import get_session, utcnow

router = APIRouter(prefix="/api/admin/erasure-requests", tags=["admin-erasure"])


def out(r: ErasureRequest) -> dict:
    return {"id": r.id, "patient_ref": str(r.patient_id)[:8], "status": r.status, "reason": r.reason, "requested_at": r.requested_at, "scheduled_for": r.scheduled_for,
            "due": r.status == "scheduled" and r.scheduled_for <= utcnow(), "cancelled_at": r.cancelled_at, "started_at": r.started_at, "completed_at": r.completed_at,
            "dry_run_report": r.dry_run_report, "result": r.result, "error": r.error}


@router.get("")
async def queue(status: str | None = Query(None, pattern="^(scheduled|cancelled|running|done|failed)$"), limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
                principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    q = select(ErasureRequest)
    if status:
        q = q.where(ErasureRequest.status == status)
    total = await session.scalar(select(func.count()).select_from(q.subquery()))
    rows = (await session.scalars(q.order_by(ErasureRequest.requested_at.desc()).limit(limit).offset(offset))).all()
    return ok([out(r) for r in rows], {"total": total, "limit": limit, "offset": offset, "execute_enabled": get_settings().erasure_execute_enabled})


async def _get(session, raw) -> ErasureRequest:
    r = await session.get(ErasureRequest, parse_id(raw), with_for_update=True)
    if r is None:
        raise NotFound("ERASURE_NOT_FOUND", "No such erasure request.")
    return r


@router.post("/{req_id}/dry-run")
async def dry_run(req_id: str, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    r = await _get(session, req_id)
    if r.status not in ("scheduled", "failed"):
        raise Conflict("ERASURE_NOT_RUNNABLE", f"This request is {r.status}.")
    report = await erase_patient(session, r, dry_run=True, actor_user_id=principal.user_id)
    return ok(report)


class RunIn(BaseModel):
    dry_run: bool = True
    confirm_ref: str | None = None


@router.post("/{req_id}/run")
async def run(req_id: str, body: RunIn, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    r = await _get(session, req_id)
    if body.dry_run:
        return ok(await erase_patient(session, r, dry_run=True, actor_user_id=principal.user_id))
    if not get_settings().erasure_execute_enabled:
        raise Forbidden("ERASURE_DISABLED", "Real erasure is switched off on this server.")
    if body.confirm_ref != str(r.patient_id)[:8]:
        raise ValidationError("ERASURE_CONFIRM_REQUIRED", "confirm_ref must equal the patient_ref of this request.")
    if r.status == "scheduled" and r.scheduled_for > utcnow():
        raise Conflict("ERASURE_GRACE_ACTIVE", "The 7 day grace period has not ended.", {"scheduled_for": r.scheduled_for.isoformat()})
    return ok(await erase_patient(session, r, dry_run=False, actor_user_id=principal.user_id))
