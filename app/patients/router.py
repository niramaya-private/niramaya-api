import uuid
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.auth.identifiers import normalize_identifier
from app.core.deps import Principal, current_principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import get_session, utcnow
from app.models import AccessGrant, Patient, User
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["patients"])

SEXES = {"female", "male", "other"}
BLOOD = {"A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"}


def patient_dict(p: Patient, user: User | None = None) -> dict:
    d = {"id": p.id, "date_of_birth": p.date_of_birth, "sex": p.sex, "blood_group": p.blood_group}
    if user is not None:
        d.update({"name": user.name, "preferred_language": user.preferred_language})
    return d


class PatientPatch(BaseModel):
    date_of_birth: date | None = None
    sex: str | None = None
    blood_group: str | None = None

    @field_validator("date_of_birth")
    @classmethod
    def _dob(cls, v):
        if v is not None and (v > date.today() or v.year < 1900):
            raise ValueError("date of birth must be between 1900 and today")
        return v

    @field_validator("sex")
    @classmethod
    def _sex(cls, v):
        if v is not None and v not in SEXES:
            raise ValueError(f"must be one of {', '.join(sorted(SEXES))}")
        return v

    @field_validator("blood_group")
    @classmethod
    def _bg(cls, v):
        if v is not None and v not in BLOOD:
            raise ValueError(f"must be one of {', '.join(sorted(BLOOD))}")
        return v


@router.get("/patients/{patient_id}")
async def get_patient(patient_id: str, principal: Principal = Depends(current_principal),
                      session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "profile")
    user = await session.get(User, p.user_id)
    await session.commit()
    return ok(patient_dict(p, user))


@router.patch("/patients/{patient_id}")
async def patch_patient(patient_id: str, body: PatientPatch, principal: Principal = Depends(current_principal),
                        session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "profile")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(p, k, v)
    await session.commit()
    return ok(patient_dict(p, await session.get(User, p.user_id)))


# ---- consent grants, managed by the patient ----
class GrantIn(BaseModel):
    grantee: str = Field(min_length=3, max_length=160, description="Doctor's email or phone")
    scopes: list[str] = Field(default=["read"], min_length=1, max_length=3)
    duration_minutes: int = Field(default=60, ge=5, le=7 * 24 * 60)

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, v):
        bad = set(v) - {"read", "write", "record"}
        if bad:
            raise ValueError(f"unknown scopes: {', '.join(sorted(bad))}")
        return sorted(set(v))


def grant_dict(g: AccessGrant, grantee: User | None = None) -> dict:
    d = {"id": g.id, "patient_id": g.patient_id, "grantee_user_id": g.grantee_user_id, "scopes": g.scopes,
         "source": g.source, "expires_at": g.expires_at, "revoked_at": g.revoked_at, "created_at": g.created_at,
         "active": g.revoked_at is None and g.expires_at > utcnow()}
    if grantee is not None:
        d["grantee_name"] = grantee.name
    return d


@router.post("/patients/me/access-grants", status_code=201)
async def create_grant(body: GrantIn, principal: Principal = Depends(require_role("patient")),
                       session: AsyncSession = Depends(get_session)):
    patient = await authorize(session, principal, "me", "write", "access_grant")
    _, ident = normalize_identifier(body.grantee)
    doctor = await session.scalar(select(User).where(User.identifier == ident))
    if doctor is None or doctor.role != "doctor" or doctor.disabled:
        raise NotFound("DOCTOR_NOT_FOUND", "No doctor with that email or phone.")
    existing = await session.scalar(select(AccessGrant).where(
        AccessGrant.patient_id == patient.id, AccessGrant.grantee_user_id == doctor.id,
        AccessGrant.revoked_at.is_(None), AccessGrant.expires_at > utcnow()))
    if existing is not None:
        raise Conflict("GRANT_EXISTS", "That doctor already has active access. Revoke it first to change it.",
                       {"grant_id": str(existing.id)})
    g = AccessGrant(patient_id=patient.id, grantee_user_id=doctor.id, scopes=body.scopes, source="manual",
                    granted_by_user_id=principal.user_id, expires_at=utcnow() + timedelta(minutes=body.duration_minutes))
    session.add(g)
    await session.commit()
    return ok(grant_dict(g, doctor))


@router.get("/patients/me/access-grants")
async def list_grants(include_inactive: bool = Query(False), principal: Principal = Depends(require_role("patient")),
                      session: AsyncSession = Depends(get_session)):
    patient = await authorize(session, principal, "me", "read", "access_grant")
    q = select(AccessGrant, User).join(User, User.id == AccessGrant.grantee_user_id).where(
        AccessGrant.patient_id == patient.id).order_by(AccessGrant.created_at.desc()).limit(100)
    if not include_inactive:
        q = q.where(AccessGrant.revoked_at.is_(None), AccessGrant.expires_at > utcnow())
    rows = (await session.execute(q)).all()
    return ok([grant_dict(g, u) for g, u in rows])


@router.delete("/patients/me/access-grants/{grant_id}")
async def revoke_grant(grant_id: str, principal: Principal = Depends(require_role("patient")),
                       session: AsyncSession = Depends(get_session)):
    patient = await authorize(session, principal, "me", "write", "access_grant")
    try:
        gid = uuid.UUID(grant_id)
    except ValueError:
        raise ValidationError("INVALID_ID", "That grant id is not valid.")
    g = await session.get(AccessGrant, gid)
    if g is None or g.patient_id != patient.id:
        raise NotFound("GRANT_NOT_FOUND", "No such grant.")
    if g.revoked_at is None:
        g.revoked_at = utcnow()
    await session.commit()
    return ok(grant_dict(g))


@router.get("/doctor/patients")
async def doctor_patients(principal: Principal = Depends(require_role("doctor")),
                          session: AsyncSession = Depends(get_session)):
    """Patients who currently let this doctor in."""
    now = utcnow()
    rows = (await session.execute(
        select(Patient, User, AccessGrant).join(User, User.id == Patient.user_id)
        .join(AccessGrant, AccessGrant.patient_id == Patient.id)
        .where(AccessGrant.grantee_user_id == principal.user_id, AccessGrant.revoked_at.is_(None),
               AccessGrant.expires_at > now).order_by(AccessGrant.created_at.desc()))).all()
    add_audit(session, "doctor.list_patients", "allow", actor_user_id=principal.user_id, actor_role="doctor",
              ip=principal.ip)
    await session.commit()
    best: dict = {}
    for p, u, g in rows:  # several grants can exist for one patient (new QR, rescans): show the longest lasting one
        if p.id not in best or g.expires_at > best[p.id][2].expires_at:
            best[p.id] = (p, u, g)
    ordered = sorted(best.values(), key=lambda t: t[2].created_at, reverse=True)
    return ok([{**patient_dict(p, u), "scopes": g.scopes, "access_expires_at": g.expires_at} for p, u, g in ordered])
