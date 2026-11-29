"""Approvals, break-glass review, audit tools, patient directory, consents, dashboard, reports, settings, system."""
import csv
import io
import uuid
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import graph, storage
from app.admin import service
from app.audit.service import add_audit
from app.auth.identifiers import mask
from app.clinical.common import parse_id
from app.config import get_settings
from app.core.deps import Principal, admin_only
from app.core.envelope import ok
from app.core.errors import Conflict, Forbidden, NotFound, ValidationError
from app.db import engine, get_session, utcnow
from app.drugs import knowledge
from app.drugs.catalog import DRUGS, INTERACTIONS, find_drug
from app.procedures.catalogue import AGENT_LABEL, AGENTS, COND_LABEL, CONDITIONS, HOLD, HOLD_LABEL, LAB_LABEL, PROCEDURES, RULESET
from app.procedures.rules import HOLD_IDS, MAX_LAB_AGE_DAYS
from app.privacy.erasure import purge_derived
from app.providers import gemini
from app.models import (AccessGrant, AgentAction, Appointment, Approval, AuditLog, BreakGlass, ClinicSetting, Consult, ConsultDraft, Device, DrugBrand, DrugImport, DrugIngredient, DrugPair, Patient, PrivacyRequest, User)
from app.version import VERSION

router = APIRouter(prefix="/api/admin", tags=["admin-ops"])


# ---------- approvals ----------
class Decision(BaseModel):
    note: str | None = Field(default=None, max_length=200)


def appr(a: Approval, names: dict) -> dict:
    return {"id": a.id, "action": a.action, "summary": a.summary, "status": a.status, "requested_by": names.get(a.requested_by),
            "requested_by_id": a.requested_by, "decided_by": names.get(a.decided_by), "note": a.note, "created_at": a.created_at,
            "decided_at": a.decided_at, "expires_at": a.expires_at, "detail": _detail(a)}


def _detail(a: Approval) -> dict | None:
    """A critical procedure override shows the finding, the rule and the doctor's reason. Never the check id, so nobody can walk to the patient."""
    if a.action != "procedure.override":
        return None
    p = a.payload or {}
    return {"finding_key": p.get("finding_key"), "rule_id": p.get("rule_id"), "reason": p.get("reason")}


async def _names(session: AsyncSession, ids: set) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: (u.name or u.identifier) for u in (await session.scalars(select(User).where(User.id.in_(ids)))).all()}


@router.get("/approvals")
async def list_approvals(status: str | None = Query(None, pattern="^(pending|approved|rejected|expired)$"), limit: int = Query(50, ge=1, le=100),
                         offset: int = Query(0, ge=0), principal: Principal = Depends(admin_only()),
                         session: AsyncSession = Depends(get_session)):
    now = utcnow()
    for a in (await session.scalars(select(Approval).where(Approval.status == "pending", Approval.expires_at < now))).all():
        a.status = "expired"
    await session.commit()
    q = select(Approval)
    if status:
        q = q.where(Approval.status == status)
    total = await session.scalar(select(func.count()).select_from(q.subquery()))
    rows = (await session.scalars(q.order_by(Approval.created_at.desc()).limit(limit).offset(offset))).all()
    names = await _names(session, {r.requested_by for r in rows} | {r.decided_by for r in rows})
    return ok([appr(r, names) for r in rows], {"total": total, "limit": limit, "offset": offset})


async def _decide(approval_id: str, body: Decision, approve: bool, principal: Principal, session: AsyncSession):
    a = await session.get(Approval, parse_id(approval_id), with_for_update=True)
    if a is None:
        raise NotFound("APPROVAL_NOT_FOUND", "No such approval.")
    if a.status != "pending":
        raise Conflict("APPROVAL_DECIDED", f"This request is already {a.status}.")
    if a.expires_at < utcnow():
        a.status = "expired"
        await session.commit()
        raise Conflict("APPROVAL_EXPIRED", "This request expired. Ask for it again.")
    if a.requested_by == principal.user_id:
        add_audit(session, "approval.self_decide", "deny", actor_user_id=principal.user_id, actor_role="admin", resource_type="approval", resource_id=str(a.id))
        await session.commit()
        raise Forbidden("APPROVAL_SELF", "A different admin must decide this request.")
    if not approve and len((body.note or "").strip()) < 3:
        raise ValidationError("APPROVAL_REASON_REQUIRED", "Say why you are declining this request.")
    a.status, a.decided_by, a.decided_at, a.note = ("approved" if approve else "rejected"), principal.user_id, utcnow(), body.note
    result = await service.execute(session, a, principal.user) if approve else {}
    add_audit(session, f"approval.{'approve' if approve else 'reject'}", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="approval",
              resource_id=str(a.id), details={"action": a.action, "summary": a.summary})
    await session.commit()
    names = await _names(session, {a.requested_by, a.decided_by})
    return ok({**appr(a, names), "result": result})


