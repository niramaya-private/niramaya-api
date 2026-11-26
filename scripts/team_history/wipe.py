"""Step 1: remove demo data and the old seeded rows of the five teammates, keep everything real. See the summary printed by plan()."""
import asyncio
import logging

from sqlalchemy import text

from app import graph, storage
from app.bootstrap import ROLES, TEAM, plus
from app.config import get_settings

log = logging.getLogger("niramaya.team_history")
DEMO_LIKE = "%@niramaya.demo"
DEMO_DEVICE = "Demo desk device"
# Tables with a patient_id column that are rebuilt for the five teammates (cascades from prescriptions, consults and medications are listed too, for the counts).
PATIENT_TABLES = ["dose_events", "vitals", "lab_results", "documents", "care_items", "visit_summaries", "prescriptions", "consults", "patient_messages", "case_memories", "chunks",
                  "appointments", "allergies", "conditions", "medications", "patient_body_areas", "qr_tokens", "agent_actions", "procedure_checks", "patient_flags"]
DEMO_ONLY_TABLES = ["agent_interactions", "agent_runs", "privacy_requests", "break_glass", "patient_nominees", "device_commands"]


def team_identifiers() -> list[str]:
    return [plus(e, r) for _, e in TEAM for r in ROLES]


async def _ids(s, purge: bool = False) -> dict:
    team = team_identifiers()
    rows = (await s.execute(text("SELECT id, identifier, role FROM users"))).all()
    team_users = [r for r in rows if r.identifier in team]
    demo_users = [r for r in rows if r.identifier.lower().endswith("@niramaya.demo")]
    other = [r for r in rows if r.identifier not in team and not r.identifier.lower().endswith("@niramaya.demo")]
    if purge:  # --purge-other-users: every account that is not one of the 15 goes too
        demo_users, other = demo_users + other, []
    tp = (await s.execute(text("SELECT p.id FROM patients p JOIN users u ON u.id = p.user_id WHERE u.identifier = ANY(CAST(:t AS text[]))"), {"t": team})).scalars().all()
    dp = (await s.execute(text("SELECT p.id FROM patients p JOIN users u ON u.id = p.user_id WHERE u.id = ANY(CAST(:u AS uuid[]))"), {"u": [r.id for r in demo_users]})).scalars().all()
    return dict(team_users=team_users, demo_users=demo_users, other=other, team_patients=list(tp), demo_patients=list(dp))


async def plan(s, purge: bool = False) -> dict:
    """Counts of what will be deleted and what stays. Reads only."""
    ids = await _ids(s, purge)
    out: dict = dict(ids=ids, delete={}, keep={})
    allp = ids["team_patients"] + ids["demo_patients"]
    for t in PATIENT_TABLES:
        out["delete"][t] = (await s.scalar(text(f"SELECT count(*) FROM {t} WHERE patient_id = ANY(CAST(:p AS uuid[]))"), {"p": allp})) or 0
    out["delete"]["demo users (and other accounts with --purge)"] = len(ids["demo_users"])
    out["delete"]["knowledge entries owned by those accounts"] = (await s.scalar(text("SELECT count(*) FROM kb_entries WHERE doctor_user_id = ANY(CAST(:u AS uuid[]))"), {"u": [r.id for r in ids["demo_users"]]})) or 0
    out["delete"]["demo desk device rows"] = (await s.scalar(text("SELECT count(*) FROM devices WHERE name = :n"), {"n": DEMO_DEVICE})) or 0
    out["delete"]["demo approvals"] = (await s.scalar(text("SELECT count(*) FROM approvals WHERE payload::text ILIKE '%\"demo\": true%' OR summary LIKE '[demo]%'"))) or 0
    uids = [r.id for r in ids["demo_users"]]
    out["delete"]["unsealed audit rows of wiped patients"] = (await s.scalar(text(
        "SELECT count(*) FROM audit_log WHERE row_hash IS NULL AND (patient_id = ANY(CAST(:p AS uuid[])) OR actor_user_id = ANY(CAST(:u AS uuid[])) OR details::text ILIKE '%\"demo\": true%' OR details::text LIKE :dd)"),
        {"p": allp, "u": uids, "dd": f"%{DEMO_DEVICE}%"})) or 0
    k = out["keep"]
    k["team accounts"] = len(ids["team_users"])
    k["team accounts with an authenticator"] = (await s.scalar(text("SELECT count(*) FROM users WHERE identifier = ANY(CAST(:t AS text[])) AND totp_secret_enc IS NOT NULL"), {"t": team_identifiers()})) or 0
    k["staff profiles"] = (await s.scalar(text("SELECT count(*) FROM staff_profiles"))) or 0
    k["devices kept"] = [r.name for r in (await s.execute(text("SELECT name FROM devices WHERE name <> :n"), {"n": DEMO_DEVICE})).all()]
    k["clinic knowledge entries"] = (await s.scalar(text("SELECT count(*) FROM kb_entries"))) or 0
    k["drug interaction pairs"] = (await s.scalar(text("SELECT count(*) FROM drug_pairs"))) or 0
    k["sealed audit rows (chain untouched)"] = (await s.scalar(text("SELECT count(*) FROM audit_log WHERE row_hash IS NOT NULL"))) or 0
    k["other (non team) users, not touched"] = [f"{r.identifier} ({r.role})" for r in ids["other"]]
    return out


