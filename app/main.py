import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import graph, storage
from app.audit.router import router as audit_router
from app.auth.router import router as auth_router
from app.config import get_settings
from app.core.errors import install_handlers
from app.core.logging import setup_logging
from app.core.middleware import DeviceBodyMiddleware, RequestContextMiddleware
from app.db import engine, init_db
from app.health.router import router as health_router
from app.me.router import router as me_router
from app.version import VERSION
from app.patients.profile import router as profile_router
from app.patients.router import router as patients_router
from app.patients.connections import router as connections_router
from app.patients.graph_router import router as graph_router
from app.clinical import allergies, conditions, medications, vitals
from app.documents.router import router as documents_router
from app.hardware import admin as hw_admin
from app.hardware import patient_qr
from app.consults.router import router as consults_router
from app.appointments.router import router as appointments_router
from app.admin.auth_router import router as admin_auth_router
from app.admin.breakglass_router import router as breakglass_router
from app.admin.ops_router import router as admin_ops_router
from app.admin.service import seal_loop
from app.admin.staff_router import router as admin_staff_router
from app.agents.router import router as agents_router
from app.agents.chat_router import router as agent_chat_router
from app.hardware.camera_ws import router as camera_router
from app.careplan.router import router as careplan_router
from app.privacy.router import router as privacy_router
from app.emergency.router import router as emergency_router
from app.vaccines.router import router as vaccines_router
from app.caregivers.router import router as caregivers_router
from app.caregivers.caregiver_router import router as caregiver_view_router
from app.dataportability.router import router as portability_router
from app.dataportability.admin_router import router as erasure_admin_router
from app.procedures.router import router as procedures_router
from app.drugs.router import router as drugs_router
from app.hardware.router import router as hw_router
from app.hardware.commands import device_router as hw_commands_router, doctor_router as hw_doctor_commands_router
from app.rag.router import router as rag_router
from app.telegram.router import bot as tg_bot_router, me as tg_me_router
from app.prescriptions.router import router as rx_router
from app.realtime.router import router as ws_router
from app.care.me_messages import router as me_messages_router
from app.notifications.router import router as notifications_router
from app.kb.router import router as kb_router
from app.messages.router import router as messages_router
from app.doctor.roster import router as roster_router
from app.doctor.attention import router as attention_router
from app.agents.harness_router import router as harness_router
from app.agents.voice_router import router as voice_router
from app.care import badges, booking_router, refill_router, task_router, thread_router
from app.labs_inbox.router import router as abnormal_router
from app.agents.visit_router import router as visit_summary_router
from app.briefs.checkin_router import router as checkin_router
from app.referrals.patient_router import router as ref_patient_router
from app.referrals.router import router as referrals_router

setup_logging()
log = logging.getLogger("niramaya")


async def _load_catalog():
    """The drug catalog as a graph. Retries while Neo4j is still starting, then stops."""
    from app.safety.graph import load_catalog
    for _ in range(20):
        if await load_catalog():
            return
        await asyncio.sleep(5)


async def _purge_loop():
    """Forget device nonces once they are older than the replay window allows."""
    from app.db import SessionLocal
    from app.hardware.device_auth import purge_old_nonces
    while True:
        await asyncio.sleep(600)
        try:
            async with SessionLocal() as s:
                await purge_old_nonces(s)
                await s.commit()
        except Exception as exc:
            log.warning("nonce purge failed: %s", type(exc).__name__)


async def _expire_exports():
    """Delete export zips once their 24 hours are over."""
    from app.dataportability.exports import expire_due
    from app.db import SessionLocal
    while True:
        await asyncio.sleep(1800)
        try:
            async with SessionLocal() as s:
                await expire_due(s)
                await s.commit()
        except Exception as exc:
            log.warning("export expiry failed: %s", type(exc).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    log.info("starting in env=%s otp_return_code=%s", s.env, s.otp_return_code)
    await init_db()
    from app.bootstrap import ensure_team
    from app.db import SessionLocal
    async with SessionLocal() as _s:
        await ensure_team(_s)
    await storage.ensure_bucket()
    task = asyncio.create_task(_purge_loop())
    catalog = asyncio.create_task(_load_catalog())
    sealer = asyncio.create_task(seal_loop())
    from app.consults.sweeper import close_stale, sweep_loop
    sweeper = asyncio.create_task(sweep_loop())
    from app.dataportability.erasure import erasure_loop
    eraser = asyncio.create_task(erasure_loop()) if s.erasure_job_enabled and s.erasure_execute_enabled else None
    expirer = asyncio.create_task(_expire_exports())
    yield
    task.cancel()
    sealer.cancel()
    sweeper.cancel()
    expirer.cancel()
    if eraser:
        eraser.cancel()
    catalog.cancel()
    await graph.close()
    await engine.dispose()


app = FastAPI(title="Niramaya API", version=VERSION, lifespan=lifespan,
              docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)
app.add_middleware(DeviceBodyMiddleware)
app.add_middleware(RequestContextMiddleware)
install_handlers(app)
for r in (health_router, auth_router, me_router, audit_router, profile_router, patients_router, graph_router, connections_router, allergies.router,
          conditions.router, medications.router, vitals.router, documents_router, patient_qr.router, hw_admin.router,
          hw_router, ws_router, me_messages_router, notifications_router, consults_router, rx_router, careplan_router, appointments_router, rag_router, admin_auth_router, admin_staff_router, admin_ops_router, breakglass_router, drugs_router, agents_router, agent_chat_router, privacy_router, camera_router, procedures_router, kb_router, harness_router, voice_router, roster_router, attention_router, messages_router, hw_commands_router, hw_doctor_commands_router, tg_bot_router, tg_me_router,
          refill_router.router, booking_router.router, thread_router.router, task_router.router, badges.router, ref_patient_router, referrals_router, abnormal_router, visit_summary_router, checkin_router,
          emergency_router, vaccines_router, caregivers_router, caregiver_view_router, portability_router, erasure_admin_router):
    app.include_router(r)
