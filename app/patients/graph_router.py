from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app import graph_sync
from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.core.errors import DependencyUnavailable
from app.db import get_session
from app.patients.access import authorize

router = APIRouter(prefix="/api/patients/{patient_id}", tags=["graph"])


@router.get("/graph")
async def get_graph(patient_id: str, principal: Principal = Depends(current_principal),
                    session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, patient_id, "read", "graph")
    await session.commit()
    try:
        return ok(await graph_sync.patient_graph(p.id))
    except Exception:
        raise DependencyUnavailable("GRAPH_UNAVAILABLE", "The patient graph is unavailable right now.")
