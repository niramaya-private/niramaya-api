"""Per patient: consults with transcripts and notes, signed prescriptions (PDF, numbers from the sequence), care items, visit summaries, case memories, messages, appointments,
consent grants, procedure checks and the audit trail. Medicines are derived from the consults so the record agrees with itself."""
import asyncio
import bisect
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select, text

from app import storage
from app.agents import visit as visit_agent
from app.careplan.analytes import canon
from app.config import get_settings
from app.consults import wrapup
from app.drugs.catalog import INTERACTIONS, find_drug, matches
from app.kb.deid import deidentify
from app.models import (AccessGrant, Appointment, CareItem, CaseMemory, Consult, ConsultDraft, Medication, PatientFlag, PatientMessage, Prescription, PrescriptionItem, StaffProfile,
                        ProcedureCheck, TranscriptSegment, VisitSummary)
from app.prescriptions import pdf as rxpdf
from app.prescriptions.labels import LABELS
from app.providers import embed
from app.safety.engine import Alert
from scripts.team_history import story
from scripts.team_history.gen import TZ, ago, at, workday

PENDING = {2: ("Dental implant", "anticoagulant", "Takes warfarin. A hold plan is needed before an implant.", "Have you been told to stop warfarin before any procedure?"),
           3: ("Cataract surgery", "diabetes", "Diabetes with a raised creatinine. Review before surgery.", "Has your sugar been above 250 on any day this month?")}
DEFAULT_ACK = "Reviewed with the patient, benefit outweighs risk."


def vit_line(idx_rows: dict, when: datetime) -> str:
    def avg(t, days=7):
        rows = idx_rows.get(t)
        if not rows:
            return None
        times = [r[0] for r in rows]
        lo, hi = bisect.bisect_left(times, when - timedelta(days=days)), bisect.bisect_left(times, when)
        seg = rows[lo:hi]
        return seg if len(seg) >= 3 else None
    bp, gl, hr = avg("blood_pressure"), avg("blood_glucose"), avg("heart_rate")
    if bp:
        return f"Your home blood pressure averaged {sum(r[1] for r in bp) / len(bp):.0f} over {sum(r[2] for r in bp) / len(bp):.0f} this past week."
    if gl:
        return f"Your fasting sugar readings averaged {sum(r[1] for r in gl) / len(gl):.0f} mg/dL this past week."
    if hr:
        return f"Your heart rate readings have been steady, around {sum(r[1] for r in hr) / len(hr):.0f} beats a minute."
    return ""


def index_vitals(rows: list[dict]) -> dict:
    out: dict = {}
    for r in rows:
        out.setdefault(r["type"], []).append((r["measured_at"], r["value"], r["value2"]))
    for v in out.values():
        v.sort()
    return out


def alerts_for(active: list[str], items: list[dict], ack: str | None) -> tuple[list, dict]:
    """The interaction rows the safety engine would have shown at signing (catalog pairs only), and the doctor's written reasons for the critical ones."""
    alerts, new = [], [find_drug(i["generic"]) for i in items if i["action"] == "start" and find_drug(i["generic"])]
    pool = [find_drug(g) for g in active if find_drug(g)]
    for n in new:
        for o in pool:
            if o.generic == n.generic:
                continue
            for ra, rb, sev, effect in INTERACTIONS:
                if (matches(n, ra) and matches(o, rb)) or (matches(n, rb) and matches(o, ra)):
                    alerts.append(Alert("INTERACTION", sev, n.generic, effect, o.generic, requires_ack=sev == "critical"))
                    break
    uniq = {a.key: a for a in alerts}
    return [a.as_dict() for a in uniq.values()], {k: (ack or DEFAULT_ACK) for k, a in uniq.items() if a.requires_ack}


def build_timeline(c, P, cons: list[dict]) -> list[dict]:
    today = date.today()
    meds: list[dict] = []
    for name, generic, dose, times, years, food in P["baseline"]:
        meds.append(dict(id=uuid.uuid4(), name=name, generic=generic, dose=dose, times=times, start=today - timedelta(days=int(years * 365.25)), end=None, food=food, note=None, by=P["idx"], created=None))

    def close(generic, day):
        for m in meds:
            if m["generic"] == generic and (m["end"] is None or m["end"] >= day):
                m["end"] = day

    for k in cons:
        day = k["when"].astimezone(TZ).date()
        for it in k["meds"]:
            if it["action"] == "stop":
                close(it["generic"], day)
                continue
            close(it["generic"], day)
            meds.append(dict(id=uuid.uuid4(), name=it["name"], generic=it["generic"], dose=it["dose_text"], times=it["times"], start=day,
                             end=day + timedelta(days=it["duration_days"] - 1) if it["duration_days"] else None, food=it["food"], note=it["instructions"], by=k["by"], created=k["when"]))
    for m in meds:
        m["status"] = "stopped" if m["end"] and m["end"] < today else "active"
    return meds