def print_plan(p: dict) -> None:
    print("WILL DELETE")
    for k, v in p["delete"].items():
        print(f"  {k:<44}{v:>9}")
    print("WILL KEEP")
    for k, v in p["keep"].items():
        print(f"  {k:<44}{v if not isinstance(v, list) else (', '.join(v) if v else 'none')}")


async def execute(s, p: dict) -> dict:
    ids = p["ids"]
    allp = ids["team_patients"] + ids["demo_patients"]
    demo_uids = [r.id for r in ids["demo_users"]]
    demo_idents = [r.identifier for r in ids["demo_users"]]
    done: dict = {}

    async def run(label, sql, **kw):
        r = await s.execute(text(sql), kw)
        done[label] = r.rowcount

    # audit rows that are not sealed yet; sealed rows are part of the hash chain and are never touched
    await run("audit rows", "DELETE FROM audit_log WHERE row_hash IS NULL AND (patient_id = ANY(CAST(:p AS uuid[])) OR actor_user_id = ANY(CAST(:u AS uuid[])) OR details::text ILIKE '%\"demo\": true%' OR details::text LIKE :dd)",
              p=allp, u=demo_uids, dd=f"%{DEMO_DEVICE}%")
    await run("approvals", "DELETE FROM approvals WHERE payload::text ILIKE '%\"demo\": true%' OR summary LIKE '[demo]%'")
    await run("demo desk device", "DELETE FROM devices WHERE name = :n", n=DEMO_DEVICE)
    for t in DEMO_ONLY_TABLES:  # no foreign key to patients: demo patients only (teammates keep their real logs and requests)
        await run(t, f"DELETE FROM {t} WHERE patient_id = ANY(CAST(:p AS uuid[]))", p=ids["demo_patients"])
    await run("break glass (demo, teammates)", "DELETE FROM break_glass WHERE reason LIKE '%(demo)%'")
    await run("access grants", "DELETE FROM access_grants WHERE patient_id = ANY(CAST(:p AS uuid[])) AND (source <> 'break_glass' OR grantee_user_id = ANY(CAST(:u AS uuid[])) OR patient_id = ANY(CAST(:d AS uuid[])))",
              p=ids["team_patients"] + ids["demo_patients"], u=demo_uids, d=ids["demo_patients"])
    # children first, so the order is explicit and fast
    for t in ("dose_events", "vitals", "lab_results", "documents", "care_items", "visit_summaries", "case_memories", "chunks", "patient_flags", "procedure_checks", "patient_messages",
              "appointments", "agent_actions", "qr_tokens", "patient_body_areas", "allergies", "conditions", "medications", "prescriptions", "consults"):
        await run(t, f"DELETE FROM {t} WHERE patient_id = ANY(CAST(:p AS uuid[]))", p=allp)
    if demo_idents:
        await run("otp codes of demo accounts", "DELETE FROM otp_codes WHERE identifier = ANY(CAST(:i AS text[]))", i=demo_idents)
    await run("demo users", "DELETE FROM users WHERE id = ANY(CAST(:u AS uuid[]))", u=demo_uids)
    await s.commit()
    return done


async def delete_files(patient_ids: list) -> int:
    """Every stored file under patients/<id>/ (documents, prescription PDFs, captures) for the wiped patients."""
    cfg = get_settings()
    n = 0

    def work(pid) -> int:
        c, count = storage.client(), 0
        for page in c.get_paginator("list_objects_v2").paginate(Bucket=cfg.s3_bucket, Prefix=f"patients/{pid}/"):
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if keys:
                c.delete_objects(Bucket=cfg.s3_bucket, Delete={"Objects": keys, "Quiet": True})
                count += len(keys)
        return count

    for r in await asyncio.gather(*(asyncio.to_thread(work, pid) for pid in patient_ids), return_exceptions=True):
        n += r if isinstance(r, int) else 0
    return n


async def clear_graph(keep_patient_ids: list) -> str:
    """Remove Patient nodes (and their edges) that no longer exist in Postgres. Drug interaction nodes and edges are not touched."""
    try:
        async with graph.get_driver().session() as g:
            res = await g.run("MATCH (p:Patient) WHERE NOT p.id IN $keep WITH p, p.id AS id DETACH DELETE p RETURN count(id) AS n", keep=[str(i) for i in keep_patient_ids])
            rec = await res.single()
        return f"{rec['n']} patient nodes removed"
    except Exception as exc:
        return f"graph not cleared ({type(exc).__name__}): rerun after Neo4j is reachable"
