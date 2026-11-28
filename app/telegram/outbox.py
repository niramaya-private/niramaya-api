"""What is due for each linked chat, computed from the database. The bot only sends what it is handed and says when it did.
Every item is claimed once (unique row), so a restart or a second bot never sends it twice."""
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.clinical.medications import TZ, slots_for
from app.core.errors import NotFound, ValidationError
from app.db import utcnow
from app.models import DoseEvent, Medication, Patient, PatientFlag, PatientMessage, User
from app.telegram import service
from app.telegram.models import TelegramLink, TelegramSend

EARLY, LATE = timedelta(minutes=1), timedelta(minutes=45)  # a dose is reminded from 1 minute before to 45 minutes after its time
SNOOZE_UNTIL = timedelta(hours=2)  # after this the dose counts as missed
VISIBILITY, MAX_ATTEMPTS, MAX_SNOOZES = timedelta(minutes=2), 3, 3


def in_quiet(local_hhmm: str, start: str, end: str) -> bool:
    if start == end:
        return False
    return start <= local_hhmm < end if start < end else (local_hhmm >= start or local_hhmm < end)


async def _insert(session: AsyncSession, link_id, kind: str, ref: str, status: str, now: datetime) -> uuid.UUID | None:
    stmt = pg_insert(TelegramSend).values(link_id=link_id, kind=kind, ref=ref, status=status, attempts=1 if status == "claimed" else 0,
                                          claimed_at=now if status == "claimed" else None, created_at=now).on_conflict_do_nothing(constraint="uq_tg_send").returning(TelegramSend.id)
    return await session.scalar(stmt)


async def _dose_item(session, link: TelegramLink, lang: str, send_id, med: Medication, slot: datetime, snoozed: bool) -> dict:
    return {"id": str(send_id), "chat_id": link.chat_id, "kind": "dose", "lang": lang, "snoozed": snoozed,
            "payload": {"medication_id": str(med.id), "name": med.name, "dose_text": med.dose_text, "scheduled_at": slot.isoformat()}}


async def _taken(session, patient_id, med_id, slot) -> bool:
    return await session.scalar(select(DoseEvent.id).where(DoseEvent.patient_id == patient_id, DoseEvent.medication_id == med_id, DoseEvent.scheduled_at == slot)) is not None


async def _doses(session, link: TelegramLink, patient: Patient, lang: str, now: datetime, quiet: bool) -> list[dict]:
    out: list[dict] = []
    meds = {m.id: m for m in (await session.scalars(select(Medication).where(Medication.patient_id == patient.id, Medication.deleted_at.is_(None), Medication.status == "active"))).all()}
    today = now.astimezone(TZ).date()
    for m in meds.values():
        for slot in slots_for(m, today):
            if not (slot - EARLY <= now <= slot + LATE) or await _taken(session, patient.id, m.id, slot):
                continue
            if quiet:
                continue  # held: it goes out when quiet hours end, if the dose is still inside its window
            ref = f"{m.id}@{slot.isoformat()}"
            sid = await _insert(session, link.id, "dose", ref, "claimed", now)
            if sid:
                out.append(await _dose_item(session, link, lang, sid, m, slot, False))
    # snoozed doses that are due again, and claims the bot never confirmed
    rows = (await session.scalars(select(TelegramSend).where(TelegramSend.link_id == link.id, TelegramSend.kind == "dose", TelegramSend.status.in_(["snoozed", "claimed"])).with_for_update())).all()
    for r in rows:
        med_id, _, iso = r.ref.partition("@")
        slot = datetime.fromisoformat(iso)
        m = meds.get(uuid.UUID(med_id))
        if m is None or await _taken(session, patient.id, m.id, slot) or now > slot + SNOOZE_UNTIL:
            r.status = "suppressed"  # taken, stopped or too late: never nag
            continue
        if r.status == "snoozed" and r.snooze_until and r.snooze_until <= now and not quiet:
            r.status, r.claimed_at, r.attempts = "claimed", now, r.attempts + 1
            out.append(await _dose_item(session, link, lang, r.id, m, slot, True))
        elif r.status == "claimed" and r.claimed_at and r.claimed_at < now - VISIBILITY and not quiet:
            if r.attempts >= MAX_ATTEMPTS:
                r.status = "failed"
            else:
                r.claimed_at, r.attempts = now, r.attempts + 1
                out.append(await _dose_item(session, link, lang, r.id, m, slot, r.snoozes > 0))
    return out


async def _messages(session, link: TelegramLink, patient: Patient, lang: str, now: datetime) -> list[dict]:
    rows = (await session.scalars(select(PatientMessage).where(PatientMessage.patient_id == patient.id, PatientMessage.status == "sent", PatientMessage.sent_at >= link.linked_at)
                                  .order_by(PatientMessage.sent_at).limit(10))).all()
    names = {u.id: u.name for u in (await session.scalars(select(User).where(User.id.in_({m.doctor_user_id for m in rows})))).all()} if rows else {}
    out = []
    for m in rows:
        sid = await _insert(session, link.id, "message", str(m.id), "claimed", now)
        if sid is None:
            r = await session.scalar(select(TelegramSend).where(TelegramSend.link_id == link.id, TelegramSend.kind == "message", TelegramSend.ref == str(m.id)).with_for_update())
            if r.status != "claimed" or not r.claimed_at or r.claimed_at >= now - VISIBILITY:
                continue
            if r.attempts >= MAX_ATTEMPTS:
                r.status = "failed"
                continue
            r.claimed_at, r.attempts, sid = now, r.attempts + 1, r.id
        out.append({"id": str(sid), "chat_id": link.chat_id, "kind": "message", "lang": lang, "snoozed": False,
                    "payload": {"message_id": str(m.id), "title": m.title, "body": m.body, "type": m.kind, "from": names.get(m.doctor_user_id), "prescription_id": str(m.prescription_id) if m.prescription_id else None}})
    return out


