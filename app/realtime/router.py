import asyncio
import time
import uuid

import jwt
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.config import get_settings
from app.db import SessionLocal
from app.models import User
from app.realtime.hub import hub

router = APIRouter(tags=["realtime"])


@router.websocket("/api/ws/clinic")
async def clinic_feed(ws: WebSocket):
    """Live events for a doctor. ?token=<access jwt>&after_seq=<n> resumes after a reconnect.
    Close codes: 4401 sign in again (missing, invalid or expired token), 4403 wrong role."""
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
    if user.role != "doctor":
        return await ws.close(code=4403, reason="doctors_only")
    after = ws.query_params.get("after_seq")
    after_seq = int(after) if after and after.isdigit() else None
    await hub.connect(uid, ws, after_seq)
    await ws.send_json({"type": "hello", "seq": hub.seq.get(uid, 0), "data": {"user_id": str(uid)}})
    try:
        while True:
            remaining = claims["exp"] - time.time()
            if remaining <= 0:
                return await ws.close(code=4401, reason="token_expired")
            try:
                msg = await asyncio.wait_for(ws.receive_text(), timeout=min(remaining, 60))
            except asyncio.TimeoutError:
                continue
            if msg == "ping":
                await ws.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        hub.disconnect(uid, ws)
