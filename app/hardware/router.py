"""Endpoints called by the desk device. All of them need a valid HMAC signature."""
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.envelope import ok
from app.core.errors import Conflict, Forbidden
from app.db import get_session
from app.documents import service as docs
from app.hardware import qr as qrsvc
from app.hardware.device_auth import DevicePrincipal, device_principal
from app.hardware.scan import scan
from app.patients.access import active_grant
from app.realtime.hub import hub

router = APIRouter(prefix="/api/hardware", tags=["hardware"])


class QrIn(BaseModel):
    qr_string: str = Field(min_length=10, max_length=300)


def _doctor(dev: DevicePrincipal):
    if dev.device.doctor_user_id is None:
        raise Conflict("DEVICE_NOT_ASSIGNED", "This device is not assigned to a doctor yet.")
    return dev.device.doctor_user_id


@router.post("/qr-scan")
async def qr_scan(body: QrIn, dev: DevicePrincipal = Depends(device_principal),
                  session: AsyncSession = Depends(get_session)):
    doctor_id = _doctor(dev)
    r = await scan(session, body.qr_string, doctor_id, via="device", device_name=dev.device.name,
                   actor_role="device", actor_user_id=None, ip=dev.ip)
    i = r["info"]
    return ok({"patient": {"first_name": i["first_name"], "age": i["age"]}, "doctor_notified": r["doctor_notified"],
               "grant_expires_at": i["grant_expires_at"]})


@router.post("/consult-trigger")
async def consult_trigger(body: QrIn, dev: DevicePrincipal = Depends(device_principal),
                          session: AsyncSession = Depends(get_session)):
    """The button tap: tell the doctor this patient is ready. Needs a QR that was scanned already."""
    doctor_id = _doctor(dev)
    qr, patient, user = await qrsvc.resolve_qr(session, body.qr_string)
    if await active_grant(session, patient.id, doctor_id, "read") is None:
        add_audit(session, "hardware.consult_trigger", "deny", actor_role="device", patient_id=patient.id, ip=dev.ip,
                  details={"device": dev.device.name, "reason": "NOT_SCANNED"})
        await session.commit()
        raise Forbidden("NOT_SCANNED", "Scan the patient's QR code first.")
    add_audit(session, "hardware.consult_trigger", "allow", actor_role="device", patient_id=patient.id, ip=dev.ip,
              details={"device": dev.device.name})
    await session.commit()
    reached = await hub.publish(doctor_id, "consult_trigger", {
        "patient_id": str(patient.id), "name": user.name, "device": dev.device.name})
    return ok({"doctor_notified": reached > 0})


@router.post("/document-capture", status_code=201)
async def document_capture(bg: BackgroundTasks, qr_string: str = Form(..., max_length=300), file: UploadFile = File(...),
                           dev: DevicePrincipal = Depends(device_principal),
                           session: AsyncSession = Depends(get_session)):
    doctor_id = _doctor(dev)
    qr, patient, user = await qrsvc.resolve_qr(session, qr_string)
    if await active_grant(session, patient.id, doctor_id, "write") is None:
        add_audit(session, "hardware.document_capture", "deny", actor_role="device", patient_id=patient.id,
                  ip=dev.ip, details={"device": dev.device.name, "reason": "CONSENT_REQUIRED"})
        await session.commit()
        raise Forbidden("CONSENT_REQUIRED", "The patient's QR did not allow document capture.")
    data = await file.read(docs.MAX_BYTES + 1)
    doc = await docs.create_document(session, patient.id, data, file.filename or "capture.jpg", None)
    add_audit(session, "hardware.document_capture", "allow", actor_role="device", resource_type="document",
              resource_id=str(doc.id), patient_id=patient.id, ip=dev.ip, details={"device": dev.device.name})
    await session.commit()
    bg.add_task(docs.process_document, doc.id)
    await hub.publish(doctor_id, "document_captured", {"patient_id": str(patient.id), "document_id": str(doc.id),
                                                       "name": user.name})
    return ok({"document_id": doc.id, "status": doc.status})
