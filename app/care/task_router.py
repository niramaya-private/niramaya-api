"""Follow-up tasks a doctor sets for a patient: 'check BP in 2 weeks'. The patient marks them done or logs the reading."""
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, ValidationError as PydanticError, field_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.care.models import CareTask
from app.clinical.common import parse_id
from app.clinical.vitals import SPEC, VitalIn, flag
from app.notifications.events import task_changed
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import get_session, utcnow
from app.models import Patient, User, Vital
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["tasks"])
patient_only = require_role("patient")
doctor_only = require_role("doctor")
MAX_OPEN = 20
State = Literal["open", "overdue", "done", "cancelled"]


class TaskIn(BaseModel):
    title: str = Field(min_length=2, max_length=120)
    instructions: str | None = Field(default=None, max_length=500)
    due_at: datetime
    measure_type: str | None = Field(default=None, max_length=24)

    @field_validator("title")
    @classmethod
    def _t(cls, v):
        v = v.strip()
        if len(v) < 2:
            raise ValueError("cannot be blank")
        return v

    @field_validator("due_at")
    @classmethod
    def _d(cls, v):
        if v.tzinfo is None:
            raise ValueError("needs a timezone offset, e.g. +05:30")
        return v


class ReadingIn(BaseModel):
    value: float
    value2: float | None = None
    measured_at: datetime | None = None


class CompleteIn(BaseModel):
    note: str | None = Field(default=None, max_length=300)
    reading: ReadingIn | None = None


def state_of(t: CareTask) -> str:
    return "overdue" if t.status == "open" and t.due_at < utcnow() else t.status


def shape(t: CareTask, **extra) -> dict:
    st = state_of(t)
    return {"id": t.id, "title": t.title, "instructions": t.instructions, "due_at": t.due_at, "measure_type": t.measure_type,
            "state": st, "state_key": f"care.task.state.{st}", "late": bool(t.status == "done" and t.completed_at and t.completed_at > t.due_at),
            "completed_at": t.completed_at, "completion_note": t.completion_note, "reading": t.reading, "created_at": t.created_at, **extra}


def _filter(q, state: str | None):
    now = utcnow()
    if state == "overdue":
        return q.where(CareTask.status == "open", CareTask.due_at < now)
    if state == "open":
        return q.where(CareTask.status == "open", CareTask.due_at >= now)
    if state in ("done", "cancelled"):
        return q.where(CareTask.status == state)
    return q


async def _names(session, ids) -> dict:
    return {u.id: u.name for u in (await session.scalars(select(User).where(User.id.in_(set(ids))))).all()} if ids else {}


# ---- patient (declared first so 'me' is never read as a patient id) ----
@router.get("/patients/me/tasks")
async def mine(state: State | None = Query(None), principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "tasks")
    rows = (await session.scalars(_filter(select(CareTask).where(CareTask.patient_id == p.id), state).order_by(CareTask.due_at).limit(200))).all()
    names = await _names(session, [t.doctor_user_id for t in rows])
    order = {"overdue": 0, "open": 1, "done": 2, "cancelled": 3}
    rows = sorted(rows, key=lambda t: (order[state_of(t)], t.due_at))
    add_audit(session, "patient.read.tasks", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="care_task",
              patient_id=p.id, ip=principal.ip)
    await session.commit()
    return ok([shape(t, doctor={"id": t.doctor_user_id, "name": names.get(t.doctor_user_id)}) for t in rows],
              {"open": sum(1 for t in rows if state_of(t) == "open"), "overdue": sum(1 for t in rows if state_of(t) == "overdue")})


