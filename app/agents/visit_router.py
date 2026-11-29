"""The doctor reviews the plain language visit summary, edits it and releases it to the patient. Draft until then."""
import uuid
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import visit
from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound
from app.db import get_session, utcnow
from app.messages import service as messages
from app.models import Prescription, PrescriptionItem, VisitSummary
from app.patients.access import authorize

router = APIRouter(prefix="/api/prescriptions", tags=["visit-summary"])
doctor = require_role("doctor")
Lang = Literal["en", "hi"]


class GenerateIn(BaseModel):
    language: Lang = "en"


class PatchIn(BaseModel):
    lines: list[str] = Field(min_length=1, max_length=40)

    @field_validator("lines")
    @classmethod
    def _clean(cls, v):
        v = [x.strip() for x in v]
        if any(len(x) < 2 or len(x) > 300 for x in v):
            raise ValueError("each line needs 2 to 300 characters")
        return v


def shape(v: VisitSummary, rx: Prescription) -> dict:
    c = v.content
    items = c.get("line_items") or [{"text_en": a, "text_local": b, "cite": None, "translated": False} for a, b in zip(c.get("lines", []), c.get("lines_local", []))]
    return {"id": v.id, "prescription_id": v.prescription_id, "number": c.get("number"), "language": v.language, "language_options": list(visit.LANGS),
            "status": "draft" if v.is_draft else "released", "edited": v.edited, "machine_translated": v.language != "en",
            "lines": [{"text": x["text_en"], "text_local": x["text_local"], "cite": x["cite"], "translated": x.get("translated", False)} for x in items],
            "released_at": v.released_at, "prescription_status": rx.status, "summary_status": v.status,
            "note": "Draft until you release it. Written only from the signed prescription. Hindi is machine made and not reviewed."}


async def _load(session: AsyncSession, principal: Principal, rx_id: str, scope: str):
    rx = await session.get(Prescription, parse_id(rx_id))
    if rx is None or rx.doctor_user_id != principal.user_id:
        raise NotFound("PRESCRIPTION_NOT_FOUND", "No such prescription.")
    await authorize(session, principal, str(rx.patient_id), scope, "visit_summary")
    v = await session.scalar(select(VisitSummary).where(VisitSummary.prescription_id == rx.id).with_for_update())
    return rx, v


async def _items(session, rx) -> list[PrescriptionItem]:
    return list((await session.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == rx.id).order_by(PrescriptionItem.position))).all())


@router.get("/{rx_id}/visit-summary")
async def get_summary(rx_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    rx, v = await _load(session, principal, rx_id, "read")
    await session.commit()
    if v is None:
        raise NotFound("VISIT_SUMMARY_NOT_FOUND", "No summary yet. Generate one from the signed prescription.")
    return ok(shape(v, rx))


@router.post("/{rx_id}/visit-summary/generate")
async def generate(rx_id: str, body: GenerateIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    rx, v = await _load(session, principal, rx_id, "write")
    if rx.status != "signed":
        await session.commit()
        raise Conflict("PRESCRIPTION_NOT_SIGNED", "Only a signed prescription can have a visit summary.")
    if v is not None and not v.is_draft:
        await session.commit()
        raise Conflict("SUMMARY_RELEASED", "This summary was already released to the patient.")
    content = await visit.build_content(rx, await _items(session, rx), body.language)
    if not content["lines"]:
        await session.commit()
        raise Conflict("SUMMARY_NO_CONTENT", "The signed prescription has nothing to summarise.")
    flags = [x["translated"] for x in content["line_items"]]
    if v is None:
        v = VisitSummary(patient_id=rx.patient_id, prescription_id=rx.id, language=body.language, is_draft=True, content=content)
        session.add(v)
    v.language, v.content, v.edited, v.status = body.language, content, False, "active"
    v.translated = body.language != "en" and all(flags)
    add_audit(session, "visit_summary.generate", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="visit_summary",
              resource_id=str(rx.id), patient_id=rx.patient_id, ip=principal.ip, details={"language": body.language})
    await session.commit()
    return ok(shape(v, rx))


@router.patch("/{rx_id}/visit-summary")
async def edit(rx_id: str, body: PatchIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    rx, v = await _load(session, principal, rx_id, "write")
    if v is None:
        await session.commit()
        raise NotFound("VISIT_SUMMARY_NOT_FOUND", "No summary yet.")
    if not v.is_draft:
        await session.commit()
        raise Conflict("SUMMARY_RELEASED", "This summary was already released to the patient.")
    old = v.content.get("line_items") or []
    new = [{"text_en": (old[i]["text_en"] if i < len(old) and old[i]["text_local"] == t else None), "text_local": t,
            "cite": old[i]["cite"] if i < len(old) and old[i]["text_local"] == t else {"type": "doctor_edit", "id": None, "field": None},
            "translated": old[i].get("translated", False) if i < len(old) and old[i]["text_local"] == t else False} for i, t in enumerate(body.lines)]
    v.content = {**v.content, "line_items": new, "lines_local": body.lines, "lines": [x["text_en"] or x["text_local"] for x in new]}
    v.edited = True
    add_audit(session, "visit_summary.edit", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="visit_summary",
              resource_id=str(rx.id), patient_id=rx.patient_id, ip=principal.ip, details={"lines": len(new)})
    await session.commit()
    return ok(shape(v, rx))


@router.post("/{rx_id}/visit-summary/release")
async def release(rx_id: str, body: GenerateIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    rx, v = await _load(session, principal, rx_id, "write")
    if v is None:
        await session.commit()
        raise NotFound("VISIT_SUMMARY_NOT_FOUND", "No summary yet. Generate one first.")
    if rx.status != "signed" or v.status != "active":
        await session.commit()
        raise Conflict("PRESCRIPTION_NOT_SIGNED", "A voided or unsigned prescription cannot be released.")
    if not v.is_draft:
        await session.commit()
        return ok(shape(v, rx))  # idempotent
    if body.language != v.language:
        if v.edited:
            await session.commit()
            raise Conflict("SUMMARY_EDITED", "You edited this summary in another language. Generate it again in the new language or release as it is.")
        v.content = await visit.build_content(rx, await _items(session, rx), body.language)
        v.language = body.language
        v.translated = body.language != "en" and all(x["translated"] for x in v.content["line_items"])
    v.is_draft, v.released_at, v.released_by = False, utcnow(), principal.user_id
    m = messages.new(rx.patient_id, principal.user_id, "Your visit summary", "Your doctor shared a plain language summary of your visit. Open Visit summaries in the app to read it.",
                     "note", consult_id=rx.consult_id)
    m.prescription_id = rx.id
    session.add(m)
    await session.flush()
    await messages.send(session, m, principal, "visit_summary.release")
    await session.commit()
    return ok(shape(v, rx))
