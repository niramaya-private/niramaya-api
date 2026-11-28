"""Care plan: what the doctor asked the patient to do. Built only from a signed prescription, never invented."""
import uuid
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.careplan.analytes import canon, norm
from app.db import utcnow
from app.models import CareItem, LabResult, Prescription


def item_dict(i: CareItem) -> dict:
    return {"id": i.id, "kind": i.kind, "text": i.text, "code": i.code, "due_on": i.due_on, "status": i.status,
            "lab_result_id": i.lab_result_id, "prescription_id": i.prescription_id, "created_at": i.created_at}


async def create_items(session: AsyncSession, rx: Prescription) -> list[CareItem]:
    """Called when a prescription is signed. Idempotent per prescription."""
    have = await session.scalar(select(CareItem.id).where(CareItem.prescription_id == rx.id).limit(1))
    if have:
        return []
    base = rx.signed_at or utcnow()
    out: list[CareItem] = []
    for a in rx.advice or []:
        if a.strip():
            out.append(CareItem(patient_id=rx.patient_id, prescription_id=rx.id, kind="advice", text=a.strip()[:300]))
    seen: set[str] = set()
    for t in rx.tests or []:
        key = canon(t) or norm(t)
        if t.strip() and key not in seen:
            seen.add(key)
            out.append(CareItem(patient_id=rx.patient_id, prescription_id=rx.id, kind="test", text=t.strip()[:300],
                                code=canon(t), due_on=base + timedelta(days=7)))
    if rx.follow_up_days:
        out.append(CareItem(patient_id=rx.patient_id, prescription_id=rx.id, kind="follow_up", text="Follow up with the doctor",
                            due_on=base + timedelta(days=rx.follow_up_days)))
    session.add_all(out)
    await session.flush()
    await match_labs(session, rx.patient_id)
    return out


async def void_items(session: AsyncSession, rx_id: uuid.UUID) -> None:
    await session.execute(update(CareItem).where(CareItem.prescription_id == rx_id, CareItem.status.in_(["pending", "received"]))
                          .values(status="voided", updated_at=utcnow()))


async def match_labs(session: AsyncSession, patient_id: uuid.UUID) -> int:
    """Link open test items to lab values the patient has uploaded. A draft value only moves the item to 'received'
    (a clinician has not confirmed it). A confirmed value finishes it. Returns how many items changed."""
    items = (await session.scalars(select(CareItem).where(CareItem.patient_id == patient_id, CareItem.kind == "test",
                                                           CareItem.status.in_(["pending", "received"])))).all()
    if not items:
        return 0
    labs = (await session.scalars(select(LabResult).where(LabResult.patient_id == patient_id, LabResult.status != "discarded")
                                  .order_by(LabResult.created_at.desc()))).all()
    changed = 0
    for it in items:
        for lab in labs:
            if lab.created_at < it.created_at:
                continue  # an old report does not answer a new request
            same = (it.code and canon(lab.analyte) == it.code) or norm(lab.analyte) == norm(it.text)
            if not same:
                continue
            want = "done" if lab.status == "confirmed" else "received"
            if it.status != want and not (it.status == "done"):
                it.status, it.lab_result_id, it.updated_at = want, lab.id, utcnow()
                changed += 1
            break
    return changed
