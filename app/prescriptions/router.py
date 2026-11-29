import asyncio
import hashlib
import secrets
import uuid
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import graph_sync, storage
from app.agents import visit as visit_agent
from app.careplan import service as careplan
from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.config import LANGUAGES, get_settings
from app.consults import service as consult_service, wrapup
from app.consults.router import MedDraft
from app.core.deps import Principal, current_principal, require_role
from app.core.envelope import ok
from app.core.errors import AppError, Conflict, DependencyUnavailable, Forbidden, NotFound
from app.db import get_session, utcnow
from app.models import ConsultDraft, Patient, Prescription, PrescriptionShare, User
from app.patients.access import authorize
from app.prescriptions import service
from app.realtime.hub import hub

router = APIRouter(prefix="/api", tags=["prescriptions"])
doctor = require_role("doctor")


class ItemIn(MedDraft):
    instructions: str | None = Field(default=None, max_length=300)


class RxIn(BaseModel):
    patient_id: str | None = None
    items: list[ItemIn] = Field(default=[], max_length=30)
    diagnosis: list[str] = Field(default=[], max_length=20)
    advice: list[str] = Field(default=[], max_length=30)
    tests: list[str] = Field(default=[], max_length=20)
    follow_up_days: int | None = Field(default=None, ge=1, le=365)
    language: str | None = None

    @field_validator("language")
    @classmethod
    def _l(cls, v):
        if v is not None and v not in LANGUAGES:
            raise ValueError(f"must be one of {', '.join(LANGUAGES)}")
        return v


class SignIn(BaseModel):
    acknowledgements: dict[str, str] = Field(default={}, max_length=40)


class VoidIn(BaseModel):
    reason: str = Field(min_length=5, max_length=300)


class ShareIn(BaseModel):
    days: int = Field(default=7, ge=1, le=30)


def rows(items: list[ItemIn]) -> list[dict]:
    return [i.model_dump() for i in items]


async def _mine(session: AsyncSession, principal: Principal, rx_id: str, scope: str, lock: bool = False):
    rx, items = await service.load(session, parse_id(rx_id), lock)
    if principal.role == "doctor" and scope == "write" and rx.doctor_user_id != principal.user_id:
        raise NotFound("PRESCRIPTION_NOT_FOUND", "No such prescription.")  # another doctor's draft is invisible
    patient = await authorize(session, principal, str(rx.patient_id), scope, "prescription")
    return rx, items, patient


@router.post("/consults/{consult_id}/prescription", status_code=201)
async def from_consult(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c = await consult_service.get_for_doctor(session, parse_id(consult_id), principal.user_id)
    patient = await authorize(session, principal, str(c.patient_id), "write", "prescription")
    existing = await session.scalar(select(Prescription).where(Prescription.consult_id == c.id, Prescription.status != "voided"))
    if existing:
        rx, items = await service.load(session, existing.id)
        await session.commit()
        return ok({**service.as_dict(rx, items), "created": False})
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id))
    if d is None or d.status != "confirmed":
        raise Conflict("DRAFT_NOT_CONFIRMED", "Confirm the consult draft first.")
    user = await session.get(User, patient.user_id)
    rx = Prescription(patient_id=patient.id, doctor_user_id=principal.user_id, consult_id=c.id, diagnosis=d.data.get("diagnosis", []),
                      advice=d.data.get("advice", []), tests=d.data.get("tests", []), follow_up_days=d.data.get("follow_up_days"), language=user.preferred_language)
    session.add(rx)
    await session.flush()
    service.fill_items(session, rx, [{**m, "instructions": None} for m in d.data.get("medicines", []) if m.get("name")])
    await session.commit()
    rx, items = await service.load(session, rx.id)
    return ok({**service.as_dict(rx, items), "created": True})


