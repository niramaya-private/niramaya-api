import uuid
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.config import LANGUAGES
from app.consults import draftmerge, finalize, live_audio, risk, service, voice_router, wrapup
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound
from app.db import get_session, utcnow
from app.messages import service as messages_service
from app.models import CaseMemory, Consult, ConsultDraft, Patient, PatientMessage, TranscriptSegment, User
from app.patients.access import authorize

router = APIRouter(prefix="/api/consults", tags=["consults"])
router.include_router(voice_router.router)
doctor = require_role("doctor")
FOOD = Literal["after_food", "before_food", "with_food", "empty_stomach"]


class StartIn(BaseModel):
    patient_id: str
    language: str | None = None

    @field_validator("language")
    @classmethod
    def _l(cls, v):
        if v is not None and v not in LANGUAGES:
            raise ValueError(f"must be one of {', '.join(LANGUAGES)}")
        return v


class SegmentIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    speaker: Literal["doctor", "patient", "unknown"] = "doctor"
    lang: str | None = None

    @field_validator("text")
    @classmethod
    def _t(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("text cannot be blank")
        return v


class MedDraft(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    generic: str | None = Field(default=None, max_length=120)
    dose_text: str | None = Field(default=None, max_length=60)
    times: list[str] = Field(default=[], max_length=6)
    duration_days: int | None = Field(default=None, ge=1, le=365)
    food: FOOD | None = None
    action: Literal["start", "stop"] = "start"
    matched: bool = True
    needs_review: list[str] = []
    source_text: str | None = None
    route: str | None = Field(default=None, max_length=30)
    instructions: str | None = Field(default=None, max_length=300)
    source_seqs: list[int] = Field(default=[], max_length=40)
    prn: bool = False        # frequency "as needed"
    ongoing: bool = False    # duration "ongoing"


class ProcDraft(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    procedure_id: str | None = Field(default=None, max_length=40)
    matched: bool = False


class SpeakerIn(BaseModel):
    speaker: Literal["doctor", "patient", "unknown"]


class FinalizeIn(BaseModel):
    reasons: dict[str, str] = Field(default={}, max_length=40)


class ReasonIn(BaseModel):
    key: str = Field(min_length=3, max_length=200)
    reason: str = Field(min_length=1, max_length=400)


class DraftIn(BaseModel):
    touched: list[str] | None = Field(default=None, max_length=300, description="items the editor changed since its last sync (section:key); only these are taken from the body")
    complaints: list[str] = Field(default=[], max_length=30)
    history: list[str] = Field(default=[], max_length=30)
    examination: list[str] = Field(default=[], max_length=30)
    procedures: list[ProcDraft] = Field(default=[], max_length=10)
    diagnosis: list[str] = Field(default=[], max_length=20)
    medicines: list[MedDraft] = Field(default=[], max_length=30)
    advice: list[str] = Field(default=[], max_length=30)
    tests: list[str] = Field(default=[], max_length=20)
    follow_up_days: int | None = Field(default=None, ge=1, le=365)


def consult_dict(c: Consult) -> dict:
    return {"id": c.id, "patient_id": c.patient_id, "status": c.status, "source": c.source, "language": c.language,
            "started_at": c.started_at, "ended_at": c.ended_at}


def draft_dict(d: ConsultDraft | None) -> dict | None:
    return None if d is None else {"status": d.status, "version": d.version, "edited": d.edited, "data": d.data,
                                    "updated_at": d.updated_at, "confirmed_at": d.confirmed_at}


async def _mine(session: AsyncSession, principal: Principal, consult_id: str, scope: str) -> tuple[Consult, Patient]:
    c = await service.get_for_doctor(session, parse_id(consult_id), principal.user_id)
    patient = await authorize(session, principal, str(c.patient_id), scope, "consult")
    return c, patient


@router.post("", status_code=201)
async def start(body: StartIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    patient = await authorize(session, principal, body.patient_id, "write", "consult")
    c, created = await service.start(session, patient, principal.user_id, source="browser", language=body.language)
    await session.commit()
    if created:
        await service.announce_started(c, (await session.get(User, patient.user_id)).name)
    return ok({**consult_dict(c), "created": created})


@router.get("")
async def list_mine(status: str | None = Query(None, pattern="^(active|ended)$"), limit: int = Query(30, ge=1, le=100),
                    principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    q = select(Consult, User).join(Patient, Patient.id == Consult.patient_id).join(User, User.id == Patient.user_id) \
        .where(Consult.doctor_user_id == principal.user_id).order_by(Consult.started_at.desc()).limit(limit)
    if status:
        q = q.where(Consult.status == status)
    rows = (await session.execute(q)).all()
    return ok([{**consult_dict(c), "patient_name": u.name} for c, u in rows])


@router.get("/{consult_id}")
async def get_one(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c, patient = await _mine(session, principal, consult_id, "read")
    segs = (await session.scalars(select(TranscriptSegment).where(TranscriptSegment.consult_id == c.id)
                                  .order_by(TranscriptSegment.seq))).all()
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id))
    await session.commit()
    pu = await session.get(User, patient.user_id)
    return ok({**consult_dict(c), "patient_name": pu.name if pu else None, "avatar_seed": patient.avatar_seed,
               "age": risk._age(patient.date_of_birth), "sex": patient.sex,
               "segments": [{"seq": s.seq, "speaker": s.speaker, "text": s.text, "lang": s.lang, "source": s.source, "speaker_by": s.speaker_by} for s in segs],
               "draft": draft_dict(d)})


@router.post("/{consult_id}/segments", status_code=201)
async def add_line(consult_id: str, body: SegmentIn, bg: BackgroundTasks, principal: Principal = Depends(doctor),
                   session: AsyncSession = Depends(get_session)):
    c, _ = await _mine(session, principal, consult_id, "write")
    service.require_active(c)
    seg = await service.add_segment(session, c, body.text, speaker=body.speaker, source="typed", lang=body.lang)
    await session.commit()
    await service.publish_segment(c, seg)
    bg.add_task(service.refresh_draft, c.id)
    return ok({"seq": seg.seq, "lang": seg.lang})


@router.post("/{consult_id}/audio", status_code=202)
async def audio(consult_id: str, request: Request, bg: BackgroundTasks, seq: int = Query(..., ge=0, le=1_000_000),
                rate: int | None = Query(None), fmt: str | None = Query(None), lang: str | None = Query(None, max_length=8),
                principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c, _ = await _mine(session, principal, consult_id, "record")
    service.require_active(c)
    body = await request.body()
    if rate is None and fmt is None:  # a browser clip (webm, ogg or wav): converted with ffmpeg and transcribed on its own
        live_audio.validate(body)
        fresh = live_audio.register(c.id, seq)
        if fresh:
            bg.add_task(live_audio.process, c.id, seq, body, lang if lang in LANGUAGES else None)
        return ok({"duplicate": not fresh, "waiting": 0, "queued": fresh, "format": live_audio.sniff(body)})
    service.validate_chunk(rate, fmt, body)
    dup, waiting = await service.ingest_chunk(session, c, seq, body)
    if waiting >= service.WINDOW:
        bg.add_task(service.transcribe_window, c.id)
    return ok({"duplicate": dup, "waiting": waiting})


@router.post("/{consult_id}/end")
async def end(consult_id: str, bg: BackgroundTasks, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c, _ = await _mine(session, principal, consult_id, "write")
    await service.end(session, c)
    bg.add_task(wrapup.run, c.id)
    return ok(consult_dict(c))


@router.get("/{consult_id}/wrapup")
async def get_wrapup(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """What the background wrap-up produced: the de-identified case memory and a draft message the doctor can edit and send."""
    c, _ = await _mine(session, principal, consult_id, "read")
    case = await session.scalar(select(CaseMemory).where(CaseMemory.consult_id == c.id, CaseMemory.doctor_user_id == principal.user_id))
    m = await session.scalar(select(PatientMessage).where(PatientMessage.consult_id == c.id, PatientMessage.agent_assisted.is_(True), PatientMessage.doctor_user_id == principal.user_id))
    await session.commit()
    return ok({"case_memory_saved": case is not None, "case_memory_id": case.id if case else None, "summary": case.summary if case else None,
               "draft_message": messages_service.as_dict(m) if m else None, "status": "ended" if c.status == "ended" else "active"},
              {"note": "The case memory is de-identified and only you can recall it. The message is a draft until you send it. Machine output is a draft."})


@router.patch("/{consult_id}/draft")
async def edit_draft(consult_id: str, body: DraftIn, principal: Principal = Depends(doctor),
                     session: AsyncSession = Depends(get_session)):
    c, _ = await _mine(session, principal, consult_id, "write")
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id).with_for_update())
    if d is None:
        d = ConsultDraft(consult_id=c.id, data={}, version=0)
        session.add(d)
    if d.status == "confirmed":
        raise Conflict("DRAFT_CONFIRMED", "This draft is confirmed and can no longer be edited.")
    d.data = draftmerge.after_edit(d.data, body.model_dump(mode="json", exclude={"touched"}), body.touched)
    d.edited, d.version, d.updated_at = True, d.version + 1, utcnow()
    await session.commit()
    return ok(draft_dict(d))


@router.post("/{consult_id}/draft/extract")
async def re_extract(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c, _ = await _mine(session, principal, consult_id, "write")
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id))
    if d is not None and d.status == "confirmed":
        raise Conflict("DRAFT_CONFIRMED", "This draft is confirmed and can no longer be changed.")
    await session.commit()
    await service.refresh_draft(c.id, force=True)
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id))
    await session.refresh(d)
    return ok(draft_dict(d))


@router.post("/{consult_id}/draft/confirm")
async def confirm(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c, patient = await _mine(session, principal, consult_id, "write")
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id).with_for_update())
    if d is None:
        raise NotFound("DRAFT_NOT_FOUND", "There is no draft yet. Add transcript lines or edit the draft first.")
    if d.status == "confirmed":
        raise Conflict("DRAFT_CONFIRMED", "This draft is already confirmed.")
    d.status, d.confirmed_by_user_id, d.confirmed_at = "confirmed", principal.user_id, utcnow()
    add_audit(session, "consult.draft_confirm", "allow", actor_user_id=principal.user_id, actor_role="doctor",
              resource_type="consult", resource_id=str(c.id), patient_id=patient.id, ip=principal.ip)
    await session.commit()
    return ok(draft_dict(d))


class ProcessIn(BaseModel):
    model: bool = True   # false reads with the rules only (no language model call)


@router.post("/{consult_id}/process")
async def process(consult_id: str, body: ProcessIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """Read the conversation so far into notes and a prescription draft now. Waits for clips still being transcribed, then asks the
    model once (when there is one) and falls back to the rules. Called on Pause, Tick, End and every 20 seconds while recording."""
    c, _ = await _mine(session, principal, consult_id, "write")
    await session.commit()
    idle = await live_audio.wait_idle(c.id)
    await service.refresh_draft(c.id, force=body.model)
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id))
    if d is not None:
        await session.refresh(d)
    return ok({"draft": draft_dict(d), "waited_for_audio": idle})


