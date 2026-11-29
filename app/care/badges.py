"""One cheap call for the numbers a client shows on tab and menu badges."""
from datetime import timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.care.models import CareMessage, CareTask, RefillRequest
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.db import get_session, utcnow
from app.models import Appointment, Patient
from app.notifications.models import Notification

router = APIRouter(prefix="/api/me", tags=["badges"])


async def _n(session: AsyncSession, *where) -> int:
    return int(await session.scalar(select(func.count()).select_from(where[0]).where(*where[1:])) or 0)


async def compute(session: AsyncSession, role: str, uid) -> dict:
    """The numbers for one user. Shared by GET /api/me/badges and the live badge.update frame. Old fields keep their
    meaning; messages_unread (conversations) and notifications_unread (system items) are the separate counts."""
    now = utcnow()
    notes = await _n(session, Notification, Notification.user_id == uid, Notification.read_at.is_(None))
    if role == "doctor":
        threads = await _n(session, CareMessage, CareMessage.doctor_user_id == uid, CareMessage.sender == "patient", CareMessage.read_at.is_(None))
        return {
            "threads_unread": threads, "messages_unread": threads, "notifications_unread": notes,
            "refills_requested": await _n(session, RefillRequest, RefillRequest.doctor_user_id == uid, RefillRequest.status == "requested"),
            "appointments_pending": await _n(session, Appointment, Appointment.doctor_user_id == uid, Appointment.status == "booked",
                                             Appointment.confirmation == "pending", Appointment.starts_at > now),
            "tasks_overdue": await _n(session, CareTask, CareTask.doctor_user_id == uid, CareTask.status == "open", CareTask.due_at < now),
            "tasks_done_recent": await _n(session, CareTask, CareTask.doctor_user_id == uid, CareTask.status == "done", CareTask.completed_at > now - timedelta(days=7)),
        }
    pid = await session.scalar(select(Patient.id).where(Patient.user_id == uid))
    threads = await _n(session, CareMessage, CareMessage.patient_id == pid, CareMessage.sender == "doctor", CareMessage.read_at.is_(None))
    return {
        "threads_unread": threads, "messages_unread": threads, "notifications_unread": notes,
        "tasks_open": await _n(session, CareTask, CareTask.patient_id == pid, CareTask.status == "open", CareTask.due_at >= now),
        "tasks_overdue": await _n(session, CareTask, CareTask.patient_id == pid, CareTask.status == "open", CareTask.due_at < now),
        "refills_open": await _n(session, RefillRequest, RefillRequest.patient_id == pid, RefillRequest.status == "requested"),
        "appointments_pending": await _n(session, Appointment, Appointment.patient_id == pid, Appointment.status == "booked",
                                         Appointment.confirmation == "pending", Appointment.starts_at > now),
    }


@router.get("/badges")
async def badges(principal: Principal = Depends(require_role("patient", "doctor")), session: AsyncSession = Depends(get_session)):
    return ok(await compute(session, principal.role, principal.user_id))
