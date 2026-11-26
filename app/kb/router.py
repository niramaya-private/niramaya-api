"""The doctor's knowledge base: rules and protocols in plain text, plus the de-identified case memories of finished consults."""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.clinical.common import parse_id
from app.core.deps import Principal, require_role
from app.core.envelope import ok
from app.core.errors import Conflict, NotFound
from app.db import get_session, utcnow
from app.kb.service import embed_one
from app.models import CaseMemory, KbEntry

router = APIRouter(prefix="/api/kb", tags=["knowledge"])
doctor = require_role("doctor")
MAX_ENTRIES = 200
NOTE = "Your own text. The assistant quotes it as yours and never treats it as a fact about a patient or as a safety verdict."


def _tags(v: list[str]) -> list[str]:
    out = []
    for t in v:
        t = t.strip().lower()[:30]
        if t and t not in out:
            out.append(t)
    return out[:10]


class EntryIn(BaseModel):
    title: str = Field(min_length=2, max_length=160)
    body: str = Field(min_length=3, max_length=4000)
    kind: Literal["rule", "protocol", "note"] = "note"
    tags: list[str] = Field(default=[], max_length=10)
    enabled: bool = True

    @field_validator("title", "body")
    @classmethod
    def _strip(cls, v):
        v = v.strip()
        if len(v) < 2:
            raise ValueError("cannot be blank")
        return v


class EntryPatch(BaseModel):
    title: str | None = Field(default=None, min_length=2, max_length=160)
    body: str | None = Field(default=None, min_length=3, max_length=4000)
    kind: Literal["rule", "protocol", "note"] | None = None
    tags: list[str] | None = Field(default=None, max_length=10)
    enabled: bool | None = None


def entry_dict(e: KbEntry) -> dict:
    return {"id": e.id, "title": e.title, "body": e.body, "kind": e.kind, "tags": e.tags or [], "enabled": e.enabled, "created_at": e.created_at, "updated_at": e.updated_at}


def case_dict(c: CaseMemory) -> dict:
    return {"id": c.id, "summary": c.summary, "text": c.text, "consult_id": c.consult_id, "created_at": c.created_at, "label": "From your earlier consults. De-identified."}


async def _mine(session: AsyncSession, principal: Principal, raw: str, model, code: str):
    row = await session.get(model, parse_id(raw))
    if row is None or row.doctor_user_id != principal.user_id:  # another doctor's row looks like no row
        raise NotFound(code, "Not found.")
    return row


def _audit(session, principal, action, rid):
    add_audit(session, action, "allow", actor_user_id=principal.user_id, actor_role="doctor", resource_type="kb", resource_id=str(rid), ip=principal.ip)


@router.get("")
async def list_entries(principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(KbEntry).where(KbEntry.doctor_user_id == principal.user_id).order_by(KbEntry.updated_at.desc()))).all()
    return ok([entry_dict(e) for e in rows], {"note": NOTE})


