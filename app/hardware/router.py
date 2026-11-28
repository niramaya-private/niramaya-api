"""Endpoints called by the desk device. All of them need a valid HMAC signature."""
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.envelope import ok
from app.core.errors import Conflict, Forbidden, ValidationError
from app.db import get_session, utcnow
from app.documents import service as docs
from app.hardware import qr as qrsvc
from app.hardware.commands import get_for_device
from app.hardware.device_auth import DevicePrincipal, device_principal
from app.hardware.scan import scan
from app.patients.access import active_grant
from app.realtime.hub import hub

router = APIRouter(prefix="/api/hardware", tags=["hardware"])


class QrIn(BaseModel):
    qr_string: str = Field(min_length=1, max_length=300)


def _doctor(dev: DevicePrincipal):
    if dev.device.doctor_user_id is None:
        raise Conflict("DEVICE_NOT_ASSIGNED", "This device is not assigned to a doctor yet.")
    return dev.device.doctor_user_id


@router.post("/qr-scan")
async def qr_scan(body: QrIn, dev: DevicePrincipal = Depends(device_principal),
                  session: AsyncSession = Depends(get_session)):
    doctor_id = _doctor(dev)
    r = await scan(session, body.qr_string, doctor_id, via="device", device_name=dev.device.name, device_id=dev.device.id,
                   actor_role="device", actor_user_id=None, ip=dev.ip)
    i = r["info"]
    return ok({"patient": {"first_name": i["first_name"], "age": i["age"]}, "doctor_notified": r["doctor_notified"],
               "grant_expires_at": i["grant_expires_at"]})


@router.post("/document-capture", status_code=201)
async def document_capture(bg: BackgroundTasks, qr_string: str = Form(..., max_length=300), command_id: str = Form("", max_length=40),
                           file: UploadFile = File(...), dev: DevicePrincipal = Depends(device_principal),
                           session: AsyncSession = Depends(get_session)):
    """A photo the doctor asked for. The device must name the command it is answering: it never photographs on its own."""
    doctor_id = _doctor(dev)
    if not command_id:
        raise ValidationError("COMMAND_REQUIRED", "A document photo answers a request from the doctor. Poll /api/hardware/commands.")
    cmd = await get_for_device(session, command_id, dev.device.id)
    if cmd.status not in ("queued", "delivered"):
        await session.commit()
        raise Conflict("COMMAND_EXPIRED", "That request is no longer open.")
    qr, patient, user = await qrsvc.resolve_qr(session, qr_string)
    if patient.id != cmd.patient_id:
        cmd.status, cmd.finished_at, cmd.error = "failed", utcnow(), "COMMAND_MISMATCH"
        await session.commit()
        raise Conflict("COMMAND_MISMATCH", "The QR on the device is not the patient the doctor asked about.")
    if await active_grant(session, patient.id, doctor_id, "write") is None:
        add_audit(session, "hardware.document_capture", "deny", actor_role="device", patient_id=patient.id,
                  ip=dev.ip, details={"device": dev.device.name, "reason": "CONSENT_REQUIRED"})
        await session.commit()
        raise Forbidden("CONSENT_REQUIRED", "The patient's QR did not allow document capture.")
    data = await file.read(docs.MAX_BYTES + 1)
    doc = await docs.create_document(session, patient.id, data, file.filename or "capture.jpg", None)
    add_audit(session, "hardware.document_capture", "allow", actor_role="device", resource_type="document",
              resource_id=str(doc.id), patient_id=patient.id, ip=dev.ip, details={"device": dev.device.name})
    cmd.status, cmd.finished_at, cmd.document_id = "done", utcnow(), doc.id
    await session.commit()
    bg.add_task(docs.process_document, doc.id)
    await hub.publish(doctor_id, "document_captured", {"patient_id": str(patient.id), "document_id": str(doc.id),
                                                       "name": user.name, "command_id": str(cmd.id)})
    return ok({"document_id": doc.id, "status": doc.status})


# Debug camera frames from a device built with the view option. Held in memory only, latest frame per device, never stored or audited as patient data.
DEBUG_FRAMES: dict[str, dict] = {}
MAX_DEBUG_JPEG = 200_000


@router.post("/debug-frame", status_code=202)
async def debug_frame(request: Request, frames: int = Query(0, ge=0), candidates: int = Query(0, ge=0, le=100), decoded: int = Query(0, ge=0),
                      state: str = Query("", max_length=40), dev: DevicePrincipal = Depends(device_principal)):
    body = await request.body()
    if len(body) > MAX_DEBUG_JPEG or not body.startswith(b"\xff\xd8"):
        raise Conflict("FRAME_INVALID", "That is not a small JPEG.")
    import time
    DEBUG_FRAMES[str(dev.device.id)] = {"jpg": body, "at": time.time(), "frames": frames, "candidates": candidates, "decoded": decoded, "state": state}
    return ok({"stored": len(body)})
