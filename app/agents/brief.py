"""The pre-visit brief: what changed since the last time, counted and quoted from the record, every line with its source.
No model writes it, so it cannot invent anything. It is a summary of the record, not advice."""
import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clinical.steps import daily_steps
from app.clinical.vitals import flag
from app.db import utcnow
from app.models import (Allergy, CareItem, Condition, DoseEvent, LabResult, Medication, Patient, Prescription, PrescriptionItem, User, Vital)

WINDOW_DAYS = 14


def _cite(kind: str, id_) -> dict:
    return {"type": kind, "id": str(id_)}


async def build(session: AsyncSession, patient: Patient) -> dict:
    now = utcnow()
    since = now - timedelta(days=WINDOW_DAYS)
    user = await session.get(User, patient.user_id)
    out: dict = {"engine": "rules", "generated_at": now, "window_days": WINDOW_DAYS,
                 "note": "A summary of the record with its sources. It is not advice and nothing here is a diagnosis."}
    age = None
    if patient.date_of_birth:
        t = date.today()
        age = t.year - patient.date_of_birth.year - ((t.month, t.day) < (patient.date_of_birth.month, patient.date_of_birth.day))
    out["patient"] = {"name": user.name if user else None, "age": age, "sex": patient.sex, "blood_group": patient.blood_group,
                      "language": user.preferred_language if user else "en", "cite": _cite("patient", patient.id)}

    out["allergies"] = [{"text": f"{a.substance}" + (f", {a.reaction}" if a.reaction else "") + (f" ({a.severity})" if a.severity else ""), "severe": a.severity == "severe", "cite": _cite("allergy", a.id)}
                        for a in (await session.scalars(select(Allergy).where(Allergy.patient_id == patient.id, Allergy.deleted_at.is_(None)))).all()]
    out["conditions"] = [{"text": c.name, "cite": _cite("condition", c.id)}
                         for c in (await session.scalars(select(Condition).where(Condition.patient_id == patient.id, Condition.deleted_at.is_(None), Condition.status == "active"))).all()]

    meds = (await session.scalars(select(Medication).where(Medication.patient_id == patient.id, Medication.deleted_at.is_(None), Medication.status == "active"))).all()
    events = (await session.scalars(select(DoseEvent).where(DoseEvent.patient_id == patient.id, DoseEvent.scheduled_at >= since))).all()
    taken, skipped = {}, {}
    for e in events:
        (taken if e.status == "taken" else skipped)[e.medication_id] = (taken if e.status == "taken" else skipped).get(e.medication_id, 0) + 1
    med_rows = []
    for m in meds:
        start = max(m.start_date, (since).date())
        days = max(0, (date.today() - start).days + 1)
        expected = days * len(m.times or [])
        t_n, s_n = taken.get(m.id, 0), skipped.get(m.id, 0)
        rate = round(min(1.0, t_n / expected), 2) if expected else None
        med_rows.append({"text": f"{m.name} {m.dose_text}, {', '.join(m.times or [])}", "expected_doses": expected, "taken": t_n, "skipped": s_n,
                         "missed": max(0, expected - t_n - s_n), "adherence": rate, "low": rate is not None and rate < 0.7, "cite": _cite("medication", m.id)})
    out["medicines"] = med_rows

    vit = []
    for typ in sorted({v for (v,) in (await session.execute(select(Vital.type).where(Vital.patient_id == patient.id).distinct())).all()}):
        rows = (await session.scalars(select(Vital).where(Vital.patient_id == patient.id, Vital.type == typ, Vital.measured_at >= since).order_by(Vital.measured_at.desc()))).all()
        if not rows:
            continue
        last = rows[0]
        if typ == "steps":   # hourly buckets: report the latest local day's total
            day = daily_steps(rows)[-1]
            vit.append({"type": typ, "last": f"{day['steps']} steps on {day['date']}", "last_at": day["last_at"], "flag": "normal", "readings": len(rows), "abnormal": 0, "cite": _cite("vital", last.id)})
            continue
        abnormal = sum(1 for r in rows if flag(r.type, r.value, r.value2) != "normal")
        vit.append({"type": typ, "last": f"{last.value:g}" + (f"/{last.value2:g}" if last.value2 is not None else "") + f" {last.unit}", "last_at": last.measured_at,
                    "flag": flag(last.type, last.value, last.value2), "readings": len(rows), "abnormal": abnormal, "cite": _cite("vital", last.id)})
    out["vitals"] = vit

    labs = (await session.scalars(select(LabResult).where(LabResult.patient_id == patient.id, LabResult.status == "confirmed").order_by(LabResult.created_at.desc()))).all()
    latest: dict[str, LabResult] = {}
    for l in labs:
        latest.setdefault(l.analyte.lower(), l)
    out["labs"] = [{"text": f"{l.analyte} {l.value:g} {l.unit or ''}".strip(), "flag": l.flag, "cite": _cite("lab", l.id)} for l in list(latest.values())[:12]]
    out["labs_waiting_review"] = await session.scalar(select(func.count()).select_from(LabResult).where(LabResult.patient_id == patient.id, LabResult.status == "draft")) or 0

    care = (await session.scalars(select(CareItem).where(CareItem.patient_id == patient.id, CareItem.status.in_(["pending", "received"])))).all()
    out["open_care"] = [{"text": c.text, "kind": c.kind, "status": c.status, "overdue": bool(c.due_on and c.due_on < now and c.status == "pending"), "due_on": c.due_on, "cite": _cite("care_item", c.id)} for c in care]

    last = await session.scalar(select(Prescription).where(Prescription.patient_id == patient.id, Prescription.status == "signed").order_by(Prescription.signed_at.desc()).limit(1))
    if last:
        items = (await session.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == last.id).order_by(PrescriptionItem.position))).all()
        out["last_visit"] = {"when": last.signed_at, "diagnosis": last.diagnosis, "medicines": [i.name for i in items if i.action == "start"], "number": last.number, "cite": _cite("prescription", last.id)}
    else:
        out["last_visit"] = None

    flags = []
    if any(a["severe"] for a in out["allergies"]):
        flags.append("Severe allergy on record.")
    low = [m["text"].split(",")[0] for m in med_rows if m["low"]]
    if low:
        flags.append(f"Took less than 70% of doses in the last {WINDOW_DAYS} days: {', '.join(low)}.")
    bad = [v["type"].replace("_", " ") for v in vit if v["flag"] in ("high", "critical", "low")]
    if bad:
        flags.append(f"Latest reading out of range: {', '.join(bad)}.")
    if out["labs_waiting_review"]:
        flags.append(f"{out['labs_waiting_review']} lab value(s) wait for your review.")
    od = [c["text"] for c in out["open_care"] if c["overdue"]]
    if od:
        flags.append(f"Overdue from the last plan: {', '.join(od[:4])}.")
    out["attention"] = flags
    return out