def medication_rows(c, meds):
    for m in meds:
        doc = c.docs[(m["by"] if isinstance(m["by"], int) else 0) % 5]
        food = {"after_food": "Take after food.", "before_food": "Take before food.", "empty_stomach": "Take on an empty stomach.", "with_food": "Take with food."}.get(m["food"])
        yield Medication(id=m["id"], patient_id=c.pid, name=m["name"], generic_name=m["generic"], dose_text=m["dose"] or "", times=m["times"], start_date=m["start"], end_date=m["end"],
                         instructions=(m["note"] or food or None), status=m["status"], source="doctor", created_by_user_id=doc.id, created_at=m["created"] or ago(c.now, 24),
                         stopped_at=at(m["end"], "09:00") if m["status"] == "stopped" else None)


def aud(c, ts, action, actor, role, rtype, rid=None, outcome="allow", details=None):
    c.audit.append(dict(ts=min(ts, c.now), actor_user_id=actor, actor_role=role, action=action, outcome=outcome, resource_type=rtype, resource_id=str(rid) if rid else None,
                        patient_id=c.pid, request_id=None, ip=None, details=details))


async def consults(c, P, vit_rows: list[dict], labs: list[dict]) -> list[dict]:
    s, docs, rng, idx = c.s, c.docs, c.rng, P["idx"]
    vi = index_vitals(vit_rows)
    cons = []
    for spec in sorted(P["consults"], key=lambda x: -x["m"]):
        when = workday(ago(c.now, spec["m"]), rng)
        cons.append(dict(spec, when=when, by=(idx + spec["by"]) % 5, id=uuid.uuid4(), end=when + timedelta(minutes=rng.randint(11, 19))))
    meds = build_timeline(c, P, cons)
    s.add_all(list(medication_rows(c, meds)))
    c.N["medicines"] += len(meds)
    rx_specs = [k for k in cons if k["meds"]]
    nums = (await s.execute(text("SELECT nextval('prescription_number_seq') FROM generate_series(1, :n)"), {"n": len(rx_specs)})).scalars().all() if rx_specs else []
    num_of = {k["id"]: n for k, n in zip(rx_specs, nums)}
    patient_name, first = c.puser.name, (c.puser.name.split() or ["there"])[0]
    rx_lang = P["lang"] if P["lang"] in LABELS else "en"
    renders, mem_texts, built = [], [], []
    for n, k in enumerate(cons):
        doc = docs[k["by"]]
        lines = story.transcript(k, P["lang"], P["sex"], vit_line(vi, k["when"]), rng)
        cobj = Consult(id=k["id"], patient_id=c.pid, doctor_user_id=doc.id, source="browser", language=P["lang"], status="ended", next_seq=len(lines) + 1, started_at=k["when"], ended_at=k["end"])
        s.add(cobj)
        for i, (sp, tx, lg, en) in enumerate(lines, 1):
            s.add(TranscriptSegment(consult_id=k["id"], seq=i, speaker=sp, text=tx, lang=lg, source="audio", engine="sarvam", speaker_by="voice", text_en=en, created_at=k["when"] + timedelta(seconds=i * 55)))
        items = [dict(name=m["name"], generic=m["generic"], dose_text=m["dose_text"], times=sorted(m["times"]), duration_days=m["duration_days"] or (90 if m["action"] == "start" and not m["prn"] else None),
                      food=m["food"], action=m["action"], instructions=m["instructions"], prn=m["prn"]) for m in k["meds"]]
        draft = {"complaints": k["cs"], "diagnosis": k["dx"], "medicines": [{**i, "source_text": i["name"], "matched": True, "needs_review": []} for i in items], "advice": k["adv"], "tests": k["tests"], "follow_up_days": k["fu"], "engine": "rules"}
        s.add(ConsultDraft(consult_id=k["id"], status="confirmed", edited=True, confirmed_by_user_id=doc.id, confirmed_at=k["end"], updated_at=k["end"], data=draft))
        s.add(Appointment(patient_id=c.pid, doctor_user_id=doc.id, starts_at=k["when"] - timedelta(minutes=rng.randint(0, 12)), status="done", reason=k["cs"][0][:190], created_at=k["when"] - timedelta(days=rng.randint(2, 9)), updated_at=k["end"]))
        s.add(AccessGrant(patient_id=c.pid, grantee_user_id=doc.id, scopes=["read", "write", "record"], source=rng.choice(["manual", "manual", "qr"]), granted_by_user_id=c.puser.id,
                          expires_at=k["when"] + timedelta(days=30), created_at=k["when"] - timedelta(hours=rng.randint(1, 20))))
        aud(c, k["when"] - timedelta(hours=1), "access.grant", c.puser.id, "patient", "access_grant", details={"grantee": doc.name, "scopes": ["read", "write", "record"]})
        aud(c, k["when"] - timedelta(minutes=3), "patient.read.brief", doc.id, "doctor", "brief")
        aud(c, k["when"], "consult.start", doc.id, "doctor", "consult", k["id"])
        aud(c, k["end"], "consult.end", doc.id, "doctor", "consult", k["id"])
        c.N["consults"] += 1
        c.N["transcript lines"] += len(lines)
        pend = None
        if k.get("proc"):
            name, finds = k["proc"]
            chk = ProcedureCheck(id=uuid.uuid4(), consult_id=k["id"], patient_id=c.pid, procedure=name, summary="stop" if any(f[1] == "stop" for f in finds) else "check", engine="rules", created_by=doc.id,
                                 coverage={"checked": ["medicines", "conditions", "allergies"]}, findings=[{"key": f[0], "severity": f[1], "message": f[2]} for f in finds], created_at=k["end"] - timedelta(minutes=4))
            s.add(chk)
            await s.flush()
            for f in finds:
                s.add(PatientFlag(check_id=chk.id, patient_id=c.pid, finding_key=f[0], question=f[3], language=P["lang"] if P["lang"] in ("en", "hi", "ml") else "en", procedure=name, answer=f[4],
                                  answered_at=k["end"] + timedelta(hours=rng.randint(2, 30)), created_at=k["end"] - timedelta(minutes=3)))
                c.N["patient questions"] += 1
        if n == len(cons) - 1 and idx in PENDING:
            pn, key, msg, q = PENDING[idx]
            chk = ProcedureCheck(id=uuid.uuid4(), consult_id=k["id"], patient_id=c.pid, procedure=pn, summary="check", engine="rules", created_by=doc.id, coverage={"checked": ["medicines", "conditions"]},
                                 findings=[{"key": key, "severity": "check", "message": msg}], created_at=k["end"])
            s.add(chk)
            await s.flush()
            s.add(PatientFlag(check_id=chk.id, patient_id=c.pid, finding_key=key, question=q, language="en", procedure=pn, created_at=k["end"]))
            c.N["patient questions (pending)"] += 1
        if not items:
            continue
        rid = uuid.uuid4()
        active = [m["generic"] for m in meds if m["start"] < k["when"].astimezone(TZ).date() and (m["end"] is None or m["end"] >= k["when"].astimezone(TZ).date())]
        al, acks = alerts_for(active, items, k.get("ack"))
        signed = k["end"] + timedelta(minutes=2)
        rx = Prescription(id=rid, number=f"NIR-{signed.year}-{num_of[k['id']]:06d}", patient_id=c.pid, doctor_user_id=doc.id, consult_id=k["id"], status="signed", diagnosis=k["dx"], advice=k["adv"],
                          follow_up_days=k["fu"], tests=k["tests"] or None, language=rx_lang, alerts=al, acknowledgements=acks or None, pdf_key=f"patients/{c.pid}/prescriptions/{rid}.pdf",
                          signed_at=signed, created_at=signed, updated_at=signed)
        its = [PrescriptionItem(id=uuid.uuid4(), prescription_id=rid, position=p, name=i["name"], generic=(find_drug(i["generic"]).generic if find_drug(i["generic"]) else None), dose_text=i["dose_text"], times=i["times"],
                                duration_days=i["duration_days"], food=i["food"], action=i["action"], instructions=i["instructions"], prn=i["prn"]) for p, i in enumerate(items)]
        s.add(rx)
        await s.flush()
        s.add_all(its)
        s.add(VisitSummary(patient_id=c.pid, prescription_id=rid, language="en", translated=False, created_at=signed, content=await visit_agent.build_content(rx, its, "en")))
        care = []
        for a in k["adv"]:
            care.append(CareItem(id=uuid.uuid4(), patient_id=c.pid, prescription_id=rid, kind="advice", text=a[:300], status="done" if (c.now - signed).days > 30 and rng.random() < 0.85 else ("dismissed" if (c.now - signed).days > 30 else "pending"), created_at=signed, updated_at=signed + timedelta(days=rng.randint(1, 20))))
        for t in k["tests"]:
            code = canon(t)
            hit = next((lb for lb in sorted(labs, key=lambda x: x["created_at"]) if lb["created_at"] >= signed and code and canon(lb["analyte"]) == code), None)
            st = ("done" if hit["status"] == "confirmed" else "received") if hit else ("dismissed" if (c.now - signed).days > 45 else "pending")
            care.append(CareItem(id=uuid.uuid4(), patient_id=c.pid, prescription_id=rid, kind="test", text=t[:300], code=code, due_on=signed + timedelta(days=7), status=st, lab_result_id=hit["id"] if hit else None,
                                 created_at=signed, updated_at=hit["created_at"] if hit else signed))
        if k["fu"]:
            later = any(o["when"] > signed and (o["when"] - signed).days <= k["fu"] + 25 for o in cons)
            due = signed + timedelta(days=k["fu"])
            care.append(CareItem(id=uuid.uuid4(), patient_id=c.pid, prescription_id=rid, kind="follow_up", text="Follow up with the doctor", due_on=due, status="done" if later else ("dismissed" if due < c.now - timedelta(days=14) else "pending"),
                                 created_at=signed, updated_at=due))
        s.add_all(care)
        c.N["care items"] += len(care)
        mstate = "draft" if n == len(cons) - 1 else ("sent" if n == len(cons) - 2 else ("read" if rng.random() < 0.88 else "sent"))
        body = wrapup.draft_text(first, rx, its, care)
        s.add(PatientMessage(patient_id=c.pid, doctor_user_id=doc.id, consult_id=k["id"], prescription_id=rid, title="Your visit summary", body=body, kind="followup", status=mstate, agent_assisted=True, edited=mstate != "draft",
                             created_at=k["end"] + timedelta(minutes=5), sent_at=None if mstate == "draft" else k["end"] + timedelta(hours=1), read_at=k["end"] + timedelta(hours=rng.randint(2, 20)) if mstate == "read" else None))
        c.N["messages"] += 1
        names = [patient_name, doc.name]
        clean = lambda x, nm=names, w=k["when"]: deidentify(str(x), nm, w)  # noqa: E731
        summ = wrapup.build_summary(draft, rx, its, clean)
        mem_texts.append(wrapup.render(summ, wrapup._band(c.patient)))
        built.append((k, doc, summ, rid))
        aud(c, signed, "prescription.sign", doc.id, "doctor", "prescription", rid, details={"number": rx.number, "alerts": len(al), "acknowledged": len(acks)})
        if mstate != "draft":
            aud(c, k["end"] + timedelta(hours=1), "message.send", doc.id, "doctor", "patient_message", details={"kind": "followup", "agent_assisted": True})
        renders.append((rx, its, doc))
        c.N["prescriptions signed"] += 1
    vecs = await embed.embed(mem_texts)
    for (k, doc, summ, rid), tx, v in zip(built, mem_texts, vecs):
        s.add(CaseMemory(doctor_user_id=doc.id, patient_id=c.pid, consult_id=k["id"], summary=summ, text=tx, embedding=v, created_at=k["end"] + timedelta(minutes=6)))
        c.N["case memories"] += 1

    def render(rx, its, doc):
        view = SimpleNamespace(number=rx.number, signed_at=rx.signed_at, created_at=rx.created_at, advice=rx.advice, diagnosis=rx.diagnosis, follow_up_days=rx.follow_up_days)
        return rxpdf.render(rx=view, items=its, patient=c.patient, patient_name=patient_name, doctor_name=doc.name, lang=rx_lang, translated_note=False, doctor_reg=regs.get(doc.id))

    regs = {d.id: await s.scalar(select(StaffProfile.registration_no).where(StaffProfile.user_id == d.id)) for d in {r[2].id: r[2] for r in renders}.values()}
    pdfs_ = await asyncio.gather(*(asyncio.to_thread(render, *r) for r in renders))
    try:
        await asyncio.gather(*(asyncio.to_thread(storage.client().put_object, Bucket=get_settings().s3_bucket, Key=r[0].pdf_key, Body=b, ContentType="application/pdf") for r, b in zip(renders, pdfs_)))
    except Exception as exc:
        raise RuntimeError(f"file storage failed ({type(exc).__name__}); nothing was written for this patient") from exc
    c.uploaded += [r[0].pdf_key for r in renders]
    return cons, meds


