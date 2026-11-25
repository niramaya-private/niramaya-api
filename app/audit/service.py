import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import request_id_var
from app.models import AuditLog


def add_audit(session: AsyncSession, action: str, outcome: str, *, actor_user_id: uuid.UUID | None = None,
              actor_role: str | None = None, resource_type: str | None = None, resource_id: str | None = None,
              patient_id: uuid.UUID | None = None, ip: str | None = None, details: dict | None = None) -> None:
    """Stage an audit row. The caller commits, so denied and failed attempts can be persisted before raising."""
    session.add(AuditLog(
        actor_user_id=actor_user_id, actor_role=actor_role, action=action, outcome=outcome,
        resource_type=resource_type, resource_id=resource_id, patient_id=patient_id,
        request_id=request_id_var.get(), ip=ip, details=details,
    ))
