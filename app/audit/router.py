from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.db import get_session
from app.models import AuditLog

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/audit")
async def list_audit(
    limit: int = Query(50, ge=1, le=200),
    before_id: int | None = Query(None, ge=1),
    action: str | None = Query(None, max_length=60),
    principal: Principal = Depends(require_role("admin")),
    session: AsyncSession = Depends(get_session),
):
    q = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit + 1)
    if before_id:
        q = q.where(AuditLog.id < before_id)
    if action:
        q = q.where(AuditLog.action == action)
    rows = (await session.scalars(q)).all()
    page, more = rows[:limit], len(rows) > limit
    items = [{
        "id": r.id, "ts": r.ts, "action": r.action, "outcome": r.outcome, "actor_role": r.actor_role,
        "actor_user_id": r.actor_user_id, "resource_type": r.resource_type, "resource_id": r.resource_id,
        "request_id": r.request_id, "details": r.details,
    } for r in page]
    return ok(items, {"next_before_id": page[-1].id if more and page else None, "count": len(items)})
