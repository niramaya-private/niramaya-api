"""Retrieval over the doctor's knowledge entries and case memories: pgvector distance plus word overlap, own rows only."""
import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CaseMemory, KbEntry
from app.agents.smalltalk import FILLER
from app.providers import embed
from app.rag.pipeline import content

log = logging.getLogger("niramaya.kb")
MIN_SCORE = 0.3
STRONG_SIM = 0.45
# Words that appear in many questions and rules without saying what they are about. They never count as a match on their own.
GENERIC = {"before", "after", "with", "have", "what", "did", "how", "about", "treated", "treat", "prescribe", "prescribed", "protocol", "patient", "patients", "previous", "previously", "earlier", "ever", "when", "which", "should", "would", "could", "need", "give", "does", "doctor", "problem", "diagnosis", "diagnosed", "medicines", "medicine", "advice", "unknown", "age", "after", "about", "years", "year"} | FILLER


async def embed_one(text: str) -> list[float] | None:
    """The embedding, or None when embeddings are down: retrieval then falls back to word overlap."""
    try:
        return (await embed.embed([text]))[0]
    except embed.EmbedError:
        return None


async def search(session: AsyncSession, model, doctor_id: uuid.UUID, query: str, limit: int = 4) -> list[tuple]:
    """[(row, score)] best first. model is KbEntry or CaseMemory. Only this doctor's rows, enabled ones for the knowledge base."""
    cond = [model.doctor_user_id == doctor_id]
    if model is KbEntry:
        cond.append(KbEntry.enabled.is_(True))
    qt = content(query)
    if not qt:
        return []
    qv = await embed_one(query)
    rows: dict[uuid.UUID, tuple] = {}
    if qv is not None:
        d = model.embedding.cosine_distance(qv).label("d")
        for r, dist in (await session.execute(select(model, d).where(*cond, model.embedding.is_not(None)).order_by("d").limit(30))).all():
            rows[r.id] = (r, 1 - float(dist))
    for r in (await session.scalars(select(model).where(*cond, model.embedding.is_(None)).limit(60))).all():
        rows[r.id] = (r, 0.0)
    meaningful = qt - GENERIC
    if not meaningful:
        return []
    scored = []
    for r, sim in rows.values():
        text = (r.title + " " + r.body) if model is KbEntry else r.text
        overlap = meaningful & (content(text) - GENERIC)
        shared = len(overlap)
        # One shared word is enough only when the question is about that one thing, or the embedding agrees. A stray word is not a match.
        if shared >= 2 or (shared == 1 and (len(meaningful) == 1 or sim >= STRONG_SIM)):
            scored.append((r, 0.5 * max(sim, 0.0) + 0.5 * min(1.0, shared / 2)))
    return [(r, s) for r, s in sorted(scored, key=lambda x: -x[1]) if s >= MIN_SCORE][:limit]
