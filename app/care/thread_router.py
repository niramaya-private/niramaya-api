"""Text threads between a patient and a doctor who treats them. No attachments: documents keep their own upload."""
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.care.limits import hit
from app.care.models import CareMessage
from app.care.relation import consent_active, require_treating, treating_doctor_ids
from app.clinical.common import parse_id
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import NotFound
from app.db import get_session, utcnow
from app.models import Patient, User
from app.patients.access import authorize
from app.realtime.emit import defer, push_message, push_read

router = APIRouter(prefix="/api", tags=["threads"])
patient_only = require_role("patient")
doctor_only = require_role("doctor")
LONG_AGO = datetime(1970, 1, 1, tzinfo=utcnow().tzinfo)


class SendIn(BaseModel):
    body: str = Field(min_length=1, max_length=1000)

    @field_validator("body")
    @classmethod
    def _b(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("cannot be blank")
        return v


def msg(m: CareMessage) -> dict:
    return {"id": m.id, "sender": m.sender, "body": m.body, "created_at": m.created_at, "read_at": m.read_at}


async def _last_and_unread(session: AsyncSession, patient_id, doctor_id, reader: str):
    last = await session.scalar(select(CareMessage).where(CareMessage.patient_id == patient_id, CareMessage.doctor_user_id == doctor_id)
                                .order_by(CareMessage.created_at.desc()).limit(1))
    unread = await session.scalar(select(func.count()).select_from(CareMessage).where(
        CareMessage.patient_id == patient_id, CareMessage.doctor_user_id == doctor_id, CareMessage.sender != reader, CareMessage.read_at.is_(None)))
    return (msg(last) if last else None), int(unread or 0)


async def _thread(session, patient_id, doctor_id, limit: int) -> list[dict]:
    rows = (await session.scalars(select(CareMessage).where(CareMessage.patient_id == patient_id, CareMessage.doctor_user_id == doctor_id)
                                  .order_by(CareMessage.created_at.desc()).limit(limit))).all()
    return [msg(m) for m in reversed(rows)]


async def _mark_read(session, patient_id, doctor_id, reader: str) -> int:
    res = await session.execute(update(CareMessage).where(CareMessage.patient_id == patient_id, CareMessage.doctor_user_id == doctor_id,
                                                          CareMessage.sender != reader, CareMessage.read_at.is_(None)).values(read_at=utcnow()))
    return res.rowcount or 0


def _audit(session, principal, action, patient_id, doctor_id, **details):
    add_audit(session, action, "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="care_thread",
              resource_id=str(doctor_id), patient_id=patient_id, ip=principal.ip, details=details or None)


# ---- patient ----
@router.get("/patients/me/threads")
async def my_threads(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "threads")
    docs = (await session.scalars(select(User).where(User.id.in_(await treating_doctor_ids(session, p.id))).order_by(User.name))).all()
    out, total = [], 0
    for d in docs:
        last, unread = await _last_and_unread(session, p.id, d.id, "patient")
        total += unread
        out.append({"doctor": {"id": d.id, "name": d.name}, "last_message": last, "unread": unread})
    out.sort(key=lambda t: t["last_message"]["created_at"] if t["last_message"] else LONG_AGO, reverse=True)
    _audit(session, principal, "patient.read.threads", p.id, "all")
    await session.commit()
    return ok(out, {"unread_total": total})


@router.get("/patients/me/threads/{doctor_id}")
async def my_thread(doctor_id: str, limit: int = Query(50, ge=1, le=200), principal: Principal = Depends(patient_only),
                    session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "threads")
    doc = await require_treating(session, p.id, parse_id(doctor_id))
    _, unread = await _last_and_unread(session, p.id, doc.id, "patient")
    out = await _thread(session, p.id, doc.id, limit)
    _audit(session, principal, "patient.read.threads", p.id, doc.id)
    await session.commit()
    return ok(out, {"unread": unread, "doctor": {"id": doc.id, "name": doc.name}})


@router.post("/patients/me/threads/{doctor_id}/messages", status_code=201)
async def patient_send(doctor_id: str, body: SendIn, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "threads")
    hit(principal.user_id, "thread", 10, "MESSAGE_RATE_LIMIT")
    doc = await require_treating(session, p.id, parse_id(doctor_id))
    m = CareMessage(patient_id=p.id, doctor_user_id=doc.id, sender="patient", body=body.body)
    session.add(m)
    await session.flush()
    _audit(session, principal, "thread.send", p.id, doc.id, chars=len(body.body))
    defer(session, push_message, p.id, doc.id, p.user_id, "patient", m.id, m.body, m.created_at.isoformat())
    await session.commit()
    return ok(msg(m))


@router.post("/patients/me/threads/{doctor_id}/read")
async def patient_read(doctor_id: str, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "threads")
    doc = await require_treating(session, p.id, parse_id(doctor_id))
    n = await _mark_read(session, p.id, doc.id, "patient")
    if n:
        defer(session, push_read, p.id, doc.id, p.user_id, "patient", n, utcnow().isoformat())
    await session.commit()
    return ok({"marked": n})


# ---- doctor ----
async def _my_patient(session: AsyncSession, principal: Principal, patient_id: str) -> Patient:
    """A patient this doctor treats, else 404 so ids cannot be probed."""
    pid = parse_id(patient_id)
    p = await session.get(Patient, pid)
    if p is None or principal.user_id not in await treating_doctor_ids(session, pid):
        raise NotFound("PATIENT_NOT_FOUND", "No such patient.")
    return p


@router.get("/doctor/threads")
async def doctor_threads(principal: Principal = Depends(doctor_only), session: AsyncSession = Depends(get_session)):
    pids = (await session.scalars(select(CareMessage.patient_id).where(CareMessage.doctor_user_id == principal.user_id).distinct())).all()
    out, total = [], 0
    for pid in pids:
        p = await session.get(Patient, pid)
        u = await session.get(User, p.user_id)
        last, unread = await _last_and_unread(session, pid, principal.user_id, "doctor")
        total += unread
        out.append({"patient": {"id": pid, "name": u.name}, "last_message": last, "unread": unread,
                    "consent_active": await consent_active(session, pid, principal.user_id)})
        _audit(session, principal, "doctor.read.threads", pid, principal.user_id)
    out.sort(key=lambda t: t["last_message"]["created_at"], reverse=True)
    await session.commit()
    return ok(out, {"unread_total": total})


@router.get("/doctor/threads/{patient_id}")
async def doctor_thread(patient_id: str, limit: int = Query(50, ge=1, le=200), principal: Principal = Depends(doctor_only),
                        session: AsyncSession = Depends(get_session)):
    p = await _my_patient(session, principal, patient_id)
    u = await session.get(User, p.user_id)
    _, unread = await _last_and_unread(session, p.id, principal.user_id, "doctor")
    out = await _thread(session, p.id, principal.user_id, limit)
    _audit(session, principal, "doctor.read.threads", p.id, principal.user_id)
    await session.commit()
    return ok(out, {"unread": unread, "patient": {"id": p.id, "name": u.name}})


@router.post("/doctor/threads/{patient_id}/messages", status_code=201)
async def doctor_send(patient_id: str, body: SendIn, principal: Principal = Depends(doctor_only), session: AsyncSession = Depends(get_session)):
    p = await _my_patient(session, principal, patient_id)
    hit(principal.user_id, "thread", 30, "MESSAGE_RATE_LIMIT")
    m = CareMessage(patient_id=p.id, doctor_user_id=principal.user_id, sender="doctor", body=body.body)
    session.add(m)
    await session.flush()
    _audit(session, principal, "thread.send", p.id, principal.user_id, chars=len(body.body))
    defer(session, push_message, p.id, principal.user_id, p.user_id, "doctor", m.id, m.body, m.created_at.isoformat())
    await session.commit()
    return ok(msg(m))


@router.post("/doctor/threads/{patient_id}/read")
async def doctor_read(patient_id: str, principal: Principal = Depends(doctor_only), session: AsyncSession = Depends(get_session)):
    p = await _my_patient(session, principal, patient_id)
    n = await _mark_read(session, p.id, principal.user_id, "doctor")
    if n:
        defer(session, push_read, p.id, principal.user_id, p.user_id, "doctor", n, utcnow().isoformat())
    await session.commit()
    return ok({"marked": n})
