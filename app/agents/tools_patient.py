"""Patient tools. Read only, about the signed in patient only: the patient comes from the token, never from the request."""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import select

from app.agents.toolkit import Ctx, Fact, ToolResult, hide, tool
from app.clinical.vitals import SPEC, flag
from app.db import utcnow
from app.models import Appointment, CareItem, Chunk, DoseEvent, LabResult, Medication, User, Vital, VisitSummary
from app.patients.access import authorize
from app.providers import embed
from app.rag import index
from app.rag.pipeline import content

TZ = ZoneInfo("Asia/Kolkata")


class Empty(BaseModel):
    pass


class LabIn(BaseModel):
    name: str = Field(min_length=2, max_length=160, description="Test name or the sentence that mentions it, for example HbA1c")


class QueryIn(BaseModel):
    query: str = Field(min_length=2, max_length=300)


class VitalIn(BaseModel):
    type: str = Field(max_length=40, description=f"One of: {', '.join(SPEC)}")


async def me(ctx: Ctx, resource: str):
    return await authorize(ctx.session, ctx.principal, "me", "read", resource)


async def _active(ctx: Ctx, p) -> list[Medication]:
    return list((await ctx.session.scalars(select(Medication).where(Medication.patient_id == p.id, Medication.status == "active", Medication.deleted_at.is_(None)).order_by(Medication.name))).all())


@tool("medicines", "List the medicines you are taking now.", "patient", Empty)
async def medicines(ctx: Ctx, a: Empty) -> ToolResult:
    p = await me(ctx, "agent_medicines")
    return ToolResult([Fact.of(f"You are taking {m.name} {m.dose_text}, at {', '.join(m.times)}" + (f". Note: {hide(m.instructions, 160)}" if m.instructions else "") + ".", "medicine", m.id, m.name) for m in await _active(ctx, p)])


@tool("next_dose", "When your next dose of each medicine is due.", "patient", Empty)
async def next_dose(ctx: Ctx, a: Empty) -> ToolResult:
    p = await me(ctx, "agent_next_dose")
    now = datetime.now(TZ)
    today = now.date()
    taken = {(e.medication_id, e.scheduled_at.astimezone(TZ).strftime("%H:%M")) for e in (await ctx.session.scalars(
        select(DoseEvent).where(DoseEvent.patient_id == p.id, DoseEvent.scheduled_at >= utcnow() - timedelta(hours=30)))).all() if e.scheduled_at.astimezone(TZ).date() == today}
    rows = []
    for m in await _active(ctx, p):
        slots = sorted(m.times or [])
        pend = [t for t in slots if t >= now.strftime("%H:%M") and (m.id, t) not in taken]
        if pend:
            rows.append((0, pend[0], m, "today"))
        elif slots:
            rows.append((1, slots[0], m, "tomorrow"))
    rows.sort(key=lambda r: (r[0], r[1]))
    return ToolResult([Fact.of(f"Your next dose of {m.name} {m.dose_text} is at {t} {day}.", "medicine", m.id, m.name) for _, t, m, day in rows[:4]])


@tool("appointments", "Your upcoming appointments.", "patient", Empty)
async def appointments(ctx: Ctx, a: Empty) -> ToolResult:
    p = await me(ctx, "agent_appointments")
    rows = (await ctx.session.scalars(select(Appointment).where(Appointment.patient_id == p.id, Appointment.status.in_(["booked", "checked_in"]), Appointment.starts_at >= utcnow())
                                      .order_by(Appointment.starts_at).limit(3))).all()
    out = []
    for r in rows:
        d = await ctx.session.get(User, r.doctor_user_id)
        out.append(Fact.of(f"Appointment on {r.starts_at.astimezone(TZ).strftime('%d %b %Y at %H:%M')} with {d.name if d else 'your doctor'}" + (f", for {hide(r.reason, 80)}" if r.reason else "") + ".",
                           "appointment", r.id, r.starts_at.astimezone(TZ).strftime("%d %b")))
    return ToolResult(out)