@router.post("/approvals/{approval_id}/approve")
async def approve(approval_id: str, body: Decision = Decision(), principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    return await _decide(approval_id, body, True, principal, session)


@router.post("/approvals/{approval_id}/reject")
async def reject(approval_id: str, body: Decision = Decision(), principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    return await _decide(approval_id, body, False, principal, session)


@router.post("/devices/revoke-all", status_code=202)
async def revoke_all_devices(principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    n = await session.scalar(select(func.count()).select_from(Device).where(Device.status == "active"))
    if not n:
        raise Conflict("NO_ACTIVE_DEVICES", "There are no active devices.")
    a = await service.request_approval(session, "device.revoke_all", {}, f"Revoke all {n} active desk devices", principal.user)
    await session.commit()
    return ok({"approval": {"id": a.id, "status": a.status, "summary": a.summary}}, {"needs_approval": True})


# ---------- break glass ----------
class Review(BaseModel):
    outcome: str = Field(pattern="^(justified|unjustified)$")
    note: str | None = Field(default=None, max_length=300)


@router.get("/break-glass")
async def list_break_glass(unreviewed: bool = False, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    q = select(BreakGlass).order_by(BreakGlass.created_at.desc()).limit(100)
    if unreviewed:
        q = q.where(BreakGlass.reviewed_at.is_(None))
    rows = (await session.scalars(q)).all()
    names = await _names(session, {r.doctor_user_id for r in rows} | {r.reviewed_by for r in rows})
    now = utcnow()
    return ok([{"id": r.id, "doctor": names.get(r.doctor_user_id), "patient_ref": str(r.patient_id)[:8], "reason": r.reason, "created_at": r.created_at,
                "expires_at": r.expires_at, "active": r.expires_at > now, "reviewed_by": names.get(r.reviewed_by), "review_outcome": r.review_outcome,
                "review_note": r.review_note, "reviewed_at": r.reviewed_at} for r in rows])


@router.post("/break-glass/{bg_id}/review")
async def review_break_glass(bg_id: str, body: Review, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    r = await session.get(BreakGlass, parse_id(bg_id), with_for_update=True)
    if r is None:
        raise NotFound("BREAK_GLASS_NOT_FOUND", "No such record.")
    if r.reviewed_at:
        raise Conflict("ALREADY_REVIEWED", "This access was already reviewed.")
    r.reviewed_by, r.review_outcome, r.review_note, r.reviewed_at = principal.user_id, body.outcome, body.note, utcnow()
    add_audit(session, "breakglass.review", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="break_glass", resource_id=str(r.id),
              details={"outcome": body.outcome})
    await session.commit()
    return ok({"id": r.id, "review_outcome": r.review_outcome})


# ---------- audit ----------
@router.post("/audit/seal")
async def seal(principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    return ok({"sealed": await service.seal_audit(session)})


@router.get("/audit/verify")
async def verify(principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    await service.seal_audit(session)
    result = await service.verify_chain(session)
    add_audit(session, "audit.verify", "allow" if result["ok"] else "error", actor_user_id=principal.user_id, actor_role="admin", details={"ok": result["ok"]})
    await session.commit()
    return ok(result)


@router.get("/audit/export")
async def export_audit(since: date | None = None, until: date | None = None, action: str | None = Query(None, max_length=60),
                       outcome: str | None = Query(None, pattern="^(allow|deny|error)$"), actor_role: str | None = Query(None, max_length=20),
                       search: str | None = Query(None, max_length=60, alias="q"), principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    q = select(AuditLog).order_by(AuditLog.id.desc()).limit(5000)
    if since:
        q = q.where(AuditLog.ts >= datetime.combine(since, datetime.min.time(), tzinfo=service.TZ))
    if until:
        q = q.where(AuditLog.ts < datetime.combine(until + timedelta(days=1), datetime.min.time(), tzinfo=service.TZ))
    if action:
        q = q.where(AuditLog.action == action)
    if outcome:
        q = q.where(AuditLog.outcome == outcome)
    if actor_role:
        q = q.where(AuditLog.actor_role == actor_role)
    if search:
        q = q.where(AuditLog.action.ilike(f"%{search}%") | AuditLog.resource_type.ilike(f"%{search}%") | AuditLog.resource_id.ilike(f"%{search}%"))
    rows = (await session.scalars(q)).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "time", "action", "outcome", "actor_role", "resource_type", "request_id", "row_hash"])
    for r in rows:
        w.writerow([r.id, r.ts.isoformat(), r.action, r.outcome, r.actor_role, r.resource_type, r.request_id, r.row_hash or ""])
    add_audit(session, "audit.export", "allow", actor_user_id=principal.user_id, actor_role="admin", details={"rows": len(rows), "filtered": bool(since or until or action or outcome or actor_role or search)})  # exports hold no patient identity
    await session.commit()
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=audit.csv"})


# ---------- patient directory (masked) and consents ----------
def _initials(name: str | None) -> str:
    return " ".join(p[0].upper() + "." for p in (name or "?").split()[:3])


@router.get("/patients")
async def patients(q: str | None = Query(None, max_length=60), limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
                   principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    now = utcnow()
    stmt = select(Patient, User).join(User, User.id == Patient.user_id)
    if q:
        stmt = stmt.where(func.lower(User.identifier).like(f"%{q.strip().lower()}%") | func.lower(func.coalesce(User.name, "")).like(f"%{q.strip().lower()}%"))
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = (await session.execute(stmt.order_by(Patient.created_at.desc()).limit(limit).offset(offset))).all()
    add_audit(session, "admin.patients_list", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="patient",
              details={"count": len(rows), "searched": bool(q)})  # the search text can be a name, so only the fact of a search is kept
    await session.commit()
    ids = [p.id for p, _ in rows]
    active = dict((await session.execute(select(AccessGrant.patient_id, func.count()).where(AccessGrant.patient_id.in_(ids), AccessGrant.revoked_at.is_(None),
                                                                                          AccessGrant.expires_at > now).group_by(AccessGrant.patient_id))).all()) if ids else {}
    return ok([{"id": p.id, "initials": _initials(u.name), "contact": mask(u.identifier), "joined": p.created_at, "active_consents": active.get(p.id, 0),
                "disabled": u.disabled} for p, u in rows], {"total": total, "note": "Names and contacts are masked. Reveal needs a reason and is audited."})


class Reveal(BaseModel):
    reason: str = Field(min_length=10, max_length=200)


@router.post("/patients/{patient_id}/reveal")
async def reveal(patient_id: str, body: Reveal, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    p = await session.get(Patient, parse_id(patient_id))
    if p is None:
        raise NotFound("PATIENT_NOT_FOUND", "No such patient.")
    u = await session.get(User, p.user_id)
    add_audit(session, "admin.patient_reveal", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="patient", patient_id=p.id,
              details={"reason": body.reason})
    await session.commit()
    return ok({"id": p.id, "name": u.name, "identifier": u.identifier})  # identity only, never clinical content


@router.get("/consents")
async def consents(active_only: bool = True, limit: int = Query(100, ge=1, le=200), principal: Principal = Depends(admin_only()),
                   session: AsyncSession = Depends(get_session)):
    now = utcnow()
    q = select(AccessGrant).order_by(AccessGrant.created_at.desc()).limit(limit)
    if active_only:
        q = q.where(AccessGrant.revoked_at.is_(None), AccessGrant.expires_at > now)
    rows = (await session.scalars(q)).all()
    names = await _names(session, {g.grantee_user_id for g in rows})
    return ok([{"id": g.id, "patient_ref": str(g.patient_id)[:8], "grantee": names.get(g.grantee_user_id), "scopes": g.scopes, "source": g.source,
                "created_at": g.created_at, "expires_at": g.expires_at, "revoked_at": g.revoked_at, "active": g.revoked_at is None and g.expires_at > now} for g in rows])


# ---------- dashboard and reports ----------
@router.get("/dashboard")
async def dashboard(principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    now = utcnow()
    day0 = datetime.combine(datetime.now(service.TZ).date(), datetime.min.time(), tzinfo=service.TZ)
    day1 = day0 + timedelta(days=1)

    async def count(stmt):
        return await session.scalar(stmt) or 0
    by_role = dict((await session.execute(select(User.role, func.count()).where(User.role.in_(("doctor", "frontdesk", "admin")), User.disabled.is_(False)).group_by(User.role))).all())
    appts = dict((await session.execute(select(Appointment.status, func.count()).where(Appointment.starts_at >= day0, Appointment.starts_at < day1).group_by(Appointment.status))).all())
    return ok({
        "staff": by_role,
        "patients": await count(select(func.count()).select_from(Patient)),
        "appointments_today": appts,
        "consults_today": await count(select(func.count()).select_from(Consult).where(Consult.started_at >= day0, Consult.started_at < day1)),
        "devices": {"active": await count(select(func.count()).select_from(Device).where(Device.status == "active")),
                    "online": await count(select(func.count()).select_from(Device).where(Device.status == "active", Device.last_seen_at > now - timedelta(minutes=5)))},
        "pending_approvals": await count(select(func.count()).select_from(Approval).where(Approval.status == "pending", Approval.expires_at > now)),
        "break_glass_unreviewed": await count(select(func.count()).select_from(BreakGlass).where(BreakGlass.reviewed_at.is_(None))),
        "errors_24h": await count(select(func.count()).select_from(AuditLog).where(AuditLog.outcome == "error", AuditLog.ts > now - timedelta(hours=24))),
        "open_privacy_requests": await count(select(func.count()).select_from(PrivacyRequest).where(PrivacyRequest.status == "open")),
        "access_denials_24h": await count(select(func.count()).select_from(AuditLog).where(AuditLog.outcome == "deny", AuditLog.ts > now - timedelta(hours=24))),
        "active_consents": await count(select(func.count()).select_from(AccessGrant).where(AccessGrant.revoked_at.is_(None), AccessGrant.expires_at > now)),
    })


@router.get("/reports/{name}")
async def reports(name: str, days: int = Query(14, ge=1, le=90), principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    since = utcnow() - timedelta(days=days)
    if name == "footfall":
        rows = (await session.execute(select(func.date(Consult.started_at), func.count()).where(Consult.started_at >= since).group_by(func.date(Consult.started_at)).order_by(func.date(Consult.started_at)))).all()
        return ok({"title": "Consults per day", "points": [{"day": str(d), "value": n} for d, n in rows]})
    if name == "appointments":
        rows = (await session.execute(select(Appointment.status, func.count()).where(Appointment.starts_at >= since, Appointment.starts_at < utcnow()).group_by(Appointment.status))).all()
        by = dict(rows)
        total = sum(by.values())
        return ok({"title": "Appointments by outcome", "by_status": by, "total": total, "no_show_rate": round(by.get("no_show", 0) / total, 3) if total else None})
    if name == "consult_duration":
        rows = (await session.scalars(select(Consult).where(Consult.started_at >= since, Consult.ended_at.is_not(None)))).all()
        mins = sorted((c.ended_at - c.started_at).total_seconds() / 60 for c in rows)
        return ok({"title": "Consult length (minutes)", "count": len(mins), "average": round(sum(mins) / len(mins), 1) if mins else None, "median": round(mins[len(mins) // 2], 1) if mins else None})
    if name == "ai_review":
        rows = (await session.scalars(select(ConsultDraft).where(ConsultDraft.updated_at >= since))).all()
        total = len(rows)
        confirmed = sum(1 for d in rows if d.status == "confirmed")
        edited = sum(1 for d in rows if d.edited)
        return ok({"title": "Machine drafts and clinician review", "drafts": total, "confirmed": confirmed, "edited_by_doctor": edited,
                   "edit_rate": round(edited / total, 3) if total else None, "note": "A high edit rate means the draft needs attention, not that doctors are wrong."})
    if name == "devices":
        rows = (await session.scalars(select(Device).order_by(Device.name))).all()
        now = utcnow()
        return ok({"title": "Desk devices", "devices": [{"id": d.id, "name": d.name, "status": d.status, "last_seen_at": d.last_seen_at,
                                                          "online": bool(d.last_seen_at and d.last_seen_at > now - timedelta(minutes=5))} for d in rows]})
    raise NotFound("REPORT_NOT_FOUND", "Reports: footfall, appointments, consult_duration, ai_review, devices.")


# ---------- settings and system ----------
SETTING_KEYS = {"clinic": {"name", "address", "phone", "hours_note", "default_language"}, "security": {"idle_minutes", "max_break_glass_per_day"},
                "procedure_second_review": {"on"}}


class SettingIn(BaseModel):
    value: dict


@router.get("/settings/{key}")
async def get_setting(key: str, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    if key not in SETTING_KEYS:
        raise NotFound("SETTING_NOT_FOUND", "Unknown setting group.")
    row = await session.get(ClinicSetting, key)
    value = row.value if row else ({"on": True} if key == "procedure_second_review" else {})  # same default the doctor side uses
    return ok({"key": key, "value": value, "allowed_fields": sorted(SETTING_KEYS[key]), "updated_at": row.updated_at if row else None})


@router.put("/settings/{key}")
async def put_setting(key: str, body: SettingIn, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    if key not in SETTING_KEYS:
        raise NotFound("SETTING_NOT_FOUND", "Unknown setting group.")
    extra = set(body.value) - SETTING_KEYS[key]
    if extra:
        raise ValidationError("SETTING_FIELD_UNKNOWN", f"Unknown field: {sorted(extra)[0]}.")
    if key == "security":
        for f, lo, hi in (("idle_minutes", 5, 120), ("max_break_glass_per_day", 1, 20)):
            if f in body.value and not (isinstance(body.value[f], int) and lo <= body.value[f] <= hi):
                raise ValidationError("SETTING_VALUE_INVALID", f"{f} must be a whole number from {lo} to {hi}.")
    if key == "procedure_second_review" and not isinstance(body.value.get("on"), bool):
        raise ValidationError("SETTING_VALUE_INVALID", "on must be true or false.")
    row = await session.get(ClinicSetting, key) or ClinicSetting(key=key, value={})
    old, row.value, row.updated_by, row.updated_at = row.value, body.value, principal.user_id, utcnow()
    session.add(row)
    add_audit(session, "settings.update", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="setting", resource_id=key,
              details={"before": old, "after": body.value})
    await session.commit()
    return ok({"key": key, "value": row.value})


@router.get("/system")
async def system(principal: Principal = Depends(admin_only())):
    async def ping(fn):
        try:
            await fn()
            return "up"
        except Exception as exc:
            return f"down ({type(exc).__name__})"

    async def pg():
        async with engine.connect() as c:
            await c.execute(text("SELECT 1"))
    s = get_settings()
    return ok({"version": VERSION, "env": s.env, "postgres": await ping(pg), "neo4j": await ping(graph.ping), "storage": await ping(storage.ping),
               "providers": {"gemini": gemini.status(), "sarvam": bool(s.sarvam_api_key), "tts": "sarvam"}})


@router.get("/agent/health")
async def agent_health(principal: Principal = Depends(admin_only())):
    """Whether the assistant's providers are configured and how the model circuit breaker stands. No secrets, no patient data."""
    s, st = get_settings(), gemini.status()
    return ok({"model_configured": st["configured"], "breaker": st["breaker"], "last_error": st["last_error"], "retry_in_s": st["retry_in_s"], "chat_model": st["models"]["chat"], "embedding_model": st["models"]["embeddings"],
               "speech_configured": bool(s.sarvam_api_key)})


@router.get("/agent/interactions")
async def agent_interactions(limit: int = Query(10, ge=1, le=50), principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    """The latest changes the assistant proposed, by kind and outcome only: no patient and no content."""
    rows = (await session.scalars(select(AgentAction).order_by(AgentAction.created_at.desc()).limit(limit))).all()
    return ok([{"id": str(r.id), "kind": r.kind, "status": r.status, "ts": r.created_at} for r in rows])


# ---------- drug knowledge ----------
@router.get("/drugs/coverage")
async def drug_coverage(principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    sev = dict((await session.execute(select(DrugPair.severity, func.count()).group_by(DrugPair.severity))).all())
    imports = (await session.scalars(select(DrugImport).order_by(DrugImport.imported_at.desc()).limit(20))).all()
    return ok({
        "curated": {"drugs": len(DRUGS), "interaction_rules": len(INTERACTIONS), "status": "hand written for the prototype, not reviewed"},
        "brands": await session.scalar(select(func.count()).select_from(DrugBrand)) or 0,
        "ingredients": await session.scalar(select(func.count()).select_from(DrugIngredient)) or 0,
        "interaction_pairs": sum(sev.values()), "pairs_by_severity": sev,
        "imports": [{"id": i.id, "kind": i.kind, "source": i.source, "licence": i.licence, "attribution": i.attribution, "rows": i.rows, "skipped": i.skipped,
                     "status": i.status, "imported_at": i.imported_at, "file_sha256": i.file_sha256[:12]} for i in imports],
        "note": "Imported data is public and unreviewed. Dose limits, pregnancy and kidney rules exist only for the curated drugs.",
    })


@router.get("/drugs/lookup")
async def drug_lookup(q: str = Query(..., min_length=2, max_length=120), principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    d = find_drug(q)
    r = await knowledge.resolve(session, q)
    brands = (await session.scalars(select(DrugBrand).where(DrugBrand.brand_key.like(f"{knowledge.brand_key(q)[0]}%")).limit(8))).all() if knowledge.brand_key(q)[0] else []
    return ok({"curated": d.generic if d else None, "resolution": r and {"via": r["via"], "ingredients": [i["name"] for i in r["ingredients"]], "agreement": r["agreement"]},
               "brands": [{"brand": b.brand, "manufacturer": b.manufacturer, "price_inr": b.price_inr, "discontinued": b.discontinued, "ingredients": [f"{i['name']} {i.get('strength') or ''}".strip() for i in b.ingredients]} for b in brands]})


# ---------- privacy requests ----------
class Resolve(BaseModel):
    outcome: str = Field(pattern="^(done|declined)$")
    note: str = Field(min_length=5, max_length=300)


@router.get("/privacy-requests")
async def privacy_requests(status: str | None = Query(None, pattern="^(open|done|declined)$"), limit: int = Query(50, ge=1, le=100),
                           offset: int = Query(0, ge=0), principal: Principal = Depends(admin_only()),
                           session: AsyncSession = Depends(get_session)):
    q = select(PrivacyRequest)
    if status:
        q = q.where(PrivacyRequest.status == status)
    total = await session.scalar(select(func.count()).select_from(q.subquery()))
    rows = (await session.scalars(q.order_by(PrivacyRequest.created_at.desc()).limit(limit).offset(offset))).all()
    return ok([{"id": r.id, "kind": r.kind, "patient_ref": str(r.patient_id)[:8], "patient_id": r.patient_id, "reason": r.reason, "status": r.status, "created_at": r.created_at,
                "resolved_at": r.resolved_at, "resolution_note": r.resolution_note} for r in rows], {"total": total, "limit": limit, "offset": offset})


@router.post("/privacy-requests/{req_id}/resolve")
async def resolve_privacy(req_id: str, body: Resolve, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    r = await session.get(PrivacyRequest, parse_id(req_id), with_for_update=True)
    if r is None:
        raise NotFound("REQUEST_NOT_FOUND", "No such request.")
    if r.status != "open":
        raise Conflict("REQUEST_DECIDED", f"This request is already {r.status}.")
    r.status, r.resolved_by, r.resolution_note, r.resolved_at = body.outcome, principal.user_id, body.note.strip(), utcnow()
    removed = await purge_derived(session, r.patient_id) if body.outcome == "done" else {}  # machine drafts and agent memory go; the clinical chart stays as the record
    add_audit(session, "privacy.request_resolve", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="privacy_request", resource_id=str(r.id), patient_id=r.patient_id, details={"outcome": body.outcome, **({"removed": removed} if body.outcome == "done" else {})})
    await session.commit()
    return ok({"id": r.id, "status": r.status})


# ---------- safety rules (read only, spec 0020) ----------
def _rule_rows() -> list[dict]:
    """Every rule id the engine can emit, taken from the catalogue vocabulary. All unreviewed: the rules are a prototype starting set."""
    base = {"review_status": "unreviewed", "owner": "unassigned", "source": "prototype", "reviewed_by": None, "reviewed_at": None}
    rows = [
        {"id": "PROC-ALG-001", "kind": "ALLERGY_CONFLICT", "severity": "stop", "text": "A recorded allergy matches an agent the procedure commonly involves. Mild reactions are a Check, anything else is a Stop.",
         "applies_to": sorted(AGENTS)},
        {"id": "PROC-DATA-001", "kind": "DATA_MISSING", "severity": "not_checked", "text": "No allergy information on file. An empty list may mean nobody asked.", "applies_to": ["allergies"]},
        {"id": "PROC-DATA-002", "kind": "DATA_MISSING", "severity": "not_checked", "text": "No medicine list on file. Blood thinners and diabetes medicines change the plan.", "applies_to": ["medicines"]},
    ]
    rows += [{"id": HOLD_IDS[c], "kind": "HOLD_DRUG", "severity": "stop or check",
              "text": HOLD_LABEL[c].capitalize() + " affects the procedure. Anticoagulants before a high or moderate bleeding procedure are a Stop, others a Check.", "applies_to": [c]}
             for c in HOLD]
    rows += [{"id": f"PROC-COND-{c[:4].upper()}", "kind": "CONDITION_RISK", "severity": "stop or check",
              "text": f"{COND_LABEL[c].capitalize()} raises the risk for the procedure. Review before going ahead.", "applies_to": [c]} for c in CONDITIONS]
    rows += [
        {"id": "PROC-LAB-001", "kind": "LAB_MISSING", "severity": "not_checked", "text": "The procedure needs a recent value for this test and none is on file.", "applies_to": sorted(LAB_LABEL)},
        {"id": "PROC-LAB-002", "kind": "LAB_MISSING", "severity": "not_checked", "text": "A machine read lab value is a draft and is not used until a clinician confirms it.", "applies_to": sorted(LAB_LABEL)},
        {"id": "PROC-LAB-003", "kind": "LAB_STALE", "severity": "not_checked", "text": f"Values older than {MAX_LAB_AGE_DAYS} days are not used. Repeat the test.", "applies_to": sorted(LAB_LABEL)},
        {"id": "PROC-LAB-004", "kind": "LAB_OUT_OF_RANGE", "severity": "stop or check", "text": "A confirmed value is out of range before the procedure. Severe values are a Stop.", "applies_to": sorted(LAB_LABEL)},
        {"id": "PROC-SITE-001", "kind": "SITE_UNCLEAR", "severity": "stop", "text": "A procedure with a side needs left, right or both on the plan.", "applies_to": ["laterality"]},
        {"id": "PROC-SITE-002", "kind": "SITE_UNCLEAR", "severity": "stop", "text": "The planned side differs from the side recorded unwell. Confirm with the patient.", "applies_to": ["laterality"]},
        {"id": "PROC-SITE-003", "kind": "PRIOR_SURGERY_SITE", "severity": "info", "text": "An earlier operation is recorded at the planned site. Scarring or an implant may be present.", "applies_to": ["laterality"]},
    ]
    return [{**r, **base} for r in rows]


def _proc_rule_ids(p: dict) -> list[str]:
    """The rule ids that can fire for this procedure, in the same id scheme the engine uses."""
    ids = ["PROC-DATA-001", "PROC-DATA-002"]
    if p["uses"]:
        ids.append("PROC-ALG-001")
    ids += [HOLD_IDS[c] for c in p["hold"]]
    ids += [f"PROC-COND-{c[:4].upper()}" for c in p["conditions"]]
    if p["labs"]:
        ids += ["PROC-LAB-001", "PROC-LAB-002", "PROC-LAB-003", "PROC-LAB-004"]
    if p["laterality"]:
        ids += ["PROC-SITE-001", "PROC-SITE-002"]
    ids.append("PROC-SITE-003")
    return sorted(set(ids))


@router.get("/safety-rules")
async def safety_rules(principal: Principal = Depends(admin_only())):
    """Read only view of the procedure catalogue and the rule ids. Nothing here is clinician reviewed, and every row says so."""
    procs = [{"id": p["id"], "name": p["name"], "category": p["category"], "uses": p["uses"], "hold": p["hold"], "conditions": p["conditions"],
              "labs": p["labs"], "laterality": p["laterality"], "bleeding": p["bleeding"], "rule_ids": _proc_rule_ids(p)} for p in PROCEDURES]
    return ok({"ruleset": RULESET, "procedures": procs, "rules": _rule_rows(), "labels": {"agents": AGENT_LABEL, "hold": HOLD_LABEL, "conditions": COND_LABEL, "labs": LAB_LABEL}})
