"""Reschedule by the patient, confirm or decline by the doctor. Booking, listing and cancel live in app/appointments."""
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.appointments.router import appt
from app.appointments.rules import TZ, check_slot
from app.audit.service import add_audit
from app.care.relation import age_of
from app.clinical.common import parse_id
from app.notifications.events import appointment_changed
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound
from app.db import get_session, utcnow
from app.models import Appointment, Patient, User
from app.patients.access import authorize

router = APIRouter(prefix="/api/appointments", tags=["appointments"])


class RescheduleIn(BaseModel):
    starts_at: datetime


class MoveIn(BaseModel):
    starts_at: datetime
    note: str | None = Field(default=None, max_length=300)


class DeclineIn(BaseModel):
    note: str | None = Field(default=None, max_length=300)


@router.get("/pending")
async def pending(principal: Principal = Depends(require_role("doctor")), session: AsyncSession = Depends(get_session)):
    """Upcoming booked appointments waiting for this doctor to confirm. Name, age and reason only, as the patient gave them."""
    rows = (await session.execute(
        select(Appointment, Patient, User).join(Patient, Patient.id == Appointment.patient_id).join(User, User.id == Patient.user_id)
        .where(Appointment.doctor_user_id == principal.user_id, Appointment.status == "booked", Appointment.confirmation == "pending",
               Appointment.starts_at > utcnow()).order_by(Appointment.starts_at).limit(200))).all()
    return ok([appt(a, patient_id=p.id, patient_name=u.name, age=age_of(p)) for a, p, u in rows], {"count": len(rows)})


@router.post("/{appointment_id}/reschedule")
async def reschedule(appointment_id: str, body: RescheduleIn, principal: Principal = Depends(require_role("patient")),
                     session: AsyncSession = Depends(get_session)):
    patient = await authorize(session, principal, "me", "write", "appointments")
    a = await session.get(Appointment, parse_id(appointment_id), with_for_update=True)
    if a is None or a.patient_id != patient.id:
        await session.commit()
        raise NotFound("APPOINTMENT_NOT_FOUND", "No such appointment.")
    if a.status == "checked_in":
        raise Conflict("APPOINTMENT_CHECKED_IN", "You are already checked in for this visit, so it cannot be moved.")
    if a.status != "booked":
        raise Conflict("APPOINTMENT_CLOSED", f"This appointment is already {a.status}.")
    d = await session.get(User, a.doctor_user_id)
    when = await check_slot(session, d, body.starts_at)
    if when == a.starts_at.astimezone(TZ):
        raise Conflict("SAME_SLOT", "That is the time you already have.")
    others = (await session.scalars(select(Appointment).where(Appointment.patient_id == patient.id, Appointment.id != a.id, Appointment.status == "booked",
                                                              Appointment.doctor_user_id == d.id, Appointment.starts_at > utcnow()))).all()
    if any(o.starts_at.astimezone(TZ).date() == when.date() for o in others):
        raise Conflict("ALREADY_BOOKED_THAT_DAY", "You already have an appointment with this doctor that day.")
    old = a.starts_at
    a.rescheduled_from, a.rescheduled_by, a.starts_at, a.confirmation, a.updated_at = old, "patient", when, "pending", utcnow()
    try:
        await appointment_changed(session, a, "appointment_rescheduled", "patient")
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise Conflict("SLOT_TAKEN", "Someone just booked that time. Pick another.")
    return ok(appt(a, doctor=d.name))


async def _doctor_row(session: AsyncSession, principal: Principal, appointment_id: str) -> Appointment:
    a = await session.get(Appointment, parse_id(appointment_id), with_for_update=True)
    if a is None or a.doctor_user_id != principal.user_id:
        raise NotFound("APPOINTMENT_NOT_FOUND", "No such appointment.")
    return a


def _audit(session, principal, a, action, **details):
    add_audit(session, action, "allow", actor_user_id=principal.user_id, actor_role="doctor", patient_id=a.patient_id,
              resource_type="appointment", resource_id=str(a.id), ip=principal.ip, details=details or None)


@router.post("/{appointment_id}/confirm")
async def confirm(appointment_id: str, principal: Principal = Depends(require_role("doctor")), session: AsyncSession = Depends(get_session)):
    a = await _doctor_row(session, principal, appointment_id)
    if a.status != "booked" or a.confirmation != "pending":
        raise Conflict("APPOINTMENT_NOT_PENDING", "This appointment is not waiting for confirmation.")
    a.confirmation, a.updated_at = "confirmed", utcnow()
    _audit(session, principal, a, "appointment.confirm")
    await appointment_changed(session, a, "appointment_confirmed", "doctor")
    await session.commit()
    return ok(appt(a))


@router.post("/{appointment_id}/decline")
async def decline(appointment_id: str, body: DeclineIn, principal: Principal = Depends(require_role("doctor")),
                  session: AsyncSession = Depends(get_session)):
    a = await _doctor_row(session, principal, appointment_id)
    if a.status != "booked":
        raise Conflict("APPOINTMENT_CLOSED", f"This appointment is already {a.status}.")
    a.status, a.confirmation, a.decline_note, a.updated_at = "cancelled", "declined", (body.note or "").strip() or None, utcnow()
    _audit(session, principal, a, "appointment.decline")
    await appointment_changed(session, a, "appointment_declined", "doctor")
    await session.commit()
    return ok(appt(a))


@router.post("/{appointment_id}/move")
async def move(appointment_id: str, body: MoveIn, principal: Principal = Depends(require_role("doctor")), session: AsyncSession = Depends(get_session)):
    """The doctor moves a booked visit to another of their own slots. The patient is told (appointment_moved) and sees it as Rescheduled."""
    a = await _doctor_row(session, principal, appointment_id)
    if a.status != "booked":
        raise Conflict("APPOINTMENT_CLOSED", f"This appointment is already {a.status}.")
    d = await session.get(User, a.doctor_user_id)
    when = await check_slot(session, d, body.starts_at)
    if when == a.starts_at.astimezone(TZ):
        raise Conflict("SAME_SLOT", "That is the time it already has.")
    a.rescheduled_from, a.rescheduled_by, a.starts_at, a.confirmation, a.decline_note, a.updated_at = a.starts_at, "doctor", when, "confirmed", (body.note or "").strip() or None, utcnow()
    _audit(session, principal, a, "appointment.move", to=when.isoformat())
    try:
        await appointment_changed(session, a, "appointment_moved", "doctor")
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise Conflict("SLOT_TAKEN", "That time is already booked. Pick another.")
    return ok(appt(a))
