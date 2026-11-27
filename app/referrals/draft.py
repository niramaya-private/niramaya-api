"""A draft referral note from the chart. Every line cites the record; nothing here is a diagnosis. Draft until the doctor confirms."""
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import brief
from app.briefs.cited import Fact, compose
from app.models import Patient


async def facts_for(session: AsyncSession, patient: Patient) -> list[Fact]:
    b = await brief.build(session, patient)
    out = [Fact("Conditions", f"Condition on record: {x['text']}", "chart", f"condition:{x['cite']['id']}", x["text"]) for x in b["conditions"]]
    out += [Fact("Allergies", f"Allergy on record: {x['text']}", "chart", f"allergy:{x['cite']['id']}", x["text"]) for x in b["allergies"]]
    out += [Fact("Medicines", f"Current medicine: {x['text']}", "chart", f"medication:{x['cite']['id']}", x["text"]) for x in b["medicines"]]
    out += [Fact("Confirmed labs", f"Lab (confirmed): {x['text']} ({x['flag']})", "chart", f"lab:{x['cite']['id']}", x["text"]) for x in b["labs"]]
    return out


async def draft_note(session: AsyncSession, patient: Patient) -> dict | None:
    facts = await facts_for(session, patient)
    rows, engine = await compose(facts)
    if not rows:
        return None
    cites = [{"n": i + 1, "type": b["cite"]["ref"].split(":")[0], "id": b["cite"]["ref"].split(":", 1)[1], "label": b["cite"]["label"]} for i, (_, b) in enumerate(rows)]
    text = "\n".join(f"- {b['text']} [{i + 1}]" for i, (_, b) in enumerate(rows))
    return {"text": text, "status": "draft", "citations": cites, "engine": engine}
