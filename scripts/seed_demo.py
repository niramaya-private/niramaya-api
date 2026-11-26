"""Optional demo data: fills the 15 team accounts with a lively, clearly synthetic Indian clinic so every screen has something to show.

  docker compose exec -T api python -m scripts.seed_demo           # fills the database (does nothing if the demo is already there)
  docker compose exec -T api python -m scripts.seed_demo --wipe    # empties everything first (scripts.reset_team), then fills

Local stack only. Synthetic data only. The extra patients (demo.patientN@niramaya.demo) exist only after this runs.
Dates are relative to now. No email, push or Telegram message is sent. The desk device is a demo row, not a real ESP32."""
import asyncio
import random
import secrets
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, update

from app import graph, graph_sync
from app.agents import visit as visit_agent
from app.audit.service import add_audit
from app.bootstrap import TEAM, ensure_team, plus
from app.careplan import service as careplan
from app.consults import wrapup
from app.core.crypto import encrypt
from app.core.errors import AppError
from app.db import SessionLocal, init_db, utcnow
from app.kb.service import embed_one
from app.messages import service as msg
from app.models import (AccessGrant, Allergy, Appointment, Approval, AuditLog, BreakGlass, CareItem, CaseMemory, Condition, Consult, ConsultDraft, Device, DoseEvent,
                        LabResult, Medication, Patient, PatientBodyArea, PatientFlag, PatientMessage, Prescription, ProcedureCheck, StaffProfile, TranscriptSegment,
                        User, VisitSummary, Vital, KbEntry, Department)
from app.prescriptions import service as rxsvc
from app.clinical.vitals import SPEC
from scripts.reset_team import wipe

TZ = ZoneInfo("Asia/Kolkata")
N = Counter()
now = utcnow()
rng = random.Random(2026)
ACK = "Reviewed with the patient, benefit outweighs risk (demo data)."

# idx, name, language, age, sex, blood group, allergies [(substance, reaction, severity)], conditions [(name, years)], active medicines, vitals profile
# medicine: (name, generic, dose, times, adherence 0..1). profile: hr, bp(sys, dia), glucose, steps, sleep, stale days, none, last_bp, last_glucose, extra
PATIENTS = [
    (0, "Om Rajpal", "en", 49, "male", "O+", [("Sulfa drugs", "Rash", "mild")], [("Type 2 diabetes", 7), ("Hypertension", 5)],
     [("Metformin", "metformin", "500 mg", ["08:00", "20:00"], 0.92), ("Amlodipine", "amlodipine", "5 mg", ["09:00"], 0.9), ("Atorvastatin", "atorvastatin", "10 mg", ["21:00"], 0.85)],
     dict(hr=76, bp=(136, 86), glu=150, steps=6200, sleep=6.4, last_glu=190)),
    (1, "Jasleen Kaur", "hi", 29, "female", "A+", [("Dust mites", "Sneezing", "mild")], [("Hypothyroidism", 3)],
     [("Thyronorm", "levothyroxine", "50 mcg", ["07:00"], 1.0)], dict(hr=72, bp=(112, 72), glu=None, steps=8900, sleep=7.1)),
    (2, "Jasvin Taneja", "en", 58, "male", "B+", [("Latex", "Hives", "moderate")], [("Atrial fibrillation", 4)],
     [("Warfarin", "warfarin", "3 mg", ["20:00"], 0.97)], dict(hr=84, bp=(128, 80), glu=None, steps=4300, sleep=6.0, stale=3)),
    (3, "Mudrika Kumawat", "ml", 67, "female", "AB+", [("Penicillin", "Anaphylaxis", "severe")], [("CKD stage 3", 3), ("Hypertension", 12), ("Type 2 diabetes", 15)],
     [("Telmisartan", "telmisartan", "40 mg", ["09:00"], 0.6), ("Glimepiride", "glimepiride", "1 mg", ["08:00"], 0.55)],
     dict(hr=80, bp=(142, 90), glu=168, steps=2900, sleep=5.6, last_bp=(150, 96))),
    (4, "Dhruv Gupta", "hi", 19, "male", "O-", [], [("Asthma", 10)],
     [("Montair", "montelukast", "10 mg", ["21:00"], 0.8)], dict(hr=70, none=True)),
    (5, "Demo Kavita Menon", "ml", 38, "female", "B+", [], [], [], dict(hr=88, bp=(118, 76), glu=None, steps=7000, sleep=6.8, temp=38.6)),
    (6, "Demo Arjun Pillai", "en", 15, "male", "A+", [], [("Asthma", 6)], [("Asthalin", "salbutamol", "100 mcg", ["08:00", "20:00"], 0.7)],
     dict(hr=82, bp=(108, 68), glu=None, steps=9800, sleep=8.2, spo2=95)),
    (7, "Demo Lakshmi Iyer", "ta", 71, "female", "O+", [("Sulfa drugs", "Rash", "moderate")], [("Hypertension", 9), ("Hypothyroidism", 6)],
     [("Losar", "losartan", "50 mg", ["09:00"], 0.88), ("Eltroxin", "levothyroxine", "75 mcg", ["07:00"], 0.8)], dict(hr=74, bp=(138, 84), glu=None, steps=3100, sleep=6.1)),
    (8, "Demo Ramesh Yadav", "hi", 45, "male", "A-", [], [("Gastritis", 1)], [("Pantocid", "pantoprazole", "40 mg", ["07:30"], 0.75)], dict(hr=78, bp=(126, 82), glu=None, steps=5200, sleep=6.9)),
    (9, "Demo Anita Devi", "hi", 55, "female", "B-", [], [("Type 2 diabetes", 4)], [("Glycomet", "metformin", "500 mg", ["08:00", "20:00"], 0.65)],
     dict(hr=79, bp=(130, 84), glu=172, steps=4500, sleep=6.2)),
    (10, "Demo Suresh Nair", "ml", 63, "male", "O+", [], [("Hypertension", 8)], [("Telma", "telmisartan", "40 mg", ["09:00"], 0.95)], dict(hr=73, bp=(134, 84), glu=None, steps=5600, sleep=6.6)),
    (11, "Demo Meenakshi Sundaram", "ta", 82, "female", "A+", [], [("Hypertension", 20), ("Osteoarthritis", 10)],
     [("Amlokind", "amlodipine", "5 mg", ["09:00"], 0.45), ("Shelcal", "calcium carbonate", "500 mg", ["14:00", "21:00"], 0.4)], dict(hr=68, bp=(146, 88), glu=None, steps=1500, sleep=5.2)),
    (12, "Demo Aarav Singh", "en", 8, "male", "B+", [], [], [], dict(hr=92, bp=(100, 62), glu=None, steps=11000, sleep=9.5)),
    (13, "Demo Farida Khan", "hi", 26, "female", "O+", [], [], [], dict(hr=77, bp=(110, 70), glu=None, steps=7500, sleep=7.4)),
    (14, "Demo Vikram Chauhan", "en", 41, "male", "AB-", [], [("Hypertension", 2)], [("Cardace", "ramipril", "5 mg", ["09:00"], 0.9)], dict(hr=75, bp=(132, 84), glu=None, steps=6800, sleep=6.5)),
]
# Om's grants: idx -> (hours until expiry, scopes)
RW, RWR = ["read", "write"], ["read", "write", "record"]
GRANTS = {0: (24 * 90, RWR), 1: (24 * 30, RWR), 2: (24 * 7, RWR), 3: (24 * 30, RWR), 4: (2, RWR), 5: (24, RWR), 6: (24 * 14, RWR), 7: (24 * 7, RWR), 8: (24 * 30, RWR),
          9: (24, RWR), 10: (24, RWR), 11: (24 * 60, RWR), 12: (24 * 7, RW), 13: (-48, RWR)}
