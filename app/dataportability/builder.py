"""Everything held for one patient, as plain data. Shared by the inline /export route and the zip job."""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.caregivers.models import CaregiverLink
from app.db import utcnow
from app.emergency.models import EmergencyProfile
from app.models import (AccessGrant, AgentConversation, Allergy, Appointment, CareItem, Condition, DoseEvent, Document, LabResult, Medication, Patient, PatientMessage,
                        PatientNominee, Prescription, PrescriptionItem, User, VisitSummary, Vital)
from app.vaccines.models import Vaccination


def row(r, skip=("patient_id",)) -> dict:
    return {c.name: getattr(r, c.name) for c in r.__table__.columns if c.name not in skip}


async def build_export(session: AsyncSession, patient: Patient) -> dict:
    """Only rows whose patient_id is this patient (and this user's own conversations) are read. Secrets are never included."""
    async def rows(model, *cond):
        return (await session.scalars(select(model).where(model.patient_id == patient.id, *cond))).all()

    user = await session.get(User, patient.user_id)
    rx = await rows(Prescription)
    items = (await session.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id.in_([r.id for r in rx])))).all() if rx else []
    prof = await session.get(EmergencyProfile, patient.id)
    nominee = await session.get(PatientNominee, patient.id)
    convs = (await session.scalars(select(AgentConversation).where(AgentConversation.user_id == patient.user_id))).all()
    return {
        "exported_at": utcnow(), "format": "niramaya-export-1", "note": "Everything Niramaya holds for you, as you asked. Synthetic demo data.",
        "profile": {"name": user.name, "contact": user.identifier, "language": user.preferred_language, "date_of_birth": patient.date_of_birth, "sex": patient.sex,
                    "blood_group": patient.blood_group, "height_cm": patient.height_cm, "weight_kg": patient.weight_kg},
        "allergies": [row(r) for r in await rows(Allergy, Allergy.deleted_at.is_(None))],
        "conditions": [row(r) for r in await rows(Condition, Condition.deleted_at.is_(None))],
        "medicines": [row(r) for r in await rows(Medication, Medication.deleted_at.is_(None))],
        "dose_history": [row(r) for r in await rows(DoseEvent)],
        "vitals": [row(r) for r in await rows(Vital)],
        "lab_results": [row(r) for r in await rows(LabResult, LabResult.status != "discarded")],
        "prescriptions": [{**row(r), "items": [row(i, skip=("prescription_id",)) for i in items if i.prescription_id == r.id]} for r in rx],
        "care_plan": [row(r) for r in await rows(CareItem)],
        "visit_summaries": [row(r) for r in await rows(VisitSummary)],
        "appointments": [row(r) for r in await rows(Appointment)],
        "access_grants": [row(r) for r in await rows(AccessGrant)],
        "vaccinations": [row(r) for r in await rows(Vaccination, Vaccination.deleted_at.is_(None))],
        "emergency_card_settings": prof and {"contact_name": prof.contact_name, "contact_phone": prof.contact_phone, "public_link_enabled": prof.public_enabled},
        "caregivers": [{k: v for k, v in row(r).items() if k != "code_hash"} for r in await rows(CaregiverLink)],
        "nominee": nominee and row(nominee),
        "messages": [row(r) for r in await rows(PatientMessage, PatientMessage.status != "draft")],
        "documents": [row(r, skip=("patient_id", "s3_key")) for r in await rows(Document, Document.deleted_at.is_(None))],
        "assistant_conversations": [{"id": c.id, "created_at": c.created_at, "messages": c.messages} for c in convs],
    }
