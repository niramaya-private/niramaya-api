"""What the receiving doctor reads: only the attached items, checked again at read time."""
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Document, LabResult, Patient, Prescription, PrescriptionItem, User
from app.referrals.models import Referral


def _age(p: Patient) -> int | None:
    d = p.date_of_birth
    if not d:
        return None
    t = date.today()
    return t.year - d.year - ((t.month, t.day) < (d.month, d.day))


async def build(session: AsyncSession, ref: Referral, patient: Patient, nm: dict) -> dict:
    u = await session.get(User, patient.user_id)
    labs, rxs, docs, summary = [], [], [], None
    for a in ref.attachments or []:
        t, label = a["type"], a["label"]
        if t == "summary":
            summary = {"lines": a.get("lines", []), "status": "confirmed"}
            continue
        oid = uuid.UUID(a["id"])
        if t == "lab":
            x = await session.get(LabResult, oid)
            if x is None or x.status != "confirmed" or x.patient_id != ref.patient_id:
                labs.append({"unavailable": True, "label": label})
            else:
                labs.append({"id": x.id, "analyte": x.analyte, "value": x.value, "unit": x.unit, "ref_low": x.ref_low, "ref_high": x.ref_high,
                             "flag": x.flag, "status": x.status, "confirmed_at": x.confirmed_at})
        elif t == "prescription":
            x = await session.get(Prescription, oid)
            if x is None or x.status != "signed" or x.patient_id != ref.patient_id:
                rxs.append({"unavailable": True, "label": label})
            else:
                items = (await session.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == x.id).order_by(PrescriptionItem.position))).all()
                rxs.append({"id": x.id, "number": x.number, "signed_at": x.signed_at, "diagnosis": x.diagnosis, "advice": x.advice, "tests": x.tests,
                            "follow_up_days": x.follow_up_days, "items": [{"name": i.name, "dose_text": i.dose_text, "times": i.times, "duration_days": i.duration_days,
                                                                            "action": i.action, "instructions": i.instructions} for i in items]})
        elif t == "document":
            x = await session.get(Document, oid)
            if x is None or x.deleted_at is not None or x.patient_id != ref.patient_id:
                docs.append({"unavailable": True, "label": label})
            else:
                docs.append({"id": x.id, "filename": x.filename, "mime": x.mime, "size": x.size, "file_path": f"/api/referrals/{ref.id}/documents/{x.id}/file"})
    return {"referral_id": ref.id, "status": ref.status, "urgency": ref.urgency, "reason": ref.reason, "note": ref.note, "note_status": "confirmed",
            "from_doctor": {"id": ref.from_doctor_id, "name": nm.get(ref.from_doctor_id)}, "grant_expires_at": ref.grant_expires_at,
            "patient": {"id": patient.id, "name": u.name if u else None, "age": _age(patient), "sex": patient.sex},
            "labs": labs, "prescriptions": rxs, "documents": docs, "summary": summary}
