import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import utcnow
from app.models import (Allergy, Approval, ClinicSetting, Condition, Consult, LabResult, Medication, Patient, PatientBodyArea, PatientFlag,
                        ProcedureCheck, ProcedureOverride, User)
from app.procedures import catalogue
from app.procedures.rules import evaluate

APPROVAL_FINDING_KINDS = ("HOLD_DRUG", "ALLERGY_CONFLICT")


async def facts_for(session: AsyncSession, patient: Patient, consult: Consult) -> dict:
    al = (await session.scalars(select(Allergy).where(Allergy.patient_id == patient.id, Allergy.deleted_at.is_(None)))).all()
    co = (await session.scalars(select(Condition).where(Condition.patient_id == patient.id, Condition.deleted_at.is_(None)))).all()
    me = (await session.scalars(select(Medication).where(Medication.patient_id == patient.id, Medication.status == "active", Medication.deleted_at.is_(None)))).all()
    la = (await session.scalars(select(LabResult).where(LabResult.patient_id == patient.id, LabResult.status != "discarded"))).all()
    ba = (await session.scalars(select(PatientBodyArea).where(PatientBodyArea.patient_id == patient.id, PatientBodyArea.deleted_at.is_(None)))).all()
    plan = (consult.body_area or [{}])[0] if consult.body_area else {}
    return {
        "allergies": [{"id": str(a.id), "substance": a.substance, "reaction": a.reaction, "severity": a.severity} for a in al],
        "conditions": [{"id": str(c.id), "name": c.name, "status": c.status} for c in co],
        "medications": [{"id": str(m.id), "name": m.name, "generic_name": m.generic_name, "dose_text": m.dose_text} for m in me],
        "labs": [{"id": str(r.id), "analyte": r.analyte, "value": r.value, "unit": r.unit, "flag": r.flag, "status": r.status,
                  "measured_at": r.confirmed_at or r.created_at} for r in la],
        "body_areas": [{"id": str(b.id), "area": b.area, "side": b.side, "status": b.status} for b in ba],
        "planned_area": plan.get("area"), "planned_side": plan.get("side"),
    }


async def get_consult(session: AsyncSession, consult_id: str, user: User) -> Consult:
    try:
        cid = uuid.UUID(consult_id)
    except ValueError:
        raise ValidationError("INVALID_ID", "That consult id is not valid.")
    c = await session.get(Consult, cid)
    if c is None or c.doctor_user_id != user.id:
        raise NotFound("CONSULT_NOT_FOUND", "No such consult.")
    return c


async def second_review_on(session: AsyncSession) -> bool:
    row = await session.get(ClinicSetting, "procedure_second_review")
    return True if row is None else bool((row.value or {}).get("on", True))


async def resolved_keys(session: AsyncSession, consult_id: uuid.UUID) -> dict[str, dict]:
    """Reasons given earlier in this consult still count after a re-run, as long as the finding (and the record it points at) is the same."""
    ids = select(ProcedureCheck.id).where(ProcedureCheck.consult_id == consult_id)
    ov = (await session.scalars(select(ProcedureOverride).where(ProcedureOverride.check_id.in_(ids)).order_by(ProcedureOverride.created_at))).all()
    out = {}
    for o in ov:
        status = "recorded"
        if o.approval_id:
            a = await session.get(Approval, o.approval_id)
            status = a.status if a else "pending"
        out[o.finding_key] = {"reason": o.reason, "approval": status if o.approval_id else None, "resolved": status in ("recorded", "approved")}
    return out


async def run_check(session: AsyncSession, consult: Consult, patient: Patient, user: User, language: str) -> dict:
    if not consult.planned_procedure:
        raise ValidationError("PLAN_REQUIRED", "Set the planned procedure first.")
    proc = catalogue.BY_ID.get(consult.planned_procedure_id or "") or catalogue.match(consult.planned_procedure)
    if proc is None:
        raise ValidationError("PROCEDURE_UNKNOWN", "This procedure is not in the catalogue yet, so it cannot be checked. Pick one from the list.")
    return await run_check_for(session, consult, patient, user, language, proc)


