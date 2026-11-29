import asyncio
import time
import uuid
from collections import deque

import jwt
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.config import get_settings
from app.db import SessionLocal
from app.models import User
from app.realtime.hub import hub

router = APIRouter(tags=["realtime"])
INBOUND_LIMIT = 20      # messages a client may send per window (it only needs to send "ping")
INBOUND_WINDOW = 10.0
CONNECT_LIMIT = 30      # new sockets per user per minute
_connects: dict[uuid.UUID, deque] = {}


def _too_many_connects(uid: uuid.UUID) -> bool:
    now, q = time.monotonic(), _connects.setdefault(uid, deque())
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= CONNECT_LIMIT:
        return True
    q.append(now)
    return False


async def serve(ws: WebSocket, role: str) -> None:
    """Shared by the doctor and patient sockets. ?token=<access jwt>&after_seq=<n> resumes after a reconnect.
    Close codes: 4401 sign in again (missing, invalid or expired token), 4403 wrong role, 4408 a newer socket
    pushed this one out, 4429 too many messages or connects."""
    await ws.accept()
    token = ws.query_params.get("token", "")
    try:
        claims = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"],
                            options={"require": ["exp", "sub", "typ"]})
        if claims.get("typ") != "access":
            raise jwt.InvalidTokenError()
        uid = uuid.UUID(claims["sub"])
    except (jwt.PyJWTError, ValueError):
        return await ws.close(code=4401, reason="invalid_or_expired_token")
    async with SessionLocal() as s:
        user = await s.get(User, uid)
    if user is None or user.disabled:
        return await ws.close(code=4401, reason="invalid_or_expired_token")
    if user.role != role:
        return await ws.close(code=4403, reason=f"{role}s_only")
    if _too_many_connects(uid):
        return await ws.close(code=4429, reason="too_many_connections")
    after = ws.query_params.get("after_seq")
    after_seq = int(after) if after and after.isdigit() else None
    resync = await hub.connect(uid, ws, after_seq)
    await ws.send_json({"type": "hello", "seq": hub.seq.get(uid, 0), "data": {"user_id": str(uid), "resync": resync}})
    inbound: deque = deque()
    try:
        while True:
            remaining = claims["exp"] - time.time()
            if remaining <= 0:
                return await ws.close(code=4401, reason="token_expired")
            try:
                msg = await asyncio.wait_for(ws.receive_text(), timeout=min(remaining, 60))
            except asyncio.TimeoutError:
                continue
            now = time.monotonic()
            inbound.append(now)
            while inbound and now - inbound[0] > INBOUND_WINDOW:
                inbound.popleft()
            if len(inbound) > INBOUND_LIMIT:
                return await ws.close(code=4429, reason="rate_limited")
            if msg == "ping":
                await ws.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        hub.disconnect(uid, ws)


@router.websocket("/api/ws/clinic")
async def clinic_feed(ws: WebSocket):
    """Live events for a doctor: desk and consult events plus message.*, badge.update, appointment.update, notification.new, refill.update, task.update, prescription.update, result.update, referral_update."""
    await serve(ws, "doctor")


@router.websocket("/api/ws/me")
async def patient_feed(ws: WebSocket):
    """Live events for a patient: message.*, badge.update, appointment.update, notification.new, refill.update, task.update, prescription.update, result.update, referral_update."""
    await serve(ws, "patient")
