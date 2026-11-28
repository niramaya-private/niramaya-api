"""HMAC request signing for desk devices. Spec: niramaya-docs skill device-protocol."""
import hashlib
import hmac
import re
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta

from fastapi import Depends, Request
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import decrypt
from app.core.errors import Forbidden, Unauthorized
from app.db import get_session, utcnow
from app.models import Device, DeviceNonce

SKEW_S = 300
NONCE_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")


@dataclass
class DevicePrincipal:
    device: Device
    ip: str | None


def sign(secret: str, method: str, path_with_query: str, ts: str, nonce: str, body_sha256: str) -> str:
    msg = f"{method}\n{path_with_query}\n{ts}\n{nonce}\n{body_sha256}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


async def authenticate(session: AsyncSession, h, method: str, path_with_query: str, body_sha: str, ip: str | None) -> DevicePrincipal:
    """Checks the signed headers of one device request or one websocket upgrade. Raises the stable DEVICE_* errors."""
    did, ts, nonce, sig = (h.get(k) for k in ("x-device-id", "x-device-timestamp", "x-device-nonce", "x-device-signature"))
    if not (did and ts and nonce and sig):
        raise Unauthorized("DEVICE_AUTH_MISSING", "Device authentication headers are required.")
    try:
        ts_int = int(ts)
    except ValueError:
        raise Unauthorized("DEVICE_AUTH_FAILED", "Device authentication failed.")
    if abs(time.time() - ts_int) > SKEW_S:
        raise Unauthorized("DEVICE_CLOCK_SKEW", "The device clock is out of sync with the server.", {"server_time": int(time.time())})
    if not NONCE_RE.match(nonce):
        raise Unauthorized("DEVICE_AUTH_FAILED", "Device authentication failed.")
    try:
        device = await session.get(Device, uuid.UUID(did))
    except ValueError:
        device = None
    secret = decrypt(device.secret_enc) if device else None
    if device is None or secret is None:
        raise Unauthorized("DEVICE_AUTH_FAILED", "Device authentication failed.")  # same answer as a bad signature
    expected = sign(secret, method, path_with_query, ts, nonce, body_sha)
    if not hmac.compare_digest(expected, sig.lower()):
        raise Unauthorized("DEVICE_AUTH_FAILED", "Device authentication failed.")
    if device.status != "active":
        raise Forbidden("DEVICE_REVOKED", "This device has been revoked.")
    res = await session.execute(pg_insert(DeviceNonce).values(device_id=device.id, nonce=nonce.lower()).on_conflict_do_nothing())
    if (res.rowcount or 0) == 0:
        raise Unauthorized("DEVICE_NONCE_REPLAY", "That request was already seen.")
    device.last_seen_at = utcnow()
    await session.commit()  # persist the nonce even if the route later fails
    return DevicePrincipal(device=device, ip=ip)


async def device_principal(request: Request, session: AsyncSession = Depends(get_session)) -> DevicePrincipal:
    raw_path = (request.scope.get("raw_path") or request.url.path.encode()).decode()
    qs = request.scope.get("query_string", b"").decode()
    body_sha = request.scope.get("niramaya_body_sha256") or hashlib.sha256(b"").hexdigest()
    return await authenticate(session, request.headers, request.method, raw_path + (f"?{qs}" if qs else ""), body_sha, request.client.host if request.client else None)


async def purge_old_nonces(session: AsyncSession) -> None:
    await session.execute(delete(DeviceNonce).where(DeviceNonce.seen_at < utcnow() - timedelta(seconds=SKEW_S * 3)))
