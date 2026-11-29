"""Steps are stored as hourly totals (the phone sums every source once). A day is the sum of its hours in clinic local time."""
from collections import defaultdict
from datetime import date
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Kolkata")


def daily_steps(rows) -> list[dict]:
    """rows: Vital objects of type steps. Returns oldest first: {date, steps, hours, last_at}. A day with no rows is absent, never zero."""
    by: dict[date, list] = defaultdict(list)
    for v in rows:
        by[v.measured_at.astimezone(TZ).date()].append(v)
    return [{"date": d.isoformat(), "steps": round(sum(x.value for x in vs)), "hours": len(vs), "last_at": max(x.measured_at for x in vs)}
            for d, vs in sorted(by.items())]
