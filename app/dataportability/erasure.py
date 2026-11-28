"""Account erasure. A dry run only counts. A real run deletes, and only runs when ERASURE_EXECUTE_ENABLED is true.

Scope: every table that has a patient_id column is emptied for this patient, except RETAINED_TABLES. Rows that hang off
the user (sessions, assistant conversations, telegram links) go too. S3 files and the Neo4j patient node go. The audit
log is sealed and never touched. The patient row stays as an empty shell so retained prescriptions keep their link, and
the user becomes an anonymous disabled account.
"""
import asyncio
import logging
import uuid
from datetime import timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import graph
from app.audit.service import add_audit
from app.caregivers.models import CaregiverLink
from app.config import get_settings
from app.core.errors import AppError, DependencyUnavailable, Forbidden
from app.dataportability.exports import delete_object
from app.dataportability.models import DataExport, ErasureRequest
from app.db import Base, SessionLocal, utcnow
from app.models import AccessGrant, Document, OtpCode, Patient, Prescription, PrescriptionShare, RefreshToken, User

log = logging.getLogger("niramaya.erasure")

# Kept on purpose. prescriptions: medical records a clinic may have to keep, kept without the person (patient row scrubbed,
# PDF deleted). audit_log: sealed. erasure_requests and data_exports: the trail of this very process.
RETAINED_TABLES = {"prescriptions", "audit_log", "erasure_requests", "data_exports"}
USER_TABLES_SKIP = {"patients", "staff_profiles", "voiceprints", "erasure_requests", "users"}


def _tables():
    import app.models, app.caregivers.models, app.dataportability.models, app.emergency.models, app.vaccines.models  # noqa: F401,E401
    return list(reversed(Base.metadata.sorted_tables))


async def _storage_keys(session: AsyncSession, pid: uuid.UUID) -> list[str]:
    docs = (await session.scalars(select(Document.s3_key).where(Document.patient_id == pid))).all()
    exps = (await session.scalars(select(DataExport.s3_key).where(DataExport.patient_id == pid, DataExport.s3_key.is_not(None)))).all()
    pdfs = (await session.scalars(select(Prescription.pdf_key).where(Prescription.patient_id == pid, Prescription.pdf_key.is_not(None)))).all()
    return [k for k in [*docs, *exps, *pdfs] if k]


async def _graph_nodes(pid: uuid.UUID) -> int | None:
    try:
        async with graph.get_driver().session() as g:
            rec = await (await g.run("MATCH (p:Patient {id:$pid}) RETURN count(p) AS n", pid=str(pid))).single()
            return rec["n"]
    except Exception as exc:
        log.warning("graph not reachable: %s", type(exc).__name__)
        return None


async def plan(session: AsyncSession, req: ErasureRequest) -> dict:
    """What a real run would remove. Reads only."""
    counts: dict[str, int] = {}
    for t in _tables():
        if t.name in RETAINED_TABLES:
            continue
        if "patient_id" in t.c:
            n = await session.scalar(select(func.count()).select_from(t).where(t.c.patient_id == req.patient_id))
        elif "user_id" in t.c and t.name not in USER_TABLES_SKIP:
            n = await session.scalar(select(func.count()).select_from(t).where(t.c.user_id == req.user_id))
        else:
            continue
        if n:
            counts[t.name] = n
    rx = await session.scalar(select(func.count()).select_from(Prescription).where(Prescription.patient_id == req.patient_id))
    shares = await session.scalar(select(func.count()).select_from(PrescriptionShare).join(Prescription, Prescription.id == PrescriptionShare.prescription_id).where(Prescription.patient_id == req.patient_id))
    if shares:
        counts["prescription_shares"] = shares
    return {"delete_rows": counts, "retained": {"prescriptions_anonymised": rx, "audit_log": "sealed, untouched"},
            "storage_objects": len(await _storage_keys(session, req.patient_id)), "graph_patient_nodes": await _graph_nodes(req.patient_id),
            "user": "anonymised and disabled", "sessions_revoked": True}


