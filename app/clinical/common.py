import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFound, ValidationError
from app.db import utcnow


def parse_id(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ValidationError("INVALID_ID", "That id is not valid.")


async def get_owned(session: AsyncSession, model, raw_id: str, patient_id: uuid.UUID, code: str):
    """Fetch a non-deleted row that belongs to this patient, else 404. Never reveals other patients' rows."""
    row = await session.get(model, parse_id(raw_id))
    if row is None or row.patient_id != patient_id or getattr(row, "deleted_at", None) is not None:
        raise NotFound(code, "Not found.")
    return row


def soft_delete(row) -> None:
    row.deleted_at = utcnow()
