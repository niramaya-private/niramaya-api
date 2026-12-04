"""Strip identifying details from text before it becomes a case memory. Names, phones, emails, ids and dates go.
Dates become relative terms against the visit date. This is a best effort pass over free text, so the caller also builds
memories from structured fields and never from the patient's profile."""
import re
from datetime import date, datetime

MONTHS = {m: i + 1 for i, m in enumerate("january february march april may june july august september october november december".split())}
MON = "|".join(list(MONTHS) + [m[:3] for m in MONTHS])
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?\b")
_DMY = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\b")
_DMON = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({MON})\.?,?(?:\s+(\d{{4}}))?\b", re.I)
_MOND = re.compile(rf"\b({MON})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b", re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_PHONE = re.compile(r"(?<![\w])\+?\d[\d\s().-]{6,}\d(?![\w])")
_ID = re.compile(r"\b(?=[A-Za-z0-9-]*\d{3})(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9-]{5,}\b|\b\d{6,}\b")
_TITLE = re.compile(r"\b(Dr|Doctor|Prof)\.?\s+[A-Z][\w'-]+(?:\s+[A-Z][\w'-]+)?")
_HONOR = re.compile(r"\b(Mr|Mrs|Ms|Miss|Shri|Smt|Sri)\.?\s+[A-Z][\w'-]+(?:\s+[A-Z][\w'-]+)?")
_UNIT_ID = re.compile(r"^\d+(?:mg|mcg|ml|g|kg|iu|mmhg|mg/dl|%)$", re.I)


def _rel(d: date, ref: date) -> str:
    n = (d - ref).days
    if abs(n) > 730:  # far from the visit it is most likely a birth date, which is not kept in any form
        return "[date removed]"
    if n == 0:
        return "on the day of the visit"
    unit, k = ("day", abs(n)) if abs(n) < 14 else (("week", round(abs(n) / 7)) if abs(n) < 60 else ("month", max(1, round(abs(n) / 30))))
    return f"about {k} {unit}{'s' if k != 1 else ''} {'later' if n > 0 else 'earlier'}"


def _safe(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def deidentify(text: str, names: list[str | None], ref: datetime | date | None = None) -> str:
    """names: full names of the patient and doctor. Every part of a name with two or more letters is removed."""
    ref_d = ref.date() if isinstance(ref, datetime) else (ref or date.today())
    t = text or ""
    t = _EMAIL.sub("[email removed]", t)
    t = _UUID.sub("[id removed]", t)

    def iso(m):
        d = _safe(int(m[1]), int(m[2]), int(m[3]))
        return _rel(d, ref_d) if d else "[date removed]"

    def dmy(m):
        y = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
        d = _safe(y, int(m[2]), int(m[1]))
        return _rel(d, ref_d) if d else "[date removed]"

    def dmon(m):
        d = _safe(int(m[3]) if m[3] else ref_d.year, MONTHS[next(k for k in MONTHS if k.startswith(m[2].lower()[:3]))], int(m[1]))
        return _rel(d, ref_d) if d else "[date removed]"

    def mond(m):
        d = _safe(int(m[3]) if m[3] else ref_d.year, MONTHS[next(k for k in MONTHS if k.startswith(m[1].lower()[:3]))], int(m[2]))
        return _rel(d, ref_d) if d else "[date removed]"
    t = _ISO.sub(iso, t)
    t = _DMY.sub(dmy, t)
    t = _DMON.sub(dmon, t)
    t = _MOND.sub(mond, t)
    t = _TITLE.sub("the doctor", t)
    t = _HONOR.sub("the patient", t)
    for full in names:
        for part in sorted({w for w in re.split(r"\s+", (full or "").strip()) if len(w) >= 2}, key=len, reverse=True):
            t = re.sub(rf"(?<!\w){re.escape(part)}('s)?(?!\w)", lambda m: "the patient" + (m[1] or ""), t, flags=re.I)
    t = _ID.sub(lambda m: m[0] if _UNIT_ID.match(m[0]) else "[id removed]", t)
    t = _PHONE.sub(lambda m: m[0] if len(re.sub(r"\D", "", m[0])) < 8 else "[phone removed]", t)
    t = re.sub(r"\b(?:Patient|Mr|Mrs|Ms)\s+(the patient)", r"\1", re.sub(r"\s+", " ", t))
    return re.sub(r"(the patient)(\s+the patient)+", r"\1", t).strip()