OTHER = {1: [0, 5, 6], 2: [2, 3, 7], 3: [4, 8, 9], 4: [1, 10, 11]}  # team doctor number -> patients they also see
# ended consults: patient, days ago, complaints, diagnosis, medicines (name, generic, dose, times, days, food), advice, tests, follow up days
CONSULTS = [
    (0, 42, ["High sugar readings", "Tired in the evening"], ["Type 2 diabetes, review"], [("Metformin", "metformin", "500 mg", ["08:00", "20:00"], 90, "after_food"), ("Atorvastatin", "atorvastatin", "10 mg", ["21:00"], 90, None)],
     ["Walk 30 minutes daily", "Cut down sweets and white rice"], ["HbA1c", "Fasting glucose"], 30),
    (3, 35, ["Swelling in feet", "Headache in the morning"], ["Hypertension with CKD stage 3"], [("Telmisartan", "telmisartan", "40 mg", ["09:00"], 60, None)],
     ["Low salt diet", "Avoid painkillers like ibuprofen"], ["Serum creatinine"], 21),
    (2, 28, ["Routine warfarin follow up"], ["Atrial fibrillation on warfarin"], [("Warfarin", "warfarin", "3 mg", ["20:00"], 30, None)],
     ["Take warfarin at the same time every night", "Report any bleeding at once"], ["INR"], 28),
    (1, 24, ["Tired, feeling cold", "Weight gain"], ["Hypothyroidism"], [("Thyronorm", "levothyroxine", "50 mcg", ["07:00"], 60, "empty_stomach")],
     ["Take the tablet 30 minutes before breakfast"], ["TSH"], 42),
    (5, 20, ["Fever for 3 days", "Body ache", "Headache"], ["Viral fever, rule out dengue"], [("Paracetamol", "paracetamol", "500 mg", ["08:00", "14:00", "20:00"], 5, "after_food")],
     ["Drink plenty of fluids", "Rest at home"], ["CBC", "Dengue NS1"], 3),
    (6, 14, ["Wheeze at night", "Cough after exercise"], ["Mild asthma flare"], [("Montair", "montelukast", "10 mg", ["21:00"], 30, None), ("Asthalin", "salbutamol", "100 mcg", ["08:00", "20:00"], 14, None)],
     ["Rinse the mouth after the inhaler", "Avoid dust and cold drinks"], [], 14),
    (7, 9, ["Dry cough", "Sore throat"], ["Upper respiratory infection"], [("Azithral", "azithromycin", "500 mg", ["08:00"], 3, "after_food"), ("Cetzine", "cetirizine", "10 mg", ["21:00"], 5, None)],
     ["Warm water gargles"], [], 7),
    (8, 6, ["Burning in the stomach", "Bloating after meals"], ["Gastritis"], [("Pantocid", "pantoprazole", "40 mg", ["07:30"], 14, "empty_stomach"), ("Domstal", "domperidone", "10 mg", ["08:00", "14:00", "20:00"], 5, "before_food")],
     ["Avoid spicy and oily food", "Eat small meals"], [], 14),
    (0, 3, ["Home BP running high"], ["Hypertension, review"], [("Amlodipine", "amlodipine", "5 mg", ["09:00"], 30, None)], ["Keep a home BP log for two weeks"], [], 14),
]
LABS = [  # patient, analyte, value, unit, low, high, flag, confirmed
    (0, "HbA1c", 7.8, "%", 4.0, 5.6, "high", True), (0, "Fasting glucose", 142, "mg/dL", 70, 99, "high", True), (0, "LDL", 118, "mg/dL", 0, 100, "high", True),
    (3, "Creatinine", 1.8, "mg/dL", 0.6, 1.2, "high", True), (3, "Urea", 48, "mg/dL", 15, 40, "high", True),
    (2, "INR", 2.6, "", 2.0, 3.0, "normal", True), (2, "Creatinine", 1.0, "mg/dL", 0.6, 1.2, "normal", True),
    (1, "TSH", 6.8, "mIU/L", 0.4, 4.0, "high", False), (1, "Hemoglobin", 11.2, "g/dL", 12.0, 15.5, "low", False),
    (5, "WBC", 3.4, "x10^3/uL", 4.0, 11.0, "low", False), (5, "Platelets", 118, "x10^3/uL", 150, 410, "low", False), (8, "SGPT", 62, "U/L", 7, 55, "high", False),
]
KB = [
    ("Fever above 3 days", "rule", ["fever", "dengue"], "If fever lasts more than 3 days, order CBC and dengue NS1 before starting antibiotics. Recheck platelets daily if NS1 is positive."),
    ("Diabetic with creatinine above 1.5", "rule", ["diabetes", "kidney"], "If a diabetic patient has creatinine above 1.5 mg/dL, review the metformin dose and check eGFR before the next refill."),
    ("Anticoagulant before a procedure", "protocol", ["warfarin", "procedure"], "Before any procedure on a patient taking warfarin, check the latest INR and write a hold plan with the treating doctor. Never stop it without that plan."),
    ("Severe penicillin allergy", "rule", ["allergy", "antibiotic"], "With a severe penicillin allergy avoid all penicillins and use caution with cephalosporins. A macrolide is the usual choice for mild infections."),
    ("Hypertension follow up", "protocol", ["hypertension"], "Ask for a home BP log for two weeks. If the average is above 140/90 review the dose. Advise low salt and daily walking."),
    ("Asthma inhaler technique", "note", ["asthma"], "Check inhaler technique at every visit. Rinse the mouth after a steroid inhaler. Ask about night time symptoms."),
    ("Children paracetamol dose", "protocol", ["paediatrics", "fever"], "Paracetamol for children is 15 mg per kg per dose, at most four doses a day. Always dose by weight."),
    ("Levothyroxine timing", "note", ["thyroid"], "Take levothyroxine on an empty stomach 30 minutes before breakfast, 4 hours apart from calcium or iron. Recheck TSH after 6 to 8 weeks."),
]


