"""Empties the database of everything except the imported drug reference tables, then creates the team accounts.

Run: docker compose exec api python -m scripts.reset_team
Local use only. It deletes all patients, consults, prescriptions, audit rows and settings.
"""
import asyncio

from sqlalchemy import text

from app import graph
from app.bootstrap import ensure_team
from app.db import Base, SessionLocal, init_db

KEEP = {"drug_brands", "drug_pairs", "drug_imports", "drug_ingredients"}


async def wipe() -> tuple[int, int]:
    """Empties everything except the drug reference tables and recreates the 15 team accounts. Returns (tables emptied, accounts made)."""
    await init_db()
    tables = [t.name for t in Base.metadata.sorted_tables if t.name not in KEEP]
    async with SessionLocal() as s:
        await s.execute(text("TRUNCATE " + ", ".join(tables) + " RESTART IDENTITY CASCADE"))
        await s.execute(text("ALTER SEQUENCE IF EXISTS prescription_number_seq RESTART WITH 1"))
        await s.commit()
        made = await ensure_team(s, only_if_empty=False)
    try:  # the patient graph is rebuilt from Postgres, so drop what belongs to the old patients
        async with graph.get_driver().session() as g:
            await g.run("MATCH (p:Patient) DETACH DELETE p")
    except Exception as exc:
        print("graph not cleared:", type(exc).__name__)
    return len(tables), made


async def main() -> None:
    tables, made = await wipe()
    await graph.close()
    print(f"reset done: {tables} tables emptied, {made} accounts created")


if __name__ == "__main__":
    asyncio.run(main())
