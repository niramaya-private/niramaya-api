"""Rebuilds the stored PDF of signed prescriptions with the current renderer and overwrites the S3 object.

Run: python -m scripts.regenerate_prescription_pdfs            (dry run, lists what would be rewritten)
     python -m scripts.regenerate_prescription_pdfs --yes      (writes)
Options: --number NIR-2026-000001 (only that prescription, repeatable)

Only the object at the existing pdf_key is overwritten. No database row is changed or added (the prescription, its signature
time, the items and the audit chain stay as they are), and no PDF hash is stored anywhere, so nothing else depends on the bytes.
"""
import argparse
import asyncio

from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.models import Prescription, PrescriptionItem
from app.prescriptions import service
from app.storage import client


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="write to storage (default is a dry run)")
    ap.add_argument("--number", action="append", help="limit to this prescription number")
    args = ap.parse_args()
    bucket = get_settings().s3_bucket
    done = failed = skipped = 0
    async with SessionLocal() as s:
        q = select(Prescription).where(Prescription.status == "signed").order_by(Prescription.signed_at)
        if args.number:
            q = q.where(Prescription.number.in_(args.number))
        rows = (await s.scalars(q)).all()
        print(f"{len(rows)} signed prescriptions, bucket {bucket}, mode {'WRITE' if args.yes else 'dry run'}")
        for rx in rows:
            if not rx.pdf_key:
                skipped += 1
                print(f"skip {rx.number}: no stored PDF key")
                continue
            try:
                items = (await s.scalars(select(PrescriptionItem).where(PrescriptionItem.prescription_id == rx.id)
                                         .order_by(PrescriptionItem.position))).all()
                data = await service.make_pdf(s, rx, list(items), rx.language)
                if args.yes:
                    await asyncio.to_thread(client().put_object, Bucket=bucket, Key=rx.pdf_key, Body=data, ContentType="application/pdf")
                done += 1
                print(f"{'rewrote' if args.yes else 'would rewrite'} {rx.number} ({rx.language}) {len(data)} bytes")
            except Exception as exc:
                failed += 1
                print(f"FAILED {rx.number}: {type(exc).__name__}")
        s.expunge_all()  # nothing was modified, and nothing is committed
    print(f"{'written' if args.yes else 'would write'}: {done}, skipped: {skipped}, failed: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