def aud(s, action, outcome="allow", ts=None, **kw):
    """add_audit, then move the row to the time it represents."""
    add_audit(s, action, outcome, **kw)
    if ts is not None:
        [o for o in s.new if isinstance(o, AuditLog)][-1].ts = ts


def at(day: date, hhmm: str) -> datetime:
    return datetime.combine(day, time.fromisoformat(hhmm), tzinfo=TZ)


async def user(s, ident, role, name, lang="en") -> User:
    u = await s.scalar(select(User).where(User.identifier == ident))
    if u is None:
        u = User(identifier=ident, kind="email", role=role, name=name, preferred_language=lang)
        s.add(u)
        await s.flush()
        N["users"] += 1
    return u


async def people(s):
    await ensure_team(s, only_if_empty=False)
    docs = [await s.scalar(select(User).where(User.identifier == plus(e, "doctor"))) for _, e in TEAM]
    adms = [await s.scalar(select(User).where(User.identifier == plus(e, "admin"))) for _, e in TEAM]
    pats, pus = [], []
    for idx, name, lang, age, sex, bg, *_ in PATIENTS:
        u = await s.scalar(select(User).where(User.identifier == plus(TEAM[idx][1], "patient"))) if idx < 5 else await user(s, f"demo.patient{idx - 4}@niramaya.demo", "patient", name, lang)
        u.preferred_language = lang
        p = await s.scalar(select(Patient).where(Patient.user_id == u.id))
        if p is None:
            p = Patient(user_id=u.id)
            s.add(p)
        p.date_of_birth, p.sex, p.blood_group = date.today() - timedelta(days=age * 365 + 120), sex, bg
        await s.flush()
        pats.append(p)
        pus.append(u)
    return docs, adms, pats, pus


