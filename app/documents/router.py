import asyncio
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, File, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import storage
from app.clinical.common import get_owned, parse_id, soft_delete
from app.config import get_settings
from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.core.errors import AppError, Conflict, DependencyUnavailable, Forbidden, NotFound
from app.db import get_session, utcnow
from app.documents import service
from app.models import Document, LabResult, Patient
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["documents"])


def doc_dict(x: Document) -> dict:
    return {"id": x.id, "filename": x.filename, "mime": x.mime, "size": x.size, "status": x.status, "note": x.note,
            "created_at": x.created_at}


def lab_dict(x: LabResult) -> dict:
    return {"id": x.id, "document_id": x.document_id, "analyte": x.analyte, "value": x.value, "unit": x.unit,
            "ref_low": x.ref_low, "ref_high": x.ref_high, "flag": x.flag, "status": x.status,
            "confirmed_at": x.confirmed_at, "created_at": x.created_at}


@router.post("/patients/{patient_id}/documents", status_code=201)
async def upload(patient_id: str, bg: BackgroundTasks, file: UploadFile = File(...),
                 principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "documents")
    data = await file.read(service.MAX_BYTES + 1)
    if len(data) > service.MAX_BYTES:
        raise AppError("FILE_TOO_LARGE", "Files can be at most 10 MB.", {"max_bytes": service.MAX_BYTES})
    if not data:
        raise AppError("FILE_EMPTY", "That file is empty.")
    mime = service.sniff_mime(data)
    if mime is None or mime not in service.ALLOWED:
        raise AppError("FILE_TYPE_UNSUPPORTED", "Upload a PDF, JPEG, PNG or plain text file.",
                       {"allowed": sorted(service.ALLOWED)})
    doc_id = uuid.uuid4()
    key = f"patients/{p.id}/documents/{doc_id}"
    try:
        await asyncio.to_thread(storage.client().put_object, Bucket=get_settings().s3_bucket, Key=key, Body=data,
                                ContentType=mime)
    except Exception:
        await session.rollback()
        raise DependencyUnavailable("STORAGE_UNAVAILABLE", "File storage is unavailable. Try again shortly.")
    doc = Document(id=doc_id, patient_id=p.id, filename=service.clean_filename(file.filename), mime=mime,
                   size=len(data), s3_key=key, uploaded_by_user_id=principal.user_id)
    session.add(doc)
    await session.commit()
    bg.add_task(service.process_document, doc.id)
    return ok(doc_dict(doc))


@router.get("/patients/{patient_id}/documents")
async def list_documents(patient_id: str, principal: Principal = Depends(current_principal),
                         session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "documents")
    rows = (await session.scalars(select(Document).where(Document.patient_id == p.id, Document.deleted_at.is_(None))
                                  .order_by(Document.created_at.desc()).limit(200))).all()
    await session.commit()
    return ok([doc_dict(x) for x in rows])


@router.get("/patients/{patient_id}/documents/{doc_id}")
async def get_document(patient_id: str, doc_id: str, principal: Principal = Depends(current_principal),
                       session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "documents")
    x = await get_owned(session, Document, doc_id, p.id, "DOCUMENT_NOT_FOUND")
    await session.commit()
    return ok(doc_dict(x))


@router.get("/patients/{patient_id}/documents/{doc_id}/file")
async def download(patient_id: str, doc_id: str, principal: Principal = Depends(current_principal),
                   session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "document_file")
    x = await get_owned(session, Document, doc_id, p.id, "DOCUMENT_NOT_FOUND")
    await session.commit()
    try:
        obj = await asyncio.to_thread(storage.client().get_object, Bucket=get_settings().s3_bucket, Key=x.s3_key)
    except Exception:
        raise DependencyUnavailable("STORAGE_UNAVAILABLE", "File storage is unavailable. Try again shortly.")
    return StreamingResponse(obj["Body"].iter_chunks(65536), media_type=x.mime,
                             headers={"Content-Disposition": f'attachment; filename="{uuid.uuid4().hex}"',
                                      "X-Content-Type-Options": "nosniff"})


@router.delete("/patients/{patient_id}/documents/{doc_id}")
async def delete_document(patient_id: str, doc_id: str, principal: Principal = Depends(current_principal),
                          session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "documents")
    x = await get_owned(session, Document, doc_id, p.id, "DOCUMENT_NOT_FOUND")
    soft_delete(x)
    await session.commit()
    return ok({"deleted": True})


# ---- lab results (machine drafts until a clinician confirms) ----
@router.get("/patients/{patient_id}/labs")
async def list_labs(patient_id: str, status: str | None = Query(None, pattern="^(draft|confirmed|discarded)$"),
                    principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "labs")
    q = select(LabResult).where(LabResult.patient_id == p.id)
    q = q.where(LabResult.status == status) if status else q.where(LabResult.status != "discarded")
    rows = (await session.scalars(q.order_by(LabResult.created_at.desc()).limit(500))).all()
    await session.commit()
    return ok([lab_dict(x) for x in rows])


class LabReview(BaseModel):
    value: float | None = None
    unit: str | None = Field(default=None, max_length=24)
    ref_low: float | None = None
    ref_high: float | None = None


async def _review(lab_id: str, new_status: str, body: LabReview | None, principal: Principal,
                  session: AsyncSession) -> LabResult:
    if principal.role != "doctor":
        raise Forbidden("CLINICIAN_REQUIRED", "Only a doctor can confirm or discard lab results.")
    lab = await session.get(LabResult, parse_id(lab_id))
    if lab is None:
        raise NotFound("LAB_NOT_FOUND", "Not found.")
    await authorize(session, principal, str(lab.patient_id), "write", "labs")
    if lab.status != "draft":
        await session.commit()
        raise Conflict("LAB_ALREADY_REVIEWED", f"This result is already {lab.status}.")
    if new_status == "confirmed" and body:
        for k, v in body.model_dump(exclude_unset=True).items():
            if v is not None:
                setattr(lab, k, v)
        lab.flag = service.flag_for(lab.value, lab.ref_low, lab.ref_high)
    lab.status, lab.confirmed_by_user_id, lab.confirmed_at = new_status, principal.user_id, utcnow()
    await session.commit()
    return lab


@router.post("/labs/{lab_id}/confirm")
async def confirm_lab(lab_id: str, body: LabReview | None = None, principal: Principal = Depends(current_principal),
                      session: AsyncSession = Depends(get_session)):
    return ok(lab_dict(await _review(lab_id, "confirmed", body, principal, session)))


@router.post("/labs/{lab_id}/discard")
async def discard_lab(lab_id: str, principal: Principal = Depends(current_principal),
                      session: AsyncSession = Depends(get_session)):
    return ok(lab_dict(await _review(lab_id, "discarded", None, principal, session)))
