"""The scan flow shared by the desk device and the browser fallback."""
import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.hardware import qr as qrsvc
from app.realtime.hub import hub


async def scan(session: AsyncSession, qr_string: str, doctor_id: uuid.UUID, *, via: str,
               device_name: str | None, device_id: uuid.UUID | None = None, actor_role: str, actor_user_id: uuid.UUID | None, ip: str | None) -> dict:
    qr, patient, user = await qrsvc.resolve_qr(session, qr_string)
    grant, created = await qrsvc.grant_from_qr(session, qr, doctor_id, user.id, device_id=device_id, via=via)
    add_audit(session, "hardware.qr_scan", "allow", actor_user_id=actor_user_id, actor_role=actor_role,
              resource_type="patient", patient_id=patient.id, ip=ip,
              details={"via": via, "device": device_name, "new_grant": created, "doctor_id": str(doctor_id)})
    # OPD: a scan checks the patient in for today's booked appointment with this doctor
    from app.models import Appointment
    tz = ZoneInfo("Asia/Kolkata")
    today = datetime.now(tz).date()
    appt = await session.scalar(select(Appointment).where(
        Appointment.patient_id == patient.id, Appointment.doctor_user_id == doctor_id, Appointment.status == "booked",
        Appointment.starts_at >= datetime.combine(today, time.min, tzinfo=tz),
        Appointment.starts_at < datetime.combine(today + timedelta(days=1), time.min, tzinfo=tz)).order_by(Appointment.starts_at))
    if appt:
        appt.status, appt.confirmation = "checked_in", "confirmed"   # arriving at the desk confirms the visit
    await session.commit()
    info = {"patient_id": str(patient.id), "name": user.name, "first_name": qrsvc.first_name(user),
            "age": qrsvc.age_of(patient.date_of_birth), "scopes": grant.scopes,
            "grant_expires_at": grant.expires_at.isoformat(), "via": via, "device": device_name,
            "language": user.preferred_language, "appointment_at": appt.starts_at.isoformat() if appt else None}
    reached = await hub.publish(doctor_id, "qr_scan", info)
    return {"info": info, "doctor_notified": reached > 0}
