"""Shared helpers for the phase verification scripts."""
import asyncio
import os
from datetime import timedelta

import httpx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.db import utcnow

BASE = os.environ.get("BASE", "http://localhost:8000")
S = get_settings()


class Checker:
    def __init__(self):
        self.passed = self.failed = 0

    def __call__(self, name: str, cond: bool, info: str = "") -> None:
        if cond:
            self.passed += 1
            print(f"  ok   {name}")
        else:
            self.failed += 1
            print(f"  FAIL {name}  {info[:300]}")

    def done(self) -> int:
        print(f"\n{self.passed} passed, {self.failed} failed")
        return 1 if self.failed else 0


def err(r: httpx.Response) -> str:
    try:
        return (r.json().get("error") or {}).get("code", "")
    except Exception:
        return "NOT_JSON"


def run_db(fn):
    async def go():
        eng = create_async_engine(S.async_database_url, poolclass=NullPool)
        try:
            async with async_sessionmaker(eng, expire_on_commit=False)() as s:
                return await fn(s)
        finally:
            await eng.dispose()
    return asyncio.run(go())


def login(c: httpx.Client, ident: str) -> dict:
    from app.models import OtpCode

    async def backdate(s):
        await s.execute(update(OtpCode).where(OtpCode.identifier == ident)
                        .values(created_at=utcnow() - timedelta(minutes=2)))
        await s.commit()
    run_db(backdate)
    r = c.post("/api/auth/otp/request", json={"identifier": ident})
    code = r.json()["data"]["dev_code"]
    r = c.post("/api/auth/otp/verify", json={"identifier": ident, "code": code})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    d["h"] = {"Authorization": f"Bearer {d['access_token']}"}
    return d
