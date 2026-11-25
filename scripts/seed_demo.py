"""Creates the demo story and prints what you need to play it.
Run: docker compose exec -T api python -m scripts.seed_demo
Makes patient Sita Verma with allergies, a condition, medicines, vitals and a lab report, registers a desk device
for the demo doctor, and issues a fresh patient QR. Safe to run again (it makes a new patient each time)."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx

import os

BASE = os.environ.get("BASE", "http://localhost:8000")

c = httpx.Client(base_url=BASE, timeout=30)


def login(client: httpx.Client, identifier: str) -> dict:
    """Sign in through the real OTP flow (needs OTP_RETURN_CODE=true, which is the demo default)."""
    code = client.post("/api/auth/otp/request", json={"identifier": identifier}).json()["data"]["dev_code"]
    d = client.post("/api/auth/otp/verify", json={"identifier": identifier, "code": code}).json()["data"]
    d["h"] = {"Authorization": f"Bearer {d['access_token']}"}
    return d


u = uuid.uuid4().hex[:6]
P = login(c, f"sita.{u}@example.com")
ph = P["h"]
c.patch("/api/me", headers=ph, json={"name": "Sita Verma", "preferred_language": "hi"})
c.patch("/api/patients/me", headers=ph, json={"date_of_birth": "1982-03-09", "sex": "female", "blood_group": "B+"})
c.post("/api/patients/me/allergies", headers=ph, json={"substance": "Penicillin", "reaction": "Rash", "severity": "severe"})
c.post("/api/patients/me/conditions", headers=ph, json={"name": "Type 2 diabetes", "since": "2019-05-01"})
c.post("/api/patients/me/conditions", headers=ph, json={"name": "Hypertension", "since": "2021-01-10"})
c.post("/api/patients/me/medications", headers=ph, json={"name": "Metformin", "dose_text": "500 mg", "times": ["08:00", "20:00"]})
c.post("/api/patients/me/medications", headers=ph, json={"name": "Amlodipine", "dose_text": "5 mg", "times": ["09:00"]})
now = datetime.now(timezone.utc)
items = [{"type": "heart_rate", "value": 78 + i, "measured_at": (now - timedelta(hours=i + 1)).isoformat(), "source": "healthkit", "external_id": f"{u}-hr-{i}"} for i in range(4)]
items += [{"type": "blood_pressure", "value": 152, "value2": 96, "measured_at": (now - timedelta(hours=2)).isoformat(), "source": "healthkit", "external_id": f"{u}-bp"},
          {"type": "steps", "value": 4200, "measured_at": (now - timedelta(hours=3)).isoformat(), "source": "healthkit", "external_id": f"{u}-st"}]
c.post("/api/patients/me/vitals/batch", headers=ph, json={"items": items})
report = b"Hemoglobin 11.2 g/dL (12.0-15.5)\nGlucose Fasting 148 mg/dL (70-99)\nHbA1c 7.9 %\nCreatinine 0.9 mg/dL (0.6-1.2)\n"
c.post("/api/patients/me/documents", headers=ph, files={"file": ("lab-report.txt", report, "text/plain")})


def register_device(name: str, doctor_identifier: str) -> dict:
    """Admin routes need an authenticator code, so local seeding writes the device directly (same shape the admin API stores)."""
    import asyncio
    import secrets

    from sqlalchemy import select

    from app.core.crypto import encrypt
    from app.db import SessionLocal
    from app.models import Device, User

    async def go() -> dict:
        async with SessionLocal() as s:
            doc = await s.scalar(select(User).where(User.identifier == doctor_identifier))
            secret = secrets.token_hex(32)
            d = Device(name=name, secret_enc=encrypt(secret), doctor_user_id=doc.id if doc else None)
            s.add(d)
            await s.commit()
            return {"id": str(d.id), "secret": secret}
    return asyncio.run(go())


dev = register_device(f"Desk {u}", "doctor@niramaya.demo")
qr = c.post("/api/patients/me/qr", headers=ph, json={"scopes": ["read", "write", "record"]}).json()["data"]["qr_string"]
print(json.dumps({"patient_login": f"sita.{u}@example.com", "device_id": dev["id"], "device_secret": dev["secret"], "qr": qr}))
