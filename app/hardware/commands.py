"""Commands the doctor sends to a desk device. Today only `capture_document`: the doctor asks from the web app, the device
polls, photographs and uploads. The server decides everything (consent, expiry, one at a time); the device just obeys.
Spec: niramaya-docs specs/0028 and skill device-protocol."""
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import ForeignKey, String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import DateTime, Uuid

from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound
from app.db import Base, get_session, utcnow
from app.hardware.device_auth import DevicePrincipal, device_principal
from app.models import Device
from app.patients.access import authorize

COMMAND_TTL_S = 60
OFFLINE_AFTER_S = 20          # the device polls every 1 to 2 seconds while a patient is active
KIND = "capture_document"


class DeviceCommand(Base):
    __tablename__ = "device_commands"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    doctor_user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    patient_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(24), default=KIND)
    status: Mapped[str] = mapped_column(String(12), default="queued")   # queued | delivered | done | failed | expired
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    error: Mapped[str | None] = mapped_column(String(40), nullable=True)


def _live(c: DeviceCommand, now: datetime) -> bool:
    return c.status in ("queued", "delivered") and c.expires_at > now


def _expire(c: DeviceCommand, now: datetime) -> None:
    if c.status in ("queued", "delivered") and c.expires_at <= now:
        c.status, c.finished_at, c.error = "expired", now, "COMMAND_EXPIRED"


def view(c: DeviceCommand) -> dict:
    return {"id": c.id, "kind": c.kind, "status": c.status, "patient_id": c.patient_id, "expires_at": c.expires_at,
            "document_id": c.document_id, "error": c.error}


async def get_for_device(session: AsyncSession, command_id: str, device_id: uuid.UUID) -> DeviceCommand:
    c = await session.get(DeviceCommand, parse_id(command_id))
    if c is None or c.device_id != device_id:
        raise NotFound("COMMAND_NOT_FOUND", "No such command for this device.")
    _expire(c, utcnow())
    return c


# ---- doctor side ----
doctor_router = APIRouter(prefix="/api/doctor/devices", tags=["device commands"])
doctor = require_role("doctor")


class CaptureIn(BaseModel):
    patient_id: str = Field(min_length=1, max_length=40)


async def _my_device(session: AsyncSession, device_id: str, principal: Principal) -> Device:
    dev = await session.get(Device, parse_id(device_id))
    if dev is None or dev.doctor_user_id != principal.user_id or dev.status != "active":
        raise NotFound("DEVICE_NOT_FOUND", "No such device.")   # never reveal other doctors' devices
    return dev


@doctor_router.post("/{device_id}/capture", status_code=201)
async def request_capture(device_id: str, body: CaptureIn, principal: Principal = Depends(doctor),
                          session: AsyncSession = Depends(get_session)):
    """Ask the desk device to photograph a document for this patient. Needs the patient's `write` consent on an active grant."""
    dev = await _my_device(session, device_id, principal)
    patient = await authorize(session, principal, body.patient_id, "write", "device_capture")   # consent check and audit row
    now = utcnow()
    if not dev.last_seen_at or (now - dev.last_seen_at).total_seconds() > OFFLINE_AFTER_S:
        await session.commit()
        raise Conflict("DEVICE_OFFLINE", "The desk device is not connected right now.")
    open_ = (await session.scalars(select(DeviceCommand).where(DeviceCommand.device_id == dev.id, DeviceCommand.status.in_(("queued", "delivered"))))).all()
    for c in open_:
        _expire(c, now)
    if any(_live(c, now) for c in open_):
        await session.commit()
        raise Conflict("COMMAND_PENDING", "The device is already working on a request. Wait a moment.")
    c = DeviceCommand(device_id=dev.id, doctor_user_id=principal.user_id, patient_id=patient.id, kind=KIND,
                      expires_at=now + timedelta(seconds=COMMAND_TTL_S))
    session.add(c)
    await session.commit()
    return ok(view(c))


@doctor_router.get("/{device_id}/commands/{command_id}")
async def command_status(device_id: str, command_id: str, principal: Principal = Depends(doctor),
                         session: AsyncSession = Depends(get_session)):
    dev = await _my_device(session, device_id, principal)
    c = await get_for_device(session, command_id, dev.id)
    await session.commit()
    return ok(view(c))


# ---- device side ----
device_router = APIRouter(prefix="/api/hardware", tags=["hardware"])


@device_router.get("/commands")
async def poll_commands(dev: DevicePrincipal = Depends(device_principal), session: AsyncSession = Depends(get_session)):
    """The device asks what to do. Returns the oldest live command until it is done, failed or expired, so a lost reply is
    simply delivered again. The device remembers the id it handled."""
    now = utcnow()
    rows = (await session.scalars(select(DeviceCommand).where(
        DeviceCommand.device_id == dev.device.id, DeviceCommand.status.in_(("queued", "delivered"))).order_by(DeviceCommand.created_at))).all()
    chosen = None
    for c in rows:
        _expire(c, now)
        if chosen is None and _live(c, now):
            chosen = c
    if chosen is not None and chosen.status == "queued":
        chosen.status, chosen.delivered_at = "delivered", now
    await session.commit()
    if chosen is None:
        return ok({"command": None, "id": None, "expires_at": None})
    return ok({"command": chosen.kind, "id": chosen.id, "expires_at": chosen.expires_at})


class FailIn(BaseModel):
    code: str = Field(default="DEVICE_ERROR", max_length=40, pattern=r"^[A-Z_]{3,40}$")


@device_router.post("/commands/{command_id}/fail")
async def fail_command(command_id: str, body: FailIn, dev: DevicePrincipal = Depends(device_principal),
                       session: AsyncSession = Depends(get_session)):
    """The device could not do it (for example the camera failed). The doctor sees it as failed."""
    c = await get_for_device(session, command_id, dev.device.id)
    if c.status in ("queued", "delivered"):
        c.status, c.finished_at, c.error = "failed", utcnow(), body.code
        add_audit(session, "hardware.command_failed", "allow", actor_role="device", patient_id=c.patient_id, ip=dev.ip,
                  details={"device": dev.device.name, "reason": body.code})
    await session.commit()
    return ok(view(c))
