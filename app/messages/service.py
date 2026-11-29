"""Patient inbox messages. Sending is a record in the inbox only: no push, no email, no Telegram."""
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal
from app.db import utcnow
from app.models import Patient, PatientMessage
from app.notifications.service import notify

KINDS = ("note", "reminder", "followup")


def as_dict(m: PatientMessage, doctor_name: str | None = None) -> dict:
    return {"id": m.id, "patient_id": m.patient_id, "title": m.title, "body": m.body, "kind": m.kind, "status": m.status, "created_at": m.created_at, "sent_at": m.sent_at,
            "read_at": m.read_at, "from": doctor_name, "agent_assisted": m.agent_assisted, "consult_id": m.consult_id,
            "prescription_id": m.prescription_id, "pdf_path": f"/api/prescriptions/{m.prescription_id}/pdf" if m.prescription_id else None,
            "note": "A message from your doctor. It is not an emergency channel."}


async def send(session: AsyncSession, m: PatientMessage, principal: Principal, action: str = "message.send") -> None:
    """Mark sent, audit and add the patient's notification (pushed live after the caller commits). The caller has already run authorize(write)."""
    await session.flush()
    m.status, m.sent_at = "sent", utcnow()
    patient = await session.get(Patient, m.patient_id)
    await notify(session, patient.user_id, "patient", "doctor_update", patient_id=m.patient_id, source_id=m.id,
                 params={"title": m.title, "from": principal.user.name, "message_kind": m.kind}, target={"screen": "update", "id": str(m.id)})
    add_audit(session, action, "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="patient_message", resource_id=str(m.id), patient_id=m.patient_id,
              ip=principal.ip, details={"kind": m.kind, "chars": len(m.body), "agent_assisted": m.agent_assisted})


def new(patient_id: uuid.UUID, doctor_id: uuid.UUID, title: str, body: str, kind: str, *, agent_assisted: bool = False, consult_id=None) -> PatientMessage:
    return PatientMessage(patient_id=patient_id, doctor_user_id=doctor_id, title=title.strip()[:120], body=body.strip()[:1000], kind=kind, agent_assisted=agent_assisted, consult_id=consult_id)