@router.post("", status_code=201)
async def create(body: EntryIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    n = await session.scalar(select(func.count()).select_from(KbEntry).where(KbEntry.doctor_user_id == principal.user_id)) or 0
    if n >= MAX_ENTRIES:
        raise Conflict("KB_FULL", f"You can keep up to {MAX_ENTRIES} entries. Delete some first.")
    e = KbEntry(doctor_user_id=principal.user_id, title=body.title, body=body.body, kind=body.kind, tags=_tags(body.tags), enabled=body.enabled,
                embedding=await embed_one(f"{body.title}. {body.body}"))
    session.add(e)
    await session.flush()
    _audit(session, principal, "kb.create", e.id)
    await session.commit()
    return ok(entry_dict(e))


@router.patch("/{entry_id}")
async def update(entry_id: str, body: EntryPatch, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    e = await _mine(session, principal, entry_id, KbEntry, "KB_NOT_FOUND")
    data = body.model_dump(exclude_unset=True)
    if "tags" in data and data["tags"] is not None:
        data["tags"] = _tags(data["tags"])
    for k, v in data.items():
        if v is None and k != "tags":
            continue
        setattr(e, k, v if v is not None else [])
    if "title" in data or "body" in data:
        e.embedding = await embed_one(f"{e.title}. {e.body}")
    e.updated_at = utcnow()
    _audit(session, principal, "kb.update", e.id)
    await session.commit()
    return ok(entry_dict(e))


@router.delete("/{entry_id}")
async def delete(entry_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    e = await _mine(session, principal, entry_id, KbEntry, "KB_NOT_FOUND")
    await session.delete(e)
    _audit(session, principal, "kb.delete", entry_id)
    await session.commit()
    return ok({"deleted": True})


@router.get("/cases")
async def list_cases(principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(CaseMemory).where(CaseMemory.doctor_user_id == principal.user_id).order_by(CaseMemory.created_at.desc()).limit(200))).all()
    return ok([case_dict(c) for c in rows], {"note": "Finished consults saved without names, phone numbers or ids. Only you can see them."})


@router.delete("/cases/{case_id}")
async def delete_case(case_id: str, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    c = await _mine(session, principal, case_id, CaseMemory, "CASE_NOT_FOUND")
    await session.delete(c)
    _audit(session, principal, "kb.case_delete", case_id)
    await session.commit()
    return ok({"deleted": True})


# ── describe a rule in plain words: a structured draft, never saved here ─────────────────────────────────────────────
STOP = set("the and for with that this from have has had not are was were will would should could when then than into over after before about your their there which what who while also only any all but can may must one two three four five days day patient patients doctor take give order check review".split())


class DraftIn(BaseModel):
    text: str = Field(min_length=10, max_length=2000)

    @field_validator("text")
    @classmethod
    def _t(cls, v):
        v = " ".join(v.split())
        if len(v) < 10:
            raise ValueError("write a little more")
        return v


def _rule_draft(text: str) -> dict:
    """Deterministic offline reader: a title from the first clause, a kind from the wording, tags from the commonest long words."""
    import re
    from collections import Counter

    first = re.split(r"(?<=[.!?])\s|;\s|\n", text, maxsplit=1)[0].strip().rstrip(".")
    title = first if len(first) <= 70 else first[:67].rsplit(" ", 1)[0] + "..."
    title = title[:1].upper() + title[1:]
    low = text.lower()
    kind = "protocol" if re.search(r"\b(protocol|steps?|first|then|always|every visit|checklist)\b", low) else ("rule" if re.match(r"\s*(if|when|whenever|for)\b", low) else "note")
    words = [w for w in re.findall(r"[a-z][a-z\-]{4,}", low) if w not in STOP]
    tags = [w for w, _ in Counter(words).most_common(4)]
    m = re.match(r"\s*((?:if|when|whenever|for)\b.{4,120}?)(?:,|:|;|\.\s|\.$)", text, flags=re.I)
    return {"title": title, "body": text, "kind": kind, "tags": _tags(tags), "applies_when": (m.group(1).strip() if m else None)}


@router.post("/draft")
async def draft_rule(body: DraftIn, principal: Principal = Depends(doctor), session: AsyncSession = Depends(get_session)):
    """Turns a plain sentence or two into a structured rule draft (title, body, kind, tags, when it applies). Nothing is saved:
    the doctor edits it and saves through POST /api/kb. Uses the language model when one is configured, else the offline reader."""
    import json

    from app.providers.llm import LLMUnavailable, chat, provider_name

    engine, d = "rules", _rule_draft(body.text)
    if provider_name() != "fake":
        system = ("You turn a doctor's plain words into a clinic rule. Reply with one JSON object only: "
                  '{"title": short, "body": the rule as the doctor said it, tidied, "kind": "rule"|"protocol"|"note", '
                  '"tags": up to 5 lowercase words, "applies_when": a short phrase or null}. Keep medicine names, doses and numbers exactly. Add nothing the doctor did not say.')
        try:
            r = await chat([{"role": "user", "content": body.text}], system=system)
            raw = r.text.strip().strip("`")
            raw = raw[raw.index("{"): raw.rindex("}") + 1]
            j = json.loads(raw)
            kind = j.get("kind") if j.get("kind") in ("rule", "protocol", "note") else d["kind"]
            d = {"title": str(j.get("title") or d["title"])[:160], "body": str(j.get("body") or body.text)[:4000], "kind": kind,
                 "tags": _tags([str(x) for x in (j.get("tags") or [])]) or d["tags"], "applies_when": (str(j["applies_when"])[:160] if j.get("applies_when") else d["applies_when"])}
            engine = "model"
        except (LLMUnavailable, ValueError, KeyError):
            engine = "rules"
    add_audit(session, "kb.draft", "allow", actor_user_id=principal.user_id, actor_role=principal.role, resource_type="kb_entry", ip=principal.ip, details={"engine": engine, "chars": len(body.text)})
    await session.commit()
    return ok({"draft": d, "engine": engine, "state": "draft"})
