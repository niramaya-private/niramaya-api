from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.care import refill_service as svc
from app.care.limits import hit
from app.care.relation import age_of, consent_active, require_treating, treating_doctor_ids
from app.clinical.common import parse_id
from app.notifications.events import refill_changed
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import get_session, utcnow
from app.care.models import RefillRequest
from app.models import Medication, Patient, User
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["refill-requests"])
patient_only = require_role("patient")
doctor_only = require_role("doctor")
MAX_OPEN = 5


class RefillIn(BaseModel):
    medication_id: str
    doctor_id: str | None = None
    reason: str | None = Field(default=None, max_length=300)

    @field_validator("reason")
    @classmethod
    def _r(cls, v):
        return (v or "").strip() or None


class DecideIn(BaseModel):
    decision: Literal["approve", "decline"]
    note: str | None = Field(default=None, max_length=300)


@router.post("/patients/me/refill-requests", status_code=201)
async def create(body: RefillIn, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "refill_requests")
    hit(principal.user_id, "refill", 10, "CARE_RATE_LIMIT")
    med = await session.get(Medication, parse_id(body.medication_id))
    if med is None or med.patient_id != p.id or med.deleted_at is not None:
        await session.commit()
        raise NotFound("MEDICATION_NOT_FOUND", "No such medicine.")
    if med.status != "active":
        raise Conflict("MEDICATION_NOT_ACTIVE", "Only a medicine you currently take can be renewed.")
    treating = await treating_doctor_ids(session, p.id)
    if body.doctor_id:
        doc = await require_treating(session, p.id, parse_id(body.doctor_id))
    elif len(treating) == 1:
        doc = await session.get(User, next(iter(treating)))
    elif not treating:
        raise Conflict("NO_TREATING_DOCTOR", "You have no doctor yet. Book an appointment first.")
    else:
        raise ValidationError("DOCTOR_REQUIRED", "Choose which doctor to ask.")
    open_rows = (await session.scalars(select(RefillRequest).where(RefillRequest.patient_id == p.id, RefillRequest.status == "requested"))).all()
    if any(r.medication_id == med.id for r in open_rows):
        raise Conflict("REFILL_ALREADY_OPEN", "You already asked for this medicine. Wait for your doctor's answer.")
    if len(open_rows) >= MAX_OPEN:
        raise Conflict("TOO_MANY_REFILLS", f"You can have at most {MAX_OPEN} open refill requests.")
    snap = svc.snapshot(med)
    r = RefillRequest(patient_id=p.id, doctor_user_id=doc.id, medication_id=med.id, medicine=snap, reason=body.reason,
                      safety=await svc.safety_for(session, p.id, snap))
    session.add(r)
    await session.flush()
    add_audit(session, "refill.request", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="refill_request",
              resource_id=str(r.id), patient_id=p.id, ip=principal.ip, details={"max_severity": r.safety["max_severity"]})
    await refill_changed(session, r, "refill_requested")
    await session.commit()
    return ok(svc.for_patient(r, doc, None))


@router.get("/patients/me/refill-requests")
async def mine(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "refill_requests")
    rows = (await session.scalars(select(RefillRequest).where(RefillRequest.patient_id == p.id).order_by(RefillRequest.created_at.desc()).limit(100))).all()
    docs = {u.id: u for u in (await session.scalars(select(User).where(User.id.in_({r.doctor_user_id for r in rows})))).all()} if rows else {}
    out = [svc.for_patient(r, docs[r.doctor_user_id], await svc.renewal_info(session, r)) for r in rows]
    add_audit(session, "patient.read.refill_requests", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="refill_requests",
              patient_id=p.id, ip=principal.ip)
    await session.commit()
    return ok(out, {"open": sum(1 for r in rows if r.status == "requested")})


