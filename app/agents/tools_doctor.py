"""Doctor tools. Every one that names a patient goes through authorize(), so no grant means no data. The engines decide, this layer only quotes them."""
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.agents import brief
from app.agents.toolkit import Ctx, Fact, ToolResult, clean, tool
from app.db import utcnow
from app.models import AccessGrant, AgentAction, Appointment, Consult, LabResult, Patient, PatientMessage, Prescription, User
from app.patients.access import authorize
from app.core.errors import ValidationError
from app.procedures import service as proc_service
from app.safety import engine

CARD_MINUTES = 10


class SearchIn(BaseModel):
    query: str = Field(default="", max_length=80)


class PatientIn(BaseModel):
    patient_id: str = Field(max_length=40)


class InteractionIn(BaseModel):
    drugs: list[str] = Field(min_length=1, max_length=8)
    patient_id: str = Field(max_length=40)


class ConsultIn(BaseModel):
    consult_id: str = Field(max_length=40)


class DryCheckIn(BaseModel):
    patient_id: str = Field(max_length=40)
    procedure_id: str = Field(max_length=40)


class NoneIn(BaseModel):
    pass


class DraftIn(BaseModel):
    patient_id: str = Field(max_length=40)
    medicine: str = Field(min_length=2, max_length=120)
    dose_text: str | None = Field(default=None, max_length=60)
    times: list[str] = Field(default=[], max_length=6)
    duration_days: int | None = Field(default=None, ge=1, le=365)
    instructions: str | None = Field(default=None, max_length=300)


async def granted(ctx: Ctx, scope: str = "read") -> list[tuple[Patient, User, AccessGrant]]:
    now = utcnow()
    gs = (await ctx.session.scalars(select(AccessGrant).where(AccessGrant.grantee_user_id == ctx.principal.user_id, AccessGrant.revoked_at.is_(None), AccessGrant.expires_at > now))).all()
    out, seen = [], set()
    for g in gs:
        if scope not in (g.scopes or []) or g.patient_id in seen:
            continue
        seen.add(g.patient_id)
        p = await ctx.session.get(Patient, g.patient_id)
        u = await ctx.session.get(User, p.user_id) if p else None
        if p and u:
            out.append((p, u, g))
    return out


@tool("patient_search", "Find a patient by name among the patients who have given you access. Use it only to get the patient id for the next tool. The id is for tools only: never say it to the doctor.", "doctor", SearchIn)
async def patient_search(ctx: Ctx, a: SearchIn) -> ToolResult:
    q = a.query.lower().split()
    rows = [(p, u, g) for p, u, g in await granted(ctx) if not q or any(w in (u.name or "").lower() for w in q)]
    out = []
    for p, u, _g in rows[:8]:
        f = Fact.of(f"{u.name or 'Unnamed'} has given you access.", "patient", p.id, u.name or "patient")
        f.internal = f"patient_id={p.id}. This only confirms access and has NO record data: now call patient_overview (or another tool) with this patient_id before answering"  # the model needs it for the next tool. The doctor sees the name only
        out.append(f)
    return ToolResult(out)


@tool("pre_visit_brief", "The pre-visit brief for one patient: what changed, counted from the record.", "doctor", PatientIn)
async def pre_visit_brief(ctx: Ctx, a: PatientIn) -> ToolResult:
    p = await authorize(ctx.session, ctx.principal, a.patient_id, "read", "agent_brief")
    b = await brief.build(ctx.session, p)
    F = lambda text, c: Fact.of(text, c["type"], c["id"], text.split(":")[0][:40])  # noqa: E731
    out = [F(f"Patient {b['patient']['name']}, age {b['patient']['age']}, {b['patient']['sex'] or 'sex not recorded'}.", b["patient"]["cite"])]
    out += [F(f"Allergy: {x['text']}.", x["cite"]) for x in b["allergies"]]
    out += [F(f"Condition: {x['text']}.", x["cite"]) for x in b["conditions"]]
    out += [F(f"Medicine {x['text']}: took {x['taken']} of {x['expected_doses']} expected doses in {b['window_days']} days.", x["cite"]) for x in b["medicines"]]
    out += [F(f"{x['type'].replace('_', ' ').capitalize()} latest {x['last']}, marked {x['flag']}.", x["cite"]) for x in b["vitals"]]
    out += [F(f"Lab {x['text']}, marked {x['flag']}.", x["cite"]) for x in b["labs"][:6]]
    out += [F(f"Open item: {x['text']} ({x['status']}{', overdue' if x['overdue'] else ''}).", x["cite"]) for x in b["open_care"][:5]]
    if b["labs_waiting_review"]:
        out.append(Fact.of(f"{b['labs_waiting_review']} lab value(s) wait for review and are not counted above.", "patient", p.id, "labs waiting"))
    return ToolResult(out, [b["note"]])


