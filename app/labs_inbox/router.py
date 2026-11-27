"""Abnormal result inbox: out of range or Unknown labs, worst first. Machine extracted values stay Draft until the doctor confirms."""
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.db import get_session, utcnow
from app.documents.router import LabReview, _review, lab_dict
from app.models import AccessGrant, LabResult, Patient, User
from app.patients.access import authorize

router = APIRouter(prefix="/api/doctor/abnormal-results", tags=["abnormal-results"])
doctor = require_role("doctor")
RANK = {"critical": 0, "high": 1, "unknown": 2, "moderate": 3}
CONFIRMED_WINDOW_DAYS = 14


def severity(lab: LabResult) -> tuple[str, float | None]:
    """Distance beyond the nearest bound as a percent of that bound. No range means Unknown, never normal."""
    if lab.flag == "unknown" or (lab.ref_low is None and lab.ref_high is None):
        return "unknown", None
    bound = lab.ref_low if lab.flag == "low" else lab.ref_high
    if bound is None or bound == 0:
        return "high", None
    dev = abs(lab.value - bound) / abs(bound) * 100
    return ("critical" if dev >= 50 else "high" if dev >= 20 else "moderate"), round(dev, 1)


def row(lab: LabResult, name: str | None, now) -> dict:
    sev, dev = severity(lab)
    return {**lab_dict(lab), "patient": {"id": lab.patient_id, "name": name}, "state": lab.status, "severity": sev, "deviation_pct": dev,
            "age_hours": round((now - lab.created_at).total_seconds() / 3600, 1)}


@router.get("")
async def inbox(status: Literal["draft", "confirmed", "all"] = "draft", limit: int = Query(100, ge=1, le=300), patient_id: str | None = None,
                principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    now = utcnow()
    if patient_id:
        ids = [(await authorize(session, principal, patient_id, "read", "abnormal_results")).id]
        skipped = 0
    else:
        grants = (await session.scalars(select(AccessGrant).where(AccessGrant.grantee_user_id == principal.user_id, AccessGrant.revoked_at.is_(None),
                                                                  AccessGrant.expires_at > now))).all()
        ids = sorted({g.patient_id for g in grants if "read" in (g.scopes or [])}, key=str)
        skipped = len({g.patient_id for g in grants}) - len(ids)
        for pid in ids:  # consent and an audit row for every patient whose results are read
            await authorize(session, principal, str(pid), "read", "abnormal_results")
    states = ["draft", "confirmed"] if status == "all" else [status]
    q = select(LabResult, User.name).join(Patient, Patient.id == LabResult.patient_id).join(User, User.id == Patient.user_id).where(
        LabResult.patient_id.in_(ids or [parse_id("00000000-0000-0000-0000-000000000000")]), LabResult.status.in_(states), LabResult.flag != "normal")
    if "confirmed" in states:
        q = q.where((LabResult.status == "draft") | (LabResult.confirmed_at >= now - timedelta(days=CONFIRMED_WINDOW_DAYS)))
    rows = [row(l, n, now) for l, n in (await session.execute(q)).all()]
    rows.sort(key=lambda r: (RANK[r["severity"]], -r["age_hours"], r["state"] != "draft"))
    await session.commit()
    return ok(rows[:limit], {"count": min(len(rows), limit), "total": len(rows), "skipped_no_consent": skipped,
                             "note": "Unknown means no reference range. It is never normal. Draft values are machine extracted until you confirm."})


@router.post("/{lab_id}/confirm")
async def confirm(lab_id: str, body: LabReview | None = None, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    lab = await _review(lab_id, "confirmed", body, principal, session)
    return ok(row(lab, None, utcnow()))


class DismissIn(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


@router.post("/{lab_id}/dismiss")
async def dismiss(lab_id: str, body: DismissIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    lab = await _review(lab_id, "discarded", None, principal, session)
    add_audit(session, "lab.dismiss", "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="lab_result", resource_id=str(lab.id),
              patient_id=lab.patient_id, ip=principal.ip, details={"reason": body.reason.strip(), "analyte": lab.analyte})
    await session.commit()
    return ok(row(lab, None, utcnow()))
