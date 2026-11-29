import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import graph_sync
from app.clinical.common import get_owned
from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.core.errors import Conflict, ValidationError
from app.db import get_session, utcnow
from app.models import DoseEvent, Medication
from app.patients.access import authorize

router = APIRouter(prefix="/api/patients/{patient_id}", tags=["medications"])
TZ = ZoneInfo("Asia/Kolkata")
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class MedIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    generic_name: str | None = Field(default=None, max_length=120)
    dose_text: str = Field(min_length=1, max_length=60)
    times: list[str] = Field(min_length=1, max_length=6)
    start_date: date | None = None
    end_date: date | None = None
    instructions: str | None = Field(default=None, max_length=300)

    @field_validator("name", "dose_text")
    @classmethod
    def _strip(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("cannot be blank")
        return v

    @field_validator("times")
    @classmethod
    def _times(cls, v):
        bad = [t for t in v if not HHMM.match(t)]
        if bad:
            raise ValueError(f"times must be HH:MM (24 hour): {', '.join(bad)}")
        if len(set(v)) != len(v):
            raise ValueError("times must be unique")
        return sorted(v)

    @model_validator(mode="after")
    def _dates(self):
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("end_date cannot be before start_date")
        return self


def d(m: Medication) -> dict:
    return {"id": m.id, "name": m.name, "generic_name": m.generic_name, "dose_text": m.dose_text, "times": m.times,
            "start_date": m.start_date, "end_date": m.end_date, "instructions": m.instructions, "status": m.status,
            "source": m.source, "created_at": m.created_at, "stopped_at": m.stopped_at}


@router.get("/medications")
async def list_meds(patient_id: str, status: str | None = Query(None, pattern="^(active|stopped)$"),
                    principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "medications")
    q = select(Medication).where(Medication.patient_id == p.id, Medication.deleted_at.is_(None))
    if status:
        q = q.where(Medication.status == status)
    rows = (await session.scalars(q.order_by(Medication.created_at))).all()
    await session.commit()
    return ok([d(m) for m in rows])


@router.post("/medications", status_code=201)
async def add_med(patient_id: str, body: MedIn, bg: BackgroundTasks,
                  principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "medications")
    dup = await session.scalar(select(Medication).where(
        Medication.patient_id == p.id, Medication.deleted_at.is_(None), Medication.status == "active",
        Medication.name.ilike(body.name)))
    if dup:
        raise Conflict("MEDICATION_EXISTS", "That medicine is already active. Stop it first to change the schedule.",
                       {"id": str(dup.id)})
    data = body.model_dump()
    data["start_date"] = data["start_date"] or datetime.now(TZ).date()
    m = Medication(patient_id=p.id, created_by_user_id=principal.user_id,
                   source="patient" if principal.role == "patient" else "doctor", **data)
    session.add(m)
    await session.commit()
    bg.add_task(graph_sync.sync_patient, p.id)
    return ok(d(m))


@router.post("/medications/{med_id}/stop")
async def stop_med(patient_id: str, med_id: str, bg: BackgroundTasks,
                   principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "medications")
    m = await get_owned(session, Medication, med_id, p.id, "MEDICATION_NOT_FOUND")
    if m.status == "stopped":
        raise Conflict("MEDICATION_ALREADY_STOPPED", "That medicine is already stopped.")
    m.status, m.stopped_at = "stopped", utcnow()
    await session.commit()
    bg.add_task(graph_sync.sync_patient, p.id)
    return ok(d(m))


# ---- dose tracking ----
def slots_for(m: Medication, day: date) -> list[datetime]:
    if m.start_date > day or (m.end_date and m.end_date < day):
        return []
    if m.status == "stopped" and m.stopped_at and m.stopped_at.astimezone(TZ).date() < day:
        return []
    slots = [datetime.combine(day, time.fromisoformat(t), tzinfo=TZ) for t in m.times]
    if m.status == "stopped" and m.stopped_at:  # a medicine stopped or voided today has no more doses after that moment
        slots = [s for s in slots if s < m.stopped_at]
    return slots


@router.get("/doses")
async def doses(patient_id: str, day: date | None = Query(None, alias="date"),
                principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "doses")
    day = day or datetime.now(TZ).date()
    meds = (await session.scalars(select(Medication).where(
        Medication.patient_id == p.id, Medication.deleted_at.is_(None)))).all()
    events = {(e.medication_id, e.scheduled_at): e for e in (await session.scalars(select(DoseEvent).where(
        DoseEvent.patient_id == p.id,
        DoseEvent.scheduled_at >= datetime.combine(day, time.min, tzinfo=TZ),
        DoseEvent.scheduled_at < datetime.combine(day + timedelta(days=1), time.min, tzinfo=TZ)))).all()}
    now = utcnow()
    out = []
    for m in meds:
        for slot in slots_for(m, day):
            ev = events.get((m.id, slot))
            status = ev.status if ev else ("missed" if slot + timedelta(hours=2) < now else "pending")
            out.append({"medication_id": m.id, "name": m.name, "dose_text": m.dose_text, "scheduled_at": slot,
                        "status": status, "acted_at": ev.acted_at if ev else None})
    out.sort(key=lambda x: x["scheduled_at"])
    await session.commit()
    taken = sum(1 for o in out if o["status"] == "taken")
    return ok(out, {"date": day.isoformat(), "total": len(out), "taken": taken})


async def _tell_doctors(session, patient, med, status: str) -> None:
    from sqlalchemy import func
    from app.notifications.activity import dose_logged
    day = datetime.now(TZ).date()
    start = datetime.combine(day, time.min, tzinfo=TZ)
    end = start + timedelta(days=1)

    async def window(since) -> dict:
        return dict((await session.execute(select(DoseEvent.status, func.count()).where(
            DoseEvent.patient_id == patient.id, DoseEvent.scheduled_at >= since, DoseEvent.scheduled_at < end).group_by(DoseEvent.status))).all())
    counts, counts3 = await window(start), await window(start - timedelta(days=2))  # 3d is the window the missed doses rule uses
    recent = int(await session.scalar(select(func.count()).select_from(DoseEvent).where(
        DoseEvent.medication_id == med.id, DoseEvent.status == "skipped", DoseEvent.scheduled_at >= start - timedelta(days=2))) or 0)
    await dose_logged(session, patient, med, status, counts.get("taken", 0), counts.get("skipped", 0), recent,
                      d3={"taken": counts3.get("taken", 0), "skipped": counts3.get("skipped", 0)})


class DoseIn(BaseModel):
    medication_id: str
    scheduled_at: datetime
    status: str

    @field_validator("status")
    @classmethod
    def _st(cls, v):
        if v not in {"taken", "skipped"}:
            raise ValueError("must be taken or skipped")
        return v


@router.post("/doses")
async def log_dose(patient_id: str, body: DoseIn, principal: Principal = Depends(current_principal),
                   session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "doses")
    m = await get_owned(session, Medication, body.medication_id, p.id, "MEDICATION_NOT_FOUND")
    if body.scheduled_at.tzinfo is None:
        raise ValidationError("TIMEZONE_REQUIRED", "scheduled_at needs a timezone offset, e.g. +05:30.")
    slot = body.scheduled_at.astimezone(TZ)
    if slot not in slots_for(m, slot.date()):
        raise ValidationError("DOSE_SLOT_INVALID", "That time is not one of this medicine's scheduled doses.",
                              {"allowed_times": m.times})
    if slot > datetime.now(TZ) + timedelta(hours=2):
        raise ValidationError("DOSE_IN_FUTURE", "You cannot log a dose more than 2 hours ahead.")
    await session.execute(pg_insert(DoseEvent).values(
        medication_id=m.id, patient_id=p.id, scheduled_at=slot, status=body.status, acted_at=utcnow())
        .on_conflict_do_update(constraint="uq_dose_slot", set_={"status": body.status, "acted_at": utcnow()}))
    if principal.role == "patient":
        await _tell_doctors(session, p, m, body.status)
    await session.commit()
    return ok({"medication_id": m.id, "scheduled_at": slot, "status": body.status})
