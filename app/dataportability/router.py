"""Patient side of export and erasure."""
import asyncio
from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import storage
from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.config import get_settings
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import AppError, Conflict, DependencyUnavailable, NotFound, RateLimited, ValidationError
from app.dataportability import exports
from app.dataportability.models import DataExport, ErasureRequest
from app.db import get_session, utcnow
from app.patients.access import authorize

router = APIRouter(prefix="/api/patients/me", tags=["data-portability"])
patient_only = require_role("patient")
MAX_PER_DAY = 3


def ex_out(e: DataExport) -> dict:
    live = e.status == "ready" and e.expires_at and e.expires_at > utcnow()
    return {"id": e.id, "status": e.status, "created_at": e.created_at, "ready_at": e.ready_at, "expires_at": e.expires_at, "size_bytes": e.size_bytes,
            "file_count": e.file_count, "error": e.error, "download_path": f"/api/patients/me/exports/{e.id}/download" if live else None}


@router.post("/exports", status_code=202)
async def request_export(tasks: BackgroundTasks, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "export")
    now = utcnow()
    recent = (await session.scalars(select(DataExport).where(DataExport.patient_id == p.id, DataExport.created_at > now - timedelta(days=1)))).all()
    if any(r.status in ("queued", "running") and r.created_at > now - exports.RUNNING_STALE for r in recent):
        raise Conflict("EXPORT_IN_PROGRESS", "An export is already being prepared.")
    if sum(r.status != "failed" for r in recent) >= MAX_PER_DAY:   # a failed build does not use up the day
        raise RateLimited("RATE_LIMITED", f"You can ask for {MAX_PER_DAY} exports a day.", 3600)
    ex = DataExport(patient_id=p.id)
    session.add(ex)
    await session.flush()
    add_audit(session, "privacy.export_request", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="export", resource_id=str(ex.id), patient_id=p.id, ip=principal.ip)
    await session.commit()
    tasks.add_task(exports.build_zip, ex.id)
    return ok(ex_out(ex), {"note": "The file is built in the background. It stays available for 24 hours."})


async def _mine(session, p, raw) -> DataExport:
    ex = await session.get(DataExport, parse_id(raw))
    if ex is None or ex.patient_id != p.id:
        await session.commit()
        raise NotFound("EXPORT_NOT_FOUND", "No such export.")
    if ex.status == "ready" and ex.expires_at < utcnow():
        await exports.delete_object(ex.s3_key)
        ex.status, ex.s3_key = "expired", None
        await session.commit()
    elif ex.status in ("queued", "running") and ex.created_at < utcnow() - exports.RUNNING_STALE:
        ex.status, ex.error = "failed", "Timeout"
        await session.commit()
    return ex


@router.get("/exports")
async def list_exports(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "export")
    rows = (await session.scalars(select(DataExport).where(DataExport.patient_id == p.id).order_by(DataExport.created_at.desc()).limit(10))).all()
    await session.commit()
    return ok([ex_out(r) for r in rows])


@router.get("/exports/{export_id}")
async def get_export(export_id: str, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "export")
    return ok(ex_out(await _mine(session, p, export_id)))


@router.get("/exports/{export_id}/download")
async def download(export_id: str, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "export")
    ex = await _mine(session, p, export_id)
    if ex.status == "expired":
        raise AppError("EXPORT_EXPIRED", "This download link has expired. Ask for a new export.", status=410)
    if ex.status != "ready":
        raise Conflict("EXPORT_NOT_READY", "The export is not ready yet.", {"status": ex.status})
    try:
        obj = await asyncio.to_thread(storage.client().get_object, Bucket=get_settings().s3_bucket, Key=ex.s3_key)
        body = await asyncio.to_thread(obj["Body"].read)
    except Exception:
        raise DependencyUnavailable("STORAGE_UNAVAILABLE", "The file store is not reachable. Try again shortly.")
    add_audit(session, "privacy.export_download", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="export", resource_id=str(ex.id), patient_id=p.id, ip=principal.ip)
    await session.commit()
    return StreamingResponse(iter([body]), media_type="application/zip", headers={"Content-Disposition": 'attachment; filename="niramaya-export.zip"', "Content-Length": str(len(body))})


class ErasureIn(BaseModel):
    confirm: str
    reason: str | None = Field(default=None, max_length=300)


def er_out(r: ErasureRequest | None):
    return r and {"id": r.id, "status": r.status, "requested_at": r.requested_at, "scheduled_for": r.scheduled_for, "cancelled_at": r.cancelled_at,
                  "completed_at": r.completed_at, "can_cancel": r.status == "scheduled" and r.scheduled_for > utcnow()}


@router.post("/account-erasure", status_code=201)
async def request_erasure(body: ErasureIn, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "account_erasure")
    if body.confirm != "ERASE":
        raise ValidationError("ERASURE_CONFIRM_REQUIRED", 'Send confirm: "ERASE" to schedule the erasure of your account.')
    if await session.scalar(select(ErasureRequest.id).where(ErasureRequest.patient_id == p.id, ErasureRequest.status.in_(["scheduled", "running"]))):
        raise Conflict("ERASURE_ALREADY_REQUESTED", "Your account is already scheduled for erasure.")
    r = ErasureRequest(patient_id=p.id, user_id=principal.user_id, reason=(body.reason or "").strip() or None,
                       scheduled_for=utcnow() + timedelta(days=get_settings().erasure_grace_days))
    session.add(r)
    await session.flush()
    add_audit(session, "privacy.erasure_request", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="erasure", resource_id=str(r.id), patient_id=p.id, ip=principal.ip)
    await session.commit()
    return ok(er_out(r), {"grace_days": get_settings().erasure_grace_days, "note": "You can cancel until the date shown. Then your data is erased."})


@router.get("/account-erasure")
async def get_erasure(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "account_erasure")
    r = await session.scalar(select(ErasureRequest).where(ErasureRequest.patient_id == p.id).order_by(ErasureRequest.requested_at.desc()).limit(1))
    await session.commit()
    return ok(er_out(r))


@router.delete("/account-erasure")
async def cancel_erasure(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "account_erasure")
    r = await session.scalar(select(ErasureRequest).where(ErasureRequest.patient_id == p.id, ErasureRequest.status == "scheduled").with_for_update())
    if r is None or r.scheduled_for <= utcnow():
        await session.commit()
        raise Conflict("ERASURE_NOT_CANCELLABLE", "There is no scheduled erasure that can still be cancelled.")
    r.status, r.cancelled_at = "cancelled", utcnow()
    add_audit(session, "privacy.erasure_cancel", "allow", actor_user_id=principal.user_id, actor_role="patient", resource_type="erasure", resource_id=str(r.id), patient_id=p.id, ip=principal.ip)
    await session.commit()
    return ok(er_out(r))
