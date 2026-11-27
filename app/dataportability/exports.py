"""Builds the export zip in the background and keeps it in S3 for 24 hours."""
import asyncio
import hashlib
import io
import json
import logging
import uuid
import zipfile
from datetime import timedelta

from sqlalchemy import select

from app import storage
from app.audit.service import add_audit
from app.config import get_settings
from app.dataportability.builder import build_export
from app.dataportability.models import DataExport
from app.db import SessionLocal, utcnow
from app.models import Document, Patient

log = logging.getLogger("niramaya.export")
TTL = timedelta(hours=24)
RUNNING_STALE = timedelta(minutes=15)


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in name)[:80] or "file"


async def build_zip(export_id: uuid.UUID) -> None:
    """Background task. Opens its own session. Never raises: a failure marks the export failed."""
    async with SessionLocal() as s:
        ex = await s.get(DataExport, export_id)
        if ex is None:
            return
        ex.status = "running"
        await s.commit()
        try:
            patient = await s.get(Patient, ex.patient_id)
            data = await build_export(s, patient)
            docs = (await s.scalars(select(Document).where(Document.patient_id == ex.patient_id, Document.deleted_at.is_(None)))).all()
            buf, manifest = io.BytesIO(), []
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                raw = json.dumps(data, indent=2, default=str, ensure_ascii=False).encode()
                z.writestr("export.json", raw)
                manifest.append({"path": "export.json", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)})
                for d in docs:
                    try:
                        obj = await asyncio.to_thread(storage.client().get_object, Bucket=get_settings().s3_bucket, Key=d.s3_key)
                        body = await asyncio.to_thread(obj["Body"].read)
                    except Exception as exc:  # a missing file is listed, not hidden
                        manifest.append({"path": f"files/{d.id}-{_safe(d.filename)}", "missing": True, "reason": type(exc).__name__})
                        continue
                    path = f"files/{d.id}-{_safe(d.filename)}"
                    z.writestr(path, body)
                    manifest.append({"path": path, "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)})
                z.writestr("manifest.json", json.dumps({"files": manifest}, indent=2))
            payload = buf.getvalue()
            key = f"exports/{ex.patient_id}/{ex.id}.zip"
            await asyncio.to_thread(storage.client().put_object, Bucket=get_settings().s3_bucket, Key=key, Body=payload, ContentType="application/zip")
            now = utcnow()
            ex.status, ex.s3_key, ex.size_bytes, ex.file_count, ex.ready_at, ex.expires_at = "ready", key, len(payload), sum(1 for m in manifest if not m.get("missing")), now, now + TTL
            add_audit(s, "privacy.export_built", "allow", actor_role="system", resource_type="export", resource_id=str(ex.id), patient_id=ex.patient_id, details={"files": ex.file_count, "bytes": len(payload)})
        except Exception as exc:
            log.warning("export %s failed: %s", export_id, type(exc).__name__)
            await s.rollback()
            ex = await s.get(DataExport, export_id)
            ex.status, ex.error = "failed", type(exc).__name__
        await s.commit()


async def delete_object(key: str | None) -> None:
    if not key:
        return
    try:
        await asyncio.to_thread(storage.client().delete_object, Bucket=get_settings().s3_bucket, Key=key)
    except Exception as exc:
        log.warning("could not delete %s: %s", key, type(exc).__name__)


async def expire_due(session) -> int:
    """Delete the zip of every export past its 24 hours. Returns how many."""
    rows = (await session.scalars(select(DataExport).where(DataExport.status == "ready", DataExport.expires_at < utcnow()))).all()
    for ex in rows:
        await delete_object(ex.s3_key)
        ex.status, ex.s3_key = "expired", None
    return len(rows)
