import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app import graph, storage
from app.core.context import request_id_var
from app.core.envelope import ok
from app.db import engine
from app.version import VERSION

router = APIRouter(prefix="/api/health", tags=["health"])


async def _postgres() -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _check(fn) -> dict:
    try:
        await asyncio.wait_for(fn(), timeout=4)
        return {"status": "up"}
    except asyncio.TimeoutError:
        return {"status": "down", "reason": "timeout"}
    except Exception as exc:  # report the class only, never connection strings
        return {"status": "down", "reason": type(exc).__name__}


@router.get("/live")
async def live():
    return ok({"status": "up", "version": VERSION})


@router.get("/ready")
async def ready():
    names = ["postgres", "neo4j", "storage"]
    results = await asyncio.gather(_check(_postgres), _check(graph.ping), _check(storage.ping))
    checks = dict(zip(names, results))
    healthy = all(c["status"] == "up" for c in checks.values())
    body = ok({"status": "ready" if healthy else "degraded", "checks": checks})
    if healthy:
        return body
    body["error"] = {"code": "NOT_READY", "message": "One or more dependencies are down.",
                     "details": [n for n, c in checks.items() if c["status"] != "up"]}
    return JSONResponse(body, status_code=503, headers={"X-Request-Id": request_id_var.get() or ""})
