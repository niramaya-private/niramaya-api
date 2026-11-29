"""Agent tools added in phase 18: the doctor's knowledge base and case memories, device data, the web and a staged patient message.
KB entries, case memories and web text are context. They are labelled for what they are and never count as evidence about a patient."""
import re
from datetime import timedelta

from pydantic import BaseModel, Field
from sqlalchemy import select

from app.agents.toolkit import Ctx, Fact, ToolResult, clean, hide, tool
from app.agents.tools_doctor import PatientIn, card_of
from app.clinical.steps import daily_steps
from app.clinical.vitals import SPEC, flag
from app.core.errors import ValidationError
from app.db import utcnow
from app.kb import service as kb_service
from app.models import AgentAction, CaseMemory, KbEntry, User, Vital
from app.patients.access import authorize
from app.providers import llm

WEB_NEEDS_KEY = "Web search needs a model key (GEMINI_API_KEY). Nothing was searched."


class QueryIn(BaseModel):
    query: str = Field(min_length=2, max_length=300)


class VitalsIn(PatientIn):
    type: str | None = Field(default=None, max_length=40, description=f"Optional, one of: {', '.join(SPEC)}")
    days: int = Field(default=14, ge=1, le=60)


class MessageDraftIn(PatientIn):
    title: str = Field(min_length=2, max_length=120)
    body: str = Field(min_length=2, max_length=1000, description="Plain words for the patient. No dose changes, no diagnosis.")
    kind: str = Field(default="note", pattern="^(note|reminder|followup)$")


@tool("kb_search", "Search the doctor's own knowledge base (rules, protocols, notes they wrote). Context, not a fact about any patient.", "doctor", QueryIn)
async def kb_search(ctx: Ctx, a: QueryIn) -> ToolResult:
    hits = await kb_service.search(ctx.session, KbEntry, ctx.principal.user_id, a.query)
    return ToolResult([Fact.of(f"From your knowledge base, your {e.kind} \"{hide(e.title, 80)}\": {hide(e.body, 500)}", "kb", e.id, e.title) for e, _ in hits])


@tool("case_search", "Search the doctor's own earlier consults, saved without names or ids. Context, not a fact about any patient.", "doctor", QueryIn)
async def case_search(ctx: Ctx, a: QueryIn) -> ToolResult:
    hits = await kb_service.search(ctx.session, CaseMemory, ctx.principal.user_id, a.query)
    return ToolResult([Fact.of(f"From your earlier consults (de-identified): {hide(c.text, 600)}", "case", c.id, "earlier consult") for c, _ in hits])


@tool("web_search", "Search the web. Results are external and not reviewed. Never use them as a fact about a patient.", "doctor", QueryIn)
async def web_search(ctx: Ctx, a: QueryIn) -> ToolResult:
    if llm.provider_name() == "fake":
        return ToolResult(notes=[WEB_NEEDS_KEY])
    try:
        r = await llm.chat([{"role": "user", "content": clean(a.query, 300)}], system="Search the web and answer in at most four short plain sentences. Report what sources say. Do not give medical advice.", web=True)
    except llm.LLMUnavailable as exc:
        return ToolResult(notes=[f"Web search is unavailable right now ({exc.code}). Nothing was searched."])
    urls = list(dict.fromkeys(s["url"] for s in r.sources if s["url"].startswith("http")))
    if not urls or not r.text:
        return ToolResult(notes=["The web search returned no sources, so nothing is shown."])  # no source means no claim
    title = next((s["title"] for s in r.sources if s["url"] == urls[0]), urls[0])
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", re.sub(r"\[\d+\]|\*+", "", r.text)) if len(s) > 12][:4]
    src = {"url": urls[0], "urls": urls[:4]}
    out = [Fact.of(f"External, not reviewed: {hide(s, 300)}", "web", urls[0], hide(title, 80)) for s in sentences]
    for f in out:
        f.source.update(src)
    return ToolResult(out, [f"Web results are external and not clinician reviewed. Sources: {', '.join(urls[:4])}"])


@tool("patient_vitals", "Device and logged vital signs for a patient over recent days (default 14), with the last sync time.", "doctor", VitalsIn)
async def patient_vitals(ctx: Ctx, a: VitalsIn) -> ToolResult:
    p = await authorize(ctx.session, ctx.principal, a.patient_id, "read", "agent_vitals")
    if a.type and a.type not in SPEC:
        raise ValidationError("VITAL_TYPE_UNKNOWN", f"Use one of: {', '.join(SPEC)}.")
    q = select(Vital).where(Vital.patient_id == p.id, Vital.measured_at >= utcnow() - timedelta(days=a.days)).order_by(Vital.type, Vital.measured_at)
    if a.type:
        q = q.where(Vital.type == a.type)
    by: dict = {}
    for v in (await ctx.session.scalars(q)).all():
        by.setdefault(v.type, []).append(v)
    fmt = lambda v: f"{v.value:g}" + (f"/{v.value2:g}" if v.value2 is not None else "")  # noqa: E731
    out = []
    for t, vs in by.items():
        last, name = vs[-1], t.replace("_", " ")
        if t == "steps":   # hourly buckets are summed per clinic day so a doctor never reads one hour as the day
            days = daily_steps(vs)
            tail = ", ".join(f"{d['date'][5:]}: {d['steps']}" for d in days[-7:])
            out.append(Fact.of(f"Steps per day, latest {days[-1]['steps']} on {days[-1]['date']} (last reading {last.measured_at.strftime('%H:%M')} UTC, from {last.source}). Last days: {tail}.", "vital", last.id, name))
            continue
        lo, hi = min(vs, key=lambda x: x.value), max(vs, key=lambda x: x.value)
        out.append(Fact.of(f"{name.capitalize()}: latest {fmt(last)} {last.unit} on {last.measured_at.strftime('%d %b %H:%M')} UTC from {last.source}, marked {flag(t, last.value, last.value2)}. "
                           f"{len(vs)} readings in {a.days} days, lowest {fmt(lo)}, highest {fmt(hi)}.", "vital", last.id, name))
    if not out:
        return ToolResult(notes=[f"No device or logged readings in the last {a.days} days."])
    return ToolResult(out, ["Readings come from the patient's devices and logs. Range markers are not a diagnosis."])


@tool("draft_patient_message", "Stage a message to the patient's in app inbox as a card. Nothing is sent until the doctor confirms the card.", "doctor", MessageDraftIn, scope="write")
async def draft_patient_message(ctx: Ctx, a: MessageDraftIn) -> ToolResult:
    p = await authorize(ctx.session, ctx.principal, a.patient_id, "write", "agent_draft_message")
    u = await ctx.session.get(User, p.user_id)
    title, body = clean(a.title, 120), clean(a.body, 1000)
    if "text removed" in title or "text removed" in body:
        raise ValidationError("MESSAGE_TEXT_REJECTED", "That message text looked like an instruction, so it was not staged.")
    row = AgentAction(user_id=ctx.principal.user_id, patient_id=p.id, kind="patient_message", summary=f"Send {a.kind} \"{title[:60]}\" to {u.name if u else 'the patient'}",
                      payload={"title": title, "body": body, "kind": a.kind},
                      will_change=["Adds one message to the patient's in app inbox. Nothing is pushed, emailed or sent on Telegram.", f"Text: {body[:200]}"],
                      expires_at=utcnow() + timedelta(minutes=10))
    ctx.session.add(row)
    await ctx.session.flush()
    return ToolResult([Fact.of(f"Proposed, not sent yet: {row.summary}. Confirm the card to put it in the patient's inbox.", "agent_action", row.id, "draft message", True)], card=card_of(row), deterministic=True)
