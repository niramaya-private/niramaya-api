"""What needs this doctor now: one aggregate over everything patients and the system sent them.

Counts are true counts. Items are the few newest, with a deep link into the right list or chart tab. Anything that reads
a patient's data only includes patients with an active read grant, and each patient shown gets an audit row. Machine
extracted values (lab drafts) are counted as waiting for review, never as results."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.appointments.rules import TZ
from app.briefs.checkin_models import PrevisitCheckin
from app.care.models import CareMessage, CareTask, RefillRequest
from app.clinical.vitals import flag
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.db import get_session, utcnow
from app.models import AccessGrant, Appointment, Document, DoseEvent, LabResult, Medication, Patient, User, Vital
from app.patients.access import authorize
from app.referrals.models import Referral
from app.vaccines.models import Vaccination

router = APIRouter(prefix="/api/doctor", tags=["attention"])
doctor = require_role("doctor")
SHOW = 3
NEW_DAYS = 7  # a document is new for a week after the patient uploads it
PASSIVE = ("steps", "sleep_hours", "weight")


def _tile(key: str, href: str, rows: list[dict], count: int | None = None, roster: bool = False) -> dict:
    """`roster` tiles point at the patient list narrowed to the patients concerned, so the count and the list agree."""
    if roster and rows and len({str(r["patient_id"]) for r in rows}) == 1:
        href = rows[0]["href"]  # one patient: straight to the place on their chart
    elif roster and rows:
        href = "/patients?why=" + key + "&only=" + ",".join(dict.fromkeys(str(r["patient_id"]) for r in rows))
    return {"key": key, "count": len(rows) if count is None else count, "href": href, "items": rows[:SHOW]}


@router.get("/attention")
async def attention(principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    now, uid = utcnow(), principal.user_id
    grants = (await session.scalars(select(AccessGrant).where(AccessGrant.grantee_user_id == uid, AccessGrant.revoked_at.is_(None), AccessGrant.expires_at > now))).all()
    ids = sorted({g.patient_id for g in grants if "read" in (g.scopes or [])}, key=str)
    names = {pid: n for pid, n in (await session.execute(select(Patient.id, User.name).join(User, User.id == Patient.user_id).where(Patient.id.in_(ids)))).all()} if ids else {}
    shown: set = set()

    def item(pid, label, at=None, href=None, **extra):
        shown.add(pid)
        return {"patient_id": pid, "name": names.get(pid), "label": label, "at": at, "href": href or f"/patients/{pid}", **extra}

    tiles: list[dict] = []
    # Booking and refill requests, messages and tasks: the doctor's own queue, shown as the inbox shows it.
    appts = (await session.execute(select(Appointment, User.name).join(Patient, Patient.id == Appointment.patient_id).join(User, User.id == Patient.user_id)
                                   .where(Appointment.doctor_user_id == uid, Appointment.status == "booked", Appointment.confirmation == "pending", Appointment.starts_at > now)
                                   .order_by(Appointment.starts_at))).all()
    tiles.append(_tile("appointments", "/inbox?tab=appointments", [{"patient_id": a.patient_id, "name": n, "label": "rescheduled" if a.rescheduled_from else "requested", "at": a.starts_at,
                                                                    "href": "/inbox?tab=appointments"} for a, n in appts]))
    refills = (await session.execute(select(RefillRequest, User.name).join(Patient, Patient.id == RefillRequest.patient_id).join(User, User.id == Patient.user_id)
                                     .where(RefillRequest.doctor_user_id == uid, RefillRequest.status == "requested").order_by(RefillRequest.created_at))).all()
    tiles.append(_tile("refills", "/inbox?tab=refills", [{"patient_id": r.patient_id, "name": n, "label": (r.medicine or {}).get("name"), "at": r.created_at,
                                                          "href": "/inbox?tab=refills"} for r, n in refills]))
    unread = (await session.execute(select(CareMessage.patient_id, func.count(), func.max(CareMessage.created_at)).where(
        CareMessage.doctor_user_id == uid, CareMessage.sender == "patient", CareMessage.read_at.is_(None)).group_by(CareMessage.patient_id))).all()
    unread_names = {pid: n for pid, n in (await session.execute(select(Patient.id, User.name).join(User, User.id == Patient.user_id).where(Patient.id.in_([u[0] for u in unread])))).all()} if unread else {}
    # A message thread is a care relationship, not chart data, so it stays reachable after a grant is revoked and the name may remain.
    # It carries no preview text then: the item says access_ended and its label stays empty. The count is conversations with
    # unread messages, one row each, the same rows the Messages tab shows when opened with unread=1.
    granted = set(ids)
    tiles.append(_tile("messages", "/inbox?tab=messages&unread=1", [
        {"patient_id": p, "name": unread_names.get(p), "label": str(c) if p in granted else None, "at": at, "href": "/inbox?tab=messages&unread=1&patient=" + str(p),
         "access_ended": p not in granted} for p, c, at in sorted(unread, key=lambda x: x[2])]))
    overdue = (await session.execute(select(CareTask, User.name).join(Patient, Patient.id == CareTask.patient_id).join(User, User.id == Patient.user_id)
                                     .where(CareTask.doctor_user_id == uid, CareTask.status == "open", CareTask.due_at < now).order_by(CareTask.due_at))).all()
    tiles.append(_tile("tasks", "/inbox?tab=tasks&state=overdue", [{"patient_id": t.patient_id, "name": n, "label": t.title, "at": t.due_at, "href": "/inbox?tab=tasks&state=overdue"} for t, n in overdue]))

    # Patient data below: active read grants only.
    labs = (await session.scalars(select(LabResult).where(LabResult.patient_id.in_(ids), LabResult.status == "draft", LabResult.flag != "normal").order_by(LabResult.created_at))).all() if ids else []
    tiles.append(_tile("results", "/inbox?tab=results", [item(l.patient_id, f"{l.analyte} {l.flag}", l.created_at, "/inbox?tab=results", state="draft") for l in labs]))
    # New documents: uploaded by the patient in the last NEW_DAYS days. One row per patient, so the count equals the rows of the
    # roster it opens (or the single patient's documents section).
    docs = (await session.scalars(select(Document).join(Patient, Patient.id == Document.patient_id).where(
        Document.patient_id.in_(ids), Document.deleted_at.is_(None), Document.created_at > now - timedelta(days=NEW_DAYS), Document.uploaded_by_user_id == Patient.user_id)
        .order_by(Document.created_at.desc()))).all() if ids else []
    per: dict = {}
    for d in docs:
        per.setdefault(d.patient_id, []).append(d)
    tiles.append(_tile("documents", "/patients", [item(p, ds[0].filename if len(ds) == 1 else str(len(ds)), ds[0].created_at, f"/patients/{p}?tab=records&section=documents", count=len(ds))
                                                  for p, ds in per.items()], roster=True))

    vit = (await session.scalars(select(Vital).where(Vital.patient_id.in_(ids), Vital.measured_at > now - timedelta(days=2), Vital.type.notin_(PASSIVE),
                                                     Vital.source.in_(("manual", "healthkit", "device"))).order_by(Vital.measured_at.desc()))).all() if ids else []
    worst: dict = {}
    for v in vit:
        f = flag(v.type, v.value, v.value2)
        if f == "normal":
            continue
        cur = worst.get(v.patient_id)
        if cur is None or (f == "critical" and cur[1] != "critical"):
            worst[v.patient_id] = (v, f)
    tiles.append(_tile("vitals", "/patients", [item(p, f"{v.type} {v.value:g}{'/' + format(v.value2, 'g') if v.value2 else ''} {f}", v.measured_at, f"/patients/{p}?tab=monitoring", flag=f, type=v.type)
                                               for p, (v, f) in sorted(worst.items(), key=lambda kv: kv[1][1] != "critical")], roster=True))

    today = datetime.now(TZ).date()
    missed = await _missed(session, ids, today)
    tiles.append(_tile("doses", "/patients", [item(p, str(n), None, f"/patients/{p}?tab=medicines", count=n) for p, n in sorted(missed.items(), key=lambda kv: -kv[1])], roster=True))

    chk = (await session.scalars(select(PrevisitCheckin).where(PrevisitCheckin.patient_id.in_(ids), PrevisitCheckin.brief_status != "confirmed").order_by(PrevisitCheckin.created_at))).all() if ids else []
    tiles.append(_tile("checkins", "/patients", [item(c.patient_id, "checkin", c.created_at, f"/patients/{c.patient_id}?tab=checkin") for c in chk], roster=True))
    vax = (await session.scalars(select(Vaccination).where(Vaccination.patient_id.in_(ids), Vaccination.status == "draft", Vaccination.deleted_at.is_(None),
                                                           Vaccination.source == "patient").order_by(Vaccination.created_at))).all() if ids else []
    tiles.append(_tile("vaccinations", "/patients", [item(v.patient_id, v.vaccine, v.created_at, f"/patients/{v.patient_id}?tab=records&section=vaccines") for v in vax], roster=True))
    refs = (await session.execute(select(Referral, User.name).join(Patient, Patient.id == Referral.patient_id).join(User, User.id == Patient.user_id).where(
        Referral.to_doctor_id == uid, Referral.status == "patient_accepted"))).all()
    tiles.append(_tile("referrals", "/referrals?tab=inbox&status=patient_accepted", [{"patient_id": r.patient_id, "name": n, "label": r.urgency, "at": r.updated_at, "href": f"/referrals/{r.id}"} for r, n in refs]))

    for pid in shown:  # consent check and one audit row per patient whose data is on the page
        await authorize(session, principal, str(pid), "read", "attention")
    await session.commit()
    total = sum(t["count"] for t in tiles)
    return ok({"generated_at": now, "total": total, "tiles": tiles}, {"patients_with_access": len(ids)})


async def _missed(session: AsyncSession, ids: list, today: date) -> dict:
    """Doses not taken on the two days before today (skipped, or never logged), per patient. Three or more is worth a look."""
    if not ids:
        return {}
    meds = (await session.scalars(select(Medication).where(Medication.patient_id.in_(ids), Medication.status == "active", Medication.deleted_at.is_(None), Medication.start_date < today))).all()
    since = datetime.combine(today - timedelta(days=2), time.min, tzinfo=TZ)
    taken: dict = defaultdict(int)
    for e in (await session.scalars(select(DoseEvent).where(DoseEvent.patient_id.in_(ids), DoseEvent.status == "taken", DoseEvent.scheduled_at >= since,
                                                            DoseEvent.scheduled_at < datetime.combine(today, time.min, tzinfo=TZ)))).all():
        taken[(e.medication_id, e.scheduled_at.astimezone(TZ).date())] += 1
    out: dict = defaultdict(int)
    for m in meds:
        for back in (1, 2):
            day = today - timedelta(days=back)
            if m.start_date <= day:
                out[m.patient_id] += max(0, len(m.times or []) - taken[(m.id, day)])
    return {p: n for p, n in out.items() if n >= 3}
