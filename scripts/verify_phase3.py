"""Phase 3 verification: patient QR, device registry and signing, scan to grant to live event, capture.
Run: docker compose exec api python -m scripts.verify_phase3"""
import hashlib
import hmac
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)
import json
import re
import sys
import time
import uuid
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
import jwt
from sqlalchemy import select, update
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from app.models import AccessGrant, QrToken
from scripts._lib import BASE, Checker, S, err, login, run_db

check = Checker()
WS = BASE.replace("http", "ws", 1) + "/api/ws/clinic"


class Dev:
    """Independent implementation of the signing spec, deliberately not importing the app's signer."""
    def __init__(self, c, did, secret):
        self.c, self.id, self.secret = c, did, secret

    def call(self, method, path, body=b"", ctype="application/json", ts=None, nonce=None, sign_body=None,
             sign_path=None, sig=None, headers=None):
        ts = str(ts if ts is not None else int(time.time()))
        nonce = nonce or uuid.uuid4().hex
        sb = hashlib.sha256(body if sign_body is None else sign_body).hexdigest()
        msg = f"{method}\n{sign_path or path}\n{ts}\n{nonce}\n{sb}"
        sig = sig or hmac.new(self.secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
        h = {"X-Device-Id": self.id, "X-Device-Timestamp": ts, "X-Device-Nonce": nonce, "X-Device-Signature": sig,
             "Content-Type": ctype, **(headers or {})}
        return self.c.request(method, path, content=body, headers=h)

    def post_json(self, path, obj, **kw):
        return self.call("POST", path, json.dumps(obj).encode(), **kw)

    def capture(self, qr, filename, data, **kw):
        b = "----niramaya" + uuid.uuid4().hex
        body = (f'--{b}\r\nContent-Disposition: form-data; name="qr_string"\r\n\r\n{qr}\r\n'
                f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                f'Content-Type: application/octet-stream\r\n\r\n').encode() + data + f"\r\n--{b}--\r\n".encode()
        return self.call("POST", "/api/hardware/document-capture", body, ctype=f"multipart/form-data; boundary={b}", **kw)


def ws_open(token, after=None):
    url = f"{WS}?token={token}" + (f"&after_seq={after}" if after is not None else "")
    return connect(url, open_timeout=5)


def ws_close_code(token):
    try:
        w = ws_open(token)
        w.recv(timeout=3)
        w.close()
        return None
    except ConnectionClosed as e:
        return e.rcvd.code if e.rcvd else None


def recv_type(w, typ, timeout=5, where=None):
    end = time.time() + timeout
    while time.time() < end:
        try:
            m = json.loads(w.recv(timeout=max(0.1, end - time.time())))
        except TimeoutError:
            break
        if m.get("type") == typ and (where is None or where(m)):
            return m
    return None


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=30)
    u = uuid.uuid4().hex[:8]
    A, D = login(c, "admin@niramaya.demo"), login(c, "doctor@niramaya.demo")
    P = login(c, f"qr.{u}@example.com")
    pid = c.get("/api/patients/me", headers=P["h"]).json()["data"]["id"]
    c.patch("/api/patients/me", headers=P["h"], json={"date_of_birth": "1990-01-15"})
    c.patch("/api/me", headers=P["h"], json={"name": "Sita Verma"})
    ah, dh, ph = A["h"], D["h"], P["h"]

    print("device registry")
    check("doctor cannot register devices", c.post("/api/admin/devices", headers=dh, json={"name": "Desk"}).status_code == 403)
    check("short name 422", c.post("/api/admin/devices", headers=ah, json={"name": "x"}).status_code == 422)
    check("unknown doctor rejected", err(c.post("/api/admin/devices", headers=ah, json={"name": "Desk X", "doctor": "ghost@x.com"})) == "DOCTOR_NOT_FOUND")
    r = c.post("/api/admin/devices", headers=ah, json={"name": f"Desk {u}", "doctor": "doctor@niramaya.demo"})
    check("register returns secret once", r.status_code == 201 and len(r.json()["data"]["secret"]) == 64, r.text)
    dev = Dev(c, r.json()["data"]["id"], r.json()["data"]["secret"])
    lst = c.get("/api/admin/devices", headers=ah)
    check("listing never exposes secrets", "secret" not in lst.text)
    r = c.post("/api/admin/devices", headers=ah, json={"name": f"Unassigned {u}"})
    unassigned = Dev(c, r.json()["data"]["id"], r.json()["data"]["secret"])
    check("device without a doctor: DEVICE_NOT_ASSIGNED", err(unassigned.post_json("/api/hardware/qr-scan", {"qr_string": "niramaya:patient:" + "a" * 40})) == "DEVICE_NOT_ASSIGNED")

    print("patient QR")
    check("doctor cannot create a patient QR", c.post("/api/patients/me/qr", headers=dh).status_code in (403, 422))
    check("bad scope 422", c.post("/api/patients/me/qr", headers=ph, json={"scopes": ["root"]}).status_code == 422)
    check("duration 4 rejected", c.post("/api/patients/me/qr", headers=ph, json={"duration_minutes": 4}).status_code == 422)
    check("duration 999 rejected", c.post("/api/patients/me/qr", headers=ph, json={"duration_minutes": 999}).status_code == 422)
    r = c.post("/api/patients/me/qr", headers=ph, json={})
    q1 = r.json()["data"]
    check("QR has the right format and an SVG", r.status_code == 201 and re.match(r"^niramaya:patient:[A-Za-z0-9_\-]{32,128}$", q1["qr_string"]) and "<svg" in q1["svg"], r.text[:200])
    r = c.post("/api/patients/me/qr", headers=ph, json={"scopes": ["read", "write"], "duration_minutes": 60})
    q2 = r.json()["data"]
    check("new QR retires the old one", err(dev.post_json("/api/hardware/qr-scan", {"qr_string": q1["qr_string"]})) == "QR_REVOKED")

    print("device authentication")
    body = {"qr_string": q2["qr_string"]}
    r = c.post("/api/hardware/qr-scan", json=body)
    check("no signature headers: DEVICE_AUTH_MISSING", r.status_code == 401 and err(r) == "DEVICE_AUTH_MISSING", r.text)
    r = dev.post_json("/api/hardware/qr-scan", body, sig="0" * 64)
    check("bad signature: DEVICE_AUTH_FAILED", r.status_code == 401 and err(r) == "DEVICE_AUTH_FAILED", r.text)
    other = Dev(c, str(uuid.uuid4()), "x" * 64)
    r = other.post_json("/api/hardware/qr-scan", body)
    check("unknown device gives the same answer as a bad signature", r.status_code == 401 and err(r) == "DEVICE_AUTH_FAILED", r.text)
    check("device id not a uuid: DEVICE_AUTH_FAILED", err(Dev(c, "nope", "x").post_json("/api/hardware/qr-scan", body)) == "DEVICE_AUTH_FAILED")
    r = dev.post_json("/api/hardware/qr-scan", body, ts=int(time.time()) - 1000)
    check("old timestamp: DEVICE_CLOCK_SKEW with server time", r.status_code == 401 and err(r) == "DEVICE_CLOCK_SKEW" and r.json()["error"]["details"]["server_time"], r.text)
    check("future timestamp also rejected", err(dev.post_json("/api/hardware/qr-scan", body, ts=int(time.time()) + 1000)) == "DEVICE_CLOCK_SKEW")
    check("non numeric timestamp rejected", err(dev.post_json("/api/hardware/qr-scan", body, ts="abc")) == "DEVICE_AUTH_FAILED")
    check("short nonce rejected", err(dev.post_json("/api/hardware/qr-scan", body, nonce="abc")) == "DEVICE_AUTH_FAILED")
    r = dev.call("POST", "/api/hardware/qr-scan", json.dumps(body).encode(), sign_body=json.dumps({"qr_string": "other"}).encode())
    check("body tampering breaks the signature", err(r) == "DEVICE_AUTH_FAILED", r.text)
    r = dev.call("POST", "/api/hardware/qr-scan?x=1", json.dumps(body).encode(), sign_path="/api/hardware/qr-scan")
    check("query tampering breaks the signature", err(r) == "DEVICE_AUTH_FAILED", r.text)

    print("scan, grant and live event")
    check("doctor cannot read the patient yet", err(c.get(f"/api/patients/{pid}", headers=dh)) == "CONSENT_REQUIRED")
    w = ws_open(D["access_token"])
    hello = json.loads(w.recv(timeout=3))
    check("websocket says hello", hello["type"] == "hello")
    check("consult-trigger before a scan: NOT_SCANNED", err(dev.post_json("/api/hardware/consult-trigger", body)) == "NOT_SCANNED")
    nonce = uuid.uuid4().hex
    r = dev.post_json("/api/hardware/qr-scan", body, nonce=nonce)
    d = r.json()["data"]
    check("scan returns first name and age only", r.status_code == 200 and d["patient"] == {"first_name": "Sita", "age": d["patient"]["age"]} and d["patient"]["age"] >= 35 and d["doctor_notified"], r.text)
    check("scan response leaks no ids or contact data", pid not in r.text and "qr.{}".format(u) not in r.text)
    ev = recv_type(w, "qr_scan")
    check("doctor's browser receives qr_scan live", ev is not None and ev["data"]["patient_id"] == pid and ev["data"]["name"] == "Sita Verma", str(ev))
    r = dev.post_json("/api/hardware/qr-scan", body, nonce=nonce)
    check("replaying a nonce: DEVICE_NONCE_REPLAY", r.status_code == 401 and err(r) == "DEVICE_NONCE_REPLAY", r.text)
    check("doctor can read after the scan", c.get(f"/api/patients/{pid}", headers=dh).status_code == 200)
    check("read and write scopes allow writing", c.post(f"/api/patients/{pid}/allergies", headers=dh, json={"substance": "Peanuts"}).status_code == 201)
    dev.post_json("/api/hardware/qr-scan", body)
    ng = len(run_db(lambda s: _all(s, pid)))
    check("rescanning reuses the grant (no duplicates)", ng == 1, str(ng))
    r = dev.post_json("/api/hardware/consult-trigger", body)
    check("consult-trigger after scan ok", r.status_code == 200 and r.json()["data"]["doctor_notified"], r.text)
    check("doctor receives consult_trigger", recv_type(w, "consult_trigger") is not None)

    print("document capture")
    report = b"Hemoglobin 9.8 g/dL (12.0-15.5)\nCreatinine 1.0 mg/dL (0.6-1.2)\n"
    r = dev.capture(body["qr_string"], "scan.txt", report)
    check("capture accepted", r.status_code == 201, r.text)
    docid = r.json()["data"]["document_id"]
    check("doctor receives document_captured", recv_type(w, "document_captured") is not None)
    for _ in range(20):
        labs = c.get(f"/api/patients/{pid}/labs", headers=dh).json()["data"]
        if len(labs) >= 2:
            break
        time.sleep(0.5)
    check("captured document became lab drafts", len(labs) == 2 and all(x["status"] == "draft" for x in labs), str(labs))
    check("junk capture: FILE_TYPE_UNSUPPORTED", err(dev.capture(body["qr_string"], "x.bin", b"MZ\x90\x00" * 100)) == "FILE_TYPE_UNSUPPORTED")
    check("empty capture: FILE_EMPTY", err(dev.capture(body["qr_string"], "x.txt", b"")) == "FILE_EMPTY")
    r = dev.capture(body["qr_string"], "big.jpg", b"\xff\xd8\xff" + b"0" * (3 * 1024 * 1024 + 10))
    check("over 3 MB: 413 PAYLOAD_TOO_LARGE", r.status_code == 413 and err(r) == "PAYLOAD_TOO_LARGE", r.text[:200])
    r = dev.capture(body["qr_string"], "tamper.txt", report, sign_body=b"different")
    check("tampered capture body rejected", err(r) == "DEVICE_AUTH_FAILED")

    print("QR lifecycle")
    check("garbage QR: QR_INVALID", err(dev.post_json("/api/hardware/qr-scan", {"qr_string": "hello this is garbage"})) == "QR_INVALID")
    check("well formed but unknown: QR_INVALID", err(dev.post_json("/api/hardware/qr-scan", {"qr_string": "niramaya:patient:" + "z" * 43})) == "QR_INVALID")
    check("empty qr_string 422", dev.post_json("/api/hardware/qr-scan", {"qr_string": ""}).status_code == 422)
    r = c.delete("/api/patients/me/qr", headers=ph)
    check("patient cancels QR", r.status_code == 200 and r.json()["data"]["revoked_codes"] == 1, r.text)
    check("cancelled QR: QR_REVOKED", err(dev.post_json("/api/hardware/qr-scan", body)) == "QR_REVOKED")
    check("cancelling also ends the doctor's access", err(c.get(f"/api/patients/{pid}", headers=dh)) == "CONSENT_REQUIRED")
    check("cancelling twice is fine", c.delete("/api/patients/me/qr", headers=ph).json()["data"]["revoked_codes"] == 0)

    q3 = c.post("/api/patients/me/qr", headers=ph, json={"scopes": ["read"], "duration_minutes": 30}).json()["data"]
    b3 = {"qr_string": q3["qr_string"]}
    dev.post_json("/api/hardware/qr-scan", b3)
    check("read-only QR: doctor can read", c.get(f"/api/patients/{pid}", headers=dh).status_code == 200)
    check("read-only QR: doctor cannot write", err(c.post(f"/api/patients/{pid}/allergies", headers=dh, json={"substance": "Dust"})) == "CONSENT_REQUIRED")
    check("read-only QR: capture refused", err(dev.capture(b3["qr_string"], "a.txt", report)) == "CONSENT_REQUIRED")
    run_db(lambda s: _expire_qr(s, q3["qr_string"]))
    check("expired QR: QR_EXPIRED", err(dev.post_json("/api/hardware/qr-scan", b3)) == "QR_EXPIRED")

    print("browser fallback")
    q4 = c.post("/api/patients/me/qr", headers=ph, json={}).json()["data"]
    check("patient cannot use desk scan", c.post("/api/desk/scan", headers=ph, json={"qr_string": q4["qr_string"]}).status_code == 403)
    check("desk scan bad code: QR_INVALID", err(c.post("/api/desk/scan", headers=dh, json={"qr_string": "nonsense nonsense"})) == "QR_INVALID")
    r = c.post("/api/desk/scan", headers=dh, json={"qr_string": q4["qr_string"]})
    check("doctor scans in the browser", r.status_code == 200 and r.json()["data"]["patient_id"] == pid, r.text)
    ev = recv_type(w, "qr_scan", where=lambda m: m["data"]["via"] == "browser")
    check("browser scan also pushes a live event", ev is not None and ev["data"]["via"] == "browser", str(ev))
    last_seq = ev["seq"]
    w.close()

    print("doctor patient list")
    lst = c.get("/api/doctor/patients", headers=dh).json()["data"]
    ids = [x["id"] for x in lst]
    check("one row per patient even with several QR grants", len(ids) == len(set(ids)) and pid in ids, str(ids))

    print("websocket")
    check("no token: 4401", ws_close_code("") == 4401)
    check("garbage token: 4401", ws_close_code("abc.def.ghi") == 4401)
    check("patient token: 4403", ws_close_code(P["access_token"]) == 4403)
    exp = jwt.encode({"sub": D["user"]["id"], "typ": "access", "exp": int(time.time()) - 5}, S.jwt_secret, "HS256")
    check("expired token: 4401", ws_close_code(exp) == 4401)
    q5 = c.post("/api/patients/me/qr", headers=ph, json={}).json()["data"]
    dev.post_json("/api/hardware/qr-scan", {"qr_string": q5["qr_string"]})  # doctor is offline now
    w2 = ws_open(D["access_token"], after=last_seq)
    missed = recv_type(w2, "qr_scan")
    check("reconnect with after_seq replays what was missed", missed is not None and missed["seq"] > last_seq, str(missed))
    w2.send("ping")
    check("ping gets pong", recv_type(w2, "pong") is not None)
    w3 = ws_open(D["access_token"], after=0)
    check("second window gets the replay as well", recv_type(w3, "qr_scan") is not None)
    w2.close()
    w3.close()

    print("revoked devices and secrets")
    r = c.post(f"/api/admin/devices/{dev.id}/rotate-secret", headers=ah)
    new_secret = r.json()["data"]["secret"]
    check("rotate returns a new secret", r.status_code == 200 and new_secret != dev.secret)
    q6 = {"qr_string": c.post("/api/patients/me/qr", headers=ph, json={}).json()["data"]["qr_string"]}
    check("old secret stops working", err(dev.post_json("/api/hardware/qr-scan", q6)) == "DEVICE_AUTH_FAILED")
    dev.secret = new_secret
    check("new secret works", dev.post_json("/api/hardware/qr-scan", q6).status_code == 200)
    r = c.post(f"/api/admin/devices/{dev.id}/revoke", headers=ah)
    check("revoke device", r.status_code == 200 and r.json()["data"]["status"] == "revoked")
    r = dev.post_json("/api/hardware/qr-scan", q6)
    check("revoked device: DEVICE_REVOKED 403", r.status_code == 403 and err(r) == "DEVICE_REVOKED", r.text)
    check("rotating a revoked device: 409", c.post(f"/api/admin/devices/{dev.id}/rotate-secret", headers=ah).status_code == 409)
    check("bad device id 422", c.post("/api/admin/devices/zzz/revoke", headers=ah).status_code == 422)
    check("unknown device 404", c.post(f"/api/admin/devices/{uuid.uuid4()}/revoke", headers=ah).status_code == 404)

    print("audit")
    a = c.get("/api/admin/audit?limit=200&action=hardware.qr_scan", headers=ah).json()["data"]
    check("scans are audited with the device name", any((x["details"] or {}).get("via") == "device" for x in a) and any((x["details"] or {}).get("via") == "browser" for x in a))
    a = c.get("/api/admin/audit?limit=200&action=hardware.consult_trigger", headers=ah).json()["data"]
    check("a refused trigger is audited as deny", any(x["outcome"] == "deny" for x in a))
    text = c.get("/api/admin/audit?limit=200", headers=ah).text
    check("audit never contains QR tokens or device secrets", q2["qr_string"].split(":")[-1] not in text and dev.secret not in text)
    return check.done()


async def _all(s, pid):
    return (await s.scalars(select(AccessGrant).where(AccessGrant.patient_id == uuid.UUID(pid), AccessGrant.source == "qr",
                                                      AccessGrant.revoked_at.is_(None)))).all()


async def _expire_qr(s, qr_string):
    h = hashlib.sha256(qr_string.split(":")[-1].encode()).hexdigest()
    from app.db import utcnow
    await s.execute(update(QrToken).where(QrToken.token_hash == h).values(expires_at=utcnow() - timedelta(minutes=1)))
    await s.commit()


if __name__ == "__main__":
    sys.exit(main())
