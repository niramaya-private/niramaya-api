"""Pure generators: time helpers, lab draws, daily vitals and dose events. No database here."""
import math
import random
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Kolkata")
MONTH = 30.44


def interp(wp: list, m: float) -> float:
    """Value at m months ago from waypoints [(months ago, value)], linear, flat outside."""
    pts = sorted(wp, key=lambda x: -x[0])
    if m >= pts[0][0]:
        return pts[0][1]
    if m <= pts[-1][0]:
        return pts[-1][1]
    for (m1, v1), (m2, v2) in zip(pts, pts[1:]):
        if m2 <= m <= m1:
            return v2 + (v1 - v2) * ((m - m2) / (m1 - m2)) if m1 != m2 else v1
    return pts[-1][1]


def ago(now: datetime, months: float) -> datetime:
    return now - timedelta(days=months * MONTH)


def workday(dt: datetime, rng: random.Random, start_h=9, end_h=16) -> datetime:
    """Move to the previous weekday and a clinic hour in IST."""
    d = dt.astimezone(TZ)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return datetime.combine(d.date(), time(rng.randint(start_h, end_h), rng.choice([0, 10, 20, 30, 40, 50])), tzinfo=TZ)


def at(day: date, hhmm: str) -> datetime:
    return datetime.combine(day, time.fromisoformat(hhmm), tzinfo=TZ)


def flag_for(v, lo, hi) -> str:
    if lo is None and hi is None:
        return "unknown"
    if lo is not None and v < lo:
        return "low"
    if hi is not None and v > hi:
        return "high"
    return "normal"


# ---------- labs ----------
def lab_draws(panel: dict, now: datetime, rng: random.Random, months_back=24.0) -> list[dict]:
    """Every draw of one panel: [{m, when, values: [{analyte, value, unit, lo, hi, flag}]}] oldest first."""
    out, m, i = [], panel["offset"], 0
    draws = []
    while m <= months_back - 0.3:
        draws.append(m)
        m += panel["every"]
    for idx, m in enumerate(sorted(draws, reverse=True)):
        when = workday(ago(now, m + rng.uniform(-0.2, 0.2)), rng, 7, 11)
        if when > now - timedelta(days=2):
            when = now - timedelta(days=3)
        vals = []
        for t in panel["tracks"]:
            v = interp(t["wp"], m) + rng.gauss(0, t["sd"])
            ov = panel["ovr"].get(len(draws) - 1 - idx, {}).get(t["analyte"])
            v = ov if ov is not None else max(v, 0)
            v = round(v, t["dec"]) if t["dec"] else int(round(v))
            vals.append(dict(analyte=t["analyte"], value=v, unit=t["unit"] or None, lo=t["lo"], hi=t["hi"], flag=flag_for(v, t["lo"], t["hi"])))
        out.append(dict(m=m, when=when, panel=panel["name"], values=vals))
    return out


# ---------- vitals ----------
def _illness_factor(d: int, episodes: list) -> float:
    """0 when well, up to 1 on the first day of an illness lasting a few days (d = days ago)."""
    for m, length in episodes:
        start = int(m * MONTH)
        if start - length < d <= start:
            return (d - (start - length)) / length
    return 0.0