async def staff(s, docs):
    depts = {}
    for n in ("General Medicine", "Cardiology", "Endocrinology"):
        d = await s.scalar(select(Department).where(Department.name == n)) or Department(name=n)
        s.add(d)
        await s.flush()
        depts[n] = d.id
    info = [("General Physician", "General Medicine", ["en", "hi"]), ("Cardiologist", "Cardiology", ["en", "hi", "ta"]), ("Endocrinologist", "Endocrinology", ["en", "ml"]),
            ("General Physician", "General Medicine", ["en", "hi"]), ("Paediatrician", "General Medicine", ["en", "hi"])]
    for d, (spec, dep, langs), i in zip(docs, info, range(5)):
        if await s.get(StaffProfile, d.id) is None:
            s.add(StaffProfile(user_id=d.id, registration_no=f"DEMO-{10000 + i}", specialty=spec, department_id=depts[dep], languages=langs))


def grants(s, docs, pats, pus):
    om = docs[0]
    for idx, (hours, scopes) in GRANTS.items():
        created = min(now - timedelta(days=10), now + timedelta(hours=hours) - timedelta(days=3))
        s.add(AccessGrant(patient_id=pats[idx].id, grantee_user_id=om.id, scopes=scopes, source="manual", granted_by_user_id=pus[idx].id, expires_at=now + timedelta(hours=hours), created_at=created))
        aud(s, "access.grant", ts=created, actor_user_id=pus[idx].id, actor_role="patient", resource_type="access_grant", patient_id=pats[idx].id, details={"grantee": om.name, "scopes": scopes})
        N["access grants"] += 1
    for di, idxs in OTHER.items():
        for idx in idxs:
            s.add(AccessGrant(patient_id=pats[idx].id, grantee_user_id=docs[di].id, scopes=RWR, source="manual", granted_by_user_id=pus[idx].id, expires_at=now + timedelta(days=rng.choice([3, 14, 30])), created_at=now - timedelta(days=4)))
            N["access grants"] += 1


async def sign(s, rx, items):
    try:
        return await rxsvc.sign(s, rx, items, {})
    except AppError as e:
        if e.code != "SAFETY_ACK_REQUIRED":
            raise
        return await rxsvc.sign(s, rx, items, {d["key"]: ACK for d in e.details})


async def consults(s, docs, pats, pus):
    om, ids = docs[0], []
    for pi, days, complaints, diag, meds, advice, tests, fu in CONSULTS:
        started = now - timedelta(days=days, hours=rng.randint(1, 5))
        ended = started + timedelta(minutes=rng.randint(11, 19))
        pu = pus[pi]
        c = Consult(patient_id=pats[pi].id, doctor_user_id=om.id, source="browser", language=pu.preferred_language, status="ended", started_at=started, ended_at=ended, next_seq=5)
        s.add(c)
        await s.flush()
        lines = [("doctor", "What brings you in today?"), ("patient", ", ".join(complaints) + "."), ("doctor", f"This looks like {diag[0].lower()}. I will prescribe " + ", ".join(m[0] for m in meds) + "."), ("patient", "Okay, thank you doctor.")]
        for i, (sp, tx) in enumerate(lines, 1):
            s.add(TranscriptSegment(consult_id=c.id, seq=i, speaker=sp, text=tx, lang="en", source="audio", engine="sarvam", created_at=started + timedelta(minutes=i * 2)))
        items = [{"name": m[0], "generic": m[1], "dose_text": m[2], "times": m[3], "duration_days": m[4], "food": m[5], "action": "start"} for m in meds]
        s.add(ConsultDraft(consult_id=c.id, status="confirmed", edited=True, confirmed_by_user_id=om.id, confirmed_at=ended, updated_at=ended,
                           data={"complaints": complaints, "diagnosis": diag, "medicines": items, "advice": advice, "tests": tests, "follow_up_days": fu, "engine": "rules"}))
        rx = Prescription(patient_id=pats[pi].id, doctor_user_id=om.id, consult_id=c.id, diagnosis=diag, advice=advice, tests=tests or None, follow_up_days=fu, language="en")
        s.add(rx)
        await s.flush()
        rxsvc.fill_items(s, rx, items)
        await s.flush()
        rx, its = await rxsvc.load(s, rx.id)
        await sign(s, rx, its)
        rx.signed_at = rx.created_at = rx.updated_at = ended + timedelta(minutes=2)
        await careplan.create_items(s, rx)
        lines_en, meds_en = visit_agent.english_lines(rx, its)
        s.add(VisitSummary(patient_id=rx.patient_id, prescription_id=rx.id, language="en", translated=False, created_at=rx.signed_at, content={"lines": lines_en, "lines_local": lines_en, "medicines": meds_en, "number": rx.number}))
        await s.execute(update(CareItem).where(CareItem.prescription_id == rx.id).values(created_at=rx.signed_at, updated_at=rx.signed_at))
        aud(s, "prescription.sign", ts=rx.signed_at, actor_user_id=om.id, actor_role="doctor", resource_type="prescription", resource_id=str(rx.id), patient_id=pats[pi].id, details={"number": rx.number, "alerts": len(rx.alerts or []), "acknowledged": len(rx.acknowledgements or {})})
        aud(s, "consult.end", ts=ended, actor_user_id=om.id, actor_role="doctor", resource_type="consult", resource_id=str(c.id), patient_id=pats[pi].id)
        ids.append((c.id, pi, started, ended))
        N["ended consults"] += 1
        N["prescriptions signed"] += 1
    # signing started the medicines on the patient: replace them with the controlled list below
    await s.execute(delete(Medication).where(Medication.source == "doctor", Medication.created_by_user_id == om.id))
    return ids


