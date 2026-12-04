"""What an approved erasure request removes beyond the clinical record: derived memories and inbox messages."""
import uuid

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentAction, CaseMemory, PatientMessage


async def purge_derived(session: AsyncSession, patient_id: uuid.UUID) -> dict:
    """Delete case memories, inbox messages and staged agent cards for the patient. The caller commits."""
    out = {}
    for name, model in (("case_memories", CaseMemory), ("messages", PatientMessage), ("agent_actions", AgentAction)):
        out[name] = (await session.execute(delete(model).where(model.patient_id == patient_id))).rowcount or 0
    return out
