"""What a patient can see and do about their own data: who looked, a full copy, a nominee, a request to be erased."""
from sqlalchemy import or_, select
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict
from app.db import get_session, utcnow
from app.models import (AccessGrant, AgentConversation, Allergy, Appointment, AuditLog, CareItem, Condition, DoseEvent, LabResult, Medication, PatientNominee, Prescription,
                        PrescriptionItem, PrivacyRequest, User, VisitSummary, Vital)
from app.dataportability.builder import build_export
from app.patients.access import authorize

router = APIRouter(prefix="/api/patients/me", tags=["privacy"])
patient_only = require_role("patient")

ACTIONS = {"read": "viewed", "write": "changed"}


DEVICE_LABELS = {"hardware.qr_scan": "scanned your QR code at the desk", "hardware.document_capture": "photographed a document for your record"}


def _label(action: str) -> str:
    if action in DEVICE_LABELS:
        return DEVICE_LABELS[action]
    if action == "patient.read.emergency_public":
        return "opened your public emergency card link"
    kind = "changed" if ".write." in action else "viewed"
    what = action.split(".")[-1].replace("_", " ")
    return f"{kind} your {what}"


DEVICE_KIND = {"hardware.qr_scan": "qr_scan", "hardware.document_capture": "document_capture"}


def _who(e, names: dict) -> str:
    if e.action in DEVICE_LABELS:   # the device name only, never an id or secret
        return (e.details or {}).get("device") or names.get(e.actor_user_id) or "Desk device"
    return names.get(e.actor_user_id) or ("Someone" if not e.actor_user_id else "A staff member")


def collapse(events: list[dict]) -> list[dict]:
    """One page load reads many things. Show one line per person, kind of action and minute, newest first."""
    seen, out = set(), []
    for e in events:
        key = (e["who"], e["verb"], e["allowed"], e["when"].strftime("%Y%m%d%H%M"))
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


@router.get("/access-log")
async def access_log(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "access_log")
    now = utcnow()
    grants = (await session.scalars(select(AccessGrant).where(AccessGrant.patient_id == p.id).order_by(AccessGrant.created_at.desc()).limit(50))).all()
    events = (await session.scalars(select(AuditLog).where(AuditLog.patient_id == p.id, or_(AuditLog.actor_user_id.is_(None), AuditLog.actor_user_id != principal.user_id),
                                                    or_(AuditLog.action.like("patient.%"), AuditLog.action.in_(list(DEVICE_LABELS))))
                                    .order_by(AuditLog.id.desc()).limit(100))).all()
    ids = {g.grantee_user_id for g in grants} | {e.actor_user_id for e in events if e.actor_user_id}
    names = {u.id: (u.name or "A staff member") for u in (await session.scalars(select(User).where(User.id.in_(ids)))).all()} if ids else {}
    await session.commit()
    return ok({
        "grants": [{"id": g.id, "who": names.get(g.grantee_user_id), "scopes": g.scopes, "how": {"qr": "You showed your QR code", "break_glass": "Emergency access", "manual": "You allowed it"}.get(g.source, g.source),
                    "from": g.created_at, "until": g.expires_at, "ended": g.revoked_at, "active": g.revoked_at is None and g.expires_at > now, "emergency": g.source == "break_glass"} for g in grants],
        "events": collapse([{"when": e.ts, "who": _who(e, names), "role": e.actor_role, "what": _label(e.action), "kind": DEVICE_KIND.get(e.action),
                             "verb": "changed" if (".write." in e.action or e.action == "hardware.document_capture") else "viewed", "allowed": e.outcome == "allow"} for e in events]),
        "note": "Every time someone other than you opens or changes your record, it is written here.",
    })


@router.get("/export")
async def export(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "export")
    out = await build_export(session, p)
    add_audit(session, "privacy.export", "allow", actor_user_id=principal.user_id, actor_role="patient", patient_id=p.id, ip=principal.ip)
    await session.commit()
    return ok(out)


class NomineeIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    relation: str = Field(min_length=2, max_length=40)
    contact: str = Field(min_length=5, max_length=160)


@router.get("/nominee")
async def get_nominee(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "nominee")
    n = await session.get(PatientNominee, p.id)
    await session.commit()
    return ok(n and {"name": n.name, "relation": n.relation, "contact": n.contact, "updated_at": n.updated_at}, {"note": "A person who may act for you if you cannot."})


@router.put("/nominee")
async def put_nominee(body: NomineeIn, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "nominee")
    n = await session.get(PatientNominee, p.id) or PatientNominee(patient_id=p.id, name="", relation="", contact="")
    n.name, n.relation, n.contact, n.updated_at = body.name.strip(), body.relation.strip(), body.contact.strip(), utcnow()
    session.add(n)
    await session.commit()
    return ok({"name": n.name, "relation": n.relation, "contact": n.contact, "updated_at": n.updated_at})


class ErasureIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


RETENTION = ("Medical records written with a doctor must be kept for the period the law requires. A person at the clinic reviews your request, "
             "removes what can be removed and tells you what had to stay and why. Nothing is deleted automatically.")


@router.get("/erasure-requests")
async def my_requests(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "privacy_requests")
    rows = (await session.scalars(select(PrivacyRequest).where(PrivacyRequest.patient_id == p.id).order_by(PrivacyRequest.created_at.desc()).limit(10))).all()
    await session.commit()
    return ok([{"id": r.id, "status": r.status, "created_at": r.created_at, "resolved_at": r.resolved_at, "resolution_note": r.resolution_note} for r in rows], {"retention": RETENTION})


@router.post("/erasure-requests", status_code=201)
async def request_erasure(body: ErasureIn, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "privacy_requests")
    if await session.scalar(select(PrivacyRequest.id).where(PrivacyRequest.patient_id == p.id, PrivacyRequest.status == "open")):
        raise Conflict("ERASURE_ALREADY_REQUESTED", "You already have an open request. The clinic will contact you.")
    r = PrivacyRequest(patient_id=p.id, kind="erasure", reason=(body.reason or "").strip() or None)
    session.add(r)
    await session.commit()
    return ok({"id": r.id, "status": r.status, "created_at": r.created_at}, {"retention": RETENTION})
