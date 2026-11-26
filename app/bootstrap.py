"""The accounts a fresh database starts with: for each of the five team members a doctor, a patient and an admin login.

One email serves all three roles through plus addresses (orajpal_be23+doctor@thapar.edu). Nothing else is created.
"""
import logging

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Patient, User

log = logging.getLogger("niramaya.bootstrap")

# (name, thapar email). Names come from the email ids in the project paper and the team chat.
TEAM = [
    ("Om Rajpal", "orajpal_be23@thapar.edu"),
    ("Jasleen Kaur", "jkaur2_be23@thapar.edu"),
    ("Jasvin Taneja", "jtaneja_be23@thapar.edu"),
    ("Mudrika Kumawat", "mkumawat_be23@thapar.edu"),
    ("Dhruv Gupta", "dgupta6_be23@thapar.edu"),
]
ROLES = ("doctor", "patient", "admin")


def plus(email: str, role: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name}+{role}@{domain}"


async def ensure_team(session: AsyncSession, only_if_empty: bool = True) -> int:
    """Creates the 15 accounts. With only_if_empty it does nothing when any user exists. Returns how many were created."""
    if only_if_empty and (await session.scalar(select(func.count()).select_from(User)) or 0) > 0:
        return 0
    made = 0
    for name, email in TEAM:
        for role in ROLES:
            ident = plus(email, role)
            if await session.scalar(select(User.id).where(User.identifier == ident)):
                continue
            u = User(identifier=ident, kind="email", role=role, name=f"Dr. {name}" if role == "doctor" else name, preferred_language="en")
            session.add(u)
            await session.flush()
            if role == "patient":
                session.add(Patient(user_id=u.id))
            made += 1
    await session.commit()
    if made:
        log.info("bootstrap created %s team accounts", made)
    return made
