"""The quick voice routes: live transcription over a socket, streamed speech, a spoken-sentences run and a connection warm-up.
They sit beside voice_router.py (which includes this router) and use the same same rules for doctors and patients: no text is ever logged or audited, only sizes."""
import asyncio
import json
import logging
import time
import uuid

import jwt
from fastapi import APIRouter, Depends, Query, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import harness_router, voice_text
from app.agents.harness_router import RunIn
from app.agents.toolkit import rate
from app.agents.voice_router import MAX_SPEAK, SPEAK_LIMIT, SpeakIn, _lang, timing_header, voice_user
from app.audit.service import add_audit
from app.config import LANGUAGES, get_settings
from app.core.deps import Principal
from app.core.envelope import ok
from app.db import SessionLocal, get_session
from app.models import User
from app.providers import speech, speech_http, stt_stream

router = APIRouter(tags=["agent"])  # the /api/agent prefix comes from voice_router, which includes this router
log = logging.getLogger("niramaya.agent.voice")


@router.post("/speak/warm")
async def warm(principal: Principal = Depends(voice_user)):
    """Opens the connections to the speech providers ahead of time, so the first spoken answer does not wait for TLS. The page calls it once when it loads."""
    return ok({"warmed": await speech_http.warm()})


@router.post("/speak/stream")
async def speak_stream(body: SpeakIn, principal: Principal = Depends(voice_user), session: AsyncSession = Depends(get_session)):
    """Reads one short text aloud as raw PCM (16 bit, mono, little endian) that starts arriving with the first audio from the provider, not after it is all made.
    The sample rate is in X-Sample-Rate. The web app plays the chunks as they arrive and queues the next sentence behind them."""
    rate(principal.user_id, "speak", SPEAK_LIMIT)
    text = body.text[:MAX_SPEAK]
    language = body.language if body.language in LANGUAGES else speech.guess_language(text)
    try:
        hz, engine, chunks, t = await speech_http.open_stream(text, language)
    except speech.SpeechError:
        from app.core.errors import AppError
        raise AppError("TTS_UNAVAILABLE", "Text to speech is unavailable. Read the answer on screen.", status=503)
    add_audit(session, "agent.speak", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="agent_voice", ip=principal.ip,
              details={"chars": len(text), "clipped": len(body.text) > MAX_SPEAK, "language": language, "engine": engine, "simulated": engine == "fake", "stream": True, "cached": bool(t.get("cache"))})
    await session.commit()
    log.info("voice.speak.stream %s", {"engine": engine, "chars": len(text), "language": language, **t})
    headers = {"Cache-Control": "no-store", "X-Sample-Rate": str(hz), "X-Engine": engine, "X-Language": language, "X-Simulated": "1" if engine == "fake" else "0",
               "X-Cache": "hit" if t.get("cache") else "miss", "Server-Timing": timing_header({"tts_first": t["tts_first"]}), "X-Accel-Buffering": "no"}
    return StreamingResponse(chunks, media_type="audio/L16", headers=headers)


def _sse(ev: dict) -> str:
    return f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"