async def active_consults(s, docs, pats):
    om = docs[0]
    spec = [(9, 12, "en", [("patient", "Doctor, I have had fever for three days and my body is aching."), ("doctor", "Any cough or vomiting? Did you take any medicine?"),
                                              ("patient", "No cough. I took paracetamol 500 mg two times a day."), ("doctor", "I will order a CBC and a dengue NS1 test.")],
             {"complaints": ["fever for 3 days", "body ache"], "diagnosis": [], "tests": ["CBC", "Dengue NS1"], "advice": ["Drink plenty of fluids"], "follow_up_days": 3,
              "medicines": [{"name": "Paracetamol", "generic": "paracetamol", "dose_text": "500 mg", "times": ["08:00", "14:00", "20:00"], "duration_days": 5, "food": "after_food", "action": "start", "source_text": "paracetamol 500 mg", "matched": True, "needs_review": []}]}),
            (10, 31, "hi", [("patient", "डॉक्टर साहब, पिछले हफ्ते से सिर में दर्द और चक्कर आ रहे हैं।"), ("doctor", "Did you check your blood pressure at home?"),
                            ("patient", "हाँ, कल 150 बटा 95 था।"), ("doctor", "Let us continue telmisartan and check again in a week.")],
             {"complaints": ["headache", "dizziness"], "diagnosis": ["Hypertension, review"], "tests": [], "advice": ["Keep a home BP log"], "follow_up_days": 7, "medicines": []})]
    for n, (pi, mins, lang, lines, draft) in enumerate(spec):
        started = now - timedelta(minutes=mins)
        live = n == 0  # a doctor sees one patient at a time: one consult is in progress, the other was just finished
        c = Consult(patient_id=pats[pi].id, doctor_user_id=om.id, source="browser", language=lang, status="active" if live else "ended", started_at=started,
                    ended_at=None if live else now - timedelta(minutes=8), next_seq=len(lines) + 1)
        s.add(c)
        await s.flush()
        for i, (sp, tx) in enumerate(lines, 1):
            s.add(TranscriptSegment(consult_id=c.id, seq=i, speaker=sp, text=tx, lang="hi" if any("ऀ" <= ch <= "ॿ" for ch in tx) else "en", source="audio", engine="sarvam", created_at=started + timedelta(minutes=i * 2 - 1)))
        s.add(ConsultDraft(consult_id=c.id, status="draft", edited=False, data={**draft, "engine": "rules"}, updated_at=now - timedelta(minutes=1)))
        aud(s, "consult.start", ts=started, actor_user_id=om.id, actor_role="doctor", resource_type="consult", resource_id=str(c.id), patient_id=pats[pi].id)
        N["active consults" if live else "just finished consults"] += 1


