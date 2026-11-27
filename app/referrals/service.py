"""Referral rules: the state machine, consent grants and attachment checks. No FastAPI here."""
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import brief
from app.audit.service import add_audit
from app.core.deps import Principal
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import utcnow
from app.models import AccessGrant, Document, LabResult, Patient, Prescription, User
from app.patients.access import active_grant
from app.referrals.models import Referral

OFFER_DAYS = 14
TERMINAL = ("declined", "revoked", "expired", "completed")
CONSENTED = ("patient_accepted", "doctor_accepted", "completed")  # states the receiving doctor may see


def audit(session: AsyncSession, action: str, principal: Principal, ref: Referral, outcome: str = "allow", **details) -> None:
    add_audit(session, action, outcome, actor_user_id=principal.user_id, actor_role=principal.role, resource_type="referral",
              resource_id=str(ref.id), patient_id=ref.patient_id, ip=principal.ip, details={"status": ref.status, **details} or None)


def _event(ref: Referral, status: str, role: str) -> None:
    ref.events = [*(ref.events or []), {"status": status, "role": role, "at": utcnow().isoformat()}]
    ref.status, ref.updated_at = status, utcnow()


async def end_grant(session: AsyncSession, ref: Referral) -> None:
    if ref.grant_id:
        g = await session.get(AccessGrant, ref.grant_id)
        if g is not None and g.revoked_at is None:
            g.revoked_at = utcnow()


async def refresh(session: AsyncSession, ref: Referral, principal: Principal | None = None) -> Referral:
    """Apply expiry lazily. The caller commits."""
    now = utcnow()
    expired = (ref.status == "sent" and ref.offer_expires_at <= now) or (
        ref.status in ("patient_accepted", "doctor_accepted") and ref.to_doctor_id is not None and ref.grant_expires_at and ref.grant_expires_at <= now)
    if expired:
        _event(ref, "expired", "system")
        await end_grant(session, ref)
        add_audit(session, "referral.expire", "allow", actor_role="system", resource_type="referral", resource_id=str(ref.id), patient_id=ref.patient_id)
    return ref


async def load(session: AsyncSession, ref_id: str, *, lock: bool = False) -> Referral:
    try:
        rid = uuid.UUID(ref_id)
    except ValueError:
        raise ValidationError("INVALID_ID", "That id is not valid.")
    ref = await session.get(Referral, rid, with_for_update=lock)
    if ref is None:
        raise NotFound("REFERRAL_NOT_FOUND", "No such referral.")
    return await refresh(session, ref)


def _bad(ref: Referral, want: str) -> Conflict:
    return Conflict("REFERRAL_BAD_STATE", f"This referral is {ref.status}; it cannot be {want} now.", {"status": ref.status})


async def names(session: AsyncSession, ids) -> dict:
    ids = {i for i in ids if i}
    return {u.id: u.name for u in (await session.scalars(select(User).where(User.id.in_(ids)))).all()} if ids else {}


async def build_attachments(session: AsyncSession, patient: Patient, items: list[dict], summary_confirmed: bool) -> list[dict]:
    """Only confirmed labs, signed prescriptions, live documents and a confirmed summary. Anything else is refused."""
    out, seen = [], set()
    for it in items:
        t, raw = it["type"], it.get("id")
        if (t, raw) in seen:
            continue
        seen.add((t, raw))
        if t == "summary":
            if not summary_confirmed:
                raise ValidationError("SUMMARY_NOT_CONFIRMED", "Confirm the summary before attaching it (it is machine drafted).")
            b = await brief.build(session, patient)
            lines = [x["text"] for k in ("conditions", "allergies", "medicines") for x in b.get(k, [])]
            out.append({"type": "summary", "id": None, "label": "Chart summary", "lines": lines})
            continue
        try:
            oid = uuid.UUID(str(raw))
        except ValueError:
            raise ValidationError("ATTACHMENT_NOT_ALLOWED", "That attachment is not allowed.", {"type": t})
        if t == "lab":
            x = await session.get(LabResult, oid)
            ok = x is not None and x.patient_id == patient.id and x.status == "confirmed"
            label = f"{x.analyte} {x.value:g} {x.unit or ''}".strip() if ok else ""
        elif t == "prescription":
            x = await session.get(Prescription, oid)
            ok = x is not None and x.patient_id == patient.id and x.status == "signed"
            label = f"Prescription {x.number}" if ok else ""
        elif t == "document":
            x = await session.get(Document, oid)
            ok = x is not None and x.patient_id == patient.id and x.deleted_at is None
            label = x.filename if ok else ""
        else:
            ok, label = False, ""
        if not ok:
            raise ValidationError("ATTACHMENT_NOT_ALLOWED", "That attachment is not allowed: it must be this patient's confirmed lab, signed prescription or an uploaded document.", {"type": t})
        out.append({"type": t, "id": str(oid), "label": label})
    return out


