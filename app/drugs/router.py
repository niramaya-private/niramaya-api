from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.db import get_session
from app.drugs import knowledge
from app.drugs.catalog import find_drug

router = APIRouter(prefix="/api/drugs", tags=["drugs"])


@router.get("/resolve")
async def resolve(q: str = Query(..., min_length=2, max_length=120), principal: Principal = Depends(require_role("doctor")),
                  session: AsyncSession = Depends(get_session)):
    """What do we know about this medicine name? Says how it was matched and that imported data is unreviewed."""
    d = find_drug(q)
    if d is not None:
        return ok({"level": "full", "via": "catalog", "name": d.generic, "ingredients": [d.generic], "note": "In the curated safety catalog (illustrative, not clinical grade)."})
    r = await knowledge.resolve(session, q)
    if r is None:
        return ok({"level": "none", "via": None, "name": q, "ingredients": [], "note": "Not found. Nothing about this medicine was checked."})
    return ok({"level": "partial", "via": r["via"], "name": r["brand"] or q, "ingredients": [i["name"] for i in r["ingredients"]], "agreement": r["agreement"],
               "note": "From a public Indian brand list that no clinician has reviewed. Interactions and allergy families are checked, dose limits and conditions are not."})
