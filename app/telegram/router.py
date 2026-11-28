"""Routes for the Telegram bot (service key) and for a patient managing their own link (patient token)."""
import hmac
from datetime import datetime

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.config import LANGUAGES, get_settings
from app.core.deps import Principal, client_ip, require_role
from app.core.envelope import ok
from app.core.errors import AppError, NotFound, Unauthorized
from app.db import get_session
from app.rag import guard
from app.telegram import outbox, service
from app.telegram.models import TelegramLink

patient_only = require_role("patient")


async def bot_key(x_bot_key: str | None = Header(default=None)) -> None:
    configured = get_settings().bot_api_key
    if not configured:
        raise AppError("BOT_DISABLED", "The Telegram bot is not set up on this server.", status=503)
    if not x_bot_key or not hmac.compare_digest(x_bot_key, configured):
        raise Unauthorized("BOT_KEY_INVALID", "The bot key is not valid.")


bot = APIRouter(prefix="/api/bot", tags=["telegram-bot"], dependencies=[Depends(bot_key)])
me = APIRouter(prefix="/api/me/telegram", tags=["telegram"])


class Chat(BaseModel):
    chat_id: int


class CodeIn(Chat):
    code: str = Field(min_length=4, max_length=12)


class OtpIn(Chat):
    identifier: str = Field(min_length=3, max_length=160)
    code: str = Field(min_length=4, max_length=12)


class SettingsIn(BaseModel):
    reminders_on: bool | None = None
    voice_reply: bool | None = None
    quiet_start: str | None = None
    quiet_end: str | None = None


class BotSettingsIn(SettingsIn, Chat):
    pass


class ClaimIn(BaseModel):
    limit: int = Field(default=40, ge=1, le=100)


class AckIn(BaseModel):
    result: str = Field(pattern="^(sent|failed|blocked)$")


class SnoozeIn(Chat):
    medication_id: str
    scheduled_at: datetime
    minutes: int = Field(default=10)


class TriageIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    language: str = "en"


def _apply(link: TelegramLink, body: SettingsIn) -> None:
    for k, v in body.model_dump(exclude_none=True, exclude={"chat_id"}).items():
        setattr(link, k, service.valid_hhmm(v) if k.startswith("quiet_") else v)


@bot.post("/session")
async def session_for_chat(body: Chat, request: Request, session: AsyncSession = Depends(get_session)):
    link = await service.active_link(session, body.chat_id)
    return ok(await service.mint_session(session, link, client_ip(request)))


@bot.post("/link/code")
async def link_code(body: CodeIn, request: Request, session: AsyncSession = Depends(get_session)):
    link, user = await service.link_with_code(session, body.chat_id, body.code, client_ip(request))
    return ok({"linked": True, "name": user.name, "language": user.preferred_language, "link": service.link_dict(link)})


@bot.post("/link/otp")
async def link_otp(body: OtpIn, request: Request, session: AsyncSession = Depends(get_session)):
    link, user = await service.link_with_otp(session, body.chat_id, body.identifier, body.code, client_ip(request))
    return ok({"linked": True, "name": user.name, "language": user.preferred_language, "link": service.link_dict(link)})


@bot.post("/unlink")
async def unlink(body: Chat, request: Request, session: AsyncSession = Depends(get_session)):
    link = await session.scalar(select(TelegramLink).where(TelegramLink.chat_id == body.chat_id, TelegramLink.status == "active"))
    if link is not None:  # idempotent: unlinking an unlinked chat is fine
        service.revoke(session, link, "user", ip=client_ip(request))
        await session.commit()
    return ok({"unlinked": True})


@bot.post("/settings")
async def bot_settings(body: BotSettingsIn, session: AsyncSession = Depends(get_session)):
    link = await service.active_link(session, body.chat_id)
    _apply(link, body)
    await session.commit()
    return ok(service.link_dict(link))


@bot.post("/outbox/claim")
async def claim(body: ClaimIn, session: AsyncSession = Depends(get_session)):
    return ok(await outbox.claim(session, body.limit))


@bot.post("/outbox/{send_id}/ack")
async def ack(send_id: str, body: AckIn, session: AsyncSession = Depends(get_session)):
    return ok(await outbox.ack(session, send_id, body.result))


@bot.post("/snooze")
async def snooze(body: SnoozeIn, session: AsyncSession = Depends(get_session)):
    link = await service.active_link(session, body.chat_id)
    return ok(await outbox.snooze(session, link, body.medication_id, body.scheduled_at, body.minutes))


@bot.post("/triage")
async def triage(body: TriageIn):
    """For a chat that is not linked yet: no record is read. Only the fixed emergency rules run, so the wording matches the assistant."""
    lang = body.language if body.language in LANGUAGES else "en"
    if guard.is_emergency(body.text):
        return ok({"emergency": True, "message": guard.msg(lang, "emergency")})
    return ok({"emergency": False, "message": None})


# ---- the patient manages their own link (the app or web shows the code) ----
async def _mine(session: AsyncSession, principal: Principal) -> TelegramLink | None:
    return await session.scalar(select(TelegramLink).where(TelegramLink.user_id == principal.user_id, TelegramLink.status == "active"))


@me.post("/link-code")
async def my_link_code(request: Request, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    return ok(await service.new_link_code(session, principal.user, client_ip(request)))


@me.get("")
async def my_link(principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    link = await _mine(session, principal)
    return ok({"linked": link is not None, "link": service.link_dict(link) if link else None})


@me.patch("")
async def my_link_settings(body: SettingsIn, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    link = await _mine(session, principal)
    if link is None:
        raise NotFound("TELEGRAM_NOT_LINKED", "No Telegram chat is linked to your account.")
    _apply(link, body)
    await session.commit()
    return ok(service.link_dict(link))


@me.delete("")
async def my_unlink(request: Request, principal: Principal = Depends(patient_only), session: AsyncSession = Depends(get_session)):
    link = await _mine(session, principal)
    if link is not None:
        service.revoke(session, link, "app", principal.user, client_ip(request))
        await session.commit()
    return ok({"unlinked": True})
