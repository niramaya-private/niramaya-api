"""Rebuild every stored embedding with the provider the environment selects (run after OPENROUTER_API_KEY is set or OPENROUTER_EMBED_MODEL changes, because vectors from different models, and offline hash vectors, are not comparable).

  docker compose exec -T api python -m scripts.reindex_embeddings          # counts only
  docker compose exec -T api python -m scripts.reindex_embeddings --yes    # re-embeds patient chunks, knowledge entries and case memories

It stops at the first provider error and keeps what it has done, so it can be run again. Uses provider credits."""
import asyncio
import sys

from sqlalchemy import delete, func, select

from app import graph
from app.db import SessionLocal
from app.models import CaseMemory, Chunk, KbEntry, Patient
from app.providers import embed
from app.rag import index

BATCH = 64


async def main(yes: bool) -> None:
    print("provider:", embed.status()["provider"])
    async with SessionLocal() as s:
        counts = {m.__tablename__: await s.scalar(select(func.count()).select_from(m)) for m in (Chunk, KbEntry, CaseMemory)}
    print("rows:", counts)
    if not yes:
        print("Nothing changed. Run again with --yes to re-embed.")
        return
    async with SessionLocal() as s:  # chunks are rebuilt from the record: clearing them makes the index sync embed every fact again
        await s.execute(delete(Chunk))
        await s.commit()
        for p in (await s.scalars(select(Patient))).all():
            n = len(await index.sync(s, p))
            print(f"  patient {str(p.id)[:8]}: {n} chunks")
        for model, text_of in ((KbEntry, lambda r: f"{r.title}. {r.body}"), (CaseMemory, lambda r: r.text)):
            rows = (await s.scalars(select(model))).all()
            for i in range(0, len(rows), BATCH):
                part = rows[i:i + BATCH]
                for r, v in zip(part, await embed.embed([text_of(r) for r in part])):
                    r.embedding = v
                await s.commit()
            print(f"  {model.__tablename__}: {len(rows)} re-embedded")
    await graph.close()


if __name__ == "__main__":
    asyncio.run(main("--yes" in sys.argv))
