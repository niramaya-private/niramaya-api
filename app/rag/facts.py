"""Confirmed facts about a patient, written as plain sentences. Machine drafts are never included."""
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (Allergy, Appointment, Condition, ConsultDraft, Consult, LabResult, Medication, Patient, Prescription,
                        PrescriptionItem, User, Vital)

TZ = ZoneInfo("Asia/Kolkata")


@dataclass
class Fact:
    source_type: str
    source_id: str
    text: str


def _d(dt) -> str:
    return dt.astimezone(TZ).strftime("%d %b %Y") if isinstance(dt, datetime) else str(dt)


async def build(session: AsyncSession, patient: Patient) -> list[Fact]:
    f: list[Fact] = []
    user = await session.get(User, patient.user_id)
    bits = [x for x in (f"{patient.sex}" if patient.sex else None, f"blood group {patient.blood_group}" if patient.blood_group else None,
                        f"born {patient.date_of_birth.isoformat()}" if patient.date_of_birth else None) if x]
    f.append(Fact("profile", str(patient.id), f"Patient {user.name or 'unnamed'}" + (": " + ", ".join(bits) if bits else "") + "."))
    for a in (await session.scalars(select(Allergy).where(Allergy.patient_id == patient.id, Allergy.deleted_at.is_(None)))).all():
        f.append(Fact("allergy", str(a.id), f"Allergy: {a.substance}" + (f", reaction {a.reaction}" if a.reaction else "") + (f", severity {a.severity}" if a.severity else "") + "."))
    for c in (await session.scalars(select(Condition).where(Condition.patient_id == patient.id, Condition.deleted_at.is_(None)))).all():
        f.append(Fact("condition", str(c.id), f"Condition: {c.name} ({c.status})" + (f", since {c.since.isoformat()}" if c.since else "") + "."))
    for m in (await session.scalars(select(Medication).where(Medication.patient_id == patient.id, Medication.deleted_at.is_(None)))).all():
        state = "is taking" if m.status == "active" else "stopped taking"
        f.append(Fact("medicine", str(m.id), f"Medicine: the patient {state} {m.name} {m.dose_text}, {'once' if len(m.times) == 1 else str(len(m.times)) + ' times'} a day at {', '.join(m.times)}"
                      + (f" until {m.end_date.isoformat()}" if m.end_date else "") + (f". {m.instructions}" if m.instructions else "") + "."))
    for lab in (await session.scalars(select(LabResult).where(LabResult.patient_id == patient.id, LabResult.status == "confirmed"))).all():
        rng = f" (reference {lab.ref_low if lab.ref_low is not None else '?'} to {lab.ref_high if lab.ref_high is not None else '?'})" if (lab.ref_low is not None or lab.ref_high is not None) else ""
        f.append(Fact("lab", str(lab.id), f"Lab result confirmed by a doctor: {lab.analyte} {lab.value:g} {lab.unit or ''}{rng}, flagged {lab.flag}, on {_d(lab.confirmed_at or lab.created_at)}.".replace("  ", " ")))
    for rx in (await session.scalars(select(Prescription).where(Prescription.patient_id == patient.id, Prescription.status == "signed"))).all():
        items = (await session.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == rx.id))).all()
        doc = await session.get(User, rx.doctor_user_id)
        start = "; ".join(f"{i.name} {i.dose_text or ''}, {'once' if len(i.times) == 1 else str(len(i.times)) + ' times'} a day" + (f" for {i.duration_days} days" if i.duration_days else "") for i in items if i.action == "start")
        stop = ", ".join(i.name for i in items if i.action == "stop")
        f.append(Fact("prescription", str(rx.id), f"Prescription {rx.number} signed on {_d(rx.signed_at)} by {doc.name}: {start or 'no new medicines'}."
                      + (f" Stop: {stop}." if stop else "") + (f" Diagnosis: {', '.join(rx.diagnosis)}." if rx.diagnosis else "")
                      + (f" Advice: {' '.join(rx.advice)}" if rx.advice else "") + (f" Follow up in {rx.follow_up_days} days." if rx.follow_up_days else "")))
    for c, d in (await session.execute(select(Consult, ConsultDraft).join(ConsultDraft, ConsultDraft.consult_id == Consult.id)
                                       .where(Consult.patient_id == patient.id, ConsultDraft.status == "confirmed"))).all():
        data = d.data
        f.append(Fact("consult", str(c.id), f"Consult on {_d(c.started_at)}: complaints {', '.join(data.get('complaints', [])) or 'none noted'}; "
                      f"diagnosis {', '.join(data.get('diagnosis', [])) or 'none noted'}."))
    seen = set()
    for v in (await session.scalars(select(Vital).where(Vital.patient_id == patient.id).order_by(Vital.measured_at.desc()).limit(300))).all():
        if v.type in seen:
            continue
        seen.add(v.type)
        val = f"{v.value:g}/{v.value2:g}" if v.value2 is not None else f"{v.value:g}"
        f.append(Fact("vital", v.type, f"Latest {v.type.replace('_', ' ')} reading: {val} {v.unit} on {_d(v.measured_at)}."))
    for a, doc in (await session.execute(select(Appointment, User).join(User, User.id == Appointment.doctor_user_id)
                                         .where(Appointment.patient_id == patient.id, Appointment.status.in_(["booked", "checked_in"])))).all():
        f.append(Fact("appointment", str(a.id), f"Appointment with {doc.name} on {_d(a.starts_at)} at {a.starts_at.astimezone(TZ).strftime('%H:%M')}, status {a.status.replace('_', ' ')}."))
    return f
