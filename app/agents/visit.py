"""After a prescription is signed: a plain summary for the patient, in their language. Built only from the signed prescription,
so it carries the doctor's confirmation. Translation is machine made and says so."""
import logging
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionLocal
from app.models import Prescription, PrescriptionItem, VisitSummary
from app.providers import speech

log = logging.getLogger("niramaya.visit")
FOOD = {"after_food": "after food", "before_food": "before food", "with_food": "with food", "empty_stomach": "on an empty stomach"}


def english_lines(rx: Prescription, items: list[PrescriptionItem]) -> tuple[list[str], list[dict]]:
    lines, meds = [], []
    if rx.diagnosis:
        lines.append(f"Your doctor noted: {', '.join(rx.diagnosis)}.")
    for i in items:
        if i.action == "stop":
            lines.append(f"Stop taking {i.name}.")
            continue
        when = ", ".join(i.times or []) or "as directed"
        bits = [f"Take {i.name}" + (f" {i.dose_text}" if i.dose_text else ""), f"at {when}"]
        if i.duration_days:
            bits.append(f"for {i.duration_days} days")
        if i.food:
            bits.append(FOOD.get(i.food, ""))
        lines.append(" ".join(b for b in bits if b) + ".")
        meds.append({"name": i.name, "dose": i.dose_text, "times": i.times, "days": i.duration_days, "food": i.food})
    for t in rx.tests or []:
        lines.append(f"Please get this medical test done: {t}.")
    for a in rx.advice or []:
        lines.append(a if a.endswith((".", "!", "?")) else a + ".")
    if rx.follow_up_days:
        lines.append(f"Come back to the doctor in {rx.follow_up_days} days.")
    return lines, meds


async def create_for(rx_id: uuid.UUID) -> None:
    """Background task. Never raises. Safe to run twice."""
    try:
        async with SessionLocal() as s:
            rx = await s.get(Prescription, rx_id)
            if rx is None or rx.status != "signed" or await s.scalar(select(VisitSummary.id).where(VisitSummary.prescription_id == rx_id)):
                return
            items = (await s.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == rx_id).order_by(PrescriptionItem.position))).all()
            lines, meds = english_lines(rx, list(items))
            local, ok_all = lines, False
            if rx.language != "en":
                out, flags = [], []
                for ln in lines:
                    t, ok = await speech.translate(ln, "en", rx.language)
                    out.append(t)
                    flags.append(ok)
                local, ok_all = out, all(flags) and bool(flags)
            s.add(VisitSummary(patient_id=rx.patient_id, prescription_id=rx.id, language=rx.language, translated=ok_all,
                               content={"lines": lines, "lines_local": local, "medicines": meds, "number": rx.number}))
            await s.commit()
    except Exception:
        log.exception("visit summary failed")


async def void_for(session: AsyncSession, rx_id: uuid.UUID) -> None:
    await session.execute(update(VisitSummary).where(VisitSummary.prescription_id == rx_id).values(status="voided"))
