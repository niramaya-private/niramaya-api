import asyncio
import logging
import re
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, DependencyUnavailable

from sqlalchemy import select

from app import storage
from app.config import get_settings
from app.db import SessionLocal
from app.careplan import service as careplan
from app.models import Document, LabResult, Patient
from app.providers.ocr import ExtractionError, extract_labs

log = logging.getLogger("niramaya.documents")

ALLOWED = {"application/pdf", "image/jpeg", "image/png", "text/plain"}
MAX_BYTES = 10 * 1024 * 1024


def sniff_mime(data: bytes) -> str | None:
    """Decide the real type from the bytes, never from what the client claims."""
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data and b"\x00" not in data[:4096]:
        try:
            data[:65536].decode("utf-8")
            return "text/plain"
        except UnicodeDecodeError:
            return None
    return None


def clean_filename(name: str | None) -> str:
    name = (name or "upload").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip() or "upload"
    return name[:200]


def flag_for(value: float, lo: float | None, hi: float | None) -> str:
    if lo is None and hi is None:
        return "unknown"
    if lo is not None and value < lo:
        return "low"
    if hi is not None and value > hi:
        return "high"
    return "normal"


async def process_document(doc_id: uuid.UUID) -> None:
    """Background job: read the file, extract lab drafts, update the document. Never raises."""
    async with SessionLocal() as s:
        doc = await s.get(Document, doc_id)
        if doc is None:
            return
        doc.status = "processing"
        await s.commit()
        try:
            obj = await asyncio.to_thread(storage.client().get_object, Bucket=get_settings().s3_bucket, Key=doc.s3_key)
            data = await asyncio.to_thread(obj["Body"].read)
            drafts, note = await extract_labs(data, doc.mime)
            for d in drafts:
                s.add(LabResult(patient_id=doc.patient_id, document_id=doc.id, analyte=d.analyte[:80], value=d.value,
                                unit=d.unit, ref_low=d.ref_low, ref_high=d.ref_high,
                                flag=flag_for(d.value, d.ref_low, d.ref_high), status="draft"))
            await s.flush()
            await careplan.match_labs(s, doc.patient_id)
            if drafts and doc.uploaded_by_user_id is not None and doc.uploaded_by_user_id == (await s.get(Patient, doc.patient_id)).user_id:
                from app.notifications.activity import results_ready
                await results_ready(s, doc, len(drafts))
            doc.status = "processed"
            doc.note = note or (f"{len(drafts)} draft result(s) found. A clinician must confirm them."
                                if drafts else "No lab values were found in this file.")
        except ExtractionError as exc:
            doc.status, doc.note = "failed", str(exc)
        except Exception as exc:
            log.exception("document processing failed")
            doc.status, doc.note = "failed", f"Processing failed ({type(exc).__name__})."
        await s.commit()


async def create_document(session: AsyncSession, patient_id: uuid.UUID, data: bytes, filename: str | None,
                          uploader_id: uuid.UUID | None) -> Document:
    """Validate, store in S3 and insert the row. The caller commits and schedules process_document."""
    if len(data) > MAX_BYTES:
        raise AppError("FILE_TOO_LARGE", "Files can be at most 10 MB.", {"max_bytes": MAX_BYTES})
    if not data:
        raise AppError("FILE_EMPTY", "That file is empty.")
    mime = sniff_mime(data)
    if mime is None or mime not in ALLOWED:
        raise AppError("FILE_TYPE_UNSUPPORTED", "Upload a PDF, JPEG, PNG or plain text file.",
                       {"allowed": sorted(ALLOWED)})
    doc_id = uuid.uuid4()
    key = f"patients/{patient_id}/documents/{doc_id}"
    try:
        await asyncio.to_thread(storage.client().put_object, Bucket=get_settings().s3_bucket, Key=key, Body=data,
                                ContentType=mime)
    except Exception:
        await session.rollback()
        raise DependencyUnavailable("STORAGE_UNAVAILABLE", "File storage is unavailable. Try again shortly.")
    doc = Document(id=doc_id, patient_id=patient_id, filename=clean_filename(filename), mime=mime, size=len(data),
                   s3_key=key, uploaded_by_user_id=uploader_id)
    session.add(doc)
    return doc