async def clinical(s, docs, pats, pus):
    om = docs[0]
    today = datetime.now(TZ).date()
    for idx, name, lang, age, sex, bg, allergies, conds, meds, prof in PATIENTS:
        for mn, gen, dose, times, adh in meds:
            m = Medication(patient_id=pats[idx].id, name=mn, generic_name=gen, dose_text=dose, times=times, start_date=today - timedelta(days=45), status="active",
                           source="doctor" if idx < 5 else "patient", created_by_user_id=om.id if idx < 5 else pus[idx].id)
            s.add(m)
            await s.flush()
            N["medicines"] += 1
            for back in range(14, -1, -1):
                for t in times:
                    when = at(today - timedelta(days=back), t)
                    if when > now:
                        continue
                    s.add(DoseEvent(medication_id=m.id, patient_id=pats[idx].id, scheduled_at=when, status="taken" if rng.random() < adh else "skipped", acted_at=when + timedelta(minutes=rng.randint(2, 40))))
                    N["dose events"] += 1
        await vitals(s, pats[idx], prof, idx)
    for pi, an, val, unit, lo, hi, fl, conf in LABS:
        s.add(LabResult(patient_id=pats[pi].id, analyte=an, value=val, unit=unit or None, ref_low=lo, ref_high=hi, flag=fl, status="confirmed" if conf else "draft",
                        confirmed_by_user_id=om.id if conf else None, confirmed_at=now - timedelta(days=2) if conf else None, created_at=now - timedelta(days=rng.randint(1, 4))))
        N["labs confirmed" if conf else "labs draft"] += 1
    await s.flush()
    for p in pats:
        await careplan.match_labs(s, p.id)
    for pi, area, side, status, note in [(0, "knee", "right", "unwell", "Pain on climbing stairs"), (0, "hip", "left", "operated", "Hip replacement, 3 years ago"), (3, "shoulder", "right", "unwell", None),
                                         (7, "knee", "both", "unwell", "Osteoarthritis")]:
        s.add(PatientBodyArea(patient_id=pats[pi].id, area=area, side=side, status=status, note=note, source="doctor", confirmed=True, noted_at=now - timedelta(days=20)))
        N["body areas"] += 1
    # a pending patient safety question: a dental procedure for the warfarin patient
    c2 = await s.scalar(select(Consult).where(Consult.patient_id == pats[2].id))
    chk = ProcedureCheck(consult_id=c2.id, patient_id=pats[2].id, procedure="Dental extraction", summary="check", engine="rules", created_by=om.id, coverage={"checked": ["medicines", "conditions"]},
                         findings=[{"key": "anticoagulant", "severity": "check", "message": "Takes warfarin. Check INR and plan before the extraction."}])
    s.add(chk)
    await s.flush()
    for key, q in [("anticoagulant", "Are you taking a blood thinner such as warfarin?"), ("bleeding", "Have you had heavy bleeding after a dental visit before?")]:
        s.add(PatientFlag(check_id=chk.id, patient_id=pats[2].id, finding_key=key, question=q, language="en", procedure="Dental extraction"))
        N["patient questions pending"] += 1


async def vitals(s, p, prof, idx):
    if prof.get("none"):
        return
    r = random.Random(100 + idx)
    stale = prof.get("stale", 0)
    for d in range(14, stale - 1, -1):
        latest = d == stale
        base = now - timedelta(days=d)
        def put(t, v, v2, hours):
            when = base - timedelta(hours=hours) if d else now - timedelta(minutes=int(hours * 20))
            s.add(Vital(patient_id=p.id, type=t, value=round(v, 1), value2=round(v2) if v2 else None, unit=SPEC[t][0], measured_at=when, source="healthkit", external_id=f"demo-{idx}-{t}-{d}-{int(hours * 10)}"))
            N["vitals"] += 1
        put("heart_rate", prof["hr"] + r.randint(-6, 8), None, 2.5 if d else 0.3)
        put("heart_rate", prof["hr"] + r.randint(-8, 12), None, 9 if d else 3)
        if prof.get("bp"):
            sy, di = prof["bp"]
            last = prof.get("last_bp") if latest else None
            put("blood_pressure", last[0] if last else sy + r.randint(-6, 8), last[1] if last else di + r.randint(-4, 5), 1.5 if d else 0.5)
        if prof.get("glu"):
            put("blood_glucose", prof["last_glu"] if latest and prof.get("last_glu") else prof["glu"] + r.randint(-22, 28), None, 0.7 if d else 0.6)
        if prof.get("steps"):
            put("steps", prof["steps"] + r.randint(-1500, 1800), None, 4 if d else 2)
        if prof.get("sleep"):
            put("sleep_hours", prof["sleep"] + r.uniform(-1, 1), None, 6 if d else 5)
        if prof.get("temp") and d <= 3:
            put("temperature", prof["temp"] - 0.3 * d + r.uniform(-0.2, 0.2), None, 3)
        if prof.get("spo2"):
            put("spo2", prof["spo2"] + r.randint(-1, 2), None, 3)


async def appointments(s, docs, pats):
    today = datetime.now(TZ).date()
    om = docs[0]
    rows = [(1, "09:00", "done", None, "Thyroid review"), (8, "09:15", "no_show", None, "Acidity and bloating"), (0, "10:00", "checked_in", 4, "Sugar and BP review"), (3, "10:15", "checked_in", 11, "Swelling in feet"),
            (2, "10:30", "checked_in", 23, "Warfarin check, dental plan"), (4, "11:00", "booked", None, "Cough and wheeze"), (7, "11:15", "booked", None, "BP follow up"), (11, "11:30", "booked", None, "Knee pain"),
            (12, "12:00", "booked", None, "Child fever"), (13, "15:00", "booked", None, "Skin rash")]
    tomorrow = [(6, "09:30", "Asthma review"), (9, "10:00", "Sugar review"), (5, "10:45", "Fever follow up")]
    for pi, hhmm, status, wait, reason in rows:
        s.add(Appointment(patient_id=pats[pi].id, doctor_user_id=om.id, starts_at=at(today, hhmm), status=status, reason=reason, created_at=now - timedelta(days=2),
                          updated_at=now - timedelta(minutes=wait) if wait else now - timedelta(hours=1)))
        N["appointments today"] += 1
    for pi, hhmm, reason in tomorrow:
        s.add(Appointment(patient_id=pats[pi].id, doctor_user_id=om.id, starts_at=at(today + timedelta(days=1), hhmm), status="booked", reason=reason, created_at=now - timedelta(days=1)))
        N["appointments tomorrow"] += 1
    for di, idxs in OTHER.items():
        for k, pi in enumerate(idxs[:2]):
            s.add(Appointment(patient_id=pats[pi].id, doctor_user_id=docs[di].id, starts_at=at(today, f"1{k}:00"), status="booked", reason="Follow up", created_at=now - timedelta(days=1)))
            N["appointments other doctors"] += 1


