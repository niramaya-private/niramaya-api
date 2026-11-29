"""What part of the record a doctor's question is about, and the tidy answer built from just those facts.
Deterministic: no model decides this. English text only (the harness translates other languages to English first)."""
import re

from app.agents.tools_overview import TOPICS

WORDS = {
    "allergies": ["allergy", "allergies", "allergic", "allergen", "allergens"],
    "conditions": ["condition", "conditions", "disease", "diseases", "illness", "illnesses", "diagnosis", "diagnoses", "disorder", "disorders", "ailment", "ailments", "suffering", "problems", "sickness"],
    "medicines": ["medicine", "medicines", "medication", "medications", "drug", "drugs", "tablet", "tablets", "pill", "pills", "prescribed", "taking"],
    "vitals": ["vitals", "vital", "blood pressure", "bp", "heart rate", "pulse", "weight", "glucose", "sugar", "oxygen", "spo2", "temperature"],
    "labs": ["lab", "labs", "test results", "lab results", "hba1c", "cholesterol", "creatinine", "haemoglobin", "hemoglobin", "thyroid", "tsh", "egfr"],
    "open_items": ["open items", "pending items", "follow up", "follow-up", "care plan", "overdue", "to do"],
    "last_visit": ["last visit", "previous visit", "last prescription"],
}
BRIEF = re.compile(r"\b(brief|pre-?visit|previsit|summary|summari[sz]e|overview|prepare|recap|history|everything|all about|full)\b", re.I)
RUNDOWN = re.compile(r"\b(rundown|run down|run-down|snapshot|at a glance|quick look|quick summary|short summary|tell me about|who is|what do we know)\b", re.I)
COMPLEX = re.compile(r"\b(interact\w*|safe|safety|unsafe|together|combine\w*|compare|trend|why|should|can i|could|procedure|surgery|draft|prescribe|order|message|remind\w*|since|between|change\w*|risk|worse|better|improv\w*)\b", re.I)


UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|\b[0-9a-f]{8}-\.\.\.", re.I)


def topics_in(q: str) -> list[str]:
    low = q.lower()
    return [t for t in TOPICS if any(re.search(rf"\b{re.escape(w)}\b", low) for w in WORDS[t])]


def fast_topics(q: str) -> list[str] | None:
    """Topics when the question is a plain scoped read (no brief, no judgement, short). None means let the model handle it."""
    if len(q.split()) > 30 or BRIEF.search(q) or COMPLEX.search(q):
        return None
    t = topics_in(q)
    if not t and RUNDOWN.search(q):  # "a quick rundown of this patient": the four things a doctor wants first, composed from the record
        return [x for x in ("allergies", "conditions", "medicines", "open_items") if x in TOPICS]
    return t or None


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def compose(facts: list, subject: str) -> list[tuple[str, list[int]]]:
    """One sentence per topic, each citing every fact it is built from. facts: [(tool, Fact)] in order. Returns [(sentence, [fact numbers])]."""
    by: dict[str, list[tuple[int, object]]] = {}
    for i, (tool, f) in enumerate(facts):
        if tool == "patient_overview" and f.topic:
            by.setdefault(f.topic, []).append((i + 1, f))
    out: list[tuple[str, list[int]]] = []
    who = subject or "The patient"
    first = True
    for t in TOPICS:
        rows = by.get(t)
        if not rows:
            continue
        ids = [i for i, _ in rows]
        items = [f.item for _, f in rows if f.item]
        empty = [f.text for _, f in rows if not f.item]
        waiting = [f.item for _, f in rows if f.item and "waiting for review" in f.item]
        items = [x for x in items if x not in waiting]
        if t == "allergies":
            s = f"{who} has {len(items)} recorded {'allergy' if len(items) == 1 else 'allergies'}: {_join(items)}." if items else empty[0]
        elif t == "conditions":
            s = (f"{who} has {len(items)} recorded medical condition{'' if len(items) == 1 else 's'} (diseases): {_join(items)}." if first else f"Medical conditions (diseases) on record: {_join(items)}.") if items else empty[0]
        elif t == "medicines":
            s = (f"Current medicines: {_join(items)}." if not first else f"{who} is on: {_join(items)}.") if items else empty[0]
        elif t == "vitals":
            s = f"Latest vitals: {_join(items)}." if items else empty[0]
        elif t == "labs":
            s = (f"Latest confirmed labs: {_join(items)}." if items else empty[0])
            if waiting:
                s += " " + waiting[0][0].upper() + waiting[0][1:] + "."
        elif t == "open_items":
            s = f"Open items: {_join(items)}." if items else empty[0]
        else:
            s = f"{who}'s " + items[0] + "." if items else empty[0]
        out.append((s, ids))
        first = False
    return out


def fallback(facts: list, q: str, cap: int = 8, skip_tools=("patient_search",)) -> list[tuple[str, list[int]]]:
    """When the model's wording is dropped: only facts from tools that answer the question, ranked by how well they match it, at most cap.
    A fact that carries an id is never shown."""
    topics = topics_in(q)
    qw = set(re.findall(r"[a-z0-9]{3,}", q.lower()))
    scored = []
    for i, (tool, f) in enumerate(facts):
        if tool in skip_tools or f.verbatim or UUID.search(f.text):
            continue
        s = 3 if f.topic and f.topic in topics else 0
        s += sum(1 for w in set(re.findall(r"[a-z0-9]{3,}", f.text.lower())) if w in qw)
        scored.append((s, i, f))
    if topics:
        matched = [x for x in scored if x[0] >= 3]
        scored = matched or scored
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [(f.text, [i + 1]) for _, i, f in sorted(scored[:cap], key=lambda x: x[1])]
