import uuid
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.service import slots_for
from app.appointments.rules import check_slot, display_status
from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.notifications.events import appointment_changed
from app.core.deps import Principal, current_principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, ValidationError, NotFound
from app.db import get_session, utcnow
from app.models import Appointment, Patient, User
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["appointments"])
TZ = ZoneInfo("Asia/Kolkata")
SESSIONS = [(time(9, 0), time(13, 0)), (time(15, 0), time(18, 0))]
SLOT = timedelta(minutes=15)
HORIZON_DAYS = 14
MAX_UPCOMING = 3


def day_slots(day: date) -> list[datetime]:
    out = []
    for a, b in SESSIONS:
        t = datetime.combine(day, a, tzinfo=TZ)
        end = datetime.combine(day, b, tzinfo=TZ)
        while t < end:
            out.append(t)
            t += SLOT
    return out


async def _doctor(session: AsyncSession, doctor_id: str) -> User:
    d = await session.get(User, parse_id(doctor_id))
    if d is None or d.role != "doctor" or d.disabled:
        raise NotFound("DOCTOR_NOT_FOUND", "No such doctor.")
    return d


@router.get("/doctors")
async def doctors(principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(User).where(User.role == "doctor", User.disabled.is_(False)).order_by(User.name))).all()
    return ok([{"id": d.id, "name": d.name} for d in rows])


@router.get("/doctors/{doctor_id}/slots")
async def slots(doctor_id: str, day: date = Query(..., alias="date"), available_only: bool = Query(False), principal: Principal = Depends(current_principal),
                session: AsyncSession = Depends(get_session)):
    d = await _doctor(session, doctor_id)
    today = datetime.now(TZ).date()
    if day < today or day > today + timedelta(days=HORIZON_DAYS):
        raise ValidationError("DATE_OUT_OF_RANGE", f"Choose a date within the next {HORIZON_DAYS} days.")
    taken = {a.starts_at for a in (await session.scalars(select(Appointment).where(
        Appointment.doctor_user_id == d.id, Appointment.status != "cancelled",
        Appointment.starts_at >= datetime.combine(day, time.min, tzinfo=TZ),
        Appointment.starts_at < datetime.combine(day + timedelta(days=1), time.min, tzinfo=TZ)))).all()}
    now = datetime.now(TZ)
    out = [{"starts_at": s, "available": s > now and s not in taken} for s in await slots_for(session, d.id, day)]
    return ok([x for x in out if x["available"]] if available_only else out, {"doctor": d.name})


class BookIn(BaseModel):
    doctor_id: str
    starts_at: datetime
    reason: str | None = Field(default=None, max_length=200)


def appt(a: Appointment, **extra) -> dict:
    return {"display_status": display_status(a), "display_key": f"care.appointment.status.{display_status(a)}", "id": a.id, "doctor_id": a.doctor_user_id, "starts_at": a.starts_at, "status": a.status, "reason": a.reason,
            "confirmation": a.confirmation, "confirmation_key": f"care.appointment.confirmation.{a.confirmation}",
            "decline_note": a.decline_note, "rescheduled_from": a.rescheduled_from, **extra}


@router.post("/appointments", status_code=201)
async def book(body: BookIn, principal: Principal = Depends(require_role("patient")), session: AsyncSession = Depends(get_session)):
    patient = await authorize(session, principal, "me", "write", "appointments")
    d = await _doctor(session, body.doctor_id)
    when = await check_slot(session, d, body.starts_at)
    now = datetime.now(TZ)
    upcoming = (await session.scalars(select(Appointment).where(Appointment.patient_id == patient.id, Appointment.starts_at > now,
                                                                Appointment.status == "booked"))).all()
    if len(upcoming) >= MAX_UPCOMING:
        raise Conflict("TOO_MANY_APPOINTMENTS", f"You can have at most {MAX_UPCOMING} upcoming appointments.")
    if any(a.doctor_user_id == d.id and a.starts_at.astimezone(TZ).date() == when.date() for a in upcoming):
        raise Conflict("ALREADY_BOOKED_THAT_DAY", "You already have an appointment with this doctor that day.")
    a = Appointment(patient_id=patient.id, doctor_user_id=d.id, starts_at=when, reason=(body.reason or "").strip() or None, confirmation="pending")
    session.add(a)
    try:
        await session.flush()
        await appointment_changed(session, a, "appointment_booked", "patient")
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise Conflict("SLOT_TAKEN", "Someone just booked that time. Pick another.")
    return ok(appt(a, doctor=d.name))


