"""Dated vaccination record. A patient entry is a Draft until a doctor confirms it. No schedule is invented."""
from datetime import date

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clinical.common import get_owned, soft_delete
from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.core.errors import Conflict, Forbidden, ValidationError
from app.db import get_session, utcnow
from app.patients.access import authorize
from app.vaccines.models import Vaccination

router = APIRouter(prefix="/api/patients/{patient_id}/vaccinations", tags=["vaccinations"])


class VacIn(BaseModel):
    vaccine: str = Field(min_length=2, max_length=120)
    dose_number: int | None = Field(default=None, ge=1, le=20)
    administered_on: date
    provider: str | None = Field(default=None, max_length=120)
    batch: str | None = Field(default=None, max_length=60)

    @field_validator("vaccine", "provider", "batch")
    @classmethod
    def _strip(cls, v):
        return v.strip() or None if isinstance(v, str) else v

    @field_validator("administered_on")
    @classmethod
    def _past(cls, v):
        if v > utcnow().date():
            raise ValueError("administered_on cannot be in the future")
        if v.year < 1900:
            raise ValueError("administered_on is not a plausible date")
        return v


class VacPatch(BaseModel):
    vaccine: str | None = Field(default=None, min_length=2, max_length=120)
    dose_number: int | None = Field(default=None, ge=1, le=20)
    administered_on: date | None = None
    provider: str | None = Field(default=None, max_length=120)
    batch: str | None = Field(default=None, max_length=60)

    @field_validator("administered_on")
    @classmethod
    def _past(cls, v):
        if v and v > utcnow().date():
            raise ValueError("administered_on cannot be in the future")
        return v


def out(v: Vaccination) -> dict:
    return {"id": v.id, "vaccine": v.vaccine, "dose_number": v.dose_number, "administered_on": v.administered_on, "provider": v.provider,
            "batch": v.batch, "source": v.source, "status": v.status, "confirmed_at": v.confirmed_at, "created_at": v.created_at, "updated_at": v.updated_at}


async def _dup(session, pid, vaccine, dose, day, skip=None):
    rows = (await session.scalars(select(Vaccination).where(Vaccination.patient_id == pid, Vaccination.deleted_at.is_(None), Vaccination.administered_on == day))).all()
    if any(r.id != skip and r.vaccine.lower() == vaccine.lower() and r.dose_number == dose for r in rows):
        raise Conflict("VACCINATION_DUPLICATE", "That vaccination is already recorded for that date.")


@router.get("")
async def list_vax(patient_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "vaccinations")
    rows = (await session.scalars(select(Vaccination).where(Vaccination.patient_id == p.id, Vaccination.deleted_at.is_(None)).order_by(Vaccination.administered_on.desc()))).all()
    await session.commit()
    return ok([out(r) for r in rows], {"schedule": "unknown", "gaps": "unknown",
                                       "counts": {"draft": sum(r.status == "draft" for r in rows), "confirmed": sum(r.status == "confirmed" for r in rows)},
                                       "note": "No vaccination schedule is assumed, so missing doses are Unknown."})


@router.post("", status_code=201)
async def add_vax(patient_id: str, body: VacIn, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "vaccinations")
    await _dup(session, p.id, body.vaccine, body.dose_number, body.administered_on)
    doctor = principal.role == "doctor"
    now = utcnow()
    v = Vaccination(patient_id=p.id, **body.model_dump(), source="doctor" if doctor else "patient", status="confirmed" if doctor else "draft",
                    confirmed_by_user_id=principal.user_id if doctor else None, confirmed_at=now if doctor else None, created_by_user_id=principal.user_id)
    session.add(v)
    if not doctor:
        await session.flush()
        from app.notifications.activity import vaccination_added
        await vaccination_added(session, p, v)
    await session.commit()
    return ok(out(v))


@router.patch("/{vax_id}")
async def edit_vax(patient_id: str, vax_id: str, body: VacPatch, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "vaccinations")
    v = await get_owned(session, Vaccination, vax_id, p.id, "VACCINATION_NOT_FOUND")
    if principal.role == "patient" and v.status == "confirmed":
        raise Conflict("VACCINATION_LOCKED", "A doctor confirmed this entry. Ask your doctor to change it.")
    data = body.model_dump(exclude_unset=True)
    if not data:
        raise ValidationError("EMPTY_UPDATE", "Nothing to change.")
    if data.get("vaccine") is None and "vaccine" in data:
        raise ValidationError("VALIDATION_ERROR", "vaccine cannot be empty.")
    if data.get("administered_on") is None and "administered_on" in data:
        raise ValidationError("VALIDATION_ERROR", "administered_on cannot be empty.")
    await _dup(session, p.id, data.get("vaccine", v.vaccine), data.get("dose_number", v.dose_number), data.get("administered_on", v.administered_on), skip=v.id)
    for k, val in data.items():
        setattr(v, k, val)
    v.updated_at = utcnow()
    if principal.role == "doctor":
        v.status, v.confirmed_by_user_id, v.confirmed_at = "confirmed", principal.user_id, utcnow()
    await session.commit()
    return ok(out(v))


@router.delete("/{vax_id}")
async def delete_vax(patient_id: str, vax_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "vaccinations")
    v = await get_owned(session, Vaccination, vax_id, p.id, "VACCINATION_NOT_FOUND")
    if principal.role == "patient" and v.status == "confirmed":
        raise Conflict("VACCINATION_LOCKED", "A doctor confirmed this entry. Ask your doctor to remove it.")
    soft_delete(v)
    await session.commit()
    return ok({"id": v.id, "deleted": True})


@router.post("/{vax_id}/confirm")
async def confirm_vax(patient_id: str, vax_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    if principal.role != "doctor":
        raise Forbidden("FORBIDDEN", "Only a doctor can confirm a vaccination.", {"required_roles": ["doctor"]})
    p = await authorize(session, principal, patient_id, "write", "vaccinations")
    v = await get_owned(session, Vaccination, vax_id, p.id, "VACCINATION_NOT_FOUND")
    if v.status != "confirmed":
        v.status, v.confirmed_by_user_id, v.confirmed_at, v.updated_at = "confirmed", principal.user_id, utcnow(), utcnow()
    await session.commit()
    return ok(out(v))
