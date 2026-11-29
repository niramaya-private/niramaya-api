import asyncio
import logging
import uuid
from datetime import timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.consults import diarize
from app.consults.draftmerge import merge
from app.consults.noise import is_noise
from app.consults.extract import extract_segments
from app.consults.translate import to_english
from app.core.errors import AppError, Conflict, NotFound
from app.db import SessionLocal, utcnow
from app.models import Consult, ConsultAudio, ConsultDraft, Patient, TranscriptSegment, User, Voiceprint
from app.providers import speech
from app.realtime.hub import hub

log = logging.getLogger("niramaya.consults")
WINDOW = 5            # chunks per transcription window, 5 x 1.5 s = 7.5 s (Sarvam allows up to 30 s)
MAX_CHUNK = 96_000    # 3 s of 16 kHz PCM16


async def start(session: AsyncSession, patient: Patient, doctor_id: uuid.UUID, *, source: str, device_id=None,
                language: str | None = None) -> tuple[Consult, bool]:
    """One active consult per patient and doctor: asking again returns it (so a double button press is harmless)."""
    existing = await session.scalar(select(Consult).where(
        Consult.patient_id == patient.id, Consult.doctor_user_id == doctor_id, Consult.status == "active"))
    if existing:
        return existing, False
    c = Consult(patient_id=patient.id, doctor_user_id=doctor_id, source=source, device_id=device_id, language=language)
    session.add(c)
    await session.flush()
    return c, True


async def announce_started(c: Consult, patient_name: str | None) -> None:
    await hub.publish(c.doctor_user_id, "consult_started", {
        "consult_id": str(c.id), "patient_id": str(c.patient_id), "name": patient_name, "source": c.source})


async def get_for_doctor(session: AsyncSession, consult_id: uuid.UUID, doctor_id: uuid.UUID) -> Consult:
    c = await session.get(Consult, consult_id)
    if c is None or c.doctor_user_id != doctor_id:
        raise NotFound("CONSULT_NOT_FOUND", "No such consult.")
    return c


def require_active(c: Consult) -> None:
    if c.status != "active":
        raise Conflict("CONSULT_ENDED", "This consult has ended.")


async def add_segment(session: AsyncSession, c: Consult, text: str, *, speaker: str, source: str, lang: str | None,
                      engine: str | None = None, voice: list[float] | None = None) -> TranscriptSegment:
    row = await session.scalar(select(Consult).where(Consult.id == c.id).with_for_update())
    by = "typed"
    if speaker == "unknown" and source == "audio":  # live clips carry no speaker, so guess from the words (see diarize.py)
        prev = await session.scalar(select(TranscriptSegment.speaker).where(TranscriptSegment.consult_id == c.id).order_by(TranscriptSegment.seq.desc()).limit(1))
        speaker, by = diarize.guess(text, prev), "guess"
    seg = TranscriptSegment(consult_id=c.id, seq=row.next_seq, speaker=speaker, text=text, source=source,
                            lang=lang or speech.guess_language(text), engine=engine, speaker_by=by, voice=voice)
    row.next_seq += 1
    session.add(seg)
    await session.flush()
    return seg


async def relabel_speakers(consult_id: uuid.UUID) -> int:
    """Re-decide who spoke each microphone line from the voices heard so far (diarize.assign). Lines labelled by hand are left alone.
    Returns how many lines changed. Never raises."""
    try:
        async with SessionLocal() as s:
            c = await s.get(Consult, consult_id)
            if c is None:
                return 0
            rows = (await s.scalars(select(TranscriptSegment).where(TranscriptSegment.consult_id == consult_id, TranscriptSegment.source == "audio")
                                    .order_by(TranscriptSegment.seq))).all()
            vp = await s.scalar(select(Voiceprint.embedding).where(Voiceprint.user_id == c.doctor_user_id))
            got = diarize.assign([{"seq": r.seq, "text": r.text, "emb": r.voice, "by": r.speaker_by} for r in rows], vp)
            changed = []
            for r in rows:
                new = got.get(r.seq)
                if new and (r.speaker, r.speaker_by) != new and r.speaker_by not in ("manual", "typed"):
                    r.speaker, r.speaker_by = new
                    changed.append(r)
            await s.commit()
        for r in changed:
            await publish_segment(c, r)
        if changed:
            await refresh_draft(consult_id)  # who said it decides what is an order
        return len(changed)
    except Exception:
        log.exception("relabel_speakers failed")
        return 0


async def publish_segment(c: Consult, seg: TranscriptSegment) -> None:
    await hub.publish(c.doctor_user_id, "transcript_segment", {
        "consult_id": str(c.id), "seq": seg.seq, "text": seg.text, "speaker": seg.speaker, "lang": seg.lang,
        "source": seg.source, "speaker_by": seg.speaker_by})


async def transcript_lines(session: AsyncSession, consult_id: uuid.UUID) -> tuple[list[dict], list[str]]:
    """The transcript for the note reader: each line in English (Hindi tables first, then the translator) with the original kept.
    Translations are saved on the line, so each line is translated once. Returns the lines and any notices for the screen."""
    rows = (await session.scalars(select(TranscriptSegment).where(TranscriptSegment.consult_id == consult_id)
                                  .order_by(TranscriptSegment.seq))).all()
    out, notices = [], set()
    for r in rows:
        en = r.text_en
        if en is None:
            en, how = await to_english(r.text, r.lang)
            if how == "unavailable":
                notices.add("translation_unavailable")  # not saved: it is tried again at the next refresh
            else:
                r.text_en = en
        out.append({"seq": r.seq, "speaker": r.speaker, "text": en, "orig": r.text, "lang": r.lang, "by": r.speaker_by})
    return out, sorted(notices)


