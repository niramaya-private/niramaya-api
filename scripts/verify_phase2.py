"""Phase 2 verification: consent gate, clinical data, vitals, documents and labs, graph projection.
Run: docker compose exec api python -m scripts.verify_phase2"""
import sys
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select, update

from app.config import get_settings
from app.models import AccessGrant, Medication
from scripts._lib import BASE, Checker, S, err, login, run_db

IST = ZoneInfo("Asia/Kolkata")
check = Checker()


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=30)
    u = uuid.uuid4().hex[:8]
    P = login(c, f"p1.{u}@example.com")
    Q = login(c, f"p2.{u}@example.com")
    D = login(c, "doctor@niramaya.demo")
    A = login(c, "admin@niramaya.demo")
    F = login(c, "desk@niramaya.demo")
    pid = c.get("/api/patients/me", headers=P["h"]).json()["data"]["id"]
    qid = c.get("/api/patients/me", headers=Q["h"]).json()["data"]["id"]
    ph, qh, dh = P["h"], Q["h"], D["h"]

    print("consent gate")
    r = c.get(f"/api/patients/{pid}", headers=dh)
    check("doctor without grant: CONSENT_REQUIRED", r.status_code == 403 and err(r) == "CONSENT_REQUIRED", r.text)
    for who, h in (("admin", A["h"]), ("frontdesk", F["h"])):
        r = c.get(f"/api/patients/{pid}/allergies", headers=h)
        check(f"{who} has no clinical access", r.status_code == 403 and err(r) == "FORBIDDEN", r.text)
    r = c.get(f"/api/patients/{pid}", headers=qh)
    check("patient cannot read another patient", r.status_code == 403 and err(r) == "FORBIDDEN", r.text)
    check("no token on patient route: 401", c.get(f"/api/patients/{pid}").status_code == 401)
    check("bad id: INVALID_ID", err(c.get("/api/patients/not-a-uuid", headers=dh)) == "INVALID_ID")
    check("'me' as doctor: PATIENT_REQUIRED", err(c.get("/api/patients/me", headers=dh)) == "PATIENT_REQUIRED")
    r = c.get(f"/api/patients/{uuid.uuid4()}", headers=dh)
    check("unknown patient looks the same as no consent", r.status_code == 403 and err(r) == "CONSENT_REQUIRED", r.text)

    print("grants")
    g = lambda body, h=ph: c.post("/api/patients/me/access-grants", headers=h, json=body)
    check("grant to unknown doctor: DOCTOR_NOT_FOUND", err(g({"grantee": "nobody@example.com"})) == "DOCTOR_NOT_FOUND")
    check("cannot grant to a patient account", err(g({"grantee": f"p2.{u}@example.com"})) == "DOCTOR_NOT_FOUND")
    check("bad scope 422", g({"grantee": "doctor@niramaya.demo", "scopes": ["admin"]}).status_code == 422)
    check("duration 0 rejected", g({"grantee": "doctor@niramaya.demo", "duration_minutes": 0}).status_code == 422)
    check("duration over 7 days rejected", g({"grantee": "doctor@niramaya.demo", "duration_minutes": 99999}).status_code == 422)
    check("doctor cannot create grants", c.post("/api/patients/me/access-grants", headers=dh,
          json={"grantee": "doctor@niramaya.demo"}).status_code == 403)
    r = g({"grantee": "Doctor@Niramaya.demo", "scopes": ["read"], "duration_minutes": 30})
    check("read grant created (identifier normalised)", r.status_code == 201 and r.json()["data"]["active"], r.text)
    gid = r.json()["data"]["id"]
    check("duplicate active grant: GRANT_EXISTS", err(g({"grantee": "doctor@niramaya.demo"})) == "GRANT_EXISTS")
    r = c.get(f"/api/patients/{pid}", headers=dh)
    check("doctor reads with read grant", r.status_code == 200 and r.json()["data"]["id"] == pid, r.text)
    r = c.post(f"/api/patients/{pid}/allergies", headers=dh, json={"substance": "Latex"})
    check("read grant cannot write", r.status_code == 403 and err(r) == "CONSENT_REQUIRED", r.text)
    check("doctor sees patient in own list", pid in [x["id"] for x in c.get("/api/doctor/patients", headers=dh).json()["data"]])
    check("patient lists active grant", len(c.get("/api/patients/me/access-grants", headers=ph).json()["data"]) == 1)
    check("other patient cannot revoke it", c.delete(f"/api/patients/me/access-grants/{gid}", headers=qh).status_code == 404)
    check("revoke bad id 422", c.delete("/api/patients/me/access-grants/xyz", headers=ph).status_code == 422)
    r = c.delete(f"/api/patients/me/access-grants/{gid}", headers=ph)
    check("patient revokes", r.status_code == 200 and r.json()["data"]["revoked_at"], r.text)
    check("revoke is idempotent", c.delete(f"/api/patients/me/access-grants/{gid}", headers=ph).status_code == 200)
    check("doctor locked out after revoke", err(c.get(f"/api/patients/{pid}", headers=dh)) == "CONSENT_REQUIRED")
    r = g({"grantee": "doctor@niramaya.demo", "scopes": ["read", "write"], "duration_minutes": 30})
    gid2 = r.json()["data"]["id"]

    async def expire(s):
        await s.execute(update(AccessGrant).where(AccessGrant.id == uuid.UUID(gid2)).values(
            expires_at=datetime.now(IST) - timedelta(minutes=1)))
        await s.commit()
    run_db(expire)
    check("expired grant stops working", err(c.get(f"/api/patients/{pid}", headers=dh)) == "CONSENT_REQUIRED")
    g({"grantee": "doctor@niramaya.demo", "scopes": ["read", "write"], "duration_minutes": 60})
    check("new grant after expiry works", c.get(f"/api/patients/{pid}", headers=dh).status_code == 200)

    print("profile")
    pp = lambda body: c.patch("/api/patients/me", headers=ph, json=body)
    check("future DOB rejected", pp({"date_of_birth": "2999-01-01"}).status_code == 422)
    check("bad sex rejected", pp({"sex": "x"}).status_code == 422)
    check("bad blood group rejected", pp({"blood_group": "Z+"}).status_code == 422)
    r = pp({"date_of_birth": "1985-04-12", "sex": "female", "blood_group": "O+"})
    check("profile saved", r.status_code == 200 and r.json()["data"]["blood_group"] == "O+", r.text)

    print("allergies")
    ap = lambda body, h=ph, who="me": c.post(f"/api/patients/{who}/allergies", headers=h, json=body)
    check("short substance 422", ap({"substance": "x"}).status_code == 422)
    check("bad severity 422", ap({"substance": "Penicillin", "severity": "extreme"}).status_code == 422)
    r = ap({"substance": "  Penicillin ", "reaction": "Rash", "severity": "severe"})
    check("allergy added and trimmed", r.status_code == 201 and r.json()["data"]["substance"] == "Penicillin", r.text)
    aid = r.json()["data"]["id"]
    check("duplicate (case-insensitive) 409", err(ap({"substance": "PENICILLIN"})) == "ALLERGY_EXISTS")
    r = c.post(f"/api/patients/{pid}/allergies", headers=dh, json={"substance": "Sulfa drugs"})
    check("doctor with write grant adds allergy", r.status_code == 201, r.text)
    check("list has both", len(c.get("/api/patients/me/allergies", headers=ph).json()["data"]) == 2)
    check("other patient cannot delete it", c.delete(f"/api/patients/{qid}/allergies/{aid}", headers=qh).status_code == 404)
    check("delete bad id 422", c.delete("/api/patients/me/allergies/zzz", headers=ph).status_code == 422)

    print("conditions")
    cp = lambda body: c.post("/api/patients/me/conditions", headers=ph, json=body)
    check("bad status 422", cp({"name": "Diabetes", "status": "gone"}).status_code == 422)
    check("future since 422", cp({"name": "Diabetes", "since": "2999-01-01"}).status_code == 422)
    r = cp({"name": "Type 2 diabetes", "since": "2020-06-01"})
    check("condition added", r.status_code == 201, r.text)
    cid = r.json()["data"]["id"]
    check("duplicate active condition 409", err(cp({"name": "type 2 DIABETES"})) == "CONDITION_EXISTS")
    r = c.patch(f"/api/patients/me/conditions/{cid}", headers=ph, json={"status": "resolved"})
    check("condition resolved", r.status_code == 200 and r.json()["data"]["status"] == "resolved", r.text)
    check("re-add allowed once resolved", cp({"name": "Type 2 diabetes"}).status_code == 201)

    print("medications and doses")
    mp = lambda body, h=ph: c.post("/api/patients/me/medications", headers=h, json=body)
    base = {"name": "Metformin", "dose_text": "500 mg", "times": ["00:05", "23:55"]}
    check("bad time rejected", mp({**base, "times": ["25:00"]}).status_code == 422)
    check("duplicate times rejected", mp({**base, "times": ["08:00", "08:00"]}).status_code == 422)
    check("empty times rejected", mp({**base, "times": []}).status_code == 422)
    check("end before start rejected", mp({**base, "start_date": "2026-01-10", "end_date": "2026-01-01"}).status_code == 422)
    check("blank name rejected", mp({**base, "name": "   "}).status_code == 422)
    r = mp(base)
    check("medication added, times sorted", r.status_code == 201 and r.json()["data"]["times"] == ["00:05", "23:55"], r.text)
    mid = r.json()["data"]["id"]
    check("duplicate active medicine 409", err(mp({**base, "name": "metformin"})) == "MEDICATION_EXISTS")
    today = datetime.now(IST).date().isoformat()
    r = c.get("/api/patients/me/doses", headers=ph)
    d = r.json()["data"]
    check("today shows both slots, early one missed", len(d) == 2 and d[0]["status"] == "missed" and
          r.json()["meta"]["total"] == 2, r.text)
    slot1 = f"{today}T00:05:00+05:30"
    lg = lambda body, h=ph: c.post("/api/patients/me/doses", headers=h, json=body)
    r = lg({"medication_id": mid, "scheduled_at": slot1, "status": "taken"})
    check("log dose taken", r.status_code == 200, r.text)
    check("dose now shows taken", c.get("/api/patients/me/doses", headers=ph).json()["data"][0]["status"] == "taken")
    check("taken to skipped is allowed (upsert)", lg({"medication_id": mid, "scheduled_at": slot1, "status": "skipped"}).status_code == 200)
    check("not a scheduled time: DOSE_SLOT_INVALID", err(lg({"medication_id": mid, "scheduled_at": f"{today}T09:00:00+05:30", "status": "taken"})) == "DOSE_SLOT_INVALID")
    check("naive time: TIMEZONE_REQUIRED", err(lg({"medication_id": mid, "scheduled_at": f"{today}T00:05:00", "status": "taken"})) == "TIMEZONE_REQUIRED")
    check("bad status 422", lg({"medication_id": mid, "scheduled_at": slot1, "status": "maybe"}).status_code == 422)
    if datetime.now(IST).hour < 21:
        check("far-future dose: DOSE_IN_FUTURE", err(lg({"medication_id": mid, "scheduled_at": f"{today}T23:55:00+05:30", "status": "taken"})) == "DOSE_IN_FUTURE")
    check("another patient's medicine: 404", lg({"medication_id": mid, "scheduled_at": slot1, "status": "taken"}, qh).status_code == 404)
    check("date in the past has no doses before start", c.get("/api/patients/me/doses?date=2020-01-01", headers=ph).json()["meta"]["total"] == 0)
    check("bad date 422", c.get("/api/patients/me/doses?date=nope", headers=ph).status_code == 422)
    r = c.post(f"/api/patients/me/medications/{mid}/stop", headers=ph)
    check("stop medicine", r.status_code == 200 and r.json()["data"]["status"] == "stopped", r.text)
    check("stop twice: 409", err(c.post(f"/api/patients/me/medications/{mid}/stop", headers=ph)) == "MEDICATION_ALREADY_STOPPED")
    check("stopped medicine can be re-added", mp(base).status_code == 201)
    check("status filter works", len(c.get("/api/patients/me/medications?status=stopped", headers=ph).json()["data"]) == 1)
    check("bad status filter 422", c.get("/api/patients/me/medications?status=weird", headers=ph).status_code == 422)
    r = c.post(f"/api/patients/{pid}/medications", headers=dh, json={"name": "Aspirin", "dose_text": "75 mg", "times": ["09:00"]})
    check("doctor-prescribed medicine marked source=doctor", r.status_code == 201 and r.json()["data"]["source"] == "doctor", r.text)

    print("vitals")
    now = datetime.now(IST)
    vp = lambda body, h=ph: c.post("/api/patients/me/vitals", headers=h, json=body)
    hr = lambda **k: {"type": "heart_rate", "value": 72, "measured_at": (now - timedelta(minutes=5)).isoformat(), **k}
    check("heart rate saved with flag", (lambda r: r.status_code == 201 and r.json()["data"]["flag"] == "normal")(vp(hr())))
    check("implausible value rejected", vp(hr(value=900)).status_code == 422)
    check("critical flag", vp(hr(value=170)).json()["data"]["flag"] == "critical")
    check("unknown type rejected", vp(hr(type="mood")).status_code == 422)
    check("naive timestamp rejected", vp(hr(measured_at="2026-01-01T10:00:00")).status_code == 422)
    check("future timestamp rejected", vp(hr(measured_at=(now + timedelta(hours=2)).isoformat())).status_code == 422)
    check("value2 on heart rate rejected", vp(hr(value2=80)).status_code == 422)
    bp = {"type": "blood_pressure", "measured_at": now.isoformat()}
    check("bp needs diastolic", vp({**bp, "value": 120}).status_code == 422)
    check("diastolic must be lower", vp({**bp, "value": 120, "value2": 130}).status_code == 422)
    check("bp 150/95 flagged high", vp({**bp, "value": 150, "value2": 95}).json()["data"]["flag"] == "high")
    check("bp 190/100 critical", vp({**bp, "value": 190, "value2": 100}).json()["data"]["flag"] == "critical")
    items = [{"type": "steps", "value": 1000 + i, "measured_at": (now - timedelta(hours=i + 1)).isoformat(),
              "source": "healthkit", "external_id": f"hk-{u}-{i}"} for i in range(3)]
    r = c.post("/api/patients/me/vitals/batch", headers=ph, json={"items": items})
    check("batch inserts 3", r.status_code == 201 and r.json()["data"]["inserted"] == 3, r.text)
    r = c.post("/api/patients/me/vitals/batch", headers=ph, json={"items": items})
    check("same batch again is a no-op", r.json()["data"]["inserted"] == 0 and r.json()["data"]["duplicates"] == 3, r.text)
    r = c.post("/api/patients/me/vitals/batch", headers=ph, json={"items": items[:1] + items[:1]})
    check("duplicates inside a batch collapse", r.status_code == 201 and r.json()["data"]["inserted"] == 0, r.text)
    check("empty batch 422", c.post("/api/patients/me/vitals/batch", headers=ph, json={"items": []}).status_code == 422)
    check("one bad item rejects the whole batch", c.post("/api/patients/me/vitals/batch", headers=ph,
          json={"items": [items[0], hr(value=9999)]}).status_code == 422)
    big = [{"type": "steps", "value": 1, "measured_at": now.isoformat()}] * 501
    check("batch over 500 rejected", c.post("/api/patients/me/vitals/batch", headers=ph, json={"items": big}).status_code == 422)
    r = c.get("/api/patients/me/vitals?type=steps", headers=ph)
    check("filter by type", r.status_code == 200 and len(r.json()["data"]) == 3 and all(v["type"] == "steps" for v in r.json()["data"]))
    check("bad type filter 422", err(c.get("/api/patients/me/vitals?type=zz", headers=ph)) == "INVALID_VITAL_TYPE")
    check("limit 0 rejected", c.get("/api/patients/me/vitals?limit=0", headers=ph).status_code == 422)
    r = c.get("/api/patients/me/vitals/summary", headers=ph)
    types = {x["type"] for x in r.json()["data"]}
    check("summary lists types with abnormal counts", {"heart_rate", "steps", "blood_pressure"} <= types and
          next(x for x in r.json()["data"] if x["type"] == "heart_rate")["abnormal_7d"] >= 1, r.text)
    check("doctor reads vitals with grant", c.get(f"/api/patients/{pid}/vitals/summary", headers=dh).status_code == 200)
    check("other patient cannot read vitals", c.get(f"/api/patients/{pid}/vitals", headers=qh).status_code == 403)

    print("documents and labs")
    report = (b"Patient lab report\nHemoglobin 11.2 g/dL (12.0-15.5)\nGlucose Fasting: 126 mg/dL (70-99)\n"
              b"Sodium 140 mmol/L (135-145)\nHbA1c 7.1 %\nthis line is not a result\n")
    up = lambda name, data, h=ph, who="me": c.post(f"/api/patients/{who}/documents", headers=h,
                                                   files={"file": (name, data, "application/octet-stream")})
    r = up("../../etc/passwd.txt", report)
    check("text report accepted, filename sanitised", r.status_code == 201 and r.json()["data"]["filename"] == "passwd.txt", r.text)
    doc = r.json()["data"]
    for _ in range(20):
        dd = c.get(f"/api/patients/me/documents/{doc['id']}", headers=ph).json()["data"]
        if dd["status"] in ("processed", "failed"):
            break
        time.sleep(0.5)
    check("document processed", dd["status"] == "processed", str(dd))
    labs = c.get("/api/patients/me/labs", headers=ph).json()["data"]
    by = {x["analyte"]: x for x in labs}
    check("4 lab drafts extracted", len(labs) == 4 and all(x["status"] == "draft" for x in labs), str(labs))
    check("hemoglobin flagged low", by["Hemoglobin"]["flag"] == "low")
    check("glucose flagged high", by["Glucose Fasting"]["flag"] == "high")
    check("sodium normal", by["Sodium"]["flag"] == "normal")
    check("no range means unknown, never normal", by["HbA1c"]["flag"] == "unknown")
    r = c.get(f"/api/patients/me/documents/{doc['id']}/file", headers=ph)
    check("download returns same bytes with nosniff", r.status_code == 200 and r.content == report and
          r.headers.get("x-content-type-options") == "nosniff", r.text[:100])
    check("other patient cannot download", c.get(f"/api/patients/{pid}/documents/{doc['id']}/file", headers=qh).status_code == 403)
    check("other patient's own route gives 404", c.get(f"/api/patients/me/documents/{doc['id']}/file", headers=qh).status_code == 404)
    check("empty file: FILE_EMPTY", err(up("a.txt", b"")) == "FILE_EMPTY")
    check("binary junk: FILE_TYPE_UNSUPPORTED", err(up("a.pdf", b"MZ\x90\x00\x03\x00\x00\x00junk" * 50)) == "FILE_TYPE_UNSUPPORTED")
    check("over 10 MB: FILE_TOO_LARGE", err(up("big.pdf", b"%PDF-" + b"0" * (10 * 1024 * 1024))) == "FILE_TOO_LARGE")
    r = up("scan.pdf", b"%PDF-1.4 fake")
    check("pdf accepted", r.status_code == 201 and r.json()["data"]["mime"] == "application/pdf", r.text)
    time.sleep(2)
    d2 = c.get(f"/api/patients/me/documents/{r.json()['data']['id']}", headers=ph).json()["data"]
    if not get_settings().gemini_api_key:
        check("pdf without OCR key is stored, honestly noted", d2["status"] == "processed" and "No OCR provider" in (d2["note"] or ""), str(d2))
    check("no file field 422", c.post("/api/patients/me/documents", headers=ph).status_code == 422)
    check("doctor without grant cannot list documents", c.get(f"/api/patients/{qid}/documents", headers=dh).status_code == 403)
    check("doctor with grant lists documents", c.get(f"/api/patients/{pid}/documents", headers=dh).status_code == 200)

    print("lab review (clinician only)")
    lid_a, lid_b = by["Hemoglobin"]["id"], by["Sodium"]["id"]
    check("patient cannot confirm: CLINICIAN_REQUIRED", err(c.post(f"/api/labs/{lid_a}/confirm", headers=ph)) == "CLINICIAN_REQUIRED")
    check("lab bad id 422", c.post("/api/labs/xyz/confirm", headers=dh).status_code == 422)
    check("lab unknown id 404", c.post(f"/api/labs/{uuid.uuid4()}/confirm", headers=dh).status_code == 404)
    r = c.post(f"/api/labs/{lid_a}/confirm", headers=dh, json={"value": 13.0})
    check("doctor confirms with correction, flag recomputed", r.status_code == 200 and r.json()["data"]["status"] == "confirmed"
          and r.json()["data"]["value"] == 13.0 and r.json()["data"]["flag"] == "normal", r.text)
    check("confirm twice: LAB_ALREADY_REVIEWED", err(c.post(f"/api/labs/{lid_a}/confirm", headers=dh)) == "LAB_ALREADY_REVIEWED")
    check("discard reviewed result also blocked", err(c.post(f"/api/labs/{lid_a}/discard", headers=dh)) == "LAB_ALREADY_REVIEWED")
    r = c.post(f"/api/labs/{lid_b}/discard", headers=dh)
    check("doctor discards a draft", r.status_code == 200 and r.json()["data"]["status"] == "discarded", r.text)
    labs2 = c.get("/api/patients/me/labs", headers=ph).json()["data"]
    check("discarded results hidden by default", lid_b not in [x["id"] for x in labs2] and len(labs2) == 3)
    check("status filter confirmed", len(c.get("/api/patients/me/labs?status=confirmed", headers=ph).json()["data"]) == 1)
    r = c.post(f"/api/labs/{lid_a}/confirm", headers=qh)
    check("other patient cannot review", r.status_code == 403)
    c.delete(f"/api/patients/me/access-grants/{c.get('/api/patients/me/access-grants', headers=ph).json()['data'][0]['id']}", headers=ph)
    r = c.post(f"/api/labs/{by['HbA1c']['id']}/confirm", headers=dh)
    check("doctor loses ability to review once consent is revoked", r.status_code == 403 and err(r) == "CONSENT_REQUIRED", r.text)

    print("graph projection")
    g = {}
    for _ in range(20):
        g = c.get("/api/patients/me/graph", headers=ph).json()["data"]
        if {"TAKES", "ALLERGIC_TO", "HAS_CONDITION"} <= {e["type"] for e in g["edges"]}:
            break
        time.sleep(0.5)
    names = {(e["type"], n["name"]) for e in g["edges"] for n in g["nodes"] if n["id"] == e["to"]}
    check("graph has medicine, allergy and condition edges", {("TAKES", "metformin"), ("ALLERGIC_TO", "penicillin"),
          ("HAS_CONDITION", "type 2 diabetes")} <= names, str(names))
    c.delete(f"/api/patients/me/allergies/{aid}", headers=ph)
    time.sleep(1.5)
    g = c.get("/api/patients/me/graph", headers=ph).json()["data"]
    check("deleted allergy leaves the graph", "penicillin" not in {n["name"] for n in g["nodes"]})
    check("stopped medicine kept with status", any(e["props"].get("status") == "stopped" for e in g["edges"] if e["type"] == "TAKES"))
    check("other patient cannot read this graph", c.get(f"/api/patients/{pid}/graph", headers=qh).status_code == 403)

    print("audit")
    r = c.get("/api/admin/audit?limit=200&action=patient.read.profile", headers=A["h"]).json()["data"]
    check("denied reads are audited with the reason", any(x["outcome"] == "deny" and (x["details"] or {}).get("reason") == "CONSENT_REQUIRED" for x in r), str(r[:2]))
    r = c.get("/api/admin/audit?limit=200&action=patient.write.allergies", headers=A["h"]).json()["data"]
    check("writes are audited", any(x["outcome"] == "allow" for x in r))
    allt = c.get("/api/admin/audit?limit=200", headers=A["h"]).text
    check("audit holds no clinical content", "Penicillin" not in allt and "Metformin" not in allt and "Hemoglobin" not in allt)

    return check.done()


if __name__ == "__main__":
    sys.exit(main())
