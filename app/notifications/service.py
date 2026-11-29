"""Create system notifications. The row is written in the caller's transaction, the live push goes out after it commits."""
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import utcnow
from app.notifications.models import Notification
from app.realtime.emit import defer, push_badges, push_notification

KINDS = ("doctor_update", "refill_requested", "refill_decided", "appointment_booked", "appointment_confirmed", "appointment_declined",
         "appointment_rescheduled", "appointment_cancelled", "task_assigned", "task_done", "referral_update", "summary_released",
         "appointment_moved", "prescription_signed", "result_released", "document_uploaded", "checkin_submitted", "vaccination_added",
         "vitals_abnormal", "missed_doses", "results_ready")


def as_dict(n: Notification) -> dict:
    return {"id": n.id, "kind": n.kind, "params": n.params or {}, "target": n.target, "patient_id": n.patient_id,
            "created_at": n.created_at, "read_at": n.read_at, "unread": n.read_at is None}


async def notify(session: AsyncSession, user_id: uuid.UUID, role: str, kind: str, *, params: dict | None = None, target: dict | None = None,
                 patient_id: uuid.UUID | None = None, source_id: uuid.UUID | None = None) -> Notification:
    n = Notification(user_id=user_id, kind=kind, params=params, target=target, patient_id=patient_id, source_id=source_id)
    session.add(n)
    await session.flush()
    item = {**as_dict(n), "id": str(n.id), "patient_id": str(patient_id) if patient_id else None, "created_at": n.created_at.isoformat()}
    defer(session, push_notification, user_id, role, item)
    return n


async def unread_count(session: AsyncSession, user_id: uuid.UUID) -> int:
    return int(await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == user_id, Notification.read_at.is_(None))) or 0)


async def mark_source_read(session: AsyncSession, user_id: uuid.UUID, role: str, source_id: uuid.UUID) -> None:
    """Reading the thing a notification points at (a doctor update) reads the notification too."""
    res = await session.execute(update(Notification).where(Notification.user_id == user_id, Notification.source_id == source_id,
                                                           Notification.read_at.is_(None)).values(read_at=utcnow()))
    if res.rowcount:
        defer(session, push_badges, user_id, role)