@router.get("/appointments/mine")
async def mine(principal: Principal = Depends(require_role("patient")), session: AsyncSession = Depends(get_session)):
    """The patient's own appointments. A checked in visit is still upcoming for the patient, so it is returned with
    status "booked" and checked_in true; the stored status is not changed."""
    patient = await authorize(session, principal, "me", "read", "appointments")
    rows = (await session.execute(select(Appointment, User).join(User, User.id == Appointment.doctor_user_id)
                                  .where(Appointment.patient_id == patient.id).order_by(Appointment.starts_at.desc()).limit(50))).all()
    add_audit(session, "patient.read.appointments", "allow", actor_user_id=principal.user_id, actor_role="patient",
              resource_type="appointments", patient_id=patient.id, ip=principal.ip)
    await session.commit()
    return ok([{**appt(a, doctor=u.name), "status": "booked" if a.status == "checked_in" else a.status,
                "checked_in": a.status == "checked_in"} for a, u in rows])


@router.delete("/appointments/{appointment_id}")
async def cancel(appointment_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    a = await session.get(Appointment, parse_id(appointment_id))
    if a is None:
        raise NotFound("APPOINTMENT_NOT_FOUND", "No such appointment.")
    if principal.role == "patient":
        patient = await authorize(session, principal, "me", "write", "appointments")
        if a.patient_id != patient.id:
            await session.commit()
            raise NotFound("APPOINTMENT_NOT_FOUND", "No such appointment.")
    elif principal.role == "doctor":
        if a.doctor_user_id != principal.user_id:
            raise NotFound("APPOINTMENT_NOT_FOUND", "No such appointment.")
    else:
        raise NotFound("APPOINTMENT_NOT_FOUND", "No such appointment.")
    if a.status not in ("booked", "checked_in"):
        raise Conflict("APPOINTMENT_CLOSED", f"This appointment is already {a.status}.")
    a.status, a.updated_at = "cancelled", utcnow()
    await appointment_changed(session, a, "appointment_cancelled", principal.role)
    await session.commit()
    return ok(appt(a))


@router.get("/appointments")
async def queue(day: date | None = Query(None, alias="date"), principal: Principal = Depends(require_role("doctor")),
                session: AsyncSession = Depends(get_session)):
    """The doctor's list for a day. Shows name, age and reason only, which the patient gave when booking."""
    day = day or datetime.now(TZ).date()
    rows = (await session.execute(
        select(Appointment, Patient, User).join(Patient, Patient.id == Appointment.patient_id).join(User, User.id == Patient.user_id)
        .where(Appointment.doctor_user_id == principal.user_id, Appointment.status != "cancelled",
               Appointment.starts_at >= datetime.combine(day, time.min, tzinfo=TZ),
               Appointment.starts_at < datetime.combine(day + timedelta(days=1), time.min, tzinfo=TZ))
        .order_by(Appointment.starts_at))).all()
    def age(p):
        return None if not p.date_of_birth else datetime.now(TZ).year - p.date_of_birth.year
    return ok([appt(a, patient_id=p.id, patient_name=u.name, age=age(p)) for a, p, u in rows], {"date": day.isoformat()})


class StatusIn(BaseModel):
    status: Literal["checked_in", "done", "no_show"]


@router.patch("/appointments/{appointment_id}")
async def set_status(appointment_id: str, body: StatusIn, principal: Principal = Depends(require_role("doctor")),
                     session: AsyncSession = Depends(get_session)):
    a = await session.get(Appointment, parse_id(appointment_id))
    if a is None or a.doctor_user_id != principal.user_id:
        raise NotFound("APPOINTMENT_NOT_FOUND", "No such appointment.")
    if a.status == "cancelled":
        raise Conflict("APPOINTMENT_CLOSED", "This appointment was cancelled.")
    a.status, a.updated_at = body.status, utcnow()
    if a.confirmation == "pending":
        a.confirmation = "confirmed"   # the doctor acting on the visit confirms it
    a.rescheduled_by = None   # acted on by the desk: the Rescheduled word is done, it is an ordinary visit again
    add_audit(session, "appointment.status", "allow", actor_user_id=principal.user_id, actor_role="doctor", patient_id=a.patient_id,
              resource_type="appointment", resource_id=str(a.id), ip=principal.ip, details={"status": body.status})
    await appointment_changed(session, a, None, "doctor")
    await session.commit()
    return ok(appt(a))
