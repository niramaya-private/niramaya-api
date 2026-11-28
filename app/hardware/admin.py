import secrets
import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.auth.identifiers import normalize_identifier
from app.clinical.common import parse_id
from app.core.crypto import encrypt
from app.core.deps import Principal, admin_only
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import get_session, utcnow
from app.models import Device, User

router = APIRouter(prefix="/api/admin/devices", tags=["devices"])


class DeviceIn(BaseModel):
    name: str = Field(default="", max_length=80)
    doctor: str | None = Field(default=None, max_length=160, description="Doctor's email or phone")


def d(x: Device, doctor: User | None = None) -> dict:
    return {"id": x.id, "name": x.name, "status": x.status, "doctor_user_id": x.doctor_user_id,
            "doctor_name": doctor.name if doctor else None, "last_seen_at": x.last_seen_at, "created_at": x.created_at}


async def _doctor(session: AsyncSession, ident: str | None) -> User | None:
    if not ident:
        return None
    _, norm = normalize_identifier(ident)
    u = await session.scalar(select(User).where(User.identifier == norm))
    if u is None or u.role != "doctor" or u.disabled:
        raise ValidationError("DOCTOR_NOT_FOUND", "No doctor with that email or phone.")
    return u


@router.post("", status_code=201)
async def register(body: DeviceIn, principal: Principal = Depends(admin_only()),
                   session: AsyncSession = Depends(get_session)):
    if len(body.name.strip()) < 2:
        raise ValidationError("VALIDATION_ERROR", "Give the device a name of at least two characters.")
    doctor = await _doctor(session, body.doctor)
    secret = secrets.token_hex(32)
    dev = Device(name=body.name.strip(), secret_enc=encrypt(secret), doctor_user_id=doctor.id if doctor else None)
    session.add(dev)
    await session.flush()
    add_audit(session, "device.register", "allow", actor_user_id=principal.user_id, actor_role="admin",
              resource_type="device", resource_id=str(dev.id), ip=principal.ip, details={"name": dev.name})
    await session.commit()
    return ok({**d(dev, doctor), "secret": secret, "note": "Copy the secret now. It is never shown again."})


@router.get("")
async def list_devices(q: str | None = Query(None, max_length=80), status: str | None = Query(None, pattern="^(active|revoked)$"),
                       limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0),
                       principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    stmt = select(Device, User).outerjoin(User, User.id == Device.doctor_user_id)
    if status:
        stmt = stmt.where(Device.status == status)
    if q:
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(func.lower(Device.name).like(like) | func.lower(func.coalesce(User.name, "")).like(like))
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = (await session.execute(stmt.order_by(Device.created_at.desc()).limit(limit).offset(offset))).all()
    return ok([d(x, u) for x, u in rows], {"total": total, "limit": limit, "offset": offset})


async def _get(session: AsyncSession, device_id: str) -> Device:
    dev = await session.get(Device, parse_id(device_id))
    if dev is None:
        raise NotFound("DEVICE_NOT_FOUND", "No such device.")
    return dev


@router.post("/{device_id}/assign")
async def assign(device_id: str, body: DeviceIn, principal: Principal = Depends(admin_only()),
                 session: AsyncSession = Depends(get_session)):
    dev = await _get(session, device_id)
    doctor = await _doctor(session, body.doctor)
    if dev.status == "revoked":
        raise Conflict("DEVICE_REVOKED", "A revoked device cannot be assigned. Register a new one.")
    dev.doctor_user_id = doctor.id if doctor else None
    add_audit(session, "device.assign", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="device", resource_id=str(dev.id),
              ip=principal.ip, details={"doctor_user_id": str(doctor.id) if doctor else None})
    await session.commit()
    return ok(d(dev, doctor))


@router.post("/{device_id}/rotate-secret")
async def rotate(device_id: str, principal: Principal = Depends(admin_only()),
                 session: AsyncSession = Depends(get_session)):
    dev = await _get(session, device_id)
    if dev.status == "revoked":
        raise Conflict("DEVICE_REVOKED", "A revoked device cannot get a new secret. Register a new one.")
    secret = secrets.token_hex(32)
    dev.secret_enc = encrypt(secret)
    add_audit(session, "device.rotate_secret", "allow", actor_user_id=principal.user_id, actor_role="admin",
              resource_type="device", resource_id=str(dev.id), ip=principal.ip)
    await session.commit()
    return ok({**d(dev), "secret": secret, "note": "Copy the secret now. It is never shown again."})


@router.post("/{device_id}/revoke")
async def revoke(device_id: str, principal: Principal = Depends(admin_only()),
                 session: AsyncSession = Depends(get_session)):
    dev = await _get(session, device_id)
    if dev.status != "revoked":
        dev.status, dev.revoked_at = "revoked", utcnow()
        add_audit(session, "device.revoke", "allow", actor_user_id=principal.user_id, actor_role="admin",
                  resource_type="device", resource_id=str(dev.id), ip=principal.ip)
    await session.commit()
    return ok(d(dev))


@router.get("/{device_id}/camera")
async def camera_frame(device_id: str, after: int = Query(-1), principal: Principal = Depends(admin_only())):
    """The latest debug frame a device sent (only devices built with the view option send them). With ?after=N it waits up to
    3 seconds for a frame newer than N, so a viewer that loops gets each frame as soon as it arrives. Gone after a minute."""
    import asyncio
    import time

    from fastapi.responses import Response

    from app.hardware.router import DEBUG_FRAMES
    key = str(parse_id(device_id))
    deadline = time.time() + 3
    while True:
        f = DEBUG_FRAMES.get(key)
        if f is not None and time.time() - f["at"] <= 60 and (f["frames"] > after or time.time() >= deadline):
            break
        if time.time() >= deadline:
            raise NotFound("NO_CAMERA_FRAME", "This device has not sent a camera frame in the last minute. It needs the view build.")
        await asyncio.sleep(0.04)
    return Response(f["jpg"], media_type="image/jpeg", headers={"Cache-Control": "no-store", "X-Cam-Frames": str(f["frames"]), "X-Cam-Candidates": str(f["candidates"]),
                                                                  "X-Cam-Decoded": str(f["decoded"]), "X-Cam-Age": f"{time.time() - f['at']:.1f}"})


@router.get("/{device_id}/camera/status")
async def camera_status(device_id: str, principal: Principal = Depends(admin_only())):
    import time

    from app.hardware.router import DEBUG_FRAMES
    f = DEBUG_FRAMES.get(str(parse_id(device_id)))
    if f is None:
        return ok({"live": False})
    age = time.time() - f["at"]
    return ok({"live": age < 10, "age_s": round(age, 1), "frames": f["frames"], "candidates": f["candidates"], "decoded": f["decoded"], "state": f["state"]})
