"""After a consult: save a de-identified case memory and draft a message to the patient from the signed prescription and care plan.
Runs in the background when a consult ends and again when its prescription is signed. Never raises. Everything it writes is a draft
or a private memory: nothing reaches the patient until the doctor edits and sends the message."""
import logging
import uuid
from datetime import date

from sqlalchemy import select

from app.audit.service import add_audit
from app.db import SessionLocal, utcnow
from app.kb.deid import deidentify
from app.kb.service import embed_one
from app.messages import service as msg
from app.models import CareItem, CaseMemory, Consult, ConsultDraft, Patient, PatientMessage, Prescription, PrescriptionItem, User
from app.patients.access import active_grant

log = logging.getLogger("niramaya.wrapup")
TIMES = {1: "once a day", 2: "twice a day", 3: "three times a day"}


def _med_line(name, dose, times, days) -> str:
    n = len(times or [])
    return " ".join(x for x in (name, dose or "", TIMES.get(n, f"{n} times a day") if n else "", f"for {days} days" if days else "") if x).strip()


def _band(p: Patient) -> str:
    if not p.date_of_birth:
        return "Patient of unknown age"
    t = date.today()
    age = t.year - p.date_of_birth.year - ((t.month, t.day) < (p.date_of_birth.month, p.date_of_birth.day))
    who = {"male": "man", "female": "woman"}.get((p.sex or "").lower(), "person")
    return f"A {who} in their {max(age // 10 * 10, 0)}s" if age >= 20 else f"A {'child' if age < 13 else 'teenager'}"


def build_summary(draft: dict, rx: Prescription | None, items: list[PrescriptionItem], clean) -> dict:
    """Structured fields only. A signed prescription wins over the machine draft. clean() de-identifies each string."""
    if rx is not None:
        meds = [_med_line(i.name, i.dose_text, i.times, i.duration_days) for i in items if i.action == "start"]
        diag, advice, fu = list(rx.diagnosis or []), list(rx.advice or []), rx.follow_up_days
    else:
        meds = [_med_line(m.get("name", ""), m.get("dose_text"), m.get("times"), m.get("duration_days")) for m in draft.get("medicines", []) if m.get("action", "start") == "start"]
        diag, advice, fu = list(draft.get("diagnosis", [])), list(draft.get("advice", [])), draft.get("follow_up_days")
    return {"problem": [clean(x) for x in draft.get("complaints", [])][:10], "diagnosis": [clean(x) for x in diag][:10], "medicines": [clean(x) for x in meds][:15],
            "advice": [clean(x) for x in advice][:10], "follow_up": f"after about {fu} days" if fu else None, "confirmed": rx is not None}


def render(summary: dict, lead: str) -> str:
    parts = [lead + "."]
    for k, label in (("problem", "Problem"), ("diagnosis", "Diagnosis"), ("medicines", "Medicines"), ("advice", "Advice")):
        if summary.get(k):
            parts.append(f"{label}: " + "; ".join(summary[k]) + ".")
    if summary.get("follow_up"):
        parts.append(f"Follow up {summary['follow_up']}.")
    parts.append("Written by the doctor and signed." if summary.get("confirmed") else "Machine draft, not yet signed.")
    return " ".join(parts)


def draft_text(first: str, rx: Prescription, items: list[PrescriptionItem], care: list[CareItem]) -> str:
    lines = [f"Hello {first}, here is a short summary of your visit."]
    meds = [_med_line(i.name, i.dose_text, i.times, i.duration_days) for i in items if i.action == "start"]
    if meds:
        lines += ["Your medicines:", *[f"- {m}" for m in meds]]
    advice = [c.text for c in care if c.kind == "advice"] or list(rx.advice or [])
    if advice:
        lines += ["What to do:", *[f"- {a}" for a in advice]]
    tests = [c.text for c in care if c.kind == "test"] or list(rx.tests or [])
    if tests:
        lines += ["Tests to get:", *[f"- {t}" for t in tests]]
    if rx.follow_up_days:
        lines.append(f"Please come back for a follow up in about {rx.follow_up_days} days.")
    lines.append("If you feel worse or have a problem, contact the clinic or call 112 in an emergency.")
    while len("\n".join(lines)) > 1000 and len(lines) > 3:
        lines.pop(-2)
    return "\n".join(lines)[:1000]


async def run(consult_id: uuid.UUID | None) -> None:
    if consult_id is None:
        return
    try:
        async with SessionLocal() as s:
            c = await s.get(Consult, consult_id)
            if c is None:
                return
            p = await s.get(Patient, c.patient_id)
            if p is None or await active_grant(s, c.patient_id, c.doctor_user_id, "read") is None:  # access ended: nothing is read or saved
                add_audit(s, "consult.wrapup", "deny", actor_user_id=c.doctor_user_id, actor_role="doctor", resource_type="consult", resource_id=str(c.id), patient_id=c.patient_id,
                          details={"reason": "CONSENT_REQUIRED", "agent_assisted": True})
                await s.commit()
                return
            pu, du = await s.get(User, p.user_id), await s.get(User, c.doctor_user_id)
            names = [pu.name if pu else None, du.name if du else None]
            d = await s.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == c.id))
            rx = await s.scalar(select(Prescription).where(Prescription.consult_id == c.id, Prescription.status == "signed").order_by(Prescription.signed_at.desc()).limit(1))
            items = list((await s.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == rx.id).order_by(PrescriptionItem.position))).all()) if rx else []
            clean = lambda x: deidentify(str(x), names, c.started_at)  # noqa: E731
            summary = build_summary(d.data if d else {}, rx, items, clean)
            saved = False
            if any(summary[k] for k in ("problem", "diagnosis", "medicines", "advice")):
                text = render(summary, _band(p))
                vec = await embed_one(text)
                row = await s.scalar(select(CaseMemory).where(CaseMemory.consult_id == c.id))
                if row is None:
                    row = CaseMemory(doctor_user_id=c.doctor_user_id, patient_id=p.id, consult_id=c.id, summary=summary, text=text, embedding=vec)
                    s.add(row)
                else:
                    row.summary, row.text, row.embedding, row.created_at = summary, text, vec, utcnow()
                saved = True
            drafted = False
            if rx is not None:
                care = list((await s.scalars(select(CareItem).where(CareItem.prescription_id == rx.id, CareItem.status != "voided"))).all())
                first = ((pu.name or "").split() or ["there"])[0]
                body = draft_text(first, rx, items, care)
                m = await s.scalar(select(PatientMessage).where(PatientMessage.consult_id == c.id, PatientMessage.agent_assisted.is_(True)))
                if m is None:
                    s.add(msg.new(p.id, c.doctor_user_id, "Your visit summary", body, "followup", agent_assisted=True, consult_id=c.id))
                    drafted = True
                elif m.status == "draft" and not m.edited:
                    m.body, drafted = body, True
            add_audit(s, "consult.wrapup", "allow", actor_user_id=c.doctor_user_id, actor_role="doctor", resource_type="consult", resource_id=str(c.id), patient_id=p.id,
                      details={"agent_assisted": True, "case_memory": saved, "draft_message": drafted, "signed": rx is not None})
            await s.commit()
    except Exception:
        log.exception("wrapup failed")
