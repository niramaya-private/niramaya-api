"""The scan flow shared by the desk device and the browser fallback."""
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.hardware import qr as qrsvc
from app.realtime.hub import hub


async def scan(session: AsyncSession, qr_string: str, doctor_id: uuid.UUID, *, via: str,
               device_name: str | None, actor_role: str, actor_user_id: uuid.UUID | None, ip: str | None) -> dict:
    qr, patient, user = await qrsvc.resolve_qr(session, qr_string)
    grant, created = await qrsvc.grant_from_qr(session, qr, doctor_id, user.id)
    add_audit(session, "hardware.qr_scan", "allow", actor_user_id=actor_user_id, actor_role=actor_role,
              resource_type="patient", patient_id=patient.id, ip=ip,
              details={"via": via, "device": device_name, "new_grant": created, "doctor_id": str(doctor_id)})
    await session.commit()
    info = {"patient_id": str(patient.id), "name": user.name, "first_name": qrsvc.first_name(user),
            "age": qrsvc.age_of(patient.date_of_birth), "scopes": grant.scopes,
            "grant_expires_at": grant.expires_at.isoformat(), "via": via, "device": device_name,
            "language": user.preferred_language}
    reached = await hub.publish(doctor_id, "qr_scan", info)
    return {"info": info, "doctor_notified": reached > 0}
