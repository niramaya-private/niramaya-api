from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import brief
from app.core.deps import Principal, current_principal, require_role
from app.core.envelope import ok
from app.db import get_session
from app.models import VisitSummary
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["agents"])


@router.get("/patients/{patient_id}/brief")
async def get_brief(patient_id: str, principal: Principal = Depends(require_role("doctor")), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "brief")
    data = await brief.build(session, p)
    await session.commit()
    return ok(data)


def _row(v: VisitSummary) -> dict:
    c = v.content
    return {"id": v.id, "prescription_id": v.prescription_id, "number": c.get("number"), "language": v.language, "lines": c.get("lines_local") or c.get("lines"),
            "lines_english": c.get("lines"), "machine_translated": v.translated and v.language != "en", "medicines": c.get("medicines", []), "created_at": v.created_at}


@router.get("/patients/{patient_id}/visit-summaries")
async def visit_summaries(patient_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "visit_summaries")
    rows = (await session.scalars(select(VisitSummary).where(VisitSummary.patient_id == p.id, VisitSummary.status == "active", VisitSummary.is_draft.is_(False)).order_by(VisitSummary.created_at.desc()).limit(20))).all()
    await session.commit()
    return ok([_row(v) for v in rows], {"note": "Written from what your doctor signed. Translations are machine made and not reviewed."})