async def messages(s, docs, pats):
    om = docs[0]
    for cid, pi, started, ended in CONSULTS_DONE:  # drafts written by the consult wrap up: send all but the two newest, backdated
        m = await s.scalar(select(PatientMessage).where(PatientMessage.consult_id == cid))
        if m is None:
            continue
        m.created_at = ended + timedelta(minutes=5)
        if (cid, pi, started, ended) not in CONSULTS_DONE[-2:]:
            m.status, m.sent_at, m.edited = "sent", ended + timedelta(hours=1), True
            if rng.random() < 0.6:
                m.status, m.read_at = "read", ended + timedelta(hours=3)
            aud(s, "message.send", ts=m.sent_at, actor_user_id=om.id, actor_role="doctor", resource_type="patient_message", resource_id=str(m.id), patient_id=m.patient_id, details={"kind": m.kind, "agent_assisted": True})
        await s.execute(update(CaseMemory).where(CaseMemory.consult_id == cid).values(created_at=ended + timedelta(minutes=6)))
    extra = [(0, "Upload your latest report", "Please upload your most recent HbA1c report in the app before your visit today.", "reminder", "sent", 30),
             (0, "Your sugar readings", "Your glucose readings have been a little high this week. Please walk after meals and bring your log.", "note", "read", 60 * 30),
             (0, "Follow up reminder", "Your follow up is due in two weeks. Please book a slot in the app.", "followup", "read", 60 * 24 * 4),
             (3, "Blood pressure this week", "Your readings were above range. Please take your tablet every morning and recheck in 3 days.", "note", "sent", 60 * 5),
             (2, "Before your dental visit", "Please do not stop warfarin on your own. We will plan this together at your visit.", "reminder", "read", 60 * 24 * 2),
             (5, "Draft: fever follow up", "Please come back if the fever lasts beyond three days.", "reminder", "draft", 20)]
    for pi, title, body, kind, status, mins in extra:
        m = msg.new(pats[pi].id, om.id, title, body, kind)
        m.status, m.created_at = status, now - timedelta(minutes=mins)
        if status != "draft":
            m.sent_at = m.created_at + timedelta(minutes=2)
        if status == "read":
            m.read_at = m.sent_at + timedelta(hours=1)
        s.add(m)
        N["messages"] += 1


async def knowledge(s, docs):
    for di, d in enumerate(docs):
        for title, kind, tags, body in (KB if di == 0 else KB[di:di + 1]):
            s.add(KbEntry(doctor_user_id=d.id, title=title, body=body, kind=kind, tags=tags, embedding=await embed_one(f"{title}. {body}"), created_at=now - timedelta(days=rng.randint(5, 40))))
            N["knowledge entries"] += 1


