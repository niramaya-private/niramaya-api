"""The patient's own profile and sign up progress (spec 0025). The server decides what is missing and what comes next."""
from datetime import date

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.core.errors import ValidationError
from app.db import get_session, utcnow
from app.models import Patient, User
from app.patients.access import authorize

router = APIRouter(prefix="/api", tags=["patients"])

SEXES = ("female", "male", "other", "unspecified")
BLOOD = ("A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-")
AGE = (1, 120)
HEIGHT_CM = (50.0, 250.0)
WEIGHT_KG = (5.0, 400.0)
STEPS = ("health", "notifications", "complete")
AVATAR_GROUPS = {"female": "f", "male": "m"}


def _years_ago(years: int) -> date:
    t = date.today()
    try:
        return t.replace(year=t.year - years)
    except ValueError:  # 29 February
        return t.replace(year=t.year - years, day=28)


def age_of(dob: date | None) -> int | None:
    if dob is None:
        return None
    t = date.today()
    return t.year - dob.year - ((t.month, t.day) < (dob.month, dob.day))


def bmi_of(height_cm: float | None, weight_kg: float | None) -> dict | None:
    """WHO adult bands. Unknown when either figure is missing."""
    if not height_cm or not weight_kg:
        return None
    v = round(weight_kg / ((height_cm / 100) ** 2), 1)
    band = "underweight" if v < 18.5 else "healthy" if v < 25 else "overweight" if v < 30 else "obese"
    return {"value": v, "band": band}


def avatar_group_of(sex: str | None, age: int | None) -> str:
    """Which bundled illustration set suits the answers: sex letter (f, m, x) and age band (y, a, s)."""
    band = "a" if age is None else "y" if age < 25 else "s" if age >= 55 else "a"
    return f"{AVATAR_GROUPS.get(sex or '', 'x')}{band}"


def _next_step(p: Patient, user: User, complete: bool) -> str:
    if p.onboarding_done:
        return "done"
    age = age_of(p.date_of_birth)
    if not (user.name and age and p.sex):
        return "about"
    if not (p.height_cm and p.weight_kg):
        return "body"
    if not p.avatar_seed:
        return "avatar"
    if not p.health_prompted_at:
        return "health"
    if not p.notifications_prompted_at:
        return "notifications"
    return "finish"


def profile_dict(p: Patient, user: User) -> dict:
    age = age_of(p.date_of_birth)
    complete = bool(user.name and age and p.sex and p.height_cm and p.weight_kg)
    return {
        "id": p.id, "name": user.name, "age": age, "date_of_birth": p.date_of_birth, "sex": p.sex,
        "height_cm": p.height_cm, "weight_kg": p.weight_kg, "bmi": bmi_of(p.height_cm, p.weight_kg),
        "blood_group": p.blood_group, "avatar_seed": p.avatar_seed, "avatar_group": avatar_group_of(p.sex, age),
        "onboarding": {
            "profile_complete": complete, "health_prompted": p.health_prompted_at is not None,
            "notifications_prompted": p.notifications_prompted_at is not None,
            "completed": p.onboarding_done, "next_step": _next_step(p, user, complete),
        },
    }


class ProfilePatch(BaseModel):
    name: str | None = None
    age: int | None = None
    sex: str | None = None
    height_cm: float | None = None
    weight_kg: float | None = None
    blood_group: str | None = None
    avatar_seed: str | None = None


class OnboardingIn(BaseModel):
    step: str


def _bad(code: str, field: str, message: str) -> ValidationError:
    return ValidationError(code, message, {"field": field})


def _range(v: float, lo: float, hi: float, code: str, field: str, label: str, unit: str) -> float:
    if not lo <= v <= hi:
        raise _bad(code, field, f"{label} must be between {lo:g} and {hi:g} {unit}.")
    return round(float(v), 1)


def _apply(p: Patient, user: User, body: ProfilePatch) -> list[str]:
    f = body.model_dump(exclude_unset=True)
    if "name" in f:
        name = (f["name"] or "").strip()
        if not 1 <= len(name) <= 120:
            raise _bad("INVALID_NAME", "name", "Enter your name.")
        user.name = name
    if "age" in f:
        if f["age"] is None or not AGE[0] <= f["age"] <= AGE[1]:
            raise _bad("INVALID_AGE", "age", f"Age must be between {AGE[0]} and {AGE[1]}.")
        p.date_of_birth = _years_ago(f["age"])
    if "sex" in f:
        if f["sex"] not in SEXES:
            raise _bad("INVALID_SEX", "sex", f"Choose one of {', '.join(SEXES)}.")
        p.sex = f["sex"]
    if "height_cm" in f:
        p.height_cm = None if f["height_cm"] is None else _range(
            f["height_cm"], *HEIGHT_CM, "INVALID_HEIGHT", "height_cm", "Height", "cm")
    if "weight_kg" in f:
        p.weight_kg = None if f["weight_kg"] is None else _range(
            f["weight_kg"], *WEIGHT_KG, "INVALID_WEIGHT", "weight_kg", "Weight", "kg")
    if "blood_group" in f:
        if f["blood_group"] is not None and f["blood_group"] not in BLOOD:
            raise _bad("INVALID_BLOOD_GROUP", "blood_group", f"Choose one of {', '.join(BLOOD)}.")
        p.blood_group = f["blood_group"]
    if "avatar_seed" in f:
        v = f["avatar_seed"]
        if v is not None and not (1 <= len(v) <= 24 and v.replace("-", "").replace("_", "").isalnum()):
            raise _bad("INVALID_AVATAR", "avatar_seed", "That picture choice is not valid.")
        p.avatar_seed = v
    return sorted(f)


@router.get("/patients/me/profile")
async def get_profile(principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "read", "profile")
    add_audit(session, "patient.read.profile", "allow", actor_user_id=principal.user_id, actor_role=principal.role,
              resource_type="profile", patient_id=p.id, ip=principal.ip)
    user = await session.get(User, p.user_id)
    await session.commit()
    return ok(profile_dict(p, user))


@router.patch("/patients/me/profile")
async def patch_profile(body: ProfilePatch, principal: Principal = Depends(current_principal),
                        session: AsyncSession = Depends(get_session)):
    p = await authorize(session, principal, "me", "write", "profile")  # stages the write audit row
    user = await session.get(User, p.user_id)
    try:
        changed = _apply(p, user, body)
    except ValidationError as exc:
        await session.rollback()
        raise exc
    add_audit(session, "patient.profile.fields", "allow", actor_user_id=principal.user_id,
              actor_role=principal.role, resource_type="profile", patient_id=p.id, ip=principal.ip,
              details={"fields": changed})
    await session.commit()
    return ok(profile_dict(p, user))


@router.post("/patients/me/onboarding")
async def onboarding_step(body: OnboardingIn, principal: Principal = Depends(current_principal),
                          session: AsyncSession = Depends(get_session)):
    """Record that the patient has seen the Health or notifications step (even if they chose Not now), or finish."""
    if body.step not in STEPS:
        raise _bad("INVALID_STEP", "step", f"Step must be one of {', '.join(STEPS)}.")
    p = await authorize(session, principal, "me", "write", "onboarding")
    user = await session.get(User, p.user_id)
    now = utcnow()
    if body.step == "health":
        p.health_prompted_at = now
    elif body.step == "notifications":
        p.notifications_prompted_at = now
    else:
        if not profile_dict(p, user)["onboarding"]["profile_complete"]:
            await session.rollback()
            raise _bad("PROFILE_INCOMPLETE", "step", "Finish your details before continuing.")
        p.onboarding_done = True
    await session.commit()
    return ok(profile_dict(p, user))
