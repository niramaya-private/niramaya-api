from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import graph_sync
from app.clinical.common import get_owned, soft_delete
from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.core.errors import Conflict
from app.db import get_session
from app.models import Condition
from app.patients.access import authorize

router = APIRouter(prefix="/api/patients/{patient_id}/conditions", tags=["conditions"])


class ConditionIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    status: str = "active"
    since: date | None = None
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def _n(cls, v):
        v = v.strip()
        if len(v) < 2:
            raise ValueError("name is required")
        return v

    @field_validator("status")
    @classmethod
    def _st(cls, v):
        if v not in {"active", "resolved"}:
            raise ValueError("must be active or resolved")
        return v

    @field_validator("since")
    @classmethod
    def _since(cls, v):
        if v is not None and v > date.today():
            raise ValueError("cannot be in the future")
        return v


class ConditionPatch(BaseModel):
    status: str | None = None
    notes: str | None = Field(default=None, max_length=500)

    _st = field_validator("status")(ConditionIn._st.__func__)


def d(c: Condition) -> dict:
    return {"id": c.id, "name": c.name, "status": c.status, "since": c.since, "notes": c.notes,
            "created_at": c.created_at}


@router.get("")
async def list_conditions(patient_id: str, principal: Principal = Depends(current_principal),
                          session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "conditions")
    rows = (await session.scalars(select(Condition).where(Condition.patient_id == p.id, Condition.deleted_at.is_(None))
                                  .order_by(Condition.created_at))).all()
    await session.commit()
    return ok([d(c) for c in rows])


@router.post("", status_code=201)
async def add_condition(patient_id: str, body: ConditionIn, bg: BackgroundTasks,
                        principal: Principal = Depends(current_principal),
                        session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "conditions")
    dup = await session.scalar(select(Condition).where(
        Condition.patient_id == p.id, Condition.deleted_at.is_(None), Condition.name.ilike(body.name),
        Condition.status == "active"))
    if dup:
        raise Conflict("CONDITION_EXISTS", "That condition is already recorded.", {"id": str(dup.id)})
    c = Condition(patient_id=p.id, created_by_user_id=principal.user_id, **body.model_dump())
    session.add(c)
    await session.commit()
    bg.add_task(graph_sync.sync_patient, p.id)
    return ok(d(c))


@router.patch("/{condition_id}")
async def patch_condition(patient_id: str, condition_id: str, body: ConditionPatch, bg: BackgroundTasks,
                          principal: Principal = Depends(current_principal),
                          session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "conditions")
    c = await get_owned(session, Condition, condition_id, p.id, "CONDITION_NOT_FOUND")
    for k, v in body.model_dump(exclude_unset=True).items():
        if v is not None:
            setattr(c, k, v)
    await session.commit()
    bg.add_task(graph_sync.sync_patient, p.id)
    return ok(d(c))


@router.delete("/{condition_id}")
async def delete_condition(patient_id: str, condition_id: str, bg: BackgroundTasks,
                           principal: Principal = Depends(current_principal),
                           session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "write", "conditions")
    c = await get_owned(session, Condition, condition_id, p.id, "CONDITION_NOT_FOUND")
    soft_delete(c)
    await session.commit()
    bg.add_task(graph_sync.sync_patient, p.id)
    return ok({"deleted": True})
