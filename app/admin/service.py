"""Admin helpers: sealed audit chain, approvals and their effects, doctor schedules."""
import hashlib
import json
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.db import SessionLocal, utcnow
from app.models import Approval, AuditLog, Device, DoctorLeave, DoctorSchedule, RefreshToken, StaffProfile, User

GENESIS = "0" * 64
TZ = ZoneInfo("Asia/Kolkata")


# ---------- sealed audit chain ----------
def row_hash(prev: str, r: AuditLog) -> str:
    body = json.dumps([r.id, r.ts.isoformat() if r.ts else None, str(r.actor_user_id or ""), r.actor_role, r.action, r.outcome,
                       r.resource_type, r.resource_id, str(r.patient_id or ""), r.request_id, r.ip, r.details],
                      sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256((prev + body).encode()).hexdigest()


async def seal_audit(session: AsyncSession) -> int:
    """Chain every unsealed row, in id order, to the one before it. Safe to run often and from more than one place."""
    await session.execute(text("SELECT pg_advisory_xact_lock(7301)"))
    last = await session.scalar(select(AuditLog.row_hash).where(AuditLog.row_hash.is_not(None)).order_by(AuditLog.id.desc()).limit(1))
    prev = last or GENESIS
    rows = (await session.scalars(select(AuditLog).where(AuditLog.row_hash.is_(None)).order_by(AuditLog.id).limit(5000))).all()
    for r in rows:
        r.prev_hash, r.row_hash = prev, row_hash(prev, r)
        prev = r.row_hash
    await session.commit()
    return len(rows)


async def verify_chain(session: AsyncSession) -> dict:
    prev, checked, after = GENESIS, 0, 0
    while True:
        rows = (await session.scalars(select(AuditLog).where(AuditLog.id > after, AuditLog.row_hash.is_not(None)).order_by(AuditLog.id).limit(2000))).all()
        if not rows:
            break
        for r in rows:
            if r.prev_hash != prev or row_hash(prev, r) != r.row_hash:
                return {"ok": False, "checked": checked, "first_bad_id": r.id}
            prev, checked, after = r.row_hash, checked + 1, r.id
    unsealed = await session.scalar(select(text("count(*)")).select_from(AuditLog).where(AuditLog.row_hash.is_(None)))
    return {"ok": True, "checked": checked, "unsealed": unsealed or 0, "head": prev}


async def seal_loop() -> None:
    import asyncio
    while True:
        await asyncio.sleep(30)
        try:
            async with SessionLocal() as s:
                await seal_audit(s)
        except Exception:  # never stop the loop
            pass


# ---------- approvals ----------
APPROVAL_TTL = timedelta(hours=24)
ACTIONS = {"staff.grant_admin", "staff.reset_mfa", "staff.deactivate_admin", "device.revoke_all"}


async def request_approval(session: AsyncSession, action: str, payload: dict, summary: str, actor: User) -> Approval:
    a = Approval(action=action, payload=payload, summary=summary[:200], requested_by=actor.id, expires_at=utcnow() + APPROVAL_TTL)
    session.add(a)
    await session.flush()
    add_audit(session, "approval.request", "allow", actor_user_id=actor.id, actor_role="admin", resource_type="approval",
              resource_id=str(a.id), details={"action": action, "summary": a.summary})
    return a


async def execute(session: AsyncSession, a: Approval, by: User) -> dict:
    """Carry out an approved action. Raises nothing the caller cannot show."""
    p, now = a.payload, utcnow()
    if a.action == "staff.grant_admin":
        u = await session.get(User, uuid.UUID(p["user_id"])) if p.get("user_id") else None
        if u is None:
            u = User(identifier=p["identifier"], kind=p["kind"], role="admin", name=p.get("name"), preferred_language=p.get("language", "en"))
            session.add(u)
        else:
            u.role = "admin"
        await session.flush()
        return {"user_id": str(u.id)}
    if a.action == "staff.reset_mfa":
        u = await session.get(User, uuid.UUID(p["user_id"]))
        if u:
            u.totp_secret_enc = u.totp_pending_enc = None
            u.totp_last_step = None
            await session.execute(update(RefreshToken).where(RefreshToken.user_id == u.id, RefreshToken.revoked_at.is_(None)).values(revoked_at=now))
        return {"user_id": p["user_id"]}
    if a.action == "staff.deactivate_admin":
        u = await session.get(User, uuid.UUID(p["user_id"]))
        if u:
            u.disabled = True
            await session.execute(update(RefreshToken).where(RefreshToken.user_id == u.id, RefreshToken.revoked_at.is_(None)).values(revoked_at=now))
        return {"user_id": p["user_id"]}
    if a.action == "device.revoke_all":
        res = await session.execute(update(Device).where(Device.status == "active").values(status="revoked", revoked_at=now))
        return {"revoked": res.rowcount or 0}
    return {}


# ---------- schedules ----------
DEFAULT_WINDOWS = [(time(9, 0), time(13, 0)), (time(15, 0), time(18, 0))]


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


async def slots_for(session: AsyncSession, doctor_id: uuid.UUID, day: date) -> list[datetime]:
    """Bookable start times for one doctor on one day (Asia/Kolkata). On leave gives none. No schedule rows means clinic hours."""
    leave = await session.scalar(select(DoctorLeave.id).where(DoctorLeave.doctor_user_id == doctor_id,
                                                              DoctorLeave.starts_on <= day, DoctorLeave.ends_on >= day).limit(1))
    if leave:
        return []
    rows = (await session.scalars(select(DoctorSchedule).where(DoctorSchedule.doctor_user_id == doctor_id))).all()
    if rows:
        wins = [(_t(r.start_time), _t(r.end_time), r.slot_minutes) for r in rows if r.weekday == day.weekday()]
    else:
        wins = [(a, b, 15) for a, b in DEFAULT_WINDOWS]
    out = []
    for a, b, mins in sorted(wins):
        t, end = datetime.combine(day, a, tzinfo=TZ), datetime.combine(day, b, tzinfo=TZ)
        while t < end:
            out.append(t)
            t += timedelta(minutes=mins)
    return out


async def profile_of(session: AsyncSession, user_id: uuid.UUID) -> StaffProfile | None:
    return await session.get(StaffProfile, user_id)
