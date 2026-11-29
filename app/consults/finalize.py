"""Confirm and send, in one step. Ends the consult if it is still running, confirms the notes (Draft to Confirmed), makes and signs the
prescription, stores the PDF, and puts a message with the PDF attached in the patient's in app inbox. The doctor's own click is the
confirmation. Nothing leaves the app: no email, no Telegram, no push. Everything is one transaction, so a failure leaves nothing half done."""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import graph_sync
from app.agents import visit as visit_agent
from app.audit.service import add_audit
from app.careplan import service as careplan
from app.consults import risk, service, wrapup
from app.consults.draftmerge import review
from app.core.deps import Principal
from app.core.errors import AppError, Conflict
from app.db import utcnow
from app.messages import service as msg
from app.models import CareItem, Consult, ConsultDraft, Patient, PatientMessage, Prescription, ProcedureCheck, User
from app.prescriptions import service as rx_service
from app.procedures import catalogue, service as proc_service
from app.realtime.hub import hub

CONTENT = ("complaints", "history", "examination", "diagnosis", "medicines", "advice", "tests", "procedures")


def has_content(data: dict) -> bool:
    return any(data.get(k) for k in CONTENT)


def notes_text(first: str, data: dict) -> str:
    lines = [f"Hello {first}, here is a short summary of your visit."]
    for label, key in (("Diagnosis", "diagnosis"), ("What to do", "advice"), ("Tests to get", "tests")):
        if data.get(key):
            lines += [f"{label}:", *[f"- {x}" for x in data[key]]]
    if data.get("follow_up_days"):
        lines.append(f"Please come back for a follow up in about {data['follow_up_days']} days.")
    lines.append("If you feel worse or have a problem, contact the clinic or call 112 in an emergency.")
    return "\n".join(lines)[:1000]


async def _result(session: AsyncSession, c: Consult, d: ConsultDraft, rx: Prescription | None, m: PatientMessage | None, doctor_name: str | None) -> dict:
    from app.consults.router import consult_dict, draft_dict
    items = []
    if rx is not None:
        rx, items = await rx_service.load(session, rx.id)
    return {"sent": m is not None and m.status in ("sent", "read"), "consult": consult_dict(c), "draft": draft_dict(d),
            "prescription": rx_service.as_dict(rx, items) if rx else None, "pdf_path": f"/api/prescriptions/{rx.id}/pdf" if rx else None,
            "message": msg.as_dict(m, doctor_name) if m else None}


async def _gate(session: AsyncSession, c: Consult, patient: Patient, user: User, d: ConsultDraft, reasons: dict[str, str]) -> None:
    """Apply the reasons just given, check every procedure the conversation named, and hold the send while a flag still needs a reason
    (a Stop with no reason, or an override waiting for the second review)."""
    gaps = []
    for i, m in enumerate(d.data.get("medicines") or []):  # one rule for the screen and the send: draftmerge.review
        miss = [w for w in review(m) if w != "unknown drug"]
        if miss:
            gaps.append({"drug": m.get("name") or "?", "index": i, "missing": miss,
                         "message": f"{(m.get('name') or 'Medicine').capitalize()}: {' and '.join('how often' if w == 'frequency' else w for w in miss)} {'is' if len(miss) == 1 else 'are'} missing."})
    if gaps:
        raise AppError("PRESCRIPTION_INCOMPLETE", "; ".join(g["message"] for g in gaps), gaps, status=422)
    for key, reason in (reasons or {}).items():
        await risk.override(session, c, patient, user, key, reason)
    for p in d.data.get("procedures") or []:
        entry = catalogue.BY_ID.get(p.get("procedure_id") or "")
        if entry is not None and await session.scalar(select(ProcedureCheck.id).where(ProcedureCheck.consult_id == c.id, ProcedureCheck.procedure_id == entry["id"]).limit(1)) is None:
            u = await session.get(User, patient.user_id)
            await proc_service.run_check_for(session, c, patient, user, (u.preferred_language if u else "en") or "en", entry)
    report = await risk.assess(session, c, patient)
    if report["open"]:
        titles = {f["key"]: f for f in report["flags"]}
        await session.commit()  # keeps the reasons that were just given
        raise Conflict("FLAGS_UNRESOLVED", "Some flags still need a written reason before this can be sent.",
                       [{"key": k, "title": titles[k]["title"], "severity": titles[k]["severity"], "waiting_review": k in report["waiting_review"]} for k in report["open"]])


