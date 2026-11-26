import uuid
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import Principal, admin_only
from app.core.envelope import ok
from app.admin.service import TZ
from app.db import get_session
from app.models import AuditLog

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/audit")
async def list_audit(
    limit: int = Query(50, ge=1, le=200),
    before_id: int | None = Query(None, ge=1),
    action: str | None = Query(None, max_length=60),
    outcome: str | None = Query(None, pattern="^(allow|deny|error)$"),
    actor_role: str | None = Query(None, max_length=20),
    search: str | None = Query(None, max_length=60, alias="q"),
    actor_user_id: uuid.UUID | None = None,
    since: date | None = None,
    until: date | None = None,
    principal: Principal = Depends(admin_only()),
    session: AsyncSession = Depends(get_session),
):
    q = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit + 1)
    if before_id:
        q = q.where(AuditLog.id < before_id)
    if action:
        q = q.where(AuditLog.action == action)
    if outcome:
        q = q.where(AuditLog.outcome == outcome)
    if actor_role:
        q = q.where(AuditLog.actor_role == actor_role)
    if actor_user_id:
        q = q.where(AuditLog.actor_user_id == actor_user_id)
    if since:
        q = q.where(AuditLog.ts >= datetime.combine(since, datetime.min.time(), tzinfo=TZ))
    if until:
        q = q.where(AuditLog.ts < datetime.combine(until + timedelta(days=1), datetime.min.time(), tzinfo=TZ))
    if search:
        q = q.where(AuditLog.action.ilike(f"%{search}%") | AuditLog.resource_type.ilike(f"%{search}%") | AuditLog.resource_id.ilike(f"%{search}%"))
    rows = (await session.scalars(q)).all()
    page, more = rows[:limit], len(rows) > limit
    items = [{
        "id": r.id, "ts": r.ts, "action": r.action, "outcome": r.outcome, "actor_role": r.actor_role,
        "actor_user_id": r.actor_user_id, "resource_type": r.resource_type, "resource_id": r.resource_id,
        "request_id": r.request_id, "details": r.details, "sealed": r.row_hash is not None,
        "row_hash": r.row_hash, "prev_hash": r.prev_hash,
    } for r in page]
    return ok(items, {"next_before_id": page[-1].id if more and page else None, "count": len(items)})
