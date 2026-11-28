"""Risks and history for an open consult. The API decides: the web only shows what comes back.
Medicine flags come from the deterministic safety engine, procedure flags from the procedure rules (a dry check, nothing is
saved until the doctor gives a reason). Every flag has a state: stop, check, info or not_checked. Unknown is never OK."""
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import add_audit
from app.consults.draftmerge import key_of
from app.core.errors import Conflict, NotFound, ValidationError
from app.db import utcnow
from app.models import Allergy, Condition, Consult, ConsultDraft, LabResult, Medication, Patient, ProcedureCheck, User
from app.procedures import catalogue, service as proc_service
from app.procedures.rules import evaluate
from app.safety import engine

SEV = {"critical": "stop", "warning": "check", "info": "info"}
THINNERS = ("warfarin", "acenocoumarol", "nicoumalone", "apixaban", "rivaroxaban", "dabigatran", "edoxaban", "heparin", "enoxaparin", "clopidogrel", "aspirin")
RANK = {"stop": 0, "check": 1, "not_checked": 2, "info": 3}


def _age(dob: date | None) -> int | None:
    if not dob:
        return None
    t = date.today()
    return t.year - dob.year - ((t.month, t.day) < (dob.month, dob.day))


async def snapshot(session: AsyncSession, patient: Patient, consult: Consult) -> dict:
    """The patient history at a glance, so the doctor never needs the files."""
    al = (await session.scalars(select(Allergy).where(Allergy.patient_id == patient.id, Allergy.deleted_at.is_(None)))).all()
    co = (await session.scalars(select(Condition).where(Condition.patient_id == patient.id, Condition.deleted_at.is_(None)).order_by(Condition.name))).all()
    me = (await session.scalars(select(Medication).where(Medication.patient_id == patient.id, Medication.status == "active", Medication.deleted_at.is_(None)).order_by(Medication.name))).all()
    la = (await session.scalars(select(LabResult).where(LabResult.patient_id == patient.id, LabResult.status != "discarded"))).all()
    latest: dict[str, LabResult] = {}
    for r in sorted(la, key=lambda r: r.confirmed_at or r.created_at, reverse=True):
        latest.setdefault(r.analyte.lower(), r)
    prev = await session.scalar(select(Consult).where(Consult.patient_id == patient.id, Consult.id != consult.id, Consult.status == "ended",
                                                      Consult.started_at < consult.started_at).order_by(Consult.started_at.desc()).limit(1))
    last_visit = None
    if prev is not None:
        pd = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == prev.id))
        last_visit = {"date": prev.started_at, "diagnosis": ((pd.data or {}).get("diagnosis") or [])[:3] if pd else [], "confirmed": bool(pd and pd.status == "confirmed")}
    user = await session.get(User, patient.user_id)
    return {"age": _age(patient.date_of_birth), "sex": patient.sex, "language": user.preferred_language if user else None,
            "allergies": [{"id": str(a.id), "substance": a.substance, "reaction": a.reaction, "severity": a.severity} for a in al],
            "allergies_known": bool(al),
            "conditions": [{"id": str(c.id), "name": c.name, "status": c.status} for c in co],
            "medicines": [{"id": str(m.id), "name": m.name, "dose_text": m.dose_text, "times": m.times} for m in me],
            "labs": [{"analyte": r.analyte, "value": r.value, "unit": r.unit, "flag": r.flag, "state": r.status, "date": r.confirmed_at or r.created_at}
                     for r in list(latest.values())[:8]],
            "last_visit": last_visit}


def _flag(key, sev, title, why, *, subject=None, kind="history", rule=None, reason=False, extra=None) -> dict:
    return {"key": key, "severity": sev, "title": title, "why": why, "subject": subject, "kind": kind, "rule_id": rule, "requires_reason": reason,
            "override": None, **(extra or {})}