async def _flags(session, link: TelegramLink, patient: Patient, lang: str, now: datetime) -> list[dict]:
    """Safety questions from the doctor that are still open. Told once each; the bot groups them into one nudge."""
    rows = (await session.scalars(select(PatientFlag).where(PatientFlag.patient_id == patient.id, PatientFlag.answer.is_(None), PatientFlag.created_at >= link.linked_at)
                                  .order_by(PatientFlag.created_at).limit(10))).all()
    out = []
    for f in rows:
        sid = await _insert(session, link.id, "flag", str(f.id), "claimed", now)
        if sid:
            out.append({"id": str(sid), "chat_id": link.chat_id, "kind": "flag", "lang": lang, "snoozed": False, "payload": {"flag_id": str(f.id), "procedure": f.procedure}})
    return out


async def claim(session: AsyncSession, limit: int = 40) -> list[dict]:
    now = utcnow()
    links = (await session.scalars(select(TelegramLink).where(TelegramLink.status == "active", TelegramLink.reminders_on.is_(True), TelegramLink.expires_at > now).order_by(TelegramLink.id))).all()
    items: list[dict] = []
    for link in links:
        if len(items) >= limit:
            break
        user = await session.get(User, link.user_id)
        patient = await session.scalar(select(Patient).where(Patient.user_id == link.user_id))
        if user is None or user.disabled or patient is None:
            continue
        local = now.astimezone(TZ).strftime("%H:%M")
        quiet = in_quiet(local, link.quiet_start, link.quiet_end)
        got = await _doses(session, link, patient, user.preferred_language, now, quiet)
        if not quiet:
            got += await _messages(session, link, patient, user.preferred_language, now)
            got += await _flags(session, link, patient, user.preferred_language, now)
        if got:
            add_audit(session, "telegram.outbox.claim", "allow", actor_role="system", resource_type="telegram", patient_id=patient.id,
                      details={"doses": sum(1 for g in got if g["kind"] == "dose"), "messages": sum(1 for g in got if g["kind"] == "message"), "flags": sum(1 for g in got if g["kind"] == "flag")})
        items += got
    await session.commit()
    return items[:limit]


async def ack(session: AsyncSession, send_id: str, result: str) -> dict:
    try:
        row = await session.get(TelegramSend, uuid.UUID(send_id), with_for_update=True)
    except ValueError:
        row = None
    if row is None:
        raise NotFound("SEND_NOT_FOUND", "No such outbox item.")
    now = utcnow()
    if result == "sent":
        row.status, row.acked_at = "sent", now
    elif result == "blocked":  # Telegram says the person blocked the bot: stop sending to this chat
        row.status, row.acked_at = "failed", now
        link = await session.get(TelegramLink, row.link_id)
        if link and link.status == "active":
            service.revoke(session, link, "blocked")
    else:
        row.status = "failed" if row.attempts >= MAX_ATTEMPTS else row.status  # otherwise it is retried after the visibility window
    await session.commit()
    return {"id": send_id, "status": row.status}


async def snooze(session: AsyncSession, link: TelegramLink, medication_id: str, scheduled_at: datetime, minutes: int) -> dict:
    if not 5 <= minutes <= 120:
        raise ValidationError("SNOOZE_INVALID", "Snooze between 5 and 120 minutes.")
    try:
        mid = uuid.UUID(medication_id)
    except ValueError:
        raise ValidationError("INVALID_ID", "That medicine id is not valid.")
    patient = await session.scalar(select(Patient).where(Patient.user_id == link.user_id))
    med = await session.get(Medication, mid)
    if med is None or patient is None or med.patient_id != patient.id:
        raise NotFound("MEDICATION_NOT_FOUND", "No such medicine.")
    if scheduled_at.tzinfo is None:
        raise ValidationError("TIMEZONE_REQUIRED", "scheduled_at needs a timezone offset.")
    slot = scheduled_at.astimezone(TZ)
    if slot not in slots_for(med, slot.date()):
        raise ValidationError("DOSE_SLOT_INVALID", "That time is not one of this medicine's scheduled doses.")
    if await _taken(session, patient.id, med.id, slot):
        raise ValidationError("DOSE_ALREADY_LOGGED", "That dose is already logged.")
    ref = f"{med.id}@{slot.isoformat()}"
    row = await session.scalar(select(TelegramSend).where(TelegramSend.link_id == link.id, TelegramSend.kind == "dose", TelegramSend.ref == ref).with_for_update())
    now = utcnow()
    if row is None:
        row = TelegramSend(link_id=link.id, kind="dose", ref=ref, status="sent", claimed_at=now, acked_at=now)
        session.add(row)
        await session.flush()
    if row.snoozes >= MAX_SNOOZES:
        await session.commit()
        raise ValidationError("SNOOZE_LIMIT", "You have snoozed this dose 3 times. Mark it taken or skipped.")
    row.status, row.snoozes, row.snooze_until = "snoozed", row.snoozes + 1, now + timedelta(minutes=minutes)
    await session.commit()
    return {"snoozed_until": row.snooze_until, "snoozes": row.snoozes}