async def admin_data(s, docs, adms, pats):
    s.add(Device(name="Demo desk device", secret_enc=encrypt(secrets.token_hex(32)), doctor_user_id=docs[0].id, last_seen_at=now - timedelta(minutes=1), created_at=now - timedelta(days=14)))
    N["devices"] += 1
    aud(s, "device.register", ts=now - timedelta(days=14), actor_user_id=adms[0].id, actor_role="admin", resource_type="device", details={"name": "Demo desk device"})
    for action, summary, status, ago in [("staff.grant_admin", "[demo] Make a new colleague an admin", "pending", 3), ("device.revoke_all", "[demo] Revoke every desk device", "pending", 1),
                                         ("staff.reset_mfa", "[demo] Reset the authenticator for a doctor", "approved", 30), ("staff.deactivate_admin", "[demo] Deactivate an old admin account", "rejected", 50)]:
        decided = status != "pending"
        s.add(Approval(action=action, payload={"demo": True, "identifier": "demo.admin@niramaya.demo", "kind": "email", "name": "Demo Admin"}, summary=summary, status=status, requested_by=adms[1].id,
                       decided_by=adms[0].id if decided else None, note="Looks fine (demo)" if decided else None, created_at=now - timedelta(hours=ago), decided_at=now - timedelta(hours=ago - 1) if decided else None,
                       expires_at=now + timedelta(hours=24 - ago) if not decided else now))
        N["approvals"] += 1
    for k, (doc, pi, ago, reviewed) in enumerate([(docs[4], 9, 0.3, False), (docs[3], 11, 70, True)]):
        opened = now - timedelta(hours=ago)
        g = AccessGrant(patient_id=pats[pi].id, grantee_user_id=doc.id, scopes=["read"], source="break_glass", granted_by_user_id=doc.id, expires_at=opened + timedelta(minutes=30), created_at=opened)
        s.add(g)
        await s.flush()
        reason = "Patient arrived unconscious in casualty, needed the medicine list urgently (demo)."
        s.add(BreakGlass(doctor_user_id=doc.id, patient_id=pats[pi].id, grant_id=g.id, reason=reason, expires_at=g.expires_at, created_at=opened, reviewed_by=adms[0].id if reviewed else None,
                         review_outcome="justified" if reviewed else None, review_note="Emergency confirmed" if reviewed else None, reviewed_at=opened + timedelta(hours=5) if reviewed else None))
        aud(s, "breakglass.open", ts=opened, actor_user_id=doc.id, actor_role="doctor", resource_type="break_glass", patient_id=pats[pi].id, details={"reason": reason, "minutes": 30})
        N["break-glass entries"] += 1
    for i in range(45):  # a trail of ordinary reads so the audit screens have volume
        pi = rng.choice(list(GRANTS)[:12])
        aud(s, rng.choice(["patient.read.brief", "patient.read.vitals", "patient.read.roster", "patient.read.medications", "agent.chat"]), ts=now - timedelta(hours=rng.randint(1, 120)),
            actor_user_id=docs[0].id, actor_role="doctor", resource_type="patient", patient_id=pats[pi].id, details={"demo": True})
    aud(s, "patient.read.monitoring", "deny", ts=now - timedelta(hours=7), actor_user_id=docs[2].id, actor_role="doctor", resource_type="monitoring", patient_id=pats[0].id, details={"reason": "CONSENT_REQUIRED"})
    aud(s, "patient.read.brief", "deny", ts=now - timedelta(hours=30), actor_user_id=docs[3].id, actor_role="doctor", resource_type="brief", patient_id=pats[1].id, details={"reason": "CONSENT_REQUIRED"})


CONSULTS_DONE: list = []


async def main(do_wipe: bool) -> None:
    await init_db()
    if do_wipe:
        t, made = await wipe()
        print(f"wiped: {t} tables emptied, {made} team accounts recreated")
    async with SessionLocal() as s:
        if await s.scalar(select(Device.id).where(Device.name == "Demo desk device")):
            print("The demo data is already there. Run with --wipe to rebuild it.")
            print("Sign in as orajpal_be23+doctor@thapar.edu")
            return
        docs, adms, pats, pus = await people(s)
        await staff(s, docs)
        grants(s, docs, pats, pus)
        await s.flush()
        # allergies and conditions first, because the safety engine reads them when the prescriptions are signed
        await pre(s, pats, pus)
        CONSULTS_DONE.extend(await consults(s, docs, pats, pus))
        await s.commit()
    for cid, *_ in CONSULTS_DONE:  # de-identified case memory and the draft message, through the real wrap up
        await wrapup.run(cid)
    async with SessionLocal() as s:
        docs, adms, pats, pus = await people(s)
        await clinical(s, docs, pats, pus)
        await active_consults(s, docs, pats)
        await appointments(s, docs, pats)
        await messages(s, docs, pats)
        await knowledge(s, docs)
        await admin_data(s, docs, adms, pats)
        await s.commit()
        N["case memories"] = await s.scalar(select(func.count()).select_from(CaseMemory)) or 0
        pids = [p.id for p in pats]
    for pid in pids:
        await graph_sync.sync_patient(pid)
    await graph.close()
    print("\nDemo data created (synthetic, local only)")
    print("-" * 44)
    for k, v in N.items():
        print(f"{k:<32}{v:>8}")
    print("-" * 44)
    print("Patients: 5 team accounts plus 10 demo patients (demo.patient1..10@niramaya.demo). Doctor Om sees 14 of them.")
    print("NOTE: 'Demo desk device' is a database row, not a real ESP32. It shows as connected for about 5 minutes after the seed.")
    print("Sign in as orajpal_be23+doctor@thapar.edu (patient view: orajpal_be23+patient@thapar.edu)")


async def pre(s, pats, pus):
    """Allergies and conditions before signing (clinical() adds the rest later, without repeating these)."""
    today = datetime.now(TZ).date()
    for idx, name, lang, age, sex, bg, allergies, conds, meds, prof in PATIENTS:
        for sub, rea, sev in allergies:
            s.add(Allergy(patient_id=pats[idx].id, substance=sub, reaction=rea, severity=sev, created_by_user_id=pus[idx].id))
            N["allergies"] += 1
        for cn, yrs in conds:
            s.add(Condition(patient_id=pats[idx].id, name=cn, since=today - timedelta(days=int(yrs * 365)), created_by_user_id=pus[idx].id))
            N["conditions"] += 1
    s.add(Allergy(patient_id=pats[2].id, substance="Penicillin", reaction="Rash", severity="mild", created_by_user_id=pus[2].id))
    await s.flush()


if __name__ == "__main__":
    asyncio.run(main("--wipe" in sys.argv))
