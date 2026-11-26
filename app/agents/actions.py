"""Confirming or undoing a card the assistant staged. Only the doctor who was shown the card can confirm it."""
import uuid
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.tools_doctor import card_of
from app.audit.service import add_audit
from app.core.deps import Principal
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import utcnow
from app.messages import service as messages
from app.models import AgentAction, Patient, PatientMessage, Prescription, PrescriptionItem, User
from app.patients.access import authorize
from app.prescriptions import service as rx_service

UNDO_SECONDS = 5


async def _mine(session: AsyncSession, principal: Principal, action_id: str) -> AgentAction:
    try:
        aid = uuid.UUID(action_id)
    except ValueError:
        raise ValidationError("INVALID_ID", "That id is not valid.")
    a = await session.get(AgentAction, aid, with_for_update=True)
    if a is None or a.user_id != principal.user_id:  # someone else's card looks like no card
        raise NotFound("ACTION_NOT_FOUND", "No such card.")
    return a


async def confirm(session: AsyncSession, principal: Principal, action_id: str) -> dict:
    a = await _mine(session, principal, action_id)
    if a.status != "pending":
        raise Conflict("ACTION_NOT_PENDING", f"This card is already {a.status}.")
    if a.expires_at < utcnow():
        a.status = "expired"
        await session.commit()
        raise Conflict("ACTION_EXPIRED", "This card expired. Ask again.")
    p = await authorize(session, principal, str(a.patient_id), "write", "agent_confirm")  # access may have ended since the card was shown
    pl = a.payload
    if a.kind == "patient_message":
        m = messages.new(p.id, principal.user_id, pl["title"], pl["body"], pl["kind"], agent_assisted=True)
        session.add(m)
        await session.flush()
        messages.send(session, m, principal, "agent.message_send")
        a.status, a.undo_until, a.result = "confirmed", utcnow() + timedelta(seconds=UNDO_SECONDS), {"message_id": str(m.id)}
        await session.commit()
        return {**card_of(a), "applied": True, "message_id": m.id, "undo_until": a.undo_until, "message": f"Put in the patient's inbox. You can undo for {UNDO_SECONDS} seconds if they have not opened it."}
    rx = await session.scalar(select(Prescription).where(Prescription.patient_id == p.id, Prescription.doctor_user_id == principal.user_id, Prescription.status == "draft").order_by(Prescription.created_at.desc()).limit(1))
    created_rx = rx is None
    if rx is None:
        u = await session.get(User, p.user_id)
        rx = Prescription(patient_id=p.id, doctor_user_id=principal.user_id, language=u.preferred_language if u else "en")
        session.add(rx)
        await session.flush()
    old = set((await session.scalars(select(PrescriptionItem.id).where(PrescriptionItem.prescription_id == rx.id))).all())
    top = await session.scalar(select(func.max(PrescriptionItem.position)).where(PrescriptionItem.prescription_id == rx.id))
    rx_service.fill_items(session, rx, [{"name": pl["medicine"], "dose_text": pl.get("dose_text"), "times": pl.get("times") or [], "duration_days": pl.get("duration_days"), "instructions": pl.get("instructions")}])
    await session.flush()
    item = next(x for x in (await session.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == rx.id))).all() if x.id not in old)
    item.position = 0 if top is None else top + 1
    rx.updated_at = utcnow()
    a.status, a.undo_until = "confirmed", utcnow() + timedelta(seconds=UNDO_SECONDS)
    a.result = {"prescription_id": str(rx.id), "item_id": str(item.id), "created_prescription": created_rx}
    add_audit(session, "agent.confirm", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="prescription", resource_id=str(rx.id), patient_id=p.id,
              ip=principal.ip, details={"agent_assisted": True, "action_id": str(a.id), "kind": a.kind, "medicine": pl["medicine"]})
    await session.commit()
    return {**card_of(a), "applied": True, "prescription_id": rx.id, "undo_until": a.undo_until, "message": f"Added to the draft prescription. You can undo for {UNDO_SECONDS} seconds."}


async def undo(session: AsyncSession, principal: Principal, action_id: str) -> dict:
    a = await _mine(session, principal, action_id)
    if a.status == "pending":
        a.status = "undone"  # cancelling a card that was never applied
        add_audit(session, "agent.cancel", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="agent_action", resource_id=str(a.id), patient_id=a.patient_id, ip=principal.ip, details={"agent_assisted": True})
        await session.commit()
        return {**card_of(a), "applied": False}
    if a.status != "confirmed":
        raise Conflict("ACTION_NOT_UNDOABLE", f"This card is {a.status}.")
    if a.undo_until is None or a.undo_until < utcnow():
        raise Conflict("UNDO_WINDOW_CLOSED", f"The {UNDO_SECONDS} second undo window has passed. Edit the prescription by hand.")
    await authorize(session, principal, str(a.patient_id), "write", "agent_undo")
    r = a.result or {}
    if a.kind == "patient_message":
        m = await session.get(PatientMessage, uuid.UUID(r["message_id"]))
        if m is not None and m.status == "read":
            raise Conflict("MESSAGE_ALREADY_READ", "The patient has already opened this message, so it cannot be undone.")
        if m is not None:
            await session.delete(m)
        a.status = "undone"
        add_audit(session, "agent.undo", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="patient_message", resource_id=r["message_id"], patient_id=a.patient_id,
                  ip=principal.ip, details={"agent_assisted": True, "action_id": str(a.id)})
        await session.commit()
        return {**card_of(a), "applied": False, "message": "Undone."}
    rx = await session.get(Prescription, uuid.UUID(r["prescription_id"]))
    item = await session.get(PrescriptionItem, uuid.UUID(r["item_id"]))
    if rx is None or rx.status != "draft":
        raise Conflict("PRESCRIPTION_NOT_DRAFT", "The prescription is no longer a draft, so it cannot be undone here.")
    if item is not None:
        await session.delete(item)
    await session.flush()
    left = await session.scalar(select(func.count()).select_from(PrescriptionItem).where(PrescriptionItem.prescription_id == rx.id))
    if r.get("created_prescription") and not left:
        await session.delete(rx)
    a.status = "undone"
    add_audit(session, "agent.undo", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="prescription", resource_id=r["prescription_id"], patient_id=a.patient_id,
              ip=principal.ip, details={"agent_assisted": True, "action_id": str(a.id)})
    await session.commit()
    return {**card_of(a), "applied": False, "message": "Undone."}
