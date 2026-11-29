"""Deterministic routing from a message to at most four tools. No model decides which data to read."""
import re

from sqlalchemy import select

from app.agents.smalltalk import FILLER
from app.agents.toolkit import Ctx
from app.agents.tools_doctor import granted
from app.clinical.vitals import SPEC
from app.drugs.catalog import scan_text
from app.models import Consult

MAX_TOOLS = 4
VITAL_WORDS = {"blood_pressure": ["blood pressure", "bp", "pressure"], "blood_glucose": ["sugar", "glucose"], "heart_rate": ["heart rate", "pulse"], "weight": ["weight"],
               "spo2": ["oxygen", "spo2"], "temperature": ["temperature", "fever"]}
LAB_WORDS = ["lab", "test", "result", "report", "hba1c", "cholesterol", "creatinine", "haemoglobin", "hemoglobin", "thyroid", "tsh", "egfr", "platelet", "inr", "sugar level"]


def has(q: str, words) -> bool:
    return any(re.search(rf"\b{re.escape(w)}\b", q) for w in words)


REFERS_BACK = re.compile(r"\b(those|these|that|them|it|same|both|again|combination|above|earlier|previous)\b", re.I)
OWN_DAY = ["my day", "my schedule", "my clinic", "my morning", "my afternoon", "day so far"]
DAY_WORDS = [*OWN_DAY, "today", "so far"]
SUMMARY_WORDS = ["summary", "summarise", "summarize", "overview", "recap", "how is", "how's", "what happened", "what is left", "what's left", "status"]


def follow_up_query(q: str, prior: str) -> str:
    """A very short follow up borrows the last question only when it is short (8 words or fewer) and points back at it ("those drugs again", "what about that"). Otherwise the current
    message alone decides, so "thanks" or an unrelated question never inherits the medicines of an earlier safety check."""
    return f"{prior} {q}" if prior and len(q.split()) <= 8 and REFERS_BACK.search(q) else q


def patient_plan(message: str) -> list[tuple[str, dict]]:
    q = message.lower()
    plan: list[tuple[str, dict]] = []
    if has(q, ["next dose", "when do i take", "when should i take", "due", "next tablet", "next pill"]) or ("when" in q and has(q, ["dose", "medicine", "tablet", "pill"])):
        plan.append(("next_dose", {}))
    elif has(q, ["medicine", "medicines", "medication", "medications", "tablet", "tablets", "pill", "pills", "taking", "prescribed", "dose", "drug", "drugs"]):
        plan.append(("medicines", {}))
    if has(q, ["appointment", "appointments", "booked", "booking", "schedule", "next visit"]):
        plan.append(("appointments", {}))
    if has(q, LAB_WORDS):
        plan.append(("lab_result", {"name": message}))
    if has(q, ["summary", "last visit", "visit summary", "doctor say", "doctor said", "doctor wrote", "diagnosis"]):
        plan.append(("visit_summary", {}))
    for t, words in VITAL_WORDS.items():
        if t in SPEC and has(q, words):
            plan.append(("vitals_trend", {"type": t}))
            break
    if has(q, ["care plan", "advice", "follow up", "follow-up", "what should i do", "to do", "tests i need"]):
        plan.append(("care_plan", {}))
    if not plan:
        plan.append(("record_search", {"query": message}))
    return plan[:MAX_TOOLS]


async def resolve_patient(ctx: Ctx, message: str, given: str | None):
    """Which patient the doctor means. A given id still goes through authorize() inside the tool. Returns (patient_id, None) or (None, why)."""
    if given:
        return given, None
    q = message.lower()
    rows = await granted(ctx)
    hits = [(p, u) for p, u, _ in rows if u.name and (u.name.lower() in q or any(w in q.split() for w in u.name.lower().split() if len(w) > 2))]
    if len(hits) == 1:
        return str(hits[0][0].id), None
    if len(hits) > 1:
        return None, "More than one patient matches: " + ", ".join(u.name for _, u in hits) + ". Say the full name."
    return None, "I could not find that patient among the people who have given you access right now. Their access may have expired or been revoked: ask them to share their code again, or open their chart first."


