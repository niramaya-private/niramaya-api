"""Projects a patient's clinical data from Postgres into Neo4j. Postgres stays the source of truth.

Safe to call any time: it rebuilds the patient's subgraph from scratch, and never raises, so a Neo4j outage
cannot break a write. Drug interaction edges are added in the drug safety phase.
"""
import logging
import uuid

from sqlalchemy import select

from app import graph
from app.db import SessionLocal
from app.models import Allergy, Condition, Medication, Patient

log = logging.getLogger("niramaya.graph")


async def sync_patient(patient_id: uuid.UUID) -> bool:
    try:
        async with SessionLocal() as s:
            patient = await s.get(Patient, patient_id)
            if patient is None:
                return False
            meds = (await s.scalars(select(Medication).where(
                Medication.patient_id == patient_id, Medication.deleted_at.is_(None)))).all()
            allergies = (await s.scalars(select(Allergy).where(
                Allergy.patient_id == patient_id, Allergy.deleted_at.is_(None)))).all()
            conds = (await s.scalars(select(Condition).where(
                Condition.patient_id == patient_id, Condition.deleted_at.is_(None)))).all()
        pid = str(patient_id)
        async with graph.get_driver().session() as g:
            await g.run("MERGE (p:Patient {id:$pid})", pid=pid)
            await g.run("MATCH (p:Patient {id:$pid})-[r:TAKES|ALLERGIC_TO|HAS_CONDITION]->() DELETE r", pid=pid)
            for m in meds:
                await g.run(
                    "MATCH (p:Patient {id:$pid}) MERGE (d:Drug {name:$name}) "
                    "MERGE (p)-[r:TAKES {medication_id:$mid}]->(d) SET r.dose=$dose, r.status=$status",
                    pid=pid, name=(m.generic_name or m.name).strip().lower(), dose=m.dose_text, status=m.status,
                    mid=str(m.id))
            for a in allergies:
                await g.run(
                    "MATCH (p:Patient {id:$pid}) MERGE (s:Substance {name:$name}) "
                    "MERGE (p)-[r:ALLERGIC_TO]->(s) SET r.severity=$sev, r.reaction=$rx",
                    pid=pid, name=a.substance.strip().lower(), sev=a.severity, rx=a.reaction)
            for c in conds:
                await g.run(
                    "MATCH (p:Patient {id:$pid}) MERGE (c:Condition {name:$name}) "
                    "MERGE (p)-[r:HAS_CONDITION]->(c) SET r.status=$status",
                    pid=pid, name=c.name.strip().lower(), status=c.status)
        return True
    except Exception as exc:  # never break the caller
        log.warning("graph sync failed for %s: %s", patient_id, type(exc).__name__)
        return False


async def patient_graph(patient_id: uuid.UUID) -> dict:
    async with graph.get_driver().session() as g:
        res = await g.run(
            "MATCH (p:Patient {id:$pid})-[r]->(n) RETURN type(r) AS rel, labels(n)[0] AS label, n.name AS name, "
            "properties(r) AS props", pid=str(patient_id))
        rows = [r async for r in res]
    nodes = [{"id": "patient", "label": "Patient", "name": "patient"}]
    edges = []
    for r in rows:
        nodes.append({"id": f"{r['label']}:{r['name']}", "label": r["label"], "name": r["name"]})
        edges.append({"from": "patient", "to": f"{r['label']}:{r['name']}", "type": r["rel"], "props": r["props"]})
    return {"nodes": nodes, "edges": edges}
