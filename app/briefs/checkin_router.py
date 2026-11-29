"""Pre-visit check-in: the patient answers before an appointment, the doctor gets a cited Draft brief to confirm."""
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.briefs import checkin_brief as brief
from app.briefs.checkin_models import PrevisitCheckin
from app.clinical.common import parse_id
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import get_session, utcnow
from app.models import Appointment
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["checkins"])
patient_only, doctor = require_role("patient"), require_role("doctor")


class Symptom(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    severity: Literal["mild", "moderate", "severe"] | None = None


class MedTaken(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    taken: bool
    note: str | None = Field(default=None, max_length=120)


class CheckinIn(BaseModel):
    appointment_id: str | None = None
    symptoms: list[Symptom] = Field(default_factory=list, max_length=12)
    duration_text: str | None = Field(default=None, max_length=120)
    what_changed: str | None = Field(default=None, max_length=600)
    questions: list[str] = Field(default_factory=list, max_length=8)
    medicines_taken: list[MedTaken] = Field(default_factory=list, max_length=20)

    @field_validator("questions")
    @classmethod
    def _q(cls, v):
        v = [x.strip() for x in v if x.strip()]
        if any(len(x) > 200 for x in v):
            raise ValueError("each question is at most 200 characters")
        return v

    @model_validator(mode="after")
    def _some(self):
        if not (self.symptoms or self.questions or (self.what_changed or "").strip()):
            raise ValueError("CHECKIN_EMPTY")
        return self


class ConfirmIn(BaseModel):
    edited_text: str | None = Field(default=None, max_length=3000)


def row(c: PrevisitCheckin, starts_at: datetime | None = None) -> dict:
    return {"id": c.id, "appointment_id": c.appointment_id, "starts_at": starts_at, "status": "reviewed" if c.brief_status == "confirmed" else "submitted",
            "answers": c.answers, "created_at": c.created_at, "updated_at": c.updated_at}


@router.post("/patients/me/checkins", status_code=201)
async def submit(body: CheckinIn, response: Response, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "checkin")
    appt = None
    if body.appointment_id:
        appt = await session.get(Appointment, parse_id(body.appointment_id))
        if appt is None or appt.patient_id != p.id or appt.status == "cancelled":
            await session.commit()
            raise NotFound("APPOINTMENT_NOT_FOUND", "No such appointment.")
        if appt.starts_at <= utcnow() or appt.status not in ("booked", "checked_in"):
            await session.commit()
            raise Conflict("APPOINTMENT_NOT_UPCOMING", "Check in before an upcoming appointment.")
    answers = body.model_dump(exclude={"appointment_id"}, mode="json")
    existing = await session.scalar(select(PrevisitCheckin).where(PrevisitCheckin.appointment_id == appt.id).with_for_update()) if appt else None
    if existing is not None:
        if existing.brief_status == "confirmed":
            await session.commit()
            raise Conflict("CHECKIN_LOCKED", "Your doctor already reviewed this check-in.")
        existing.answers, existing.brief, existing.brief_status, existing.updated_at = answers, None, "none", utcnow()
        c, response.status_code = existing, 200
    else:
        c = PrevisitCheckin(patient_id=p.id, appointment_id=appt.id if appt else None, answers=answers)
        session.add(c)
    from app.notifications.activity import checkin_submitted
    await checkin_submitted(session, p, appt)
    await session.commit()
    return ok(row(c, appt.starts_at if appt else None))


@router.get("/patients/me/checkins")
async def mine(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "checkin")
    rows = (await session.execute(select(PrevisitCheckin, Appointment.starts_at).outerjoin(Appointment, Appointment.id == PrevisitCheckin.appointment_id)
                                  .where(PrevisitCheckin.patient_id == p.id).order_by(PrevisitCheckin.created_at.desc()).limit(50))).all()
    await session.commit()
    return ok([row(c, s) for c, s in rows])


@router.get("/patients/{patient_id}/checkins")
async def for_doctor(patient_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "checkin")
    rows = (await session.execute(select(PrevisitCheckin, Appointment.starts_at).outerjoin(Appointment, Appointment.id == PrevisitCheckin.appointment_id)
                                  .where(PrevisitCheckin.patient_id == p.id).order_by(PrevisitCheckin.created_at.desc()).limit(50))).all()
    await session.commit()
    return ok([{**row(c, s), "brief_status": c.brief_status} for c, s in rows])


async def _get(session, principal, patient_id: str, checkin_id: str, scope: str):
    p = await authorize(session, principal, patient_id, scope, "checkin_brief")
    c = await session.get(PrevisitCheckin, parse_id(checkin_id), with_for_update=scope == "write")
    if c is None or c.patient_id != p.id:
        await session.commit()
        raise NotFound("CHECKIN_NOT_FOUND", "No such check-in.")
    return p, c


@router.get("/patients/{patient_id}/checkins/{checkin_id}/brief")
async def get_brief(patient_id: str, checkin_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    p, c = await _get(session, principal, patient_id, checkin_id, "read")
    if c.brief_status == "none":
        await brief.generate(session, p, c)  # generated under this doctor's consent, never in the background
    await session.commit()
    return ok({**brief.brief_dict(c), "answers": c.answers})


@router.post("/patients/{patient_id}/checkins/{checkin_id}/brief/regenerate")
async def regenerate(patient_id: str, checkin_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    p, c = await _get(session, principal, patient_id, checkin_id, "write")
    if c.brief_status == "confirmed":
        await session.commit()
        raise Conflict("BRIEF_CONFIRMED", "This brief is confirmed and cannot be regenerated.")
    await brief.generate(session, p, c)
    await session.commit()
    return ok({**brief.brief_dict(c), "answers": c.answers})


@router.post("/patients/{patient_id}/checkins/{checkin_id}/brief/confirm")
async def confirm(patient_id: str, checkin_id: str, body: ConfirmIn | None = None, principal: Principal = Depends(doctor),
                  session: AsyncSession = Depends(get_session)):
    p, c = await _get(session, principal, patient_id, checkin_id, "write")
    if c.brief_status == "none":
        await session.commit()
        raise Conflict("BRIEF_NOT_GENERATED", "Open the brief first, then confirm it.")
    if c.brief_status != "confirmed":
        c.brief_status, c.brief_confirmed_by, c.brief_confirmed_at = "confirmed", principal.user_id, utcnow()
        if body and body.edited_text and body.edited_text.strip():
            c.brief_edited_text = body.edited_text.strip()
    await session.commit()
    return ok({**brief.brief_dict(c), "answers": c.answers})