async def run(session: AsyncSession, principal: Principal, c: Consult, patient: Patient, reasons: dict[str, str], bg) -> dict:
    user = principal.user
    doctor_name = user.name if user else None
    existing = await session.scalar(select(Prescription).where(Prescription.consult_id == c.id, Prescription.status == "signed").order_by(Prescription.signed_at.desc()).limit(1))
    done = await session.scalar(select(PatientMessage).where(PatientMessage.consult_id == c.id, PatientMessage.status.in_(["sent", "read"]), PatientMessage.agent_assisted.is_(True)))
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id))
    if d is not None and d.status == "confirmed" and (done is not None):
        return {**await _result(session, c, d, existing, done, doctor_name), "created": False}

    if d is None or not has_content(d.data):
        raise AppError("NOTHING_TO_CONFIRM", "There is nothing to confirm yet. Nothing in the conversation was understood as notes or medicines.", status=422)
    await _gate(session, c, patient, user, d, reasons)  # a held send never ends the recording
    if c.status == "active":  # the doctor confirms what is on screen, so the model is not asked again here
        await session.commit()
        await service.end(session, c, final=False)
        await session.refresh(c)
        d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id))
        await session.refresh(d)
        await _gate(session, c, patient, user, d, {})
    first_proc = next((catalogue.BY_ID[p["procedure_id"]] for p in d.data.get("procedures") or [] if p.get("procedure_id") in catalogue.BY_ID), None)
    if first_proc:
        c.planned_procedure, c.planned_procedure_id, c.plan_confirmed = first_proc["name"], first_proc["id"], True

    rx = await rx_service.sync_from_consult_draft(session, c, patient, principal.user_id, d.data)
    items = []
    if rx is not None:
        rx, items = await rx_service.load(session, rx.id, lock=True)
        if rx.status == "draft":
            try:
                result = await rx_service.sign(session, rx, items, d.data.get("acks") or {})
            except AppError:
                await session.rollback()
                raise
            await careplan.create_items(session, rx)
            add_audit(session, "prescription.sign", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="prescription", resource_id=str(rx.id),
                      patient_id=patient.id, ip=principal.ip, details={"number": rx.number, "alerts": len(result["alerts"]), "acknowledged": len(rx.acknowledgements or {}), "via": "consult.finalize"})

    d.status, d.confirmed_by_user_id, d.confirmed_at = "confirmed", principal.user_id, utcnow()
    add_audit(session, "consult.draft_confirm", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="consult", resource_id=str(c.id), patient_id=patient.id, ip=principal.ip)

    pu = await session.get(User, patient.user_id)
    first = ((pu.name or "").split() or ["there"])[0]
    if rx is not None:
        care = list((await session.scalars(select(CareItem).where(CareItem.prescription_id == rx.id, CareItem.status != "voided"))).all())
        body, title = wrapup.draft_text(first, rx, items, care), "Your prescription and visit summary"
        if len(body) < 960:
            body += "\nYour prescription PDF is attached."
    else:
        body, title = notes_text(first, d.data), "Your visit summary"
    m = await session.scalar(select(PatientMessage).where(PatientMessage.consult_id == c.id, PatientMessage.agent_assisted.is_(True)))
    if m is None:
        m = msg.new(patient.id, principal.user_id, title, body, "followup", agent_assisted=True, consult_id=c.id)
        session.add(m)
    else:
        m.title, m.body = title[:120], body[:1000]
    m.prescription_id = rx.id if rx is not None else None
    await session.flush()
    await msg.send(session, m, principal)
    add_audit(session, "consult.finalize", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="consult", resource_id=str(c.id), patient_id=patient.id, ip=principal.ip,
              details={"prescription": rx.number if rx else None, "medicines": len(items), "procedures": len(d.data.get("procedures") or []), "message_id": str(m.id)})
    await session.commit()
    bg.add_task(graph_sync.sync_patient, patient.id)
    if rx is not None:
        bg.add_task(visit_agent.create_for, rx.id)
        await hub.publish(principal.user_id, "prescription_signed", {"prescription_id": str(rx.id), "number": rx.number, "patient_id": str(patient.id)})
    bg.add_task(wrapup.run, c.id)
    return {**await _result(session, c, d, rx, m, doctor_name), "created": True}

