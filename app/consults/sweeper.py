"""Closes consults that were left open. A doctor sees one patient at a time, so a consult open for hours was forgotten."""
import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select

from app.audit.service import add_audit
from app.config import get_settings
from app.db import SessionLocal, utcnow
from app.models import Consult

log = logging.getLogger("niramaya.consults")
EVERY_S = 600


async def close_stale() -> int:
    hours = get_settings().consult_stale_hours
    if hours <= 0:
        return 0
    from app.consults import service, wrapup
    done = 0
    async with SessionLocal() as s:
        rows = (await s.scalars(select(Consult).where(Consult.status == "active", Consult.started_at < utcnow() - timedelta(hours=hours)))).all()
        for c in rows:
            try:
                await service.end(s, c)
                add_audit(s, "consult.auto_end", "allow", actor_user_id=c.doctor_user_id, actor_role="doctor", resource_type="consult", resource_id=str(c.id),
                          patient_id=c.patient_id, details={"reason": f"open for more than {hours} hours"})
                await s.commit()
                asyncio.create_task(wrapup.run(c.id))
                done += 1
            except Exception as exc:  # never stop the loop for one bad row
                await s.rollback()
                log.warning("auto end failed for a consult: %s", type(exc).__name__)
    if done:
        log.info("closed %s forgotten consults", done)
    return done


async def sweep_loop() -> None:
    while True:
        await asyncio.sleep(EVERY_S)
        try:
            await close_stale()
        except Exception as exc:
            log.warning("consult sweep failed: %s", type(exc).__name__)
