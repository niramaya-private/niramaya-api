from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import graph_sync
from app.clinical.common import get_owned, soft_delete
from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.core.errors import Conflict
from app.db import get_session
from app.models import Allergy
from app.patients.access import authorize
from fastapi import BackgroundTasks

router = APIRouter(prefix="/api/patients/{patient_id}/allergies", tags=["allergies"])
SEVERITIES = {"mild", "moderate", "severe"}


class AllergyIn(BaseModel):
    substance: str = Field(min_length=2, max_length=120)
    reaction: str | None = Field(default=None, max_length=200)
    severity: str | None = None

    @field_validator("substance")
    @classmethod
    def _s(cls, v):
        v = v.strip()
        if len(v) < 2:
            raise ValueError("substance is required")
        return v

    @field_validator("severity")
    @classmethod
    def _sev(cls, v):
        if v is not None and v not in SEVERITIES:
            raise ValueError(f"must be one of {', '.join(sorted(SEVERITIES))}")
        return v


def d(a: Allergy) -> dict:
    return {"id": a.id, "substance": a.substance, "reaction": a.reaction, "severity": a.severity,
            "created_at": a.created_at}


@router.get("")
async def list_allergies(patient_id: str, principal: Principal = Depends(current_principal),
                         session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "allergies")
    rows = (await session.scalars(select(Allergy).where(Allergy.patient_id == p.id, Allergy.deleted_at.is_(None))
                                  .order_by(Allergy.created_at))).all()
    await session.commit()
    return ok([d(a) for a in rows])


@router.post("", status_code=201)
async def add_allergy(patient_id: str, body: AllergyIn, bg: BackgroundTasks,
                      principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "allergies")
    dup = await session.scalar(select(Allergy).where(
        Allergy.patient_id == p.id, Allergy.deleted_at.is_(None), Allergy.substance.ilike(body.substance)))
    if dup:
        raise Conflict("ALLERGY_EXISTS", "That allergy is already recorded.", {"id": str(dup.id)})
    a = Allergy(patient_id=p.id, created_by_user_id=principal.user_id, **body.model_dump())
    session.add(a)
    await session.commit()
    bg.add_task(graph_sync.sync_patient, p.id)
    return ok(d(a))


@router.delete("/{allergy_id}")
async def delete_allergy(patient_id: str, allergy_id: str, bg: BackgroundTasks,
                         principal: Principal = Depends(current_principal),
                         session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "allergies")
    a = await get_owned(session, Allergy, allergy_id, p.id, "ALLERGY_NOT_FOUND")
    soft_delete(a)
    await session.commit()
    bg.add_task(graph_sync.sync_patient, p.id)
    return ok({"deleted": True})
