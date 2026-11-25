"""Phase 1 verification: foundation, error handling, OTP auth, tokens, roles, audit.
Run against the running stack: docker compose exec api python scripts/verify_phase1.py
Set BASE to test through a proxy (for example https://host/api prefix included)."""
import asyncio
import os
import sys
import time
import uuid
from datetime import timedelta

import httpx
import jwt

from app.config import get_settings
from app.db import utcnow
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from app.models import RefreshToken, User
from sqlalchemy import select, update

BASE = os.environ.get("BASE", "http://localhost:8000")
S = get_settings()
passed = failed = 0


def check(name: str, cond: bool, info: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name}  {info}")


def err(r: httpx.Response) -> str:
    try:
        return (r.json().get("error") or {}).get("code", "")
    except Exception:
        return "NOT_JSON"


def envelope_ok(r: httpx.Response) -> bool:
    try:
        j = r.json()
        return set(j) == {"data", "error", "meta"} and "request_id" in j["meta"]
    except Exception:
        return False


def login(c: httpx.Client, ident: str) -> dict:
    from app.models import OtpCode

    async def backdate(sess):
        await sess.execute(update(OtpCode).where(OtpCode.identifier == ident)
                           .values(created_at=utcnow() - timedelta(minutes=2)))
        await sess.commit()
    asyncio.run(db(backdate))  # skip the resend wait without weakening the limiter
    r = c.post("/api/auth/otp/request", json={"identifier": ident})
    code = r.json()["data"]["dev_code"]
    r = c.post("/api/auth/otp/verify", json={"identifier": ident, "code": code})
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def db(fn):
    eng = create_async_engine(S.async_database_url, poolclass=NullPool)  # fresh engine per asyncio.run
    try:
        async with async_sessionmaker(eng, expire_on_commit=False)() as s:
            return await fn(s)
    finally:
        await eng.dispose()


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=15)
    uniq = uuid.uuid4().hex[:8]

    print("health and envelope")
    r = c.get("/api/health/live")
    check("live is 200 with envelope", r.status_code == 200 and envelope_ok(r))
    check("request id header present", bool(r.headers.get("x-request-id")))
    r = c.get("/api/health/live", headers={"X-Request-Id": "my-trace-12345"})
    check("incoming request id is echoed", r.headers.get("x-request-id") == "my-trace-12345")
    r = c.get("/api/health/live", headers={"X-Request-Id": "bad id with spaces!"})
    check("bad request id replaced", r.headers.get("x-request-id") != "bad id with spaces!")
    r = c.get("/api/health/ready")
    check("ready reports every dependency", r.status_code in (200, 503) and
          set(r.json()["data"]["checks"]) == {"postgres", "neo4j", "storage"}, r.text)
    check("ready is 200 when all up", r.status_code == 200, r.text)

    print("error shapes")
    r = c.get("/api/nope")
    check("unknown path 404 NOT_FOUND envelope", r.status_code == 404 and err(r) == "NOT_FOUND" and envelope_ok(r))
    r = c.put("/api/health/live")
    check("wrong method 405", r.status_code == 405 and err(r) == "METHOD_NOT_ALLOWED")
    r = c.post("/api/auth/otp/request", content=b"{not json", headers={"Content-Type": "application/json"})
    check("broken JSON is 400 INVALID_JSON", r.status_code == 400 and err(r) == "INVALID_JSON", r.text)
    r = c.post("/api/auth/otp/request", json={})
    check("missing field is 422 with field list", r.status_code == 422 and err(r) == "VALIDATION_ERROR"
          and r.json()["error"]["details"][0]["field"] == "identifier", r.text)
    r = c.post("/api/auth/otp/request", json={"identifier": "not an identifier"})
    check("bad identifier INVALID_IDENTIFIER", r.status_code == 422 and err(r) == "INVALID_IDENTIFIER", r.text)
    r = c.post("/api/auth/otp/request", json={"identifier": "a@b"})
    check("bad email rejected", err(r) == "INVALID_IDENTIFIER")
    r = c.post("/api/auth/otp/request", json={"identifier": "12345"})
    check("short phone rejected", err(r) == "INVALID_IDENTIFIER")
    r = c.post("/api/auth/otp/request", json={"identifier": "x" * 500})
    check("oversized identifier rejected", r.status_code == 422)

    print("otp happy path and edge cases")
    ident = f"patient.{uniq}@example.com"
    r = c.post("/api/auth/otp/request", json={"identifier": ident.upper()})
    check("otp request ok, email is case-insensitive", r.status_code == 200 and r.json()["data"]["sent"], r.text)
    code = r.json()["data"]["dev_code"]
    check("dev code is 6 digits", len(code) == 6 and code.isdigit())
    r2 = c.post("/api/auth/otp/request", json={"identifier": ident})
    check("immediate resend is 429 OTP_TOO_SOON with Retry-After", r2.status_code == 429 and err(r2) == "OTP_TOO_SOON"
          and "retry-after" in r2.headers, r2.text)
    wrong = "000000" if code != "000000" else "111111"
    r = c.post("/api/auth/otp/verify", json={"identifier": ident, "code": wrong})
    check("wrong code OTP_INVALID with attempts_left", r.status_code == 400 and err(r) == "OTP_INVALID"
          and r.json()["error"]["details"]["attempts_left"] == S.otp_max_attempts - 1, r.text)
    r = c.post("/api/auth/otp/verify", json={"identifier": ident, "code": "12ab56"})
    check("non-digit code is 422", r.status_code == 422)
    r = c.post("/api/auth/otp/verify", json={"identifier": f"nobody.{uniq}@example.com", "code": "123456"})
    check("verify without request OTP_NOT_REQUESTED", err(r) == "OTP_NOT_REQUESTED", r.text)
    r = c.post("/api/auth/otp/verify", json={"identifier": ident, "code": code})
    check("correct code logs in (patient self-registers)", r.status_code == 200 and
          r.json()["data"]["user"]["role"] == "patient", r.text)
    tok = r.json()["data"]
    r = c.post("/api/auth/otp/verify", json={"identifier": ident, "code": code})
    check("code cannot be reused", r.status_code == 400 and err(r) == "OTP_NOT_REQUESTED", r.text)

    print("lockout and expiry")
    ident2 = f"lock.{uniq}@example.com"
    c.post("/api/auth/otp/request", json={"identifier": ident2})
    last = None
    for i in range(S.otp_max_attempts):
        last = c.post("/api/auth/otp/verify", json={"identifier": ident2, "code": "000000"})
    check("final wrong attempt locks OTP_LOCKED", last.status_code == 429 and err(last) == "OTP_LOCKED", last.text)
    ident3 = f"exp.{uniq}@example.com"
    code3 = c.post("/api/auth/otp/request", json={"identifier": ident3}).json()["data"]["dev_code"]

    async def expire(s):
        from app.models import OtpCode
        await s.execute(update(OtpCode).where(OtpCode.identifier == ident3).values(expires_at=utcnow() - timedelta(seconds=1)))
        await s.commit()
    asyncio.run(db(expire))
    r = c.post("/api/auth/otp/verify", json={"identifier": ident3, "code": code3})
    check("expired code OTP_EXPIRED", r.status_code == 400 and err(r) == "OTP_EXPIRED", r.text)
    ident4 = f"hour.{uniq}@example.com"
    async def flood(s):
        from app.models import OtpCode
        for _ in range(S.otp_max_per_hour):
            s.add(OtpCode(identifier=ident4, code_hash="x", expires_at=utcnow() + timedelta(minutes=5),
                          created_at=utcnow() - timedelta(minutes=30), consumed=True))
        await s.commit()
    asyncio.run(db(flood))
    r = c.post("/api/auth/otp/request", json={"identifier": ident4})
    check("hourly cap OTP_HOURLY_LIMIT", r.status_code == 429 and err(r) == "OTP_HOURLY_LIMIT", r.text)

    print("access tokens")
    h = {"Authorization": f"Bearer {tok['access_token']}"}
    r = c.get("/api/me", headers=h)
    check("GET /me with token", r.status_code == 200 and r.json()["data"]["identifier"] == ident, r.text)
    check("no token AUTH_REQUIRED + WWW-Authenticate", c.get("/api/me").status_code == 401 and
          err(c.get("/api/me")) == "AUTH_REQUIRED" and "www-authenticate" in c.get("/api/me").headers)
    r = c.get("/api/me", headers={"Authorization": "Basic abc"})
    check("wrong scheme TOKEN_INVALID", r.status_code == 401 and err(r) == "TOKEN_INVALID")
    r = c.get("/api/me", headers={"Authorization": "Bearer garbage.token.here"})
    check("garbage token TOKEN_INVALID", r.status_code == 401 and err(r) == "TOKEN_INVALID")
    uid = tok["user"]["id"]
    now = int(time.time())
    expired = jwt.encode({"sub": uid, "typ": "access", "iat": now - 100, "exp": now - 10}, S.jwt_secret, "HS256")
    r = c.get("/api/me", headers={"Authorization": f"Bearer {expired}"})
    check("expired token TOKEN_EXPIRED", r.status_code == 401 and err(r) == "TOKEN_EXPIRED", r.text)
    forged = jwt.encode({"sub": uid, "typ": "access", "exp": now + 600}, "some-other-secret-some-other-secret", "HS256")
    check("wrong signature TOKEN_INVALID", err(c.get("/api/me", headers={"Authorization": f"Bearer {forged}"})) == "TOKEN_INVALID")
    nonetok = jwt.encode({"sub": uid, "typ": "access", "exp": now + 600}, None, algorithm="none")
    check("alg none rejected", err(c.get("/api/me", headers={"Authorization": f"Bearer {nonetok}"})) == "TOKEN_INVALID")
    reftype = jwt.encode({"sub": uid, "typ": "refresh", "exp": now + 600}, S.jwt_secret, "HS256")
    check("wrong typ rejected", err(c.get("/api/me", headers={"Authorization": f"Bearer {reftype}"})) == "TOKEN_INVALID")
    ghost = jwt.encode({"sub": str(uuid.uuid4()), "typ": "access", "exp": now + 600}, S.jwt_secret, "HS256")
    check("token for unknown user rejected", err(c.get("/api/me", headers={"Authorization": f"Bearer {ghost}"})) == "TOKEN_INVALID")
    notuuid = jwt.encode({"sub": "abc", "typ": "access", "exp": now + 600}, S.jwt_secret, "HS256")
    check("non-uuid subject rejected", err(c.get("/api/me", headers={"Authorization": f"Bearer {notuuid}"})) == "TOKEN_INVALID")

    print("profile")
    r = c.patch("/api/me", headers=h, json={"name": "  Test Patient  ", "preferred_language": "ml"})
    check("patch me trims and saves", r.status_code == 200 and r.json()["data"]["name"] == "Test Patient"
          and r.json()["data"]["preferred_language"] == "ml", r.text)
    check("unsupported language 422", c.patch("/api/me", headers=h, json={"preferred_language": "xx"}).status_code == 422)
    check("blank name 422", c.patch("/api/me", headers=h, json={"name": "   "}).status_code == 422)
    r = c.patch("/api/me", headers=h, json={})
    check("empty patch is a no-op 200", r.status_code == 200)
    r = c.patch("/api/me", headers=h, json={"role": "admin"})
    check("role cannot be escalated via patch", r.status_code == 200 and r.json()["data"]["role"] == "patient", r.text)

    print("refresh rotation and reuse")
    r = c.post("/api/auth/refresh", json={"refresh_token": tok["refresh_token"]})
    check("refresh issues new pair", r.status_code == 200 and r.json()["data"]["refresh_token"] != tok["refresh_token"], r.text)
    new = r.json()["data"]
    r = c.post("/api/auth/refresh", json={"refresh_token": tok["refresh_token"]})
    check("old refresh token REFRESH_REUSED", r.status_code == 401 and err(r) == "REFRESH_REUSED", r.text)
    r = c.post("/api/auth/refresh", json={"refresh_token": new["refresh_token"]})
    check("reuse revoked the whole family", r.status_code == 401 and err(r) == "REFRESH_REUSED", r.text)
    r = c.post("/api/auth/refresh", json={"refresh_token": "x" * 40})
    check("unknown refresh REFRESH_INVALID", r.status_code == 401 and err(r) == "REFRESH_INVALID")
    check("short refresh 422", c.post("/api/auth/refresh", json={"refresh_token": "abc"}).status_code == 422)

    t = login(c, ident)
    async def expire_refresh(s):
        await s.execute(update(RefreshToken).where(RefreshToken.user_id == uuid.UUID(uid), RefreshToken.revoked_at.is_(None))
                        .values(expires_at=utcnow() - timedelta(seconds=1)))
        await s.commit()
    asyncio.run(db(expire_refresh))
    r = c.post("/api/auth/refresh", json={"refresh_token": t["refresh_token"]})
    check("expired refresh REFRESH_EXPIRED", r.status_code == 401 and err(r) == "REFRESH_EXPIRED", r.text)

    print("logout")
    t = login(c, ident)
    r = c.post("/api/auth/logout", json={"refresh_token": t["refresh_token"]})
    check("logout ok", r.status_code == 200)
    check("logout is idempotent", c.post("/api/auth/logout", json={"refresh_token": t["refresh_token"]}).status_code == 200)
    check("unknown token logout still 200", c.post("/api/auth/logout", json={"refresh_token": "y" * 40}).status_code == 200)
    r = c.post("/api/auth/refresh", json={"refresh_token": t["refresh_token"]})
    check("refresh after logout rejected", r.status_code == 401, r.text)

    print("roles, seeded staff, audit")
    check("logout-all needs auth", c.post("/api/auth/logout-all").status_code == 401)
    r = c.get("/api/admin/audit", headers=h)
    check("patient forbidden from audit", r.status_code == 403 and err(r) == "FORBIDDEN", r.text)
    admin = login(c, "admin@niramaya.demo")
    ha = {"Authorization": f"Bearer {admin['access_token']}"}
    check("seeded admin role", admin["user"]["role"] == "admin")
    r = c.get("/api/admin/audit?limit=5", headers=ha)
    check("admin reads audit", r.status_code == 200 and len(r.json()["data"]) == 5 and r.json()["meta"]["next_before_id"], r.text)
    r = c.get("/api/admin/audit?action=auth.refresh_reuse", headers=ha)
    check("audit recorded refresh reuse", r.status_code == 200 and len(r.json()["data"]) >= 1, r.text)
    r = c.get("/api/admin/audit?action=auth.login", headers=ha)
    actions = {(a["action"], a["outcome"]) for a in r.json()["data"]}
    check("audit has login allow and deny", ("auth.login", "allow") in actions and ("auth.login", "deny") in actions, str(actions))
    check("audit never stores raw codes", "dev_code" not in r.text and code not in r.text)
    check("audit limit bounds enforced", c.get("/api/admin/audit?limit=0", headers=ha).status_code == 422)
    check("audit limit max enforced", c.get("/api/admin/audit?limit=999", headers=ha).status_code == 422)
    doctor = login(c, "doctor@niramaya.demo")
    check("doctor forbidden from audit", c.get("/api/admin/audit", headers={"Authorization": f"Bearer {doctor['access_token']}"}).status_code == 403)
    r = c.post("/api/auth/logout-all", headers=ha)
    check("logout-all ends sessions", r.status_code == 200 and r.json()["data"]["sessions_ended"] >= 1, r.text)

    print("disabled account")
    d_ident = "ravi.kumar@niramaya.demo"
    from app.models import OtpCode

    async def backdate_d(sess):
        await sess.execute(update(OtpCode).where(OtpCode.identifier == d_ident)
                           .values(created_at=utcnow() - timedelta(minutes=2)))
        await sess.commit()
    asyncio.run(db(backdate_d))
    dcode = c.post("/api/auth/otp/request", json={"identifier": d_ident}).json()["data"]["dev_code"]
    async def disable(s, flag=True):
        await s.execute(update(User).where(User.identifier == d_ident).values(disabled=flag))
        await s.commit()
    asyncio.run(db(disable))
    r = c.post("/api/auth/otp/verify", json={"identifier": d_ident, "code": dcode})
    check("disabled user cannot log in", r.status_code == 403 and err(r) == "ACCOUNT_DISABLED", r.text)
    async def enable(s):
        await s.execute(update(User).where(User.identifier == d_ident).values(disabled=False))
        await s.commit()
    asyncio.run(db(enable))

    print("concurrency")
    from concurrent.futures import ThreadPoolExecutor
    cident = f"race.{uniq}@example.com"
    ccode = c.post("/api/auth/otp/request", json={"identifier": cident}).json()["data"]["dev_code"]

    def attempt(_):
        with httpx.Client(base_url=BASE, timeout=20) as cc:
            return cc.post("/api/auth/otp/verify", json={"identifier": cident, "code": ccode}).status_code
    with ThreadPoolExecutor(12) as ex:
        codes = list(ex.map(attempt, range(12)))
    check("12 parallel verifies of one code: exactly one wins", codes.count(200) == 1, str(codes))

    async def count_users(sess):
        from sqlalchemy import func
        return await sess.scalar(select(func.count()).select_from(User).where(User.identifier == cident))
    check("first-login race created one user", asyncio.run(db(count_users)) == 1)

    rt = login(c, cident)["refresh_token"]
    def do_refresh(_):
        with httpx.Client(base_url=BASE, timeout=20) as cc:
            return cc.post("/api/auth/refresh", json={"refresh_token": rt}).status_code
    with ThreadPoolExecutor(8) as ex:
        rc = list(ex.map(do_refresh, range(8)))
    check("parallel refresh of one token: exactly one wins", rc.count(200) == 1, str(rc))

    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
