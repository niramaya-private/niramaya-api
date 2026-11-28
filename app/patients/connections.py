"""What is connected to this patient: desk devices that scanned them and Apple Health sources. Real rows only."""
from datetime import timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.db import get_session, utcnow
from app.models import AccessGrant, AuditLog, Device, User, Vital
from app.patients.access import authorize

router = APIRouter(prefix="/api/patients/me", tags=["connections"])

DEVICE_ACTIONS = {"hardware.qr_scan": "qr_scan", "hardware.document_capture": "document_capture"}
RECENT_DAYS = 7


async def desk_devices(session: AsyncSession, patient_id) -> list[dict]:
    """One entry per desk device that has scanned this patient, newest first. Only the device name leaves the server."""
    now = utcnow()
    rows = (await session.execute(
        select(AccessGrant, User, Device).join(User, User.id == AccessGrant.grantee_user_id)
        .join(Device, Device.id == AccessGrant.device_id)
        .where(AccessGrant.patient_id == patient_id, AccessGrant.device_id.is_not(None))
        .order_by(AccessGrant.created_at.desc()).limit(100))).all()
    events = (await session.scalars(select(AuditLog).where(
        AuditLog.patient_id == patient_id, AuditLog.action.in_(list(DEVICE_ACTIONS)), AuditLog.outcome == "allow")
        .order_by(AuditLog.id.desc()).limit(500))).all()
    by_device: dict[str, list[AuditLog]] = {}
    for e in events:
        by_device.setdefault((e.details or {}).get("device") or "", []).append(e)
    out: dict = {}
    for g, doctor, dev in rows:
        active = g.revoked_at is None and g.expires_at > now
        cur = out.get(dev.id)
        if cur is None:
            out[dev.id] = {"g": g, "doctor": doctor, "dev": dev, "active": active, "first": g.created_at}
            continue
        cur["first"] = min(cur["first"], g.created_at)
        if active and not cur["active"]:   # prefer the live grant over a newer ended one
            cur.update(g=g, doctor=doctor, active=True)
    result = []
    for c in out.values():
        g, dev = c["g"], c["dev"]
        evs = by_device.get(dev.name, [])
        kinds = []
        for action, kind in DEVICE_ACTIONS.items():
            mine = [e for e in evs if e.action == action]
            if mine:
                kinds.append({"kind": kind, "count": len(mine), "last_at": mine[0].ts})
        last = max([g.created_at] + [e.ts for e in evs])
        result.append({"grant_id": g.id, "device_name": dev.name, "doctor_name": c["doctor"].name,
                       "connected_since": g.created_at, "last_activity_at": last, "grant_expires_at": g.expires_at,
                       "ended_at": g.revoked_at, "active": c["active"], "scopes": g.scopes, "data_flowing": kinds})
    return sorted(result, key=lambda r: r["last_activity_at"], reverse=True)


async def health_sources(session: AsyncSession, patient) -> list[dict]:
    since = utcnow() - timedelta(days=RECENT_DAYS)
    rows = (await session.execute(
        select(Vital.source, Vital.type, func.min(Vital.measured_at), func.max(Vital.measured_at), func.max(Vital.created_at),
               func.count(), func.count().filter(Vital.measured_at >= since))
        .where(Vital.patient_id == patient.id).group_by(Vital.source, Vital.type))).all()
    by: dict[str, dict] = {}
    for source, typ, first, latest, uploaded, n, n7 in rows:
        s = by.setdefault(source, {"source": source, "first_at": first, "last_sample_at": latest, "last_synced_at": uploaded,
                                   "samples": 0, "types": []})
        s["first_at"], s["last_sample_at"] = min(s["first_at"], first), max(s["last_sample_at"], latest)
        s["last_synced_at"] = max(s["last_synced_at"], uploaded)
        s["samples"] += n
        s["types"].append({"type": typ, "latest_at": latest, "readings_7d": n7})
    if "healthkit" in by and patient.health_synced_at:   # the upload time the server recorded beats a row time
        by["healthkit"]["last_synced_at"] = max(by["healthkit"]["last_synced_at"], patient.health_synced_at)
    for s in by.values():
        s["types"].sort(key=lambda t: t["type"])
    return sorted(by.values(), key=lambda s: s["last_sample_at"], reverse=True)


@router.get("/connections")
async def connections(principal: Principal = Depends(require_role("patient")), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "connections")
    devices = await desk_devices(session, p.id)
    sources = await health_sources(session, p)
    now = utcnow()
    desk_live = any(d["active"] for d in devices)
    hk = next((s for s in sources if s["source"] == "healthkit"), None)
    health_live = bool(hk and max(hk["last_synced_at"], hk["last_sample_at"]) >= now - timedelta(days=RECENT_DAYS))
    add_audit(session, "patient.read.connections", "allow", actor_user_id=principal.user_id, actor_role=principal.role,
              resource_type="connections", patient_id=p.id, ip=principal.ip)
    await session.commit()
    return ok({"desk_devices": devices, "health_sources": sources,
               "desk_status": "connected" if desk_live else "not_connected",
               "health_status": "connected" if health_live else "not_connected",
               "status": "connected" if desk_live or health_live else "not_connected"},
              {"count": len(devices) + len(sources)})