def vitals_rows(pid: uuid.UUID, idx: int, v: dict, now: datetime, rng: random.Random, days=730) -> list[dict]:
    rows: list[dict] = []
    gaps = [(rng.randint(10, days - 20), rng.randint(3, 11)) for _ in range(4)]
    smooth = {k: 0.0 for k in ("hr", "bp", "glu", "steps", "sleep")}

    def ar(k, sd, rho=0.6):
        smooth[k] = rho * smooth[k] + rng.gauss(0, sd)
        return smooth[k]

    def put(t, val, val2, when, source, k=0, unit=None):
        from app.clinical.vitals import SPEC
        rows.append(dict(id=uuid.uuid4(), patient_id=pid, type=t, value=round(val, 1), value2=round(val2) if val2 is not None else None, unit=SPEC[t][0], measured_at=when, source=source,
                         external_id=f"th-{idx}-{t}-{d}-{k}", created_at=when + timedelta(minutes=rng.randint(1, 6))))

    for d in range(days, -1, -1):
        day = (now - timedelta(days=d)).astimezone(TZ).date()
        m = d / MONTH
        if any(a - n <= d <= a for a, n in gaps):  # phone off, holiday, a bad week
            continue
        doy = day.timetuple().tm_yday
        winter = math.cos(2 * math.pi * (doy - 15) / 365)
        sick = _illness_factor(d, v["illness"])
        weekend = day.weekday() >= 5

        def stamp(hhmm, jitter=25):
            w = at(day, hhmm) + timedelta(minutes=rng.randint(-jitter, jitter))
            return min(w, now - timedelta(minutes=5))

        if rng.random() > 0.06:  # heart rate, resting and day
            put("heart_rate", v["hr"] + ar("hr", 3) + 10 * sick + rng.gauss(0, 3), None, stamp("13:30", 120), "healthkit")
            if rng.random() < 0.35:
                put("heart_rate", v["hr"] + 4 + rng.gauss(0, 5), None, stamp("19:30", 60), "healthkit", 1)
        if rng.random() > 0.05:
            put("resting_heart_rate", v["rhr"] + ar("hr", 1.5) + 5 * sick + rng.gauss(0, 1.5), None, stamp("06:30", 20), "healthkit")
        if rng.random() > 0.08:
            steps = v["steps"] * (1.12 if weekend else 1.0) * (0.86 if 6 <= day.month <= 8 else 1.0) * (1 - 0.65 * sick) * (1 + ar("steps", 0.12) + rng.gauss(0, 0.08))
            put("steps", max(steps, 400), None, stamp("23:00", 20) if d else now - timedelta(minutes=30), "healthkit")
        if rng.random() > 0.1:
            put("sleep_hours", min(max(v["sleep"] + ar("sleep", 0.5) + (0.7 if weekend else 0) + 0.8 * sick + rng.gauss(0, 0.4), 3.0), 11), None, stamp("07:00", 30), "healthkit")
        flare = v.get("flare") and day.month in v["flare"]
        if rng.random() > 0.12:
            sp = v["spo2"] - (1.8 if flare else 0) - 1.5 * sick + rng.gauss(0, 0.6)
            put("spo2", min(round(sp), 100), None, stamp("21:00", 60), "healthkit")
        per_day = v["bp_per_day"]
        reps = int(per_day) + (1 if rng.random() < per_day - int(per_day) else 0)
        for k in range(reps):
            sy = interp([(a, b) for a, b, _ in v["bp"]], m) + 4 * winter + ar("bp", 3) + rng.gauss(0, 4) + 6 * sick
            di = interp([(a, c) for a, _, c in v["bp"]], m) + 2 * winter + 0.45 * ar("bp", 3) + rng.gauss(0, 3)
            put("blood_pressure", sy, di, stamp("08:00" if k == 0 else "20:30", 40), "manual", k)
        if v.get("glu"):
            if rng.random() > 0.07:
                g = interp(v["glu"], m) + (8 if day.month in (10, 11) else 0) + ar("glu", 7) + rng.gauss(0, 9) + 12 * sick
                put("blood_glucose", g, None, stamp("07:15", 20), "manual")
            if d % 3 == 0:
                put("blood_glucose", interp(v["glu"], m) + 45 + rng.gauss(0, 18), None, stamp("14:30", 30), "manual", 1)
        if rng.random() < 0.42:
            put("weight", interp(v["wt"], m) + rng.gauss(0, 0.35), None, stamp("06:45", 20), "device" if rng.random() < 0.7 else "manual")
        if sick > 0:
            put("temperature", 36.8 + 2.0 * sick + rng.gauss(0, 0.25), None, stamp("18:00", 90), "manual")
        elif rng.random() < 0.012:
            put("temperature", 36.6 + rng.gauss(0, 0.2), None, stamp("10:00", 60), "manual", 2)
    return rows


# ---------- doses ----------
def dose_rows(pid: uuid.UUID, med_id: uuid.UUID, times: list, start: date, end: date | None, adh: float, now: datetime, rng: random.Random, window_days=730) -> list[dict]:
    """Scheduled doses with clustered misses: a calm stretch rarely misses, a bad stretch (travel, illness, a low mood) misses most."""
    if not times:
        return []
    today = now.astimezone(TZ).date()
    first = max(start, today - timedelta(days=window_days))
    last = min(end, today) if end else today
    miss = 1 - adh
    pg = miss * 0.3
    f = min(max((miss - pg) / (0.55 - pg), 0.0), 0.9)
    p_start = f / (5 * (1 - f)) if f > 0 else 0
    bad_left, rows, d = 0, [], first
    while d <= last:
        if bad_left == 0 and rng.random() < p_start:
            bad_left = rng.randint(3, 8)
        p = 0.55 if bad_left > 0 else pg
        bad_left = max(bad_left - 1, 0)
        for t in times:
            when = at(d, t)
            if when > now or rng.random() < 0.015:  # not due yet, or never logged
                continue
            taken = rng.random() >= p
            rows.append(dict(id=uuid.uuid4(), medication_id=med_id, patient_id=pid, scheduled_at=when, status="taken" if taken else "skipped",
                             acted_at=when + timedelta(minutes=rng.randint(1, 45)) if taken else when + timedelta(minutes=rng.randint(60, 240))))
        d += timedelta(days=1)
    return rows