@tool("lab_result", "The latest confirmed value of a lab test.", "patient", LabIn)
async def lab_result(ctx: Ctx, a: LabIn) -> ToolResult:
    p = await me(ctx, "agent_lab_result")
    q = a.name.lower()
    rows = (await ctx.session.scalars(select(LabResult).where(LabResult.patient_id == p.id, LabResult.status != "discarded").order_by(LabResult.created_at.desc()))).all()
    hit = [r for r in rows if r.analyte.lower() in q or any(w in r.analyte.lower() for w in re.findall(r"[a-z0-9]{3,}", q) if w not in ("test", "result", "lab", "report", "what", "was", "the", "last", "latest", "blood", "level"))]
    facts, seen = [], set()
    for r in hit:
        k = r.analyte.lower()
        if k in seen:
            continue
        seen.add(k)
        if r.status == "confirmed":
            facts.append(Fact.of(f"{r.analyte} was {r.value:g} {r.unit or ''}".strip() + f" on {r.created_at.astimezone(TZ).strftime('%d %b %Y')}, marked {r.flag}.", "lab", r.id, r.analyte))
        else:
            facts.append(Fact.of(f"A {r.analyte} value was read from your report but your doctor has not confirmed it yet, so it is not shown.", "lab", r.id, r.analyte))
    return ToolResult(facts)


@tool("visit_summary", "What your doctor wrote down at your last visit.", "patient", Empty)
async def visit_summary(ctx: Ctx, a: Empty) -> ToolResult:
    p = await me(ctx, "agent_visit_summary")
    v = await ctx.session.scalar(select(VisitSummary).where(VisitSummary.patient_id == p.id, VisitSummary.status == "active").order_by(VisitSummary.created_at.desc()).limit(1))
    if v is None:
        return ToolResult()
    return ToolResult([Fact.of(hide(line, 240), "visit_summary", v.id, f"Visit {v.created_at.astimezone(TZ).strftime('%d %b')}") for line in (v.content.get("lines") or [])[:5]])


@tool("record_search", "Search your record for anything else. Answers only from confirmed facts.", "patient", QueryIn)
async def record_search(ctx: Ctx, a: QueryIn) -> ToolResult:
    p = await me(ctx, "agent_record_search")
    await index.sync(ctx.session, p)
    qv = (await embed.embed([a.query]))[0]
    rows = (await ctx.session.execute(select(Chunk, Chunk.embedding.cosine_distance(qv).label("d")).where(Chunk.patient_id == p.id).order_by("d").limit(12))).all()
    qt, scored = content(a.query), []
    for c, d in rows:
        shared = len(qt & content(c.text))
        if shared > 0:
            scored.append((0.5 * (1 - float(d)) + 0.5 * min(1.0, shared / 2), c))
    top = [c for s, c in sorted(scored, key=lambda x: -x[0]) if s >= 0.2][:4]
    return ToolResult([Fact.of(c.text, c.source_type, c.source_id, c.source_type) for c in top])


@tool("vitals_trend", "Your recent readings of one vital sign.", "patient", VitalIn)
async def vitals_trend(ctx: Ctx, a: VitalIn) -> ToolResult:
    p = await me(ctx, "agent_vitals_trend")
    if a.type not in SPEC:
        return ToolResult()
    rows = (await ctx.session.scalars(select(Vital).where(Vital.patient_id == p.id, Vital.type == a.type, Vital.measured_at >= utcnow() - timedelta(days=14)).order_by(Vital.measured_at.desc()))).all()
    if not rows:
        return ToolResult()
    last, name = rows[0], a.type.replace("_", " ")
    fmt = lambda v: f"{v.value:g}" + (f"/{v.value2:g}" if v.value2 is not None else "")  # noqa: E731
    out = [Fact.of(f"Your latest {name} reading was {fmt(last)} {last.unit} on {last.measured_at.astimezone(TZ).strftime('%d %b')}, marked {flag(last.type, last.value, last.value2)}.", "vital", last.id, name)]
    if len(rows) > 1:
        out.append(Fact.of(f"There are {len(rows)} {name} readings in the last 14 days, from {fmt(rows[-1])} to {fmt(last)} {last.unit}.", "vital", rows[-1].id, name))
    return ToolResult(out)


@tool("care_plan", "What your doctor asked you to do next.", "patient", Empty)
async def care_plan(ctx: Ctx, a: Empty) -> ToolResult:
    p = await me(ctx, "agent_care_plan")
    rows = (await ctx.session.scalars(select(CareItem).where(CareItem.patient_id == p.id, CareItem.status.in_(["pending", "received"])).order_by(CareItem.created_at.desc()).limit(6))).all()
    return ToolResult([Fact.of(f"{r.kind.replace('_', ' ').capitalize()}: {hide(r.text, 200)}" + (f", due {r.due_on.astimezone(TZ).strftime('%d %b')}" if r.due_on else "") + ".", "care_item", r.id, r.kind) for r in rows])
