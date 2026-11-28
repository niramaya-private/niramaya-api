"""Who treats whom. A doctor treats a patient once any real care link exists."""
import uuid

from sqlalchemy import select, union
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Forbidden
from app.models import AccessGrant, Appointment, Consult, Patient, Prescription, User
from app.patients.access import active_grant


async def treating_doctor_ids(session: AsyncSession, patient_id: uuid.UUID) -> set[uuid.UUID]:
    q = union(
        select(Consult.doctor_user_id).where(Consult.patient_id == patient_id),
        select(Prescription.doctor_user_id).where(Prescription.patient_id == patient_id),
        select(Appointment.doctor_user_id).where(Appointment.patient_id == patient_id, Appointment.status != "cancelled"),
        select(AccessGrant.grantee_user_id).where(AccessGrant.patient_id == patient_id, AccessGrant.source != "break_glass"),
    )
    ids = {r[0] for r in (await session.execute(q)).all()}
    if not ids:
        return set()
    live = await session.scalars(select(User.id).where(User.id.in_(ids), User.role == "doctor", User.disabled.is_(False)))
    return set(live.all())


async def require_treating(session: AsyncSession, patient_id: uuid.UUID, doctor_id: uuid.UUID) -> User:
    if doctor_id not in await treating_doctor_ids(session, patient_id):
        raise Forbidden("NOT_TREATING_DOCTOR", "That doctor does not treat you yet.")
    return await session.get(User, doctor_id)


async def consent_active(session: AsyncSession, patient_id: uuid.UUID, doctor_id: uuid.UUID, scope: str = "read") -> bool:
    return await active_grant(session, patient_id, doctor_id, scope) is not None


def age_of(p: Patient) -> int | None:
    from datetime import datetime
    return None if not p.date_of_birth else datetime.now().year - p.date_of_birth.year
