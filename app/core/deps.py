import uuid
from dataclasses import dataclass

import jwt
from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.errors import Forbidden, Unauthorized
from app.db import get_session
from app.models import User


@dataclass
class Principal:
    user_id: uuid.UUID
    role: str
    user: User
    ip: str | None


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def current_principal(request: Request, session: AsyncSession = Depends(get_session)) -> Principal:
    header = request.headers.get("authorization")
    if not header:
        raise Unauthorized("AUTH_REQUIRED", "Sign in to continue.")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise Unauthorized("TOKEN_INVALID", "The Authorization header must be 'Bearer <token>'.")
    try:
        claims = jwt.decode(token.strip(), get_settings().jwt_secret, algorithms=["HS256"],
                            options={"require": ["exp", "sub", "typ"]})
    except jwt.ExpiredSignatureError:
        raise Unauthorized("TOKEN_EXPIRED", "Your session expired. Refresh it or sign in again.")
    except jwt.PyJWTError:
        raise Unauthorized("TOKEN_INVALID", "That token is not valid.")
    if claims.get("typ") != "access":
        raise Unauthorized("TOKEN_INVALID", "That token is not valid.")
    try:
        uid = uuid.UUID(claims["sub"])
    except (ValueError, TypeError):
        raise Unauthorized("TOKEN_INVALID", "That token is not valid.")
    user = await session.get(User, uid)
    if user is None:
        raise Unauthorized("TOKEN_INVALID", "That token is not valid.")
    if user.disabled:
        raise Forbidden("ACCOUNT_DISABLED", "This account is disabled.")
    return Principal(user_id=user.id, role=user.role, user=user, ip=client_ip(request))


def require_role(*roles: str):
    async def dep(principal: Principal = Depends(current_principal)) -> Principal:
        if principal.role not in roles:
            raise Forbidden("FORBIDDEN", "You do not have access to this.",
                            {"required_roles": list(roles)})
        return principal
    return dep
