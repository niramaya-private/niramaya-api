"""Refill request helpers: safety check on a renewal, response shapes, the Draft renewal prescription."""
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import utcnow
from app.models import Medication, Patient, Prescription, User
from app.prescriptions import service as rx_service
from app.safety import engine

RANK = {"info": 1, "warning": 2, "critical": 3}


def snapshot(m: Medication) -> dict:
    return {"id": str(m.id), "name": m.name, "generic": m.generic_name, "dose_text": m.dose_text, "times": m.times}


async def safety_for(session: AsyncSession, patient_id, med: dict) -> dict:
    """Run the engine on the medicine as a start. Its own 'already takes this' alert is dropped: this is a renewal."""
    res = await engine.check(session, patient_id, [engine.Item(med["name"], med.get("generic"), med["dose_text"], med["times"], "start")])
    alerts = [a for a in res["alerts"] if a["code"] != "DUPLICATE_DRUG"]
    top = max((RANK[a["severity"]] for a in alerts), default=0)
    return {"status": "draft", "max_severity": {0: "none", 1: "info", 2: "warning", 3: "critical"}[top], "alert_count": len(alerts),
            "alerts": alerts, "coverage": res["coverage"], "engine": res["engine"], "checked_at": utcnow().isoformat(), "disclaimer": res["disclaimer"]}


async def renewal_info(session: AsyncSession, r) -> dict | None:
    if r.prescription_id is None:
        return None
    rx = await session.get(Prescription, r.prescription_id)
    if rx is None:
        return None
    return {"status": rx.status, "number": rx.number, "status_key": f"care.renewal.{rx.status}"}


def base(r, renewal: dict | None) -> dict:
    return {"id": r.id, "status": r.status, "display_status": {"requested": "sent"}.get(r.status, r.status), "status_key": f"care.refill.status.{r.status}", "reason": r.reason, "doctor_note": r.doctor_note,
            "created_at": r.created_at, "decided_at": r.decided_at, "medicine": r.medicine, "safety": r.safety, "renewal": renewal}


def for_patient(r, doctor: User, renewal: dict | None) -> dict:
    return {**base(r, renewal), "doctor": {"id": doctor.id, "name": doctor.name}}


def for_doctor(r, patient: Patient, user: User, age: int | None, consent: bool, renewal: dict | None) -> dict:
    return {**base(r, renewal), "patient": {"id": patient.id, "name": user.name, "age": age}, "consent_active": consent,
            "prescription_id": r.prescription_id}


async def make_renewal_draft(session: AsyncSession, r, patient: Patient, doctor_id) -> Prescription:
    """A Draft prescription with the one medicine. The doctor still opens, checks and signs it."""
    user = await session.get(User, patient.user_id)
    rx = Prescription(patient_id=patient.id, doctor_user_id=doctor_id, diagnosis=[], advice=[], tests=[], language=user.preferred_language)
    session.add(rx)
    await session.flush()
    m = r.medicine
    rx_service.fill_items(session, rx, [{"name": m["name"], "generic": m.get("generic"), "dose_text": m["dose_text"], "times": m["times"],
                                        "duration_days": 30, "instructions": "Renewal of an existing medicine"}])
    return rx
