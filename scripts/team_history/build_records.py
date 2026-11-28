"""Per patient bulk inserts: profile, allergies, conditions, vitals, doses, labs and uploaded documents (with their PDFs)."""
import asyncio
import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import insert

from app import storage
from app.config import get_settings
from app.models import Allergy, Condition, DoseEvent, Document, LabResult, Patient, Vital
from scripts.team_history import gen, pdfs
from scripts.team_history.gen import TZ, ago, flag_for, workday

CHUNK = 2000


async def bulk(s, model, rows: list[dict]) -> None:
    for i in range(0, len(rows), CHUNK):
        await s.execute(insert(model), rows[i:i + CHUNK])


def profile(c, P) -> None:
    pt: Patient = c.patient
    pt.date_of_birth = date.today() - timedelta(days=int(P["age"] * 365.25) + 97 + P["idx"] * 41)
    pt.sex, pt.blood_group, pt.height_cm, pt.weight_kg = P["sex"], P["bg"], P["height"], P["weight"]
    pt.onboarding_done = True
    c.puser.preferred_language = P["lang"]


def history(c, P) -> None:
    uid = c.puser.id
    for sub, reaction, sev, mo in P["allergies"]:
        c.s.add(Allergy(patient_id=c.pid, substance=sub, reaction=reaction, severity=sev, created_by_user_id=uid, created_at=ago(c.now, min(mo, 23.5))))
        c.N["allergies"] += 1
    for name, yrs, status, notes in P["conditions"]:
        c.s.add(Condition(patient_id=c.pid, name=name, status=status, since=date.today() - timedelta(days=int(yrs * 365.25)), notes=notes, created_by_user_id=uid, created_at=ago(c.now, min(yrs * 12, 23))))
        c.N["conditions"] += 1


async def vitals_and_doses(c, P) -> list[dict]:
    rows = gen.vitals_rows(c.pid, P["idx"], P["vit"], c.now, c.rng)
    await bulk(c.s, Vital, rows)
    c.N["vitals"] += len(rows)
    return rows


async def doses(c, P, meds: list[dict]) -> None:
    rows = []
    for m in meds:
        adh = min(max(P["adh"].get(m["generic"], P["adh_default"]) + c.rng.uniform(-0.04, 0.04), 0.7), 0.97)
        rows += gen.dose_rows(c.pid, m["id"], m["times"], m["start"], m["end"], adh, c.now, c.rng)
    await bulk(c.s, DoseEvent, rows)
    c.N["dose events"] += len(rows)
    c.N["_taken"] += sum(r["status"] == "taken" for r in rows)


def _pt(c, P) -> dict:
    return dict(name=c.puser.name, age=P["age"], sex=P["sex"], uhid="NP-" + str(c.pid)[:8].upper(), n=P["idx"] + 1)