@router.post("/run/voice")
async def run_voice(body: RunIn, principal: Principal = Depends(voice_user), session: AsyncSession = Depends(get_session)):
    """The same run as /api/agent/run (same events, same audit, same log), plus a `spoken` event just before the answer: the sentences worth reading aloud,
    short and without source markers, and a `timing` event before `done` with the milliseconds to the first step and to the answer."""
    body.voice = True
    inner = await harness_router.run(body, principal, session)
    source = inner.body_iterator
    t0 = time.monotonic()

    async def gen():
        marks: dict[str, int] = {}
        async for chunk in source:
            text = chunk if isinstance(chunk, str) else chunk.decode()
            now = round((time.monotonic() - t0) * 1000)
            if text.startswith("event: step"):
                marks.setdefault("first_step_ms", now)
            elif text.startswith("event: answer"):
                marks["answer_ms"] = now
                try:
                    data = json.loads(text.split("data:", 1)[1].strip())
                    sp = data.get("spoken")
                    yield _sse({"type": "spoken", **({"sentences": [sp], "truncated": True} if sp else voice_text.spoken(data.get("answer_en") or data.get("answer", ""), data.get("answer_language") or "en"))})
                except (ValueError, IndexError):
                    pass
            elif text.startswith("event: done"):
                marks["total_ms"] = now
                log.info("voice.run %s", marks)
                yield _sse({"type": "timing", **marks})
            yield text
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _user_of(token: str) -> User | None:
    try:
        claims = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"], options={"require": ["exp", "sub", "typ"]})
        if claims.get("typ") != "access":
            return None
        async with SessionLocal() as s:
            u = await s.get(User, uuid.UUID(claims["sub"]))
    except (jwt.PyJWTError, ValueError):
        return None
    return u if u is not None and not u.disabled and u.role == "doctor" else None


@router.websocket("/transcribe/stream")
async def transcribe_stream(ws: WebSocket):
    """Live transcription. ?token=<access jwt>&lang=<auto|code>. Send binary frames of 16 kHz mono 16 bit PCM while recording, then the text `end`.
    Receive {type: partial, text} while speaking and {type: final, text, language, engine, simulated} after `end`, or {type: error, code}.
    Close codes: 4401 sign in again, 4403 doctors only. Nothing is stored, and only sizes are audited, never the words."""
    await ws.accept()
    user = await _user_of(ws.query_params.get("token", ""))
    if user is None:
        return await ws.close(code=4401, reason="invalid_or_expired_token")
    try:
        code = _lang(ws.query_params.get("lang"))
    except Exception:
        return await ws.close(code=4400, reason="bad_lang")
    try:
        rate(user.id, "transcribe", 20)
    except Exception:
        await ws.send_json({"type": "error", "code": "AGENT_RATE_LIMIT"})
        return await ws.close(code=4429)
    sent = {"partial": ""}

    async def on_partial(text: str):
        if text != sent["partial"]:
            sent["partial"] = text
            await ws.send_json({"type": "partial", "text": text})
    live = stt_stream.LiveSTT(code, on_partial)
    t_open = time.perf_counter()
    await live.open()
    stages = {"open": round((time.perf_counter() - t_open) * 1000)}
    try:
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=130)
            if msg.get("type") == "websocket.disconnect":
                return
            if msg.get("bytes"):
                await live.feed(msg["bytes"])
            elif msg.get("text") == "end":
                t_end = time.perf_counter()
                try:
                    t = await live.finish()
                except speech.SpeechError:
                    await ws.send_json({"type": "error", "code": "STT_UNAVAILABLE"})
                    return
                simulated = t.engine == "fake"
                text, language = t.text, t.language
                stages.update(live.stats)
                stages["finish"] = round((time.perf_counter() - t_end) * 1000)
                if not text and simulated:
                    text, language = "", None
                if not text:
                    await ws.send_json({"type": "error", "code": "NO_SPEECH"})
                    return
                async with SessionLocal() as s:
                    add_audit(s, "agent.transcribe", "allow", actor_user_id=user.id, actor_role="doctor", resource_type="agent_voice", ip=ws.client.host if ws.client else None,
                              details={"seconds": round(len(live.pcm) / 32000, 1), "lang": code or "auto", "language": language, "engine": t.engine, "simulated": simulated, "chars": len(text), "stream": True})
                    await s.commit()
                log.info("voice.transcribe.stream %s", {**stages, "engine": t.engine, "seconds": round(len(live.pcm) / 32000, 1)})
                await ws.send_json({"type": "final", "text": text, "language": language, "engine": t.engine, "simulated": simulated, "timing": stages})
                return
    except (WebSocketDisconnect, asyncio.TimeoutError):
        return
    except ValueError:
        await ws.send_json({"type": "error", "code": "AUDIO_INVALID"})
    finally:
        await live.close()
