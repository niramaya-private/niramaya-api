"""Audio clips from a browser microphone: MediaRecorder sends a short webm or ogg opus clip about every four seconds.
Each clip is independent (it has its own header), so it is converted to 16 kHz PCM with ffmpeg and transcribed on its own.
Lines are added in seq order even when a later clip finishes first."""
import asyncio
import logging
import uuid

from app.consults import voice
from app.core.errors import AppError
from app.db import SessionLocal
from app.models import Consult
from app.providers import speech
from app.realtime.hub import hub

log = logging.getLogger("niramaya.live_audio")
MAX_CLIP = 1_500_000
MAGIC = ((b"\x1aE\xdf\xa3", "webm"), (b"OggS", "ogg"), (b"RIFF", "wav"), (b"ID3", "mp3"))
_locks: dict[uuid.UUID, asyncio.Lock] = {}
_inflight: dict[uuid.UUID, set[int]] = {}
_seen: dict[uuid.UUID, set[int]] = {}
SIMULATED = "[simulated transcript: no speech key is set] Audio clip {seq} received, about {secs:.0f} seconds."


def sniff(body: bytes) -> str | None:
    for m, name in MAGIC:
        if body.startswith(m):
            return name
    return "mp4" if body[4:8] == b"ftyp" else None


def validate(body: bytes) -> str:
    kind = sniff(body)
    if kind is None:
        raise AppError("AUDIO_INVALID", "Send a webm, ogg or wav clip, or pass rate=16000&fmt=pcm_s16le with raw PCM.", {"accepted": ["audio/webm", "audio/ogg", "audio/wav"]})
    if len(body) > MAX_CLIP:
        raise AppError("AUDIO_INVALID", "A clip can be at most about 1.5 MB (a few seconds).", {"max_bytes": MAX_CLIP}, status=413)
    return kind


def register(consult_id: uuid.UUID, seq: int) -> bool:
    """True when the seq is new. A re-sent clip is acknowledged and ignored."""
    seen = _seen.setdefault(consult_id, set())
    if seq in seen:
        return False
    seen.add(seq)
    _inflight.setdefault(consult_id, set()).add(seq)
    return True


async def to_pcm(body: bytes) -> bytes:
    try:
        p = await asyncio.create_subprocess_exec("ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1",
                                                 stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(p.communicate(body), timeout=30)
    except (FileNotFoundError, asyncio.TimeoutError, OSError) as exc:
        raise speech.SpeechError("Audio conversion is unavailable.") from exc
    if p.returncode != 0 or not out:
        log.warning("ffmpeg could not read the clip: %s", err.decode(errors="replace")[:120])
        raise AppError("AUDIO_INVALID", "That clip could not be decoded.")
    return out


async def process(consult_id: uuid.UUID, seq: int, body: bytes, lang: str | None = None) -> None:
    """Background job. Never raises. Waits for earlier clips so lines stay in order."""
    from app.consults import service
    try:
        try:
            pcm = await to_pcm(body)
        except (AppError, speech.SpeechError) as exc:
            code = getattr(exc, "code", "AUDIO_UNAVAILABLE")
            await _notify_error(consult_id, code)
            return
        for _ in range(100):  # up to 10 s for lower seqs that are still being transcribed
            if not any(s < seq for s in _inflight.get(consult_id, ())):
                break
            await asyncio.sleep(0.1)
        async with _locks.setdefault(consult_id, asyncio.Lock()), SessionLocal() as s:
            c = await s.get(Consult, consult_id)
            if c is None:
                return
            simulated = False
            try:
                t = await speech.transcribe(pcm, lang or c.language)
                text, lang, engine = t.text, t.language, t.engine
            except speech.SpeechError:
                await hub.publish(c.doctor_user_id, "scribe_error", {"consult_id": str(c.id), "code": "STT_UNAVAILABLE", "seq": seq})
                return
            if not text and engine == "fake":
                text, lang, engine, simulated = SIMULATED.format(seq=seq, secs=len(pcm) / 32000), "en", "fake", True
            if text:
                emb = None if (simulated or speech.MARK in pcm) else await asyncio.to_thread(voice.embed, pcm)  # the sound of this clip, if there is enough speech
                seg = await service.add_segment(s, c, text, speaker="unknown", source="audio", lang=lang, engine=engine, voice=emb)
                await s.commit()
                await service.publish_segment(c, seg)
                if not simulated:
                    if emb:
                        await service.relabel_speakers(consult_id)
                    await service.refresh_draft(consult_id)
    except Exception:
        log.exception("live audio clip failed")
    finally:
        _inflight.get(consult_id, set()).discard(seq)


async def _notify_error(consult_id: uuid.UUID, code: str) -> None:
    async with SessionLocal() as s:
        c = await s.get(Consult, consult_id)
        if c:
            await hub.publish(c.doctor_user_id, "scribe_error", {"consult_id": str(c.id), "code": code})


async def wait_idle(consult_id: uuid.UUID, timeout: float = 10.0) -> bool:
    """Wait until every clip received so far has been turned into a line. True when nothing is left in flight."""
    waited = 0.0
    while _inflight.get(consult_id) and waited < timeout:
        await asyncio.sleep(0.2)
        waited += 0.2
    return not _inflight.get(consult_id)
