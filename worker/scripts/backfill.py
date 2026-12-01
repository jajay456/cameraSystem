#!/usr/bin/env python3
"""
One-off: copy existing clip metadata from Firestore into D1.

READ-ONLY on Firestore and R2. It never writes to D1 itself: it produces a
SQL file that you apply with wrangler after reviewing the report.

    # from the repo root, with the project venv (needs firebase-admin, python-dotenv)
    .venv/bin/python worker/scripts/backfill.py              # writes worker/backfill-out/
    cd worker && npx wrangler d1 execute kross-clips --remote --file backfill-out/backfill.sql

Rules
  * Same filters as the old /v1/clips: skip docs without videoUrl and seeds.
  * Old R2 keys (kross/<club>/<claim>.mp4) were reused every ~2h47m, so several
    docs can point at ONE object that now holds only the newest video. Per
    r2Key only the newest doc (by createdAt) is migrated; the older ones are
    listed in overwritten.csv instead of being migrated.
  * Rows keep their Firestore id, so ids and cursors stay valid.
  * INSERT ... ON CONFLICT(id) DO NOTHING: re-running never overwrites rows
    that branch PCs already wrote through /v1/ingest/clips (dual-write).
  * end_at: --end-at recorded (default) uses recordedEndAt when the doc has
    it (clips since the unique-key fix) and createdAt otherwise.
    --end-at created always uses createdAt, which makes old-vs-new API
    comparisons byte-identical.

Works on macOS, Linux and Windows.
"""

import argparse
import csv
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
TZ = timezone(timedelta(hours=7))
ROWS_PER_INSERT = 25


def firestore_client():
    import firebase_admin
    from firebase_admin import credentials, firestore

    if os.environ.get("FIRESTORE_EMULATOR_HOST"):
        from google.auth.credentials import AnonymousCredentials
        from google.cloud import firestore as google_firestore
        print(f"Using Firestore EMULATOR at {os.environ['FIRESTORE_EMULATOR_HOST']}")
        return google_firestore.Client(
            project=os.environ.get("GCLOUD_PROJECT", "kross-highlight-local"),
            credentials=AnonymousCredentials(),
        )
    path = os.environ.get("FIREBASE_SERVICE_ACCOUNT_PATH", "")
    path = (ROOT / path).resolve() if path and not Path(path).is_absolute() else Path(path)
    if not path.is_file():
        sys.exit(f"FIREBASE_SERVICE_ACCOUNT_PATH not found: {path}")
    firebase_admin.initialize_app(credentials.Certificate(str(path)))
    return firestore.client()


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def sql(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def iso(dt: datetime) -> str:
    return dt.astimezone(TZ).isoformat(timespec="seconds")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--end-at", choices=["recorded", "created"], default="recorded")
    ap.add_argument("--out", default=str(ROOT / "worker" / "backfill-out"))
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    collection = os.environ.get("FIRESTORE_COLLECTION", "kross_highlight")
    db = firestore_client()
    print(f"Reading Firestore collection '{collection}' (read-only)...")

    skipped = defaultdict(int)
    candidates = []
    for doc in db.collection(collection).stream():
        d = doc.to_dict() or {}
        if d.get("source") == "seed":
            skipped["seed"] += 1
            continue
        if not d.get("videoUrl"):
            skipped["no videoUrl (upload failed)"] += 1
            continue
        if not d.get("createdAt"):
            skipped["no createdAt"] += 1
            continue
        if not d.get("club"):
            skipped["no club"] += 1
            continue
        candidates.append((doc.id, d))

    # only the newest doc per r2Key owns the object; older ones were overwritten
    by_key = defaultdict(list)
    for doc_id, d in candidates:
        by_key[d.get("r2Key") or f"__no_r2_key__:{doc_id}"].append((doc_id, d))

    keep, overwritten = [], []
    for key, docs in by_key.items():
        docs.sort(key=lambda x: (x[1]["createdAt"], x[0]))
        keep.append(docs[-1])
        for doc_id, d in docs[:-1]:
            overwritten.append((doc_id, d, docs[-1][0]))

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    # ---- report of overwritten docs (not migrated)
    overwritten.sort(key=lambda x: x[1]["createdAt"])
    with open(out / "overwritten.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "createdAt", "r2Key", "club", "court", "claimCode", "replaced_by_id"])
        for doc_id, d, newer in overwritten:
            w.writerow([doc_id, iso(d["createdAt"]), d.get("r2Key"), d.get("club"),
                        d.get("court"), d.get("claimCode"), newer])

    # ---- SQL for D1
    rows = []
    for doc_id, d in keep:
        created = d["createdAt"]
        end = d.get("recordedEndAt") if args.end_at == "recorded" and d.get("recordedEndAt") else created
        duration = int(d.get("durationSeconds") or 0)
        updated = d.get("updatedAt") or created
        rows.append((
            doc_id, d["club"], str(d.get("court") or "").removeprefix("court_"),
            d.get("claimCode"), d.get("cameraId"),
            ms(end) - duration * 1000, ms(end), duration,
            d.get("r2Key"), d.get("r2ThumbKey"), d.get("videoUrl"), d.get("thumbnailUrl"),
            "backfill", ms(created), ms(updated),
        ))
    rows.sort(key=lambda r: r[6])
    cols = ("id, club, court, claim_code, camera_id, start_ms, end_ms, duration_seconds, "
            "r2_key, r2_thumb_key, video_url, thumbnail_url, source, created_ms, updated_ms")
    with open(out / "backfill.sql", "w", encoding="utf-8") as f:
        f.write(f"-- generated {datetime.now(TZ).isoformat(timespec='seconds')} from Firestore '{collection}'\n")
        for i in range(0, len(rows), ROWS_PER_INSERT):
            values = ",\n  ".join("(" + ", ".join(sql(v) for v in r) + ")" for r in rows[i:i + ROWS_PER_INSERT])
            f.write(f"INSERT INTO clips ({cols}) VALUES\n  {values}\nON CONFLICT(id) DO NOTHING;\n")

    # ---- summary
    by_club = defaultdict(int)
    for r in rows:
        by_club[r[1]] += 1
    print()
    print(f"Firestore docs read:            {len(candidates) + sum(skipped.values())}")
    for reason, n in sorted(skipped.items()):
        print(f"  skipped, {reason + ':':<26}{n}")
    print(f"Rows to migrate:                {len(rows)}  " + ", ".join(f"{c}={n}" for c, n in sorted(by_club.items())))
    print(f"Overwritten (NOT migrated):     {len(overwritten)}  (shared r2Key, older doc)")
    if overwritten:
        print()
        print(f"{'id':<22} {'createdAt':<26} r2Key")
        for doc_id, d, _ in overwritten[:50]:
            print(f"{doc_id:<22} {iso(d['createdAt']):<26} {d.get('r2Key')}")
        if len(overwritten) > 50:
            print(f"... {len(overwritten) - 50} more in overwritten.csv")
    print()
    print(f"Wrote {out / 'backfill.sql'}")
    print(f"Wrote {out / 'overwritten.csv'}")
    print()
    print("Review both files, then apply (from worker/):")
    print("  npx wrangler d1 execute kross-clips --remote --file backfill-out/backfill.sql")


if __name__ == "__main__":
    main()
