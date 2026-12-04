"""The single gate for patient data. Every route that touches a patient calls authorize()."""
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal
from app.core.errors import Forbidden, NotFound, ValidationError
from app.db import utcnow
from app.models import AccessGrant, Patient


async def active_grant(session: AsyncSession, patient_id: uuid.UUID, user_id: uuid.UUID, scope: str):
    now = utcnow()
    grants = (await session.scalars(select(AccessGrant).where(
        AccessGrant.patient_id == patient_id, AccessGrant.grantee_user_id == user_id,
        AccessGrant.revoked_at.is_(None), AccessGrant.expires_at > now))).all()
    return next((g for g in grants if scope in (g.scopes or [])), None)


async def authorize(session: AsyncSession, principal: Principal, patient_key: str, scope: str,
                    resource: str) -> Patient:
    """Resolve 'me' or a patient UUID and enforce who may touch it.

    patient: only their own record. doctor: needs an active grant with the scope. admin and frontdesk: no
    clinical access. Denials are audited (and committed) before raising. Non-self reads and all writes are audited.
    """
    action = f"patient.{'write' if scope in ('write', 'record') else 'read'}.{resource}"

    if patient_key == "me":
        if principal.role != "patient":
            raise ValidationError("PATIENT_REQUIRED", "'me' only works for patient accounts.")
        patient = await session.scalar(select(Patient).where(Patient.user_id == principal.user_id))
        if patient is None:
            raise NotFound("PATIENT_NOT_FOUND", "No patient record for this account.")
        if scope in ("write", "record"):
            add_audit(session, action, "allow", actor_user_id=principal.user_id, actor_role=principal.role,
                      resource_type=resource, patient_id=patient.id, ip=principal.ip)
        return patient

    try:
        pid = uuid.UUID(patient_key)
    except ValueError:
        raise ValidationError("INVALID_ID", "That patient id is not valid.")

    def deny(code: str, message: str):
        add_audit(session, action, "deny", actor_user_id=principal.user_id, actor_role=principal.role,
                  resource_type=resource, patient_id=pid, ip=principal.ip, details={"reason": code})

    if principal.role == "patient":
        patient = await session.get(Patient, pid)
        if patient is None or patient.user_id != principal.user_id:
            deny("FORBIDDEN", "")
            await session.commit()
            raise Forbidden("FORBIDDEN", "You can only access your own record.")
    elif principal.role == "doctor":
        grant = await active_grant(session, pid, principal.user_id, scope)
        if grant is None:
            deny("CONSENT_REQUIRED", "")
            await session.commit()
            raise Forbidden("CONSENT_REQUIRED", "The patient has not given you access to this record.",
                            {"scope": scope})
        patient = await session.get(Patient, pid)
    else:
        deny("FORBIDDEN", "")
        await session.commit()
        raise Forbidden("FORBIDDEN", "Your role has no access to clinical records.")

    add_audit(session, action, "allow", actor_user_id=principal.user_id, actor_role=principal.role,
              resource_type=resource, patient_id=pid, ip=principal.ip)
    return patient
