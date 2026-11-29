"""Doctor side of referrals. The receiving doctor sees nothing until the patient accepts."""
import asyncio
import uuid
from datetime import timedelta

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import storage
from app.clinical.common import get_owned, parse_id
from app.config import get_settings
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, DependencyUnavailable, NotFound, ValidationError
from app.db import get_session, utcnow
from app.messages import service as messages
from app.models import Document, Patient, User
from app.patients.access import authorize
from app.notifications.events import referral_changed
from app.realtime.hub import hub
from app.referrals import draft, letter, packet, service
from app.referrals.models import Referral
from app.referrals.present import patient_names, referral_dict
from app.referrals.schemas import CompleteIn, DraftNoteIn, ReasonIn, ReferralIn

router = APIRouter(prefix="/api/referrals", tags=["referrals"])
doctor = require_role("doctor")
STATUSES = "^(sent|patient_accepted|doctor_accepted|completed|declined|expired|revoked)$"


async def _present(session, ref: Referral, principal: Principal) -> dict:
    nm = await service.names(session, [ref.from_doctor_id, ref.to_doctor_id, ref.reply_by_user_id])
    show = await service.may_see_patient_name(session, ref, principal) if principal.user_id == ref.from_doctor_id else True
    pn = (await patient_names(session, [ref.patient_id])).get(ref.patient_id) if show else None
    return referral_dict(ref, nm, pn)


async def _mine(session, ref_id: str, principal: Principal, *, lock: bool = False) -> Referral:
    """A referral the caller sent, or one addressed to them after the patient consented. Anything else does not exist for them."""
    ref = await service.load(session, ref_id, lock=lock)
    if ref.from_doctor_id == principal.user_id or (ref.to_doctor_id == principal.user_id and ref.patient_accepted_at is not None):
        return ref
    await _deny(session, ref, principal)


async def _deny(session, ref: Referral, principal: Principal):
    """Someone who is not a party (or the receiver before consent) gets a 404 and an audit row, never a hint."""
    service.audit(session, "referral.access", principal, ref, "deny", reason="NOT_A_PARTY")
    await session.commit()
    raise NotFound("REFERRAL_NOT_FOUND", "No such referral.")


async def _push(user_id, type_: str, ref: Referral) -> None:
    await hub.publish(user_id, type_, {"referral_id": str(ref.id), "status": ref.status})


@router.post("/draft-note")
async def draft_note(body: DraftNoteIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, body.patient_id, "read", "referral_draft")
    d = await draft.draft_note(session, p)
    await session.commit()
    if d is None:
        raise Conflict("REFERRAL_NOTHING_TO_DRAFT", "There is nothing in the chart to draft a note from. Write it yourself.")
    return ok(d, {"note": "Draft. Read it, edit it and confirm it before you send the referral."})


@router.post("", status_code=201)
async def create(body: ReferralIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, body.patient_id, "read", "referral_attachments")
    if body.note_machine_drafted and not body.note_confirmed:
        await session.commit()
        raise ValidationError("NOTE_NOT_CONFIRMED", "A machine drafted note must be confirmed by you before it is sent.")
    to_id = None
    if body.to_doctor_id:
        to_id = parse_id(body.to_doctor_id)
        d = await session.get(User, to_id)
        if d is None or d.role != "doctor" or d.disabled:
            await session.commit()
            raise NotFound("DOCTOR_NOT_FOUND", "No such doctor.")
        if to_id == principal.user_id:
            await session.commit()
            raise ValidationError("REFERRAL_SELF", "You cannot refer a patient to yourself.")
    try:
        atts = await service.build_attachments(session, p, [a.model_dump() for a in body.attachments], body.summary_confirmed)
    except Exception:
        await session.commit()  # keep the audit row of the read
        raise
    ext = body.external
    ref = Referral(patient_id=p.id, from_doctor_id=principal.user_id, to_doctor_id=to_id, ext_name=ext.name if ext else None,
                   ext_specialty=(ext.specialty or None) if ext else None, ext_contact=ext.contact if ext else None, reason=body.reason, urgency=body.urgency,
                   note=body.note, attachments=atts, access_days=body.access_days, offer_expires_at=utcnow() + timedelta(days=service.OFFER_DAYS),
                   events=[{"status": "sent", "role": "doctor", "at": utcnow().isoformat()}])
    session.add(ref)
    await session.flush()
    service.audit(session, "referral.create", principal, ref, urgency=ref.urgency, attachments=len(atts), external=ext is not None)
    m = messages.new(p.id, principal.user_id, "Referral request", f"Your doctor wants to refer you to another doctor. Reason: {ref.reason[:200]}. "
                     "Open Referrals in the app to accept or decline. Nothing is shared until you accept.", "followup")
    session.add(m)
    await session.flush()
    await messages.send(session, m, principal, "referral.notify_patient")
    await session.commit()
    return ok(await _present(session, ref, principal))