async def labs_and_documents(c, P) -> list[dict]:
    """Confirmed lab rows from the panel draws, a few Draft rows from the newest upload, and 6 to 10 PDFs. Returns the lab rows for the care plan."""
    doctor = c.docs[P["idx"]]
    draws = [d for pn in P["panels"] for d in gen.lab_draws(pn, c.now, c.rng)]
    p, jobs, docs_rows, labs = _pt(c, P), [], [], []
    linked: dict[int, uuid.UUID] = {}
    chosen: set[int] = set()

    def new_doc(title, when, data, note) -> uuid.UUID:
        did = uuid.uuid4()
        key = f"patients/{c.pid}/documents/{did}"
        jobs.append((key, data))
        created = min(when + timedelta(hours=3), c.now - timedelta(minutes=30))
        docs_rows.append(dict(id=did, patient_id=c.pid, filename=title[:180] + ".pdf", mime="application/pdf", size=len(data), s3_key=key, status="processed", note=note,
                              uploaded_by_user_id=c.puser.id, created_at=created))
        return did

    lang = P["lang"] if P["lang"] in ("hi", "ml", "ta", "mr") else "en"
    renders = []
    for spec in P["docs"]:
        k = spec["kind"]
        if k == "lab_draft":
            when = c.now - timedelta(days=P["draft"]["m_days"])
            vals = [dict(analyte=a, value=v, unit=u or None, lo=lo, hi=hi, flag=flag_for(v, lo, hi)) for a, v, u, lo, hi in P["draft"]["values"]]
            renders.append((spec, when, vals, lambda sp=spec, w=when, v=vals: pdfs.lab_report(p, sp, w, v, doctor.name)))
        elif k == "lab":
            cand = [(abs(d["m"] - spec["m"]), i) for i, d in enumerate(draws) if d["panel"] == spec["panel"] and i not in chosen]
            _, i = min(cand)
            chosen.add(i)
            d = draws[i]
            renders.append((spec, d["when"], d["values"], lambda sp=spec, w=d["when"], v=d["values"]: pdfs.lab_report(p, sp, w, v, doctor.name), i))
        else:
            when = workday(ago(c.now, spec["m"]), c.rng, 10, 17)
            fn = dict(discharge=lambda sp=spec, w=when: pdfs.discharge(p, sp, w, doctor.name), radiology=lambda sp=spec, w=when: pdfs.radiology(p, sp, w, doctor.name),
                      rx_copy=lambda sp=spec, w=when: pdfs.rx_copy(p, sp, w, lang), vaccine=lambda sp=spec, w=when: pdfs.vaccine(p, sp, w), insurance=lambda sp=spec, w=when: pdfs.insurance(p, sp, w))[k]
            renders.append((spec, when, None, fn))
    pdf_bytes = await asyncio.gather(*(asyncio.to_thread(r[3]) for r in renders))
    for r, data in zip(renders, pdf_bytes):
        spec, when, vals = r[0], r[1], r[2]
        if spec["kind"] == "lab_draft":
            did = new_doc(spec["title"], when, data, f"{len(vals)} draft result(s) found. A clinician must confirm them.")
            for v in vals:
                labs.append(dict(id=uuid.uuid4(), patient_id=c.pid, document_id=did, analyte=v["analyte"], value=v["value"], unit=v["unit"], ref_low=v["lo"], ref_high=v["hi"], flag=v["flag"], status="draft",
                                 confirmed_by_user_id=None, confirmed_at=None, created_at=when + timedelta(hours=3, minutes=5)))
        elif spec["kind"] == "lab":
            did = new_doc(spec["title"], when, data, f"{len(vals)} result(s) read from this report and confirmed by a doctor.")
            linked[r[4]] = did
        else:
            new_doc(spec["title"], when, data, "No lab values were found in this file.")
    for i, d in enumerate(draws):
        conf = workday(d["when"] + timedelta(days=1), c.rng, 9, 17)
        for v in d["values"]:
            labs.append(dict(id=uuid.uuid4(), patient_id=c.pid, document_id=linked.get(i), analyte=v["analyte"], value=v["value"], unit=v["unit"], ref_low=v["lo"], ref_high=v["hi"], flag=v["flag"],
                             status="confirmed", confirmed_by_user_id=doctor.id, confirmed_at=min(conf, c.now - timedelta(hours=1)), created_at=d["when"]))
    try:  # files first: if storage is down nothing is written to the database
        await asyncio.gather(*(asyncio.to_thread(storage.client().put_object, Bucket=get_settings().s3_bucket, Key=k, Body=b, ContentType="application/pdf") for k, b in jobs))
    except Exception as exc:
        raise RuntimeError(f"file storage failed ({type(exc).__name__}); nothing was written for this patient") from exc
    c.uploaded += [k for k, _ in jobs]
    await bulk(c.s, Document, docs_rows)
    await bulk(c.s, LabResult, labs)
    c.N["documents (PDF)"] += len(docs_rows)
    c.N["labs confirmed"] += sum(r["status"] == "confirmed" for r in labs)
    c.N["labs draft"] += sum(r["status"] == "draft" for r in labs)
    c.audit_docs = [(r["created_at"], r["filename"], r["id"]) for r in docs_rows]
    c.lab_meta = [(r["confirmed_at"], r["analyte"]) for r in labs if r["status"] == "confirmed"]
    return labs
