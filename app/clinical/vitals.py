from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.core.errors import ValidationError
from app.db import get_session, utcnow
from app.clinical.steps import daily_steps
from app.models import Vital
from app.notifications.activity import vitals_flagged
from app.patients.access import authorize

router = APIRouter(prefix="/api/patients/{patient_id}/vitals", tags=["vitals"])

# type: (unit, min plausible, max plausible, normal low, normal high)
SPEC = {
    "heart_rate": ("bpm", 20, 250, 50, 110),
    "resting_heart_rate": ("bpm", 20, 200, 45, 100),
    "steps": ("count", 0, 100000, None, None),
    "sleep_hours": ("h", 0, 24, 5, 12),
    "blood_pressure": ("mmHg", 40, 300, None, None),
    "blood_glucose": ("mg/dL", 20, 800, 70, 180),
    "weight": ("kg", 1, 400, None, None),
    "spo2": ("%", 50, 100, 94, 100),
    "temperature": ("C", 30, 45, 35.5, 38),
    "respiratory_rate": ("br/min", 4, 80, 10, 25),
}


def flag(t: str, v: float, v2: float | None) -> str:
    if t == "blood_pressure" and v2 is not None:
        if v >= 180 or v2 >= 120 or v < 80 or v2 < 50:
            return "critical"
        return "high" if (v >= 140 or v2 >= 90) else ("low" if v < 90 or v2 < 60 else "normal")
    spec = SPEC[t]
    lo, hi = spec[3], spec[4]
    if lo is None or hi is None:
        return "normal"
    if t == "spo2" and v < 90:
        return "critical"
    if t == "heart_rate" and (v < 40 or v > 150):
        return "critical"
    if t == "blood_glucose" and (v < 54 or v > 400):
        return "critical"
    return "low" if v < lo else ("high" if v > hi else "normal")


class VitalIn(BaseModel):
    type: str
    value: float
    value2: float | None = None
    measured_at: datetime
    source: str = "manual"
    external_id: str | None = Field(default=None, max_length=80)

    @field_validator("type")
    @classmethod
    def _t(cls, v):
        if v not in SPEC:
            raise ValueError(f"unknown type, use one of: {', '.join(sorted(SPEC))}")
        return v

    @field_validator("source")
    @classmethod
    def _src(cls, v):
        if v not in {"healthkit", "manual", "device", "doctor"}:
            raise ValueError("must be healthkit, manual, device or doctor")
        return v

    @field_validator("measured_at")
    @classmethod
    def _m(cls, v):
        if v.tzinfo is None:
            raise ValueError("needs a timezone offset, e.g. +05:30")
        if v > utcnow() + timedelta(minutes=5):
            raise ValueError("cannot be in the future")
        if v < utcnow() - timedelta(days=366 * 5):
            raise ValueError("older than 5 years")
        return v

    @model_validator(mode="after")
    def _range(self):
        _, lo, hi, _, _ = SPEC[self.type]
        for label, val in (("value", self.value), ("value2", self.value2)):
            if val is not None and not (lo <= val <= hi):
                raise ValueError(f"{label} {val} is outside the plausible range {lo} to {hi} for {self.type}")
        if self.type == "blood_pressure":
            if self.value2 is None:
                raise ValueError("blood_pressure needs value (systolic) and value2 (diastolic)")
            if self.value2 >= self.value:
                raise ValueError("diastolic must be lower than systolic")
        elif self.value2 is not None:
            raise ValueError("value2 is only for blood_pressure")
        return self


class BatchIn(BaseModel):
    items: list[VitalIn] = Field(min_length=1, max_length=500)


def d(v: Vital) -> dict:
    return {"id": v.id, "type": v.type, "value": v.value, "value2": v.value2, "unit": v.unit,
            "measured_at": v.measured_at, "source": v.source, "flag": flag(v.type, v.value, v.value2)}


def _values(patient_id, i: VitalIn, role: str) -> dict:
    source = i.source
    if role == "doctor" and source != "doctor":
        source = "doctor"
    return dict(patient_id=patient_id, type=i.type, value=i.value, value2=i.value2, unit=SPEC[i.type][0],
                measured_at=i.measured_at, source=source, external_id=i.external_id)


RANK = {"high": 1, "low": 1, "critical": 2}


async def _flag_recent(session, patient, rows: list[dict]) -> None:
    """Tell the doctors about the worst out of range reading per type taken in the last day. Old backfill never alerts."""
    cutoff = utcnow() - timedelta(days=1)
    worst: dict = {}
    for r in rows:
        if r["measured_at"] < cutoff:
            continue
        f = flag(r["type"], r["value"], r["value2"])
        if f in RANK and RANK[f] > RANK.get(worst.get(r["type"], ("",))[0], 0):
            worst[r["type"]] = (f, r["value"], r["value2"])
    if worst:
        await vitals_flagged(session, patient, worst)


