from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.careplan import service
from app.clinical.common import parse_id
from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound
from app.db import get_session, utcnow
from app.models import CareItem
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["careplan"])


class ItemPatch(BaseModel):
    status: Literal["pending", "done", "dismissed"]


@router.get("/patients/{patient_id}/care-plan")
async def care_plan(patient_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "care_plan")
    await service.match_labs(session, p.id)
    rows = (await session.scalars(select(CareItem).where(CareItem.patient_id == p.id, CareItem.status != "voided")
                                  .order_by(CareItem.created_at.desc(), CareItem.kind))).all()
    await session.commit()
    items = [service.item_dict(i) for i in rows]
    return ok({"items": items, "open": sum(1 for i in rows if i.status in ("pending", "received")),
               "note": "Built from what your doctor wrote on a signed prescription. Reports you upload are matched by test name."})


@router.patch("/care-items/{item_id}")
async def patch_item(item_id: str, body: ItemPatch, principal: Principal = Depends(current_principal),
                     session: AsyncSession = Depends(get_session)):
    item = await session.get(CareItem, parse_id(item_id), with_for_update=True)
    if item is None:
        raise NotFound("CARE_ITEM_NOT_FOUND", "That item does not exist.")
    p = await authorize(session, principal, str(item.patient_id), "write", "care_plan")
    if item.status == "voided":
        raise Conflict("CARE_ITEM_VOIDED", "The prescription this came from was voided.")
    if item.kind == "test" and item.status in ("received", "done") and body.status != "dismissed":
        raise Conflict("CARE_ITEM_MATCHED", "This test was matched to an uploaded report, so it cannot be changed by hand.")
    old, item.status, item.updated_at = item.status, body.status, utcnow()
    add_audit(session, "care_item.update", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="care_item",
              resource_id=str(item.id), patient_id=p.id, ip=principal.ip, details={"from": old, "to": body.status})
    await session.commit()
    return ok(service.item_dict(item))
