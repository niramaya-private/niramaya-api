from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.service import user_dict
from app.config import LANGUAGES
from app.core.deps import Principal, current_principal
from app.core.envelope import ok
from app.db import get_session

router = APIRouter(prefix="/api", tags=["me"])


class ProfilePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    preferred_language: str | None = None

    @field_validator("name")
    @classmethod
    def _strip(cls, v):
        v = v.strip() if v else v
        if v is not None and not v:
            raise ValueError("name cannot be blank")
        return v

    @field_validator("preferred_language")
    @classmethod
    def _lang(cls, v):
        if v is not None and v not in LANGUAGES:
            raise ValueError(f"must be one of {', '.join(LANGUAGES)}")
        return v


@router.get("/me")
async def get_me(principal: Principal = Depends(current_principal)):
    return ok(user_dict(principal.user))


@router.patch("/me")
async def patch_me(body: ProfilePatch, principal: Principal = Depends(current_principal),
                   session: AsyncSession = Depends(get_session)):
    fields = body.model_dump(exclude_unset=True)
    user = principal.user
    for k, v in fields.items():
        if v is not None:
            setattr(user, k, v)
    session.add(user)
    await session.commit()
    return ok(user_dict(user))