@tool("interaction_check", "Check named medicines against the patient's medicines and allergies with the safety engine.", "doctor", InteractionIn)
async def interaction_check(ctx: Ctx, a: InteractionIn) -> ToolResult:
    p = await authorize(ctx.session, ctx.principal, a.patient_id, "read", "agent_interaction")
    res = await engine.check(ctx.session, p.id, [engine.Item(d, None, None, []) for d in a.drugs])
    out = [Fact.of(f"{x['severity'].upper()} {x['code']}: {x['drug']}" + (f" with {x['other']}" if x['other'] else "") + f". {x['message']}", "safety", x["key"], x["code"], True) for x in res["alerts"]]
    out.append(Fact.of(f"Checked: {', '.join(res['checked']) or 'nothing recognised'} against {', '.join(res['active']) or 'no current medicines'} and recorded allergies.", "safety", "checked", "scope", True))
    cov = [f"{c['drug']}: {c['level']} check, matched via {c['via']}." for c in res.get("coverage", []) if isinstance(c, dict) and {"drug", "level", "via"} <= set(c)]
    return ToolResult(out, [*cov[:6], "No alert is not a clearance. " + res["disclaimer"]], deterministic=True)


@tool("procedure_check", "Run the pre-procedure safety check for a consult. The rules decide, the assistant only quotes them.", "doctor", ConsultIn)
async def procedure_check(ctx: Ctx, a: ConsultIn) -> ToolResult:
    c = await proc_service.get_consult(ctx.session, a.consult_id, ctx.principal.user)
    p = await authorize(ctx.session, ctx.principal, str(c.patient_id), "read", "agent_procedure_check")
    u = await ctx.session.get(User, p.user_id)
    r = await proc_service.run_check(ctx.session, c, p, ctx.principal.user, (u.preferred_language if u else "en") or "en")
    out = []
    for f in r["findings"]:
        src = f["sources"][0] if f["sources"] else {"type": "procedure_check", "id": str(r["id"]), "label": r["procedure"]}
        out.append(Fact.of(f"{f['severity'].upper().replace('_', ' ')}: {f['title']}. {f['why']}" + ("" if f['rule_id'] in f['why'] else f" Rule {f['rule_id']}."), src["type"], src["id"], src["label"], True))
    if not out:
        out.append(Fact.of(f"Nothing found in the data we have for {r['procedure']}.", "procedure_check", r["id"], r["procedure"], True))
    cov = r["coverage"]
    notes = [f"Summary: {r['summary']}.", *[f"Not checked: {x}" for x in cov.get("not_checked", [])], *([cov["statement"]] if cov.get("statement") else []),
             "Rules not clinician reviewed. " + r["notice"]]
    return ToolResult(out, notes, deterministic=True)


@tool("procedure_dry_check", "Check a named procedure against one patient's record without saving anything. The rules decide, the assistant only quotes them.", "doctor", DryCheckIn)
async def procedure_dry_check(ctx: Ctx, a: DryCheckIn) -> ToolResult:
    from types import SimpleNamespace
    from app.procedures import catalogue
    from app.procedures.rules import evaluate
    proc = catalogue.BY_ID.get(a.procedure_id)
    if proc is None:
        raise ValidationError("PROCEDURE_UNKNOWN", "That procedure is not in the catalogue.")
    p = await authorize(ctx.session, ctx.principal, a.patient_id, "read", "agent_procedure_check")
    facts = await proc_service.facts_for(ctx.session, p, SimpleNamespace(body_area=None))
    r = evaluate(proc, facts)
    out = []
    for f in r["findings"]:
        src = f["sources"][0] if f["sources"] else {"type": "procedure", "id": proc["id"], "label": proc["name"]}
        out.append(Fact.of(f"{f['severity'].upper().replace('_', ' ')}: {f['title']}. {f['why']}", src["type"], src["id"], src["label"], True))
    if not out:
        out.append(Fact.of(f"Nothing found in the data we have for {proc['name']}.", "procedure", proc["id"], proc["name"], True))
    cov = r["coverage"]
    notes = [f"Summary: {r['summary']}.", *[f"Not checked: {x}" for x in cov.get("not_checked", [])], *([cov["statement"]] if cov.get("statement") else []),
             "Nothing was saved. Open a consult to plan this procedure, record reasons and ask the patient to confirm.", "Rules not clinician reviewed."]
    return ToolResult(out, notes, deterministic=True)


