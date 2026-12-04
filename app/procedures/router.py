import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal, current_principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import get_session, utcnow
from app.models import Patient, PatientBodyArea, PatientFlag, ProcedureCheck, User
from app.patients.access import authorize
from app.procedures import catalogue, service

router = APIRouter(prefix="/api", tags=["procedures"])
doctor = require_role("doctor")
AREAS = ["head", "eye", "ear", "nose", "mouth", "neck", "chest", "heart", "lung", "abdomen", "back", "spine", "pelvis", "shoulder", "arm", "elbow", "wrist", "hand",
         "hip", "thigh", "knee", "leg", "ankle", "foot", "skin", "other"]


class AreaIn(BaseModel):
    area: Literal[tuple(AREAS)]  # type: ignore[valid-type]
    side: Literal["left", "right", "both"] | None = None


class PlanIn(BaseModel):
    procedure: str = Field(min_length=2, max_length=160)
    procedure_id: str | None = None
    body_area: list[AreaIn] = Field(default=[], max_length=3)


class OverrideIn(BaseModel):
    finding_key: str = Field(min_length=3, max_length=80)
    reason: str = Field(min_length=1, max_length=400)


class FlagIn(BaseModel):
    answer: Literal["yes", "no", "not_sure"]


class BodyAreaIn(BaseModel):
    area: Literal[tuple(AREAS)]  # type: ignore[valid-type]
    side: Literal["left", "right", "both"] | None = None
    status: Literal["unwell", "operated", "implant"] = "unwell"
    note: str | None = Field(default=None, max_length=200)


def _proc(p: dict) -> dict:
    return {"id": p["id"], "name": p["name"], "category": p["category"], "aliases": p["aliases"], "laterality": p["laterality"], "bleeding_risk": p["bleeding"]}


@router.get("/procedures")
async def procedures(q: str = Query("", max_length=60), principal: Principal = Depends(current_principal)):
    return ok([_proc(p) for p in catalogue.search(q)], {"count": len(catalogue.PROCEDURES), "ruleset": catalogue.RULESET})