# ---- audio ----
async def ingest_chunk(session: AsyncSession, c: Consult, seq: int, pcm: bytes) -> tuple[bool, int]:
    """Store one chunk. Returns (is_duplicate, waiting chunks). Re-sending a seq is safe."""
    res = await session.execute(pg_insert(ConsultAudio).values(consult_id=c.id, seq=seq, data=pcm)
                                .on_conflict_do_nothing(constraint="uq_audio_seq"))
    await session.commit()
    waiting = await session.scalar(select(func.count()).select_from(ConsultAudio).where(
        ConsultAudio.consult_id == c.id, ConsultAudio.claimed.is_(False)))
    return (res.rowcount or 0) == 0, waiting or 0


async def transcribe_window(consult_id: uuid.UUID, flush: bool = False) -> int:
    """Background job: turn waiting audio into text. Returns segments added. Never raises."""
    try:
        async with SessionLocal() as s:
            c = await s.get(Consult, consult_id)
            if c is None:
                return 0
            rows = (await s.scalars(select(ConsultAudio).where(
                ConsultAudio.consult_id == consult_id, ConsultAudio.claimed.is_(False))
                .order_by(ConsultAudio.seq).limit(WINDOW if not flush else 40).with_for_update(skip_locked=True))).all()
            if not rows or (len(rows) < WINDOW and not flush):
                return 0
            ids = [r.id for r in rows]
            pcm = b"".join(r.data for r in rows)
            await s.execute(update(ConsultAudio).where(ConsultAudio.id.in_(ids)).values(claimed=True))
            await s.commit()
            try:
                t = await speech.transcribe(pcm, c.language)
            except speech.SpeechError:
                await s.execute(update(ConsultAudio).where(ConsultAudio.id.in_(ids)).values(claimed=False))
                await s.commit()
                await hub.publish(c.doctor_user_id, "scribe_error", {"consult_id": str(c.id), "code": "STT_UNAVAILABLE"})
                return 0
            await s.execute(delete(ConsultAudio).where(ConsultAudio.id.in_(ids)))  # keep text, not audio
            added = 0
            if t.text and is_noise(t.text, c.language):
                log.info("dropped a noise line from the microphone for consult %s", consult_id)
                await s.commit()
            elif t.text:
                seg = await add_segment(s, c, t.text, speaker="unknown", source="audio", lang=t.language, engine=t.engine)
                await s.commit()
                await publish_segment(c, seg)
                added = 1
            else:
                await s.commit()
        if added:
            await refresh_draft(consult_id)
        return added
    except Exception:
        log.exception("transcribe_window failed")
        return 0


# ---- draft ----
_draft_locks: dict[uuid.UUID, asyncio.Lock] = {}  # one API process, so a process lock is enough


async def refresh_draft(consult_id: uuid.UUID, force: bool = False, final: bool = False) -> dict | None:
    """Rebuild the draft from the transcript unless the doctor edited or confirmed it. Never raises.
    Runs one at a time per consult and reads the transcript after taking its turn, so a slow model call cannot
    overwrite a newer draft with an older one."""
    try:
        async with _draft_locks.setdefault(consult_id, asyncio.Lock()), SessionLocal() as s:
            c = await s.get(Consult, consult_id)
            if c is None:
                return None
            d = await s.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == consult_id).with_for_update())
            if d is not None and d.status == "confirmed":
                return d.data
            lines, notices = await transcript_lines(s, consult_id)
            machine = await extract_segments(lines, model=final or force, notices=notices)
            data = merge(d.data if d is not None else None, machine, {x["seq"] for x in lines if x["text"].strip()})  # the doctor's edits and removals survive a refresh
            if d is None:
                d = ConsultDraft(consult_id=consult_id, data=data)
                s.add(d)
            else:
                d.data, d.version, d.updated_at = data, d.version + 1, utcnow()
            await s.commit()
            await hub.publish(c.doctor_user_id, "draft_updated", {"consult_id": str(c.id), "version": d.version})
            return data
    except Exception:
        log.exception("refresh_draft failed")
        return None


async def end(session: AsyncSession, c: Consult, final: bool = True) -> None:
    if c.status == "ended":
        return
    c.status, c.ended_at = "ended", utcnow()
    await session.commit()
    await transcribe_window(c.id, flush=True)
    await refresh_draft(c.id, final=final)
    await hub.publish(c.doctor_user_id, "consult_ended", {"consult_id": str(c.id)})


def validate_chunk(rate: int | None, fmt: str | None, body: bytes) -> None:
    if rate != 16000 or fmt != "pcm_s16le":
        raise AppError("AUDIO_INVALID", "Audio must be 16000 Hz pcm_s16le mono.", {"rate": 16000, "fmt": "pcm_s16le"})
    if not body or len(body) % 2:
        raise AppError("AUDIO_INVALID", "A chunk must be a whole number of 16 bit samples and not empty.")
    if len(body) > MAX_CHUNK:
        raise AppError("AUDIO_INVALID", "A chunk can be at most 3 seconds.", {"max_bytes": MAX_CHUNK})
