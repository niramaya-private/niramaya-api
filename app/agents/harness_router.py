"""POST /api/agent/run: the harness as a server sent event stream. Events: step, answer, done (or error). Doctors and patients; a patient gets the patient harness (own record only)."""
import json
import logging

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import chat, harness, patient_harness
from app.agents.chat_router import Turn
from app.agents.toolkit import CHAT_LIMIT, Ctx, rate
from app.audit.service import add_audit
from app.core.deps import Principal, require_role
from app.core.errors import AppError
from app.db import SessionLocal, get_session

router = APIRouter(prefix="/api/agent", tags=["agent"])
log = logging.getLogger("niramaya.harness")


class RunIn(BaseModel):
    message: str = Field(min_length=2, max_length=500)
    patient_id: str | None = Field(default=None, max_length=40)
    consult_id: str | None = Field(default=None, max_length=40)
    web: bool = False
    voice: bool = False  # set by /run/voice: the answer also carries `spoken`, translated into the doctor's language
    language: str | None = Field(default=None, max_length=5)
    history: list[Turn] = Field(default=[], max_length=10)
    conversation_id: str | None = Field(default=None, max_length=40)

    @field_validator("message")
    @classmethod
    def _m(cls, v):
        v = v.strip()
        if len(v) < 2:
            raise ValueError("write a question")
        return v


def _sse(ev: dict) -> str:
    return f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"


@router.post("/run")
async def run(body: RunIn, principal: Principal = Depends(require_role("doctor", "patient")), session: AsyncSession = Depends(get_session)):
    rate(principal.user_id, "chat", CHAT_LIMIT)
    hist = [{"role": h.role, "content": h.content[:1000]} for h in body.history]

    async def gen():
        async with SessionLocal() as s:  # the request session is closed once the response starts, so the stream owns its own
            ctx = Ctx(s, principal)
            answer = None
            try:
                async for ev in (patient_harness.run(ctx, body, hist) if principal.role == "patient" else harness.run(ctx, body, hist)):
                    if ev["type"] == "answer":
                        answer = ev
                    yield _sse(ev)
                if answer is not None:
                    conv = await chat.save(s, ctx, body.conversation_id, body.message, {"answer": answer["answer"], "state": answer["state"], "sources": answer["sources"]})
                    add_audit(s, "agent.run", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="agent_conversation", resource_id=str(conv.id), ip=principal.ip,
                              details={"agent_assisted": True, "state": answer["state"], "provider": answer["provider"], "tools": [c["tool"] for c in answer["tool_calls"]], "chars": len(body.message)})
                    await s.commit()
                    yield _sse({"type": "saved", "conversation_id": str(conv.id)})
            except AppError as exc:
                await s.rollback()
                yield _sse({"type": "error", "code": exc.code, "message": exc.message})
            except Exception:
                log.exception("agent run failed")
                await s.rollback()
                yield _sse({"type": "error", "code": "INTERNAL_ERROR", "message": "The assistant could not finish. Try again."})
            yield _sse({"type": "done"})
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
