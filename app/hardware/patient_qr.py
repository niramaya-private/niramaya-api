import io

import qrcode
import qrcode.image.svg
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.db import get_session
from app.hardware import qr as qrsvc
from app.hardware.scan import scan
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["qr"])


class QrIn(BaseModel):
    scopes: list[str] = Field(default=["read", "write"], min_length=1, max_length=3)
    duration_minutes: int = Field(default=120, ge=5, le=480, description="How long the doctor keeps access after scanning")

    @field_validator("scopes")
    @classmethod
    def _s(cls, v):
        bad = set(v) - {"read", "write", "record"}
        if bad:
            raise ValueError(f"unknown scopes: {', '.join(sorted(bad))}")
        return sorted(set(v))


def _svg(text: str) -> str:
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=4, error_correction=qrcode.constants.ERROR_CORRECT_H)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode()


@router.post("/patients/me/qr", status_code=201)
async def make_qr(body: QrIn | None = None, principal: Principal = Depends(require_role("patient")),
                  session: AsyncSession = Depends(get_session)):
    body = body or QrIn()
    patient = await authorize(session, principal, "me", "write", "qr")
    text, row = await qrsvc.create_qr(session, patient, body.scopes, body.duration_minutes)
    await session.commit()
    return ok({"qr_string": text, "svg": _svg(text), "scan_before": row.expires_at, "scopes": row.scopes,
               "access_minutes": row.grant_minutes})


@router.delete("/patients/me/qr")
async def cancel_qr(principal: Principal = Depends(require_role("patient")),
                    session: AsyncSession = Depends(get_session)):
    patient = await authorize(session, principal, "me", "write", "qr")
    n = await qrsvc.revoke_qr(session, patient.id)
    await session.commit()
    return ok({"revoked_codes": n})


class ScanIn(BaseModel):
    qr_string: str = Field(min_length=1, max_length=300)


@router.post("/desk/scan")
async def browser_scan(body: ScanIn, principal: Principal = Depends(require_role("doctor")),
                       session: AsyncSession = Depends(get_session)):
    """Fallback for doctors without a desk device: scan with the browser camera or paste the code."""
    r = await scan(session, body.qr_string, principal.user_id, via="browser", device_name=None,
                   actor_role="doctor", actor_user_id=principal.user_id, ip=principal.ip)
    i = r["info"]
    return ok({"patient_id": i["patient_id"], "name": i["name"], "age": i["age"], "scopes": i["scopes"],
               "grant_expires_at": i["grant_expires_at"]})
