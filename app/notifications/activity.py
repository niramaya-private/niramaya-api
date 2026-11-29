"""What patient activity the doctor is told about, and what doctor actions the patient is told about.

Everything here runs inside the writing transaction: rows go in with it, live frames go out after it commits (see
realtime.emit.defer). A doctor is only told about a patient while they hold an active grant with the read scope, so a
notification can never reveal more than the doctor may open. Notifications carry short params only, never clinical text."""
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import utcnow
from app.models import AccessGrant, Patient, User
from app.notifications.models import Notification
from app.notifications.service import notify
from app.realtime.emit import defer, push_events

ABNORMAL = ("high", "low", "critical")
DEDUPE = {"vitals_abnormal": timedelta(hours=6), "missed_doses": timedelta(hours=24), "document_uploaded": timedelta(minutes=2)}


async def grantees(session: AsyncSession, patient_id: uuid.UUID) -> list[uuid.UUID]:
    """Doctors who may read this patient right now."""
    now = utcnow()
    rows = (await session.scalars(select(AccessGrant).where(AccessGrant.patient_id == patient_id, AccessGrant.revoked_at.is_(None),
                                                            AccessGrant.expires_at > now))).all()
    ids = {g.grantee_user_id for g in rows if "read" in (g.scopes or [])}
    if not ids:
        return []
    return list((await session.scalars(select(User.id).where(User.id.in_(ids), User.role == "doctor", User.disabled.is_(False)))).all())


async def _recent(session: AsyncSession, user_id, kind: str, patient_id, key: str | None = None) -> bool:
    since = utcnow() - DEDUPE.get(kind, timedelta(hours=1))
    rows = (await session.scalars(select(Notification).where(Notification.user_id == user_id, Notification.kind == kind,
                                                             Notification.patient_id == patient_id, Notification.created_at > since))).all()
    return any(key is None or (n.params or {}).get("key") == key for n in rows)


async def tell_doctors(session: AsyncSession, patient: Patient, kind: str, params: dict, frame: tuple[str, dict], *, tab: str, section: str | None = None,
                       only: list[uuid.UUID] | None = None, key: str | None = None, quiet: bool = False) -> None:
    """One notification per doctor with access (deduplicated), plus the live frame and an attention.update so the
    dashboard refetches. `quiet` sends the frames without a bell item (a routine dose log)."""
    pat_user = await session.get(User, patient.user_id)
    allowed = await grantees(session, patient.id)
    ids = [u for u in only if u in allowed] if only else allowed
    live: list[tuple[uuid.UUID, str]] = []
    for uid in ids:
        if not quiet and not await _recent(session, uid, kind, patient.id, key):
            await notify(session, uid, "doctor", kind, patient_id=patient.id, params={"who": pat_user.name, "key": key, **params},
                         target={"screen": "patient", "id": str(patient.id), "tab": tab, **({"section": section} if section else {})})
        live.append((uid, "doctor"))
    if live:
        defer(session, push_events, live, [(frame[0], {"patient_id": str(patient.id), **frame[1]}),
                                           ("attention.update", {"reason": frame[0], "patient_id": str(patient.id)})])


async def document_uploaded(session: AsyncSession, doc, patient: Patient) -> None:
    await tell_doctors(session, patient, "document_uploaded", {"filename": doc.filename[:60]}, ("document.new", {"document_id": str(doc.id)}), tab="records", section="documents")


async def results_ready(session: AsyncSession, doc, count: int) -> None:
    """Read a patient's upload finished and found lab values: they wait for the doctor as Draft."""
    patient = await session.get(Patient, doc.patient_id)
    await tell_doctors(session, patient, "results_ready", {"count": count}, ("results.ready", {"document_id": str(doc.id), "count": count}),
                       tab="records", section="results", key=str(doc.id))


async def checkin_submitted(session: AsyncSession, patient: Patient, appointment=None) -> None:
    only = [appointment.doctor_user_id] if appointment is not None else None
    await tell_doctors(session, patient, "checkin_submitted", {}, ("checkin.new", {"appointment_id": str(appointment.id) if appointment else None}),
                       tab="checkin", only=only)


async def vaccination_added(session: AsyncSession, patient: Patient, vax) -> None:
    await tell_doctors(session, patient, "vaccination_added", {"vaccine": vax.vaccine[:60]}, ("vaccination.new", {"vaccination_id": str(vax.id)}), tab="records", section="vaccines")


async def vitals_flagged(session: AsyncSession, patient: Patient, worst: dict[str, tuple[str, float, float | None]]) -> None:
    """`worst` maps a vital type to (flag, value, value2) for readings just stored. Critical outranks high and low."""
    for t, (fl, v, v2) in worst.items():
        await tell_doctors(session, patient, "vitals_abnormal", {"type": t, "flag": fl, "value": v, "value2": v2}, ("vitals.abnormal", {"type": t, "flag": fl}),
                           tab="monitoring", key=t)


async def dose_logged(session: AsyncSession, patient: Patient, med, status: str, taken: int, skipped: int, skipped_recent: int, d3: dict | None = None) -> None:
    """A routine dose log updates the doctor's counters quietly. Three skipped doses of one medicine in three days is a bell item."""
    await tell_doctors(session, patient, "missed_doses", {"medicine": med.name, "count": skipped_recent},
                       ("dose.summary", {"medication_id": str(med.id), "status": status, "taken": taken, "skipped": skipped,
                                       "today": {"taken": taken, "skipped": skipped}, "3d": d3 or {"taken": taken, "skipped": skipped}}),
                       tab="medicines", key=str(med.id), quiet=not (status == "skipped" and skipped_recent >= 3))


# ---- the other direction: the doctor acted, the patient is told ----
async def _patient_user(session: AsyncSession, patient_id) -> tuple[Patient, User]:
    patient = await session.get(Patient, patient_id)
    return patient, await session.get(User, patient.user_id)


async def prescription_signed(session: AsyncSession, rx, doctor_id) -> None:
    patient, pat_user = await _patient_user(session, rx.patient_id)
    doc = await session.get(User, doctor_id)
    await notify(session, pat_user.id, "patient", "prescription_signed", patient_id=patient.id, source_id=rx.id,
                 params={"who": doc.name, "number": rx.number}, target={"screen": "prescription", "id": str(rx.id)})
    defer(session, push_events, [(pat_user.id, "patient")], [("prescription.update", {"prescription_id": str(rx.id), "status": rx.status, "number": rx.number})])


async def result_released(session: AsyncSession, lab, doctor_id) -> None:
    """A lab the doctor confirmed. One bell item per source document, however many analytes it held."""
    patient, pat_user = await _patient_user(session, lab.patient_id)
    src = lab.document_id or lab.id
    if await session.scalar(select(Notification.id).where(Notification.user_id == pat_user.id, Notification.kind == "result_released",
                                                           Notification.source_id == src, Notification.read_at.is_(None))):
        return
    doc = await session.get(User, doctor_id)
    await notify(session, pat_user.id, "patient", "result_released", patient_id=patient.id, source_id=src,
                 params={"who": doc.name, "analyte": lab.analyte}, target={"screen": "records", "id": str(lab.id)})
    defer(session, push_events, [(pat_user.id, "patient")], [("result.update", {"lab_id": str(lab.id), "status": lab.status})])
