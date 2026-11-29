"""patient_overview: only the parts of one patient's record the doctor asked about. The narrow tool, so a question about allergies
and conditions never pulls the medicines, vitals and labs as well. Reads the same engine as the brief and goes through authorize()."""
import re
from typing import Literal

from pydantic import BaseModel, Field

from app.agents import brief
from app.agents.toolkit import Ctx, Fact, ToolResult, tool
from app.patients.access import authorize

TOPICS = ("allergies", "conditions", "medicines", "vitals", "labs", "open_items", "last_visit")
Topic = Literal["allergies", "conditions", "medicines", "vitals", "labs", "open_items", "last_visit"]
CAP = {"allergies": 12, "conditions": 12, "medicines": 12, "vitals": 8, "labs": 8, "open_items": 8, "last_visit": 1}


class OverviewIn(BaseModel):
    patient_id: str = Field(max_length=40)
    topics: list[Topic] = Field(min_length=1, max_length=7, description="Only the parts the doctor asked about")


@tool("patient_overview", "Read only the asked parts of one patient's record. Pick the NARROWEST topics that answer the question: allergies, conditions (diseases), medicines, vitals, labs, open_items, last_visit. "
      "Prefer this over pre_visit_brief unless the doctor asks for a brief, summary or overview.", "doctor", OverviewIn)
async def patient_overview(ctx: Ctx, a: OverviewIn) -> ToolResult:
    p = await authorize(ctx.session, ctx.principal, a.patient_id, "read", "agent_overview")
    b = await brief.build(ctx.session, p)
    name = b["patient"]["name"] or "The patient"
    out: list[Fact] = []

    def add(topic: str, text: str, item: str, cite: dict, label: str | None = None) -> None:
        f = Fact.of(text, cite["type"], cite["id"], label or item.split(",")[0][:40])
        f.topic, f.item = topic, item
        out.append(f)

    for t in dict.fromkeys(a.topics):
        if t == "allergies":
            rows = b["allergies"][:CAP[t]]
            for x in rows:
                m = re.match(r"^(.*?)(?:, (.*?))?(?: \((\w+)\))?$", x["text"])
                what = m.group(2) and m.group(2)[0].lower() + m.group(2)[1:]
                bits = ", ".join(v for v in (what, m.group(3)) if v)
                add(t, f"Allergy: {x['text']}.", f"{m.group(1)}" + (f" ({bits})" if bits else ""), x["cite"])
            if not rows:
                add(t, f"{name} has no allergies recorded.", "", b["patient"]["cite"], "allergies")
        elif t == "conditions":
            rows = b["conditions"][:CAP[t]]
            [add(t, f"Condition: {x['text']}.", x["text"], x["cite"]) for x in rows]
            if not rows:
                add(t, f"{name} has no active conditions recorded.", "", b["patient"]["cite"], "conditions")
        elif t == "medicines":
            rows = b["medicines"][:CAP[t]]
            for x in rows:
                low = f" (took {x['taken']} of {x['expected_doses']} expected doses in {b['window_days']} days)" if x["low"] else ""
                add(t, f"Medicine {x['text']}{low}.", x["text"].split(",")[0] + low, x["cite"])
            if not rows:
                add(t, f"{name} has no active medicines recorded.", "", b["patient"]["cite"], "medicines")
        elif t == "vitals":
            rows = b["vitals"][:CAP[t]]
            [add(t, f"{x['type'].replace('_', ' ').capitalize()} latest {x['last']}, marked {x['flag']}.", f"{x['type'].replace('_', ' ')} {x['last']} ({x['flag']})", x["cite"]) for x in rows]
            if not rows:
                add(t, f"{name} has no vitals in the last {b['window_days']} days.", "", b["patient"]["cite"], "vitals")
        elif t == "labs":
            rows = b["labs"][:CAP[t]]
            [add(t, f"Lab {x['text']}, marked {x['flag']}.", f"{x['text']} ({x['flag']})", x["cite"]) for x in rows]
            if not rows:
                add(t, f"{name} has no confirmed lab values recorded.", "", b["patient"]["cite"], "labs")
            if b["labs_waiting_review"]:
                add(t, f"{b['labs_waiting_review']} lab value(s) wait for review and are not counted above.", f"{b['labs_waiting_review']} lab value(s) are waiting for review and are not counted", b["patient"]["cite"], "labs waiting")
        elif t == "open_items":
            rows = b["open_care"][:CAP[t]]
            [add(t, f"Open item: {x['text']} ({x['status']}{', overdue' if x['overdue'] else ''}).", f"{x['text']} ({x['status']}{', overdue' if x['overdue'] else ''})", x["cite"]) for x in rows]
            if not rows:
                add(t, f"{name} has no open care items.", "", b["patient"]["cite"], "open items")
        elif t == "last_visit":
            lv = b["last_visit"]
            if lv:
                meds = ", ".join(lv["medicines"][:6])
                add(t, f"Last signed prescription on {lv['when'].strftime('%d %b %Y')}" + (f", diagnosis {lv['diagnosis']}" if lv["diagnosis"] else "") + (f", medicines started: {meds}" if meds else "") + ".",
                    f"last signed prescription on {lv['when'].strftime('%d %b %Y')}" + (f", diagnosis {lv['diagnosis']}" if lv["diagnosis"] else "") + (f", medicines started: {meds}" if meds else ""), lv["cite"], "last visit")
            else:
                add(t, f"{name} has no signed prescription yet.", "", b["patient"]["cite"], "last visit")
    return ToolResult(out, [], subject=name)