async def patient_accept(session: AsyncSession, ref: Referral, principal: Principal, days: int | None) -> None:
    if ref.status != "sent":
        raise _bad(ref, "accepted")
    days = min(days or ref.access_days, ref.access_days)
    _event(ref, "patient_accepted", "patient")
    ref.patient_accepted_at = utcnow()
    ref.access_days = days
    if ref.to_doctor_id:
        g = AccessGrant(patient_id=ref.patient_id, grantee_user_id=ref.to_doctor_id, scopes=["referral"], source="manual", via="referral",
                        granted_by_user_id=principal.user_id, expires_at=utcnow() + timedelta(days=days))
        session.add(g)
        await session.flush()
        ref.grant_id, ref.grant_expires_at = g.id, g.expires_at
    audit(session, "referral.patient_accept", principal, ref, access_days=days, grant=bool(ref.grant_id))


async def patient_decline(session: AsyncSession, ref: Referral, principal: Principal, reason: str | None) -> None:
    if ref.status != "sent":
        raise _bad(ref, "declined")
    _event(ref, "declined", "patient")
    ref.declined_by, ref.decline_reason = "patient", reason
    audit(session, "referral.patient_decline", principal, ref)


async def revoke(session: AsyncSession, ref: Referral, principal: Principal, *, by: str) -> None:
    ok = ("sent", "patient_accepted", "doctor_accepted") if by == "doctor" else ("patient_accepted", "doctor_accepted")
    if ref.status not in ok:
        raise _bad(ref, "revoked")
    _event(ref, "revoked", by)
    await end_grant(session, ref)
    audit(session, "referral.revoke", principal, ref, by=by)


def receiver_check(ref: Referral, principal: Principal) -> None:
    """The receiving doctor sees nothing before the patient consented."""
    if ref.to_doctor_id != principal.user_id or ref.patient_accepted_at is None:
        raise NotFound("REFERRAL_NOT_FOUND", "No such referral.")


async def doctor_accept(session: AsyncSession, ref: Referral, principal: Principal) -> None:
    receiver_check(ref, principal)
    if ref.status != "patient_accepted":
        raise _bad(ref, "accepted")
    _event(ref, "doctor_accepted", "doctor")
    audit(session, "referral.doctor_accept", principal, ref)


async def doctor_decline(session: AsyncSession, ref: Referral, principal: Principal, reason: str | None) -> None:
    receiver_check(ref, principal)
    if ref.status != "patient_accepted":
        raise _bad(ref, "declined")
    _event(ref, "declined", "doctor")
    ref.declined_by, ref.decline_reason = "doctor", reason
    await end_grant(session, ref)
    audit(session, "referral.doctor_decline", principal, ref)


async def complete(session: AsyncSession, ref: Referral, principal: Principal, text: str) -> None:
    receiver_check(ref, principal)
    if ref.status != "doctor_accepted":
        raise _bad(ref, "completed")
    _event(ref, "completed", "doctor")
    ref.reply_text, ref.reply_by_user_id, ref.reply_at = text, principal.user_id, utcnow()
    await end_grant(session, ref)
    audit(session, "referral.complete", principal, ref, chars=len(text))


async def may_see_patient_name(session: AsyncSession, ref: Referral, principal: Principal) -> bool:
    return principal.user_id == ref.from_doctor_id and await active_grant(session, ref.patient_id, principal.user_id, "read") is not None