@router.put("/consults/{consult_id}/plan")
async def set_plan(consult_id: str, body: PlanIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c = await service.get_consult(session, consult_id, principal.user)
    proc = catalogue.BY_ID.get(body.procedure_id or "") or catalogue.match(body.procedure)
    c.planned_procedure = proc["name"] if proc else body.procedure.strip()
    c.planned_procedure_id = proc["id"] if proc else None
    c.body_area = [a.model_dump() for a in body.body_area]
    c.plan_confirmed = False
    add_audit(session, "procedure.plan", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="consult", resource_id=str(c.id), patient_id=c.patient_id,
              details={"procedure": c.planned_procedure, "in_catalogue": bool(proc)})
    await session.commit()
    return ok({"procedure": c.planned_procedure, "procedure_id": c.planned_procedure_id, "in_catalogue": bool(proc), "body_area": c.body_area, "confirmed": False})


@router.post("/consults/{consult_id}/plan/confirm")
async def confirm_plan(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c = await service.get_consult(session, consult_id, principal.user)
    if not c.planned_procedure:
        raise ValidationError("PLAN_REQUIRED", "Set the planned procedure first.")
    last = await session.scalar(select(ProcedureCheck).where(ProcedureCheck.consult_id == c.id).order_by(ProcedureCheck.created_at.desc()).limit(1))
    if last is None:
        raise Conflict("PROCEDURE_CHECK_REQUIRED", "Run the safety check before confirming the plan.")
    view = await service.present(session, last)
    if not view["can_proceed"]:
        raise Conflict("PLAN_NOT_CONFIRMED", f"{view['open_stops']} Stop finding(s) still need a reason.")
    c.plan_confirmed = True
    add_audit(session, "procedure.confirm", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="consult", resource_id=str(c.id), patient_id=c.patient_id,
              details={"check_id": str(last.id), "summary": last.summary})
    await session.commit()
    return ok({"confirmed": True, "check_id": last.id})


@router.post("/consults/{consult_id}/procedure-check")
async def run(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c = await service.get_consult(session, consult_id, principal.user)
    p = await authorize(session, principal, str(c.patient_id), "read", "procedure_check")
    u = await session.get(User, p.user_id)
    data = await service.run_check(session, c, p, principal.user, (u.preferred_language if u else "en") or "en")
    await session.commit()
    return ok(data)


@router.get("/consults/{consult_id}/procedure-check")
async def latest(consult_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c = await service.get_consult(session, consult_id, principal.user)
    await authorize(session, principal, str(c.patient_id), "read", "procedure_check")
    last = await session.scalar(select(ProcedureCheck).where(ProcedureCheck.consult_id == c.id).order_by(ProcedureCheck.created_at.desc()).limit(1))
    data = await service.present(session, last) if last else None
    await session.commit()
    return ok(data)


@router.post("/procedure-checks/{check_id}/override")
async def override(check_id: str, body: OverrideIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    try:
        cid = uuid.UUID(check_id)
    except ValueError:
        raise ValidationError("INVALID_ID", "That id is not valid.")
    chk = await session.get(ProcedureCheck, cid)
    if chk is None:
        raise NotFound("CHECK_NOT_FOUND", "No such check.")
    await authorize(session, principal, str(chk.patient_id), "write", "procedure_override")
    data = await service.override(session, chk, body.finding_key, body.reason, principal.user)
    await session.commit()
    return ok(data)


# ---- patient side ----
async def _me(session: AsyncSession, principal: Principal) -> Patient:
    return await authorize(session, principal, "me", "read", "procedure_flags")


@router.get("/patients/me/pending-flags")
async def pending(principal: Principal = Depends(require_role("patient")), session: AsyncSession = Depends(get_session)):
    p = await _me(session, principal)
    rows = (await session.scalars(select(PatientFlag).where(PatientFlag.patient_id == p.id, PatientFlag.answer.is_(None)).order_by(PatientFlag.created_at.desc()).limit(20))).all()
    await session.commit()
    return ok([{"id": r.id, "procedure": r.procedure, "question": r.question, "question_local": r.question_local, "language": r.language, "created_at": r.created_at} for r in rows],
              {"note": "Your doctor is checking your record before a procedure. Your answers help keep you safe. Decision support only."})


@router.post("/patients/me/flags/{flag_id}")
async def answer(flag_id: str, body: FlagIn, principal: Principal = Depends(require_role("patient")), session: AsyncSession = Depends(get_session)):
    p = await _me(session, principal)
    try:
        fid = uuid.UUID(flag_id)
    except ValueError:
        raise ValidationError("INVALID_ID", "That id is not valid.")
    f = await session.get(PatientFlag, fid)
    if f is None or f.patient_id != p.id:
        raise NotFound("FLAG_NOT_FOUND", "No such question.")
    f.answer, f.answered_at = body.answer, utcnow()
    add_audit(session, "procedure.flag_answer", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="patient_flag", resource_id=str(f.id), patient_id=p.id,
              details={"answer": body.answer, "finding_key": f.finding_key})
    await session.commit()
    return ok({"id": f.id, "answer": f.answer})


# ---- body areas on the chart ----
@router.get("/patients/{patient_id}/body-areas")
async def areas(patient_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "body_areas")
    rows = (await session.scalars(select(PatientBodyArea).where(PatientBodyArea.patient_id == p.id, PatientBodyArea.deleted_at.is_(None)).order_by(PatientBodyArea.noted_at.desc()))).all()
    await session.commit()
    return ok([{"id": r.id, "area": r.area, "side": r.side, "status": r.status, "note": r.note, "source": r.source, "confirmed": r.confirmed, "noted_at": r.noted_at} for r in rows])


@router.post("/patients/{patient_id}/body-areas")
async def add_area(patient_id: str, body: BodyAreaIn, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "body_areas")
    is_doc = principal.role == "doctor"
    r = PatientBodyArea(patient_id=p.id, area=body.area, side=body.side, status=body.status, note=body.note, source="doctor" if is_doc else "patient", confirmed=is_doc)
    session.add(r)
    await session.commit()
    return ok({"id": r.id, "area": r.area, "side": r.side, "status": r.status, "confirmed": r.confirmed})