async def erase_patient(session: AsyncSession, req: ErasureRequest, dry_run: bool = True, actor_user_id: uuid.UUID | None = None) -> dict:
    """Dry run by default. A real run needs the switch, a scheduled request and, for the loop, a due date (checked by callers)."""
    if dry_run:
        report = await plan(session, req)
        req.dry_run_report = {**report, "at": utcnow().isoformat()}
        add_audit(session, "privacy.erasure_dry_run", "allow", actor_user_id=actor_user_id, actor_role="admin" if actor_user_id else "system", resource_type="erasure", resource_id=str(req.id), patient_id=req.patient_id)
        await session.commit()
        return report
    if not get_settings().erasure_execute_enabled:
        raise Forbidden("ERASURE_DISABLED", "Real erasure is switched off on this server.")
    stale = req.status == "running" and req.started_at is not None and req.started_at < utcnow() - timedelta(minutes=15)   # a crashed run can be repeated
    if req.status not in ("scheduled", "failed") and not stale:
        raise AppError("ERASURE_NOT_RUNNABLE", f"This request is {req.status}.", status=409)
    pid, uid, rid = req.patient_id, req.user_id, req.id
    req.status, req.started_at, req.error = "running", utcnow(), None
    await session.commit()
    try:
        report = await plan(session, req)
        for key in await _storage_keys(session, pid):   # files and graph first: both are safe to repeat if a later step fails
            await delete_object(key)
        try:
            async with graph.get_driver().session() as g:
                await g.run("MATCH (p:Patient {id:$pid}) DETACH DELETE p", pid=str(pid))
        except Exception as exc:
            raise RuntimeError("graph delete failed: " + type(exc).__name__)
        user = await session.get(User, uid)
        shares = select(PrescriptionShare.id).join(Prescription, Prescription.id == PrescriptionShare.prescription_id).where(Prescription.patient_id == pid)
        await session.execute(delete(PrescriptionShare).where(PrescriptionShare.id.in_(shares)))
        for t in _tables():
            if t.name in RETAINED_TABLES:
                continue
            if "patient_id" in t.c:
                await session.execute(delete(t).where(t.c.patient_id == pid))
            elif "user_id" in t.c and t.name not in USER_TABLES_SKIP:
                await session.execute(delete(t).where(t.c.user_id == uid))
        await session.execute(update(Prescription).where(Prescription.patient_id == pid).values(pdf_key=None))
        await session.execute(update(DataExport).where(DataExport.patient_id == pid).values(s3_key=None, status="expired"))
        await session.execute(delete(AccessGrant).where(AccessGrant.grantee_user_id == uid))
        await session.execute(update(CaregiverLink).where(CaregiverLink.caregiver_user_id == uid).values(status="revoked", revoked_at=utcnow()))
        await session.execute(delete(OtpCode).where(OtpCode.identifier == user.identifier))
        await session.execute(delete(RefreshToken).where(RefreshToken.user_id == uid))
        await session.execute(update(Patient).where(Patient.id == pid).values(date_of_birth=None, sex=None, blood_group=None, height_cm=None, weight_kg=None, avatar_seed=None))
        user.identifier, user.kind, user.name, user.disabled = f"erased-{str(uid)[:8]}@erased.invalid", "email", None, True
        user.totp_secret_enc = user.totp_pending_enc = None
        req.status, req.completed_at, req.result = "done", utcnow(), {"deleted": report["delete_rows"], "retained": report["retained"], "storage_objects": report["storage_objects"]}
        add_audit(session, "privacy.erasure_complete", "allow", actor_user_id=actor_user_id, actor_role="admin" if actor_user_id else "system", resource_type="erasure", resource_id=str(req.id), patient_id=pid, details=req.result)
        await session.commit()
        return req.result
    except Exception as exc:
        await session.rollback()
        req = await session.get(ErasureRequest, rid)
        req.status, req.error = "failed", type(exc).__name__ + ": " + str(exc)[:200]
        add_audit(session, "privacy.erasure_complete", "error", actor_role="system", resource_type="erasure", resource_id=str(rid), patient_id=pid, details={"error": type(exc).__name__})
        await session.commit()
        raise DependencyUnavailable("ERASURE_FAILED", "The erasure stopped part way and nothing in the database was removed. Fix the cause and run it again.", {"request_id": str(rid)})


async def erasure_loop() -> None:
    """Picks up scheduled requests whose grace ended. Only started when ERASURE_JOB_ENABLED=true and execution is enabled."""
    while True:
        await asyncio.sleep(300)
        try:
            async with SessionLocal() as s:
                due = (await s.scalars(select(ErasureRequest).where(ErasureRequest.status == "scheduled", ErasureRequest.scheduled_for <= utcnow()))).all()
                for r in due:
                    await erase_patient(s, r, dry_run=False)
        except Exception as exc:
            log.warning("erasure loop: %s", type(exc).__name__)
