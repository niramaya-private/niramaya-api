"""Builds the minimal emergency card. Unknown is an explicit null or known=false, never a guess."""
import hashlib
import json
import uuid
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import utcnow
from app.emergency.models import EmergencyProfile
from app.models import Allergy, AuditLog, Condition, Medication, Patient


async def build_card(session: AsyncSession, patient: Patient, *, public: bool = False) -> dict:
    allergies = (await session.scalars(select(Allergy).where(Allergy.patient_id == patient.id, Allergy.deleted_at.is_(None)).order_by(Allergy.substance))).all()
    conds = (await session.scalars(select(Condition).where(Condition.patient_id == patient.id, Condition.deleted_at.is_(None), Condition.status == "active").order_by(Condition.name))).all()
    meds = (await session.scalars(select(Medication).where(Medication.patient_id == patient.id, Medication.deleted_at.is_(None), Medication.status == "active").order_by(Medication.name))).all()
    prof = await session.get(EmergencyProfile, patient.id)
    contact = {"name": prof.contact_name, "phone": prof.contact_phone} if prof and prof.contact_name and prof.contact_phone else None
    card = {
        "blood_group": patient.blood_group or None,
        "allergies": [{"substance": a.substance, "reaction": a.reaction, "severity": a.severity} for a in allergies],
        "conditions": [{"name": c.name, "since": c.since} for c in conds],
        "medicines": [{"name": m.name, "generic_name": m.generic_name, "dose_text": m.dose_text, "times": m.times} for m in meds],
        "emergency_contact": contact,
        "known": {"allergies": bool(allergies), "conditions": bool(conds), "medicines": bool(meds),
                  "blood_group": bool(patient.blood_group), "emergency_contact": contact is not None},
    }
    card["version"] = hashlib.sha256(json.dumps(card, sort_keys=True, default=str).encode()).hexdigest()[:16]
    card["generated_at"] = utcnow()
    if not public:
        views = await session.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.patient_id == patient.id, AuditLog.action == "emergency.public_view", AuditLog.outcome == "allow",
            AuditLog.ts > utcnow() - timedelta(days=30))) or 0
        card["public_link"] = {"enabled": bool(prof and prof.public_enabled), "created_at": prof.public_created_at if prof else None, "views_30d": views}
    else:
        card.pop("version")
    return card


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def get_profile(session: AsyncSession, patient_id: uuid.UUID) -> EmergencyProfile:
    prof = await session.get(EmergencyProfile, patient_id)
    if prof is None:
        prof = EmergencyProfile(patient_id=patient_id, public_enabled=False, updated_at=utcnow())
        session.add(prof)
    return prof
