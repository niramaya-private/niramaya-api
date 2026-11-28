import asyncio
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import storage
from app.config import get_settings
from app.core.errors import AppError, Conflict, DependencyUnavailable, NotFound
from app.db import utcnow
from app.drugs.catalog import find_drug
from app.models import Medication, Patient, Prescription, PrescriptionItem, StaffProfile, User
from app.prescriptions import pdf
from app.providers import speech
from app.safety import engine

TZ = ZoneInfo("Asia/Kolkata")


async def load(session: AsyncSession, rx_id: uuid.UUID, lock: bool = False) -> tuple[Prescription, list[PrescriptionItem]]:
    q = select(Prescription).where(Prescription.id == rx_id)
    rx = await session.scalar(q.with_for_update() if lock else q)
    if rx is None:
        raise NotFound("PRESCRIPTION_NOT_FOUND", "No such prescription.")
    items = (await session.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == rx.id)
                                   .order_by(PrescriptionItem.position))).all()
    return rx, list(items)


def as_dict(rx: Prescription, items: list[PrescriptionItem]) -> dict:
    return {"id": rx.id, "number": rx.number, "patient_id": rx.patient_id, "consult_id": rx.consult_id, "status": rx.status,
            "diagnosis": rx.diagnosis, "advice": rx.advice, "tests": rx.tests or [], "follow_up_days": rx.follow_up_days, "language": rx.language,
            "signed_at": rx.signed_at, "voided_at": rx.voided_at, "void_reason": rx.void_reason, "created_at": rx.created_at,
            "items": [{"id": i.id, "name": i.name, "generic": i.generic, "dose_text": i.dose_text, "times": i.times,
                       "duration_days": i.duration_days, "food": i.food, "action": i.action, "instructions": i.instructions, "prn": bool(i.prn)}
                      for i in items]}


def to_items(rows: list[dict]) -> list[engine.Item]:
    return [engine.Item(r["name"], r.get("generic"), r.get("dose_text"), r.get("times") or [], r.get("action", "start"), bool(r.get("prn"))) for r in rows]


def fill_items(session: AsyncSession, rx: Prescription, rows: list[dict]) -> None:
    for pos, r in enumerate(rows):
        d = find_drug(r.get("generic") or r["name"])
        session.add(PrescriptionItem(prescription_id=rx.id, position=pos, name=r["name"].strip(), generic=d.generic if d else None,
                                     dose_text=r.get("dose_text"), times=sorted(r.get("times") or []),
                                     duration_days=r.get("duration_days"), food=r.get("food"), action=r.get("action", "start"),
                                     instructions=r.get("instructions"), prn=bool(r.get("prn"))))


async def replace_items(session: AsyncSession, rx: Prescription, items: list[PrescriptionItem], rows: list[dict]) -> None:
    for i in items:
        await session.delete(i)
    await session.flush()
    fill_items(session, rx, rows)
    rx.updated_at = utcnow()


async def check(session: AsyncSession, rx: Prescription, items: list[PrescriptionItem]) -> dict:
    return await engine.check(session, rx.patient_id, [engine.Item(i.name, i.generic, i.dose_text, i.times or [], i.action, bool(i.prn)) for i in items])


async def make_pdf(session: AsyncSession, rx: Prescription, items: list[PrescriptionItem], lang: str) -> bytes:
    patient = await session.get(Patient, rx.patient_id)
    pu, du = await session.get(User, patient.user_id), await session.get(User, rx.doctor_user_id)
    reg = await session.scalar(select(StaffProfile.registration_no).where(StaffProfile.user_id == rx.doctor_user_id))
    advice, translated = list(rx.advice or []), False
    if lang != "en" and advice:  # translate free text notes when a provider is configured, otherwise show as written
        out = [await speech.translate(a, "en", lang) for a in advice]
        advice, translated = [o[0] for o in out], all(o[1] for o in out)
    view = type("V", (), {"number": rx.number, "signed_at": rx.signed_at, "created_at": rx.created_at, "advice": advice,
                          "diagnosis": rx.diagnosis, "follow_up_days": rx.follow_up_days})
    try:
        return await asyncio.to_thread(pdf.render, rx=view, items=items, patient=patient, patient_name=pu.name or "Patient",
                                       doctor_name=du.name or "Doctor", lang=lang, translated_note=translated, doctor_reg=reg)
    except Exception as exc:
        raise DependencyUnavailable("PDF_UNAVAILABLE", "The PDF could not be made. Try again.") from exc


