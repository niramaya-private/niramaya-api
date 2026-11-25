import asyncio
import logging
import re
import uuid

from sqlalchemy import select

from app import storage
from app.config import get_settings
from app.db import SessionLocal
from app.models import Document, LabResult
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
            doc.status = "processed"
            doc.note = note or (f"{len(drafts)} draft result(s) found. A clinician must confirm them."
                                if drafts else "No lab values were found in this file.")
        except ExtractionError as exc:
            doc.status, doc.note = "failed", str(exc)
        except Exception as exc:
            log.exception("document processing failed")
            doc.status, doc.note = "failed", f"Processing failed ({type(exc).__name__})."
        await s.commit()
