"""One place that says who is told what when care records change. Called inside the writing transaction."""
from sqlalchemy.ext.asyncio import AsyncSession

from app.care.models import CareTask, RefillRequest
from app.models import Appointment, Patient, User
from app.notifications.service import notify
from app.appointments.rules import display_status
from app.realtime.emit import defer, push_appointment, push_events


async def _parties(session: AsyncSession, patient_id, doctor_id):
    patient = await session.get(Patient, patient_id)
    return patient, await session.get(User, patient.user_id), await session.get(User, doctor_id)


async def appointment_changed(session: AsyncSession, a: Appointment, kind: str | None, actor_role: str) -> None:
    """appointment.update goes to both people. A notification goes to the other person when `kind` is given."""
    patient, pat_user, doc = await _parties(session, a.patient_id, a.doctor_user_id)
    if kind:
        to_doctor = actor_role == "patient"
        await notify(session, doc.id if to_doctor else pat_user.id, "doctor" if to_doctor else "patient", kind, patient_id=patient.id, source_id=a.id,
                     params={"starts_at": a.starts_at.isoformat(), "from": a.rescheduled_from.isoformat() if a.rescheduled_from else None, "who": pat_user.name if to_doctor else doc.name},
                     target={"screen": "appointment", "id": str(a.id)})
    defer(session, push_appointment, [(doc.id, "doctor"), (pat_user.id, "patient")],
          {"appointment_id": str(a.id), "patient_id": str(a.patient_id), "display_status": display_status(a), "status": a.status, "confirmation": a.confirmation, "starts_at": a.starts_at.isoformat()})


async def refill_changed(session: AsyncSession, r: RefillRequest, kind: str) -> None:
    patient, pat_user, doc = await _parties(session, r.patient_id, r.doctor_user_id)
    frame = ("refill.update", {"refill_id": str(r.id), "patient_id": str(patient.id), "status": r.status, "display_status": "sent" if r.status == "requested" else r.status})
    defer(session, push_events, [(doc.id, "doctor"), (pat_user.id, "patient")], [frame, ("attention.update", {"reason": "refill"})])
    name = (r.medicine or {}).get("name")
    if kind == "refill_requested":
        await notify(session, doc.id, "doctor", kind, patient_id=patient.id, source_id=r.id, params={"who": pat_user.name, "medicine": name},
                     target={"screen": "refill", "id": str(r.id)})
    else:
        await notify(session, pat_user.id, "patient", kind, patient_id=patient.id, source_id=r.id, params={"who": doc.name, "medicine": name, "status": r.status},
                     target={"screen": "refill", "id": str(r.id)})


async def task_changed(session: AsyncSession, t: CareTask, kind: str) -> None:
    patient, pat_user, doc = await _parties(session, t.patient_id, t.doctor_user_id)
    defer(session, push_events, [(doc.id, "doctor"), (pat_user.id, "patient")],
          [("task.update", {"task_id": str(t.id), "patient_id": str(patient.id), "status": t.status}), ("attention.update", {"reason": "task"})])
    if kind == "task_assigned":
        await notify(session, pat_user.id, "patient", kind, patient_id=patient.id, source_id=t.id, params={"who": doc.name, "title": t.title, "due_at": t.due_at.isoformat()},
                     target={"screen": "task", "id": str(t.id)})
    else:
        await notify(session, doc.id, "doctor", kind, patient_id=patient.id, source_id=t.id, params={"who": pat_user.name, "title": t.title},
                     target={"screen": "task", "id": str(t.id)})


async def referral_changed(session: AsyncSession, ref, recipients: list[tuple]) -> None:
    """Tell the people on a referral (user id, role) that its status moved. No clinical content: the status only."""
    for uid, role in recipients:
        await notify(session, uid, role, "referral_update", patient_id=ref.patient_id if role == "doctor" else None, source_id=ref.id,
                     params={"status": ref.status}, target={"screen": "referral", "id": str(ref.id)})