async def sign(session: AsyncSession, rx: Prescription, items: list[PrescriptionItem], acks: dict[str, str]) -> dict:
    if rx.status != "draft":
        raise Conflict("PRESCRIPTION_NOT_DRAFT", f"This prescription is already {rx.status}.")
    if not items:
        raise AppError("PRESCRIPTION_EMPTY", "Add at least one medicine before signing.", status=422)
    result = await check(session, rx, items)
    blocked = [a for a in result["alerts"] if a["blocks_signing"]]
    if blocked:
        raise AppError("PRESCRIPTION_INCOMPLETE", "Some medicines are missing a dose or how often to take them.",
                       [{"drug": a["drug"], "message": a["message"]} for a in blocked], status=422)
    def reason(a: dict) -> str:  # an ack given under a merged twin of the same message counts
        return next((acks[k] for k in (a["key"], *a.get("alias_keys", [])) if (acks.get(k) or "").strip()), "")

    missing = [a for a in result["alerts"] if a["requires_ack"] and len(reason(a).strip()) < 5]
    if missing:
        raise AppError("SAFETY_ACK_REQUIRED", "Critical safety alerts need a written reason from the doctor before signing.",
                       [{"key": a["key"], "drug": a["drug"], "message": a["message"]} for a in missing], status=409)
    n = await session.scalar(text("SELECT nextval('prescription_number_seq')"))
    now = utcnow()
    rx.number, rx.status, rx.signed_at, rx.updated_at = f"NIR-{now.year}-{n:06d}", "signed", now, now
    rx.alerts = result["alerts"]
    rx.acknowledgements = {a["key"]: reason(a).strip() for a in result["alerts"] if reason(a)}
    data = await make_pdf(session, rx, items, rx.language)
    key = f"patients/{rx.patient_id}/prescriptions/{rx.id}.pdf"
    try:
        await asyncio.to_thread(storage.client().put_object, Bucket=get_settings().s3_bucket, Key=key, Body=data, ContentType="application/pdf")
    except Exception as exc:
        raise DependencyUnavailable("STORAGE_UNAVAILABLE", "File storage is unavailable. Try again shortly.") from exc
    rx.pdf_key = key
    await apply_to_medicines(session, rx, items)
    return result


async def apply_to_medicines(session: AsyncSession, rx: Prescription, items: list[PrescriptionItem]) -> None:
    """Signing is what makes it real for the patient: new medicines appear in their dose tracker, stopped ones leave it."""
    today = datetime.now(TZ).date()
    active = (await session.scalars(select(Medication).where(Medication.patient_id == rx.patient_id, Medication.status == "active",
                                                            Medication.deleted_at.is_(None)))).all()
    def same(m: Medication, i: PrescriptionItem) -> bool:
        a = find_drug(m.generic_name or m.name)
        return (a and i.generic and a.generic == i.generic) or m.name.lower() == i.name.lower()
    for i in items:
        for m in [m for m in active if same(m, i)]:
            m.status, m.stopped_at = "stopped", utcnow()
        if i.action == "start":
            session.add(Medication(patient_id=rx.patient_id, created_by_user_id=rx.doctor_user_id, name=i.name,
                                   generic_name=i.generic, dose_text=i.dose_text or "", times=i.times or [], start_date=today,
                                   end_date=today + timedelta(days=i.duration_days - 1) if i.duration_days else None,
                                   instructions=(i.instructions or "")[:300] or None, source="doctor"))


async def retract_from_medicines(session: AsyncSession, rx: Prescription, items: list[PrescriptionItem]) -> None:
    """Voiding undoes what signing started: medicines this prescription added leave the active list. Medicines it stopped are not brought back."""
    if not rx.signed_at:
        return
    now = utcnow()
    started = [i for i in items if i.action == "start"]
    active = (await session.scalars(select(Medication).where(
        Medication.patient_id == rx.patient_id, Medication.status == "active", Medication.source == "doctor",
        Medication.created_by_user_id == rx.doctor_user_id, Medication.created_at >= rx.signed_at, Medication.deleted_at.is_(None)))).all()
    for m in active:
        a = find_drug(m.generic_name or m.name)
        if any((a and i.generic and a.generic == i.generic) or m.name.lower() == i.name.lower() for i in started):
            m.status, m.stopped_at = "stopped", now


def _instructions(m: dict) -> str | None:
    """The doctor's words, and the route when it is not the usual tablet by mouth."""
    parts = ["Take as needed." if m.get("prn") else None, "Ongoing." if m.get("ongoing") else None, f"Route: {m['route']}." if m.get("route") else None,
             (m.get("instructions") or "").strip() or None]
    return " ".join(x for x in parts if x)[:300] or None


async def sync_from_consult_draft(session: AsyncSession, consult, patient: Patient, doctor_id: uuid.UUID, data: dict) -> Prescription | None:
    """The consult draft becomes a draft prescription (or updates the one already there). None when no medicine was drafted."""
    meds = [{**m, "instructions": _instructions(m)} for m in data.get("medicines") or [] if m.get("name")]
    if not meds:
        return None
    rx = await session.scalar(select(Prescription).where(Prescription.consult_id == consult.id, Prescription.status != "voided").order_by(Prescription.created_at.desc()))
    if rx is not None and rx.status != "draft":
        return rx
    user = await session.get(User, patient.user_id)
    if rx is None:
        rx = Prescription(patient_id=patient.id, doctor_user_id=doctor_id, consult_id=consult.id, language=user.preferred_language)
        session.add(rx)
        await session.flush()
        old = []
    else:
        old = (await session.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == rx.id))).all()
    rx.diagnosis, rx.advice, rx.tests, rx.follow_up_days = data.get("diagnosis", []), data.get("advice", []), data.get("tests", []), data.get("follow_up_days")
    await replace_items(session, rx, list(old), meds)
    return rx
