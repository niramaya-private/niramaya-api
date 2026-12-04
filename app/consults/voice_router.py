"""The doctor's voiceprint: a few seconds of their own speech turned into 256 numbers, so the live consult can tell the doctor from the
patient by sound. Optional, with the doctor's consent, and deleted on request. The audio itself is not stored."""
import asyncio

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.consults import live_audio, voice
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import AppError, DependencyUnavailable
from app.db import get_session, utcnow
from app.models import Voiceprint

router = APIRouter(prefix="/voice", tags=["consults"])
doctor = require_role("doctor")
MIN_ENROLL_SECONDS = 5.0


@router.get("/status")
async def status(principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    vp = await session.scalar(select(Voiceprint).where(Voiceprint.user_id == principal.user_id))
    return ok({"enrolled": vp is not None, "enrolled_at": vp.created_at if vp else None, "model_available": voice.available(), "min_seconds": MIN_ENROLL_SECONDS})


@router.post("/enroll", status_code=201)
async def enroll(request: Request, consent: bool = Query(False), principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """Body: a short recording of the doctor speaking (webm, ogg or wav), at least five seconds of speech."""
    if not consent:
        raise AppError("CONSENT_NOT_GIVEN", "Enrolling a voice needs the doctor's consent.", status=422)
    if not voice.available():
        raise DependencyUnavailable("VOICE_MODEL_UNAVAILABLE", "Voice recognition is not installed on this server.")
    body = await request.body()
    live_audio.validate(body)
    pcm = await live_audio.to_pcm(body)
    secs = await asyncio.to_thread(voice.speech_seconds, pcm)
    if secs < MIN_ENROLL_SECONDS:
        raise AppError("VOICE_TOO_SHORT", f"Speak for at least {MIN_ENROLL_SECONDS:.0f} seconds. Only {secs:.0f} seconds of speech were heard.", status=422)
    emb = await asyncio.to_thread(voice.embed, pcm)
    if emb is None:
        raise DependencyUnavailable("VOICE_MODEL_UNAVAILABLE", "The voice could not be measured. Try again.")
    vp = await session.scalar(select(Voiceprint).where(Voiceprint.user_id == principal.user_id))
    if vp is None:
        session.add(Voiceprint(user_id=principal.user_id, embedding=emb))
    else:
        vp.embedding, vp.created_at = emb, utcnow()
    add_audit(session, "voice.enroll", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="voiceprint", resource_id=str(principal.user_id), ip=principal.ip,
              details={"seconds": round(secs, 1)})
    await session.commit()
    return ok({"enrolled": True, "seconds": round(secs, 1)})


@router.delete("")
async def remove(principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    await session.execute(delete(Voiceprint).where(Voiceprint.user_id == principal.user_id))
    add_audit(session, "voice.delete", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="voiceprint", resource_id=str(principal.user_id), ip=principal.ip)
    await session.commit()
    return ok({"enrolled": False})
