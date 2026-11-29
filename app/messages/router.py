from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound
from app.db import get_session, utcnow
from app.messages import service
from app.models import PatientMessage, User
from app.notifications.service import mark_source_read
from app.patients.access import authorize

router = APIRouter(prefix="/api/patients", tags=["messages"])
doctor = require_role("doctor")
patient_only = require_role("patient")
Kind = Literal["note", "reminder", "followup"]


class MessageIn(BaseModel):
    title: str = Field(min_length=2, max_length=120)
    body: str = Field(min_length=2, max_length=1000)
    kind: Kind = "note"
    send: bool = Field(default=True, description="false saves a draft the doctor can edit and send later")

    @field_validator("title", "body")
    @classmethod
    def _s(cls, v):
        v = v.strip()
        if len(v) < 2:
            raise ValueError("cannot be blank")
        return v


class MessagePatch(BaseModel):
    title: str | None = Field(default=None, min_length=2, max_length=120)
    body: str | None = Field(default=None, min_length=2, max_length=1000)
    kind: Kind | None = None


# The patient routes come first so that "me" is never read as a patient id.
@router.get("/me/messages")
async def my_messages(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "messages")
    rows = (await session.scalars(select(PatientMessage).where(PatientMessage.patient_id == p.id, PatientMessage.status.in_(["sent", "read"])).order_by(PatientMessage.sent_at.desc()).limit(100))).all()
    names = {u.id: u.name for u in (await session.scalars(select(User).where(User.id.in_({m.doctor_user_id for m in rows})))).all()} if rows else {}
    await session.commit()
    return ok([service.as_dict(m, names.get(m.doctor_user_id)) for m in rows], {"unread": sum(1 for m in rows if m.status == "sent")})


@router.post("/me/messages/{message_id}/read")
async def mark_read(message_id: str, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "messages")
    m = await session.get(PatientMessage, parse_id(message_id))
    if m is None or m.patient_id != p.id or m.status == "draft":
        await session.commit()
        raise NotFound("MESSAGE_NOT_FOUND", "No such message.")
    if m.status == "sent":
        m.status, m.read_at = "read", utcnow()
        await mark_source_read(session, principal.user_id, "patient", m.id)
    await session.commit()
    return ok(service.as_dict(m))


@router.post("/{patient_id}/messages", status_code=201)
async def send_message(patient_id: str, body: MessageIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "messages")
    m = service.new(p.id, principal.user_id, body.title, body.body, body.kind)
    session.add(m)
    await session.flush()
    if body.send:
        await service.send(session, m, principal)
    await session.commit()
    return ok(service.as_dict(m), {"delivery": "in_app_inbox" if body.send else "draft"})


@router.get("/{patient_id}/messages")
async def list_messages(patient_id: str, limit: int = Query(50, ge=1, le=200), principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "messages")
    rows = (await session.scalars(select(PatientMessage).where(PatientMessage.patient_id == p.id, PatientMessage.doctor_user_id == principal.user_id)
                                  .order_by(PatientMessage.created_at.desc()).limit(limit))).all()
    await session.commit()
    return ok([service.as_dict(m) for m in rows])


async def _draft(session: AsyncSession, principal: Principal, patient_id: str, message_id: str) -> PatientMessage:
    p = await authorize(session, principal, patient_id, "write", "messages")
    m = await session.get(PatientMessage, parse_id(message_id), with_for_update=True)
    if m is None or m.patient_id != p.id or m.doctor_user_id != principal.user_id:
        await session.commit()
        raise NotFound("MESSAGE_NOT_FOUND", "No such message.")
    if m.status != "draft":
        raise Conflict("MESSAGE_NOT_DRAFT", f"This message is already {m.status}.")
    return m


@router.patch("/{patient_id}/messages/{message_id}")
async def edit_draft(patient_id: str, message_id: str, body: MessagePatch, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    m = await _draft(session, principal, patient_id, message_id)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(m, k, v.strip() if isinstance(v, str) else v)
    m.edited = True
    await session.commit()
    return ok(service.as_dict(m))


@router.post("/{patient_id}/messages/{message_id}/send")
async def send_draft(patient_id: str, message_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    m = await _draft(session, principal, patient_id, message_id)
    await service.send(session, m, principal)
    await session.commit()
    return ok(service.as_dict(m), {"delivery": "in_app_inbox"})


@router.delete("/{patient_id}/messages/{message_id}")
async def discard_draft(patient_id: str, message_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    m = await _draft(session, principal, patient_id, message_id)
    await session.delete(m)
    add_audit(session, "message.discard", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="patient_message", resource_id=message_id, patient_id=m.patient_id, ip=principal.ip)
    await session.commit()
    return ok({"deleted": True})
