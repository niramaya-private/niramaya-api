"""Endpoints called by the desk device. All of them need a valid HMAC signature."""
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.envelope import ok
from app.core.errors import Conflict, Forbidden
from app.db import get_session
from app.consults import service as consults
from app.documents import service as docs
from app.models import User
from app.core.errors import NotFound
from app.clinical.common import parse_id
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
    r = await scan(session, body.qr_string, doctor_id, via="device", device_name=dev.device.name, device_id=dev.device.id,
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


class ConsultStartIn(QrIn):
    language: str | None = Field(default=None, max_length=5)


@router.post("/consult-start")
async def consult_start(body: ConsultStartIn, dev: DevicePrincipal = Depends(device_principal),
                        session: AsyncSession = Depends(get_session)):
    """Start recording. Needs the patient's `record` consent from their QR. Safe to call twice."""
    doctor_id = _doctor(dev)
    qr, patient, user = await qrsvc.resolve_qr(session, body.qr_string)
    for scope in ("write", "record"):
        if await active_grant(session, patient.id, doctor_id, scope) is None:
            add_audit(session, "hardware.consult_start", "deny", actor_role="device", patient_id=patient.id, ip=dev.ip,
                      details={"device": dev.device.name, "reason": f"missing {scope}"})
            await session.commit()
            raise Forbidden("CONSENT_REQUIRED", "The patient has not agreed to recording.", {"missing": scope})
    c, created = await consults.start(session, patient, doctor_id, source="device", device_id=dev.device.id,
                                      language=body.language if body.language in (None, "en", "hi", "ml", "ta", "te", "kn", "bn", "mr") else None)
    add_audit(session, "hardware.consult_start", "allow", actor_role="device", resource_type="consult",
              resource_id=str(c.id), patient_id=patient.id, ip=dev.ip, details={"device": dev.device.name, "new": created})
    await session.commit()
    if created:
        await consults.announce_started(c, user.name)
    return ok({"consult_id": c.id, "live": True, "created": created})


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


@router.post("/audio-chunk", status_code=202)
async def audio_chunk(request: Request, bg: BackgroundTasks, consult_id: str = Query(...),
                      seq: int = Query(..., ge=0, le=1_000_000), rate: int | None = Query(None),
                      fmt: str | None = Query(None), dev: DevicePrincipal = Depends(device_principal),
                      session: AsyncSession = Depends(get_session)):
    """One 16 kHz mono PCM16 chunk. Consent is re-checked every time, so a cancelled QR stops recording at the next chunk.
    Any 4xx means the device must stop recording."""
    doctor_id = _doctor(dev)
    c = await session.get(consults.Consult, parse_id(consult_id))
    if c is None or c.doctor_user_id != doctor_id:
        raise NotFound("CONSULT_NOT_FOUND", "No such consult.")
    consults.require_active(c)
    if await active_grant(session, c.patient_id, doctor_id, "record") is None:
        add_audit(session, "hardware.audio_chunk", "deny", actor_role="device", patient_id=c.patient_id, ip=dev.ip,
                  details={"device": dev.device.name, "reason": "record consent ended"})
        await session.commit()
        raise Forbidden("CONSENT_REQUIRED", "Recording consent has ended. Stop recording.")
    body = await request.body()
    consults.validate_chunk(rate, fmt, body)
    dup, waiting = await consults.ingest_chunk(session, c, seq, body)
    if waiting >= consults.WINDOW:
        bg.add_task(consults.transcribe_window, c.id)
    return ok({"duplicate": dup, "waiting": waiting})
