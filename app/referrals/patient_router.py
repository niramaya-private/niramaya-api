"""Patient side of referrals: see what was proposed, accept (consent), decline, revoke."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import NotFound
from app.db import get_session
from app.patients.access import authorize
from app.notifications.events import referral_changed
from app.realtime.hub import hub
from app.referrals import service
from app.referrals.models import Referral
from app.referrals.present import referral_dict
from app.referrals.router import STATUSES, pdf_response, render_letter
from app.referrals.schemas import AcceptIn, ReasonIn

router = APIRouter(prefix="/api/patients/me/referrals", tags=["referrals"])
patient_only = require_role("patient")


async def _own(session, principal: Principal, ref_id: str, scope: str, resource: str, *, lock: bool = False):
    p = await authorize(session, principal, "me", scope, resource)
    ref = await service.load(session, ref_id, lock=lock)
    if ref.patient_id != p.id:
        await session.commit()
        raise NotFound("REFERRAL_NOT_FOUND", "No such referral.")
    return p, ref


async def _out(session, ref: Referral, detail: bool = False) -> dict:
    nm = await service.names(session, [ref.from_doctor_id, ref.to_doctor_id, ref.reply_by_user_id])
    d = referral_dict(ref, nm, None, show_patient=False)
    d["reply"] = d["reply"] if ref.status == "completed" else None
    if detail:
        d["consent"] = {"scopes": ["referral"], "default_access_days": ref.access_days, "what_is_shared": [a["label"] for a in ref.attachments or []] + ["Reason and note"],
                        "who": d["to"].get("name"), "external_no_access": ref.to_doctor_id is None}
    return d


@router.get("")
async def mine(status: str | None = Query(None, pattern=STATUSES), principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "referrals")
    rows = [await service.refresh(session, r) for r in (await session.scalars(select(Referral).where(Referral.patient_id == p.id).order_by(Referral.created_at.desc()).limit(100))).all()]
    if status:
        rows = [r for r in rows if r.status == status]
    out = [await _out(session, r) for r in rows]
    await session.commit()
    return ok(out, {"count": len(out), "pending": sum(1 for r in rows if r.status == "sent")})


@router.get("/{ref_id}")
async def one(ref_id: str, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    _, ref = await _own(session, principal, ref_id, "read", "referrals")
    out = await _out(session, ref, True)
    await session.commit()
    return ok(out)


async def _do(session, principal, ref_id: str, fn, *args):
    _, ref = await _own(session, principal, ref_id, "write", "referrals", lock=True)
    try:
        await fn(session, ref, principal, *args)
    except Exception:
        await session.commit()
        raise
    await referral_changed(session, ref, [(uid, "doctor") for uid in {ref.from_doctor_id, ref.to_doctor_id if ref.patient_accepted_at else None} - {None}])
    await session.commit()
    for uid in {ref.from_doctor_id, ref.to_doctor_id if ref.patient_accepted_at else None} - {None}:
        await hub.publish(uid, "referral_update", {"referral_id": str(ref.id), "status": ref.status})
    return ok(await _out(session, ref, True))


@router.post("/{ref_id}/accept")
async def accept(ref_id: str, body: AcceptIn | None = None, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    return await _do(session, principal, ref_id, service.patient_accept, body.access_days if body else None)


@router.post("/{ref_id}/decline")
async def decline(ref_id: str, body: ReasonIn | None = None, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    return await _do(session, principal, ref_id, service.patient_decline, (body.reason.strip() if body and body.reason else None))


@router.post("/{ref_id}/revoke")
async def revoke(ref_id: str, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    return await _do(session, principal, ref_id, lambda s, r, p: service.revoke(s, r, p, by="patient"))


@router.get("/{ref_id}/letter.pdf")
async def letter_pdf(ref_id: str, lang: str = Query("en"), principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    _, ref = await _own(session, principal, ref_id, "read", "referral_letter")
    pdf = await render_letter(session, ref, lang)
    await session.commit()
    return pdf_response(ref, pdf)
