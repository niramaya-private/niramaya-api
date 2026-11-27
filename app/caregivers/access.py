"""The gate for the caregiver principal. Separate from authorize() so no patient check is ever loosened.

A caregiver is any signed in person with an active, unexpired link that holds the scope. The link id is the only
handle: a caregiver never learns or sends a patient id. Allows and denials are audited as caregiver.read.<resource>.
"""
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal
from app.core.errors import Forbidden, NotFound, ValidationError
from app.db import utcnow
from app.caregivers.models import CaregiverLink

SCOPES = ("doses", "appointments", "messages")  # "records" is never grantable


def parse_link(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ValidationError("INVALID_ID", "That id is not valid.")


async def authorize_caregiver(session: AsyncSession, principal: Principal, link_id: str, scope: str, resource: str) -> CaregiverLink:
    action = f"caregiver.read.{resource}"
    link = await session.get(CaregiverLink, parse_link(link_id))
    if link is None or link.caregiver_user_id != principal.user_id:
        # Not yours or unknown: one answer, and the row names no patient.
        add_audit(session, action, "deny", actor_user_id=principal.user_id, actor_role=principal.role, resource_type=resource, ip=principal.ip, details={"reason": "no_link"})
        await session.commit()
        raise NotFound("CAREGIVER_LINK_NOT_FOUND", "No such caregiver link.")

    def deny(code: str, message: str):
        add_audit(session, action, "deny", actor_user_id=principal.user_id, actor_role=principal.role, resource_type=resource, resource_id=str(link.id), patient_id=link.patient_id, ip=principal.ip, details={"reason": code})
        return code, message

    if link.status != "active" or link.expires_at <= utcnow():
        code, msg = deny("CAREGIVER_ACCESS_ENDED", "This access has ended.")
        await session.commit()
        raise Forbidden(code, msg)
    if scope not in (link.scopes or []):
        code, msg = deny("CAREGIVER_SCOPE_DENIED", "The patient did not share this with you.")
        await session.commit()
        raise Forbidden(code, msg, {"scope": scope})
    add_audit(session, action, "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type=resource, resource_id=str(link.id), patient_id=link.patient_id, ip=principal.ip)
    return link
