from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import service
from app.auth.schemas import OtpRequestIn, OtpVerifyIn, RefreshIn
from app.config import get_settings
from app.core.deps import Principal, client_ip, current_principal
from app.core.envelope import ok
from app.db import get_session

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/otp/request")
async def otp_request(body: OtpRequestIn, request: Request, session: AsyncSession = Depends(get_session)):
    result = await service.request_otp(session, body.identifier, client_ip(request))
    if not get_settings().otp_return_code:
        result.pop("dev_code", None)
    return ok(result)


@router.post("/otp/verify")
async def otp_verify(body: OtpVerifyIn, request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await service.verify_otp(session, body.identifier, body.code, client_ip(request)))


@router.post("/refresh")
async def refresh(body: RefreshIn, request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await service.refresh(session, body.refresh_token, client_ip(request)))


@router.post("/logout")
async def logout(body: RefreshIn, request: Request, session: AsyncSession = Depends(get_session)):
    await service.logout(session, body.refresh_token, client_ip(request))
    return ok({"logged_out": True})


@router.post("/logout-all")
async def logout_all(principal: Principal = Depends(current_principal),
                     session: AsyncSession = Depends(get_session)):
    n = await service.logout_all(session, principal.user, principal.ip)
    return ok({"sessions_ended": n})
