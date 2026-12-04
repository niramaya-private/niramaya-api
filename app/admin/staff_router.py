"""Staff accounts, departments, doctor schedules and leave."""
import uuid
from datetime import date, datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import service
from app.audit.service import add_audit
from app.auth.identifiers import normalize_identifier
from app.clinical.common import parse_id
from app.config import LANGUAGES
from app.core.deps import Principal, admin_only
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import get_session, utcnow
from app.models import Appointment, Department, DoctorLeave, DoctorSchedule, RefreshToken, StaffProfile, User

router = APIRouter(prefix="/api/admin", tags=["admin-staff"])
STAFF_ROLES = ("doctor", "frontdesk", "admin")


class ProfileIn(BaseModel):
    registration_no: str | None = Field(default=None, max_length=40)
    specialty: str | None = Field(default=None, max_length=80)
    department_id: str | None = None
    languages: list[str] = Field(default=[], max_length=10)
    phone: str | None = Field(default=None, max_length=30)

    @field_validator("languages")
    @classmethod
    def _l(cls, v):
        bad = [x for x in v if x not in LANGUAGES]
        if bad:
            raise ValueError(f"unknown language {bad[0]}")
        return v


class StaffIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=160)
    name: str = Field(min_length=2, max_length=120)
    role: str
    preferred_language: str = "en"
    profile: ProfileIn = ProfileIn()

    @field_validator("role")
    @classmethod
    def _r(cls, v):
        if v not in STAFF_ROLES:
            raise ValueError(f"role must be one of {', '.join(STAFF_ROLES)}")
        return v

    @field_validator("preferred_language")
    @classmethod
    def _p(cls, v):
        if v not in LANGUAGES:
            raise ValueError("unsupported language")
        return v


class StaffPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    preferred_language: str | None = None
    profile: ProfileIn | None = None


async def _dept(session: AsyncSession, raw: str | None) -> uuid.UUID | None:
    if not raw:
        return None
    d = await session.get(Department, parse_id(raw))
    if d is None:
        raise ValidationError("DEPARTMENT_NOT_FOUND", "That department does not exist.")
    return d.id


def staff_dict(u: User, p: StaffProfile | None, dept: str | None = None) -> dict:
    return {"id": u.id, "identifier": u.identifier, "name": u.name, "role": u.role, "disabled": u.disabled,
            "preferred_language": u.preferred_language, "created_at": u.created_at, "mfa_enrolled": bool(u.totp_secret_enc),
            "profile": {"registration_no": p.registration_no if p else None, "specialty": p.specialty if p else None,
                        "department_id": p.department_id if p else None, "department": dept,
                        "languages": (p.languages if p else None) or [], "phone": p.phone if p else None}}


async def _user(session: AsyncSession, raw: str, lock: bool = False) -> User:
    u = await session.get(User, parse_id(raw), with_for_update=lock)
    if u is None or u.role not in STAFF_ROLES:
        raise NotFound("STAFF_NOT_FOUND", "No such staff member.")
    return u


async def _active_admins(session: AsyncSession) -> int:
    return await session.scalar(select(func.count()).select_from(User).where(User.role == "admin", User.disabled.is_(False))) or 0


@router.get("/staff")
async def list_staff(q: str | None = Query(None, max_length=80), role: str | None = None, status: str | None = Query(None, pattern="^(active|disabled)$"),
                     limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0), principal: Principal = Depends(admin_only()),
                     session: AsyncSession = Depends(get_session)):
    stmt = select(User, StaffProfile, Department.name).outerjoin(StaffProfile, StaffProfile.user_id == User.id) \
        .outerjoin(Department, Department.id == StaffProfile.department_id).where(User.role.in_(STAFF_ROLES))
    if role in STAFF_ROLES:
        stmt = stmt.where(User.role == role)
    if status:
        stmt = stmt.where(User.disabled.is_(status == "disabled"))
    if q:
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(func.lower(func.coalesce(User.name, "")).like(like) | func.lower(User.identifier).like(like))
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = (await session.execute(stmt.order_by(User.role, User.name).limit(limit).offset(offset))).all()
    return ok([staff_dict(u, p, d) for u, p, d in rows], {"total": total, "limit": limit, "offset": offset})


