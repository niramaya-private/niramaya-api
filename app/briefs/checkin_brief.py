"""The one screen brief for a pre-visit check-in. Facts are the patient's own answers and the confirmed chart; every bullet cites one."""
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import brief as chart
from app.briefs.cited import Fact, compose, sections
from app.briefs.checkin_models import PrevisitCheckin
from app.db import utcnow
from app.models import Patient

G_SAYS, G_ASKS, G_MEDS, G_CHART = "What the patient reports", "Questions for the visit", "Medicines the patient says they took", "From the chart"


def answer_facts(a: dict) -> list[Fact]:
    f = []
    for i, s in enumerate(a.get("symptoms") or []):
        f.append(Fact(G_SAYS, f"Reports {s['name']}" + (f" ({s['severity']})" if s.get("severity") else ""), "patient_answer", f"symptoms[{i}]", s["name"]))
    if a.get("duration_text"):
        f.append(Fact(G_SAYS, f"Duration: {a['duration_text']}", "patient_answer", "duration_text", "Duration"))
    if a.get("what_changed"):
        f.append(Fact(G_SAYS, f"What changed: {a['what_changed']}", "patient_answer", "what_changed", "What changed"))
    for i, q in enumerate(a.get("questions") or []):
        f.append(Fact(G_ASKS, q, "patient_answer", f"questions[{i}]", "Question"))
    for i, m in enumerate(a.get("medicines_taken") or []):
        f.append(Fact(G_MEDS, f"{m['name']}: {'taken' if m['taken'] else 'NOT taken'}" + (f" ({m['note']})" if m.get("note") else ""), "patient_answer", f"medicines_taken[{i}]", m["name"]))
    return f


async def chart_facts(session: AsyncSession, patient: Patient) -> list[Fact]:
    b = await chart.build(session, patient)
    f = [Fact(G_CHART, f"Allergy: {x['text']}", "chart", f"allergy:{x['cite']['id']}", x["text"]) for x in b["allergies"]]
    f += [Fact(G_CHART, f"Condition: {x['text']}", "chart", f"condition:{x['cite']['id']}", x["text"]) for x in b["conditions"]]
    f += [Fact(G_CHART, f"Active medicine: {x['text']}", "chart", f"medication:{x['cite']['id']}", x["text"]) for x in b["medicines"]]
    f += [Fact(G_CHART, f"Confirmed lab out of range: {x['text']} ({x['flag']})", "chart", f"lab:{x['cite']['id']}", x["text"]) for x in b["labs"] if x["flag"] != "normal"]
    if b["labs_waiting_review"]:
        f.append(Fact(G_CHART, f"{b['labs_waiting_review']} lab value(s) are Draft and wait for your review", "chart", "labs:draft", "Draft labs"))
    return f


async def generate(session: AsyncSession, patient: Patient, c: PrevisitCheckin) -> None:
    rows, engine = await compose(answer_facts(c.answers) + await chart_facts(session, patient))
    c.brief = {"sections": sections(rows), "engine": engine, "generated_at": utcnow().isoformat()}
    c.brief_status, c.brief_edited_text, c.brief_confirmed_by, c.brief_confirmed_at, c.updated_at = "draft", None, None, None, utcnow()


def brief_dict(c: PrevisitCheckin) -> dict:
    b = c.brief or {}
    return {"checkin_id": c.id, "status": c.brief_status, "engine": b.get("engine"), "generated_at": b.get("generated_at"), "sections": b.get("sections", []),
            "edited_text": c.brief_edited_text, "confirmed_by": c.brief_confirmed_by, "confirmed_at": c.brief_confirmed_at,
            "note": "Draft until you confirm it. Built only from the patient's answers and the chart, each line with its source."}
