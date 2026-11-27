"""Replace the demo data with a long, lived in history for the five teammates. Synthetic data only. Never sends an email, push or Telegram message.

  docker compose exec -T api python -m scripts.seed_team_history            # prints what it would delete and keep, then stops (nothing changes)
  docker compose exec -T api python -m scripts.seed_team_history --yes      # does it
  ... --yes --wipe-only                                                      # only the cleanup, no new history
  ... --yes --purge-other-users                                              # also delete every account that is not one of the 15 (QA and test users)
  ... --yes --use-keys                                                       # let OpenRouter and Sarvam be called (default: offline fakes, no credits spent)

It deletes: demo.patientN@niramaya.demo patients and staff, the 'Demo desk device' row, demo approvals, every old clinical row of the five teammates (so they are rebuilt), unsealed audit rows of
those patients, their stored files and their Neo4j patient nodes. It keeps: the 15 team accounts with their authenticator, profiles and staff data, every other device (the real ESP32), the
clinic knowledge entries, the drug tables and interaction graph, and every sealed audit row (the hash chain is never edited, new rows are appended and sealed in id order by the normal sealer).
Safe to run twice: the second run rebuilds the same shape of data (audit rows that were already sealed stay, so the audit table only grows). If embeddings used the offline fakes, run
`python -m scripts.reindex_embeddings --yes` after OPENROUTER_API_KEY is set."""
import os
import sys

if "--use-keys" not in sys.argv:  # the owner asked not to burn provider credits: the offline fakes answer instead
    for k in ("GEMINI_API_KEY", "SARVAM_API_KEY", "OPENROUTER_API_KEY", "CARTESIA_API_KEY"):
        os.environ[k] = ""
os.environ["RESEND_API_KEY"] = ""  # nothing here may send mail

import asyncio  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from urllib.parse import urlparse  # noqa: E402

from app import graph  # noqa: E402
from app.audit.service import add_audit  # noqa: E402
from app.bootstrap import ensure_team  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.providers import embed  # noqa: E402
from scripts.team_history import build, wipe  # noqa: E402

NAMES = ("Om", "Jasleen", "Jasvin", "Mudrika", "Dhruv")


async def main(yes: bool, wipe_only: bool, purge: bool) -> None:
    t0 = time.monotonic()
    cfg = get_settings()
    provider = embed.status()["provider"]
    print(f"database host: {urlparse(cfg.async_database_url.replace('+asyncpg', '')).hostname}   bucket: {cfg.s3_bucket}   embeddings: {provider}   neo4j: {urlparse(cfg.neo4j_uri).hostname}")
    await init_db()
    async with SessionLocal() as s:
        await ensure_team(s, only_if_empty=False)  # the 15 accounts exist (nothing is created when they are all there)
        plan = await wipe.plan(s, purge)
    wipe.print_plan(plan)
    if not yes:
        print("\nNothing was changed. Run again with --yes to do it.")
        await graph.close()
        return
    ids = plan["ids"]
    print("\nDeleting ...")
    async with SessionLocal() as s:
        done = await wipe.execute(s, plan)
    files = await wipe.delete_files(ids["team_patients"] + ids["demo_patients"])
    print(f"  rows deleted: {sum(done.values())}, stored files deleted: {files}")
    print("  graph:", await wipe.clear_graph(ids["team_patients"]))
    if wipe_only:
        await graph.close()
        print(f"done in {time.monotonic() - t0:.0f}s")
        return
    print("Building ...")
    results = []
    for P in build.PEOPLE:
        n = await build.build_patient(P)
        results.append(n)
        print(f"  patient {P['idx'] + 1} of 5 built in {n['_seconds']}s")
    pids = [uuid.UUID(n["_pid"]) for n in results]
    print("Index and graph ...")
    derived = await build.derive(pids)
    async with SessionLocal() as s:
        add_audit(s, "seed.team_history", "allow", actor_role="system", resource_type="seed", details={"patients": 5, "embeddings": provider, "deleted_rows": sum(done.values())})
        await s.commit()
    await graph.close()
    print("\nCreated (synthetic)")
    print(f"  {'':<28}" + "".join(f"{n:>10}" for n in NAMES))
    for k in sorted({k for n in results for k in n if not k.startswith("_")}):
        print(f"  {k:<28}" + "".join(f"{n.get(k, 0):>10}" for n in results))
    print(f"  chunks indexed: { {k: v for k, v in derived.items() if k != 'graph'} }   graph synced: {derived['graph']}")
    print(f"done in {time.monotonic() - t0:.0f}s. Embeddings used: {provider}" + (" (offline fakes: run scripts.reindex_embeddings after a real key is set)" if "offline" in provider else ""))


if __name__ == "__main__":
    asyncio.run(main("--yes" in sys.argv, "--wipe-only" in sys.argv, "--purge-other-users" in sys.argv))