def history_flags(h: dict) -> list[dict]:
    out = []
    if not h["allergies_known"]:
        out.append(_flag("hist:allergies", "not_checked", "No allergy information on file", "An empty list may mean nobody asked. Ask the patient. Allergy checks cannot run on nothing."))
    for a in h["allergies"]:
        sev = "check" if a["severity"] == "severe" else "info"
        bits = ", ".join(x for x in (a["reaction"], a["severity"]) if x)
        out.append(_flag(f"hist:allergy:{a['id']}", sev, f"Allergy on file: {a['substance']}", bits or "Reaction not recorded.", subject=a["substance"].lower()))
    for m in h["medicines"]:
        if any(t in f"{m['name']}".lower() for t in THINNERS):
            inr = next((x for x in h["labs"] if "inr" in x["analyte"].lower()), None)
            extra = f" Last INR {inr['value']:g}{' (' + inr['flag'] + ')' if inr['flag'] not in ('normal', 'unknown') else ''}." if inr else " No INR on file."
            out.append(_flag(f"hist:thinner:{m['id']}", "check", f"On {m['name']} {m['dose_text']}".strip(), "Blood thinner, bleeding risk." + extra, subject=m["name"].lower()))
    for lab in h["labs"]:
        if lab["flag"] in ("high", "low"):
            out.append(_flag(f"hist:lab:{lab['analyte'].lower()}", "info", f"Last {lab['analyte']} {lab['value']:g} {lab['unit'] or ''} ({lab['flag']})".replace("  ", " "),
                             "From the record. " + ("Confirmed by a clinician." if lab["state"] == "confirmed" else "Draft, not yet confirmed by a clinician."), subject=lab["analyte"].lower()))
    return out


async def medicine_flags(session: AsyncSession, patient: Patient, data: dict) -> tuple[list[dict], dict]:
    meds = [m for m in data.get("medicines") or [] if m.get("name")]
    if not meds:
        return [], {"alerts": [], "coverage": []}
    res = await engine.check(session, patient.id, [engine.Item(m["name"], m.get("generic"), m.get("dose_text"), m.get("times") or [], m.get("action", "start"), bool(m.get("prn"))) for m in meds])
    acks = data.get("acks") or {}
    out = []
    for a in res["alerts"]:
        sev = "not_checked" if a["code"] == "UNKNOWN_DRUG" else SEV[a["severity"]]
        f = _flag(f"med:{a['key']}", sev, a["message"], f"{a['drug']}" + (f" with {a['other']}" if a.get("other") else ""), subject=a["drug"].lower(), kind="medicine",
                  rule=a["code"], reason=a["requires_ack"], extra={"blocks_signing": a["blocks_signing"], "drug": a["drug"], "other": a.get("other")})
        hit = next((k for k in (a["key"], *a.get("alias_keys", [])) if k in acks), None)
        if hit:
            f["override"] = {"reason": acks[hit], "approval": None, "resolved": True}
        out.append(f)
    return out, res


async def procedure_flags(session: AsyncSession, patient: Patient, consult: Consult, data: dict) -> list[dict]:
    resolved = await proc_service.resolved_keys(session, consult.id)
    out = []
    for p in data.get("procedures") or []:
        entry = catalogue.BY_ID.get(p.get("procedure_id") or "")
        if entry is None:
            out.append(_flag(f"proc:{key_of('procedures', p)}:catalogue", "not_checked", f"{p['name']} is not in the procedure catalogue",
                             "The procedure rules cannot check it, so nothing was checked. The doctor decides.", subject=key_of("procedures", p), kind="procedure"))
            continue
        res = evaluate(entry, await proc_service.facts_for(session, patient, consult))
        for f in res["findings"]:
            fl = _flag(f"proc:{entry['id']}:{f['key']}", f["severity"], f["title"], f["why"], subject=entry["id"], kind="procedure", rule=f["rule_id"],
                       reason=f["requires_reason"], extra={"procedure": entry["name"], "rule_reviewed": f["rule_reviewed"], "sources": f["sources"]})
            ov = resolved.get(f["key"])
            if ov:
                fl["override"] = ov
            out.append(fl)
    return out


