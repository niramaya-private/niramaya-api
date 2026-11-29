"""GET /api/me/notifications: system items for the signed in patient or doctor. Conversations live under /api/me/messages."""
import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.clinical.common import parse_id
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import NotFound
from app.db import get_session, utcnow
from app.notifications import service
from app.notifications.models import Notification
from app.realtime.emit import defer, push_badges

router = APIRouter(prefix="/api/me/notifications", tags=["notifications"])
who = require_role("patient", "doctor")


@router.get("")
async def list_notifications(unread: bool = Query(False), limit: int = Query(50, ge=1, le=200), principal: Principal = Depends(who),
                             session: AsyncSession = Depends(get_session)):
    q = select(Notification).where(Notification.user_id == principal.user_id)
    if unread:
        q = q.where(Notification.read_at.is_(None))
    rows = (await session.scalars(q.order_by(Notification.created_at.desc()).limit(limit))).all()
    return ok([service.as_dict(n) for n in rows], {"unread_total": await service.unread_count(session, principal.user_id)})


@router.post("/read-all")
async def read_all(principal: Principal = Depends(who), session: AsyncSession = Depends(get_session)):
    res = await session.execute(update(Notification).where(Notification.user_id == principal.user_id, Notification.read_at.is_(None)).values(read_at=utcnow()))
    if res.rowcount:
        defer(session, push_badges, principal.user_id, principal.role)
    await session.commit()
    return ok({"marked": res.rowcount or 0})


@router.post("/{notification_id}/read")
async def read_one(notification_id: str, principal: Principal = Depends(who), session: AsyncSession = Depends(get_session)):
    n = await session.get(Notification, parse_id(notification_id))
    if n is None or n.user_id != principal.user_id:
        raise NotFound("NOTIFICATION_NOT_FOUND", "No such notification.")
    if n.read_at is None:
        n.read_at = utcnow()
        defer(session, push_badges, principal.user_id, principal.role)
    await session.commit()
    return ok(service.as_dict(n))
