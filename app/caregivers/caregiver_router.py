"""Caregiver side: accept an invite, then read only what the patient shared, through the link id."""
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.caregivers.access import authorize_caregiver, parse_link
from app.caregivers.models import CaregiverLink
from app.caregivers.router import hash_code, live
from app.clinical.medications import TZ, slots_for
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound
from app.core.ratelimit import enforce
from app.db import get_session, utcnow
from app.models import Appointment, DoseEvent, Medication, Patient, PatientMessage, User

router = APIRouter(prefix="/api/caregiver", tags=["caregiver"])
person = require_role("patient")  # a caregiver is an ordinary signed in person; the link is the authority


def _invite(link: CaregiverLink, patient_name: str | None) -> dict:
    return {"id": link.id, "patient_name": patient_name, "scopes": link.scopes, "expires_at": link.expires_at, "label": link.label}


async def _name(session, patient_id) -> str | None:
    pt = await session.get(Patient, patient_id)
    u = await session.get(User, pt.user_id) if pt else None
    return u.name if u else None


@router.get("/invites")
async def my_invites(principal: Principal = Depends(person), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(CaregiverLink).where(CaregiverLink.invite_identifier == principal.user.identifier, CaregiverLink.status == "invited", CaregiverLink.expires_at > utcnow()))).all()
    return ok([_invite(r, await _name(session, r.patient_id)) for r in rows])


async def _activate(session, link: CaregiverLink, principal: Principal, action: str) -> None:
    link.status, link.caregiver_user_id, link.accepted_at, link.code_hash = "active", principal.user_id, utcnow(), None
    add_audit(session, action, "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="caregiver", resource_id=str(link.id), patient_id=link.patient_id, ip=principal.ip)


async def _pending_for(session, principal: Principal, link_id: str) -> CaregiverLink:
    link = await session.get(CaregiverLink, parse_link(link_id))
    if link is None or link.invite_identifier != principal.user.identifier:
        raise NotFound("CAREGIVER_INVITE_INVALID", "That invite is not valid.")
    if link.status != "invited" or not live(link):
        raise Conflict("CAREGIVER_INVITE_CLOSED", "That invite is no longer open.")
    return link


@router.post("/invites/{link_id}/accept")
async def accept(link_id: str, principal: Principal = Depends(person), session: AsyncSession = Depends(get_session)):
    link = await _pending_for(session, principal, link_id)
    await _activate(session, link, principal, "caregiver.accept")
    await session.commit()
    return ok(_invite(link, await _name(session, link.patient_id)))


@router.post("/invites/{link_id}/decline")
async def decline(link_id: str, principal: Principal = Depends(person), session: AsyncSession = Depends(get_session)):
    link = await _pending_for(session, principal, link_id)
    link.status, link.revoked_at = "declined", utcnow()
    await session.commit()
    return ok({"id": link.id, "status": link.status})


class RedeemIn(BaseModel):
    code: str = Field(min_length=6, max_length=16)


@router.post("/invites/redeem")
async def redeem(body: RedeemIn, principal: Principal = Depends(person), session: AsyncSession = Depends(get_session)):
    await enforce(session, "caregiver.redeem_attempt", 10, 600, actor=principal.user_id)
    link = await session.scalar(select(CaregiverLink).where(CaregiverLink.code_hash == hash_code(body.code), CaregiverLink.status == "invited"))
    ok_code = link is not None and live(link) and (link.invite_identifier in (None, principal.user.identifier)) and link.patient_id != (await session.scalar(select(Patient.id).where(Patient.user_id == principal.user_id)))
    add_audit(session, "caregiver.redeem_attempt", "allow" if ok_code else "deny", actor_user_id=principal.user_id, actor_role=principal.role, ip=principal.ip)
    if not ok_code:
        await session.commit()
        raise NotFound("CAREGIVER_INVITE_INVALID", "That invite code is not valid.")
    await _activate(session, link, principal, "caregiver.redeem")
    await session.commit()
    return ok(_invite(link, await _name(session, link.patient_id)))


@router.get("/patients")
async def my_patients(principal: Principal = Depends(person), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(CaregiverLink).where(CaregiverLink.caregiver_user_id == principal.user_id, CaregiverLink.status == "active", CaregiverLink.expires_at > utcnow()))).all()
    return ok([{"link_id": r.id, "patient_name": await _name(session, r.patient_id), "scopes": r.scopes, "expires_at": r.expires_at} for r in rows])


@router.get("/patients/{link_id}/doses")
async def doses(link_id: str, day: date | None = Query(None, alias="date"), principal: Principal = Depends(person), session: AsyncSession = Depends(get_session)):
    link = await authorize_caregiver(session, principal, link_id, "doses", "doses")
    day = day or datetime.now(TZ).date()
    meds = (await session.scalars(select(Medication).where(Medication.patient_id == link.patient_id, Medication.deleted_at.is_(None)))).all()
    events = {(e.medication_id, e.scheduled_at): e for e in (await session.scalars(select(DoseEvent).where(
        DoseEvent.patient_id == link.patient_id, DoseEvent.scheduled_at >= datetime.combine(day, time.min, tzinfo=TZ),
        DoseEvent.scheduled_at < datetime.combine(day + timedelta(days=1), time.min, tzinfo=TZ)))).all()}
    now, out = utcnow(), []
    for m in meds:
        for slot in slots_for(m, day):
            ev = events.get((m.id, slot))
            out.append({"name": m.name, "dose_text": m.dose_text, "scheduled_at": slot, "acted_at": ev.acted_at if ev else None,
                        "status": ev.status if ev else ("missed" if slot + timedelta(hours=2) < now else "pending")})
    out.sort(key=lambda x: x["scheduled_at"])
    await session.commit()
    return ok(out, {"date": day.isoformat(), "total": len(out), "taken": sum(o["status"] == "taken" for o in out)})


@router.get("/patients/{link_id}/appointments")
async def appointments(link_id: str, principal: Principal = Depends(person), session: AsyncSession = Depends(get_session)):
    link = await authorize_caregiver(session, principal, link_id, "appointments", "appointments")
    rows = (await session.execute(select(Appointment, User).join(User, User.id == Appointment.doctor_user_id).where(Appointment.patient_id == link.patient_id).order_by(Appointment.starts_at.desc()).limit(30))).all()
    await session.commit()
    return ok([{"starts_at": a.starts_at, "status": "booked" if a.status == "checked_in" else a.status, "reason": a.reason, "doctor_name": u.name} for a, u in rows])


@router.get("/patients/{link_id}/messages")
async def messages(link_id: str, principal: Principal = Depends(person), session: AsyncSession = Depends(get_session)):
    link = await authorize_caregiver(session, principal, link_id, "messages", "messages")
    rows = (await session.execute(select(PatientMessage, User).join(User, User.id == PatientMessage.doctor_user_id).where(PatientMessage.patient_id == link.patient_id, PatientMessage.status.in_(["sent", "read"])).order_by(PatientMessage.sent_at.desc()).limit(50))).all()
    await session.commit()
    return ok([{"title": m.title, "body": m.body, "kind": m.kind, "sent_at": m.sent_at, "from": u.name} for m, u in rows])
