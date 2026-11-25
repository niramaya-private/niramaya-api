"""Idempotent synthetic data. Run: docker compose exec api python -m scripts.seed"""
import asyncio

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db import SessionLocal, init_db
from app.models import Patient, User

STAFF = [
    ("doctor@niramaya.demo", "doctor", "Dr. Asha Rao"),
    ("doctor2@niramaya.demo", "doctor", "Dr. Vikram Shah"),
    ("admin@niramaya.demo", "admin", "Admin Demo"),
    ("admin2@niramaya.demo", "admin", "Second Admin"),
    ("desk@niramaya.demo", "frontdesk", "Front Desk"),
]
PATIENTS = [
    ("ravi.kumar@niramaya.demo", "Ravi Kumar", "hi"),
    ("meera.nair@niramaya.demo", "Meera Nair", "ml"),
    ("arjun.iyer@niramaya.demo", "Arjun Iyer", "ta"),
]


async def main() -> None:
    await init_db()
    async with SessionLocal() as s:
        for ident, role, name in STAFF:
            await s.execute(pg_insert(User).values(identifier=ident, kind="email", role=role, name=name,
                                                   preferred_language="en", disabled=False)
                            .on_conflict_do_nothing(index_elements=["identifier"]))
        for ident, name, lang in PATIENTS:
            await s.execute(pg_insert(User).values(identifier=ident, kind="email", role="patient", name=name,
                                                   preferred_language=lang, disabled=False)
                            .on_conflict_do_nothing(index_elements=["identifier"]))
            uid = await s.scalar(select(User.id).where(User.identifier == ident))
            await s.execute(pg_insert(Patient).values(user_id=uid).on_conflict_do_nothing(index_elements=["user_id"]))
        await s.commit()
    print("seeded: 4 staff, 3 patients")


if __name__ == "__main__":
    asyncio.run(main())