@router.post("/patients/me/tasks/{task_id}/complete")
async def complete(task_id: str, body: CompleteIn, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "tasks")
    t = await session.get(CareTask, parse_id(task_id), with_for_update=True)
    if t is None or t.patient_id != p.id:
        await session.commit()
        raise NotFound("TASK_NOT_FOUND", "No such task.")
    if t.status != "open":
        raise Conflict("TASK_CLOSED", f"This task is already {t.status}.")
    if body.reading is not None:
        if not t.measure_type:
            raise ValidationError("TASK_NO_MEASURE", "This task does not ask for a reading.")
        try:
            v = VitalIn(type=t.measure_type, value=body.reading.value, value2=body.reading.value2,
                        measured_at=body.reading.measured_at or utcnow(), source="manual", external_id=f"task:{t.id}")
        except PydanticError as exc:
            raise ValidationError("VALIDATION_ERROR", "The reading is not valid.", [{"field": ".".join(["reading", *(str(x) for x in e["loc"])]), "message": e["msg"]} for e in exc.errors()])
        vid = await session.scalar(pg_insert(Vital).values(patient_id=p.id, type=v.type, value=v.value, value2=v.value2, unit=SPEC[v.type][0],
                                                            measured_at=v.measured_at, source="manual", external_id=v.external_id)
                                   .on_conflict_do_nothing(constraint="uq_vital_external").returning(Vital.id))
        t.vital_id = vid
        t.reading = {"type": v.type, "value": v.value, "value2": v.value2, "unit": SPEC[v.type][0], "measured_at": v.measured_at.isoformat(),
                     "flag": flag(v.type, v.value, v.value2)}
    t.status, t.completed_at, t.completion_note = "done", utcnow(), (body.note or "").strip() or None
    add_audit(session, "task.complete", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="care_task",
              resource_id=str(t.id), patient_id=p.id, ip=principal.ip, details={"reading": t.reading is not None, "late": t.completed_at > t.due_at})
    await task_changed(session, t, "task_done")
    await session.commit()
    return ok(shape(t))


# ---- doctor ----
@router.post("/patients/{patient_id}/tasks", status_code=201)
async def create(patient_id: str, body: TaskIn, principal: Principal = Depends(doctor_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "tasks")
    if body.measure_type is not None and body.measure_type not in SPEC:
        raise ValidationError("INVALID_MEASURE_TYPE", f"measure_type must be one of: {', '.join(sorted(SPEC))}.")
    if body.due_at <= utcnow():
        raise ValidationError("TASK_DUE_PAST", "The due date must be in the future.")
    open_n = len((await session.scalars(select(CareTask.id).where(CareTask.patient_id == p.id, CareTask.status == "open"))).all())
    if open_n >= MAX_OPEN:
        raise Conflict("TOO_MANY_TASKS", f"This patient already has {MAX_OPEN} open tasks.")
    t = CareTask(patient_id=p.id, doctor_user_id=principal.user_id, title=body.title, instructions=(body.instructions or "").strip() or None,
                 due_at=body.due_at, measure_type=body.measure_type)
    session.add(t)
    await session.flush()
    add_audit(session, "task.create", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="care_task",
              resource_id=str(t.id), patient_id=p.id, ip=principal.ip, details={"measure_type": t.measure_type})
    await task_changed(session, t, "task_assigned")
    await session.commit()
    return ok(shape(t))


@router.get("/patients/{patient_id}/tasks")
async def for_patient(patient_id: str, state: State | None = Query(None), principal: Principal = Depends(doctor_only),
                      session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "tasks")
    q = _filter(select(CareTask).where(CareTask.patient_id == p.id, CareTask.doctor_user_id == principal.user_id), state)
    rows = (await session.scalars(q.order_by(CareTask.due_at).limit(200))).all()
    await session.commit()
    return ok([shape(t) for t in rows])


@router.post("/patients/{patient_id}/tasks/{task_id}/cancel")
async def cancel(patient_id: str, task_id: str, principal: Principal = Depends(doctor_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "tasks")
    t = await session.get(CareTask, parse_id(task_id), with_for_update=True)
    if t is None or t.patient_id != p.id or t.doctor_user_id != principal.user_id:
        await session.commit()
        raise NotFound("TASK_NOT_FOUND", "No such task.")
    if t.status != "open":
        raise Conflict("TASK_CLOSED", f"This task is already {t.status}.")
    t.status = "cancelled"
    await session.commit()
    return ok(shape(t))


@router.get("/doctor/tasks")
async def doctor_tasks(state: State | Literal["all"] = Query("all"), principal: Principal = Depends(doctor_only),
                       session: AsyncSession = Depends(get_session)):
    """Every task this doctor made, across patients. The reading is what the patient chose to log on the task."""
    q = _filter(select(CareTask).where(CareTask.doctor_user_id == principal.user_id), None if state == "all" else state)
    rows = (await session.scalars(q.order_by(CareTask.due_at).limit(300))).all()
    pats = {p.id: p for p in (await session.scalars(select(Patient).where(Patient.id.in_({t.patient_id for t in rows})))).all()} if rows else {}
    names = await _names(session, [p.user_id for p in pats.values()])
    for pid in {t.patient_id for t in rows}:
        add_audit(session, "doctor.read.tasks", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="care_task",
                  patient_id=pid, ip=principal.ip)
    await session.commit()
    return ok([shape(t, patient={"id": t.patient_id, "name": names.get(pats[t.patient_id].user_id)}) for t in rows], {"count": len(rows)})
