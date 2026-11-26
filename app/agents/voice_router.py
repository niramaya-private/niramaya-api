"""Voice for the doctor assistant: POST /api/agent/transcribe (audio in, text out) and POST /api/agent/speak (text in, audio out).
Doctor only. Neither endpoint logs or audits the text itself, only sizes, language and engine."""
import logging
import re

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.toolkit import rate
from app.audit.service import add_audit
from app.config import LANGUAGES
from app.consults import live_audio
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import AppError
from app.db import get_session
from app.providers import speech

router = APIRouter(prefix="/api/agent", tags=["agent"])
log = logging.getLogger("niramaya.agent.voice")
doctor = require_role("doctor")
MAX_AUDIO = 3 * 1024 * 1024
MAX_SECONDS = 30  # the speech provider's limit for one short request
MAX_SPEAK = 1500
VOICE_LIMIT = 20  # per minute per doctor, for each of the two endpoints
SIMULATED_TEXT = "[simulated transcript: no speech key is set] Voice input works, but no speech provider is configured."


def _lang(value: str | None) -> str | None:
    if value in (None, "", "auto"):
        return None
    if value not in LANGUAGES:
        raise AppError("VALIDATION_ERROR", f"lang must be auto or one of {', '.join(LANGUAGES)}.", status=422)
    return value


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_AUDIO:
        raise AppError("AUDIO_INVALID", "That recording is too large. Keep it under about 30 seconds.", {"max_bytes": MAX_AUDIO}, status=413)
    chunks, size = [], 0
    async for part in request.stream():
        size += len(part)
        if size > MAX_AUDIO:
            raise AppError("AUDIO_INVALID", "That recording is too large. Keep it under about 30 seconds.", {"max_bytes": MAX_AUDIO}, status=413)
        chunks.append(part)
    return b"".join(chunks)


@router.post("/transcribe")
async def transcribe(request: Request, lang: str | None = Query(default=None, description="auto or one of the supported language codes"),
                     principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """Body: the raw audio (webm, ogg, wav, mp3 or mp4, up to 3 MB). Returns {text, language, engine, simulated}."""
    code = _lang(lang)
    rate(principal.user_id, "transcribe", VOICE_LIMIT)
    body = await _read_body(request)
    if not body or live_audio.sniff(body) is None:
        raise AppError("AUDIO_INVALID", "Send a webm, ogg or wav recording as the request body.", {"accepted": ["audio/webm", "audio/ogg", "audio/wav"]})
    try:
        pcm = await live_audio.to_pcm(body)
    except speech.SpeechError:
        raise AppError("STT_UNAVAILABLE", "Audio conversion is unavailable. Type your question instead.", status=503)
    if len(pcm) > 16000 * 2 * MAX_SECONDS:
        raise AppError("AUDIO_INVALID", f"Keep the recording under {MAX_SECONDS} seconds.", status=413)
    try:
        t = await speech.transcribe(pcm, code)
    except speech.SpeechError:
        raise AppError("STT_UNAVAILABLE", "Speech recognition is unavailable. Type your question instead.", status=503)
    simulated = t.engine == "fake"
    text, language = t.text, t.language
    if not text and simulated:
        text, language = SIMULATED_TEXT, "en"
    if not text:
        raise AppError("NO_SPEECH", "I could not hear anything. Please try again.", status=422)
    add_audit(session, "agent.transcribe", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="agent_voice", ip=principal.ip,
              details={"bytes": len(body), "seconds": round(len(pcm) / 32000, 1), "lang": code or "auto", "language": language, "engine": t.engine, "simulated": simulated, "chars": len(text)})  # never the text
    await session.commit()
    return ok({"text": text, "language": language, "engine": t.engine, "simulated": simulated},
              {"note": "A machine transcript. Check it before you send it." + (" Simulated: no speech key is set." if simulated else "")})


class SpeakIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000, description="Clipped to 1500 characters before it is spoken")
    language: str | None = None

    @field_validator("text")
    @classmethod
    def _t(cls, v):
        v = re.sub(r"[*_`#>|]+", " ", v)
        v = re.sub(r"\s+", " ", v).strip()
        if not v:
            raise ValueError("write something to read out")
        return v

    @field_validator("language")
    @classmethod
    def _l(cls, v):
        if v not in (None, "", "auto") and v not in LANGUAGES:
            raise ValueError(f"must be auto or one of {', '.join(LANGUAGES)}")
        return v


@router.post("/speak")
async def speak(body: SpeakIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """Reads the text aloud. The text is sent to the speech provider (Cartesia or Sarvam) when a key is set, so the web page keeps this off by default.
    Returns the audio bytes (audio/wav). X-Simulated: 1 means the offline stand-in tone voice was used."""
    rate(principal.user_id, "speak", VOICE_LIMIT)
    text = body.text[:MAX_SPEAK]
    language = body.language if body.language in LANGUAGES else speech.guess_language(text)
    try:
        wav, engine = await speech.synthesize(text, language)
    except speech.SpeechError:
        raise AppError("TTS_UNAVAILABLE", "Text to speech is unavailable. Read the answer on screen.", status=503)
    add_audit(session, "agent.speak", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="agent_voice", ip=principal.ip,
              details={"chars": len(text), "clipped": len(body.text) > MAX_SPEAK, "language": language, "engine": engine, "simulated": engine == "fake"})  # never the text
    await session.commit()
    headers = {"Cache-Control": "no-store", "X-Engine": engine, "X-Language": language, "X-Simulated": "1" if engine == "fake" else "0"}
    return Response(content=wav, media_type="audio/wav", headers=headers)