@router.post("/staff", status_code=201)
async def create_staff(body: StaffIn, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    kind, ident = normalize_identifier(body.identifier)
    if await session.scalar(select(User.id).where(User.identifier == ident)):
        raise Conflict("STAFF_EXISTS", "Someone already uses that email or phone number.")
    if body.role == "doctor" and not (body.profile.registration_no or "").strip():
        raise ValidationError("REGISTRATION_REQUIRED", "A doctor needs a medical council registration number.")
    dept = await _dept(session, body.profile.department_id)
    if body.role == "admin":  # four eyes: a second admin must approve new admin rights
        a = await service.request_approval(session, "staff.grant_admin", {"identifier": ident, "kind": kind, "name": body.name, "language": body.preferred_language},
                                           f"Make {body.name} ({ident}) an admin", principal.user)
        await session.commit()
        return ok({"approval": {"id": a.id, "status": a.status, "summary": a.summary}}, {"needs_approval": True})
    u = User(identifier=ident, kind=kind, role=body.role, name=body.name.strip(), preferred_language=body.preferred_language)
    session.add(u)
    await session.flush()
    session.add(StaffProfile(user_id=u.id, registration_no=(body.profile.registration_no or None), specialty=body.profile.specialty,
                             department_id=dept, languages=body.profile.languages, phone=body.profile.phone))
    add_audit(session, "staff.create", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="user", resource_id=str(u.id),
              details={"role": u.role})
    await session.commit()
    p = await session.get(StaffProfile, u.id)
    return ok(staff_dict(u, p))


@router.get("/staff/{staff_id}")
async def get_staff(staff_id: str, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    u = await _user(session, staff_id)
    p = await session.get(StaffProfile, u.id)
    dept = await session.scalar(select(Department.name).where(Department.id == p.department_id)) if p and p.department_id else None
    upcoming = await session.scalar(select(func.count()).select_from(Appointment).where(
        Appointment.doctor_user_id == u.id, Appointment.status == "booked", Appointment.starts_at > utcnow())) if u.role == "doctor" else None
    return ok({**staff_dict(u, p, dept), "upcoming_appointments": upcoming})


@router.patch("/staff/{staff_id}")
async def edit_staff(staff_id: str, body: StaffPatch, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    u = await _user(session, staff_id, lock=True)
    changed = []
    if body.name is not None:
        u.name = body.name.strip(); changed.append("name")
    if body.preferred_language is not None:
        if body.preferred_language not in LANGUAGES:
            raise ValidationError("VALIDATION_ERROR", "Unsupported language.")
        u.preferred_language = body.preferred_language; changed.append("language")
    if body.profile is not None:
        p = await session.get(StaffProfile, u.id) or StaffProfile(user_id=u.id)
        session.add(p)
        if u.role == "doctor" and not (body.profile.registration_no or p.registration_no or "").strip():
            raise ValidationError("REGISTRATION_REQUIRED", "A doctor needs a medical council registration number.")
        p.registration_no = body.profile.registration_no or p.registration_no
        p.specialty, p.languages, p.phone = body.profile.specialty, body.profile.languages, body.profile.phone
        p.department_id = await _dept(session, body.profile.department_id)
        p.updated_at = utcnow(); changed.append("profile")
    add_audit(session, "staff.update", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="user", resource_id=str(u.id), details={"fields": changed})
    await session.commit()
    return ok(staff_dict(u, await session.get(StaffProfile, u.id)))


@router.post("/staff/{staff_id}/deactivate")
async def deactivate(staff_id: str, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    u = await _user(session, staff_id, lock=True)
    if u.id == principal.user_id:
        raise Conflict("CANNOT_DEACTIVATE_SELF", "You cannot deactivate your own account.")
    if u.disabled:
        raise Conflict("ALREADY_DISABLED", "This account is already deactivated.")
    if u.role == "admin":
        if await _active_admins(session) <= 2:
            raise Conflict("LAST_ADMINS", "Keep at least two active admins, so every risky action can still be approved.")
        a = await service.request_approval(session, "staff.deactivate_admin", {"user_id": str(u.id)}, f"Deactivate admin {u.name or u.identifier}", principal.user)
        await session.commit()
        return ok({"approval": {"id": a.id, "status": a.status, "summary": a.summary}}, {"needs_approval": True})
    u.disabled = True
    await session.execute(update(RefreshToken).where(RefreshToken.user_id == u.id, RefreshToken.revoked_at.is_(None)).values(revoked_at=utcnow()))
    add_audit(session, "staff.deactivate", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="user", resource_id=str(u.id))
    await session.commit()
    return ok(staff_dict(u, await session.get(StaffProfile, u.id)))


@router.post("/staff/{staff_id}/reactivate")
async def reactivate(staff_id: str, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    u = await _user(session, staff_id, lock=True)
    if not u.disabled:
        raise Conflict("ALREADY_ACTIVE", "This account is already active.")
    u.disabled = False
    add_audit(session, "staff.reactivate", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="user", resource_id=str(u.id))
    await session.commit()
    return ok(staff_dict(u, await session.get(StaffProfile, u.id)))


@router.post("/staff/{staff_id}/sign-out-everywhere")
async def sign_out_everywhere(staff_id: str, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    u = await _user(session, staff_id)
    res = await session.execute(update(RefreshToken).where(RefreshToken.user_id == u.id, RefreshToken.revoked_at.is_(None)).values(revoked_at=utcnow()))
    add_audit(session, "staff.sign_out_everywhere", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="user", resource_id=str(u.id))
    await session.commit()
    return ok({"sessions_ended": res.rowcount or 0})


@router.post("/staff/{staff_id}/reset-mfa", status_code=202)
async def reset_mfa(staff_id: str, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    u = await _user(session, staff_id)
    if u.role != "admin":
        raise Conflict("NOT_AN_ADMIN", "Only admins use an authenticator app.")
    a = await service.request_approval(session, "staff.reset_mfa", {"user_id": str(u.id)}, f"Reset the authenticator app of {u.name or u.identifier}", principal.user)
    await session.commit()
    return ok({"approval": {"id": a.id, "status": a.status, "summary": a.summary}}, {"needs_approval": True})


# ---------- departments ----------
class DeptIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    active: bool = True


@router.get("/departments")
async def list_departments(principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(Department, func.count(StaffProfile.user_id)).outerjoin(StaffProfile, StaffProfile.department_id == Department.id)
                                  .group_by(Department.id).order_by(Department.name))).all()
    return ok([{"id": d.id, "name": d.name, "active": d.active, "staff": n} for d, n in rows])


@router.post("/departments", status_code=201)
async def add_department(body: DeptIn, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    if await session.scalar(select(Department.id).where(func.lower(Department.name) == body.name.strip().lower())):
        raise Conflict("DEPARTMENT_EXISTS", "That department already exists.")
    d = Department(name=body.name.strip(), active=body.active)
    session.add(d)
    add_audit(session, "department.create", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="department", details={"name": d.name})
    await session.commit()
    return ok({"id": d.id, "name": d.name, "active": d.active, "staff": 0})


@router.patch("/departments/{dept_id}")
async def edit_department(dept_id: str, body: DeptIn, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    d = await session.get(Department, parse_id(dept_id))
    if d is None:
        raise NotFound("DEPARTMENT_NOT_FOUND", "That department does not exist.")
    clash = await session.scalar(select(Department.id).where(func.lower(Department.name) == body.name.strip().lower(), Department.id != d.id))
    if clash:
        raise Conflict("DEPARTMENT_EXISTS", "That department already exists.")
    d.name, d.active = body.name.strip(), body.active
    add_audit(session, "department.update", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="department", resource_id=str(d.id))
    await session.commit()
    return ok({"id": d.id, "name": d.name, "active": d.active})


# ---------- schedules and leave ----------
class Window(BaseModel):
    weekday: int = Field(ge=0, le=6)
    start_time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end_time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    slot_minutes: int = 15

    @field_validator("slot_minutes")
    @classmethod
    def _m(cls, v):
        if v not in (5, 10, 15, 20, 30):
            raise ValueError("slot_minutes must be 5, 10, 15, 20 or 30")
        return v


class ScheduleIn(BaseModel):
    windows: list[Window] = Field(max_length=30)


class LeaveIn(BaseModel):
    starts_on: date
    ends_on: date
    reason: str | None = Field(default=None, max_length=120)


async def _doctor(session: AsyncSession, raw: str) -> User:
    u = await _user(session, raw)
    if u.role != "doctor":
        raise Conflict("NOT_A_DOCTOR", "Only doctors have a schedule.")
    return u


@router.get("/staff/{staff_id}/schedule")
async def get_schedule(staff_id: str, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    d = await _doctor(session, staff_id)
    rows = (await session.scalars(select(DoctorSchedule).where(DoctorSchedule.doctor_user_id == d.id).order_by(DoctorSchedule.weekday, DoctorSchedule.start_time))).all()
    leaves = (await session.scalars(select(DoctorLeave).where(DoctorLeave.doctor_user_id == d.id, DoctorLeave.ends_on >= date.today()).order_by(DoctorLeave.starts_on))).all()
    return ok({"windows": [{"weekday": r.weekday, "start_time": r.start_time, "end_time": r.end_time, "slot_minutes": r.slot_minutes} for r in rows],
               "uses_clinic_hours": not rows, "leaves": [{"id": l.id, "starts_on": l.starts_on, "ends_on": l.ends_on, "reason": l.reason} for l in leaves]})


@router.put("/staff/{staff_id}/schedule")
async def put_schedule(staff_id: str, body: ScheduleIn, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    d = await _doctor(session, staff_id)
    by_day: dict[int, list[Window]] = {}
    for w in body.windows:
        if w.start_time >= w.end_time:
            raise ValidationError("SCHEDULE_INVALID", f"A window must end after it starts ({w.start_time} to {w.end_time}).")
        by_day.setdefault(w.weekday, []).append(w)
    for day, ws in by_day.items():
        ws.sort(key=lambda w: w.start_time)
        for a, b in zip(ws, ws[1:]):
            if b.start_time < a.end_time:
                raise ValidationError("SCHEDULE_OVERLAP", f"Two windows overlap on weekday {day}.")
    booked = await session.scalar(select(func.count()).select_from(Appointment).where(Appointment.doctor_user_id == d.id, Appointment.status == "booked", Appointment.starts_at > utcnow()))
    old = (await session.scalars(select(DoctorSchedule).where(DoctorSchedule.doctor_user_id == d.id))).all()
    for r in old:
        await session.delete(r)
    for w in body.windows:
        session.add(DoctorSchedule(doctor_user_id=d.id, weekday=w.weekday, start_time=w.start_time, end_time=w.end_time, slot_minutes=w.slot_minutes))
    add_audit(session, "schedule.update", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="user", resource_id=str(d.id), details={"windows": len(body.windows)})
    await session.commit()
    return ok({"windows": len(body.windows)}, {"existing_bookings_kept": booked or 0})


@router.post("/staff/{staff_id}/leaves", status_code=201)
async def add_leave(staff_id: str, body: LeaveIn, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    d = await _doctor(session, staff_id)
    if body.ends_on < body.starts_on:
        raise ValidationError("LEAVE_INVALID", "The leave cannot end before it starts.")
    start = datetime.combine(body.starts_on, datetime.min.time(), tzinfo=service.TZ)
    end = datetime.combine(body.ends_on, datetime.max.time(), tzinfo=service.TZ)
    clash = await session.scalar(select(func.count()).select_from(Appointment).where(Appointment.doctor_user_id == d.id, Appointment.status == "booked",
                                                                                      Appointment.starts_at >= start, Appointment.starts_at <= end))
    l = DoctorLeave(doctor_user_id=d.id, starts_on=body.starts_on, ends_on=body.ends_on, reason=body.reason)
    session.add(l)
    add_audit(session, "leave.create", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="user", resource_id=str(d.id))
    await session.commit()
    return ok({"id": l.id, "starts_on": l.starts_on, "ends_on": l.ends_on}, {"bookings_in_range": clash or 0})


@router.delete("/staff/{staff_id}/leaves/{leave_id}")
async def delete_leave(staff_id: str, leave_id: str, principal: Principal = Depends(admin_only()), session: AsyncSession = Depends(get_session)):
    d = await _doctor(session, staff_id)
    l = await session.get(DoctorLeave, parse_id(leave_id))
    if l is None or l.doctor_user_id != d.id:
        raise NotFound("LEAVE_NOT_FOUND", "No such leave.")
    await session.delete(l)
    add_audit(session, "leave.delete", "allow", actor_user_id=principal.user_id, actor_role="admin", resource_type="user", resource_id=str(d.id))
    await session.commit()
    return ok({"deleted": True})