async def doctor_plan(ctx: Ctx, message: str, patient_id: str | None, consult_id: str | None) -> tuple[list[tuple[str, dict]], str | None]:
    """Returns (plan, problem). A problem is a plain sentence telling the doctor what to add to the question."""
    q = message.lower()
    plan: list[tuple[str, dict]] = []
    wants_patient = False
    from app.procedures import catalogue
    named = next((x for x in catalogue.PROCEDURES if any(n.lower() in q for n in [x["name"], *x["aliases"]])), None)
    if named is not None:
        pid, why = await resolve_patient(ctx, message, patient_id)
        if not pid:
            return [], why
        return [("procedure_dry_check", {"patient_id": pid, "procedure_id": named["id"]})], None
    if has(q, ["procedure", "surgery", "operate", "operation", "anaesthesia", "anesthesia", "pre-op", "preop", "contrast"]):
        wants_patient = True
        pid, why = await resolve_patient(ctx, message, patient_id)
        cid = consult_id
        if cid is None and pid:
            import uuid
            try:
                c = await ctx.session.scalar(select(Consult).where(Consult.doctor_user_id == ctx.principal.user_id, Consult.patient_id == uuid.UUID(pid), Consult.planned_procedure.is_not(None)).order_by(Consult.started_at.desc()).limit(1))
            except ValueError:
                c = None
            cid = str(c.id) if c else None
        if cid is None:
            return [], why or "There is no consult with a planned procedure for this patient. Set the plan on the consult first, then ask again."
        plan.append(("procedure_check", {"consult_id": cid}))
        return plan, None
    if has(q, SUMMARY_WORDS) and (has(q, OWN_DAY) or (has(q, DAY_WORDS) and not patient_id and not consult_id)):
        named_patient = [u for _p, u, _g in await granted(ctx) if u.name and u.name.lower() in q]
        if not named_patient:  # about the doctor's own day, not about a patient: use the doctor's own data
            return [("my_day", {}), ("results_waiting", {})], None
    drugs = [d.generic for d, *_ in scan_text(message)]
    if has(q, ["draft", "prescribe", "add", "order", "start"]) and drugs and not has(q, ["interact", "interaction"]):
        pid, why = await resolve_patient(ctx, message, patient_id)
        if not pid:
            return [], why
        dose = re.search(r"(\d+(?:\.\d+)?\s*(?:mg|mcg|g))\b", message, re.I)
        times = ["08:00", "20:00"] if re.search(r"twice|bd|bid", q) else ["08:00", "14:00", "20:00"] if re.search(r"thrice|three times|tds", q) else ["08:00"]
        return [("draft_order", {"patient_id": pid, "medicine": drugs[0], "dose_text": dose.group(1) if dose else None, "times": times})], None
    if drugs and has(q, ["interact", "interaction", "together", "combine", "with", "safe", "check", "conflict"]):
        pid, why = await resolve_patient(ctx, message, patient_id)
        if not pid:
            return [], why
        return [("interaction_check", {"drugs": list(dict.fromkeys(drugs))[:8], "patient_id": pid})], None
    from app.agents import scope
    narrow = scope.fast_topics(message)
    if narrow:  # a plain question about allergies, conditions, medicines and so on: the narrow tool, never the whole brief
        pid, why = await resolve_patient(ctx, message, patient_id)
        if not pid:
            return [], why
        return [("patient_overview", {"patient_id": pid, "topics": narrow})], None
    if has(q, ["brief", "pre-visit", "previsit", "pre visit", "summary", "summarise", "summarize", "prepare", "history", "overview", "about"]):
        pid, why = await resolve_patient(ctx, message, patient_id)
        if not pid:
            return [], why
        plan.append(("pre_visit_brief", {"patient_id": pid}))
    if has(q, ["waiting", "pending", "unreviewed", "to review", "results"]):
        plan.append(("results_waiting", {}))
    if not plan and (has(q, ["find", "search", "who", "patient", "patients", "list"]) or not wants_patient):
        words = [w for w in re.findall(r"[a-z]{3,}", q) if w not in ("find", "search", "who", "patient", "patients", "list", "the", "for", "show", "give", "all", "has", "have", "can", "you") and w not in FILLER]
        if words:
            plan.append(("patient_search", {"query": " ".join(words)[:80]}))
    return plan[:MAX_TOOLS], None


async def doctor_extra_plan(ctx: Ctx, message: str, patient_id: str | None) -> tuple[list[tuple[str, dict]] | None, str | None]:
    """Offline routing for the phase 18 tools: device data and a staged patient message. (None, None) means neither was asked."""
    q = message.lower()
    msg_words = has(q, ["message", "notify", "remind", "reminder", "tell the patient", "send"]) and has(q, ["patient", "message", "remind", "reminder"]) and not has(q, ["interact", "interaction", "procedure"])
    if msg_words and (":" in message or has(q, ["reminder", "remind"])):
        pid, why = await resolve_patient(ctx, message, patient_id)
        if not pid:
            return [], why
        body = message.split(":", 1)[1].strip() if ":" in message else "Please take your medicines on time and contact the clinic if you have any questions."
        if len(body) < 2:
            return [], "Write the message after a colon, for example: message Asha: please book your follow up."
        kind = "reminder" if has(q, ["remind", "reminder"]) else "note"
        return [("draft_patient_message", {"patient_id": pid, "title": "A note from your doctor" if kind == "note" else "A reminder from your doctor", "body": body[:1000], "kind": kind})], None
    if has(q, ["vitals", "vital", "heart rate", "pulse", "blood pressure", "glucose", "sugar", "steps", "device", "devices", "synced", "sync", "monitoring", "readings"]):
        pid, why = await resolve_patient(ctx, message, patient_id)
        if not pid:
            return [], why
        t = next((k for k, words in VITAL_WORDS.items() if has(q, words)), None)
        return [("patient_vitals", {"patient_id": pid, **({"type": t} if t in SPEC else {})})], None
    return None, None