@router.get("/consults/{consult_id}/prescription")
async def of_consult(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """The consult's prescription if there is one. Creating is a separate, deliberate POST."""
    c = await consult_service.get_for_doctor(session, parse_id(consult_id), principal.user_id)
    await authorize(session, principal, str(c.patient_id), "read", "prescription")
    rx = await session.scalar(select(Prescription).where(Prescription.consult_id == c.id, Prescription.status != "voided")
                              .order_by(Prescription.created_at.desc()))
    if rx is None:
        await session.commit()
        return ok(None)  # nothing yet is not an error
    rx, items = await service.load(session, rx.id)
    await session.commit()
    return ok(service.as_dict(rx, items))


@router.post("/prescriptions", status_code=201)
async def create(body: RxIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    if not body.patient_id:
        raise AppError("VALIDATION_ERROR", "patient_id is required.", status=422)
    patient = await authorize(session, principal, body.patient_id, "write", "prescription")
    user = await session.get(User, patient.user_id)
    rx = Prescription(patient_id=patient.id, doctor_user_id=principal.user_id, diagnosis=body.diagnosis, advice=body.advice, tests=body.tests,
                      follow_up_days=body.follow_up_days, language=body.language or user.preferred_language)
    session.add(rx)
    await session.flush()
    service.fill_items(session, rx, rows(body.items))
    await session.commit()
    rx, items = await service.load(session, rx.id)
    return ok(service.as_dict(rx, items))


@router.get("/prescriptions/{rx_id}")
async def get_one(rx_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    rx, items, _ = await _mine(session, principal, rx_id, "read")
    out = service.as_dict(rx, items)
    if rx.status == "draft" and principal.role == "doctor":
        out["safety"] = await service.check(session, rx, items)
    elif rx.status == "signed" and principal.role == "doctor":
        out["safety"] = {"alerts": rx.alerts, "acknowledgements": rx.acknowledgements, "engine": "snapshot at signing"}
    await session.commit()
    return ok(out)


@router.put("/prescriptions/{rx_id}")
async def update(rx_id: str, body: RxIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    rx, items, _ = await _mine(session, principal, rx_id, "write", lock=True)
    if rx.status != "draft":
        raise Conflict("PRESCRIPTION_NOT_DRAFT", f"A {rx.status} prescription cannot be edited.")
    rx.diagnosis, rx.advice, rx.follow_up_days, rx.tests = body.diagnosis, body.advice, body.follow_up_days, body.tests
    if body.language:
        rx.language = body.language
    await service.replace_items(session, rx, items, rows(body.items))
    await session.commit()
    rx, items = await service.load(session, rx.id)
    return ok(service.as_dict(rx, items))


@router.post("/prescriptions/{rx_id}/check")
async def check(rx_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    rx, items, _ = await _mine(session, principal, rx_id, "read")
    out = await service.check(session, rx, items)
    await session.commit()
    return ok(out)


@router.post("/prescriptions/{rx_id}/sign")
async def sign(rx_id: str, body: SignIn, bg: BackgroundTasks, principal: Principal = Depends(doctor),
               session: AsyncSession = Depends(get_session)):
    rx, items, patient = await _mine(session, principal, rx_id, "write", lock=True)
    try:
        result = await service.sign(session, rx, items, body.acknowledgements)
    except AppError:
        await session.rollback()
        raise
    await careplan.create_items(session, rx)
    add_audit(session, "prescription.sign", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="prescription",
              resource_id=str(rx.id), patient_id=patient.id, ip=principal.ip,
              details={"number": rx.number, "alerts": len(result["alerts"]), "acknowledged": len(rx.acknowledgements or {})})
    from app.notifications.activity import prescription_signed
    await prescription_signed(session, rx, principal.user_id)
    await session.commit()
    bg.add_task(graph_sync.sync_patient, patient.id)
    bg.add_task(visit_agent.create_for, rx.id)
    bg.add_task(wrapup.run, rx.consult_id)
    await hub.publish(principal.user_id, "prescription_signed", {"prescription_id": str(rx.id), "number": rx.number,
                                                                "patient_id": str(patient.id)})
    rx, items = await service.load(session, rx.id)
    return ok({**service.as_dict(rx, items), "safety": result})


@router.post("/prescriptions/{rx_id}/void")
async def void(rx_id: str, body: VoidIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    rx, items, patient = await _mine(session, principal, rx_id, "write", lock=True)
    if rx.status == "voided":
        raise Conflict("PRESCRIPTION_VOIDED", "This prescription is already voided.")
    rx.status, rx.voided_at, rx.void_reason = "voided", utcnow(), body.reason.strip()
    await service.retract_from_medicines(session, rx, items)
    await careplan.void_items(session, rx.id)
    await visit_agent.void_for(session, rx.id)
    add_audit(session, "prescription.void", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="prescription",
              resource_id=str(rx.id), patient_id=patient.id, ip=principal.ip, details={"number": rx.number})
    await session.commit()
    return ok(service.as_dict(rx, items))


@router.get("/patients/{patient_id}/prescriptions")
async def list_for_patient(patient_id: str, principal: Principal = Depends(current_principal),
                           session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "prescriptions")
    q = select(Prescription).where(Prescription.patient_id == p.id).order_by(Prescription.created_at.desc()).limit(100)
    if principal.role == "patient":
        q = q.where(Prescription.status != "draft")  # drafts are the doctor's work in progress
    rxs = (await session.scalars(q)).all()
    out = []
    for rx in rxs:
        _, items = await service.load(session, rx.id)
        out.append(service.as_dict(rx, items))
    await session.commit()
    return ok(out)


@router.get("/prescriptions/{rx_id}/pdf")
async def pdf_file(rx_id: str, lang: str | None = Query(None), principal: Principal = Depends(current_principal),
                   session: AsyncSession = Depends(get_session)):
    rx, items, patient = await _mine(session, principal, rx_id, "read")
    if lang is not None and lang not in LANGUAGES:
        raise AppError("VALIDATION_ERROR", "Unsupported language.", status=422)
    if rx.status == "draft" and principal.role == "patient":
        raise NotFound("PRESCRIPTION_NOT_FOUND", "No such prescription.")
    add_audit(session, "prescription.pdf", "allow", actor_user_id=principal.user_id, actor_role=principal.role,
              resource_type="prescription", resource_id=str(rx.id), patient_id=patient.id, ip=principal.ip)
    await session.commit()
    if rx.pdf_key and (lang is None or lang == rx.language):
        try:
            obj = await asyncio.to_thread(storage.client().get_object, Bucket=get_settings().s3_bucket, Key=rx.pdf_key)
            data = await asyncio.to_thread(obj["Body"].read)
        except Exception as exc:
            raise DependencyUnavailable("STORAGE_UNAVAILABLE", "File storage is unavailable. Try again shortly.") from exc
    else:
        data = await service.make_pdf(session, rx, items, lang or rx.language)
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{rx.number or "draft"}.pdf"',
                                                                 "X-Content-Type-Options": "nosniff"})


# ---- sharing: a link anyone can open until it expires or is revoked ----
def _h(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


@router.post("/prescriptions/{rx_id}/share", status_code=201)
async def share(rx_id: str, body: ShareIn | None = None, principal: Principal = Depends(current_principal),
                session: AsyncSession = Depends(get_session)):
    rx, _, patient = await _mine(session, principal, rx_id, "read")
    if rx.status != "signed":
        raise Conflict("PRESCRIPTION_NOT_SIGNED", "Only a signed prescription can be shared.")
    token = secrets.token_urlsafe(24)
    days = (body or ShareIn()).days
    s = PrescriptionShare(prescription_id=rx.id, token_hash=_h(token), expires_at=utcnow() + timedelta(days=days),
                          created_by_user_id=principal.user_id)
    session.add(s)
    add_audit(session, "prescription.share", "allow", actor_user_id=principal.user_id, actor_role=principal.role,
              resource_type="prescription", resource_id=str(rx.id), patient_id=patient.id, ip=principal.ip, details={"days": days})
    await session.commit()
    return ok({"share_id": s.id, "path": f"/api/shared/{token}/prescription.pdf", "expires_at": s.expires_at})


@router.delete("/prescriptions/{rx_id}/share/{share_id}")
async def revoke_share(rx_id: str, share_id: str, principal: Principal = Depends(current_principal),
                       session: AsyncSession = Depends(get_session)):
    rx, _, _ = await _mine(session, principal, rx_id, "read")
    s = await session.get(PrescriptionShare, parse_id(share_id))
    if s is None or s.prescription_id != rx.id:
        raise NotFound("SHARE_NOT_FOUND", "No such share link.")
    if s.revoked_at is None:
        s.revoked_at = utcnow()
    await session.commit()
    return ok({"revoked": True})


@router.get("/shared/{token}/prescription.pdf")
async def shared_pdf(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    s = await session.scalar(select(PrescriptionShare).where(PrescriptionShare.token_hash == _h(token)))
    if s is None:
        raise NotFound("SHARE_NOT_FOUND", "This link is not valid.")
    if s.revoked_at is not None:
        raise AppError("SHARE_REVOKED", "This link was cancelled.", status=410)
    if s.expires_at < utcnow():
        raise AppError("SHARE_EXPIRED", "This link has expired.", status=410)
    rx, _ = await service.load(session, s.prescription_id)
    if rx.status != "signed":
        raise AppError("SHARE_REVOKED", "This prescription is no longer valid.", status=410)
    s.downloads += 1
    add_audit(session, "prescription.shared_download", "allow", actor_role="public", resource_type="prescription",
              resource_id=str(rx.id), patient_id=rx.patient_id, ip=request.client.host if request.client else None)
    await session.commit()
    try:
        obj = await asyncio.to_thread(storage.client().get_object, Bucket=get_settings().s3_bucket, Key=rx.pdf_key)
        data = await asyncio.to_thread(obj["Body"].read)
    except Exception as exc:
        raise DependencyUnavailable("STORAGE_UNAVAILABLE", "File storage is unavailable. Try again shortly.") from exc
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{rx.number}.pdf"',
                                                                 "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.get("/verify/{number}")
async def verify(number: str, session: AsyncSession = Depends(get_session)):
    """Public check that a printed prescription number is real. Reveals no patient data."""
    rx = await session.scalar(select(Prescription).where(Prescription.number == number.upper()))
    if rx is None:
        raise NotFound("PRESCRIPTION_NOT_FOUND", "No prescription with that number.")
    du = await session.get(User, rx.doctor_user_id)
    return ok({"number": rx.number, "status": rx.status, "signed_on": rx.signed_at.date().isoformat() if rx.signed_at else None,
               "doctor": du.name})