@router.post("/batch", status_code=201)
async def add_batch(patient_id: str, body: BatchIn, principal: Principal = Depends(current_principal),
                    session: AsyncSession = Depends(get_session)):
    """HealthKit-style upload. Re-sending the same (source, external_id) is safe: an identical row is skipped, a healthkit row whose value changed is updated."""
    p = await authorize(session, principal, patient_id, "write", "vitals")
    rows = [_values(p.id, i, principal.role) for i in body.items]
    keyed = [r for r in rows if r["external_id"]]
    seen, unique = set(), []
    for r in rows:  # drop duplicates inside the batch itself
        k = (r["source"], r["external_id"])
        if r["external_id"] and k in seen:
            continue
        seen.add(k)
        unique.append(r)
    inserted = updated = 0
    for r in unique:
        stmt = pg_insert(Vital).values(**r)
        if r["source"] == "healthkit" and r["external_id"]:
            # Apple Health revises a bucket after it was first read (a watch syncs late, a night of sleep grows),
            # so the same id with a new value corrects the row instead of being thrown away.
            stmt = stmt.on_conflict_do_update(
                constraint="uq_vital_external",
                set_={"value": stmt.excluded.value, "value2": stmt.excluded.value2, "measured_at": stmt.excluded.measured_at},
                where=(Vital.value.is_distinct_from(stmt.excluded.value) | Vital.measured_at.is_distinct_from(stmt.excluded.measured_at)
                       | Vital.value2.is_distinct_from(stmt.excluded.value2)),
            ).returning(text("(xmax = 0)"))
            row = (await session.execute(stmt)).first()
            if row is not None:
                inserted += 1 if row[0] else 0
                updated += 0 if row[0] else 1
        else:
            inserted += (await session.execute(stmt.on_conflict_do_nothing(constraint="uq_vital_external"))).rowcount or 0
    if principal.role == "patient" and any(r["source"] == "healthkit" for r in unique):
        p.health_synced_at = utcnow()   # server side sync time, survives an app reinstall
    if principal.role == "patient":
        await _flag_recent(session, p, unique)
    await session.commit()
    return ok({"received": len(rows), "inserted": inserted, "updated": updated, "duplicates": len(rows) - inserted - updated,
               "keyed": len(keyed), "synced_at": p.health_synced_at})


@router.post("", status_code=201)
async def add_one(patient_id: str, body: VitalIn, principal: Principal = Depends(current_principal),
                  session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "vitals")
    v = Vital(**_values(p.id, body, principal.role))
    session.add(v)
    if principal.role == "patient":
        await _flag_recent(session, p, [_values(p.id, body, "patient")])
    await session.commit()
    return ok(d(v))


@router.get("")
async def list_vitals(patient_id: str, type: str | None = Query(None), days: int = Query(30, ge=1, le=365),
                      limit: int = Query(200, ge=1, le=1000), principal: Principal = Depends(current_principal),
                      session: AsyncSession = Depends(get_session)):
    if type is not None and type not in SPEC:
        raise ValidationError("INVALID_VITAL_TYPE", f"Unknown type. Use one of: {', '.join(sorted(SPEC))}")
    p = await authorize(session, principal, patient_id, "read", "vitals")
    q = select(Vital).where(Vital.patient_id == p.id, Vital.measured_at >= utcnow() - timedelta(days=days))
    if type:
        q = q.where(Vital.type == type)
    rows = (await session.scalars(q.order_by(Vital.measured_at.desc()).limit(limit))).all()
    await session.commit()
    return ok([d(v) for v in rows], {"count": len(rows)})


@router.get("/steps/daily")
async def steps_daily(patient_id: str, days: int = Query(14, ge=1, le=90), principal: Principal = Depends(current_principal),
                      session: AsyncSession = Depends(get_session)):
    """Steps per clinic local day (Asia/Kolkata): the sum of that day's hourly totals. A day with no data is absent."""
    p = await authorize(session, principal, patient_id, "read", "vitals")
    rows = (await session.scalars(select(Vital).where(Vital.patient_id == p.id, Vital.type == "steps",
                                                      Vital.measured_at >= utcnow() - timedelta(days=days + 1))
                                  .order_by(Vital.measured_at))).all()
    await session.commit()
    out = daily_steps(rows)[-days:]
    return ok(out, {"count": len(out), "timezone": "Asia/Kolkata", "latest_sample_at": rows[-1].measured_at if rows else None})


@router.get("/summary")
async def summary(patient_id: str, principal: Principal = Depends(current_principal),
                  session: AsyncSession = Depends(get_session)):
    """Latest reading per type, 7 day average and how many readings were out of range."""
    p = await authorize(session, principal, patient_id, "read", "vitals")
    since = utcnow() - timedelta(days=7)
    rows = (await session.scalars(select(Vital).where(Vital.patient_id == p.id, Vital.measured_at >= since)
                                  .order_by(Vital.measured_at.desc()))).all()
    await session.commit()
    out: dict[str, dict] = {}
    for v in rows:
        e = out.setdefault(v.type, {"type": v.type, "unit": v.unit, "latest": None, "n": 0, "sum": 0.0, "abnormal": 0})
        if e["latest"] is None:
            e["latest"] = d(v)
        e["n"] += 1
        e["sum"] += v.value
        e["abnormal"] += 0 if flag(v.type, v.value, v.value2) == "normal" else 1
    result = [{"type": e["type"], "unit": e["unit"], "latest": e["latest"], "readings_7d": e["n"],
               "avg_7d": round(e["sum"] / e["n"], 1), "abnormal_7d": e["abnormal"]} for e in out.values()]
    return ok(sorted(result, key=lambda r: r["type"]))
