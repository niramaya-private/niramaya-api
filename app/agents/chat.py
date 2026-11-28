"""The agent turn: emergency check, route, run tools, compose from the tool facts only, cite or refuse."""
import re
from types import SimpleNamespace

from pydantic import ValidationError as PydanticError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import routing, tools_doctor, tools_patient  # noqa: F401  (importing registers the tools)
from app.agents.toolkit import REGISTRY, TOOL_LIMIT, Ctx, ToolResult, audit, clean, rate
from app.audit.service import add_audit
from app.core.errors import AppError, Forbidden, ValidationError
from app.db import utcnow
from app.models import AgentConversation, Patient
from app.providers import speech
from app.rag import guard, pipeline

EMERGENCY_EXTRA = re.compile(r"self[- ]?harm|hurt myself|end my life|want to die|bleeding (a lot|badly|heavily)|can'?t breathe|losing consciousness|passed out|खुद को (नुकसान|चोट)|जान दे|मरना चाहता|मरना चाहती", re.I)
NUMBERS = "Call 112 (emergency), 108 (ambulance) or Tele MANAS 14416 (mental health support, free, 24 hours)."
DISCLAIMER = "Decision support only, from your record and the safety rules. It is not a diagnosis or medical advice. Synthetic demo data."
TRY_PATIENT = "Try asking about your medicines, your next dose, appointments, a lab result, your last visit summary, your vitals or your care plan."
TRY_DOCTOR = "Try: a patient brief by name, an interaction check for named medicines, a procedure check for a consult, results waiting, or draft a medicine."
UNSAFE_WORD = re.compile(r"\b(safe|safely|no risk|harmless)\b", re.I)


def is_emergency(q: str) -> bool:
    return guard.classify(q) == "emergency" or bool(EMERGENCY_EXTRA.search(q))