@router.get("/sent")
async def sent(status: str | None = Query(None, pattern=STATUSES), limit: int = Query(100, ge=1, le=200), principal: Principal = Depends(doctor),
               session: AsyncSession = Depends(get_session)):
    q = select(Referral).where(Referral.from_doctor_id == principal.user_id)
    rows = [await service.refresh(session, r) for r in (await session.scalars(q.order_by(Referral.created_at.desc()).limit(limit))).all()]
    if status:
        rows = [r for r in rows if r.status == status]
    nm = await service.names(session, {x for r in rows for x in (r.from_doctor_id, r.to_doctor_id, r.reply_by_user_id)})
    pn = await patient_names(session, {r.patient_id for r in rows})
    out, shown = [], {}
    for r in rows:
        if r.patient_id not in shown:
            shown[r.patient_id] = await service.may_see_patient_name(session, r, principal)
        out.append(referral_dict(r, nm, pn.get(r.patient_id) if shown[r.patient_id] else None))
    await session.commit()
    return ok(out, {"count": len(out)})


@router.get("/inbox")
async def inbox(status: str | None = Query(None, pattern=STATUSES), limit: int = Query(100, ge=1, le=200), principal: Principal = Depends(doctor),
                session: AsyncSession = Depends(get_session)):
    q = select(Referral).where(Referral.to_doctor_id == principal.user_id, Referral.patient_accepted_at.is_not(None))
    rows = [await service.refresh(session, r) for r in (await session.scalars(q.order_by(Referral.created_at.desc()).limit(limit))).all()]
    if status:
        rows = [r for r in rows if r.status == status]
    nm = await service.names(session, {x for r in rows for x in (r.from_doctor_id, r.to_doctor_id, r.reply_by_user_id)})
    pn = await patient_names(session, {r.patient_id for r in rows})
    await session.commit()
    return ok([referral_dict(r, nm, pn.get(r.patient_id)) for r in rows], {"count": len(rows)})


