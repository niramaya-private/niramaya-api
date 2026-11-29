"""Push events to the people a committed row concerns. Everything here runs AFTER the commit and never raises:
a failing fanout must not fail the write that already succeeded.

Services call `defer(session, push_x, ...)` next to the write. The call runs once the transaction commits and is dropped
if it rolls back. Each push opens its own short session, so it always reads committed rows."""
import asyncio
import logging
import uuid

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.realtime.hub import hub

log = logging.getLogger("niramaya.realtime")
_tasks: set[asyncio.Task] = set()
PREVIEW = 80


def defer(session, fn, *args, **kwargs) -> None:
    session.info.setdefault("after_commit", []).append((fn, args, kwargs))


async def _run(jobs) -> None:
    for fn, args, kwargs in jobs:
        try:
            await fn(*args, **kwargs)
        except Exception:  # fanout is best effort
            log.warning("realtime push failed: %s", getattr(fn, "__name__", fn), exc_info=True)


@event.listens_for(Session, "after_commit")
def _after_commit(sync_session) -> None:
    jobs = sync_session.info.pop("after_commit", None)
    if not jobs:
        return
    try:
        t = asyncio.get_running_loop().create_task(_run(jobs))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    except RuntimeError:
        pass


@event.listens_for(Session, "after_rollback")
def _after_rollback(sync_session) -> None:
    sync_session.info.pop("after_commit", None)


def preview(text: str) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= PREVIEW else flat[: PREVIEW - 1] + "…"


async def push_badges(user_id: uuid.UUID, role: str) -> None:
    from app.care.badges import compute
    async with SessionLocal() as s:
        data = await compute(s, role, user_id)
    await hub.publish(user_id, "badge.update", data)


async def push_message(patient_id: uuid.UUID, doctor_id: uuid.UUID, patient_user_id: uuid.UUID, sender: str, message_id: uuid.UUID,
                       body: str, created_at: str) -> None:
    """message.new goes to the recipient only. thread_id is the other person's id, as the thread routes name it."""
    from app.care.models import CareMessage
    to_role, to_user = ("doctor", doctor_id) if sender == "patient" else ("patient", patient_user_id)
    async with SessionLocal() as s:
        unread = int(await s.scalar(select(func.count()).select_from(CareMessage).where(
            CareMessage.patient_id == patient_id, CareMessage.doctor_user_id == doctor_id, CareMessage.sender == sender, CareMessage.read_at.is_(None))) or 0)
    await hub.publish(to_user, "message.new", {
        "thread_id": str(patient_id if to_role == "doctor" else doctor_id), "message_id": str(message_id), "sender": sender,
        "preview": preview(body), "created_at": created_at, "unread": unread})
    await push_badges(to_user, to_role)


async def push_read(patient_id: uuid.UUID, doctor_id: uuid.UUID, patient_user_id: uuid.UUID, reader: str, marked: int, read_at: str) -> None:
    """The reader's badges drop, and the other side learns their messages were read."""
    reader_user, other_user = (doctor_id, patient_user_id) if reader == "doctor" else (patient_user_id, doctor_id)
    other_role = "patient" if reader == "doctor" else "doctor"
    await hub.publish(other_user, "message.read", {"thread_id": str(patient_id if other_role == "doctor" else doctor_id),
                                                    "reader": reader, "marked": marked, "read_at": read_at})
    await push_badges(reader_user, reader)


async def push_notification(user_id: uuid.UUID, role: str, item: dict) -> None:
    await hub.publish(user_id, "notification.new", item)
    await push_badges(user_id, role)


async def push_appointment(user_ids: list[tuple[uuid.UUID, str]], data: dict) -> None:
    for uid, role in user_ids:
        await hub.publish(uid, "appointment.update", data)
        await push_badges(uid, role)


async def push_events(targets: list[tuple[uuid.UUID, str]], frames: list[tuple[str, dict]]) -> None:
    """Send the same live frames to each (user, role). Used for additive events such as document.new or refill.update."""
    for uid, _role in targets:
        for type_, data in frames:
            await hub.publish(uid, type_, data)