async def run_check_for(session: AsyncSession, consult: Consult, patient: Patient, user: User, language: str, proc: dict) -> dict:
    res = evaluate(proc, await facts_for(session, patient, consult))
    chk = ProcedureCheck(consult_id=consult.id, patient_id=patient.id, procedure=proc["name"], procedure_id=proc["id"], findings=res["findings"],
                         coverage=res["coverage"], summary=res["summary"], engine=res["coverage"]["ruleset"]["engine"], created_by=user.id)
    session.add(chk)
    await session.flush()
    asked = 0
    open_q = {(q.finding_key, q.procedure) for q in (await session.scalars(select(PatientFlag).where(PatientFlag.patient_id == patient.id, PatientFlag.created_at > utcnow() - timedelta(hours=24)))).all()}
    for f in res["findings"]:
        if f["ask_patient"] and asked < 6 and (f["key"], proc["name"]) not in open_q:
            q = question_for(f, proc["name"])
            local = None
            if language != "en":  # machine translated, so the patient sees their own language. English stays as the fallback.
                try:
                    from app.providers import speech
                    local, done = await speech.translate(q, "en", language)
                    local = local if done else None
                except Exception:
                    local = None
            session.add(PatientFlag(check_id=chk.id, patient_id=patient.id, finding_key=f["key"], question=q, question_local=(local or None), language=language, procedure=proc["name"]))
            asked += 1
    add_audit(session, "procedure.check", "allow", actor_user_id=user.id, actor_role="doctor", resource_type="procedure_check", resource_id=str(chk.id),
              patient_id=patient.id, details={"procedure": proc["name"], "summary": res["summary"], "counts": res["counts"]})
    return await present(session, chk)


def question_for(f: dict, procedure: str) -> str:
    k = f["kind"]
    label = (f["sources"][0]["label"] if f["sources"] else "").strip()
    if k == "ALLERGY_CONFLICT":
        return f"Your record says you are allergic to {label}. Planned: {procedure}. Is this still true?"
    if k == "HOLD_DRUG":
        return f"Your record says you take {label}. Planned: {procedure}. Are you still taking it?"
    if k == "CONDITION_RISK":
        return f"Your record says: {label}. Planned: {procedure}. Is this right?"
    if k == "SITE_UNCLEAR":
        return f"Planned: {procedure}. Which side is the problem on?"
    if k == "DATA_MISSING":
        return f"Planned: {procedure}. Please check your allergies and medicines list in the app and tell us if anything is missing."
    return f"Planned: {procedure}. Please confirm this is correct: {f['title']}"


async def present(session: AsyncSession, chk: ProcedureCheck) -> dict:
    res = await resolved_keys(session, chk.consult_id)
    findings = [{**f, "override": res.get(f["key"])} for f in chk.findings]
    flags = (await session.scalars(select(PatientFlag).where(PatientFlag.check_id == chk.id))).all()
    answers = {f.finding_key: f.answer for f in flags if f.answer}
    for f in findings:
        f["patient_answer"] = answers.get(f["key"])
    open_stops = [f for f in findings if f["severity"] == "stop" and not (f["override"] and f["override"]["resolved"])]
    return {"id": chk.id, "consult_id": chk.consult_id, "procedure": chk.procedure, "summary": chk.summary, "findings": findings, "coverage": chk.coverage,
            "open_stops": len(open_stops), "can_proceed": not open_stops, "patient_asked": len(flags), "patient_answered": len(answers), "created_at": chk.created_at,
            "engine": chk.engine, "notice": "Decision support only. These rules are a starting set and have not been reviewed by a clinician."}


async def override(session: AsyncSession, chk: ProcedureCheck, finding_key: str, reason: str, user: User) -> dict:
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise ValidationError("OVERRIDE_REASON_REQUIRED", "Write a reason of at least 10 characters.")
    f = next((x for x in chk.findings if x["key"] == finding_key), None)
    if f is None:
        raise NotFound("FINDING_NOT_FOUND", "That finding is not part of this check.")
    if f["severity"] != "stop":
        raise ValidationError("OVERRIDE_NOT_NEEDED", "Only Stop findings need a reason.")
    if finding_key in await resolved_keys(session, chk.consult_id):
        raise Conflict("OVERRIDE_EXISTS", "A reason is already recorded for this finding.")
    ov = ProcedureOverride(check_id=chk.id, finding_key=finding_key, reason=reason[:400], user_id=user.id)
    session.add(ov)
    await session.flush()
    if f["kind"] in APPROVAL_FINDING_KINDS and await second_review_on(session):
        a = Approval(action="procedure.override", payload={"check_id": str(chk.id), "finding_key": finding_key, "rule_id": f["rule_id"], "reason": reason[:400]},
                     summary=f"Override {f['rule_id']} ({f['kind']}): {reason[:120]}", requested_by=user.id, expires_at=utcnow() + timedelta(hours=24))
        session.add(a)
        await session.flush()
        ov.approval_id = a.id
    add_audit(session, "procedure.override", "allow", actor_user_id=user.id, actor_role="doctor", resource_type="procedure_check", resource_id=str(chk.id),
              patient_id=chk.patient_id, details={"finding_key": finding_key, "rule_id": f["rule_id"], "reason": reason[:400], "second_review": bool(ov.approval_id)})
    return await present(session, chk)
