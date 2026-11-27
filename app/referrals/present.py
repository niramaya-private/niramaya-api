"""Referral shapes for the API. Attachment bodies are never included here, only labels."""
from app.models import Patient, User
from app.referrals.models import Referral


def referral_dict(ref: Referral, nm: dict, patient_name: str | None = None, show_patient: bool = True) -> dict:
    to = ({"kind": "doctor", "id": ref.to_doctor_id, "name": nm.get(ref.to_doctor_id)} if ref.to_doctor_id else
          {"kind": "external", "name": ref.ext_name, "specialty": ref.ext_specialty, "contact": ref.ext_contact})
    reply = ({"text": ref.reply_text, "by": nm.get(ref.reply_by_user_id), "at": ref.reply_at} if ref.reply_text else None)
    return {"id": ref.id, "status": ref.status, "urgency": ref.urgency, "reason": ref.reason, "note": ref.note, "note_status": "confirmed",
            "patient": {"id": ref.patient_id, "name": patient_name} if show_patient else None,
            "from_doctor": {"id": ref.from_doctor_id, "name": nm.get(ref.from_doctor_id)}, "to": to,
            "attachments": [{"type": a["type"], "id": a.get("id"), "label": a["label"]} for a in ref.attachments or []],
            "access_days": ref.access_days, "offer_expires_at": ref.offer_expires_at, "grant_expires_at": ref.grant_expires_at,
            "declined_by": ref.declined_by, "decline_reason": ref.decline_reason, "reply": reply,
            "events": ref.events or [], "created_at": ref.created_at, "updated_at": ref.updated_at}


async def patient_names(session, ids) -> dict:
    from sqlalchemy import select
    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = (await session.execute(select(Patient.id, User.name).join(User, User.id == Patient.user_id).where(Patient.id.in_(ids)))).all()
    return dict(rows)