async def assess(session: AsyncSession, consult: Consult, patient: Patient) -> dict:
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == consult.id))
    data = d.data if d else {}
    h = await snapshot(session, patient, consult)
    mflags, check = await medicine_flags(session, patient, data)
    flags = history_flags(h) + mflags + await procedure_flags(session, patient, consult, data)
    flags.sort(key=lambda f: (RANK[f["severity"]], f["key"]))
    open_ = [f for f in flags if f["requires_reason"] and not (f["override"] and f["override"]["resolved"])]
    waiting = [f for f in flags if f["override"] and not f["override"]["resolved"]]
    counts = {s: sum(1 for f in flags if f["severity"] == s) for s in ("stop", "check", "info", "not_checked")}
    return {"history": h, "flags": flags, "counts": counts, "open": [f["key"] for f in open_], "waiting_review": [f["key"] for f in waiting],
            "blocking": [f["key"] for f in flags if f.get("blocks_signing")], "coverage": check.get("coverage", []),
            "rules": {"reviewed": False, "note": "Rules are a starting set and have not been reviewed by a clinician."}}


async def override(session: AsyncSession, consult: Consult, patient: Patient, user: User, key: str, reason: str) -> None:
    """A written reason for one flag. Medicine alerts keep it with the draft. Procedure Stop findings use the procedure override
    (with the second review where the rules ask for it)."""
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise ValidationError("OVERRIDE_REASON_REQUIRED", "Write a reason of at least 10 characters.")
    d = await session.scalar(select(ConsultDraft).where(ConsultDraft.consult_id == consult.id).with_for_update())
    if d is None or d.status == "confirmed":
        raise Conflict("DRAFT_CONFIRMED" if d else "DRAFT_NOT_FOUND", "There is no open draft to attach a reason to.")
    if key.startswith("med:"):
        alert_key = key[4:]
        live = {f["key"]: f for f in (await medicine_flags(session, patient, d.data))[0]}
        f = live.get(key)
        if f is None:
            raise NotFound("FLAG_NOT_FOUND", "That flag is not part of this consult any more.")
        if not f["requires_reason"]:
            raise ValidationError("OVERRIDE_NOT_NEEDED", "This flag does not need a reason.")
        d.data = {**d.data, "acks": {**(d.data.get("acks") or {}), alert_key: reason[:400]}}
        d.version, d.updated_at = d.version + 1, utcnow()
        add_audit(session, "consult.flag_override", "allow", actor_user_id=user.id, actor_role="doctor", resource_type="consult", resource_id=str(consult.id),
                  patient_id=patient.id, details={"key": key, "reason": reason[:400]})
        return
    if key.startswith("proc:"):
        _, pid, fkey = key.split(":", 2)
        entry = catalogue.BY_ID.get(pid)
        if entry is None or fkey == "catalogue":
            raise ValidationError("OVERRIDE_NOT_NEEDED", "This flag does not need a reason.")
        chk = await session.scalar(select(ProcedureCheck).where(ProcedureCheck.consult_id == consult.id, ProcedureCheck.procedure_id == pid).order_by(ProcedureCheck.created_at.desc()).limit(1))
        if chk is None or not any(x["key"] == fkey for x in chk.findings):
            u = await session.get(User, patient.user_id)
            await proc_service.run_check_for(session, consult, patient, user, (u.preferred_language if u else "en") or "en", entry)
            chk = await session.scalar(select(ProcedureCheck).where(ProcedureCheck.consult_id == consult.id, ProcedureCheck.procedure_id == pid).order_by(ProcedureCheck.created_at.desc()).limit(1))
        await proc_service.override(session, chk, fkey, reason, user)
        return
    raise ValidationError("OVERRIDE_NOT_NEEDED", "This flag does not need a reason.")

