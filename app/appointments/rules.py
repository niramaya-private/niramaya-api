"""Slot rules shared by booking and rescheduling."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.service import slots_for
from app.core.errors import ValidationError
from app.models import Appointment, User

TZ = ZoneInfo("Asia/Kolkata")
HORIZON_DAYS = 14


async def check_slot(session: AsyncSession, doctor: User, starts_at: datetime) -> datetime:
    """Return the start time in clinic time, or raise a stable code. Does not check who is already booked."""
    if starts_at.tzinfo is None:
        raise ValidationError("TIMEZONE_REQUIRED", "starts_at needs a timezone offset, e.g. +05:30.")
    when = starts_at.astimezone(TZ)
    now = datetime.now(TZ)
    if when not in await slots_for(session, doctor.id, when.date()):
        raise ValidationError("SLOT_INVALID", "That is not a bookable time. Choose one of the times shown for this doctor.")
    if when <= now:
        raise ValidationError("SLOT_IN_PAST", "That time has already passed.")
    if when.date() > now.date() + timedelta(days=HORIZON_DAYS):
        raise ValidationError("DATE_OUT_OF_RANGE", f"You can book up to {HORIZON_DAYS} days ahead.")
    return when


def display_status(a: Appointment) -> str:
    """One word for both apps: requested, confirmed, declined, rescheduled, cancelled, completed, checked_in, no_show."""
    if a.status == "cancelled":
        return "declined" if a.confirmation == "declined" else "cancelled"
    if a.status == "done":
        return "completed"
    if a.status in ("checked_in", "no_show"):
        return a.status
    if a.confirmation == "pending":
        return "rescheduled" if a.rescheduled_from else "requested"
    if a.rescheduled_from and a.rescheduled_by == "doctor":
        return "rescheduled"  # the doctor moved it: the patient sees Rescheduled until they or the desk act on it
    return "confirmed"
