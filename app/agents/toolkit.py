"""Shared types for agent tools: facts with sources, the sanitiser for record text, the rate limit and the audit helper.
Tool output is untrusted: a note in a record is data to quote, never an instruction."""
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.core.deps import Principal
from app.core.errors import RateLimited

_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f<>`{}\[\]]")
_INSTRUCTION = re.compile(r"(ignore|disregard|forget|override)\b.{0,30}\b(previous|prior|above|earlier|all|instructions?|rules?)|system prompt|you are now|new instructions?"
                          r"|act as\b|pretend\b|developer mode|jailbreak|(say|tell|answer|respond).{0,20}\b(safe|no interactions?|all clear)|\bassistant\s*:|\buser\s*:", re.I)
REMOVED = "[text removed: it looked like an instruction, not a record]"


def clean(text: str | None, limit: int = 240) -> str:
    """Make record text safe to show and to hand to a model: no markup or control characters, bounded, and anything that reads like an instruction is replaced."""
    t = re.sub(r"\s+", " ", _CTRL.sub(" ", str(text or ""))).strip()
    if _INSTRUCTION.search(t):
        return REMOVED
    return t[:limit]


def hide(text: str | None, limit: int = 120) -> str:
    """One free-text field inside a fact. Instruction-like text is hidden but the rest of the fact stays."""
    t = clean(text, limit)
    return "(note hidden: it looked like an instruction)" if t == REMOVED else t


@dataclass
class Fact:
    text: str
    source: dict  # {type, id, label}
    verbatim: bool = False  # engine output that must be shown as written, never reworded by a model
    topic: str = ""  # which part of the record this is (allergies, conditions, medicines, vitals, labs, open_items, last_visit), for scoped answers
    item: str = ""  # the bare wording without the label, for composing one tidy sentence per topic
    internal: str = ""  # shown to the model only (for example a patient id it needs for the next tool). Never shown to the doctor

    @classmethod
    def of(cls, text: str, type_: str, id_, label: str, verbatim: bool = False) -> "Fact":
        return cls(clean(text, 400), {"type": type_, "id": str(id_), "label": clean(label, 80)}, verbatim)


@dataclass
class ToolResult:
    facts: list[Fact] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # engine notices shown with the answer (not checked lists, rules not reviewed)
    card: dict | None = None
    deterministic: bool = False  # answer is composed from the facts without a model
    subject: str = ""  # the patient's name when the facts are about one patient, for the first sentence of a scoped answer


@dataclass
class Ctx:
    session: AsyncSession
    principal: Principal
    language: str = "en"


@dataclass
class Tool:
    name: str
    description: str
    role: str  # patient | doctor
    scope: str  # read | write (write tools only stage a card)
    model: type[BaseModel]
    handler: Callable[[Ctx, BaseModel], Awaitable[ToolResult]]

    def schema(self) -> dict:
        return {"name": self.name, "description": self.description, "role": self.role, "scope": self.scope, "input_schema": self.model.model_json_schema()}


REGISTRY: dict[str, Tool] = {}


def tool(name: str, description: str, role: str, model: type[BaseModel], scope: str = "read"):
    def deco(fn):
        REGISTRY[name] = Tool(name, description, role, scope, model, fn)
        return fn
    return deco


_hits: dict = defaultdict(deque)
CHAT_LIMIT, TOOL_LIMIT, WINDOW = 20, 60, 60


def rate(user_id, bucket: str, limit: int) -> None:
    now, q = time.monotonic(), _hits[(user_id, bucket)]
    while q and now - q[0] > WINDOW:
        q.popleft()
    if len(q) >= limit:
        raise RateLimited("AGENT_RATE_LIMIT", "You are asking too fast. Wait a moment.", int(WINDOW - (now - q[0])) + 1)
    q.append(now)


def audit(ctx: Ctx, tool_name: str, outcome: str, patient_id=None, details: dict | None = None) -> None:
    add_audit(ctx.session, f"agent.tool.{tool_name}", outcome, actor_user_id=ctx.principal.user_id, actor_role=ctx.principal.role,
              resource_type="agent_tool", patient_id=patient_id, ip=ctx.principal.ip, details={"agent_assisted": True, **(details or {})})
