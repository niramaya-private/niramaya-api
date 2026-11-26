import uuid
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import actions, chat
from app.agents.toolkit import CHAT_LIMIT, REGISTRY, Ctx, rate
from app.audit.service import add_audit
from app.config import LANGUAGES
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import NotFound, ValidationError
from app.db import get_session
from app.models import AgentConversation

router = APIRouter(prefix="/api/agent", tags=["agent"])
both = require_role("patient", "doctor")
doctor = require_role("doctor")


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=20000)  # long answers come back as history; they are clipped when used


class ChatIn(BaseModel):
    message: str = Field(min_length=2, max_length=500)
    language: str | None = None
    history: list[Turn] = Field(default=[], max_length=10)
    conversation_id: str | None = Field(default=None, max_length=40)
    patient_id: str | None = Field(default=None, max_length=40, description="Doctor only: the chart that is open. Access is still checked.")
    consult_id: str | None = Field(default=None, max_length=40, description="Doctor only: the consult that is open.")

    @field_validator("message")
    @classmethod
    def _m(cls, v):
        v = v.strip()
        if len(v) < 2:
            raise ValueError("write a question")
        return v

    @field_validator("language")
    @classmethod
    def _l(cls, v):
        if v is not None and v not in LANGUAGES:
            raise ValueError(f"must be one of {', '.join(LANGUAGES)}")
        return v


@router.post("/chat")
async def chat_turn(body: ChatIn, principal: Principal = Depends(both), session: AsyncSession = Depends(get_session)):
    rate(principal.user_id, "chat", CHAT_LIMIT)
    ctx = Ctx(session, principal)
    lang = (body.language or principal.user.preferred_language or "en") if principal.role == "patient" else "en"
    ctx.language = lang
    hist = [{"role": h.role, "content": h.content[:1000]} for h in body.history]
    out = await chat.turn(session, ctx, body.message, lang, hist, body.patient_id if principal.role == "doctor" else None, body.consult_id if principal.role == "doctor" else None)
    conv = await chat.save(session, ctx, body.conversation_id, body.message, out)
    add_audit(session, "agent.chat", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="agent_conversation", resource_id=str(conv.id), ip=principal.ip,
              details={"agent_assisted": True, "state": out["state"], "tools": [c["tool"] for c in out["tool_calls"]], "chars": len(body.message)})  # never the message text
    await session.commit()
    return ok({**out, "conversation_id": str(conv.id)})


@router.get("/tools")
async def list_tools(principal: Principal = Depends(both)):
    return ok([t.schema() for t in REGISTRY.values() if t.role == principal.role])


class ToolIn(BaseModel):
    input: dict = Field(default={})


@router.post("/tools/{name}")
async def call_tool(name: str, body: ToolIn, principal: Principal = Depends(require_role("patient", "doctor", "admin", "frontdesk")), session: AsyncSession = Depends(get_session)):
    """Run one tool directly. The role check is the same one the chat uses, so a patient cannot call a doctor tool."""
    ctx = Ctx(session, principal)
    res = await chat.run_tool(ctx, name, body.input)
    await session.commit()
    return ok({"tool": name, "facts": [{"text": f.text, "source": f.source} for f in res.facts], "notes": res.notes, "confirm": res.card})


@router.post("/confirm/{action_id}")
async def confirm(action_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    return ok(await actions.confirm(session, principal, action_id))


@router.post("/undo/{action_id}")
async def undo(action_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    return ok(await actions.undo(session, principal, action_id))


def _conv(c: AgentConversation, full: bool) -> dict:
    d = {"id": c.id, "role": c.role, "created_at": c.created_at, "updated_at": c.updated_at, "message_count": len(c.messages),
         "preview": next((m["content"] for m in c.messages if m["role"] == "user"), "")[:80]}
    return {**d, "messages": c.messages} if full else d


@router.get("/conversations")
async def conversations(principal: Principal = Depends(both), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(AgentConversation).where(AgentConversation.user_id == principal.user_id).order_by(AgentConversation.updated_at.desc()).limit(30))).all()
    add_audit(session, "agent.conversations.read", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="agent_conversation", ip=principal.ip, details={"count": len(rows)})
    await session.commit()
    return ok([_conv(c, True) for c in rows])


@router.delete("/conversations/{conv_id}")
async def delete_conversation(conv_id: str, principal: Principal = Depends(both), session: AsyncSession = Depends(get_session)):
    try:
        cid = uuid.UUID(conv_id)
    except ValueError:
        raise ValidationError("INVALID_ID", "That id is not valid.")
    c = await session.get(AgentConversation, cid)
    if c is None or c.user_id != principal.user_id:
        raise NotFound("CONVERSATION_NOT_FOUND", "No such conversation.")
    await session.delete(c)
    add_audit(session, "agent.conversation.delete", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="agent_conversation", resource_id=str(cid), ip=principal.ip)
    await session.commit()
    return ok({"deleted": True})
