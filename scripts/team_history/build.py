"""Step 2: build one teammate's two year history in a single transaction, then derive the index and the graph."""
import asyncio
import random
import time
from collections import Counter
from types import SimpleNamespace

from sqlalchemy import func, select

from app import graph_sync, storage
from app.bootstrap import ROLES, TEAM, plus
from app.config import get_settings
from app.db import SessionLocal, utcnow
from app.models import AuditLog, Patient, User
from app.rag import index
from scripts.team_history import build_consults, build_records
from scripts.team_history.people_a import JASLEEN, OM
from scripts.team_history.people_b import DHRUV, JASVIN, MUDRIKA

PEOPLE = [OM, JASLEEN, JASVIN, MUDRIKA, DHRUV]


async def build_patient(P: dict) -> Counter:
    t0 = time.monotonic()
    now = utcnow()
    async with SessionLocal() as s:
        docs = [await s.scalar(select(User).where(User.identifier == plus(e, "doctor"))) for _, e in TEAM]
        pu = await s.scalar(select(User).where(User.identifier == plus(TEAM[P["idx"]][1], "patient")))
        patient = await s.scalar(select(Patient).where(Patient.user_id == pu.id))
        if patient is None:
            patient = Patient(user_id=pu.id)
            s.add(patient)
            await s.flush()
        c = SimpleNamespace(s=s, now=now, docs=docs, puser=pu, patient=patient, pid=patient.id, rng=random.Random(7000 + P["idx"]), N=Counter(), audit=[], uploaded=[], audit_docs=[], lab_meta=[])
        try:
            build_records.profile(c, P)
            build_records.history(c, P)
            vit = await build_records.vitals_and_doses(c, P)
            labs = await build_records.labs_and_documents(c, P)
            cons, meds = await build_consults.consults(c, P, vit, labs)
            build_consults.extras(c, P, cons)
            await build_records.doses(c, P, meds)
            sealed = await s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.patient_id == c.pid, AuditLog.action == "consult.start", AuditLog.row_hash.is_not(None)))
            if sealed:  # an earlier run's history is already sealed in the hash chain and cannot be removed: do not add a second copy
                c.N["audit rows (kept from earlier run)"] = sealed
            else:
                c.audit.sort(key=lambda r: r["ts"])
                await build_records.bulk(s, AuditLog, c.audit)
                c.N["audit rows"] += len(c.audit)
            await s.commit()
        except BaseException:
            await s.rollback()
            if c.uploaded:  # files written before the failure would be orphans
                await asyncio.gather(*(asyncio.to_thread(storage.client().delete_object, Bucket=get_settings().s3_bucket, Key=k) for k in c.uploaded), return_exceptions=True)
            raise
    c.N.pop("_taken", None)
    c.N["_seconds"] = round(time.monotonic() - t0, 1)
    c.N["_pid"] = str(patient.id)
    return c.N


async def derive(pids: list) -> dict:
    """The retrieval index (confirmed facts only) and the Neo4j subgraph for each teammate. Embeddings come from whatever provider is configured."""
    out = {}
    for pid in pids:
        async with SessionLocal() as s:
            p = await s.get(Patient, pid)
            out[str(pid)] = len(await index.sync(s, p))
    ok = await asyncio.gather(*(graph_sync.sync_patient(pid) for pid in pids))
    for i, good in enumerate(ok):  # two patients writing the same Drug or Substance node at once can deadlock in Neo4j: retry those one by one
        for _ in range(3):
            if good:
                break
            good = await graph_sync.sync_patient(pids[i])
        ok[i] = good
    out["graph"] = all(ok)
    return out
