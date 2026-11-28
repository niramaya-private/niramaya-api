"""Live camera view for a desk device built with the view option. The device pushes JPEG frames over a websocket it opens with
the usual signed headers, admins watch them over a second websocket. Frames are relayed from memory only: nothing is stored."""
import asyncio
import hashlib
import json
import logging
import uuid

import jwt
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.config import get_settings
from app.core.errors import AppError
from app.audit.service import add_audit
from app.db import SessionLocal
from app.hardware.device_auth import authenticate
from app.models import Device, User

log = logging.getLogger("niramaya.camera")
router = APIRouter(tags=["camera"])
MAX_FRAME = 200_000
VIEWERS: dict[str, set[WebSocket]] = {}
LATEST: dict[str, bytes] = {}


async def _fanout(device_id: str, data: bytes | str) -> None:
    dead = []
    for v in list(VIEWERS.get(device_id, ())):
        try:
            await (v.send_bytes(data) if isinstance(data, bytes) else v.send_text(data))
        except Exception:
            dead.append(v)
    for v in dead:
        VIEWERS.get(device_id, set()).discard(v)


@router.websocket("/api/hardware/camera-stream")
async def device_stream(ws: WebSocket):
    """The device connects here. Close 4401 means the signature was refused."""
    path = (ws.scope.get("raw_path") or ws.url.path.encode()).decode()
    try:
        async with SessionLocal() as s:  # short lived: the socket can stay open for hours
            dev = await authenticate(s, ws.headers, "GET", path, hashlib.sha256(b"").hexdigest(), ws.client.host if ws.client else None)
    except AppError as e:
        log.info("camera stream refused: %s", e.code)
        return await ws.close(code=4401, reason=e.code)
    did = str(dev.device.id)
    await ws.accept()
    log.info("camera stream open for %s", dev.device.name)
    await _fanout(did, json.dumps({"type": "device", "online": True}))
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("bytes") is not None:
                b = msg["bytes"]
                if 2 < len(b) <= MAX_FRAME and b[:2] == b"\xff\xd8":
                    LATEST[did] = b
                    await _fanout(did, b)
            elif msg.get("text") is not None:
                await _fanout(did, msg["text"][:400])  # small stats line from the device
    except WebSocketDisconnect:
        pass
    finally:
        await _fanout(did, json.dumps({"type": "device", "online": False}))
        log.info("camera stream closed for %s", dev.device.name)


@router.websocket("/api/admin/camera/{device_id}/ws")
async def watch(ws: WebSocket, device_id: str):
    """Admin viewer. The first message must be {"token": <admin access token with the authenticator flag>} (a query string token is
    still accepted for old clients, but proxies log URLs). Close 4401 sign in again, 4403 not an admin, 4404 no such device."""
    await ws.accept()
    token = ws.query_params.get("token", "")
    if not token:
        try:
            first = json.loads(await asyncio.wait_for(ws.receive_text(), timeout=5))
            token = first.get("token", "") if isinstance(first, dict) else ""
        except (asyncio.TimeoutError, ValueError, WebSocketDisconnect, RuntimeError):
            return await _close(ws, 4401, "invalid_or_expired_token")
    try:
        claims = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"], options={"require": ["exp", "sub", "typ"]})
        if claims.get("typ") != "access":
            raise jwt.PyJWTError()
    except jwt.PyJWTError:
        return await _close(ws, 4401, "invalid_or_expired_token")
    if claims.get("role") != "admin" or not claims.get("mfa"):
        return await _close(ws, 4403, "admin_with_authenticator_required")
    try:
        dev_uuid = uuid.UUID(device_id)
    except ValueError:
        return await _close(ws, 4404, "no_such_device")
    async with SessionLocal() as s:
        u = await s.get(User, uuid.UUID(claims["sub"]))
        dev = await s.get(Device, dev_uuid)
        if u is None or u.disabled or u.role != "admin":
            return await _close(ws, 4403, "admin_with_authenticator_required")
        if dev is None or dev.status != "active":
            return await _close(ws, 4404, "no_such_device")
        add_audit(s, "device.camera_view", "allow", actor_user_id=u.id, actor_role="admin", resource_type="device", resource_id=str(dev.id))
        await s.commit()
    VIEWERS.setdefault(device_id, set()).add(ws)
    try:
        if device_id in LATEST:
            await ws.send_bytes(LATEST[device_id])
        while True:
            await ws.receive_text()  # a viewer sends nothing, this just notices when it leaves
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        VIEWERS.get(device_id, set()).discard(ws)


async def _close(ws: WebSocket, code: int, reason: str) -> None:
    try:
        await ws.close(code=code, reason=reason)
    except RuntimeError:
        pass
