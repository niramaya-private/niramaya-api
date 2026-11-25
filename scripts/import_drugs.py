"""Product tooling: load public Indian drug data into Postgres. Run after downloading the files (never committed to git).

  python -m scripts.import_drugs --dir /path/with/files [--force]

Expects in the folder: brands.csv (junioralive/Indian-Medicine-Dataset, DATA/indian_medicine_data.csv) and the DDInter
CSV files named dd_*.csv (https://ddinter2.scbdd.com/download/). Every import is logged with its source, licence and file hash.
Imported rows are always unreviewed. Importing the same file again does nothing unless --force."""
import argparse
import asyncio
import csv
import glob
import hashlib
import os
import re
import sys
from collections import Counter

from sqlalchemy import delete, insert, select

from app.db import SessionLocal, init_db
from app.drugs import knowledge as kn
from app.models import DrugBrand, DrugImport, DrugIngredient, DrugPair

csv.field_size_limit(sys.maxsize)
BRANDS = dict(source="junioralive/Indian-Medicine-Dataset", licence="MIT (repository). The data was scraped from retail sites, accuracy is not guaranteed.",
              attribution="Indian Medicine Dataset by junioralive, https://github.com/junioralive/Indian-Medicine-Dataset")
PAIRS = dict(source="DDInter 2.0", licence="CC BY-NC-SA 4.0, non-commercial use only",
             attribution="DDInter 2.0, Computational Biology and Drug Design Group, https://ddinter2.scbdd.com. Not complete, may contain errors.")
SEV = {"major": "major", "moderate": "moderate", "minor": "minor", "mino": "minor", "unknown": "unknown"}
CHUNK = 5000


def sha(paths: list[str]) -> str:
    h = hashlib.sha256()
    for p in sorted(paths):
        with open(p, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    return h.hexdigest()


def read_csv(path: str):
    with open(path, encoding="utf-8", errors="ignore", newline="") as f:
        yield from csv.DictReader(f)


async def already(kind: str, digest: str) -> bool:
    async with SessionLocal() as s:
        return bool(await s.scalar(select(DrugImport.id).where(DrugImport.kind == kind, DrugImport.file_sha256 == digest)))


async def import_brands(path: str, force: bool) -> None:
    digest = sha([path])
    if not force and await already("brands", digest):
        print("brands: this exact file was already imported, skipping (use --force to redo)")
        return
    rows, skipped, ingredients = [], 0, Counter()
    names: dict[str, str] = {}
    for r in read_csv(path):
        name = (r.get("name") or "").strip()
        comps = [c.strip() for c in ((r.get("short_composition1") or ""), (r.get("short_composition2") or "")) if c and c.strip()]
        bk, first = kn.brand_key(name)
        if not name or not bk or not comps or (r.get("type") or "allopathy").strip() != "allopathy":
            skipped += 1
            continue
        ing = []
        for c in comps:
            k = kn.ingredient_key(c)
            if not k:
                continue
            strength = re.search(r"\(([^)]*)\)", c)
            ing.append({"key": k, "name": re.sub(r"\s*\(.*$", "", c).strip(), "strength": strength.group(1).strip() if strength else None})
            ingredients[k] += 1
            names.setdefault(k, re.sub(r"\s*\(.*$", "", c).strip().title())
        if not ing:
            skipped += 1
            continue
        try:
            price = float(r.get("price(₹)") or "")
        except ValueError:
            price = None
        rows.append({"brand": name[:200], "brand_key": bk[:200], "first_token": first[:80], "manufacturer": (r.get("manufacturer_name") or "")[:160] or None,
                     "pack": (r.get("pack_size_label") or "")[:80] or None, "price_inr": price, "discontinued": (r.get("Is_discontinued") or "").upper() == "TRUE", "ingredients": ing})
    async with SessionLocal() as s:
        imp = DrugImport(kind="brands", file_sha256=digest, rows=len(rows), skipped=skipped, **BRANDS)
        s.add(imp)
        await s.flush()
        await s.execute(delete(DrugBrand))
        for i in range(0, len(rows), CHUNK):
            await s.execute(insert(DrugBrand), [{**x, "import_id": imp.id} for x in rows[i:i + CHUNK]])
        await s.execute(delete(DrugIngredient))
        await s.execute(insert(DrugIngredient), [{"key": k, "name": names[k], "brands": n} for k, n in ingredients.items()])
        await s.commit()
    print(f"brands: {len(rows)} imported, {skipped} skipped, {len(ingredients)} distinct ingredients")


async def import_pairs(paths: list[str], force: bool) -> None:
    digest = sha(paths)
    if not force and await already("pairs", digest):
        print("pairs: these exact files were already imported, skipping (use --force to redo)")
        return
    best: dict[tuple[str, str], dict] = {}
    skipped = 0
    rank = {"major": 3, "moderate": 2, "minor": 1, "unknown": 0}
    for p in paths:
        for r in read_csv(p):
            a, b, lvl = (r.get("Drug_A") or "").strip(), (r.get("Drug_B") or "").strip(), SEV.get((r.get("Level") or "").strip().lower())
            if not a or not b or lvl is None:
                skipped += 1
                continue
            ka, kb = sorted((kn.ingredient_key(a), kn.ingredient_key(b)))
            if ka == kb:
                skipped += 1
                continue
            cur = best.get((ka, kb))
            if cur is None or rank[lvl] > rank[cur["severity"]]:  # the same pair appears in several files, keep the worst level
                best[(ka, kb)] = {"a_key": ka, "b_key": kb, "a_name": a[:120], "b_name": b[:120], "severity": lvl}
    rows = list(best.values())
    async with SessionLocal() as s:
        imp = DrugImport(kind="pairs", file_sha256=digest, rows=len(rows), skipped=skipped, **PAIRS)
        s.add(imp)
        await s.flush()
        await s.execute(delete(DrugPair))
        for i in range(0, len(rows), CHUNK):
            await s.execute(insert(DrugPair), [{**x, "import_id": imp.id} for x in rows[i:i + CHUNK]])
        await s.commit()
    print(f"pairs: {len(rows)} unique interaction pairs imported, {skipped} skipped. Severity: {dict(Counter(r['severity'] for r in rows))}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    await init_db()
    brands = os.path.join(a.dir, "brands.csv")
    pairs = [p for p in glob.glob(os.path.join(a.dir, "dd_*.csv")) if open(p, encoding="utf-8", errors="ignore").read(11) == "DDInterID_A"]
    if not os.path.exists(brands) and not pairs:
        sys.exit("No brands.csv or dd_*.csv in that folder.")
    if os.path.exists(brands):
        await import_brands(brands, a.force)
    if pairs:
        await import_pairs(pairs, a.force)
    kn.reset_cache()


if __name__ == "__main__":
    asyncio.run(main())
