"""Slot rules shared by booking and rescheduling."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.service import slots_for
from app.core.errors import ValidationError
from app.models import User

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
