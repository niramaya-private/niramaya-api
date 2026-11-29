"""One address for conversations, whoever is signed in: /api/me/messages. A thread is named by the other person's id
(the doctor's for a patient, the patient's for a doctor). System items are not here: see /api/me/notifications."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.care import thread_router as t
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.db import get_session

router = APIRouter(prefix="/api/me/messages", tags=["messages"])
who = require_role("patient", "doctor")


def _row(r: dict, role: str) -> dict:
    other = r["doctor"] if role == "patient" else r["patient"]
    out = {"thread_id": other["id"], "counterpart": {"id": other["id"], "name": other["name"], "role": "doctor" if role == "patient" else "patient"},
           "last_message": r["last_message"], "unread": r["unread"]}
    if "consent_active" in r:
        out["consent_active"] = r["consent_active"]
    return out


@router.get("")
async def threads(principal: Principal = Depends(who), session: AsyncSession = Depends(get_session)):
    res = await (t.my_threads(principal, session) if principal.role == "patient" else t.doctor_threads(principal, session))
    return ok([_row(r, principal.role) for r in res["data"]], {"unread_total": res["meta"]["unread_total"]})


@router.get("/{thread_id}")
async def thread(thread_id: str, limit: int = Query(50, ge=1, le=200), principal: Principal = Depends(who), session: AsyncSession = Depends(get_session)):
    return await (t.my_thread(thread_id, limit, principal, session) if principal.role == "patient" else t.doctor_thread(thread_id, limit, principal, session))


@router.post("/{thread_id}", status_code=201)
async def send(thread_id: str, body: t.SendIn, principal: Principal = Depends(who), session: AsyncSession = Depends(get_session)):
    return await (t.patient_send(thread_id, body, principal, session) if principal.role == "patient" else t.doctor_send(thread_id, body, principal, session))


@router.post("/{thread_id}/read")
async def read(thread_id: str, principal: Principal = Depends(who), session: AsyncSession = Depends(get_session)):
    return await (t.patient_read(thread_id, principal, session) if principal.role == "patient" else t.doctor_read(thread_id, principal, session))