@tool("results_waiting", "Lab values waiting for your review, for patients who have given you access.", "doctor", NoneIn)
async def results_waiting(ctx: Ctx, a: NoneIn) -> ToolResult:
    out = []
    for p, u, g in await granted(ctx):
        n = await ctx.session.scalar(select(func.count()).select_from(LabResult).where(LabResult.patient_id == p.id, LabResult.status == "draft")) or 0
        if n:
            out.append(Fact.of(f"{u.name}: {n} lab value(s) waiting for review.", "patient", p.id, u.name or "patient"))
    return ToolResult(out)


@tool("draft_order", "Propose adding a medicine to the patient's draft prescription. Nothing changes until the doctor confirms the card.", "doctor", DraftIn, scope="write")
async def draft_order(ctx: Ctx, a: DraftIn) -> ToolResult:
    p = await authorize(ctx.session, ctx.principal, a.patient_id, "write", "agent_draft_order")
    u = await ctx.session.get(User, p.user_id)
    res = await engine.check(ctx.session, p.id, [engine.Item(a.medicine, None, a.dose_text, a.times)])
    warn = [f"{x['severity'].upper()}: {clean(x['message'], 200)}" for x in res["alerts"] if x["code"] not in ("INCOMPLETE",)]
    rx = await ctx.session.scalar(select(Prescription).where(Prescription.patient_id == p.id, Prescription.doctor_user_id == ctx.principal.user_id, Prescription.status == "draft").order_by(Prescription.created_at.desc()).limit(1))
    dose = " ".join(x for x in (clean(a.medicine, 120), clean(a.dose_text or "", 60), ", ".join(a.times)) if x)
    where = "the existing draft prescription" if rx else "a new draft prescription"
    row = AgentAction(user_id=ctx.principal.user_id, patient_id=p.id, kind="rx_item", summary=f"Add {dose} to {where} for {u.name}",
                      payload={"medicine": clean(a.medicine, 120), "dose_text": clean(a.dose_text, 60) if a.dose_text else None, "times": a.times, "duration_days": a.duration_days,
                               "instructions": clean(a.instructions, 300) if a.instructions else None},
                      will_change=[f"Adds one medicine line to {where}. The prescription stays a draft: you still review and sign it.", *(warn or ["Safety engine: no alert found. That is not a clearance."])],
                      expires_at=utcnow() + timedelta(minutes=CARD_MINUTES))
    ctx.session.add(row)
    await ctx.session.flush()
    card = card_of(row)
    return ToolResult([Fact.of(f"Proposed, not applied yet: {row.summary}. Safety engine: {' '.join(w.rstrip('.') + '.' for w in warn) if warn else 'no alert found, which is not a clearance.'} Confirm the card to apply it.", "agent_action", row.id, "draft order", True)], card=card, deterministic=True)


def card_of(a: AgentAction) -> dict:
    return {"id": str(a.id), "summary": a.summary, "will_change": a.will_change, "expires_at": a.expires_at, "status": a.status, "undo_seconds": 5,
            "note": "Staged only. Confirm to apply. You can undo for 5 seconds after."}


@tool("my_day", "The doctor's own day: consults, appointments, lab values waiting and unsent patient messages. Counts only, no patient is named.", "doctor", NoneIn)
async def my_day(ctx: Ctx, a: NoneIn) -> ToolResult:
    tz = ZoneInfo("Asia/Kolkata")
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    end, me = start + timedelta(days=1), ctx.principal.user_id
    count = lambda *cond: ctx.session.scalar(select(func.count()).select_from(cond[0]).where(*cond[1:]))  # noqa: E731
    consults = await count(Consult, Consult.doctor_user_id == me, Consult.started_at >= start, Consult.started_at < end) or 0
    active = await count(Consult, Consult.doctor_user_id == me, Consult.status == "active") or 0
    appts = (await ctx.session.scalars(select(Appointment).where(Appointment.doctor_user_id == me, Appointment.starts_at >= start, Appointment.starts_at < end,
                                                               Appointment.status != "cancelled").order_by(Appointment.starts_at))).all()
    done = sum(1 for x in appts if x.status in ("done", "checked_in"))
    unsent = await count(PatientMessage, PatientMessage.doctor_user_id == me, PatientMessage.status == "draft") or 0
    waiting = 0
    for p, _u, _g in await granted(ctx):
        waiting += await count(LabResult, LabResult.patient_id == p.id, LabResult.status == "draft") or 0
    nxt = next((x for x in appts if x.status == "booked" and x.starts_at > datetime.now(tz)), None)
    lines = [f"Consults started today: {consults}" + (f", {active} still open" if active else "") + ".",
             f"Appointments today: {len(appts)}, {done} seen" + (f", next at {nxt.starts_at.astimezone(tz).strftime('%H:%M')}" if nxt else "") + ".",
             f"Lab values waiting for your review: {waiting}.", f"Patient messages drafted and not sent: {unsent}."]
    return ToolResult([Fact.of(x, "doctor_day", me, "Your day") for x in lines])
