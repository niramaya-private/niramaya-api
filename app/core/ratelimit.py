"""Rate limits counted from audit rows, so they hold across processes and restarts."""
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import RateLimited
from app.db import utcnow
from app.models import AuditLog


async def enforce(session: AsyncSession, action: str, limit: int, window_s: int, *, ip: str | None = None,
                  actor=None, resource_id: str | None = None, code: str = "RATE_LIMITED") -> None:
    """Raise RateLimited when more than `limit` audit rows with this action exist in the window for the same key."""
    q = select(func.count()).select_from(AuditLog).where(AuditLog.action == action, AuditLog.ts > utcnow() - timedelta(seconds=window_s))
    if ip is not None:
        q = q.where(AuditLog.ip == ip)
    if actor is not None:
        q = q.where(AuditLog.actor_user_id == actor)
    if resource_id is not None:
        q = q.where(AuditLog.resource_id == resource_id)
    if (await session.scalar(q) or 0) >= limit:
        raise RateLimited(code, "Too many attempts. Try again in a minute.", window_s)
