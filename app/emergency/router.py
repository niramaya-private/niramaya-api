"""The patient's emergency card, for offline caching, and the optional public link that shows only that card."""
import re
import secrets

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal, client_ip, require_role
from app.core.envelope import ok
from app.core.errors import NotFound
from app.core.ratelimit import enforce
from app.db import get_session, utcnow
from app.emergency import service
from app.emergency.models import EmergencyProfile
from app.models import Patient
from app.patients.access import authorize

router = APIRouter(tags=["emergency"])
patient_only = require_role("patient")
GROUPS = {"A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"}


class ContactIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=7, max_length=24)
    blood_group: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return v.strip()

    @field_validator("phone")
    @classmethod
    def _phone(cls, v):
        v = re.sub(r"[\s\-()]", "", v)
        if not re.fullmatch(r"\+?\d{7,15}", v):
            raise ValueError("phone must be 7 to 15 digits, optionally starting with +")
        return v

    @field_validator("blood_group")
    @classmethod
    def _bg(cls, v):
        if v is not None and v.upper() not in GROUPS:
            raise ValueError("blood_group must be one of " + ", ".join(sorted(GROUPS)))
        return v and v.upper()


@router.get("/api/patients/me/emergency-card")
async def my_card(response: Response, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "emergency_card")
    card = await service.build_card(session, p)
    add_audit(session, "patient.read.emergency_card", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="emergency_card", patient_id=p.id, ip=principal.ip)
    await session.commit()
    response.headers["ETag"] = f'"{card["version"]}"'
    return ok(card)


@router.put("/api/patients/me/emergency-card/contact")
async def put_contact(body: ContactIn, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "emergency_card")
    prof = await service.get_profile(session, p.id)
    prof.contact_name, prof.contact_phone, prof.updated_at = body.name, body.phone, utcnow()
    if body.blood_group:
        p.blood_group = body.blood_group
    await session.commit()
    return ok({"emergency_contact": {"name": prof.contact_name, "phone": prof.contact_phone}, "blood_group": p.blood_group})


@router.delete("/api/patients/me/emergency-card/contact")
async def clear_contact(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "emergency_card")
    prof = await session.get(EmergencyProfile, p.id)
    if prof:
        prof.contact_name = prof.contact_phone = None
        prof.updated_at = utcnow()
    await session.commit()
    return ok({"emergency_contact": None})


@router.post("/api/patients/me/emergency-card/link", status_code=201)
async def enable_link(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "emergency_link")
    prof = await service.get_profile(session, p.id)
    token = secrets.token_urlsafe(24)
    prof.public_token_hash, prof.public_enabled, prof.public_created_at, prof.updated_at = service.hash_token(token), True, utcnow(), utcnow()
    await session.commit()
    return ok({"url_path": f"/api/emergency/{token}", "token": token, "created_at": prof.public_created_at},
              {"note": "Shown once. Turning the link on again replaces it."})


@router.delete("/api/patients/me/emergency-card/link")
async def revoke_link(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "emergency_link")
    prof = await session.get(EmergencyProfile, p.id)
    if prof:
        prof.public_token_hash, prof.public_enabled, prof.updated_at = None, False, utcnow()
    await session.commit()
    return ok({"enabled": False})


@router.get("/api/emergency/{token}")
async def public_card(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    """No sign in. Rate limited by IP and by link, every view and every refusal audited."""
    ip = client_ip(request)
    th = service.hash_token(token)
    for limit, kw in ((20, {"ip": ip}), (60, {"resource_id": th[:16]})):
        await enforce(session, "emergency.public_view", limit, 60, **kw)
    prof = await session.scalar(select(EmergencyProfile).where(EmergencyProfile.public_token_hash == th, EmergencyProfile.public_enabled.is_(True)))
    if prof is None:
        add_audit(session, "emergency.public_view", "deny", ip=ip, resource_type="emergency_link", resource_id=th[:16], details={"reason": "invalid_or_revoked"})
        await session.commit()
        raise NotFound("EMERGENCY_LINK_INVALID", "This emergency link is not valid.")
    patient = await session.get(Patient, prof.patient_id)
    card = await service.build_card(session, patient, public=True)
    add_audit(session, "emergency.public_view", "allow", actor_role="public", resource_type="emergency_link", resource_id=th[:16], patient_id=patient.id, ip=ip)
    add_audit(session, "patient.read.emergency_public", "allow", actor_role="public", resource_type="emergency_card", patient_id=patient.id, ip=ip)
    await session.commit()
    return ok(card)