@router.post("/patients/me/refill-requests/{request_id}/cancel")
async def cancel(request_id: str, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "refill_requests")
    r = await session.get(RefillRequest, parse_id(request_id), with_for_update=True)
    if r is None or r.patient_id != p.id:
        await session.commit()
        raise NotFound("REFILL_NOT_FOUND", "No such request.")
    if r.status != "requested":
        raise Conflict("REFILL_CLOSED", f"This request is already {r.status}.")
    r.status, r.decided_at = "cancelled", utcnow()
    await session.commit()
    doc = await session.get(User, r.doctor_user_id)
    return ok(svc.for_patient(r, doc, None))


async def _mine_row(session: AsyncSession, principal: Principal, request_id: str, lock: bool = False) -> RefillRequest:
    r = await session.get(RefillRequest, parse_id(request_id), with_for_update=lock)
    if r is None or r.doctor_user_id != principal.user_id:
        raise NotFound("REFILL_NOT_FOUND", "No such request.")
    return r


async def _doctor_view(session: AsyncSession, principal: Principal, r: RefillRequest) -> dict:
    p = await session.get(Patient, r.patient_id)
    u = await session.get(User, p.user_id)
    return svc.for_doctor(r, p, u, age_of(p), await consent_active(session, p.id, principal.user_id), await svc.renewal_info(session, r))


@router.get("/doctor/refill-requests")
async def inbox(status: Literal["requested", "approved", "declined", "cancelled", "all"] = Query("requested"),
                principal: Principal = Depends(doctor_only), session: AsyncSession = Depends(get_session)):
    q = select(RefillRequest).where(RefillRequest.doctor_user_id == principal.user_id)
    if status != "all":
        q = q.where(RefillRequest.status == status)
    rows = (await session.scalars(q.order_by(RefillRequest.created_at.desc()).limit(200))).all()
    out = [await _doctor_view(session, principal, r) for r in rows]
    for r in rows:
        add_audit(session, "doctor.read.refill_requests", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="refill_request",
                  resource_id=str(r.id), patient_id=r.patient_id, ip=principal.ip)
    await session.commit()
    return ok(out, {"count": len(out)})


@router.get("/doctor/refill-requests/{request_id}")
async def one(request_id: str, principal: Principal = Depends(doctor_only), session: AsyncSession = Depends(get_session)):
    r = await _mine_row(session, principal, request_id)
    out = await _doctor_view(session, principal, r)
    add_audit(session, "doctor.read.refill_requests", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="refill_request",
              resource_id=str(r.id), patient_id=r.patient_id, ip=principal.ip)
    await session.commit()
    return ok(out)


@router.post("/doctor/refill-requests/{request_id}/decide")
async def decide(request_id: str, body: DecideIn, principal: Principal = Depends(doctor_only), session: AsyncSession = Depends(get_session)):
    r = await _mine_row(session, principal, request_id, lock=True)
    if r.status != "requested":
        raise Conflict("REFILL_CLOSED", f"This request is already {r.status}.")
    note = (body.note or "").strip() or None
    if body.decision == "decline":
        if not note or len(note) < 3:
            raise ValidationError("NOTE_REQUIRED", "Say why you are declining, so the patient knows what to do next.")
        r.status = "declined"
    else:
        patient = await authorize(session, principal, str(r.patient_id), "write", "refill_requests")
        r.safety = await svc.safety_for(session, patient.id, r.medicine)   # fresh check at decision time
        rx = await svc.make_renewal_draft(session, r, patient, principal.user_id)
        r.status, r.prescription_id = "approved", rx.id
    r.doctor_note, r.decided_at = note, utcnow()
    add_audit(session, f"refill.{body.decision}", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="refill_request",
              resource_id=str(r.id), patient_id=r.patient_id, ip=principal.ip, details={"prescription_id": str(r.prescription_id) if r.prescription_id else None})
    await refill_changed(session, r, "refill_decided")
    await session.commit()
    out = await _doctor_view(session, principal, r)
    return ok(out)
