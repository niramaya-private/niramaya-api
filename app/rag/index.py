import hashlib
import logging

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Chunk, Patient
from app.providers import embed
from app.rag import facts

log = logging.getLogger("niramaya.rag")


def _h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def sync(session: AsyncSession, patient: Patient) -> list[Chunk]:
    """Bring the index in line with the record. Only changed facts are embedded. Raises EmbedError if embeddings are down."""
    wanted = {(f.source_type, f.source_id): f for f in await facts.build(session, patient)}
    have = {(c.source_type, c.source_id): c for c in (await session.scalars(select(Chunk).where(Chunk.patient_id == patient.id))).all()}
    stale = [c.id for k, c in have.items() if k not in wanted]
    if stale:
        await session.execute(delete(Chunk).where(Chunk.id.in_(stale)))
    todo = [(k, f) for k, f in wanted.items() if k not in have or have[k].text_hash != _h(f.text)]
    vectors = await embed.embed([f.text for _, f in todo])
    for (k, f), v in zip(todo, vectors):
        if k in have:
            have[k].text, have[k].text_hash, have[k].embedding = f.text, _h(f.text), v
        else:
            c = Chunk(patient_id=patient.id, source_type=f.source_type, source_id=f.source_id, text=f.text, text_hash=_h(f.text), embedding=v)
            session.add(c)
            have[k] = c
    await session.commit()
    return [c for k, c in have.items() if k in wanted]