@router.get("/{ref_id}")
async def get_one(ref_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    ref = await _mine(session, ref_id, principal)
    out = await _present(session, ref, principal)
    await session.commit()
    return ok(out)


async def _packet_ref(session, ref_id: str, principal: Principal):
    ref = await service.load(session, ref_id)
    if ref.to_doctor_id != principal.user_id or ref.patient_accepted_at is None:
        await _deny(session, ref, principal)
    p = await authorize(session, principal, str(ref.patient_id), "referral", "referral_packet")
    return ref, p


@router.get("/{ref_id}/packet")
async def get_packet(ref_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    ref, p = await _packet_ref(session, ref_id, principal)
    nm = await service.names(session, [ref.from_doctor_id])
    data = await packet.build(session, ref, p, nm)
    service.audit(session, "referral.packet_read", principal, ref)
    await session.commit()
    return ok(data)


@router.get("/{ref_id}/documents/{doc_id}/file")
async def packet_file(ref_id: str, doc_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    ref, p = await _packet_ref(session, ref_id, principal)
    did = parse_id(doc_id)
    if not any(a["type"] == "document" and a["id"] == str(did) for a in ref.attachments or []):
        await session.commit()
        raise NotFound("DOCUMENT_NOT_FOUND", "That document is not part of this referral.")
    x = await get_owned(session, Document, doc_id, p.id, "DOCUMENT_NOT_FOUND")
    service.audit(session, "referral.document_read", principal, ref, document=str(did))
    await session.commit()
    try:
        obj = await asyncio.to_thread(storage.client().get_object, Bucket=get_settings().s3_bucket, Key=x.s3_key)
    except Exception:
        raise DependencyUnavailable("STORAGE_UNAVAILABLE", "File storage is unavailable. Try again shortly.")
    return StreamingResponse(obj["Body"].iter_chunks(65536), media_type=x.mime,
                             headers={"Content-Disposition": f'attachment; filename="{uuid.uuid4().hex}"', "X-Content-Type-Options": "nosniff"})


async def _act(session, ref_id: str, principal: Principal, fn, *args):
    ref = await service.load(session, ref_id, lock=True)
    if ref.to_doctor_id != principal.user_id or ref.patient_accepted_at is None:
        await _deny(session, ref, principal)
    try:
        await fn(session, ref, principal, *args)
    except Exception:
        await session.commit()  # keep a lazy expiry
        raise
    pat_user = (await session.get(Patient, ref.patient_id)).user_id
    await referral_changed(session, ref, [(ref.from_doctor_id, "doctor"), (pat_user, "patient")])
    await session.commit()
    await hub.publish(pat_user, "referral_update", {"referral_id": str(ref.id), "status": ref.status})
    await _push(ref.from_doctor_id, "referral_update", ref)
    return ok(await _present(session, ref, principal))


@router.post("/{ref_id}/accept")
async def accept(ref_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    return await _act(session, ref_id, principal, service.doctor_accept)


@router.post("/{ref_id}/decline")
async def decline(ref_id: str, body: ReasonIn | None = None, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    return await _act(session, ref_id, principal, service.doctor_decline, (body.reason.strip() if body and body.reason else None))


@router.post("/{ref_id}/complete")
async def complete(ref_id: str, body: CompleteIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    return await _act(session, ref_id, principal, service.complete, body.reply_text)


@router.post("/{ref_id}/withdraw")
async def withdraw(ref_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    ref = await service.load(session, ref_id, lock=True)
    if ref.from_doctor_id != principal.user_id:
        await _deny(session, ref, principal)
    try:
        await service.revoke(session, ref, principal, by="doctor")
    except Exception:
        await session.commit()
        raise
    await session.commit()
    if ref.to_doctor_id:
        await _push(ref.to_doctor_id, "referral_update", ref)
    return ok(await _present(session, ref, principal))


def pdf_response(ref: Referral, pdf: bytes) -> Response:
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="referral-{str(ref.id)[:8]}.pdf"',
                                                                "X-Content-Type-Options": "nosniff"})


async def render_letter(session, ref: Referral, lang: str) -> bytes:
    if lang not in letter.L:
        raise ValidationError("LANGUAGE_UNSUPPORTED", "Letters are available in English (en) and Hindi (hi).")
    nm = await service.names(session, [ref.from_doctor_id, ref.to_doctor_id])
    pn = (await patient_names(session, [ref.patient_id])).get(ref.patient_id) or ""
    return await asyncio.to_thread(letter.render, ref, lang=lang, patient_name=pn, from_name=nm.get(ref.from_doctor_id) or "",
                                   to_name=(nm.get(ref.to_doctor_id) if ref.to_doctor_id else ref.ext_name) or "")


@router.get("/{ref_id}/letter.pdf")
async def letter_pdf(ref_id: str, lang: str = Query("en"), principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    ref = await _mine(session, ref_id, principal)
    if ref.to_doctor_id == principal.user_id and ref.status not in ("patient_accepted", "doctor_accepted", "completed"):
        await _deny(session, ref, principal)  # the consent has ended
    pdf = await render_letter(session, ref, lang)
    service.audit(session, "referral.letter", principal, ref, lang=lang)
    await session.commit()
    return pdf_response(ref, pdf)