async def run_tool(ctx: Ctx, name: str, args: dict) -> ToolResult:
    """Role check, rate limit, input validation, audit, then the handler. Identity comes only from ctx.principal."""
    t = REGISTRY.get(name)
    if t is None:
        raise ValidationError("AGENT_TOOL_UNKNOWN", "There is no such tool.")
    if t.role != ctx.principal.role:
        add_audit(ctx.session, f"agent.tool.{name}", "deny", actor_user_id=ctx.principal.user_id, actor_role=ctx.principal.role, resource_type="agent_tool", ip=ctx.principal.ip, details={"reason": "FORBIDDEN", "agent_assisted": True})
        await ctx.session.commit()
        raise Forbidden("AGENT_TOOL_FORBIDDEN", f"The {name} tool is for {t.role}s only.")
    rate(ctx.principal.user_id, "tool", TOOL_LIMIT)
    try:
        parsed = t.model.model_validate(args)
    except PydanticError as exc:
        raise ValidationError("AGENT_TOOL_INPUT_INVALID", "The tool input is not valid.", {"errors": [{"field": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in exc.errors()][:5]})
    try:
        res = await t.handler(ctx, parsed)
    except AppError as exc:
        audit(ctx, name, "deny", details={"reason": exc.code})
        await ctx.session.commit()
        raise
    pid = await ctx.session.scalar(select(Patient.id).where(Patient.user_id == ctx.principal.user_id)) if t.role == "patient" else None
    audit(ctx, name, "allow", patient_id=pid, details={"facts": len(res.facts), "staged": bool(res.card)})
    return res


async def _answer(question: str, results: list[ToolResult], lang: str, patient_view: bool) -> tuple[str, list[dict], bool]:
    facts = [f for r in results for f in r.facts]
    det = any(r.deterministic for r in results) or any(f.verbatim for f in facts)
    sources = [{"n": i + 1, **f.source} for i, f in enumerate(facts)]
    sentences = None
    if not det:
        model = await pipeline._model_answer(question, [SimpleNamespace(text=f.text) for f in facts])  # None without a key: the deterministic path runs
        if model:
            sentences = []
            for m in model:
                ids = [i for i in m.get("cites", []) if 1 <= i <= len(facts)]
                if ids and not UNSAFE_WORD.search(m["text"]) and pipeline.supported(m["text"], [facts[i - 1].text for i in ids]):
                    sentences.append((m["text"], ids))
    if not sentences:
        sentences = [(f.text, [i + 1]) for i, f in enumerate(facts)]
    translated = False
    out = []
    for text, ids in sentences:
        if patient_view and lang != "en":
            text, ok = await speech.translate(text, "en", lang)
            translated = translated or ok
        out.append(text + " " + "".join(f"[{i}]" for i in ids))
    return " ".join(out), sources, translated


async def _note(text: str, lang: str) -> tuple[str, bool]:
    return (await speech.translate(text, "en", lang)) if lang != "en" else (text, False)


async def turn(session: AsyncSession, ctx: Ctx, message: str, lang: str, history: list[dict], patient_id: str | None, consult_id: str | None) -> dict:
    role, base = ctx.principal.role, {"disclaimer": DISCLAIMER, "language": "en", "machine_translated": False, "notes": [], "sources": [], "tool_calls": []}
    q = clean(message, 500)
    prior = next((h["content"] for h in reversed(history) if h["role"] == "user"), "")
    routed_q = (f"{prior} {q}" if len(q.split()) < 3 and prior else q) if role == "patient" else routing.follow_up_query(q, prior)

    if role == "patient" and is_emergency(q):  # fixed text, no tools and no model
        text, t = guard.msg(lang, "emergency"), lang != "en"  # fixed wording, already in 8 languages: no model and no translate call
        add_audit(session, "agent.emergency", "allow", actor_user_id=ctx.principal.user_id, actor_role=role, resource_type="agent", ip=ctx.principal.ip, details={"agent_assisted": True})
        return {**base, "state": "emergency", "answer": f"{text} {NUMBERS}", "language": lang if t else "en", "machine_translated": t, "emergency_numbers": {"emergency": "112", "ambulance": "108", "tele_manas": "14416"}}

    refuse = lambda msg, code, **kw: {**base, "state": "refused", "answer": msg, "refusal_code": code, **kw}  # noqa: E731
    if role == "patient":
        intent = guard.classify(q)
        if intent in ("dose_change", "combo"):
            msg = guard.msg(lang, "advice") if intent == "dose_change" else "I cannot tell you whether a medicine is safe with yours. Ask your doctor or pharmacist before you take anything new."
            m, t = await _note(msg, lang)
            return refuse(m, "ADVICE_NOT_ALLOWED", language=lang if t else "en", machine_translated=t)
        plan = routing.patient_plan(routed_q)
    else:
        plan, problem = await routing.doctor_plan(ctx, routed_q, patient_id, consult_id)
        if not plan:
            return refuse(f"{problem or 'I could not tell what to look up.'} {TRY_DOCTOR}", "NEED_MORE_DETAIL")

    results, calls, failure = [], [], None
    for name, args in plan:
        try:
            results.append(await run_tool(ctx, name, args))
            calls.append({"tool": name, "ok": True})
        except AppError as exc:
            calls.append({"tool": name, "ok": False, "code": exc.code})
            failure = exc
            if exc.code == "AGENT_RATE_LIMIT":
                raise
    facts = [f for r in results for f in r.facts]
    if not facts:
        if failure is not None:
            return refuse(f"{failure.message} {TRY_DOCTOR if role == 'doctor' else ''}".strip(), failure.code, tool_calls=calls)
        m, t = await _note(guard.msg(lang, "no_evidence") + " " + (TRY_PATIENT if role == "patient" else TRY_DOCTOR), lang) if role == "patient" else (f"Nothing was found for that in the records you can see. {TRY_DOCTOR}", False)
        return refuse(m, "NO_EVIDENCE", tool_calls=calls, language=lang if t else "en", machine_translated=t)

    answer, sources, translated = await _answer(q, results, lang, role == "patient")
    notes = [n for r in results for n in r.notes]
    if any(r.deterministic for r in results):  # a check's coverage and notices travel with its findings, not only beside them
        answer += " " + " ".join(n if n.endswith(".") else n + "." for n in notes if not n.startswith("Summary"))
    card = next((r.card for r in results if r.card), None)
    return {**base, "state": "confirm" if card else "answered", "answer": answer, "sources": sources, "tool_calls": calls, "notes": notes, "confirm": card,
            "language": lang if translated else "en", "machine_translated": translated}


async def save(session: AsyncSession, ctx: Ctx, conv_id: str | None, user_text: str, out: dict) -> AgentConversation:
    conv = None
    if conv_id:
        try:
            import uuid
            conv = await session.get(AgentConversation, uuid.UUID(conv_id))
        except ValueError:
            conv = None
        if conv is not None and conv.user_id != ctx.principal.user_id:
            conv = None  # never append to someone else's conversation
    if conv is None:
        conv = AgentConversation(user_id=ctx.principal.user_id, role=ctx.principal.role, messages=[])
        session.add(conv)
    now = utcnow().isoformat()
    msgs = [*conv.messages, {"role": "user", "content": clean(user_text, 500), "at": now},
            {"role": "assistant", "content": out["answer"], "at": now, "state": out["state"], "sources": out["sources"]}]
    conv.messages, conv.updated_at = msgs[-60:], utcnow()
    await session.flush()
    return conv
