"""After a prescription is signed: a plain summary for the patient, in English or Hindi. Built only from the signed prescription
(every line cites the field it came from), so nothing is invented. It stays a Draft, hidden from the patient, until the doctor
releases it. Hindi fixed phrases come from the label tables offline; Sarvam only translates the doctor's free text when a key is set."""
import logging
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionLocal
from app.models import Prescription, PrescriptionItem, VisitSummary
from app.prescriptions.labels import label, schedule
from app.providers import speech

log = logging.getLogger("niramaya.visit")
LANGS = ("en", "hi")
FOOD = {"after_food": "after food", "before_food": "before food", "with_food": "with food", "empty_stomach": "on an empty stomach"}
HI = {"noted": "आपके डॉक्टर ने नोट किया: {x}।", "stop": "{x} लेना बंद करें।", "test": "कृपया यह जाँच करवाएँ: {x}।", "take": "{x} लें"}


def _cite(type_: str, id_=None, field: str | None = None) -> dict:
    return {"type": type_, "id": str(id_) if id_ else None, "field": field}


def english_lines(rx: Prescription, items: list[PrescriptionItem]) -> tuple[list[dict], list[dict]]:
    """[{text, cite, kind, name?}] and the medicine list. Pure function of the signed prescription."""
    lines, meds = [], []
    if rx.diagnosis:
        lines.append({"text": f"Your doctor noted: {', '.join(rx.diagnosis)}.", "cite": _cite("prescription", rx.id, "diagnosis"), "kind": "diagnosis"})
    for i in items:
        if i.action == "stop":
            lines.append({"text": f"Stop taking {i.name}.", "cite": _cite("prescription_item", i.id, "action"), "kind": "stop", "name": i.name})
            continue
        when = ", ".join(i.times or []) or "as directed"
        bits = [f"Take {i.name}" + (f" {i.dose_text}" if i.dose_text else ""), f"at {when}"]
        if i.duration_days:
            bits.append(f"for {i.duration_days} days")
        if i.food:
            bits.append(FOOD.get(i.food, ""))
        lines.append({"text": " ".join(b for b in bits if b) + ".", "cite": _cite("prescription_item", i.id, "name"), "kind": "take", "item": i})
        meds.append({"name": i.name, "dose": i.dose_text, "times": i.times, "days": i.duration_days, "food": i.food})
    for t in rx.tests or []:
        lines.append({"text": f"Please get this medical test done: {t}.", "cite": _cite("prescription", rx.id, "tests"), "kind": "test", "value": t})
    for a in rx.advice or []:
        lines.append({"text": a if a.endswith((".", "!", "?")) else a + ".", "cite": _cite("prescription", rx.id, "advice"), "kind": "advice", "value": a})
    if rx.follow_up_days:
        lines.append({"text": f"Come back to the doctor in {rx.follow_up_days} days.", "cite": _cite("prescription", rx.id, "follow_up_days"), "kind": "follow", "n": rx.follow_up_days})
    return lines, meds


async def _hindi(ln: dict) -> tuple[str, bool]:
    """(text, truly in Hindi). Fixed phrases from the tables; the doctor's own words go through Sarvam when a key is set."""
    k, L = ln["kind"], label("hi")
    if k == "stop":
        return HI["stop"].format(x=ln["name"]), True
    if k == "take":
        i = ln["item"]
        return " ".join(x for x in (f"{i.name} {i.dose_text or ''}".strip(), HI["take"].split("{x}")[1].strip(), schedule("hi", i.times or [], i.food, i.duration_days)) if x) + "।", True
    if k == "follow":
        return L["come_back"].format(n=ln["n"]) + "।", True
    raw = ln.get("value") or ln["text"]
    out, did = await speech.translate(raw, "en", "hi")
    if not did:
        return ln["text"], False  # no translator: the English line is kept and marked
    return (HI["noted"].format(x=out) if k == "diagnosis" else HI["test"].format(x=out) if k == "test" else out), True


async def build_content(rx: Prescription, items: list[PrescriptionItem], language: str) -> dict:
    lines, meds = english_lines(rx, items)
    out = []
    for ln in lines:
        local, hi_ok = (ln["text"], language == "en") if language == "en" else await _hindi(ln)
        out.append({"text_en": ln["text"], "text_local": local, "cite": ln["cite"], "translated": language != "en" and hi_ok})
    return {"lines": [x["text_en"] for x in out], "lines_local": [x["text_local"] for x in out], "line_items": out, "medicines": meds,
            "number": rx.number, "language": language}


def lang_for(rx: Prescription) -> str:
    return rx.language if rx.language in LANGS else "en"


async def create_for(rx_id: uuid.UUID) -> None:
    """Background task. Never raises. Safe to run twice. The summary is created as a Draft."""
    try:
        async with SessionLocal() as s:
            rx = await s.get(Prescription, rx_id)
            if rx is None or rx.status != "signed" or await s.scalar(select(VisitSummary.id).where(VisitSummary.prescription_id == rx_id)):
                return
            items = (await s.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == rx_id).order_by(PrescriptionItem.position))).all()
            lang = lang_for(rx)
            content = await build_content(rx, list(items), lang)
            if not content["lines"]:
                return
            s.add(VisitSummary(patient_id=rx.patient_id, prescription_id=rx.id, language=lang, is_draft=True,
                               translated=lang != "en" and all(x["translated"] for x in content["line_items"]), content=content))
            await s.commit()
    except Exception:
        log.exception("visit summary failed")


async def void_for(session: AsyncSession, rx_id: uuid.UUID) -> None:
    await session.execute(update(VisitSummary).where(VisitSummary.prescription_id == rx_id).values(status="voided"))
