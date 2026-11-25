import base64
import io
import json
import time
import wave
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.config import LANGUAGES
from app.core.deps import Principal, current_principal, require_role
from app.core.envelope import ok
from app.core.errors import AppError, RateLimited
from app.db import get_session
from app.patients.access import authorize
from app.providers import speech
from app.rag import guard, pipeline

router = APIRouter(prefix="/api", tags=["assistant"])
_hits: dict = defaultdict(deque)
LIMIT, WINDOW = 20, 60


def _rate(user_id) -> None:
    now, q = time.monotonic(), _hits[user_id]
    while q and now - q[0] > WINDOW:
        q.popleft()
    if len(q) >= LIMIT:
        raise RateLimited("ASK_RATE_LIMIT", "Too many questions. Wait a moment.", int(WINDOW - (now - q[0])) + 1)
    q.append(now)


class AskIn(BaseModel):
    question: str = Field(min_length=2, max_length=500)
    language: str = "en"

    @field_validator("question")
    @classmethod
    def _q(cls, v):
        v = v.strip()
        if len(v) < 2:
            raise ValueError("ask a question")
        return v

    @field_validator("language")
    @classmethod
    def _l(cls, v):
        if v != "auto" and v not in LANGUAGES:
            raise ValueError(f"auto or one of {', '.join(LANGUAGES)}")
        return v


def _sse(ev: dict) -> str:
    return f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"


def _resolve_language(question: str, chosen: str, preferred: str | None) -> str:
    """auto: read the script of the question. Devanagari is Hindi or Marathi, so the profile language breaks the tie."""
    if chosen != "auto":
        return chosen
    g = speech.guess_language(question)
    if g == "hi" and preferred == "mr":
        return "mr"
    return g


async def _open(session: AsyncSession, principal: Principal, patient_id: str, body: AskIn):
    body.language = _resolve_language(body.question, body.language, principal.user.preferred_language)
    p = await authorize(session, principal, patient_id, "read", "assistant")
    _rate(principal.user_id)
    intent = pipeline.guard.classify(body.question)
    add_audit(session, "assistant.ask", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="assistant",
              patient_id=p.id, ip=principal.ip, details={"intent": intent, "chars": len(body.question)})  # never the question text
    await session.commit()
    return p


@router.post("/patients/{patient_id}/ask")
async def ask_stream(patient_id: str, body: AskIn, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await _open(session, principal, patient_id, body)
    viewer = "patient" if principal.role == "patient" else "doctor"

    async def gen():
        try:
            async for ev in pipeline.run(p.id, body.question, body.language, viewer):
                yield _sse(ev)
        except Exception:
            yield _sse({"type": "error", "code": "INTERNAL_ERROR", "message": guard.msg(body.language, "unavailable")})
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/patients/{patient_id}/ask/sync")
async def ask_sync(patient_id: str, body: AskIn, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await _open(session, principal, patient_id, body)
    return ok(await pipeline.collect(pipeline.run(p.id, body.question, body.language, "patient" if principal.role == "patient" else "doctor")))


def _pcm(data: bytes) -> bytes:
    """WAV (any 16 bit mono 16 kHz) or raw PCM16 16 kHz."""
    if data[:4] == b"RIFF":
        try:
            with wave.open(io.BytesIO(data)) as w:
                if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != 16000:
                    raise AppError("AUDIO_INVALID", "Audio must be 16 kHz, 16 bit, mono.")
                return w.readframes(w.getnframes())
        except wave.Error as exc:
            raise AppError("AUDIO_INVALID", "That is not a valid WAV file.") from exc
    return data


@router.post("/voice/turn")
async def voice_turn(audio: UploadFile = File(...), language: str = Form("auto"), principal: Principal = Depends(require_role("patient")),
                     session: AsyncSession = Depends(get_session)):
    """Speak a question, get a cited answer back as text and audio. Patient only, about their own record.
    language is "auto" (default): the spoken language is detected and the answer comes back in it. A language code is a hint
    used only when detection fails."""
    if language != "auto" and language not in LANGUAGES:
        raise AppError("VALIDATION_ERROR", "Unsupported language.", status=422)
    data = await audio.read(2_000_000 + 1)
    if len(data) > 2_000_000:
        raise AppError("AUDIO_TOO_LONG", "Keep the question under about a minute.", status=413)
    pcm = _pcm(data)
    if not pcm or len(pcm) % 2:
        raise AppError("AUDIO_INVALID", "That audio is empty or damaged.")
    if len(pcm) > 16000 * 2 * 30:
        raise AppError("AUDIO_TOO_LONG", "Keep the question under 30 seconds.", status=413)
    try:
        t = await speech.transcribe(pcm, None)  # always detect, the patient may switch language between turns
    except speech.SpeechError:
        raise AppError("STT_UNAVAILABLE", "Speech recognition is unavailable. Type your question instead.", status=503)
    if not t.text:
        raise AppError("NO_SPEECH", "I could not hear a question. Please try again.", status=422)
    detected = (t.language or "").lower()
    language = detected if detected in LANGUAGES else (language if language in LANGUAGES else (principal.user.preferred_language or "en"))
    body = AskIn(question=t.text, language=language)  # already resolved above
    p = await _open(session, principal, "me", body)
    result = await pipeline.collect(pipeline.run(p.id, t.text, language, "patient"))
    spoken = " ".join(s["text"] for s in result["sentences"]) or result.get("message") or guard.msg(language, "unavailable")
    audio_b64, audio_engine, audio_error = None, None, None
    try:
        wav, audio_engine = await speech.synthesize(spoken, language)
        audio_b64 = base64.b64encode(wav).decode()
    except speech.SpeechError:
        audio_error = "TTS_UNAVAILABLE"
    return ok({"transcript": t.text, "heard_language": t.language, "answer_language": language, "answer": result, "spoken_text": spoken, "audio_wav_base64": audio_b64,
               "audio_engine": audio_engine, "audio_error": audio_error, "stt_engine": t.engine})