@router.get("/{consult_id}/risk")
async def get_risk(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """History at a glance and every flag for this consult, from the record and the draft. Deterministic rules, no model."""
    c, patient = await _mine(session, principal, consult_id, "read")
    out = await risk.assess(session, c, patient)
    await session.commit()
    return ok(out)


@router.post("/{consult_id}/risk/override")
async def risk_override(consult_id: str, body: ReasonIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c, patient = await _mine(session, principal, consult_id, "write")
    await risk.override(session, c, patient, principal.user, body.key, body.reason)
    out = await risk.assess(session, c, patient)
    await session.commit()
    return ok(out)


@router.patch("/{consult_id}/segments/{seq}")
async def flip_speaker(consult_id: str, seq: int, body: SpeakerIn, bg: BackgroundTasks, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """The doctor says who spoke a line. It is never guessed again, and the notes are re-read without the patient's words as orders."""
    c, patient = await _mine(session, principal, consult_id, "write")
    seg = await session.scalar(select(TranscriptSegment).where(TranscriptSegment.consult_id == c.id, TranscriptSegment.seq == seq))
    if seg is None:
        raise NotFound("SEGMENT_NOT_FOUND", "No such line.")
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id))
    if d is not None and d.status == "confirmed":
        raise Conflict("DRAFT_CONFIRMED", "The notes are confirmed, so the transcript can no longer change.")
    seg.speaker, seg.speaker_by = body.speaker, "manual"
    add_audit(session, "consult.speaker_set", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="consult", resource_id=str(c.id), patient_id=patient.id,
              ip=principal.ip, details={"seq": seq, "speaker": body.speaker})
    await session.commit()
    await service.publish_segment(c, seg)
    bg.add_task(service.refresh_draft, c.id)
    return ok({"seq": seg.seq, "speaker": seg.speaker, "speaker_by": seg.speaker_by})


@router.post("/{consult_id}/finalize")
async def finalize_consult(consult_id: str, body: FinalizeIn, bg: BackgroundTasks, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """Confirm and send: notes Draft to Confirmed, prescription signed with its PDF, message with the PDF in the patient's inbox."""
    c, patient = await _mine(session, principal, consult_id, "write")
    return ok(await finalize.run(session, principal, c, patient, body.reasons, bg))
