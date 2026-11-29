"""The doctor's patient roster and the device data monitor. Clinical numbers only while access is active, always consent checked and audited."""
import uuid
from collections import defaultdict
from datetime import date, timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clinical.steps import daily_steps
from app.clinical.vitals import flag
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.db import get_session, utcnow
from app.models import AccessGrant, Consult, Device, DoseEvent, Medication, Patient, PatientFlag, User, Vital
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["roster"])
doctor = require_role("doctor")
WINDOW = 14


def _age(p: Patient) -> int | None:
    if not p.date_of_birth:
        return None
    t = date.today()
    return t.year - p.date_of_birth.year - ((t.month, t.day) < (p.date_of_birth.month, p.date_of_birth.day))


def _vital(v: Vital) -> dict:
    return {"value": v.value, "value2": v.value2, "unit": v.unit, "measured_at": v.measured_at, "source": v.source, "flag": flag(v.type, v.value, v.value2)}


@router.get("/doctor/roster")
async def roster(principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    now, uid = utcnow(), principal.user_id
    grants = (await session.scalars(select(AccessGrant).where(AccessGrant.grantee_user_id == uid))).all()
    consults = (await session.execute(select(Consult.patient_id, func.max(Consult.started_at)).where(Consult.doctor_user_id == uid).group_by(Consult.patient_id))).all()
    last_consult = {pid: at for pid, at in consults}
    active: dict[uuid.UUID, AccessGrant] = {}
    latest_grant: dict[uuid.UUID, AccessGrant] = {}
    for g in grants:
        if g.revoked_at is None and g.expires_at > now and "read" in (g.scopes or []):
            if g.patient_id not in active or g.expires_at > active[g.patient_id].expires_at:
                active[g.patient_id] = g
        end = g.revoked_at or g.expires_at
        if g.patient_id not in latest_grant or end > (latest_grant[g.patient_id].revoked_at or latest_grant[g.patient_id].expires_at):
            latest_grant[g.patient_id] = g
    ids = set(latest_grant) | set(last_consult)
    if not ids:
        await session.commit()
        return ok([], {"note": "Patients appear here after they give you access or after a consult."})
    rows = (await session.execute(select(Patient, User).join(User, User.id == Patient.user_id).where(Patient.id.in_(ids)))).all()
    act = list(active)
    vit: dict = defaultdict(dict)
    synced: dict = {}
    adherence: dict = {}
    flags: dict = {}
    if act:
        for v in (await session.scalars(select(Vital).distinct(Vital.patient_id, Vital.type).where(Vital.patient_id.in_(act)).order_by(Vital.patient_id, Vital.type, Vital.measured_at.desc()))).all():
            vit[v.patient_id][v.type] = _vital(v)
            if v.type == "blood_glucose":
                vit[v.patient_id]["glucose"] = vit[v.patient_id][v.type]
        since_s = now - timedelta(days=2)
        step_rows = (await session.scalars(select(Vital).where(Vital.patient_id.in_(act), Vital.type == "steps", Vital.measured_at >= since_s).order_by(Vital.measured_at))).all()
        by_p: dict = defaultdict(list)
        for v in step_rows:
            by_p[v.patient_id].append(v)
        for pid, vs in by_p.items():   # a roster "steps" figure is today's total, not the last hourly bucket
            day = daily_steps(vs)[-1]
            vit[pid]["steps"] = {**vit[pid].get("steps", {}), "value": day["steps"], "value2": None, "unit": "count", "measured_at": day["last_at"], "source": vs[-1].source, "flag": "normal", "period": "day"}
        synced = dict((await session.execute(select(Vital.patient_id, func.max(Vital.measured_at)).where(Vital.patient_id.in_(act)).group_by(Vital.patient_id))).all())
        since = now - timedelta(days=7)
        taken = dict((await session.execute(select(DoseEvent.patient_id, func.count()).where(DoseEvent.patient_id.in_(act), DoseEvent.scheduled_at >= since, DoseEvent.status == "taken").group_by(DoseEvent.patient_id))).all())
        expected: dict = defaultdict(int)
        for m in (await session.scalars(select(Medication).where(Medication.patient_id.in_(act), Medication.status == "active", Medication.deleted_at.is_(None)))).all():
            days = min(7, max(0, (date.today() - m.start_date).days + 1))
            expected[m.patient_id] += days * len(m.times or [])
        adherence = {pid: (round(min(1.0, taken.get(pid, 0) / expected[pid]), 2) if expected[pid] else None) for pid in act}
        flags = dict((await session.execute(select(PatientFlag.patient_id, func.count()).where(PatientFlag.patient_id.in_(act), PatientFlag.answer.is_(None)).group_by(PatientFlag.patient_id))).all())
    out = []
    for p, u in rows:
        g = active.get(p.id)
        base = {"patient_id": p.id, "name": u.name, "language": u.preferred_language, "last_consult_at": last_consult.get(p.id)}
        if g is not None:
            await authorize(session, principal, str(p.id), "read", "roster")  # consent check and one audit row per patient
            out.append({**base, "age": _age(p), "access": {"active": True, "until": g.expires_at}, "last_synced_at": synced.get(p.id), "vitals": vit.get(p.id, {}),
                        "adherence_7d": adherence.get(p.id), "open_flags": flags.get(p.id, 0)})
        else:
            lg = latest_grant.get(p.id)
            out.append({**base, "age": None, "access": {"active": False, "until": lg.revoked_at or lg.expires_at if lg else None, "note": "Access ended"}, "last_synced_at": None,
                        "vitals": {}, "adherence_7d": None, "open_flags": None})
    out.sort(key=lambda r: (not r["access"]["active"], (r["name"] or "").lower()))
    await session.commit()
    return ok(out, {"note": "Numbers come from the patient's connected devices and logs. They are shown only while access is active."})


@router.get("/patients/{patient_id}/monitoring")
async def monitoring(patient_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "monitoring")
    since = utcnow() - timedelta(days=WINDOW)
    rows = (await session.scalars(select(Vital).where(Vital.patient_id == p.id, Vital.measured_at >= since).order_by(Vital.type, Vital.measured_at))).all()
    by: dict = defaultdict(list)
    for v in rows:
        by[v.type].append(v)
    series = []
    for t, vs in sorted(by.items()):
        series.append({"type": t, "unit": vs[-1].unit, "source": sorted({v.source for v in vs}), "last_synced_at": max(v.measured_at for v in vs), "count": len(vs),
                       "latest": _vital(vs[-1]), "points": [{"measured_at": v.measured_at, "value": v.value, "value2": v.value2, "flag": flag(v.type, v.value, v.value2)} for v in vs]})
    for e in series:
        if e["type"] == "steps":   # the points are hourly buckets: give the doctor the daily totals too
            e["daily"] = daily_steps(by["steps"])
            e["latest"] = {**e["latest"], "value": e["daily"][-1]["steps"], "period": "day"}
    last = max((v.measured_at for v in rows), default=None)
    await session.commit()
    return ok({"patient_id": p.id, "days": WINDOW, "last_synced_at": last, "series": series}, {"note": "Readings from the patient's devices and logs. Flags are range markers."})


ONLINE_FOR = timedelta(minutes=5)


@router.get("/doctor/devices")
async def my_devices(principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """The desk devices paired to this doctor and whether each was heard from in the last 5 minutes. Not patient data, so no consent check."""
    now = utcnow()
    rows = (await session.scalars(select(Device).where(Device.doctor_user_id == principal.user_id, Device.status == "active").order_by(Device.created_at))).all()
    items = [{"id": d.id, "name": d.name, "last_seen_at": d.last_seen_at, "online": bool(d.last_seen_at and d.last_seen_at > now - ONLINE_FOR)} for d in rows]
    return ok({"devices": items, "paired": len(items), "connected": any(i["online"] for i in items)})