def extras(c, P, cons: list[dict]) -> None:
    """Upcoming and missed appointments, current and revoked consent, reminders from the doctor, uploads and lab confirmations in the audit trail."""
    s, docs, rng, idx = c.s, c.docs, c.rng, P["idx"]
    for days, hhmm, reason, by in P["upcoming"]:
        d = (c.now + timedelta(days=days)).astimezone(TZ).date()
        while d.weekday() >= 5:
            d += timedelta(days=1)
        s.add(Appointment(patient_id=c.pid, doctor_user_id=docs[(idx + by) % 5].id, starts_at=at(d, hhmm), status="booked", reason=reason, created_at=c.now - timedelta(days=rng.randint(1, 6))))
        c.N["appointments upcoming"] += 1
    for status, m, reason in (("no_show", 15.5, "Follow up"), ("cancelled", 7.5, "Review"), ("no_show", 3.8, "Blood test review")):
        w = workday(ago(c.now, m), rng)
        s.add(Appointment(patient_id=c.pid, doctor_user_id=docs[idx].id, starts_at=w, status=status, reason=reason, created_at=w - timedelta(days=5), updated_at=w))
    for off, days, scopes, ago_days in ((0, 90, ["read", "write", "record"], 12), (1, 60, ["read", "write", "record"], 9), (2, 30, ["read"], 6)):
        doc = docs[(idx + off) % 5]
        s.add(AccessGrant(patient_id=c.pid, grantee_user_id=doc.id, scopes=scopes, source="manual", granted_by_user_id=c.puser.id, expires_at=c.now + timedelta(days=days), created_at=c.now - timedelta(days=ago_days)))
        aud(c, c.now - timedelta(days=ago_days), "access.grant", c.puser.id, "patient", "access_grant", details={"grantee": doc.name, "scopes": scopes})
    old = docs[(idx + 3) % 5]
    s.add(AccessGrant(patient_id=c.pid, grantee_user_id=old.id, scopes=["read"], source="manual", granted_by_user_id=c.puser.id, expires_at=ago(c.now, 3), created_at=ago(c.now, 5), revoked_at=ago(c.now, 4)))
    aud(c, ago(c.now, 4), "access.revoke", c.puser.id, "patient", "access_grant", details={"grantee": old.name})
    for n, (title, body, kind) in enumerate(story.REMINDERS):
        w = ago(c.now, 20 - n * 5.3 + rng.uniform(-1, 1))
        st = "read" if n < 3 else "sent"
        doc = docs[idx]
        s.add(PatientMessage(patient_id=c.pid, doctor_user_id=doc.id, title=title, body=body, kind=kind, status=st, created_at=w, sent_at=w + timedelta(minutes=2), read_at=w + timedelta(hours=5) if st == "read" else None, edited=True))
        aud(c, w, "message.send", doc.id, "doctor", "patient_message", details={"kind": kind})
        c.N["messages"] += 1
    for when, fname, did in getattr(c, "audit_docs", []):
        aud(c, when, "patient.write.documents", c.puser.id, "patient", "documents", did, details={"filename": fname})
    for when, an in c.lab_meta[::6]:
        aud(c, when, "patient.write.labs", docs[idx].id, "doctor", "labs", details={"analyte": an, "action": "confirm"})
    for k in cons:  # ordinary reads around each visit
        for _ in range(rng.randint(1, 3)):
            aud(c, k["when"] + timedelta(minutes=rng.randint(1, 15)), rng.choice(["patient.read.vitals", "patient.read.medications", "patient.read.labs", "patient.read.documents"]), docs[k["by"]].id, "doctor", "patient")
