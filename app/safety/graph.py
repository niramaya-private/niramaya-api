"""The drug catalog as a graph in Neo4j. Shares the Drug label with the patient graph (graph_sync), so a patient's
TAKES edges and the catalog's INTERACTS_WITH edges live in one connected graph. The patient's current medicines are
always read from Postgres (the source of truth), the graph supplies the catalog relationships."""
import logging

from app import graph
from app.drugs.catalog import DRUGS, INTERACTIONS, matches

log = logging.getLogger("niramaya.safety.graph")


def expanded_pairs() -> list[dict]:
    out, seen = [], set()
    for a, b, sev, effect in INTERACTIONS:
        for da in (d for d in DRUGS if matches(d, a)):
            for db in (d for d in DRUGS if matches(d, b)):
                if da.generic == db.generic:
                    continue
                key = tuple(sorted((da.generic, db.generic)))
                if key not in seen:
                    seen.add(key)
                    out.append({"a": key[0], "b": key[1], "severity": sev, "effect": effect})
    return out


async def load_catalog() -> bool:
    """Idempotent. Safe to run at every start. Returns False if Neo4j is down."""
    try:
        async with graph.get_driver().session() as g:
            await g.run("UNWIND $rows AS r MERGE (d:Drug {name:r.name}) SET d.cls=r.cls, d.group=r.group, d.in_catalog=true",
                        rows=[{"name": d.generic, "cls": d.cls, "group": d.group} for d in DRUGS])
            await g.run("MATCH (:Drug)-[r:INTERACTS_WITH]-(:Drug) DELETE r")
            await g.run("UNWIND $rows AS r MATCH (a:Drug {name:r.a}), (b:Drug {name:r.b}) "
                        "MERGE (a)-[i:INTERACTS_WITH]->(b) SET i.severity=r.severity, i.effect=r.effect", rows=expanded_pairs())
        return True
    except Exception as exc:
        log.warning("catalog graph load failed: %s", type(exc).__name__)
        return False


async def interactions_for(pairs: list[tuple[str, str]]) -> list[dict] | None:
    """Look up interaction edges for drug pairs. None means the graph could not answer (caller falls back)."""
    if not pairs:
        return []
    try:
        async with graph.get_driver().session() as g:
            res = await g.run("UNWIND $pairs AS p MATCH (a:Drug {name:p[0]})-[i:INTERACTS_WITH]-(b:Drug {name:p[1]}) "
                              "RETURN DISTINCT p[0] AS a, p[1] AS b, i.severity AS severity, i.effect AS effect",
                              pairs=[list(p) for p in pairs])
            return [dict(r) async for r in res]
    except Exception as exc:
        log.warning("graph interaction lookup failed: %s", type(exc).__name__)
        return None
