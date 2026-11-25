import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import graph, storage
from app.audit.router import router as audit_router
from app.auth.router import router as auth_router
from app.config import get_settings
from app.core.errors import install_handlers
from app.core.logging import setup_logging
from app.core.middleware import RequestContextMiddleware
from app.db import engine, init_db
from app.health.router import router as health_router
from app.me.router import router as me_router
from app.patients.router import router as patients_router
from app.patients.graph_router import router as graph_router
from app.clinical import allergies, conditions, medications, vitals
from app.documents.router import router as documents_router

setup_logging()
log = logging.getLogger("niramaya")


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    log.info("starting in env=%s otp_return_code=%s", s.env, s.otp_return_code)
    await init_db()
    await storage.ensure_bucket()
    yield
    await graph.close()
    await engine.dispose()


app = FastAPI(title="Niramaya API", version="0.1.0", lifespan=lifespan,
              docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)
app.add_middleware(RequestContextMiddleware)
install_handlers(app)
for r in (health_router, auth_router, me_router, audit_router, patients_router, graph_router, allergies.router,
          conditions.router, medications.router, vitals.router, documents_router):
    app.include_router(r)
